"""Read-only Git discovery; repository configuration is never executable input."""
from pathlib import Path
import atexit
import functools
import os
import stat
import subprocess
import tempfile
from ..canonical import canonical_json, sha256_hex
from ..errors import TargetError, TargetRefused

# Line-ending settings change how Git compares working-tree bytes, but never run
# anything. Installers put them in system/global config (Git for Windows ships
# core.autocrlf=true), so dropping them makes every checkout look modified.
_SAFE_INHERITED = {'core.autocrlf': {'true', 'false', 'input'}, 'core.eol': {'lf', 'crlf', 'native'}}


@functools.lru_cache(maxsize=1)
def _sanitized_system_config():
    """A private system config holding only allow-listed, validated values.

    Used through GIT_CONFIG_SYSTEM so repository-local config still takes
    precedence exactly as it would for the user's own Git.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    lines = []
    for key, allowed in sorted(_SAFE_INHERITED.items()):
        value = None
        for scope in ('--system', '--global'):  # later scope wins, as in Git
            try:
                proc = subprocess.run(['git', 'config', scope, '--get', key], env=env, cwd=tempfile.gettempdir(),
                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                continue
            candidate = proc.stdout.decode('utf-8', 'replace').strip().lower()
            if proc.returncode == 0 and candidate in allowed:
                value = candidate
        if value:
            section, name = key.split('.')
            lines.append(f'[{section}]\n\t{name} = {value}\n')
    fd, path = tempfile.mkstemp(prefix='hermes-security-git-', suffix='.config')
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write(''.join(lines))
    atexit.register(lambda: os.path.exists(path) and os.unlink(path))
    return path


def git_bytes(root, *args, optional=False, not_repo=None):
    """Git's stdout; failures raise TargetError, or return None when optional.

    With not_repo set, a run Git answered with "not a git repository" returns not_repo instead.
    """
    # Remove inherited Git routing/config variables, including indexed -c overrides.
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    system_config = _sanitized_system_config()
    if not os.path.exists(system_config):  # temp cleaners may prune long-lived files
        _sanitized_system_config.cache_clear()
        system_config = _sanitized_system_config()
    env.update(GIT_CONFIG_SYSTEM=system_config, GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT='0', GIT_OPTIONAL_LOCKS='0', LC_ALL='C')
    argv = ['git', '-c', 'core.quotepath=off', '-c', f'safe.directory={root}',
            '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null',
            '-c', 'diff.external=', '-C', str(root), *args]
    try:
        # Even status/name-only diff may invoke clean/process filters to compare
        # working-tree bytes. Enumerate filter drivers without reading file content
        # and neutralize all of them at command-line precedence before any command.
        prefix = argv[:-len(args)] if args else argv
        config = subprocess.run(prefix + ['config', '--null', '--name-only', '--get-regexp', r'^filter\..*\.(clean|smudge|process|required)$'],
                                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=30)
        if config.returncode not in (0, 1): raise TargetError('Cannot inspect Git filters safely')
        drivers = set()
        for key in config.stdout.split(b'\x00'):
            if key:
                try: drivers.add(key.decode('utf-8').rsplit('.', 1)[0])
                except UnicodeError as exc: raise TargetError('Invalid Git filter configuration') from exc
        overrides = []
        for driver in sorted(drivers):
            for setting in ('clean=', 'smudge=', 'process=', 'required=false'):
                overrides.extend(['-c', driver + '.' + setting])
        argv = prefix + overrides + list(args)
        proc = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        if optional: return None
        raise TargetError('Git operation unavailable') from exc
    if proc.returncode:
        # Only Git's own verdict counts: exit 128 with its final line being the C-locale
        # diagnostic. Other refusals (e.g. dubious ownership) can quote a path containing those words.
        # On another filesystem Git appends one fixed line after the verdict.
        lines = proc.stderr.rstrip().split(b'\n')
        if len(lines) > 1 and lines[-1].startswith(b'Stopping at filesystem boundary'):
            lines.pop()
        if not_repo is not None and proc.returncode == 128 and lines[-1].startswith(b'fatal: not a git repository'):
            return not_repo
        if optional: return None
        raise TargetError('Git operation failed')
    return proc.stdout


def _default_base(root, dirty, revision):
    """Pick the base for "Recent changes" so nobody types revisions.

    Uncommitted work is reviewed against HEAD. Otherwise a feature branch is
    reviewed against its merge-base with the default branch, and the default
    branch itself against its previous commit.
    """
    if dirty or revision is None:
        return 'HEAD'
    for ref in ('origin/HEAD', 'origin/main', 'origin/master', 'main', 'master'):
        merge = git_bytes(root, 'merge-base', 'HEAD', ref, optional=True)
        if merge:
            sha = merge.decode('ascii').strip()
            if sha != revision:
                return sha
            break
    parent = git_bytes(root, 'rev-parse', '--verify', 'HEAD~1^{commit}', optional=True)
    return parent.decode('ascii').strip() if parent else 'HEAD'


def _readable_without_git_dir(root):
    """True when the folder lists and holds no .git: Git saying "not a repository" is then the folder's truth."""
    try:
        return '.git' not in os.listdir(root)
    except OSError:
        return False


def resolve_target(path, *, scope=None, base=None, head=None, mode='standard'):
    # Refuse only what is proven wrong with the request; a path the server cannot inspect is its fault.
    try:
        root = Path(path).expanduser().resolve(strict=True)
        is_dir = stat.S_ISDIR(root.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError, ValueError, RuntimeError, TypeError) as exc:
        raise TargetRefused('Target must be an existing directory') from exc
    except OSError as exc:
        raise TargetError('Target cannot be inspected') from exc
    if not is_dir or root == Path(root.anchor) or root == Path.home().resolve():
        raise TargetRefused('Refusing non-directory, filesystem root, or home directory')
    if scope is not None and (not isinstance(scope, list) or any(not isinstance(p, str) or not p or p.startswith('/') or '..' in p.split('/') for p in scope)):
        raise TargetRefused('Scope must contain relative globs')
    # False = proven outside any repository; None = Git could not tell (not installed, unreadable metadata).
    # The folder must list without .git both before and after Git answers: a change in between is indeterminate.
    plain_before = _readable_without_git_dir(root)
    top = git_bytes(root, 'rev-parse', '--show-toplevel', optional=True, not_repo=False)
    if top is False and not (plain_before and _readable_without_git_dir(root)):
        top = None
    # A nested directory retains its explicit scope rather than scanning its parent.
    kind = 'git' if top and Path(os.fsdecode(top.rstrip(b'\n'))).resolve() == root else 'directory'
    revision = None
    dirty = False
    if kind == 'git':
        rev = git_bytes(root, 'rev-parse', '--verify', 'HEAD^{commit}', optional=True)
        revision = rev.decode('ascii').strip() if rev else None
        dirty = bool(git_bytes(root, 'status', '--porcelain=v1', '-z', '--untracked-files=all'))
    if (base is not None or head is not None or mode == 'diff') and kind != 'git':
        if top is None:
            raise TargetError('Git operation unavailable')
        raise TargetRefused('Diff requires a Git repository')
    def commit(value):
        if not isinstance(value, str) or not value or value.startswith('-') or '\x00' in value:
            raise TargetRefused('Invalid revision')
        return git_bytes(root, 'rev-parse', '--verify', '--end-of-options', value + '^{commit}').decode('ascii').strip()
    if base is None and mode == 'diff':
        base = _default_base(root, dirty, revision)
    base_sha = commit(base or 'HEAD') if mode == 'diff' or base is not None or head is not None else None
    head_sha = commit(head) if head is not None else None
    remote = git_bytes(root, 'config', '--get', 'remote.origin.url', optional=True) if kind == 'git' else None
    return {'root': str(root), 'repoKey': sha256_hex(canonical_json([str(root), os.fsdecode(remote or b'').strip()]))[:24],
            'kind': kind, 'revision': revision, 'dirty': dirty, 'base': base_sha, 'head': head_sha, 'scope': scope or []}

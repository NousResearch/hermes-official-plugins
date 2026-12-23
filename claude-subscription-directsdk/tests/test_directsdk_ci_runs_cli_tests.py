"""Every test file that skips without Claude Code is run by evals/ci.sh on the pinned binary.

The plain suite runs where no Claude Code is installed, so a file that skips without one runs only if evals/ci.sh
names it. Four session files (cache_ttl, not_typed, rate_limit, route) were left out of that list, and no CI run
exercised them on any system."""
import glob
from pathlib import Path
import re

PLUGIN = Path(__file__).resolve().parents[1]
MARK = re.compile(r"reason=['\"]needs the Claude Code CLI")  # the skip a file without Claude Code takes


def needing_the_cli():
    return {p.relative_to(PLUGIN).as_posix() for p in (PLUGIN / 'tests').glob('test_*.py') if MARK.search(p.read_text(encoding='utf-8'))}


def run_by_ci():
    """The test paths (globs expanded) of evals/ci.sh's pytest command that names the pinned Claude Code."""
    text = (PLUGIN / 'evals' / 'ci.sh').read_text(encoding='utf-8').replace('\\\n', ' ')
    commands = [line for line in text.splitlines() if 'CLAUDE_CODE_BIN="$claude"' in line and 'pytest' in line]
    assert len(commands) == 1, commands
    paths = set()
    for word in re.findall(r'tests/\S+\.py', commands[0]):
        found = glob.glob(word, root_dir=PLUGIN)
        assert found, f'{word} names no file'
        paths.update(Path(f).as_posix() for f in found)
    return paths


def test_every_file_that_needs_claude_code_runs_in_ci():
    needed = needing_the_cli()
    assert len(needed) >= 17, sorted(needed)
    assert sorted(needed - run_by_ci()) == []


def test_ci_and_the_bench_start_no_background_refresh_or_update():
    """Main's 0.5.8 refreshes model facts and updates Claude Code in the background; neither may touch a pinned binary
    from a CI run or the bench (the suite itself is covered by the conftest)."""
    assert 'export _CLAUDE_DIRECTSDK_NO_BACKGROUND=1' in (PLUGIN / 'evals' / 'ci.sh').read_text(encoding='utf-8')
    bench = (PLUGIN / 'evals' / 'directsdk_session_bench.py').read_text(encoding='utf-8')
    assert "os.environ.setdefault('_CLAUDE_DIRECTSDK_NO_BACKGROUND', '1')" in bench

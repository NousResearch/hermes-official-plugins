"""Pinned native routes; a loopback gateway needs explicit long-context selection."""
import re

CONTEXT_WINDOWS = {
    'claude-sonnet-5-6': 1_000_000,
    'claude-sonnet-5-5': 1_000_000,
    'claude-sonnet-5': 1_000_000,
    'claude-haiku-5-5': 1_000_000,
    'claude-haiku-4-5-20251001': 200_000,
    'claude-opus-5-6': 1_000_000,
    'claude-opus-5-5': 1_000_000,
    'claude-opus-5': 1_000_000,
    'claude-opus-4-8': 1_000_000,
    'claude-fable-5-2': 1_000_000,
    'claude-fable-5-1': 1_000_000,
    'claude-mythos-5-2': 1_000_000,
    'claude-mythos-5-1': 1_000_000,
}
# Models Anthropic grants per organization (Mythos: verified organizations only,
# https://platform.claude.com/docs/en/models/mythos-5-1/overview and .../mythos-5-2/overview). They are pinned for their window,
# thinking policy and capabilities like any route, but the picker lists one only when the account's
# own picker offers it: never appended from this table, never in the static fallback list.
ACCESS_GATED = frozenset({'claude-mythos-5-1', 'claude-mythos-5-2'})
# Families that 400 on ``thinking: {"type": "disabled"}`` (the same contract Hermes core keeps
# in agent/anthropic_adapter.py). A caller's disable is omitted for them, which beats a dead
# request. That does not turn thinking off, so request_body asks for the lowest effort instead
# (`output_config.effort: low`, then `--effort low`): without it a reasoning-off request carries no
# effort and the model thinks at native's default. Opus 5.5 joined Fable: the docs say thinking
# cannot be turned off there and the API answers the disable with the same 400 (#22). Plain Opus 5
# still accepts it, so the entry is the full `claude-opus-5-5` prefix. Sonnet 5.5 rejects the
# disable too (its lowest setting is `between_tools`); plain Sonnet 5 still accepts it. The docs
# say thinking cannot be turned off on Haiku 5.5 either; Haiku 4.5 still accepts the disable.
# Mythos 5.1 documents thinking as "Adaptive (always on)", its picker row says supportsThinkingOff:
# false, and the disable 400s live. Mythos 5 keeps Fable 5's always-on thinking (the 5.1 migration
# guide), so the entry is the family, as in core. Opus 5.6 and Sonnet 5.6 reject both `disabled` and
# `between_tools` (their migration guides: thinking can't be turned off), so each takes its full id.
MANDATORY_THINKING = ('claude-fable', 'claude-opus-5-6', 'claude-sonnet-5-6', 'claude-opus-5-5', 'claude-sonnet-5-5', 'claude-haiku-5-5', 'claude-mythos')
ALIASES = {
    'sonnet': 'claude-sonnet-5-6',
    'haiku': 'claude-haiku-5-5',
    'claude-haiku-4-5': 'claude-haiku-4-5-20251001',
    'opus': 'claude-opus-5-6',
    'fable': 'claude-fable-5-2',
}
# Haiku 4.5 rejects `thinking: {'type': 'adaptive'}` with a 400 upstream; its effort signal
# still applies. Unknown routes keep adaptive so future models are not silently downgraded.
NO_ADAPTIVE_THINKING = frozenset({'claude-haiku-4-5-20251001'})


def _route_base(base):
    """The catalogued id a short name points at, or the name unchanged when it points at none.

    `sonnet-5-5` and `sonnet-5.5` both name `claude-sonnet-5-5`; without this they are sent to the
    CLI as typed and the CLI 404s. A name that matches nothing is returned as typed, so an unknown
    route still reaches the CLI and fails there instead of being guessed at.
    """
    if base in ALIASES or base in CONTEXT_WINDOWS:
        return base
    dotted = base.replace('.', '-')
    if dotted != base:
        return _route_base(dotted)
    # Hermes core may hand us an OpenRouter-style canonical id (`anthropic/claude-sonnet-5`) even
    # when the config names the plain route. The CLI only knows the bare id; passing the vendor
    # prefix through 404s, and a 404 consumes the one admission so every retry is denied (#377).
    # Only strip a vendor we recognise; an unrelated `a/b` name is left for the CLI to reject.
    if '/' in base:
        vendor, _, short = base.partition('/')
        if vendor in ('anthropic', 'openrouter') and short:
            return _route_base(short)
    without_vendor = base.removeprefix('claude-')
    # `haiku-4-5` names the `claude-haiku-4-5` alias, not a pinned id, so check both tables.
    if 'claude-' + without_vendor in CONTEXT_WINDOWS or 'claude-' + without_vendor in ALIASES:
        return 'claude-' + without_vendor
    return base


# The family aliases whose target the installed Claude Code decides (cli_facts); every other short name is pinned.
FAMILY_ALIASES = ('opus', 'sonnet', 'haiku', 'fable')
# What a Claude model id the CLI resolves an alias to looks like (`claude-opus-5-5`, `claude-haiku-4-5-20251001`).
CLAUDE_MODEL_ID = re.compile(r'claude-[a-z0-9]+(?:-[a-z0-9]+)*')


def family_target(alias, facts):
    """The model the installed CLI's ``facts`` resolve a family ``alias`` to, or None (not a family alias, not a
    Claude model id, or an access-gated model: those keep the pinned target)."""
    target = ((facts or {}).get('aliases') or {}).get(alias) if alias in FAMILY_ALIASES else None
    if not isinstance(target, str) or not CLAUDE_MODEL_ID.fullmatch(target) or target in ACCESS_GATED:
        return None
    return target


# `claude-<family>-<major>[-<minor>][-<yyyymmdd>]`: `claude-opus-5-5`, `claude-opus-5`, `claude-haiku-4-5-20251001`.
_VERSIONED_ID = re.compile(r'claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?')


def _family_version(model):
    """``(family, (major, minor))`` of a versioned Claude model id, or None."""
    match = _VERSIONED_ID.fullmatch(model)
    return (match.group(1), (int(match.group(2)), int(match.group(3) or 0))) if match else None


def _newest_pinned():
    """Each family's newest pinned model: ``{family: ((major, minor), window)}``, read from CONTEXT_WINDOWS."""
    newest = {}
    for model, window in CONTEXT_WINDOWS.items():
        parsed = _family_version(model)
        if parsed and (parsed[0] not in newest or parsed[1] > newest[parsed[0]][0]):
            newest[parsed[0]] = (parsed[1], window)
    return newest


NEWEST_PINNED = _newest_pinned()


def no_long_context(facts):
    """Models the API refused a 1M window for (recorded by the request path, cli_facts.record_no_long_context;
    expired after a week and cleared by a new plugin version when read)."""
    refused = (facts or {}).get('no_1m') or ()
    return frozenset(model for model in refused if isinstance(model, str))


def context_window(canonical, facts=None):
    """The window a canonical model id runs at, or None for Claude Code's 200K default.

    The pinned window; else, for a model the table does not pin, 1M when its family's newest pinned model is 1M
    and it is at least as new (a new Opus, Sonnet, Fable or Mythos is long-context like the one before it, so it
    needs no pin), unless the API refused that model's 1M window before (``facts``' ``no_1m``). Older unpinned
    models (Opus 4.6 in the picker) and families whose newest pinned model is 200K keep the default."""
    if canonical in CONTEXT_WINDOWS:
        return CONTEXT_WINDOWS[canonical]
    parsed = _family_version(canonical)
    newest = NEWEST_PINNED.get(parsed[0]) if parsed else None
    if newest and newest[1] == 1_000_000 and parsed[1] >= newest[0] and canonical not in no_long_context(facts):
        return 1_000_000
    return None


def inferred_long_context(canonical, facts=None):
    """Whether ``canonical`` runs at 1M by the family rule rather than a pin."""
    return canonical not in CONTEXT_WINDOWS and context_window(canonical, facts) == 1_000_000


def _canonical(model, facts=None):
    """The model id ``model`` names: a family alias follows the installed Claude Code (``facts``, see cli_facts)
    when it has answered for that alias (never onto an access-gated model), else the pinned ALIASES."""
    base = _route_base(model.removesuffix('[1m]'))
    target = family_target(base, facts)
    return target or ALIASES.get(base, base), target is not None


def native_model(model, facts=None):
    # A short name that names a pinned route must land on it. `sonnet` does, but `sonnet-5-5` and
    # `sonnet-5.5` do not: they miss ALIASES, so the route is sent to the CLI verbatim and the CLI
    # answers 404. A 404 is a hard failure, so Hermes abandons the provider and falls back.
    # An alias goes where the installed CLI resolves it (an older CLI never gets a model it predates).
    canonical, from_cli = _canonical(model, facts)
    if canonical not in CONTEXT_WINDOWS and canonical in no_long_context(facts):
        # The API refused this model's 1M window: bare at 200K, before any `[1m]` the caller or a saved selection
        # (`claude-opus-5-7[1m]`, `opus[1m]`) asks for.
        return canonical
    window = context_window(canonical, facts)
    if window == 1_000_000:
        return canonical + '[1m]'
    if window == 200_000:
        if model.endswith('[1m]'):
            raise ValueError('Haiku 4.5 does not support a 1M context window')
        return canonical
    if from_cli:
        # An unpinned model the CLI's alias names: sent bare (200K) unless the caller asked for [1m] itself.
        return canonical + ('[1m]' if model.endswith('[1m]') else '')
    return model


# Leading words of other vendors' model ids. The guard below refuses only these, so a Claude id no table
# names yet (a new family, a new alias the CLI starts advertising) still reaches native.
FOREIGN_FAMILIES = frozenset({
    'gpt', 'chatgpt', 'gemini', 'gemma', 'llama', 'codellama', 'mistral', 'mixtral', 'codestral', 'devstral',
    'magistral', 'ministral', 'pixtral', 'deepseek', 'grok', 'qwen', 'qwq', 'kimi', 'glm', 'minimax', 'nemotron'})
FOREIGN_VENDORS = frozenset({
    'openai', 'google', 'meta-llama', 'mistralai', 'x-ai', 'xai', 'deepseek', 'qwen', 'moonshotai', 'z-ai',
    'zhipuai', 'minimax', 'microsoft', 'nvidia', 'cohere', 'perplexity', 'amazon', 'ai21'})


def names_foreign_model(model):
    """Whether a requested id is clearly another vendor's model (`gpt-5.1`, `o3`, `google/gemini-3-pro`).

    Native has no route for one, so it would spawn, send the turn upstream and get a 404. A deny rule, so it
    cannot refuse a Claude id: anything containing `claude` or an alias is never foreign, and an id whose
    first word is not a listed vendor's (`lyric`, `unqualified-future-model`) passes as today.
    """
    base = model.strip().casefold().removesuffix('[1m]')
    if 'claude' in base or base in ALIASES:
        return False
    vendor, slash, short = base.partition('/')
    if slash and vendor in FOREIGN_VENDORS:
        return True
    word = (short if slash else base).replace('.', '-').split('-', 1)[0]
    # A version may be glued to the family (`qwen3`); OpenAI's reasoning ids are `o` and a digit (`o3`, `o4-mini`).
    return word.rstrip('0123456789') in FOREIGN_FAMILIES or (word[:1] == 'o' and word[1:].isdigit())


def _installed_row(canonical, facts):
    """The installed CLI's thinking facts for a model the pinned table does not know, else None. For a pinned model
    (or a family the table marks mandatory-thinking) the table wins: it never sends `disabled` to a model it knows
    400s on it, whatever a picker row says."""
    if canonical in CONTEXT_WINDOWS or canonical.startswith(MANDATORY_THINKING) or canonical in NO_ADAPTIVE_THINKING:
        return None
    row = ((facts or {}).get('models') or {}).get(canonical)
    return row if isinstance(row, dict) else None


def _effort_row(canonical, facts):
    row = ((facts or {}).get('models') or {}).get(canonical)
    return row if isinstance(row, dict) else {}


def accepts_thinking_disable(model, facts=None):
    # Same tolerance as supports_adaptive_thinking: an absent model still reaches `model is required`.
    canonical = _canonical(model, facts)[0] if isinstance(model, str) else ''
    row = _installed_row(canonical, facts)
    if row is not None:
        return row.get('thinking_off') is True
    return not canonical.startswith(MANDATORY_THINKING)


def supports_adaptive_thinking(model, facts=None):
    # Body assembly precedes model validation, so an absent or invalid route answers True
    # and still reaches the existing `model is required` error.
    canonical = _canonical(model, facts)[0] if isinstance(model, str) else ''
    row = _installed_row(canonical, facts)
    if row is not None:
        return row.get('adaptive') is True
    return canonical not in NO_ADAPTIVE_THINKING


EFFORT_ORDER = ('low', 'medium', 'high', 'xhigh', 'max')


def supported_effort(model, effort, facts=None):
    """``effort``, or the highest level the installed CLI lists for this model below it (Opus 4.6 has no
    `xhigh`). Unchanged when the CLI lists no levels for the model or the level is unknown."""
    canonical = _canonical(model, facts)[0] if isinstance(model, str) else ''
    levels = _effort_row(canonical, facts).get('efforts')  # effort levels are the CLI's, pinned or not
    if not levels or effort in levels or effort not in EFFORT_ORDER:
        return effort
    lower = [level for level in EFFORT_ORDER[:EFFORT_ORDER.index(effort)] if level in levels]
    return lower[-1] if lower else next((level for level in EFFORT_ORDER if level in levels), effort)


MODEL_METADATA = {
    native_model(model): {'canonical_model': model, 'context_window': window}
    for model, window in CONTEXT_WINDOWS.items()
}
# The routes every account may be offered: the static fallback picker and the rows discovery appends
# when the live picker omits them. Access-gated models come only from the account's own picker.
PICKER_ROUTES = tuple(route for route, meta in MODEL_METADATA.items() if meta['canonical_model'] not in ACCESS_GATED)


def _session_ids(canonical):
    """Every id a session may carry for a pinned route: core looks capabilities up by exact id."""
    aliases = [alias for alias, target in ALIASES.items() if target == canonical]
    ids = {canonical, native_model(canonical), *aliases}
    if CONTEXT_WINDOWS[canonical] == 1_000_000:
        ids.update(alias + '[1m]' for alias in aliases)
    return ids


# Declared with the window: a declared model without one falls to core's 200K unknown-model
# default in the capability lookup (dashboard model info). Unpinned ids keep the catalog path.
MODEL_CAPABILITIES = {
    model_id: {'supports_vision': True, 'context_window': window}
    for canonical, window in CONTEXT_WINDOWS.items()
    for model_id in _session_ids(canonical)
}


def capabilities(facts=None):
    """MODEL_CAPABILITIES as the installed CLI's ``facts`` (the process snapshot) resolve the family aliases, so
    core's capability lookup for `opus` / `opus[1m]` reports the window the profile and the route use: the pinned
    window when the alias lands on a pinned model, 200K for `opus` and nothing for `opus[1m]` when it lands on an
    unpinned one (as for any unpinned id)."""
    caps = dict(MODEL_CAPABILITIES)
    # A model the CLI lists (its ids, whether or not its row carried thinking flags) that runs at 1M by the family
    # rule is declared like a pinned 1M one.
    for model in (facts or {}).get('listed') or (facts or {}).get('models') or ():
        if inferred_long_context(model, facts):
            for model_id in (model, model + '[1m]'):
                caps[model_id] = {'supports_vision': True, 'context_window': 1_000_000}
    for alias in FAMILY_ALIASES:
        target = family_target(alias, facts)
        if target is None:
            continue
        caps.pop(alias, None)
        caps.pop(alias + '[1m]', None)
        window = context_window(target, facts)
        caps[alias] = {'supports_vision': True, 'context_window': window or 200_000}
        if window == 1_000_000:
            caps[alias + '[1m]'] = {'supports_vision': True, 'context_window': window}
    return caps

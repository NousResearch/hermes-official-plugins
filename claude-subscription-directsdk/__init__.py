"""Claude Subscription DirectSDK (Experimental) — standalone Hermes model-provider registration."""
from datetime import datetime, timezone
import logging
import os
import shutil

from providers import register_provider
from providers.base import ProviderProfile

# Dual import: the Hermes loader imports this directory as a package; the flat test path does not.
try:
    from .model_catalog import ALIASES, MODEL_METADATA, PICKER_ROUTES, capabilities, context_window, native_model
    from .directsdk_setup import _resolve, missing_hint
    from .extra_usage import usage_percent as _percent, window_percent as _window_percent
    # Resolve once at module import: plugin re-discovery can evict this package from sys.modules,
    # and a lazy relative import inside a method then fails as "No module named 'directsdk'".
    from . import directsdk as _directsdk
    from . import directsdk_setup as _directsdk_setup
    from . import login_pool as _login_pool
    from . import cli_update as _cli_update
except ImportError:
    from model_catalog import ALIASES, MODEL_METADATA, PICKER_ROUTES, capabilities, context_window, native_model
    from directsdk_setup import _resolve, missing_hint
    from extra_usage import usage_percent as _percent, window_percent as _window_percent
    import directsdk as _directsdk
    import directsdk_setup as _directsdk_setup
    import login_pool as _login_pool
    import cli_update as _cli_update

logger = logging.getLogger(__name__)

# Core checks `process_command` with a PATH-only `shutil.which` before this plugin is asked, so a CLI found only in
# an install prefix is handed over as its absolute path; a PATH hit keeps the bare name and follows PATH.
# No `--version` probe here: Hermes loads plugins while it is starting, and the probe's scrub would import its child-env
# rules before the providers are known, which leaves their keys unblocked for the whole process.
_found = _resolve(None, os.environ, probe=False)
_process_command = 'claude' if _found is None or shutil.which('claude') else _found[0]
# The first read: this freezes the process's one snapshot (installed_facts), the pinned table when no CLI resolves now.
# The requests, the context window, the /model aliases and the capabilities below all read it.
try:
    _facts_at_start = _directsdk_setup.installed_facts(refresh=False)
except Exception:  # never fail the provider's registration over the facts file
    _facts_at_start = None


# A `limits[]` kind maps to a fixed label; a model-scoped limit reads "<model> week" (Fable's own
# weekly limit); any other kind keeps its raw name so a new limit still shows.
LIMIT_LABELS = {'session': 'Current session', 'weekly_all': 'Current week'}
# The older top-level windows, for a response without `limits` (core's Anthropic fetcher reads these).
LEGACY_WINDOWS = (('five_hour', 'Current session'), ('seven_day', 'Current week'),
                  ('seven_day_opus', 'Opus week'), ('seven_day_sonnet', 'Sonnet week'))
# The legacy windows that cap one model family, as core's Anthropic fetcher marks them.
LEGACY_MODEL_WINDOWS = frozenset({'seven_day_opus', 'seven_day_sonnet'})


def _window(model_only=False, **fields):
    """A /usage window; ``model_only`` marks one that caps a single model family (scope ``model``), so core never
    reads it as the whole login used up (#985). A core before ``AccountUsageWindow.scope`` gets the window as is."""
    from agent.account_usage import AccountUsageWindow
    if model_only and 'scope' in getattr(AccountUsageWindow, '__dataclass_fields__', {}):
        fields['scope'] = 'model'
    return AccountUsageWindow(**fields)


def _reset_at(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _money(value):
    """``{amount_minor, currency, exponent}`` -> ``"12.34 USD"``; anything else -> None."""
    if not isinstance(value, dict):
        return None
    minor, exponent = value.get('amount_minor'), value.get('exponent', 2)
    if _percent(minor) is None or isinstance(exponent, bool) or not isinstance(exponent, int) or not 0 <= exponent <= 6:
        return None
    return f"{minor / 10 ** exponent:.{exponent}f} {value.get('currency') or 'USD'}"


def _usage_details(payload, windows):
    """Extra usage, spend, per-surface and per-model lines; shown whatever shape the windows came in."""
    details = []
    extra = payload.get('extra_usage') if isinstance(payload.get('extra_usage'), dict) else None
    if extra is not None:
        spent, cap = _percent(extra.get('used_credits')), _percent(extra.get('monthly_limit'))
        currency = extra.get('currency') or 'USD'
        if not extra.get('is_enabled'):
            reason = extra.get('disabled_reason')
            details.append('Extra usage: off' + (f' ({reason})' if isinstance(reason, str) and reason else ''))
        elif spent is not None and cap is not None:
            details.append(f'Extra usage: {spent:.2f} / {cap:.2f} {currency}')
        else:
            details.append('Extra usage: on' + (f', {spent:.2f} {currency} used' if spent is not None else ''))
    spend = payload.get('spend') if isinstance(payload.get('spend'), dict) else {}
    used, limit = _money(spend.get('used')), _money(spend.get('limit'))
    if used:
        details.append(f'Usage credits spent: {used}' + (f' of {limit}' if limit else ''))
    breakdown = payload.get('seven_day_breakdown') if isinstance(payload.get('seven_day_breakdown'), dict) else {}
    rows = breakdown.get('rows') if isinstance(breakdown.get('rows'), list) else []
    rows = [row for row in rows if isinstance(row, dict)]
    shares = [f"{row.get('display_name') or row.get('key')} {round(_percent(row.get('percent')))}%"
              for row in rows if _percent(row.get('percent')) is not None]
    if shares:
        details.append('This week by surface: ' + ', '.join(shares))
    # get_usage's model_scoped utilization is a 0-100 percent, like limits[].percent (Fable 0 / 0 on 2.1.319).
    shown = {window.label for window in windows}
    for row in payload.get('model_scoped') if isinstance(payload.get('model_scoped'), list) else ():
        name = row.get('display_name') if isinstance(row, dict) else None
        if isinstance(name, str) and name and f'{name} week' not in shown:
            windows.append(_window(True, label=f'{name} week', used_percent=_percent(row.get('utilization')),
                                   reset_at=_reset_at(row.get('resets_at'))))
    return details


def usage_windows(payload):
    """Plan-limits body (Claude Code's `get_usage` `rate_limits`, the `/api/oauth/usage` shape) -> (windows, detail lines). Untrusted shapes degrade, never raise."""
    limits = payload.get('limits')
    limits = [entry for entry in limits if isinstance(entry, dict)] if isinstance(limits, list) else []
    windows = []
    for entry in limits:
        kind = entry.get('kind')
        scope = entry.get('scope') if isinstance(entry.get('scope'), dict) else {}
        model = scope.get('model') if isinstance(scope.get('model'), dict) else {}
        name = model.get('display_name')
        label = (LIMIT_LABELS.get(kind) if isinstance(kind, str) else None) or (
            f'{name} week' if isinstance(name, str) and name else str(kind or 'unknown'))
        windows.append(_window(bool(model), label=label, used_percent=_percent(entry.get('percent')),
                               reset_at=_reset_at(entry.get('resets_at'))))
    if not limits:
        for key, label in LEGACY_WINDOWS:
            window = payload.get(key)
            used = _window_percent(window)
            if used is not None:
                windows.append(_window(key in LEGACY_MODEL_WINDOWS, label=label, used_percent=used,
                                       reset_at=_reset_at(window.get('resets_at'))))
    return windows, _usage_details(payload, windows)


def reported_windows(windows):
    """``extra_usage.last_windows`` rows as /usage windows, labelled and scoped like ``get_usage``'s."""
    return [_window(name in LEGACY_MODEL_WINDOWS, label=label, used_percent=windows[name][0],
                    reset_at=datetime.fromtimestamp(windows[name][1], timezone.utc))
            for name, label in LEGACY_WINDOWS if name in windows]


def _client_command(kwargs):
    """The command a client built from ``kwargs`` runs (``directsdk.Client``: command + args), or None for its default."""
    command = kwargs.get('command')
    if not command:
        return None
    return ([command] if isinstance(command, str) else list(command)) + list(kwargs.get('args') or [])


def _delegated_child(cache_scope_id):
    """Whether core stamped this request's cache scope as one a parent's delegated children share (``sub_<hash>``)."""
    try:
        from agent.prompt_cache_scope import is_sibling_cache_scope
    except ImportError:  # a core without the helper mints the same prefix
        return isinstance(cache_scope_id, str) and cache_scope_id.startswith('sub_')
    return is_sibling_cache_scope(cache_scope_id)


class ClaudeOAuthDirectSDKProfile(ProviderProfile):
    model_metadata = MODEL_METADATA

    def get_model_context_length(self, model):
        # An alias answers for the model the installed Claude Code resolves it to: the process's frozen snapshot, which
        # the requests read too, so the window and the route always agree (a stat-only read, no spawn).
        facts = _directsdk_setup.installed_facts(refresh=False)
        route = native_model(model, facts)
        # Pinned, or a newer model of a long-context family (model_catalog.context_window): the route carries [1m].
        pinned = self.model_metadata.get(route, {}).get('context_window') or (
            context_window(route.removesuffix('[1m]'), facts) if route.endswith('[1m]') else None)
        # Unpinned: behind the relay native Claude Code runs a plain id within its 200K default, and
        # Hermes' own family guess (claude-opus-5-5 -> 1M before it was pinned) would outgrow that.
        # A [1m] id stays unreported: no Hermes guess exceeds the 1M native budget, nor is it promised.
        return pinned or (None if route.endswith('[1m]') else 200_000)

    def get_usage_cost(self, model, usage):
        from decimal import Decimal, InvalidOperation
        from agent.usage_pricing import CostResult

        native = (usage.raw_usage or {}).get('native_cost') or {}
        unknown = CostResult(amount_usd=None, status='unknown', source='none', label='n/a',
                             notes=('native final list-price accounting unavailable; subscription invoice unknown',))
        amount = native.get('total_cost_usd')
        models = native.get('modelUsage') or {}
        if isinstance(amount, bool) or not models or any(row.get('costBasis') != 'list' for row in models.values()):
            return unknown
        try:
            amount = Decimal(str(amount))
        except InvalidOperation:
            return unknown
        if not amount.is_finite() or amount < 0:
            return unknown
        # Subscription-included (Claude Max): out-of-pocket is $0, and `amount` is native's
        # LIST-PRICE equivalent — an allowance gauge, never an invoice. It rides
        # `list_price_usd` so spend consumers summing amount_usd stay truthful.
        included_notes = ('subscription-included (Claude Max); list_price_usd is the native API '
                          'list-price equivalent, not an invoice',)
        try:
            return CostResult(amount_usd=Decimal(0), status='included', source='subscription_included',
                              label='included', list_price_usd=amount, notes=included_notes)
        except TypeError:
            # Older core CostResult lacks list_price_usd: still included/$0, gauge dropped.
            return CostResult(amount_usd=Decimal(0), status='included', source='subscription_included',
                              label='included', notes=included_notes)

    def create_client(self, **client_kwargs):
        # First real use in this process: a plugin version this profile has not seen updates Claude Code once,
        # in the background (cli_update).
        _cli_update.maybe_update(_client_command(client_kwargs), client_kwargs.get('env'))
        return _directsdk.Client(**client_kwargs)

    def fetch_models(self, **kwargs):
        # No HTTP /models endpoint: the account's own picker (CLI `initialize` handshake) is the
        # live list for /model, the Desktop picker and `hermes model`; None degrades to the catalog.
        rows = self.discover_models(**kwargs)
        return [row["id"] for row in rows] if rows else None

    def setup_status(self, **kwargs):
        return _directsdk_setup.setup_status(**kwargs)

    # Read by cores that have these seams; older ones never call them. All three stay subprocess-free: sign-in hints
    # and picker rows are built on the gateway's event loop.
    def missing_command_hint(self):
        return _directsdk_setup.INSTALL_STEP

    def login_env(self):
        config_dir = _directsdk_setup.profile_login_dir()
        return {'CLAUDE_CONFIG_DIR': config_dir} if config_dir else {}

    def external_auth_evidence(self):
        return _directsdk_setup.login_evidence()

    def discover_models(self, **kwargs):
        rows = _directsdk_setup.discover_models(**kwargs)
        _cli_update.maybe_update(kwargs.get('command'), kwargs.get('env'))
        return rows

    def build_api_kwargs_extras(self, *, reasoning_config=None, **context):
        extra = {'reasoning': dict(reasoning_config)} if reasoning_config else {}
        # Hermes' auxiliary calls (call_llm: compression summaries, titles) reach this hook without the
        # conversation context its chat path always passes (session_id). Mark them so the client can skip
        # a message cache write that no later request would read.
        auxiliary = context.get('task') is not None or 'session_id' not in context
        top = {'hermes_auxiliary': True} if auxiliary else {}
        # A delegated child never uses the 1h cache tier in core (``_apply_child_cache_ttl``), but core can only
        # clamp the markers it builds, and here native places them: a `claude -p` turn is Claude Code's main
        # conversation, which asks for one hour on a subscription. Say 5m for the child's requests.
        if _delegated_child(context.get('cache_scope_id')):
            top['hermes_cache_ttl'] = '5m'
        return extra, top

    def fetch_account_usage(self, *, base_url=None, api_key=None):
        """`/usage` plan limits, asked of Claude Code itself; every failure is an `Unavailable:` line, never a raise."""
        from agent.account_usage import AccountUsageSnapshot
        # The pooled login core is on for this profile (`api_key`), so /usage shows that account's windows.
        login = _directsdk_setup.pool_login(api_key)
        limits, reason = _directsdk_setup.fetch_usage(login=login)
        source, fetched_at = 'claude_code_get_usage', datetime.now(timezone.utc)
        windows, details = usage_windows(limits) if limits is not None else ((), ())
        if limits is None and reason == _directsdk_setup.TOKEN_LOGIN_USAGE:
            # Claude Code withholds a token login's limits here but reports them with every reply (#1096).
            last = _directsdk_setup.last_reported_windows(login)
            if last is None:
                reason += '. In a chat, /usage shows the limits that came with the last reply'
            else:
                source, reason, fetched_at = 'claude_code_rate_limit_event', None, datetime.fromtimestamp(last[0], timezone.utc)
                windows, details = reported_windows(last[1]), (f'As of {fetched_at.astimezone():%Y-%m-%d %H:%M}, from the last reply',)
        return AccountUsageSnapshot(provider=self.name, source=source, fetched_at=fetched_at,
                                    title='Claude plan limits', windows=tuple(windows), details=tuple(details),
                                    unavailable_reason=reason)


# The server's 400 when it bills a request to extra usage the account cannot draw (P#296; Team/Enterprise
# "Ask your workspace admin", individual plans "Add more at claude.ai/settings/usage").
THIRD_PARTY_EXTRA_USAGE = 'third-party apps now draw from'


def _plan_limit(message):
    # A plan limit is per login: core rotates to the next pooled login first (billing benches this one until the
    # error's reset), then the user's fallback_providers serve the turn with core's "Provider fallback" notice, whose
    # detail is this message (reset time first, so the notice's cut keeps it). No usage_window flag: core reads it as
    # "never switch providers". With no fallback configured the reply is this message.
    return {'reason': 'billing', 'retryable': False, 'should_rotate_credential': True, 'should_fallback': True,
            'error_context': {'display_message': message}}


def classify_api_error(error, **_):
    # Hermes' stale-call watchdog stops a hung call through Client.cancel(), so its kill comes back as our cancel
    # error, which Hermes would retry as unknown: classify it as the timeout it is. A user interrupt never arrives
    # as this error; Hermes marks its request cancelled first, drops ours and raises InterruptedError.
    if isinstance(error, RuntimeError) and (str(error) == 'Claude request cancelled'
                                            or type(error).__name__ == 'SlotCapacityCancelled'):
        return {'reason': 'timeout'}
    if type(error).__name__ == 'ClaudeUpstreamConfigError':
        # The profile's gateway setting is wrong: no retry fixes it, and no provider switch should hide it.
        return {'reason': 'format_error', 'retryable': False, 'should_fallback': False}
    if type(error).__name__ == 'ClaudeExtraUsageBlocked':
        return _plan_limit(str(error))
    if type(error).__name__ == 'ClaudeAPIError' and THIRD_PARTY_EXTRA_USAGE in str(error).lower():
        return _plan_limit(
            'Claude refused this request and would bill it to extra usage ("Third-party apps now draw from your '
            'extra usage"), which this account cannot draw now. Claude Code runs as `hermes-agent` for this '
            'provider. Check the plan and extra-usage settings at https://claude.ai/settings/usage (on Team or '
            f'Enterprise, your workspace admin controls them). Upstream said: {str(error)[:400]}')
    # A request refused before Claude Code starts fails the same way on every retry; another provider may serve it.
    # Matched by class name: the plugin can load as a package or as top-level modules, so the class may be either copy.
    if type(error).__name__ == 'ClaudeModelNotFound':
        # Another vendor's model id: no retry serves it here, and the configured fallback may.
        return {'reason': 'model_not_found', 'retryable': False, 'should_fallback': True}
    if type(error).__name__ == 'RequestRejected':
        return {'reason': 'format_error', 'retryable': False, 'should_fallback': True}
    # No Claude Code or no login where native runs: a retry cannot fix it. The user's configured fallback_providers
    # (and first the next pooled login) stay available: core switches with a visible "Provider fallback" notice, and
    # with no fallback configured the turn ends on the install/sign-in sentence. Matched by name: the Hermes loader
    # and the flat test path import directsdk as two different modules. `display_message` is the chat's whole reply
    # on a core that shows a provider's own sentence: the exact command for this profile's login.
    if type(error).__name__ == 'ClaudeCodeLoggedOut':
        # reason=auth + rotation: a pooled login that is signed out (or a Console key, #658) leaves rotation and the
        # next healthy login serves the turn (#441/#37); with none left, the fallback chain does.
        return {'reason': 'auth', 'retryable': False, 'should_rotate_credential': True, 'should_fallback': True,
                'error_context': {'display_message': getattr(error, 'user_message', None) or str(error)}}
    if type(error).__name__ == 'ClaudeCodeMissing':
        # Host-wide: no retry and no pooled login's health touched; the fallback chain may serve the turn.
        return {'reason': 'auth_permanent', 'retryable': False, 'should_rotate_credential': False,
                'should_fallback': True, 'error_context': {'display_message': str(error)}}

    return None


profile = ClaudeOAuthDirectSDKProfile(
    name='claude-subscription-directsdk-experimental',
    # Short on purpose (#699): pickers render "<label> · <model>" and a narrow one cuts the model id off.
    display_name='Claude Code (subscription)',
    # Picker line: leads with display_name so it matches every sign-in and error message.
    description='Claude Code (subscription), experimental — your Claude Pro/Max plan through your Claude Code login',
    api_mode='chat_completions',
    auth_type='external_process',
    supports_health_check=False,
    # Per-model only: the profile-wide supports_vision would also flip computer_use screenshots
    # for unpinned ids to native, where the executor still treats them as text-only.
    model_capabilities=capabilities(_facts_at_start),
    native_reasoning_details_type='claude-subscription-directsdk-experimental.native_assistant',
    env_vars=(),
    base_url='process://claude-subscription-directsdk-experimental',
    process_command=_process_command,
    process_args=(),
    process_command_env_vars=('CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND',),
    default_aux_model='claude-sonnet-5[1m]',
    # Access-gated models (Mythos) stay out: an account sees one only when its own picker offers it.
    fallback_models=PICKER_ROUTES,
    # Core's /model resolves these before the request reaches the plugin, so they follow the installed Claude Code's
    # own aliases from this process's one snapshot (installed_facts, taken here at import), else the pinned table.
    model_aliases={alias: native_model(alias, _facts_at_start) for alias in
                   {**ALIASES, **((_facts_at_start or {}).get('aliases') or {})}},
    # A dataclass field (Hermes >= 0.21.4), so a method on the subclass would be shadowed by its None default.
    classify_api_error=classify_api_error,
)
# Attribute assignment keeps the plugin loadable on hosts predating this capability.
# Newer hosts use it to avoid buffering a healthy native stream behind a stale-call timer.
profile.supports_streaming = True
# Schema-less json_object is refused (only json_schema maps to native structured output); Hermes drops it up front.
profile.unsupported_response_formats = ('json_object',)
# Sign-in hints (chat replies, cron notices, Desktop's sign-in card) name `<claude> auth login` instead of `hermes auth add`.
profile.login_args = ('auth', 'login')
# `hermes auth add/status` for several Claude logins in this profile's credential pool (#441). A plain attribute
# like the two above; on a core without the external-process pool seam, `add` refuses with what to update.
profile.auth_handler = _login_pool.auth_handler
# Hermes' app runs `claude auth login` (login_args, above) for the user, and adds more accounts by running it with
# this variable set to a fresh folder; `auth_handler("add")` then pools that folder (the `hermes auth add` row).
profile.login_dir_env_var = "CLAUDE_CONFIG_DIR"
# This provider serves Claude Code's login, so Hermes' built-in `anthropic` provider stops borrowing it while the
# plugin is enabled: no second "Claude" entry signed in through it, no requests billed to its extra usage.
profile.serves_cli_logins = ("claude_code",)
# Native places this route's cache markers and picks their 5m/1h tier, so Hermes' payload carries none. Declaring the
# spec they follow puts the process:// route on core's Anthropic clock (a read restarts the tier, the window ends)
# instead of an assumed OpenAI 30-minute renewal on a local host that never ends (hermes-agent#163323). A plain
# attribute like those above: a core that predates it ignores it.
profile.prompt_cache_spec = 'anthropic_spec'
register_provider(profile)

# The provider stays registered when Claude Code is missing so `hermes model` can show the
# install hint; the request path (`directsdk.Client`) refuses with the same message.
if _found is None:
    # Names a pinned CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND that points nowhere, like setup and the refusal do.
    logger.warning("%s: %s", profile.display_name, missing_hint(None, os.environ))

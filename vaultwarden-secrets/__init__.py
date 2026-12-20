"""Vaultwarden secret source + browser-vault login backend for self-hosted estates.

Resolves environment variables from a seat's Vaultwarden vault at process startup
(Bitwarden Secrets Manager replacement), and offers the seat's logins to the core
``browser_vault`` tool as a plugin LoginBackend (``vault.vaultwarden.enabled: true``).

v0.2.0: client-side decryption. Org-collection items are decrypted with the org key
unwrapped via the seat's RSA key (``VW_<SEAT>_USER_KEY``), item keys honoured, NULL item
key falls back to the org key. Anything that does not decrypt to plaintext raises; the
cache is versioned (v0.1.1 entries — which held ciphertext — are ignored and deleted) and
every cached value is re-validated before it is served.

Config (secrets.vaultwarden):
  enabled: true
  seat: HNIC                  # seat name; resolved via seat_map
  seat_map: ~/.hermes/vaultwarden-agents.map   # seat | url | account
  server: http://...          # overrides seat_map url when set
  client_id / client_secret:  # direct creds; else VW_<SEAT>_CLIENT_ID/_SECRET from .env
                              # VW_<SEAT>_USER_KEY (b64, 64 bytes) from .env is required
  override_existing: true
  cache_ttl_seconds: 300      # fresh disk cache TTL; 0 disables fresh reuse
  cache_max_stale_seconds: 86400  # stale last-good window for transport failures only
  env:                        # optional mapped refs: VAR: "cipher" or "cipher/field"
  timeout_seconds: 30

Bulk shape: every cipher whose decrypted name is a valid env-var name becomes an env var;
its value is login.password, else the first custom field, else notes. Mapped refs (env:)
win over bulk claims for the same var.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path

from agent.secret_sources.base import (
    ErrorKind,
    FetchResult,
    SecretSource,
    coerce_float,
    is_valid_env_name,
)

from . import vwcore
from .vwcore import DecryptError, VaultError, assert_plaintext, validate_server_url  # noqa: F401 (re-export)

logger = logging.getLogger(__name__)

__version__ = "0.2.0"

# Cache format marker. Bump when the cached payload's meaning changes; any other value
# (including v0.1.1's unversioned {"at","secrets"} blobs, which held ciphertext) is discarded.
CACHE_FORMAT = "vaultwarden-secrets/plaintext-v2"

_KIND = {
    "config": ErrorKind.NOT_CONFIGURED,
    "auth": ErrorKind.AUTH_FAILED,
    "network": ErrorKind.NETWORK,
    "timeout": ErrorKind.TIMEOUT,
    "rate_limited": ErrorKind.RATE_LIMITED,
    "decrypt": ErrorKind.INTERNAL,
    "shape": ErrorKind.INTERNAL,
}


def _legacy_cache_name(server: str, cid: str, seat: str) -> str:
    return hashlib.sha256(f"{server}|{cid}|{seat}".encode()).hexdigest()[:16] + ".json"


def _cache_name(server: str, cid: str, seat: str) -> str:
    return "v2-" + hashlib.sha256(f"v2|{server}|{cid}|{seat}".encode()).hexdigest()[:16] + ".json"


class VaultwardenSource(SecretSource):
    name = "vaultwarden"
    label = "Vaultwarden (self-hosted)"
    shape = "bulk"
    scheme = "vw"
    override_existing_default = True

    _AUTH_HINT = ("Rotate the seat's API key (Vaultwarden web vault > account settings > security > API key) "
                  "and update VW_<SEAT>_CLIENT_SECRET in the profile .env; if the private key does not "
                  "decrypt, VW_<SEAT>_USER_KEY does not belong to this seat.")
    remediation_hints = {ErrorKind.AUTH_FAILED: _AUTH_HINT, ErrorKind.AUTH_EXPIRED: _AUTH_HINT}

    _SCHEMA_KEYS = frozenset({
        "seat", "seat_map", "server", "client_id", "client_secret",
        "cache_ttl_seconds", "cache_max_stale_seconds", "override_existing",
        "env", "timeout_seconds",
    })

    def __init__(self, ctx=None, transport=None):
        self._ctx = ctx
        self._transport = transport  # tests inject; None -> urllib

    def _effective(self, cfg: dict) -> dict:
        """secrets.<name> merged with plugins.entries.<id>.settings (form wins where set)."""
        cfg = cfg if isinstance(cfg, dict) else {}
        if self._ctx is None:
            return cfg
        merged = dict(cfg)
        for key in self._SCHEMA_KEYS:
            try:
                val = self._ctx.get_config(key)
            except Exception:
                val = None
            if val is not None:
                merged[key] = val
        return merged

    def is_enabled(self, cfg: dict) -> bool:
        return bool(self._effective(cfg).get("enabled"))

    def override_existing(self, cfg: dict) -> bool:
        return bool(self._effective(cfg).get("override_existing", True))

    def fetch_timeout_seconds(self, cfg: dict) -> float:
        return float(self._effective(cfg).get("timeout_seconds", 30))

    def protected_env_vars(self, cfg: dict):
        seat = str(self._effective(cfg).get("seat", "")).upper()
        if not seat:
            return frozenset()
        return frozenset({f"VW_{seat}_CLIENT_ID", f"VW_{seat}_CLIENT_SECRET", f"VW_{seat}_USER_KEY"})

    def config_schema(self) -> dict:
        return {
            "enabled": {"description": "Master switch", "default": False},
            "seat": {"description": "Seat name resolved via seat_map", "default": ""},
            "seat_map": {"description": "Seat map file (seat | url | account)",
                         "default": "~/.hermes/vaultwarden-agents.map"},
            "server": {"description": "Vaultwarden base url (overrides seat_map)", "default": ""},
            "client_id": {"description": "Direct client id (else VW_<SEAT>_CLIENT_ID)", "default": ""},
            "client_secret": {"description": "Direct client secret (else VW_<SEAT>_CLIENT_SECRET)", "default": ""},
            "cache_ttl_seconds": {"description": "Fresh disk cache TTL; 0 disables", "default": 300},
            "cache_max_stale_seconds": {"description": "Stale last-good window on transport failure", "default": 86400},
            "override_existing": {"description": "Vault values overwrite .env/shell values", "default": True},
            "env": {"description": "Mapped refs: VAR -> 'cipher' or 'cipher/field'", "default": {}},
            "timeout_seconds": {"description": "Per-call HTTP timeout", "default": 30},
        }

    def remediation(self, kind, cfg):
        base = super().remediation(kind, cfg)
        if kind == ErrorKind.NOT_CONFIGURED:
            return ("Set secrets.vaultwarden.seat and ensure VW_<SEAT>_CLIENT_ID/_CLIENT_SECRET/_USER_KEY "
                    "are in the profile .env.")
        if kind == ErrorKind.RATE_LIMITED:
            return "Vaultwarden rate-limited the token grant — stagger restarts; retries already applied."
        if kind == ErrorKind.INTERNAL:
            return ("A vault item did not decrypt to plaintext; nothing from this source was applied. "
                    "Check the named cipher in the web vault.")
        return base

    # --- fetch -------------------------------------------------------------
    def fetch(self, cfg: dict, home_path: Path) -> FetchResult:
        cfg = self._effective(cfg)
        result = FetchResult()
        home_path = Path(home_path)
        try:
            seat = vwcore.resolve_seat(cfg, home_path)
        except VaultError as exc:
            return result.fail(str(exc), _KIND.get(exc.kind, ErrorKind.INTERNAL))

        ttl = coerce_float(cfg.get("cache_ttl_seconds", 300), 300.0)
        stale_window = coerce_float(cfg.get("cache_max_stale_seconds", 86400), 86400.0)
        cache_dir = home_path / ".cache" / "vaultwarden-secrets"
        cache_path = cache_dir / _cache_name(seat.server, seat.client_id, seat.name)
        # v0.1.1 cache entries held ciphertext: never read them, remove them.
        self._unlink(cache_dir / _legacy_cache_name(seat.server, seat.client_id, seat.name))
        self._unlink(cache_dir / _legacy_cache_name(seat.server + "/", seat.client_id, seat.name))

        if ttl > 0:
            cached = self._read_cache(cache_path, ttl)
            if cached is not None:
                result.secrets = cached
                return result

        try:
            sync = vwcore.fetch_sync(seat, self._transport)
            ciphers = vwcore.decrypt_vault(sync, seat.user_key)
            del sync
            secrets, warnings = self._map_secrets(ciphers, cfg)
            del ciphers
            for var, val in secrets.items():
                assert_plaintext(val, f"secret {var}")
        except VaultError as exc:
            kind = _KIND.get(exc.kind, ErrorKind.INTERNAL)
            result.fail(str(exc), kind)
            return self._stale_fallback(cache_path, stale_window, kind, result)

        result.secrets = secrets
        result.warnings.extend(warnings)
        self._write_cache(cache_path, secrets)
        return result

    # --- helpers -----------------------------------------------------------
    @staticmethod
    def _value_of(c: dict) -> str:
        login = c.get("login") or {}
        val = login.get("password") or ""
        if not val:
            for f in c.get("fields") or []:
                if f.get("value"):
                    val = f["value"]
                    break
        if not val:
            val = c.get("notes") or ""
        return val

    def _map_secrets(self, ciphers, cfg):
        """``ciphers`` are already decrypted (vwcore.decrypt_cipher output)."""
        cfg = self._effective(cfg)
        secrets, warnings = {}, []
        for c in ciphers:
            name = c.get("name")
            if not name:
                continue
            val = self._value_of(c)
            if not val:
                continue
            if not is_valid_env_name(name):
                warnings.append(f"Skipping cipher {name!r}: not a valid env-var name")
                continue
            secrets[name] = val
        for var, ref in (cfg.get("env") or {}).items():
            cipher, _, field = str(ref).partition("/")
            for c in ciphers:
                if c.get("name") == cipher:
                    login = c.get("login") or {}
                    val = (login.get(field) if field else login.get("password")) or ""
                    if not val:
                        for f in c.get("fields") or []:
                            if field and (f.get("name") == field or str(f.get("type")) == field):
                                val = f.get("value") or ""
                                break
                    if val:
                        secrets[var] = val
                    else:
                        warnings.append(f"Mapped ref {ref!r} resolved to empty; not applied")
                    break
            else:
                warnings.append(f"Mapped ref {ref!r}: cipher {cipher!r} not in vault")
        return secrets, warnings

    @staticmethod
    def _unlink(path: Path):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

    def _load_blob(self, path: Path):
        """Validated cache blob or None. A blob of any other format, or holding any value that is not
        plaintext, is deleted and ignored — the cache can never hand back ciphertext."""
        try:
            blob = json.loads(path.read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            self._unlink(path)
            return None
        ok = (isinstance(blob, dict) and blob.get("format") == CACHE_FORMAT
              and isinstance(blob.get("secrets"), dict) and isinstance(blob.get("at"), (int, float)))
        if ok:
            try:
                for k, v in blob["secrets"].items():
                    assert_plaintext(v, f"cached {k}")
            except DecryptError:
                ok = False
        if not ok:
            self._unlink(path)
            return None
        return blob

    def _read_cache(self, path: Path, ttl: float):
        blob = self._load_blob(path)
        if blob is not None and 0 <= time.time() - float(blob["at"]) <= ttl:
            return dict(blob["secrets"])
        return None

    def _write_cache(self, path: Path, secrets):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump({"format": CACHE_FORMAT, "version": __version__, "at": time.time(),
                           "secrets": secrets}, fh)
            os.replace(tmp, path)
        except OSError:
            pass

    def _stale_fallback(self, cache_path: Path, window: float, kind, result: FetchResult):
        # Stale last-good ONLY for transport failures — never AUTH or DECRYPT (BSM policy).
        if kind in (ErrorKind.NETWORK, ErrorKind.TIMEOUT, ErrorKind.RATE_LIMITED):
            blob = self._load_blob(cache_path)
            if blob is not None:
                age = time.time() - float(blob["at"])
                if 0 <= age <= window:
                    result.secrets = dict(blob["secrets"])
                    result.warnings.append(
                        f"live fetch failed ({result.error}); served stale cache ({int(age)}s old)")
                    result.error = None
                    result.error_kind = None
        return result


def clear_caches(home_path=None):
    if home_path is None:
        try:
            from hermes_constants import get_hermes_home
            home_path = get_hermes_home()
        except Exception:
            home_path = os.environ.get("HERMES_HOME") or "/opt/data"
    d = Path(home_path) / ".cache" / "vaultwarden-secrets"
    try:
        for p in d.glob("*.json"):
            p.unlink()
    except OSError:
        pass


def register(ctx):
    source = VaultwardenSource(ctx)
    ctx.register_secret_source(source)
    reg = getattr(ctx, "register_login_backend", None)
    if reg is None:
        return
    try:
        from .login_backend import VaultwardenLoginBackend
        reg(VaultwardenLoginBackend(source))
    except Exception as exc:  # never let the optional backend break the secret source
        logger.warning("vaultwarden-secrets: login backend not registered (%s)", type(exc).__name__)

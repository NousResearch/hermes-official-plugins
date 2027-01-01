"""One retry with a new access token when Feishu rejects the one the SDK has cached.

lark-oapi keeps the tenant token in a process-wide cache until shortly before its stated end and never drops
it on a rejection. A token revoked early (secret reset, app republished) would fail every call until then.
"""

import io
import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)

# Access token rejected: tenant token, app token, unrecognised token. Same set the official Go SDK retries on.
TOKEN_REJECTED_CODES = frozenset({99991663, 99991664, 99991671})


def call_with_fresh_token(client: Any, call: Callable[..., Any], *args: Any) -> Any:
    """``call(*args)``; when Feishu rejects the cached token, drop it and call once more.

    Safe for sends: a request with a rejected token was never carried out."""
    body = getattr(args[0], "body", None) if args else None
    response = call(*args)
    code = getattr(response, "code", None)
    if code not in TOKEN_REJECTED_CODES:
        return response
    from lark_oapi.core.token import TokenManager

    logger.warning("[Feishu] Access token rejected (code %s); retrying once with a new token", code)
    # The cache interface has no delete. An empty value reads as "no token", so the SDK requests one.
    TokenManager.cache.set(f"self_tenant_token:{client.config.app_id}", "", 0)
    if body is not None:
        # An upload call replaces the body with a stream that is now used up.
        args[0].body = body
        for value in getattr(body, "__dict__", {}).values():
            stream = value[-1] if isinstance(value, tuple) else value  # a file goes up as (name, stream)
            if isinstance(stream, io.IOBase):
                stream.seek(0)
    return call(*args)

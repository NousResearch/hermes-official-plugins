"""The smallest Linear GraphQL client the board needs: standard library only, one request at a time."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

ENDPOINT = "https://api.linear.app/graphql"
TIMEOUT_SECONDS = 20
SLOW_DOWN = "Linear asked us to slow down for a moment."


class LinearError(RuntimeError):
    """Linear refused or could not be reached; the message is shown to the user as is."""

    def __init__(self, message: str, *, refused: bool = False, retry_after: float | None = None):
        super().__init__(message)
        #: Linear understood the request and said no, so sending the same thing again cannot work.
        self.refused = refused
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class Change:
    """One mutation: ``field(input: value)``, plus ``id`` when it updates something that exists."""

    field: str
    input_type: str
    value: dict
    id: str | None = None


class Linear:
    def __init__(self, credential: Callable[[], str], clock: Callable[[], float] = time.time):
        #: Asked for on each request. The board gives each connection a fixed key: a new key is a new connection.
        self._credential = credential
        self._clock, self._closed_until = clock, 0.0

    def query(self, text: str, **variables) -> dict:
        return self._send(text, variables)

    def change(self, changes: list[Change]) -> None:
        """Send every change in one request. Linear runs them in order and stops at the first failure."""
        if not changes:
            return
        params, calls, variables = [], [], {}
        for n, c in enumerate(changes):
            params.append(f"$v{n}: {c.input_type}!")
            variables[f"v{n}"] = c.value
            target = ""
            if c.id is not None:
                params.append(f"$id{n}: String!")
                variables[f"id{n}"] = c.id
                target = f"id: $id{n}, "
            calls.append(f"c{n}: {c.field}({target}input: $v{n}) {{ success }}")
        self._send(f"mutation({', '.join(params)}) {{ {' '.join(calls)} }}", variables)

    def _send(self, text: str, variables: dict) -> dict:
        """Once Linear says to slow down, nothing at all is sent until the time it gave is over."""
        wait = self._closed_until - self._clock()
        if wait > 0:
            raise LinearError(SLOW_DOWN, retry_after=wait)
        try:
            return self._post(text, variables)
        except LinearError as exc:
            if exc.retry_after:
                self._closed_until = self._clock() + exc.retry_after
            raise

    def _post(self, text: str, variables: dict) -> dict:
        key = self._credential()
        if not key:
            raise LinearError("Connect Linear to use the team board.")
        # Personal keys are sent bare; sign-in tokens are bearer tokens.
        header = key if key.startswith("lin_api_") else f"Bearer {key}"
        request = urllib.request.Request(
            ENDPOINT, json.dumps({"query": text, "variables": variables}).encode(),
            {"Authorization": header, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                answer = json.load(response)
        except urllib.error.HTTPError as exc:
            raise _refusal(exc) from exc
        except (OSError, ValueError) as exc:
            raise LinearError("Linear could not be reached.") from exc
        if errors := answer.get("errors"):
            if any(e.get("extensions", {}).get("code") == "RATELIMITED" for e in errors):
                raise LinearError(SLOW_DOWN, retry_after=60.0)
            raise LinearError(_message(errors), refused=True)
        return answer["data"]


def _refusal(exc: urllib.error.HTTPError) -> LinearError:
    try:
        errors = json.load(exc)["errors"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        errors = []
    # Linear says "slow down" with a 429, and sometimes with a 400 that carries the same code.
    if exc.code == 429 or any(e.get("extensions", {}).get("code") == "RATELIMITED" for e in errors):
        try:
            wait = float(exc.headers.get("Retry-After") or 60)
        except (TypeError, ValueError):
            wait = 60.0
        return LinearError(SLOW_DOWN, retry_after=max(1.0, wait))
    if exc.code == 401:
        return LinearError("Linear no longer accepts this sign-in. Connect it again.")
    # Any other 4xx is about the request itself, so the same request can never work.
    refused = 400 <= exc.code < 500 and exc.code != 408
    if errors:
        return LinearError(_message(errors), refused=refused)
    return LinearError(f"Linear answered with an error ({exc.code}).", refused=refused)


def _message(errors: list[dict]) -> str:
    first = errors[0]
    return first.get("extensions", {}).get("userPresentableMessage") or f"Linear refused: {first.get('message')}"

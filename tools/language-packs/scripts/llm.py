"""OpenAI-compatible chat call for the translation spike (Nous inference by default)."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

BASE_URL = os.environ.get("I18N_LLM_BASE_URL", "https://inference-api.nousresearch.com/v1")


def _api_key() -> str:
    key = os.environ.get("I18N_LLM_API_KEY") or os.environ.get("NOUS_API_KEY")
    if not key:
        raise SystemExit("set I18N_LLM_API_KEY (or NOUS_API_KEY)")
    return key


def chat_json(model: str, system: str, user: str, *, attempts: int = 3, timeout: float = 180.0) -> dict:
    """One chat completion whose reply must be a JSON object; retried on transport or parse failure."""
    body = json.dumps({
        "model": model,
        "temperature": 0,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "response_format": {"type": "json_object"},
    }).encode()
    last: Exception | None = None
    for attempt in range(attempts):
        request = urllib.request.Request(
            f"{BASE_URL}/chat/completions", data=body,
            headers={"Authorization": f"Bearer {_api_key()}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.load(response)
            text = payload["choices"][0]["message"]["content"].strip()
            if text.startswith("```"):
                text = text.strip("`").removeprefix("json").strip()
            usage = payload.get("usage") or {}
            result = json.loads(text)
            if not isinstance(result, dict):
                raise ValueError("reply is not a JSON object")
            result.setdefault("_usage", usage)
            return result
        except (urllib.error.URLError, TimeoutError, KeyError, ValueError, json.JSONDecodeError) as exc:
            last = exc
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"{model}: no usable JSON reply after {attempts} attempts: {last}")

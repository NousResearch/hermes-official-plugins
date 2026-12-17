"""Feishu interactive ``/model`` picker card.

Mixed into ``FeishuAdapter``: implements the ``send_model_picker`` contract from
``gateway/slash_commands_model.py`` plus its card-action routing. Cards render with
``update_multi: True`` so inline callback updates and ``PatchMessageRequest`` reach
every client in DMs, groups and topics, and every tap passes ``validate_card_action``
and ``picker_refusal`` (fail-closed).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import defaultdict
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Callable, Optional

from gateway.platforms.base import SendResult, describe_proxy_error, env_proxy_for_redaction
from gateway.platforms.event import MessageEvent, MessageType
from gateway.platforms.helpers import prompt_id_counter

from ._i18n import t
from .cards import (
    is_operator_authorized,
    resolve_operator_refusal,
    resolve_operator_source_user_id,
    resolve_source_chat_type,
    validate_card_action,
)

logger = logging.getLogger(__name__)

_BUTTON_LABEL_MAX = 44
_PROVIDER_PAGE_SIZE = 10
_MODEL_PAGE_SIZE = 8
_MODEL_PICKER_TTL_SECONDS = 300.0
_MODEL_PICKER_STATE_MAX = 200
_NAMESPACE_DOT = re.compile(r"\.")


def _truncate_button_label(text: str, limit: int = _BUTTON_LABEL_MAX) -> str:
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    return s[: max(1, limit - 1)] + "…"


def _provider_display_label(slug: str) -> str:
    try:
        from hermes_cli.providers import get_label
        return str(get_label(slug) or slug or t("platform.feishu.model_picker.unknown_model"))
    except Exception:
        return str(slug or t("platform.feishu.model_picker.unknown_model"))


def _shared_label_prefix(model_ids: list[str]) -> str:
    if len(model_ids) < 2 or max(len(m) for m in model_ids) <= _BUTTON_LABEL_MAX:
        return ""
    common = os.path.commonprefix(model_ids)
    cut = max((m.end() for m in _NAMESPACE_DOT.finditer(common)), default=0)
    return common[:cut] if all(len(m) > cut for m in model_ids) else ""


def _with_suffix(short: str, suffix: str) -> str:
    return f"{short} · {suffix}" if suffix else short


def _room(suffix: str) -> int:
    return _BUTTON_LABEL_MAX - (len(suffix) + 3 if suffix else 0)


def _model_button_label(model_id: str, prefix: str, suffix: str = "") -> str:
    short = model_id[len(prefix):] if prefix and model_id.startswith(prefix) else model_id
    short = short.split("/")[-1]
    room = _room(suffix)
    if len(short) > room:
        head = max(room // 3, 4)
        short = f"{short[:head]}…{short[-(room - head - 1):]}"
    return _with_suffix(short, suffix)


def _around_difference(name: str, others: list[str], room: int) -> str:
    if len(name) <= room:
        return name
    diff = max(len(os.path.commonprefix([name, o])) for o in others)
    if diff < room - 4:
        return name[: room - 1] + "…"
    head = max(room // 4, 4)
    start = max(diff - 4, head + 1)
    body = name[start : start + room - head - 1]
    if start + len(body) < len(name):
        body = body[:-1] + "…"
    return f"{name[:head]}…{body}"


def _clashes(labels: list[str]) -> list[list[int]]:
    groups: dict[str, list[int]] = defaultdict(list)
    for idx, label in enumerate(labels):
        groups[label].append(idx)
    return [group for group in groups.values() if len(group) > 1]


def _model_button_labels(model_ids: list[str], suffix_for: Callable[[str], str]) -> list[str]:
    """Readable, collision-free button labels across the entire model list."""
    if not model_ids:
        return []
    prefix = _shared_label_prefix(model_ids)
    names = list(model_ids)
    suffixes = [suffix_for(m) for m in model_ids]
    labels = [_model_button_label(m, prefix, s) for m, s in zip(model_ids, suffixes)]
    for group in _clashes([_model_button_label(m, prefix) for m in model_ids]):
        for i in group:
            others = [names[j] for j in group if names[j] != names[i]] or [""]
            labels[i] = _with_suffix(_around_difference(names[i], others, _room(suffixes[i])), suffixes[i])
    for group in _clashes(labels):
        for i in group:
            tag = f" #{i + 1}"
            labels[i] = _with_suffix(_around_difference(names[i], [""], _room(suffixes[i]) - len(tag)) + tag, suffixes[i])
    return labels


def _inline_code(value: str) -> str:
    return f"`{str(value or '').replace('`', chr(39))}`"


def _paginate(items: list[Any], page: int, page_size: int) -> tuple[list[Any], int, int]:
    total_pages = max(1, (len(items) + page_size - 1) // page_size)
    clamped = max(0, min(int(page), total_pages - 1))
    start = clamped * page_size
    return items[start : start + page_size], clamped, total_pages


class FeishuModelPickerMixin:
    """Interactive ``/model`` picker cards for ``FeishuAdapter``."""

    def _init_model_picker_state(self) -> None:
        self._model_picker_state: dict[int, dict[str, Any]] = {}
        self._model_picker_counter = prompt_id_counter()
        self._model_picker_lock = threading.Lock()

    @property
    def _picker_state_lock(self) -> threading.Lock:
        lock = getattr(self, "_model_picker_lock", None)
        if lock is None:
            lock = self._model_picker_lock = threading.Lock()
        return lock

    @property
    def _picker_state_map(self) -> dict[int, dict[str, Any]]:
        mapping = getattr(self, "_model_picker_state", None)
        if mapping is None:
            mapping = self._model_picker_state = {}
        return mapping

    @property
    def _picker_id_counter(self):
        counter = getattr(self, "_model_picker_counter", None)
        if counter is None:
            counter = self._model_picker_counter = prompt_id_counter()
        return counter

    def _prune_model_picker_state_locked(self, now: float, *, keep: Optional[int] = None) -> None:
        states = self._picker_state_map
        for key in [
            k for k, v in states.items()
            if k != keep and now - float(v.get("created_at") or 0) > _MODEL_PICKER_TTL_SECONDS
        ]:
            states.pop(key, None)
        while len(states) > _MODEL_PICKER_STATE_MAX:
            candidates = [k for k in states if k != keep]
            if not candidates:
                break
            oldest = min(candidates, key=lambda k: float(states[k].get("created_at") or 0))
            states.pop(oldest, None)

    @staticmethod
    def _model_picker_card(
        header: str, template: str, body: str, *, action_rows: Optional[list[list[dict[str, Any]]]] = None,
        choice_heading: Optional[str] = None,
    ) -> dict[str, Any]:
        from .adapter import _card
        rows = [row for row in (action_rows or []) if row]
        card = _card(header, template, body, actions=rows[0] if rows else None)
        if choice_heading:
            card["elements"].append({"tag": "markdown", "content": choice_heading})
        for extra_row in rows[1:]:
            card["elements"].append({"tag": "action", "actions": extra_row})
        card["config"]["update_multi"] = True
        return card

    @staticmethod
    def _mp_btn(label: str, btn_type: str, picker_id: int, action: str, **fields: Any) -> dict[str, Any]:
        from .adapter import _card_button
        value: dict[str, Any] = {"hermes_model_picker_action": action, "picker_id": picker_id}
        value.update(fields)
        return _card_button(_truncate_button_label(label), btn_type, value)

    def _scope_buttons(self, picker_id: int, scope: str) -> list[dict[str, Any]]:
        is_global = scope == "global"
        return [
            self._mp_btn(
                t("platform.feishu.model_picker.scope_session"),
                "default" if is_global else "primary",
                picker_id,
                "scope",
                scope="session",
            ),
            self._mp_btn(
                t("platform.feishu.model_picker.scope_global"),
                "primary" if is_global else "default",
                picker_id,
                "scope",
                scope="global",
            ),
        ]

    @staticmethod
    def _scope_line(scope: str) -> str:
        if scope == "global":
            return t("platform.feishu.model_picker.scope_label_global")
        return t("platform.feishu.model_picker.scope_label_session")

    def _provider_button_item(self, picker_id: int, provider: dict[str, Any]) -> dict[str, Any]:
        slug = str(provider.get("slug") or "")
        name = str(provider.get("name") or slug)
        count = provider.get("total_models", len(provider.get("models") or []))
        label = f"{name} ({count})"
        is_current = bool(provider.get("is_current"))
        if is_current:
            label = f"✓ {label}"
        return self._mp_btn(label, "primary" if is_current else "default", picker_id, "provider", provider_slug=slug)

    def _build_provider_stage_card(self, picker_id: int, state: dict[str, Any]) -> dict[str, Any]:
        providers = state.get("providers") or []
        try:
            from hermes_cli.models_catalog_static import group_providers
        except Exception:
            group_providers = None

        by_slug = {str(p.get("slug") or "").lower(): p for p in providers if isinstance(p, dict)}
        buttons: list[dict[str, Any]] = []
        if group_providers is not None:
            for row in group_providers([p.get("slug") for p in providers if isinstance(p, dict)]):
                if row["kind"] == "group":
                    members = [by_slug[m] for m in row["members"] if m in by_slug]
                    count = sum(m.get("total_models", len(m.get("models") or [])) for m in members)
                    label = f"{row['label']} ▸ ({count})"
                    is_current = any(m.get("is_current") for m in members)
                    if is_current:
                        label = f"✓ {label}"
                    buttons.append(self._mp_btn(
                        label, "primary" if is_current else "default", picker_id, "group", group_id=row["group_id"],
                    ))
                else:
                    provider = by_slug.get(row["slug"])
                    if provider is not None:
                        buttons.append(self._provider_button_item(picker_id, provider))
        else:
            buttons = [self._provider_button_item(picker_id, p) for p in providers if isinstance(p, dict)]

        page_buttons, page, total_pages = _paginate(buttons, int(state.get("provider_page") or 0), _PROVIDER_PAGE_SIZE)
        state["provider_page"] = page

        nav_row: list[dict[str, Any]] = []
        if total_pages > 1:
            if page > 0:
                nav_row.append(self._mp_btn(t("platform.feishu.model_picker.prev"), "default", picker_id, "provider_page", page=page - 1))
            nav_row.append(self._mp_btn(f"{page + 1}/{total_pages}", "default", picker_id, "noop"))
            if page < total_pages - 1:
                nav_row.append(self._mp_btn(t("platform.feishu.model_picker.next"), "default", picker_id, "provider_page", page=page + 1))
        nav_row.append(self._mp_btn(t("platform.feishu.model_picker.cancel"), "default", picker_id, "cancel"))

        current_model = str(state.get("current_model") or "") or t("platform.feishu.model_picker.unknown_model")
        provider_label = _provider_display_label(str(state.get("current_provider") or ""))
        scope = "global" if state.get("scope") == "global" else "session"
        scope_row = self._scope_buttons(picker_id, scope)
        page_info = f" ({page + 1}/{total_pages})" if total_pages > 1 else ""
        body = (
            f"{t('platform.feishu.model_picker.current_model', model=_inline_code(current_model))}\n"
            f"{t('platform.feishu.model_picker.provider_label', provider=provider_label)}\n"
            f"{self._scope_line(scope)}"
        )
        return self._model_picker_card(
            f"⚙ {t('platform.feishu.model_picker.title')}", "blue", body, action_rows=[scope_row, page_buttons, nav_row],
            choice_heading=f"{t('platform.feishu.model_picker.select_provider')}{page_info}",
        )

    def _build_group_stage_card(self, picker_id: int, state: dict[str, Any], group_id: str) -> Optional[dict[str, Any]]:
        try:
            from hermes_cli.models_catalog_static import PROVIDER_GROUPS
            label, _desc, member_slugs = PROVIDER_GROUPS.get(group_id, ("", "", []))
        except Exception:
            label, member_slugs = "", []
        by_slug = {str(p.get("slug") or "").lower(): p for p in (state.get("providers") or []) if isinstance(p, dict)}
        members = [by_slug[m] for m in member_slugs if m in by_slug]
        if not members:
            return None
        buttons = [self._provider_button_item(picker_id, m) for m in members]
        scope = "global" if state.get("scope") == "global" else "session"
        scope_row = self._scope_buttons(picker_id, scope)
        nav_row = [
            self._mp_btn(t("platform.feishu.model_picker.back"), "default", picker_id, "back", target="providers"),
            self._mp_btn(t("platform.feishu.model_picker.cancel"), "default", picker_id, "cancel"),
        ]
        body = (
            f"{t('platform.feishu.model_picker.provider_family', family=f'**{label or group_id}**')}\n"
            f"{self._scope_line(scope)}"
        )
        return self._model_picker_card(
            f"⚙ {t('platform.feishu.model_picker.title')}", "blue", body, action_rows=[scope_row, buttons, nav_row],
            choice_heading=t('platform.feishu.model_picker.select_provider'),
        )

    def _build_model_stage_card(self, picker_id: int, state: dict[str, Any]) -> dict[str, Any]:
        slug = str(state.get("selected_provider") or "")
        pname = str(state.get("selected_provider_name") or slug)
        providers = state.get("providers") or []
        provider = next((p for p in providers if isinstance(p, dict) and str(p.get("slug") or "") == slug), None)
        models = [str(m) for m in (state.get("model_list") or [])]

        try:
            from hermes_cli.model_picker_usage import picker_row_suffix
        except Exception:
            def picker_row_suffix(_row: Any, _model_id: str) -> str:
                return ""

        all_labels = _model_button_labels(models, lambda m: picker_row_suffix(provider, m))
        indexed = list(enumerate(models))
        page_items, page, total_pages = _paginate(indexed, int(state.get("model_page") or 0), _MODEL_PAGE_SIZE)
        state["model_page"] = page

        current_model = str(state.get("current_model") or "")
        current_provider = str(state.get("current_provider") or "")
        buttons: list[dict[str, Any]] = []
        for idx, model_id in page_items:
            is_current = bool(current_model and model_id == current_model and slug == current_provider)
            label = f"✓ {all_labels[idx]}" if is_current else all_labels[idx]
            buttons.append(self._mp_btn(
                label, "primary" if is_current else "default", picker_id, "pick", model_index=idx,
            ))

        back_target = "group" if state.get("selected_group") else "providers"
        nav_row: list[dict[str, Any]] = [
            self._mp_btn(t("platform.feishu.model_picker.back"), "default", picker_id, "back", target=back_target),
        ]
        if total_pages > 1:
            if page > 0:
                nav_row.append(self._mp_btn(t("platform.feishu.model_picker.prev"), "default", picker_id, "model_page", page=page - 1))
            nav_row.append(self._mp_btn(f"{page + 1}/{total_pages}", "default", picker_id, "noop"))
            if page < total_pages - 1:
                nav_row.append(self._mp_btn(t("platform.feishu.model_picker.next"), "default", picker_id, "model_page", page=page + 1))
        nav_row.append(self._mp_btn(t("platform.feishu.model_picker.cancel"), "default", picker_id, "cancel"))

        scope = "global" if state.get("scope") == "global" else "session"
        scope_row = self._scope_buttons(picker_id, scope)
        total = provider.get("total_models", len(models)) if isinstance(provider, dict) else len(models)
        extra = f"\n*{t('platform.feishu.model_picker.more_available', count=str(total - len(models)))}*" if total > len(models) else ""
        plan_line = f"\n⚠️ {provider['plan_line']}" if isinstance(provider, dict) and provider.get("plan_line") else ""
        page_info = f" ({page + 1}/{total_pages})" if total_pages > 1 else ""
        body = (
            f"{t('platform.feishu.model_picker.provider_label', provider=f'**{pname}**')}{page_info}{plan_line}\n"
            f"{self._scope_line(scope)}"
        )
        return self._model_picker_card(
            f"⚙ {t('platform.feishu.model_picker.title')}", "blue", body, action_rows=[scope_row, buttons, nav_row],
            choice_heading=f"{t('platform.feishu.model_picker.select_model')}{extra}",
        )

    def _build_switching_card(self, model_id: str) -> dict[str, Any]:
        return self._model_picker_card(
            t("platform.feishu.model_picker.switching_title"),
            "blue",
            t("platform.feishu.model_picker.switching", model=model_id),
        )

    async def send_model_picker(
        self,
        chat_id: str,
        providers: list,
        current_model: str,
        current_provider: str,
        session_key: str,
        on_model_selected: Any,
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Send an interactive Feishu ``/model`` picker card (provider → model drill-down)."""
        if not getattr(self, "_client", None):
            return SendResult(success=False, error="Not connected")
        if not providers:
            return SendResult(success=False, error="No providers")

        picker_id = next(self._picker_id_counter)
        extra_state: dict[str, Any] = {
            "providers": list(providers),
            "current_model": str(current_model or ""),
            "current_provider": str(current_provider or ""),
            "on_model_selected": on_model_selected,
            "metadata": metadata,
            "provider_page": 0,
            "selected_group": "",
            "selected_provider": "",
            "selected_provider_name": "",
            "model_list": [],
            "model_page": 0,
            "scope": "session",
            "switching": False,
            "created_at": time.time(),
        }
        card = self._build_provider_stage_card(picker_id, extra_state)
        try:
            result = await self._send_interactive_card(
                chat_id,
                card,
                metadata,
                "send_model_picker failed",
                state_map=self._picker_state_map,
                state_id=picker_id,
                session_key=session_key,
                extra_state=extra_state,
            )
        except Exception as exc:
            domain = "larksuite.com" if getattr(self, "_domain_name", "feishu") == "lark" else "feishu.cn"
            shown = describe_proxy_error(exc, env_proxy_for_redaction(f"https://open.{domain}"))
            logger.warning("[Feishu] send_model_picker failed: %s", shown or exc, exc_info=not shown)
            return SendResult(success=False, error=shown or str(exc))
        if result.success:
            with self._picker_state_lock:
                self._prune_model_picker_state_locked(time.time(), keep=picker_id)
        return result

    def _handle_model_picker_card_action(self, *, event: Any, action_value: dict[str, Any], loop: Any) -> Any:
        """Handle a synchronous model-picker card button tap and return the updated card inline."""
        raw_picker_id = action_value.get("picker_id")
        picker_id = raw_picker_id if isinstance(raw_picker_id, int) and not isinstance(raw_picker_id, bool) else None
        action = str(action_value.get("hermes_model_picker_action") or "").strip()

        with self._picker_state_lock:
            state = self._picker_state_map.get(picker_id) if picker_id is not None else None

        if state is None or picker_id is None:
            operator = getattr(event, "operator", None)
            open_id = str(getattr(operator, "open_id", "") or "")
            user_id = str(getattr(operator, "user_id", "") or "")
            union_id = str(getattr(operator, "union_id", "") or "")
            callback_chat_id = str(getattr(getattr(event, "context", None), "open_chat_id", "") or "")
            if not is_operator_authorized(self, open_id, user_id=user_id, union_id=union_id, chat_id=callback_chat_id):
                logger.warning("[Feishu] Unauthorized stale model picker click by %s", open_id or "<unknown>")
                return self._card_response()
            return self._card_response(self._model_picker_card(
                f"⚙ {t('platform.feishu.model_picker.title')}",
                "grey",
                t("platform.feishu.model_picker.expired_model"),
            ))

        checked = validate_card_action(self, event=event, state=state, label="model picker", ident=picker_id)
        if checked is None:
            return self._card_response()

        from gateway.approval_actor import picker_refusal, refusal_text
        on_selected = state.get("on_model_selected")
        requester, _ = resolve_operator_refusal(
            lambda actor_id: picker_refusal(on_selected, actor_id, extra=self.config.extra),
            open_id=checked[0], user_id=checked[3], union_id=checked[4],
        )
        if requester:
            return self._card_toast(refusal_text(requester))

        if action == "noop":
            return self._card_response()

        actor = (checked[0], checked[2], checked[3], checked[4])
        schedule_args: Optional[tuple[str, str, str, tuple[str, str, str, str]]] = None
        response_card: Optional[dict[str, Any]] = None
        toast_msg: Optional[str] = None

        with self._picker_state_lock:
            state = self._picker_state_map.get(picker_id)
            if state is None:
                response_card = self._model_picker_card(
                    f"⚙ {t('platform.feishu.model_picker.title')}", "grey", t("platform.feishu.model_picker.expired_model"),
                )
            elif time.time() - float(state.get("created_at") or 0) > _MODEL_PICKER_TTL_SECONDS:
                self._picker_state_map.pop(picker_id, None)
                response_card = self._model_picker_card(
                    f"⚙ {t('platform.feishu.model_picker.title')}", "grey", t("platform.feishu.model_picker.expired_model"),
                )
            elif state.get("switching"):
                toast_msg = t("platform.feishu.model_picker.switching_in_progress")
            elif action == "cancel":
                self._picker_state_map.pop(picker_id, None)
                response_card = self._model_picker_card(
                    f"⚙ {t('platform.feishu.model_picker.title')}", "grey", t("platform.feishu.model_picker.cancelled"),
                )
            elif action == "scope":
                state["scope"] = "global" if str(action_value.get("scope") or "").strip() == "global" else "session"
                state["created_at"] = time.time()
                if state.get("selected_provider") and state.get("model_list"):
                    response_card = self._build_model_stage_card(picker_id, state)
                elif state.get("selected_group"):
                    response_card = self._build_group_stage_card(picker_id, state, str(state["selected_group"]))
                    if response_card is None:
                        state["selected_group"] = ""
                        response_card = self._build_provider_stage_card(picker_id, state)
                else:
                    response_card = self._build_provider_stage_card(picker_id, state)
            elif action == "provider":
                slug = str(action_value.get("provider_slug") or "")
                provider = next(
                    (p for p in (state.get("providers") or []) if isinstance(p, dict) and str(p.get("slug") or "") == slug),
                    None,
                )
                if provider is None:
                    toast_msg = t("platform.feishu.model_picker.provider_not_found")
                elif not provider.get("models"):
                    toast_msg = t("platform.feishu.model_picker.no_models_for_provider", provider=slug)
                else:
                    state["selected_provider"] = slug
                    state["selected_provider_name"] = str(provider.get("name") or slug)
                    state["model_list"] = list(provider.get("models") or [])
                    state["model_page"] = 0
                    state["created_at"] = time.time()
                    response_card = self._build_model_stage_card(picker_id, state)
            elif action == "group":
                group_id = str(action_value.get("group_id") or "")
                group_card = self._build_group_stage_card(picker_id, state, group_id)
                if group_card is None:
                    toast_msg = t("platform.feishu.model_picker.group_not_found")
                else:
                    state["selected_group"] = group_id
                    state["created_at"] = time.time()
                    response_card = group_card
            elif action == "provider_page":
                raw_page = action_value.get("page")
                if not isinstance(raw_page, int) or isinstance(raw_page, bool):
                    toast_msg = t("platform.feishu.model_picker.invalid_page")
                else:
                    state["provider_page"] = raw_page
                    state["created_at"] = time.time()
                    response_card = self._build_provider_stage_card(picker_id, state)
            elif action == "model_page":
                raw_page = action_value.get("page")
                if not isinstance(raw_page, int) or isinstance(raw_page, bool):
                    toast_msg = t("platform.feishu.model_picker.invalid_page")
                else:
                    state["model_page"] = raw_page
                    state["created_at"] = time.time()
                    response_card = self._build_model_stage_card(picker_id, state)
            elif action == "back":
                target = str(action_value.get("target") or "providers")
                state["created_at"] = time.time()
                if target == "models" and state.get("selected_provider") and state.get("model_list"):
                    response_card = self._build_model_stage_card(picker_id, state)
                elif target == "group" and state.get("selected_group"):
                    state["selected_provider"] = ""
                    group_card = self._build_group_stage_card(picker_id, state, str(state["selected_group"]))
                    if group_card is not None:
                        response_card = group_card
                if response_card is None:
                    state["selected_group"] = ""
                    state["selected_provider"] = ""
                    response_card = self._build_provider_stage_card(picker_id, state)
            elif action == "pick":
                raw_idx = action_value.get("model_index")
                models = state.get("model_list") or []
                if not isinstance(raw_idx, int) or isinstance(raw_idx, bool) or raw_idx < 0 or raw_idx >= len(models):
                    toast_msg = t("platform.feishu.model_picker.invalid_selection")
                else:
                    model_id = str(models[raw_idx])
                    provider_slug = str(state.get("selected_provider") or "")
                    scope = "global" if state.get("scope") == "global" else "session"
                    state["switching"] = True
                    state["created_at"] = time.time()
                    # Both scopes execute via an explicit `/model ... --session` / `--global`
                    # command when a gateway message handler is connected, or fail closed in
                    # _apply_scoped_model_picker_selection when no handler is available.
                    schedule_args = (model_id, provider_slug, scope, actor)

        if toast_msg is not None:
            return self._card_toast(toast_msg)
        if schedule_args is not None:
            model_id, provider_slug, scope, actor_tuple = schedule_args
            coro = self._apply_model_picker_selection(
                picker_id, model_id, provider_slug, scope=scope, actor=actor_tuple,
            )
            if not self._submit_on_loop(loop, coro):
                with self._picker_state_lock:
                    if (s := self._picker_state_map.get(picker_id)) is not None:
                        s["switching"] = False
                return self._card_toast(t("platform.feishu.model_picker.switch_error", error="event loop unavailable"))
            return self._card_response(self._build_switching_card(model_id))
        if response_card is not None:
            return self._card_response(response_card)
        return self._card_response()

    async def _patch_model_picker_card(self, message_id: str, card: dict[str, Any]) -> bool:
        if not message_id or not getattr(self, "_client", None):
            return False
        from . import adapter as facade
        body = facade._sdk_build(facade.PatchMessageRequestBody, content=json.dumps(card, ensure_ascii=False))
        request = facade._sdk_build(facade.PatchMessageRequest, message_id=message_id, request_body=body)
        try:
            response = await self._run_blocking(self._client.im.v1.message.patch, request)
        except Exception:
            logger.debug("[Feishu] Patching model picker card %s failed", message_id, exc_info=True)
            return False
        if not self._response_succeeded(response):
            logger.debug(
                "[Feishu] Patching model picker card %s rejected: code=%s",
                message_id,
                getattr(response, "code", None),
            )
            return False
        return True

    async def _fail_model_picker_switch(
        self, picker_id: int, chat_id: str, message_id: str, reply_meta: Optional[dict[str, Any]], confirmation: str,
    ) -> None:
        with self._picker_state_lock:
            cur = self._picker_state_map.get(picker_id)
            if cur is not None:
                cur["switching"] = False
                cur["created_at"] = time.time()
        actions = [
            self._mp_btn(t("platform.feishu.model_picker.back"), "default", picker_id, "back", target="models"),
            self._mp_btn(t("platform.feishu.model_picker.cancel"), "default", picker_id, "cancel"),
        ]
        error_card = self._model_picker_card(
            t("platform.feishu.model_picker.switch_failed_header"), "red", confirmation, action_rows=[actions],
        )
        if not await self._patch_model_picker_card(message_id, error_card):
            with self._picker_state_lock:
                self._picker_state_map.pop(picker_id, None)
            await self.send(chat_id, confirmation, metadata=reply_meta)

    async def _apply_scoped_model_picker_selection(
        self,
        picker_id: int,
        model_id: str,
        provider_slug: str,
        *,
        scope: str,
        chat_id: str,
        message_id: str,
        reply_meta: Optional[dict[str, Any]],
        actor: tuple[str, str, str, str],
        preferred_user_id: str = "",
    ) -> None:
        scope = "global" if scope == "global" else "session"
        clean_model = str(model_id or "").strip()
        clean_provider = str(provider_slug or "").strip()
        if (
            not clean_model
            or any(ch.isspace() for ch in clean_model)
            or clean_model.startswith("-")
            or any(ch.isspace() for ch in clean_provider)
            or clean_provider.startswith("-")
        ):
            await self._fail_model_picker_switch(
                picker_id, chat_id, message_id, reply_meta, t("platform.feishu.model_picker.invalid_selection"),
            )
            return

        cmd_parts = ["/model", clean_model]
        if clean_provider:
            cmd_parts.extend(["--provider", clean_provider])
        cmd_parts.append("--global" if scope == "global" else "--session")
        command_text = " ".join(cmd_parts)

        if getattr(self, "_message_handler", None) is None:
            await self._fail_model_picker_switch(
                picker_id,
                chat_id,
                message_id,
                reply_meta,
                t("platform.feishu.model_picker.switch_unavailable", command=command_text),
            )
            return

        open_id, actor_name, actor_user_id, actor_union_id = actor
        sender_id = SimpleNamespace(
            open_id=open_id or None,
            user_id=actor_user_id or None,
            union_id=actor_union_id or None,
        )
        try:
            chat_info = await self.get_chat_info(chat_id)
            event_chat_type = "p2p" if chat_info.get("raw_mode") == "p2p" else "group"
            source_chat_type = resolve_source_chat_type(chat_info=chat_info, event_chat_type=event_chat_type)
            sender_profile = await self._resolve_sender_profile(sender_id)
            resolved_user_id = resolve_operator_source_user_id(
                self,
                open_id=open_id,
                user_id=actor_user_id,
                union_id=actor_union_id,
                chat_id=chat_id,
                chat_type=source_chat_type,
                preferred_id=preferred_user_id,
                command="model",
                fallback=sender_profile["user_id"] or open_id,
            )
            thread_id = str((reply_meta or {}).get("thread_id") or "").strip() or None
            source = self.build_source(
                chat_id=chat_id,
                chat_name=chat_info.get("name") or chat_id or "Feishu Chat",
                chat_type=source_chat_type,
                user_id=resolved_user_id or None,
                user_name=sender_profile["user_name"] or actor_name or None,
                thread_id=thread_id,
                user_id_alt=sender_profile["user_id_alt"] or actor_union_id or None,
                message_id=message_id or None,
            )
            resolve_prompt = getattr(self, "_resolve_channel_prompt", None)
            channel_prompt = resolve_prompt(chat_id) if callable(resolve_prompt) else None
            synthetic_event = MessageEvent(
                text=command_text,
                source=source,
                message_type=MessageType.COMMAND,
                message_id=message_id,
                raw_message={
                    "model_picker_global": scope == "global",
                    "model_picker_scope": scope,
                    "picker_id": picker_id,
                },
                channel_prompt=channel_prompt,
                timestamp=datetime.now(),
            )
            await self._handle_message_with_guards(synthetic_event)
        except Exception as exc:
            logger.exception("[Feishu] Scoped model picker dispatch failed: %s", exc)
            await self._fail_model_picker_switch(
                picker_id,
                chat_id,
                message_id,
                reply_meta,
                t("platform.feishu.model_picker.switch_error", error=str(exc)),
            )
            return

        if getattr(source, "profile_route_rejected", False):
            await self._fail_model_picker_switch(
                picker_id,
                chat_id,
                message_id,
                reply_meta,
                t("platform.feishu.model_picker.switch_error", error="profile route rejected"),
            )
            return

        with self._picker_state_lock:
            self._picker_state_map.pop(picker_id, None)
        header_key = (
            "platform.feishu.model_picker.global_sent_header"
            if scope == "global"
            else "platform.feishu.model_picker.session_sent_header"
        )
        body_key = (
            "platform.feishu.model_picker.global_sent_body"
            if scope == "global"
            else "platform.feishu.model_picker.session_sent_body"
        )
        sent_body = t(body_key, command=command_text)
        settled_card = self._model_picker_card(t(header_key), "blue", sent_body)
        if not await self._patch_model_picker_card(message_id, settled_card):
            await self.send(chat_id, sent_body, metadata=reply_meta)

    async def _apply_model_picker_selection(
        self,
        picker_id: int,
        model_id: str,
        provider_slug: str,
        *,
        scope: str = "session",
        actor: tuple[str, str, str, str] = ("", "", "", ""),
    ) -> None:
        with self._picker_state_lock:
            state = self._picker_state_map.get(picker_id)
            if state is None:
                return
            chat_id = str(state.get("chat_id") or "")
            message_id = str(state.get("message_id") or "")
            callback = state.get("on_model_selected")
            reply_meta = state.get("thread_metadata") or state.get("metadata")

        # Execute BOTH scopes via the public inbound command pipeline with an explicit
        # --session / --global flag. Core's on_model_selected callback closes over the
        # originating command's ctx.persist_global (which may be True for `/model --global`,
        # a fresh install, or persist_switch_by_default) and its persistence scope cannot
        # be verified from the adapter, so never invoke it directly. When no gateway message
        # handler is connected, _apply_scoped_model_picker_selection fails closed for both
        # scopes with the exact command to run.
        authority = getattr(callback, "prompt_authority", None)
        preferred_user_id = str(authority.get("requester_id") or "") if isinstance(authority, dict) else ""
        await self._apply_scoped_model_picker_selection(
            picker_id,
            model_id,
            provider_slug,
            scope=scope,
            chat_id=chat_id,
            message_id=message_id,
            reply_meta=reply_meta,
            actor=actor,
            preferred_user_id=preferred_user_id,
        )

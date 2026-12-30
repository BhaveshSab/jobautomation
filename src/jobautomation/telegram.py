"""Minimal Telegram Bot API client: approval cards with inline-keyboard buttons."""
from __future__ import annotations

import json
import logging

import requests

log = logging.getLogger("jobauto.telegram")
API = "https://api.telegram.org"


class TelegramBot:
    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = str(chat_id)
        self.base = f"{API}/bot{token}"

    @property
    def available(self) -> bool:
        return bool(self.token and self.chat_id)

    def api(self, method: str, *, http_timeout: int = 35, **params):
        r = requests.post(f"{self.base}/{method}", json=params, timeout=http_timeout)
        if r.status_code != 200:
            log.warning("telegram %s -> HTTP %s: %s", method, r.status_code, r.text[:200])
            return None
        return (r.json() or {}).get("result")

    def send_card(self, text: str, action_id: str, approve_label: str) -> int | None:
        kb = {"inline_keyboard": [[
            {"text": approve_label, "callback_data": f"{action_id}:approve"},
            {"text": "⏭ Skip", "callback_data": f"{action_id}:skip"},
            {"text": "🔁 Regen", "callback_data": f"{action_id}:regen"},
        ]]}
        res = self.api("sendMessage", chat_id=self.chat_id, text=text[:4000],
                       reply_markup=kb, disable_web_page_preview=True)
        return (res or {}).get("message_id")

    def send_inline(self, text: str, buttons: list[list[dict]]) -> int | None:
        """Generic inline-keyboard message. buttons: rows of {"text","callback_data"} dicts."""
        kb = {"inline_keyboard": buttons}
        res = self.api("sendMessage", chat_id=self.chat_id, text=text[:4000],
                       reply_markup=kb, disable_web_page_preview=True)
        return (res or {}).get("message_id")

    def send_autofill_card(self, text: str, run_id: int, label: str, callback_data: str) -> int | None:
        """One-button autofill card (Mark Applied / Autofill Form)."""
        return self.send_inline(text, [[{"text": label, "callback_data": callback_data}]])

    def answer(self, callback_query_id: str, text: str = ""):
        self.api("answerCallbackQuery", callback_query_id=callback_query_id, text=text[:180])

    def edit(self, message_id: int, text: str, reply_markup=None):
        params = {"chat_id": self.chat_id, "message_id": message_id, "text": text[:4000]}
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        self.api("editMessageText", **params)

    def send_text(self, text: str):
        self.api("sendMessage", chat_id=self.chat_id, text=text[:4000])

    def get_updates(self, offset: int | None, timeout: int = 25):
        params = {"timeout": timeout}
        if offset is not None:
            params["offset"] = offset
        # Read timeout must exceed the Telegram long-poll window (18 connect errors / 5 read
        # timeouts were observed) — give the long poll generous headroom.
        res = self.api("getUpdates", http_timeout=max(35, int(timeout) + 15), **params)
        return res or []

"""Telegram ⏹ Stop bot button / /stop command.

Covers:
  * /help (and the daily startup ping) carries the ⏹ Stop bot inline button;
  * /stop and the first tap on the button only open a confirmation card (a stray tap never kills the daemon);
  * confirming sets the in-memory stop event + data/bot_stop.flag, edits the card and run_bot exits with
    STOP_EXIT_CODE;
  * cancel leaves the bot running;
  * the supervisor treats STOP_EXIT_CODE / the stop flag as "exit, do not restart" (while reload and crashes keep
    their existing behaviour).
"""
from __future__ import annotations

from datetime import date

import pytest

from jobautomation import bot as bot_mod
from jobautomation import cli as cli_mod


class FakeBot:
    def __init__(self):
        self.chat_id = "999"
        self.sent = []       # (method, params) via api()
        self.answered = []
        self.edited = []

    def api(self, method, **params):
        self.sent.append((method, params))
        return {"message_id": len(self.sent)}

    def answer(self, callback_query_id, text=""):
        self.answered.append((callback_query_id, text))

    def edit(self, message_id, text, reply_markup=None):
        self.edited.append((message_id, text, reply_markup))


@pytest.fixture(autouse=True)
def _stop_flag_in_tmp(monkeypatch, tmp_path):
    bot_mod.clear_stop_request()
    flag = tmp_path / "bot_stop.flag"
    monkeypatch.setattr(bot_mod, "_stop_flag_path", lambda: flag)
    yield flag
    bot_mod.clear_stop_request()


def _buttons(params):
    kb = (params.get("reply_markup") or {}).get("inline_keyboard") or []
    return [btn for row in kb for btn in row]


def test_help_message_carries_stop_button():
    b = FakeBot()
    out = bot_mod.handle_text_message("/help", None, None, b)
    assert out == "help"
    method, params = b.sent[-1]
    assert method == "sendMessage"
    assert "Stop bot" in params["text"] and "/stop" in params["text"]
    assert _buttons(params) == [{"text": "⏹ Stop bot", "callback_data": "ja:stop:0"}]


def test_stop_command_asks_for_confirmation_and_does_not_stop_yet(_stop_flag_in_tmp):
    b = FakeBot()
    out = bot_mod.handle_text_message("/stop", None, None, b)
    assert out == "stop_confirm"
    assert not bot_mod.stop_requested()
    assert not _stop_flag_in_tmp.exists()
    method, params = b.sent[-1]
    assert method == "sendMessage" and "Stop the JobAuto bot?" in params["text"]
    datas = [btn["callback_data"] for btn in _buttons(params)]
    assert datas == ["ja:stop:1", "ja:cancel:0"]


def test_tapping_stop_button_asks_confirmation_then_confirm_stops(_stop_flag_in_tmp):
    b = FakeBot()
    # first tap on the ⏹ Stop bot button (from /help): only a confirmation card, nothing stopped
    out = bot_mod.handle_callback_query({"id": "cb1", "data": "ja:stop:0"}, None, None, b)
    assert out == "stop_confirm" and not bot_mod.stop_requested()
    assert b.sent and b.sent[-1][0] == "sendMessage"
    assert [btn["callback_data"] for btn in _buttons(b.sent[-1][1])] == ["ja:stop:1", "ja:cancel:0"]

    # confirm: stop event + flag set, popup answered, card edited with the buttons removed
    out = bot_mod.handle_callback_query({"id": "cb2", "data": "ja:stop:1"}, None, None, b, msg_id=42)
    assert out == "stop"
    assert bot_mod.stop_requested() and _stop_flag_in_tmp.exists()
    assert b.answered[-1] == ("cb2", "Stopping the bot…")
    assert b.edited and b.edited[-1][0] == 42 and "stopped" in b.edited[-1][1].lower()
    assert b.edited[-1][2] == {"inline_keyboard": []}


def test_cancel_keeps_the_bot_running(_stop_flag_in_tmp):
    b = FakeBot()
    out = bot_mod.handle_callback_query({"id": "cb3", "data": "ja:cancel:0"}, None, None, b, msg_id=7)
    assert out == "stop_cancelled"
    assert not bot_mod.stop_requested() and not _stop_flag_in_tmp.exists()
    assert b.answered[-1] == ("cb3", "Cancelled")
    assert b.edited and "still running" in b.edited[-1][1]


def test_run_bot_exits_with_stop_code_when_owner_confirms_stop(settings, db, monkeypatch):
    import jobautomation.autofill.telegram_cards as cards_mod
    import jobautomation.dm_review as dmr
    import jobautomation.followups as fu_mod

    class PollBot:
        available = True

        def __init__(self):
            self.chat_id = "999"
            self.calls = 0
            self.answered = []
            self.edited = []

        def api(self, method, **params):
            return {"message_id": 1}

        def send_text(self, text):
            pass

        def answer(self, cid, text=""):
            self.answered.append(text)

        def edit(self, mid, text, reply_markup=None):
            self.edited.append(text)

        def get_updates(self, offset, timeout=25):
            self.calls += 1
            if self.calls == 1:
                return [{"update_id": 5, "callback_query": {
                    "id": "cb", "data": "ja:stop:1",
                    "message": {"chat": {"id": 999}, "message_id": 3}}}]
            return []

    class NoSrv:
        def serve_forever(self):
            return

        def shutdown(self):
            pass

        def server_close(self):
            pass

    settings.telegram_chat_id = "999"
    settings.auto_draft_time = "23:59"
    db.kv_set("bot:last_start_ping", date.today().isoformat())
    db.kv_set("telegram_bot:offset", "1")     # skip the first-run backlog drain so PollBot's batch is handled
    monkeypatch.setattr(bot_mod, "maybe_run_scheduled_daily", lambda *a, **k: False)
    monkeypatch.setattr(bot_mod, "send_msg", lambda *a, **k: None)
    monkeypatch.setattr(cards_mod, "maybe_send_apply_cards", lambda *a, **k: None)
    monkeypatch.setattr(fu_mod, "maybe_auto_send_followups", lambda *a, **k: None)
    monkeypatch.setattr(dmr, "make_server", lambda *a, **k: NoSrv())

    pb = PollBot()
    out = bot_mod.run_bot(settings, db, bot=pb, poll_timeout=0, max_cycles=5)
    assert out == bot_mod.STOP_EXIT_CODE
    assert pb.calls == 1                     # stopped right after the confirming update, no further polling
    assert any("stopped" in e.lower() for e in pb.edited)


def test_supervisor_does_not_restart_after_telegram_stop():
    assert cli_mod._supervisor_exit_reason(bot_mod.STOP_EXIT_CODE, False) == "stop"
    # the venv pythonw redirector can report the child's exit code as 0 -> the flag still means stop
    assert cli_mod._supervisor_exit_reason(0, True) == "stop"
    # reload and crash paths are unchanged
    assert cli_mod._supervisor_exit_reason(bot_mod.RELOAD_EXIT_CODE, False) == "reload"
    assert cli_mod._supervisor_exit_reason(0, False) == "restart"
    assert cli_mod._supervisor_exit_reason(1, False) == "restart"

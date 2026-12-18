"""Result relay must isolate Feishu message rejections from other commands."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest


ROOT = Path(__file__).resolve().parents[1]
BOT_DIR = ROOT / "feishu_publish_bot"


@pytest.fixture(scope="module")
def bot_module():
    inserted = str(BOT_DIR) not in sys.path
    if inserted:
        sys.path.insert(0, str(BOT_DIR))
    try:
        spec = importlib.util.spec_from_file_location(
            "bot_mt_result_relay_1218", BOT_DIR / "bot.py")
        module = importlib.util.module_from_spec(spec)
        with mock.patch("sys.stderr", io.StringIO()):
            spec.loader.exec_module(module)
        return module
    finally:
        if inserted:
            try:
                sys.path.remove(str(BOT_DIR))
            except ValueError:
                pass


def _command(customer_id, command_id, *, ok=True, created=1_800_000_000.0):
    return {
        "command_id": command_id,
        "customer_id": customer_id,
        "kind": "status",
        "status": "done" if ok else "failed",
        "created": created,
        "payload": {},
        "result": {
            "ok": ok,
            "message": "" if ok else "fixture command failed",
        },
    }


def _success_response():
    return SimpleNamespace(success=lambda: True)


def _read_state(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def relay_env(bot_module, tmp_path, monkeypatch):
    state_path = tmp_path / "mt_result_state.json"
    batch_dir = tmp_path / "mt_batches"
    batch_dir.mkdir()
    state_path.write_text(
        json.dumps({"seen": {}, "since": 0}), encoding="utf-8")
    monkeypatch.setattr(bot_module, "MT_RESULT_STATE", str(state_path))
    monkeypatch.setattr(bot_module, "MT_BATCH_DIR", str(batch_dir))
    env = SimpleNamespace(
        bot=bot_module,
        state_path=state_path,
        batch_dir=batch_dir,
        requests=[],
    )

    def set_commands(customers, commands):
        def fake_control_request(method, path, body=None, timeout=15,
                                 control_url=None):
            env.requests.append((method, path))
            if path == "/api/customers":
                return 200, {
                    "customers": [
                        {"customer_id": cid, "feishu_chat_id": chat}
                        for cid, chat in customers
                    ]
                }
            if path.startswith("/api/command/list?customer_id="):
                cid = urllib.parse.unquote(path.split("customer_id=", 1)[1])
                return 200, {"commands": list(commands.get(cid, []))}
            raise AssertionError("unexpected control request: %s" % path)

        monkeypatch.setattr(bot_module, "control_request", fake_control_request)

    env.set_commands = set_commands
    return env


@pytest.mark.parametrize("error_style", ["typed", "legacy-runtime"])
def test_permanent_230013_marks_undeliverable_and_continues(
        relay_env, monkeypatch, error_style):
    bot = relay_env.bot
    relay_env.set_commands(
        [
            ("cust-rejected", "chat-rejected"),
            ("cust-ok", "chat-ok"),
        ],
        {
            "cust-rejected": [
                _command("cust-rejected", "cmd-230013", ok=False, created=10),
                _command("cust-rejected", "cmd-after-reject", ok=True, created=11),
            ],
            "cust-ok": [
                _command("cust-ok", "cmd-other-customer", ok=True, created=12),
            ],
        },
    )
    calls = []

    def fake_reply(chat_id, text, **kwargs):
        calls.append((chat_id, text))
        if chat_id == "chat-rejected" and "指令没有完成" in text:
            if error_style == "typed":
                raise bot.FeishuMessageRejected(
                    230013, "Bot has NO availability to this user")
            raise RuntimeError("Feishu rejected message: 230013")
        return _success_response()

    monkeypatch.setattr(bot, "reply", fake_reply)

    assert bot.poll_mt_results() == 2
    state = _read_state(relay_env.state_path)
    assert "cmd-230013" not in state["seen"]
    assert "cmd-after-reject" in state["seen"]
    assert "cmd-other-customer" in state["seen"]
    record = state["undeliverable"]["cmd-230013"]
    assert record["code"] == "230013"
    assert record["customer_id"] == "cust-rejected"
    assert record["chat_id"] == "chat-rejected"
    assert "230013" in record["error"]
    assert record["reason"] == "feishu_permanent_rejection"
    assert record["source"] == "command"
    assert record["recorded_at"] > 0
    assert state.get("delivery_retries", {}) == {}

    assert bot.poll_mt_results() == 0
    rejected_calls = [
        (chat, text) for chat, text in calls
        if chat == "chat-rejected" and "指令没有完成" in text
    ]
    assert len(rejected_calls) == 1
    assert sum(1 for chat, _ in calls if chat == "chat-ok") == 1
    assert sum(
        1 for chat, text in calls
        if chat == "chat-rejected" and "已完成" in text
    ) == 1


def test_transient_rejection_records_and_retries_next_poll(
        relay_env, monkeypatch):
    bot = relay_env.bot
    relay_env.set_commands(
        [
            ("cust-transient", "chat-transient"),
            ("cust-ok", "chat-ok"),
        ],
        {
            "cust-transient": [
                _command("cust-transient", "cmd-transient", ok=False, created=20),
                _command("cust-transient", "cmd-after-transient", ok=True, created=21),
            ],
            "cust-ok": [
                _command("cust-ok", "cmd-other-customer", ok=True, created=22),
            ],
        },
    )
    calls = []
    transient_attempts = {"count": 0}

    def fake_reply(chat_id, text, **kwargs):
        calls.append((chat_id, text))
        if chat_id == "chat-transient" and "指令没有完成" in text:
            transient_attempts["count"] += 1
            if transient_attempts["count"] == 1:
                raise bot.FeishuMessageRejected(
                    99991400, "request trigger frequency limit")
        return _success_response()

    monkeypatch.setattr(bot, "reply", fake_reply)

    assert bot.poll_mt_results() == 2
    state = _read_state(relay_env.state_path)
    assert "cmd-transient" not in state["seen"]
    assert "cmd-transient" not in state.get("undeliverable", {})
    retry = state["delivery_retries"]["cmd-transient"]
    assert retry["code"] == "99991400"
    assert retry["attempts"] == 1
    assert "99991400" in retry["error"]
    assert "cmd-after-transient" in state["seen"]
    assert "cmd-other-customer" in state["seen"]

    assert bot.poll_mt_results() == 1
    state = _read_state(relay_env.state_path)
    assert "cmd-transient" in state["seen"]
    assert "cmd-transient" not in state.get("delivery_retries", {})
    assert state.get("undeliverable", {}) == {}
    assert transient_attempts["count"] == 2
    assert sum(1 for chat, _ in calls if chat == "chat-ok") == 1
    assert sum(
        1 for chat, text in calls
        if chat == "chat-transient" and "已完成" in text
    ) == 1


def test_normal_command_delivery_is_unaffected(relay_env, monkeypatch):
    bot = relay_env.bot
    relay_env.set_commands(
        [("cust-normal", "chat-normal")],
        {
            "cust-normal": [
                _command("cust-normal", "cmd-normal", ok=True, created=30),
            ],
        },
    )
    calls = []

    def fake_reply(chat_id, text, **kwargs):
        calls.append((chat_id, text))
        return _success_response()

    monkeypatch.setattr(bot, "reply", fake_reply)

    assert bot.poll_mt_results() == 1
    state = _read_state(relay_env.state_path)
    assert "cmd-normal" in state["seen"]
    assert state.get("undeliverable", {}) == {}
    assert state.get("delivery_retries", {}) == {}
    assert len(calls) == 1
    assert calls[0][0] == "chat-normal"

    assert bot.poll_mt_results() == 0
    assert len(calls) == 1


def test_reply_normal_success_and_rejection_exception_code(
        relay_env, monkeypatch):
    bot = relay_env.bot
    response = {"value": SimpleNamespace(success=lambda: True, code=0, msg="ok")}

    class _MessageApi:
        def __init__(self):
            self.requests = []

        def create(self, req):
            self.requests.append(req)
            return response["value"]

    api = _MessageApi()
    fake_client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=api)))
    monkeypatch.setattr(bot, "client", fake_client)

    sent = bot.reply("chat-normal", "正常消息")
    assert sent is response["value"]
    assert len(api.requests) == 1

    response["value"] = SimpleNamespace(
        success=lambda: False, code=230013,
        msg="Bot has NO availability to this user")
    with pytest.raises(bot.FeishuMessageRejected) as excinfo:
        bot.reply("chat-rejected", "不可达消息")
    assert excinfo.value.code == 230013
    assert excinfo.value.permanent is True
    assert str(excinfo.value) == "Feishu rejected message: 230013"
    assert len(api.requests) == 2


def _notice_state(key, command_id="cmd-notice", customer_id="cust-notice", chat_id="chat-notice"):
    return {
        "seen": {},
        "since": 0,
        "results": {},
        "notifications": {
            key: {
                "command_id": command_id,
                "customer_id": customer_id,
                "chat_id": chat_id,
                "text": "result notice",
                "status": "pending",
                "attempts": 0,
            }
        },
    }


def test_notification_permanent_rejection_is_undeliverable_without_retry(
        relay_env, monkeypatch):
    bot = relay_env.bot
    key = "notice-permanent-230013"
    state = _notice_state(key)
    monkeypatch.setattr(
        bot, "lookup_customer",
        lambda chat_id, **_kw: {"customer_id": "cust-notice"})
    calls = []

    def reject(chat_id, text, **kwargs):
        calls.append((chat_id, text, kwargs))
        raise bot.FeishuMessageRejected(
            230013, "Bot has NO availability to this user")

    monkeypatch.setattr(bot, "reply_with_deadline", reject)

    assert bot._mt_flush_notifications(state) == 0
    assert len(calls) == 1
    notice = state["notifications"][key]
    assert notice["status"] == "undeliverable"
    assert notice["rejected_code"] == "230013"
    assert "sent_at" not in notice
    assert "cmd-notice" not in state["seen"]
    record = state["undeliverable"]["cmd-notice"]
    assert record["code"] == "230013"
    assert record["source"] == "notification"

    restored = _read_state(relay_env.state_path)
    assert bot._mt_flush_notifications(restored) == 0
    assert len(calls) == 1
    assert restored["notifications"][key]["status"] == "undeliverable"


def test_notification_transient_rejection_retries_next_flush(
        relay_env, monkeypatch):
    bot = relay_env.bot
    key = "notice-transient-99991400"
    state = _notice_state(key)
    monkeypatch.setattr(
        bot, "lookup_customer",
        lambda chat_id, **_kw: {"customer_id": "cust-notice"})
    calls = []

    def flaky_send(chat_id, text, **kwargs):
        calls.append((chat_id, text, kwargs))
        if len(calls) == 1:
            raise bot.FeishuMessageRejected(
                99991400, "request trigger frequency limit")
        return _success_response()

    monkeypatch.setattr(bot, "reply_with_deadline", flaky_send)

    assert bot._mt_flush_notifications(state) == 0
    notice = state["notifications"][key]
    assert notice["status"] == "pending"
    assert notice["last_attempt_outcome"] == "rejected_not_sent"
    assert "sent_at" not in notice
    assert len(calls) == 1

    restored = _read_state(relay_env.state_path)
    assert bot._mt_flush_notifications(restored) == 1
    notice = restored["notifications"][key]
    assert notice["status"] == "sent"
    assert notice.get("sent_at") is not None
    assert "cmd-notice" in restored["seen"]
    assert len(calls) == 2

    assert bot._mt_flush_notifications(restored) == 0
    assert len(calls) == 2


def test_permanent_classification_requires_structured_or_exact_legacy(
        relay_env):
    bot = relay_env.bot
    local = bot._mt_reply_failure_info(
        PermissionError(13, "Permission denied", "/tmp/local.json"))
    assert local["permanent"] is False
    assert local["feishu_rejected"] is False

    wrapped = bot._mt_reply_failure_info(
        RuntimeError("Feishu rejected message: 230013 (wrapped)"))
    assert wrapped["permanent"] is False
    assert wrapped["feishu_rejected"] is False

    class _BogusRejection(Exception):
        code = 230013
        permanent = True

    bogus = bot._mt_reply_failure_info(_BogusRejection("Permission denied"))
    assert bogus["permanent"] is False
    assert bogus["code"] == ""

    legacy = bot._mt_reply_failure_info(
        RuntimeError("Feishu rejected message: 230013"))
    assert legacy["permanent"] is True
    assert legacy["feishu_rejected"] is True
    assert legacy["code"] == "230013"

    transient = bot._mt_reply_failure_info(
        RuntimeError("Feishu rejected message: 99991400"))
    assert transient["permanent"] is False
    assert transient["feishu_rejected"] is True


def test_local_permission_error_is_retried_not_marked_undeliverable(
        relay_env, monkeypatch):
    bot = relay_env.bot
    relay_env.set_commands(
        [("cust-local", "chat-local")],
        {"cust-local": [_command("cust-local", "cmd-local")]},
    )

    def local_failure(*args, **kwargs):
        raise PermissionError(13, "Permission denied", "/tmp/local-result.json")

    monkeypatch.setattr(bot, "_mt_reply_result", local_failure)
    bot.poll_mt_results()
    state = _read_state(relay_env.state_path)
    assert "cmd-local" not in state.get("undeliverable", {})
    assert "cmd-local" not in state["seen"]
    retry = state["delivery_retries"]["cmd-local"]
    assert retry["customer_id"] == "cust-local"
    assert retry["chat_id"] == "chat-local"
    assert retry["code"] == ""
    assert retry["attempts"] == 1


def test_notification_transient_rejection_recovers_after_dedup_window(
        relay_env, monkeypatch):
    bot = relay_env.bot
    clock = [1800000000.0]
    monkeypatch.setattr(bot.time, "time", lambda: clock[0])
    monkeypatch.setattr(
        bot, "lookup_customer",
        lambda *args, **kwargs: {"customer_id": "cust-notice"})
    state = _notice_state("notice-window")
    attempts = []

    def send(chat_id, text, *, deadline, **kwargs):
        bot._reply_step_timeout(deadline, "message send")
        attempts.append(clock[0])
        if len(attempts) == 1:
            raise bot.FeishuMessageRejected(
                99991400, "request trigger frequency limit")
        return _success_response()

    monkeypatch.setattr(bot, "reply_with_deadline", send)
    assert bot._mt_flush_notifications(state) == 0
    rejected = state["notifications"]["notice-window"]
    assert rejected["status"] == "pending"
    assert rejected["last_attempt_outcome"] == "rejected_not_sent"
    assert rejected["first_attempt_audit_at"] == clock[0]

    clock[0] += bot.SCHED_OUTBOX_DEDUP_WINDOW_SECONDS + 1
    state = _read_state(relay_env.state_path)
    assert bot._mt_flush_notifications(state) == 1
    sent = state["notifications"]["notice-window"]
    assert sent["status"] == "sent"
    assert sent["attempts"] == 2
    assert sent["first_attempt_at"] == clock[0]
    assert sent["first_attempt_audit_at"] == 1800000000.0
    assert sent["first_attempt_at"] > sent["first_attempt_audit_at"]
    assert len(attempts) == 2


def test_notification_unknown_after_transient_rejection_stays_reconcile_only(
        relay_env, monkeypatch):
    bot = relay_env.bot
    state = _notice_state("notice-unknown")
    monkeypatch.setattr(
        bot, "lookup_customer",
        lambda *args, **kwargs: {"customer_id": "cust-notice"})
    calls = []

    def send(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise bot.FeishuMessageRejected(
                99991400, "request trigger frequency limit")
        raise TimeoutError("unknown outcome")

    monkeypatch.setattr(bot, "reply_with_deadline", send)
    bot._mt_flush_notifications(state)
    bot._mt_flush_notifications(state)
    notice = state["notifications"]["notice-unknown"]
    assert notice["status"] == "needs_reconcile"
    assert notice["attempts"] == 2
    first_attempt_at = notice["first_attempt_at"]
    bot._mt_flush_notifications(state)
    assert len(calls) == 2
    assert notice["status"] == "needs_reconcile"
    assert notice["first_attempt_at"] == first_attempt_at
    assert "notice-unknown" not in state["seen"]


def test_permanent_rejection_tombstone_survives_retention_without_blocking_others(
        relay_env, monkeypatch):
    bot = relay_env.bot
    clock = [1800000000.0]
    monkeypatch.setattr(bot.time, "time", lambda: clock[0])
    relay_env.set_commands(
        [("cust", "chat")],
        {"cust": [_command("cust", "cmd-reject", ok=False, created=clock[0])]},
    )
    rejected_attempts = []

    def fake_reply(chat_id, text, **kwargs):
        if chat_id == "chat" and "指令没有完成" in text:
            rejected_attempts.append(clock[0])
            raise bot.FeishuMessageRejected(
                230013, "Bot has NO availability to this user")
        return _success_response()

    monkeypatch.setattr(bot, "reply", fake_reply)
    bot.poll_mt_results()
    state = _read_state(relay_env.state_path)
    assert state["since"] == 0
    assert "cmd-reject" not in state["seen"]
    assert "cmd-reject" in state["undeliverable"]

    clock[0] += 7 * 86400 + 1
    relay_env.set_commands(
        [("cust", "chat")],
        {
            "cust": [
                _command("cust", "cmd-reject", ok=False, created=1800000000.0),
                _command("cust", "cmd-other", ok=True, created=clock[0]),
            ],
        },
    )
    bot.poll_mt_results()
    state = _read_state(relay_env.state_path)
    assert len(rejected_attempts) == 1
    assert "cmd-reject" not in state["seen"]
    assert "cmd-reject" in state["undeliverable"]
    assert "cmd-other" in state["seen"]
    assert state["since"] == 0


def test_retry_command_discovered_by_id_after_leaving_command_list(
        relay_env, monkeypatch):
    bot = relay_env.bot
    command = _command("cust", "cmd-leave")
    relay_env.set_commands([("cust", "chat")], {"cust": [command]})
    calls = []

    def send(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise bot.FeishuMessageRejected(
                99991400, "request trigger frequency limit")
        return _success_response()

    monkeypatch.setattr(bot, "reply", send)
    bot.poll_mt_results()
    state = _read_state(relay_env.state_path)
    assert "cmd-leave" in state["delivery_retries"]

    requested = []

    def control(method, path, **kwargs):
        requested.append(path)
        if path == "/api/customers":
            return 200, {"customers": [
                {"customer_id": "cust", "chat_id": "chat"}]}
        if path.startswith("/api/command/list"):
            return 200, {"commands": []}
        if path == "/api/command/cmd-leave":
            return 200, {"command": command}
        raise AssertionError(path)

    monkeypatch.setattr(bot, "control_request", control)
    bot.poll_mt_results()
    state = _read_state(relay_env.state_path)
    assert "/api/command/cmd-leave" in requested
    assert "cmd-leave" in state["seen"]
    assert "cmd-leave" not in state.get("delivery_retries", {})
    assert len(calls) == 2


@pytest.mark.parametrize("bad_command", [
    _command("other-customer", "cmd-guard"),
    {"command_id": "cmd-guard", "customer_id": "cust", "kind": "status",
     "status": "running", "created": 1800000000.0, "payload": {}, "result": {}},
    {"command_id": "cmd-guard", "customer_id": "cust", "chat_id": "other-chat",
     "kind": "status", "status": "done", "created": 1800000000.0,
     "payload": {}, "result": {"ok": True}},
])
def test_retry_command_id_fetch_validates_owner_chat_and_terminal_state(
        relay_env, monkeypatch, bad_command):
    bot = relay_env.bot
    command = _command("cust", "cmd-guard")
    relay_env.set_commands([("cust", "chat")], {"cust": [command]})
    calls = []

    def send(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise bot.FeishuMessageRejected(
                99991400, "request trigger frequency limit")
        return _success_response()

    monkeypatch.setattr(bot, "reply", send)
    bot.poll_mt_results()

    def control(method, path, **kwargs):
        if path == "/api/customers":
            return 200, {"customers": [
                {"customer_id": "cust", "chat_id": "chat"}]}
        if path.startswith("/api/command/list"):
            return 200, {"commands": []}
        if path == "/api/command/cmd-guard":
            return 200, {"command": bad_command}
        raise AssertionError(path)

    monkeypatch.setattr(bot, "control_request", control)
    bot.poll_mt_results()
    state = _read_state(relay_env.state_path)
    assert "cmd-guard" not in state["seen"]
    assert "cmd-guard" in state["delivery_retries"]
    assert len(calls) == 1

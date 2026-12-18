"""F5 regression: expired scheduler state and notifications share an outbox."""

from __future__ import annotations

import copy
import datetime as dt
import importlib.util
import io
import json
import sys
import threading
import time as real_time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest


ROOT = Path(__file__).resolve().parents[1]
BOT_DIR = ROOT / "feishu_publish_bot"
BASE_TS = 1_800_000_000.0
MAX_WAIT = 120.0
CHAT_ID = "chat-f5"
CUSTOMER_ID = "customer-f5"
DEVICE_ID = "device-f5"


@pytest.fixture(scope="module")
def bot_module():
    inserted = str(BOT_DIR) not in sys.path
    if inserted:
        sys.path.insert(0, str(BOT_DIR))
    try:
        spec = importlib.util.spec_from_file_location(
            "bot_p1_f5_outbox", BOT_DIR / "bot.py")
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


class _FakeClock:
    def __init__(self, now):
        self.now = float(now)

    def time(self):
        return self.now

    def __getattr__(self, name):
        return getattr(real_time, name)


class _FakeFuture:
    def __init__(self, value=0):
        self._value = value

    def add_done_callback(self, callback):
        callback(self)

    def result(self):
        return self._value

    def exception(self):
        return None


class _RecordingDispatchPool:
    def __init__(self):
        self.calls = []

    def submit(self, fn, *args, **kwargs):
        self.calls.append((fn, args, kwargs))
        return _FakeFuture(0)


class _ImmediateNotifyPool:
    def __init__(self):
        self.calls = []

    def submit(self, fn, *args, **kwargs):
        self.calls.append((fn, args, kwargs))
        try:
            value = fn(*args, **kwargs)
        except Exception as exc:
            value = exc
        return _FakeFuture(value)


class _SimulatedCrash(BaseException):
    pass


class _RaisingNotifyPool:
    def __init__(self, exc):
        self.exc = exc
        self.calls = []

    def submit(self, fn, *args, **kwargs):
        self.calls.append((fn, args, kwargs))
        raise self.exc


def _iso(ts):
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).isoformat()


def _batch(batch_id, *, due_ts, wait_started_at=None):
    item = {
        "index": 1,
        "status": "scheduled",
        "schedule_at": _iso(due_ts),
        "plan_id": "plan-f5",
        "content_hash": "d" * 64,
        "confirm_token": "confirm-f5",
        "plan_path": r"C:\data\run\plan-f5.json",
        "preview_path": r"C:\data\run\preview-f5.json",
        "plan_data": {
            "plan_id": "plan-f5",
            "schedule_at": _iso(due_ts),
            "compliance": {"content_hash": "d" * 64},
            "piece": {},
        },
        "device_id": DEVICE_ID,
        "title": "F5 outbox regression",
    }
    if wait_started_at is not None:
        item["wait_started_at"] = wait_started_at
    return {
        "batch_id": batch_id,
        "chat_id": CHAT_ID,
        "customer_id": CUSTOMER_ID,
        "device_id": DEVICE_ID,
        "status": "scheduled",
        "draft_revision": 1,
        "items": [item],
    }


def _reset_scheduler(bot):
    with bot._SCHED_ACTIVE_LOCK:
        bot._SCHED_ACTIVE_TOTAL = 0
        bot._SCHED_ACTIVE_BY_CUSTOMER.clear()
        bot._SCHED_RUNNING_ITEMS.clear()
        bot._SCHED_METRICS.clear()
        bot._SCHED_METRICS.update({"skipped_late": 0, "saturated": 0})


@pytest.fixture
def sched_env(bot_module, tmp_path, monkeypatch):
    batch_dir = tmp_path / "mt_batches"
    batch_dir.mkdir()
    monkeypatch.setattr(bot_module, "MT_BATCH_DIR", str(batch_dir))
    monkeypatch.setattr(bot_module, "SCHED_MAX_WAIT_SECONDS", MAX_WAIT)
    _reset_scheduler(bot_module)
    clock = _FakeClock(BASE_TS)
    monkeypatch.setattr(bot_module, "time", clock)
    monkeypatch.setattr(bot_module, "_SCHED_DISPATCH_POOL", _RecordingDispatchPool())
    monkeypatch.setattr(bot_module, "_SCHED_NOTIFY_POOL", _ImmediateNotifyPool())
    replies = []

    def _ack_reply(*a, **k):
        replies.append((a, k))
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot_module, "reply", _ack_reply)
    monkeypatch.setattr(
        bot_module, "lookup_customer",
        lambda *_a, **_k: {"customer_id": CUSTOMER_ID})
    return SimpleNamespace(
        bot=bot_module,
        batch_dir=batch_dir,
        clock=clock,
        replies=replies,
    )


def _raw_batch(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _reset_outbox_state(bot):
    _reset_scheduler(bot)
    with bot._SCHED_ACTIVE_LOCK:
        bot._SCHED_COUNTED_EVENTS.clear()
        bot._SCHED_OUTBOX_INFLIGHT.clear()


def _install_real_reply(bot, monkeypatch, *, client):
    src = (BOT_DIR / "bot.py").read_text(encoding="utf-8")
    reply_src = src[src.index("def reply(chat_id, text, *, message_id=None):"):
                    src.index("\nLLM_MODEL =")]
    ns = dict(bot.__dict__)
    ns["client"] = client
    ns["_hist_add"] = lambda *a: None
    exec(reply_src, ns)
    monkeypatch.setattr(bot, "reply", ns["reply"])
    return ns["reply"]


class _MemoryTokenCache:
    def __init__(self, initial=None):
        self.values = dict(initial or {})

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, expire):
        self.values[key] = value


def _real_lark_client(app_id):
    import lark_oapi as lark

    return (
        lark.Client.builder()
        .app_id(app_id)
        .app_secret("not-a-real-secret")
        .build()
    )


def _seed_first_attempt_crash(env, monkeypatch, batch_id):
    bot = env.bot
    batch = _batch(
        batch_id,
        due_ts=BASE_TS - 5.0,
        wait_started_at=BASE_TS - MAX_WAIT - 5.0,
    )
    bot.save_mt_batch(copy.deepcopy(batch))
    path = env.batch_dir / (batch_id + ".json")
    deliveries = []

    def crash_after_accept(chat, text, *, message_id):
        deliveries.append(env.clock.now)
        raise _SimulatedCrash("accepted before local acknowledgement")

    monkeypatch.setattr(bot, "reply", crash_after_accept)
    with pytest.raises(_SimulatedCrash):
        bot._dispatch_due_batches(async_mode=False)
    return path, deliveries


def _seed_pending_outbox(env, batch_id, *, text="pending first send"):
    bot = env.bot
    state = _batch(
        batch_id,
        due_ts=BASE_TS - 5.0,
        wait_started_at=BASE_TS - MAX_WAIT - 5.0,
    )
    state["status"] = "expired"
    state["items"][0]["status"] = "expired"
    event_id = bot._sched_outbox_add(
        state, kind="skipped_late", item=state["items"][0],
        chat_id=CHAT_ID, text=text, now=env.clock.now)
    bot.save_mt_batch(state)
    path = env.batch_dir / (batch_id + ".json")
    return path, event_id


def test_crash_after_expired_save_recovers_notice_and_count_once(sched_env, monkeypatch):
    bot = sched_env.bot
    batch = _batch(
        "batch-f5-crash-save",
        due_ts=BASE_TS - 5.0,
        wait_started_at=BASE_TS - MAX_WAIT - 5.0,
    )
    bot.save_mt_batch(copy.deepcopy(batch))
    path = sched_env.batch_dir / (batch["batch_id"] + ".json")
    real_save = bot.save_mt_batch
    crashed = {"done": False}

    def save_then_crash(state):
        real_save(state)
        if (not crashed["done"]
                and any(item.get("status") == "expired"
                        for item in state.get("items") or [])):
            crashed["done"] = True
            raise _SimulatedCrash("process died immediately after durable save")

    monkeypatch.setattr(bot, "save_mt_batch", save_then_crash)
    with pytest.raises(_SimulatedCrash):
        bot._dispatch_due_batches(async_mode=True)

    persisted = _raw_batch(path)
    assert persisted["status"] == "expired"
    assert persisted["items"][0]["status"] == "expired"
    outbox = persisted["sched_outbox"]
    assert len(outbox) == 1
    event = next(iter(outbox.values()))
    assert event["kind"] == "skipped_late"
    assert event["status"] == "pending"
    assert event["chat_id"] == CHAT_ID
    assert "排队超过" in event["text"]
    assert sched_env.replies == []
    assert bot._SCHED_METRICS["skipped_late"] == 0

    monkeypatch.setattr(bot, "save_mt_batch", real_save)
    _reset_scheduler(bot)

    assert bot._dispatch_due_batches(async_mode=True) == 0
    assert bot._SCHED_METRICS["skipped_late"] == 1
    assert len(sched_env.replies) == 1
    assert "排队超过" in sched_env.replies[0][0][1]
    recovered = _raw_batch(path)
    recovered_event = next(iter(recovered["sched_outbox"].values()))
    assert recovered_event["status"] == "sent"
    assert recovered_event["sent_at"] is not None

    assert bot._dispatch_due_batches(async_mode=True) == 0
    assert bot._SCHED_METRICS["skipped_late"] == 1
    assert len(sched_env.replies) == 1


def test_crash_before_notify_after_count_recovers_without_duplicates(sched_env, monkeypatch):
    bot = sched_env.bot
    batch = _batch(
        "batch-f5-crash-notify",
        due_ts=BASE_TS - 5.0,
        wait_started_at=BASE_TS - MAX_WAIT - 5.0,
    )
    bot.save_mt_batch(copy.deepcopy(batch))
    path = sched_env.batch_dir / (batch["batch_id"] + ".json")
    monkeypatch.setattr(
        bot, "_SCHED_NOTIFY_POOL",
        _RaisingNotifyPool(_SimulatedCrash("process died before notification")))

    with pytest.raises(_SimulatedCrash):
        bot._dispatch_due_batches(async_mode=True)

    persisted = _raw_batch(path)
    assert persisted["items"][0]["status"] == "expired"
    event = next(iter(persisted["sched_outbox"].values()))
    assert event["status"] == "pending"
    assert sched_env.replies == []

    _reset_scheduler(bot)
    monkeypatch.setattr(bot, "_SCHED_NOTIFY_POOL", _ImmediateNotifyPool())

    assert bot._dispatch_due_batches(async_mode=True) == 0
    assert bot._SCHED_METRICS["skipped_late"] == 1
    assert len(sched_env.replies) == 1
    event = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert event["status"] == "sent"

    assert bot._dispatch_due_batches(async_mode=True) == 0
    assert bot._SCHED_METRICS["skipped_late"] == 1
    assert len(sched_env.replies) == 1


def test_notification_pool_rejection_keeps_outbox_and_retries_once(sched_env, monkeypatch):
    bot = sched_env.bot
    batch = _batch(
        "batch-f5-pool-reject",
        due_ts=BASE_TS - 5.0,
        wait_started_at=BASE_TS - MAX_WAIT - 5.0,
    )
    bot.save_mt_batch(copy.deepcopy(batch))
    path = sched_env.batch_dir / (batch["batch_id"] + ".json")
    monkeypatch.setattr(
        bot, "_SCHED_NOTIFY_POOL",
        _RaisingNotifyPool(RuntimeError("notify pool rejected")))

    assert bot._dispatch_due_batches(async_mode=True) == 0
    assert bot._SCHED_METRICS["skipped_late"] == 1
    assert sched_env.replies == []
    persisted = _raw_batch(path)
    event = next(iter(persisted["sched_outbox"].values()))
    assert event["status"] == "pending"

    _reset_scheduler(bot)
    monkeypatch.setattr(bot, "_SCHED_NOTIFY_POOL", _ImmediateNotifyPool())

    assert bot._dispatch_due_batches(async_mode=True) == 0
    assert bot._SCHED_METRICS["skipped_late"] == 1
    assert len(sched_env.replies) == 1
    event = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert event["status"] == "sent"

    assert bot._dispatch_due_batches(async_mode=True) == 0
    assert bot._SCHED_METRICS["skipped_late"] == 1
    assert len(sched_env.replies) == 1


def test_missed_window_uses_same_outbox_and_recovers(sched_env, monkeypatch):
    bot = sched_env.bot
    batch = _batch("batch-f5-missed-window", due_ts=BASE_TS - 601.0)
    bot.save_mt_batch(copy.deepcopy(batch))
    path = sched_env.batch_dir / (batch["batch_id"] + ".json")
    real_save = bot.save_mt_batch
    crashed = {"done": False}

    def save_then_crash(state):
        real_save(state)
        if (not crashed["done"]
                and any(item.get("status") == "expired"
                        for item in state.get("items") or [])):
            crashed["done"] = True
            raise _SimulatedCrash("crash after missed-window save")

    monkeypatch.setattr(bot, "save_mt_batch", save_then_crash)
    with pytest.raises(_SimulatedCrash):
        bot._dispatch_due_batches(async_mode=True)

    persisted = _raw_batch(path)
    event = next(iter(persisted["sched_outbox"].values()))
    assert persisted["status"] == "expired"
    assert event["kind"] == "missed_window"
    assert event["status"] == "pending"

    monkeypatch.setattr(bot, "save_mt_batch", real_save)
    _reset_scheduler(bot)

    assert bot._dispatch_due_batches(async_mode=True) == 0
    assert bot._SCHED_METRICS["skipped_late"] == 0
    assert len(sched_env.replies) == 1
    assert "排期已过" in sched_env.replies[0][0][1]

    assert bot._dispatch_due_batches(async_mode=True) == 0
    assert bot._SCHED_METRICS["skipped_late"] == 0
    assert len(sched_env.replies) == 1


def test_remote_accept_without_local_ack_after_uuid_window_marks_needs_reconcile(
        sched_env, monkeypatch):
    bot = sched_env.bot
    batch = _batch(
        "batch-f5-uuid-window",
        due_ts=BASE_TS - 5.0,
        wait_started_at=BASE_TS - MAX_WAIT - 5.0,
    )
    bot.save_mt_batch(copy.deepcopy(batch))
    path = sched_env.batch_dir / (batch["batch_id"] + ".json")
    deliveries = []
    attempts = []

    def receiver(chat, text, *, message_id):
        attempts.append(message_id)
        deliveries.append(message_id)
        if len(attempts) == 1:
            raise _SimulatedCrash("accepted remotely, died before sent save")
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "reply", receiver)
    with pytest.raises(_SimulatedCrash):
        bot._dispatch_due_batches(async_mode=False)

    crashed = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert crashed["status"] == "sending"
    assert crashed["attempts"] == 1
    assert crashed["first_attempt_at"] == pytest.approx(BASE_TS)
    assert crashed["attempt_times"] == pytest.approx([BASE_TS])

    sched_env.clock.now += 3601.0
    _reset_scheduler(bot)
    with bot._SCHED_ACTIVE_LOCK:
        bot._SCHED_COUNTED_EVENTS.clear()
        bot._SCHED_OUTBOX_INFLIGHT.clear()

    assert bot._dispatch_due_batches(async_mode=False) == 0
    assert len(deliveries) == 1
    assert len(attempts) == 1
    reconciled = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert reconciled["status"] == "needs_reconcile"
    assert reconciled["needs_reconcile_at"] == pytest.approx(BASE_TS + 3601.0)
    assert bot._SCHED_METRICS["needs_reconcile"] == 1
    assert len(bot._SCHED_OUTBOX_INFLIGHT) == 0

    assert bot._dispatch_due_batches(async_mode=False) == 0
    assert len(attempts) == 1
    assert bot._SCHED_METRICS["needs_reconcile"] == 1


def test_attempt_within_uuid_window_does_not_retry_and_marks_needs_reconcile(
        sched_env, monkeypatch):
    bot = sched_env.bot
    batch = _batch(
        "batch-f5-retry-window",
        due_ts=BASE_TS - 5.0,
        wait_started_at=BASE_TS - MAX_WAIT - 5.0,
    )
    bot.save_mt_batch(copy.deepcopy(batch))
    path = sched_env.batch_dir / (batch["batch_id"] + ".json")
    attempts = []

    def receiver(chat, text, *, message_id):
        attempts.append(message_id)
        if len(attempts) == 1:
            raise RuntimeError("response lost")
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "reply", receiver)
    assert bot._dispatch_due_batches(async_mode=False) == 0
    first = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert first["status"] == "needs_reconcile"
    assert first["reconcile_reason"] == "send_outcome_unknown"
    assert first["attempts"] == 1
    assert len(attempts) == 1
    assert bot._SCHED_METRICS["needs_reconcile"] == 1

    sched_env.clock.now += 120.0
    assert bot._dispatch_due_batches(async_mode=False) == 0
    assert len(attempts) == 1
    reconciled = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert reconciled["status"] == "needs_reconcile"
    assert reconciled["reconcile_reason"] == "send_outcome_unknown"
    assert reconciled["attempts"] == 1
    assert reconciled["attempt_times"] == pytest.approx([BASE_TS])
    assert bot._SCHED_METRICS["needs_reconcile"] == 1

    assert bot._dispatch_due_batches(async_mode=False) == 0
    assert len(attempts) == 1
    assert bot._SCHED_METRICS["needs_reconcile"] == 1


def test_pending_first_attempt_sends_once_and_marks_sent(sched_env, monkeypatch):
    bot = sched_env.bot
    path, event_id = _seed_pending_outbox(
        sched_env, "batch-f5-pending-first")
    calls = []

    def receiver(chat, text, *, message_id):
        calls.append(message_id)
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "reply", receiver)

    assert bot._dispatch_due_batches(async_mode=False) == 0
    event = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert calls == [event_id]
    assert event["status"] == "sent"
    assert event["attempts"] == 1
    assert event["sent_at"] == pytest.approx(BASE_TS)

    assert bot._dispatch_due_batches(async_mode=False) == 0
    assert len(calls) == 1


def test_sending_status_without_attempt_metadata_is_not_resent(
        sched_env, monkeypatch):
    bot = sched_env.bot
    batch = _batch(
        "batch-f5-sending-legacy",
        due_ts=BASE_TS - 5.0,
        wait_started_at=BASE_TS - MAX_WAIT - 5.0,
    )
    bot.save_mt_batch(copy.deepcopy(batch))
    path = sched_env.batch_dir / (batch["batch_id"] + ".json")
    raw = _raw_batch(path)
    raw["status"] = "expired"
    raw["items"][0]["status"] = "expired"
    event_id = bot._sched_outbox_add(
        raw, kind="skipped_late", item=raw["items"][0], chat_id=CHAT_ID,
        text="legacy sending without metadata", now=BASE_TS)
    raw["sched_outbox"][event_id]["status"] = "sending"
    path.write_text(json.dumps(raw), encoding="utf-8")
    calls = []
    monkeypatch.setattr(
        bot, "reply",
        lambda *a, **k: calls.append((a, k)) or SimpleNamespace(
            success=lambda: True))

    assert bot._dispatch_due_batches(async_mode=False) == 0
    assert calls == []
    event = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert event["status"] == "needs_reconcile"
    assert event["reconcile_reason"] == "previous_attempt_unknown"


def test_reply_returning_none_does_not_mark_event_sent(sched_env, monkeypatch):
    bot = sched_env.bot
    batch = _batch(
        "batch-f5-no-ack",
        due_ts=BASE_TS - 5.0,
        wait_started_at=BASE_TS - MAX_WAIT - 5.0,
    )
    bot.save_mt_batch(copy.deepcopy(batch))
    path = sched_env.batch_dir / (batch["batch_id"] + ".json")
    calls = []
    monkeypatch.setattr(bot, "reply", lambda *a, **k: calls.append((a, k)))

    assert bot._dispatch_due_batches(async_mode=False) == 0
    event = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert len(calls) == 1
    assert event["status"] == "needs_reconcile"
    assert event["reconcile_reason"] == "send_outcome_unknown"
    assert event.get("sent_at") is None
    assert event["attempts"] == 1
    assert event["attempt_times"] == pytest.approx([BASE_TS])


def test_real_reply_without_client_is_not_marked_sent(sched_env, monkeypatch):
    bot = sched_env.bot
    batch = _batch(
        "batch-f5-real-no-client",
        due_ts=BASE_TS - 5.0,
        wait_started_at=BASE_TS - MAX_WAIT - 5.0,
    )
    bot.save_mt_batch(copy.deepcopy(batch))
    path = sched_env.batch_dir / (batch["batch_id"] + ".json")
    src = (BOT_DIR / "bot.py").read_text(encoding="utf-8")
    reply_src = src[src.index("def reply(chat_id, text, *, message_id=None):"):
                    src.index("\nLLM_MODEL =")]
    ns = dict(bot.__dict__)
    ns["client"] = None
    ns["_hist_add"] = lambda *a: None
    exec(reply_src, ns)
    monkeypatch.setattr(bot, "reply", ns["reply"])

    assert bot._dispatch_due_batches(async_mode=False) == 0
    event = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert event["status"] == "sending"
    assert event.get("sent_at") is None


def test_exact_dedup_cutoff_marks_needs_reconcile_without_retry(
        sched_env, monkeypatch):
    bot = sched_env.bot
    batch = _batch(
        "batch-f5-exact-cutoff",
        due_ts=BASE_TS - 5.0,
        wait_started_at=BASE_TS - MAX_WAIT - 5.0,
    )
    bot.save_mt_batch(copy.deepcopy(batch))
    path = sched_env.batch_dir / (batch["batch_id"] + ".json")

    def crash_after_accept(chat, text, *, message_id):
        raise _SimulatedCrash("accepted before local acknowledgement")

    monkeypatch.setattr(bot, "reply", crash_after_accept)
    with pytest.raises(_SimulatedCrash):
        bot._dispatch_due_batches(async_mode=False)

    sched_env.clock.now = BASE_TS + 3600.0
    calls = []

    def recording_reply(*a, **k):
        calls.append((a, k))
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "reply", recording_reply)
    _reset_outbox_state(bot)

    assert bot._dispatch_due_batches(async_mode=False) == 0
    event = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert calls == []
    assert event["status"] == "needs_reconcile"
    assert event["reconcile_reason"] == "dedup_window_expired"
    assert event["attempts"] == 1


def test_real_reply_retry_cannot_cross_dedup_window(sched_env, monkeypatch):
    bot = sched_env.bot
    batch = _batch(
        "batch-f5-cross-window",
        due_ts=BASE_TS - 5.0,
        wait_started_at=BASE_TS - MAX_WAIT - 5.0,
    )
    bot.save_mt_batch(copy.deepcopy(batch))
    path = sched_env.batch_dir / (batch["batch_id"] + ".json")
    deliveries = []

    def crash_after_accept(chat, text, *, message_id):
        deliveries.append(sched_env.clock.now)
        raise _SimulatedCrash("accepted before local acknowledgement")

    monkeypatch.setattr(bot, "reply", crash_after_accept)
    with pytest.raises(_SimulatedCrash):
        bot._dispatch_due_batches(async_mode=False)

    sched_env.clock.now = BASE_TS + 3599.5
    calls = []

    def create(req):
        calls.append(sched_env.clock.now)
        if sched_env.clock.now - deliveries[-1] >= 3600:
            deliveries.append(sched_env.clock.now)
        if len(calls) == 1:
            raise ConnectionError("deduplicated request, response lost")
        return SimpleNamespace(success=lambda: True)

    _install_real_reply(
        bot, monkeypatch,
        client=SimpleNamespace(im=SimpleNamespace(
            v1=SimpleNamespace(message=SimpleNamespace(create=create)))))
    monkeypatch.setattr(
        sched_env.clock, "sleep",
        lambda delay: setattr(sched_env.clock, "now", sched_env.clock.now + delay))
    _reset_outbox_state(bot)

    assert bot._dispatch_due_batches(async_mode=False) == 0
    event = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert len(deliveries) == 1
    assert calls == []
    assert event["status"] == "needs_reconcile"
    assert event["attempts"] == 1


def test_real_reply_rechecks_deadline_before_internal_retry(
        sched_env, monkeypatch):
    from lark_oapi.core.http import transport
    from lark_oapi.core.token.manager import TokenManager

    bot = sched_env.bot
    app_id = "isolated-f5-retry-deadline"
    send_timeout = 30.0
    monkeypatch.setattr(
        bot, "REPLY_SEND_TIMEOUT_SECONDS", send_timeout, raising=False)
    calls = []
    sleeps = []
    monkeypatch.setattr(
        TokenManager, "cache",
        _MemoryTokenCache({
            "self_tenant_token:%s" % app_id: "isolated-token",
        }))

    def request(method, url, **kw):
        assert url.endswith("/im/v1/messages")
        assert kw["timeout"] <= send_timeout
        calls.append((sched_env.clock.now - BASE_TS, kw["timeout"]))
        sched_env.clock.now += send_timeout
        raise TimeoutError("request timed out before response")

    monkeypatch.setattr(transport.requests, "request", request)
    _install_real_reply(
        bot, monkeypatch, client=_real_lark_client(app_id))

    def fake_sleep(delay):
        sleeps.append(delay)
        sched_env.clock.now += delay

    monkeypatch.setattr(sched_env.clock, "sleep", fake_sleep)
    deadline = sched_env.clock.now + 65.0
    with pytest.raises(bot.ReplyDeadlineExceeded):
        bot.reply_with_deadline(
            CHAT_ID, "must not retry past deadline", message_id="msg-retry",
            deadline=deadline)

    assert [c[0] for c in calls] == pytest.approx([0.0, 30.8])
    assert [c[1] for c in calls] == [30.0, 30.0]
    assert sleeps == [0.8]


def test_reply_bounds_sdk_timeout_and_disables_retries(sched_env, monkeypatch):
    from lark_oapi.core.http import Transport, transport
    from lark_oapi.core.token.manager import TokenManager

    bot = sched_env.bot
    app_id = "isolated-f5-bounded-sdk"
    client = _real_lark_client(app_id)
    client._config.max_retries = 4
    client._config.retry_count = 3
    original_timeout = client._config.timeout
    seen_configs = []
    real_execute = Transport.execute

    def spy_execute(conf, req, option=None):
        seen_configs.append((
            req.uri,
            float(conf.timeout),
            getattr(conf, "max_retries", None),
            getattr(conf, "retry_count", None),
        ))
        return real_execute(conf, req, option)

    monkeypatch.setattr(Transport, "execute", staticmethod(spy_execute))
    monkeypatch.setattr(
        TokenManager, "cache",
        SimpleNamespace(get=lambda key: None, set=lambda *a: None))

    def request(method, url, **kw):
        if "tenant_access_token" in url:
            body = {
                "code": 0, "msg": "ok",
                "tenant_access_token": "isolated-token", "expire": 7200,
            }
        else:
            assert url.endswith("/im/v1/messages")
            body = {
                "code": 0, "msg": "ok",
                "data": {"message_id": "isolated-message"},
            }
        assert kw["timeout"] <= bot.REPLY_SEND_TIMEOUT_SECONDS
        return SimpleNamespace(
            status_code=200, headers={}, content=json.dumps(body).encode())

    monkeypatch.setattr(transport.requests, "request", request)
    _install_real_reply(bot, monkeypatch, client=client)
    deadline = sched_env.clock.now + 120.0

    response = bot.reply_with_deadline(
        CHAT_ID, "bounded sdk send", message_id="msg-bounded", deadline=deadline)

    assert response.success()
    assert [uri for uri, *_ in seen_configs] == [
        "/open-apis/auth/v3/tenant_access_token/internal",
        "/open-apis/im/v1/messages",
    ]
    assert all(timeout <= bot.REPLY_SEND_TIMEOUT_SECONDS
               for _, timeout, _, _ in seen_configs)
    assert all(max_retries == 0 and retry_count == 0
               for _, _, max_retries, retry_count in seen_configs)
    assert client._config.timeout == original_timeout
    assert client._config.max_retries == 4
    assert client._config.retry_count == 3


def test_real_sdk_recovery_after_unknown_attempt_sends_no_request(
        sched_env, monkeypatch):
    from lark_oapi.core.http import transport
    from lark_oapi.core.token.manager import TokenManager

    env = sched_env
    bot = env.bot
    app_id = "isolated-f5-recovery-no-send"
    path, deliveries = _seed_first_attempt_crash(
        env, monkeypatch, "batch-f5-sdk-recovery")
    env.clock.now = BASE_TS + 3569.5
    calls = []
    monkeypatch.setattr(
        TokenManager, "cache",
        _MemoryTokenCache({
            "self_tenant_token:%s" % app_id: "isolated-token",
        }))

    def request(method, url, **kw):
        calls.append((method, url, kw))
        return SimpleNamespace(
            status_code=200, headers={},
            content=json.dumps({
                "code": 0, "msg": "ok",
                "data": {"message_id": "must-not-send"},
            }).encode())

    monkeypatch.setattr(transport.requests, "request", request)
    _install_real_reply(bot, monkeypatch, client=_real_lark_client(app_id))
    _reset_outbox_state(bot)

    assert bot._dispatch_due_batches(async_mode=False) == 0
    event = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert calls == []
    assert len(deliveries) == 1
    assert event["status"] == "needs_reconcile"
    assert event["reconcile_reason"] == "previous_attempt_unknown"
    assert event["attempts"] == 1


def test_real_sdk_token_refresh_consumes_first_send_budget(
        sched_env, monkeypatch):
    from lark_oapi.core.http import transport
    from lark_oapi.core.token.manager import TokenManager

    env = sched_env
    bot = env.bot
    path, event_id = _seed_pending_outbox(
        env, "batch-f5-sdk-token-refresh")
    calls = []
    deliveries = []
    monkeypatch.setattr(
        TokenManager, "cache",
        SimpleNamespace(get=lambda key: None, set=lambda *a: None))

    def request(method, url, **kw):
        start = env.clock.now
        remaining = (BASE_TS + 3600.0) - start
        if "tenant_access_token" in url:
            kind = "token"
            delay = 3590.0
            body = {
                "code": 0, "msg": "ok",
                "tenant_access_token": "isolated-token", "expire": 7200,
            }
        else:
            assert url.endswith("/im/v1/messages")
            kind = "message"
            delay = 2.0
            body = {
                "code": 0, "msg": "ok",
                "data": {"message_id": "isolated-message"},
            }
        assert kw["timeout"] <= 30.0
        env.clock.now += delay
        if kind == "message":
            deliveries.append(env.clock.now)
        calls.append({
            "kind": kind,
            "start": start - BASE_TS,
            "end": env.clock.now - BASE_TS,
            "timeout": kw["timeout"],
            "remaining": remaining,
        })
        return SimpleNamespace(
            status_code=200, headers={}, content=json.dumps(body).encode())

    monkeypatch.setattr(transport.requests, "request", request)
    _install_real_reply(
        bot, monkeypatch,
        client=_real_lark_client("isolated-f5-sdk-refresh"))
    _reset_outbox_state(bot)

    assert bot._dispatch_due_batches(async_mode=False) == 0
    event = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert deliveries == []
    assert [call["kind"] for call in calls] == ["token"]
    assert calls[0]["timeout"] <= 30.0
    assert all(call["timeout"] <= call["remaining"] for call in calls)
    assert event["status"] == "needs_reconcile"
    assert event["reconcile_reason"] == "send_budget_insufficient"
    assert event["attempts"] == 1


def test_real_sdk_token_refresh_exhausts_shared_deadline(
        sched_env, monkeypatch):
    from lark_oapi.core.http import transport
    from lark_oapi.core.token.manager import TokenManager

    bot = sched_env.bot
    app_id = "isolated-f5-token-deadline"
    calls = []
    monkeypatch.setattr(
        TokenManager, "cache",
        SimpleNamespace(get=lambda key: None, set=lambda *a: None))

    def request(method, url, **kw):
        if "tenant_access_token" in url:
            calls.append(("token", kw["timeout"]))
            assert kw["timeout"] <= 30.0
            sched_env.clock.now += 29.0
            body = {
                "code": 0, "msg": "ok",
                "tenant_access_token": "isolated-token", "expire": 7200,
            }
        else:
            calls.append(("message", kw["timeout"]))
            body = {
                "code": 0, "msg": "ok",
                "data": {"message_id": "must-not-send"},
            }
        return SimpleNamespace(
            status_code=200, headers={}, content=json.dumps(body).encode())

    monkeypatch.setattr(transport.requests, "request", request)
    _install_real_reply(bot, monkeypatch, client=_real_lark_client(app_id))
    deadline = sched_env.clock.now + 30.5

    with pytest.raises(bot.ReplyDeadlineExceeded):
        bot.reply_with_deadline(
            CHAT_ID, "auth refresh leaves no message budget",
            message_id="msg-token-deadline", deadline=deadline)

    assert calls == [("token", 30.0)]


def test_real_sdk_token_and_message_share_one_deadline_when_budget_suffices(
        sched_env, monkeypatch):
    from lark_oapi.core.http import transport
    from lark_oapi.core.token.manager import TokenManager

    env = sched_env
    bot = env.bot
    path, event_id = _seed_pending_outbox(
        env, "batch-f5-sdk-shared-budget")
    deliveries = []
    calls = []
    monkeypatch.setattr(
        TokenManager, "cache",
        SimpleNamespace(get=lambda key: None, set=lambda *a: None))

    def request(method, url, **kw):
        start = env.clock.now
        remaining = (BASE_TS + 3600.0) - start
        if "tenant_access_token" in url:
            kind = "token"
            delay = 20.0
            body = {
                "code": 0, "msg": "ok",
                "tenant_access_token": "isolated-token", "expire": 7200,
            }
        else:
            assert url.endswith("/im/v1/messages")
            assert kw["headers"]["Authorization"] == "Bearer isolated-token"
            assert json.loads(kw["data"])["receive_id"] == CHAT_ID
            assert dict(kw["params"])["receive_id_type"] == "chat_id"
            kind = "message"
            delay = 2.0
            body = {
                "code": 0, "msg": "ok",
                "data": {"message_id": "isolated-message"},
            }
        assert delay < kw["timeout"]
        env.clock.now += delay
        if kind == "message":
            deliveries.append(env.clock.now)
        calls.append({
            "kind": kind,
            "start": start - BASE_TS,
            "end": env.clock.now - BASE_TS,
            "timeout": kw["timeout"],
            "remaining": remaining,
        })
        return SimpleNamespace(
            status_code=200, headers={}, content=json.dumps(body).encode())

    monkeypatch.setattr(transport.requests, "request", request)
    _install_real_reply(
        bot, monkeypatch,
        client=_real_lark_client("isolated-f5-shared"))
    _reset_outbox_state(bot)

    assert bot._dispatch_due_batches(async_mode=False) == 0
    event = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert len(deliveries) == 1
    assert [call["kind"] for call in calls] == ["token", "message"]
    assert calls[0]["start"] == 0.0
    assert calls[0]["end"] == 20.0
    assert calls[1]["start"] == 20.0
    assert calls[1]["end"] == 22.0
    assert all(call["timeout"] <= 30.0 for call in calls)
    assert all(call["timeout"] <= call["remaining"] for call in calls)
    assert calls[1]["start"] + calls[1]["timeout"] < 3600.0
    assert event["status"] == "sent"
    assert event["attempts"] == 1


def test_real_sdk_cached_token_first_send_marks_sent(
        sched_env, monkeypatch):
    from lark_oapi.core.http import transport
    from lark_oapi.core.token.manager import TokenManager

    env = sched_env
    bot = env.bot
    app_id = "isolated-f5-cached-token"
    path, event_id = _seed_pending_outbox(
        env, "batch-f5-sdk-cached-token")
    deliveries = []
    calls = []
    monkeypatch.setattr(
        TokenManager, "cache",
        _MemoryTokenCache({
            "self_tenant_token:%s" % app_id: "isolated-token",
        }))

    def request(method, url, **kw):
        assert url.endswith("/im/v1/messages")
        assert kw["timeout"] <= 30.0
        calls.append((env.clock.now - BASE_TS, kw["timeout"]))
        env.clock.now += 0.2
        deliveries.append(env.clock.now)
        body = {
            "code": 0, "msg": "ok",
            "data": {"message_id": "isolated-message"},
        }
        return SimpleNamespace(
            status_code=200, headers={}, content=json.dumps(body).encode())

    monkeypatch.setattr(transport.requests, "request", request)
    _install_real_reply(bot, monkeypatch, client=_real_lark_client(app_id))
    _reset_outbox_state(bot)

    assert bot._dispatch_due_batches(async_mode=False) == 0
    event = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert calls == [(0.0, 30.0)]
    assert len(deliveries) == 1
    assert event["status"] == "sent"
    assert event["attempts"] == 1


def test_reply_deadline_fails_closed_without_bounded_client_config(
        sched_env, monkeypatch):
    bot = sched_env.bot
    path, event_id = _seed_pending_outbox(
        sched_env, "batch-f5-fail-closed-config")
    calls = []

    def create(req):
        calls.append(req)
        return SimpleNamespace(success=lambda: True)

    _install_real_reply(
        bot, monkeypatch,
        client=SimpleNamespace(im=SimpleNamespace(
            v1=SimpleNamespace(message=SimpleNamespace(create=create)))))
    _reset_outbox_state(bot)

    assert bot._dispatch_due_batches(async_mode=False) == 0
    event = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert calls == []
    assert event["status"] == "needs_reconcile"
    assert event["reconcile_reason"] == "send_budget_unenforceable"
    assert event["attempts"] == 1


@pytest.mark.parametrize("remaining", [0.0, -1.0, 1.0])
def test_reply_refuses_when_remaining_cannot_cover_send_timeout(
        sched_env, monkeypatch, remaining):
    bot = sched_env.bot
    calls = []

    def create(req):
        calls.append(req)
        return SimpleNamespace(success=lambda: True)

    _install_real_reply(
        bot, monkeypatch,
        client=SimpleNamespace(im=SimpleNamespace(
            v1=SimpleNamespace(message=SimpleNamespace(create=create)))))
    deadline = sched_env.clock.now + remaining

    with pytest.raises(bot.ReplyDeadlineExceeded):
        bot.reply_with_deadline(
            CHAT_ID, "must not send", message_id="msg-deadline",
            deadline=deadline)
    assert calls == []


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("receiver accepted request, connection closed without ACK"),
        TimeoutError("request timed out before acknowledgement"),
        RuntimeError("unexpected transport failure"),
    ],
)
def test_first_send_unknown_outcome_stops_without_retry(
        sched_env, monkeypatch, error):
    from lark_oapi.core.http import transport
    from lark_oapi.core.token.manager import TokenManager

    env = sched_env
    bot = env.bot
    app_id = "isolated-f5-first-send-no-retry"
    path, event_id = _seed_pending_outbox(
        env, "batch-f5-first-send-no-retry")
    message_calls = []
    sleeps = []
    monkeypatch.setattr(
        TokenManager, "cache",
        _MemoryTokenCache({
            "self_tenant_token:%s" % app_id: "isolated-token",
        }))

    def request(method, url, **kw):
        assert url.endswith("/im/v1/messages")
        assert kw["timeout"] <= bot.REPLY_SEND_TIMEOUT_SECONDS
        message_calls.append((method, url, kw["timeout"]))
        env.clock.now += 0.5
        raise error

    monkeypatch.setattr(transport.requests, "request", request)
    monkeypatch.setattr(
        env.clock, "sleep", lambda delay: sleeps.append(delay))
    _install_real_reply(bot, monkeypatch, client=_real_lark_client(app_id))
    _reset_outbox_state(bot)

    assert bot._dispatch_due_batches(async_mode=False) == 0
    event = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert len(message_calls) == 1
    assert sleeps == []
    assert event["status"] == "needs_reconcile"
    assert event["reconcile_reason"] == "send_outcome_unknown"
    assert event["attempts"] == 1
    assert event.get("sent_at") is None
    assert bot._SCHED_METRICS["needs_reconcile"] == 1

    assert bot._dispatch_due_batches(async_mode=False) == 0
    assert len(message_calls) == 1
    assert bot._SCHED_METRICS["needs_reconcile"] == 1


def test_first_send_token_refresh_failure_makes_no_message_request(
        sched_env, monkeypatch):
    from lark_oapi.core.http import transport
    from lark_oapi.core.token.manager import TokenManager

    env = sched_env
    bot = env.bot
    app_id = "isolated-f5-auth-before-send"
    path, event_id = _seed_pending_outbox(
        env, "batch-f5-auth-before-send")
    token_calls = []
    message_calls = []
    sleeps = []
    monkeypatch.setattr(TokenManager, "cache", _MemoryTokenCache())
    monkeypatch.setattr(
        env.clock, "sleep", lambda delay: sleeps.append(delay))

    def request(method, url, **kw):
        if "tenant_access_token" in url:
            token_calls.append(url)
            raise ConnectionError("token endpoint unavailable")
        message_calls.append(url)
        raise AssertionError("message must not be sent")

    monkeypatch.setattr(transport.requests, "request", request)
    _install_real_reply(bot, monkeypatch, client=_real_lark_client(app_id))
    _reset_outbox_state(bot)

    assert bot._dispatch_due_batches(async_mode=False) == 0
    event = next(iter(_raw_batch(path)["sched_outbox"].values()))
    assert len(token_calls) == 1
    assert message_calls == []
    assert sleeps == []
    assert event["status"] == "needs_reconcile"
    assert event["reconcile_reason"] == "auth_failed_before_send"
    assert event["attempts"] == 1


def _seed_mt_result_notice(state, key, *, status="pending", attempts=0,
                           first_attempt_at=None):
    notice = {
        "command_id": "cmd-" + key,
        "customer_id": CUSTOMER_ID,
        "chat_id": CHAT_ID,
        "text": "isolated result notice",
        "status": status,
        "attempts": attempts,
    }
    if first_attempt_at is not None:
        notice["first_attempt_at"] = first_attempt_at
    state["notifications"][key] = notice
    return notice


def test_mt_result_notice_first_failure_stops_after_one_http_and_reconciles(
        sched_env, monkeypatch):
    from lark_oapi.core.http import transport
    from lark_oapi.core.token.manager import TokenManager

    bot = sched_env.bot
    app_id = "isolated-r23-mt-single-attempt"
    result_path = sched_env.batch_dir.parent / "mt_result_single_attempt.json"
    monkeypatch.setattr(bot, "MT_RESULT_STATE", str(result_path))
    calls = []
    sleeps = []
    monkeypatch.setattr(
        TokenManager, "cache",
        _MemoryTokenCache({
            "self_tenant_token:%s" % app_id: "isolated-token",
        }))

    def request(method, url, **kw):
        calls.append((method, url, kw.get("timeout")))
        raise ConnectionError("receiver accepted request without ACK")

    monkeypatch.setattr(transport.requests, "request", request)
    monkeypatch.setattr(
        sched_env.clock, "sleep", lambda delay: sleeps.append(delay))
    _install_real_reply(bot, monkeypatch, client=_real_lark_client(app_id))
    state = {"results": {}, "seen": {}, "notifications": {}}
    notice = _seed_mt_result_notice(state, "r23-mt-single")

    assert bot._mt_flush_notifications(state) == 0
    assert len(calls) == 1
    assert sleeps == []
    assert notice["status"] == "needs_reconcile"
    assert notice["reconcile_reason"] == "send_outcome_unknown"
    assert notice["attempts"] == 1
    assert notice.get("sent_at") is None

    assert bot._mt_flush_notifications(state) == 0
    assert len(calls) == 1
    assert notice["attempts"] == 1


def test_mt_result_notice_missing_ack_reconciles_without_retry(
        sched_env, monkeypatch):
    bot = sched_env.bot
    result_path = sched_env.batch_dir.parent / "mt_result_missing_ack.json"
    monkeypatch.setattr(bot, "MT_RESULT_STATE", str(result_path))
    calls = []

    def missing_ack(chat_id, text, **kwargs):
        calls.append(kwargs)
        assert kwargs.get("single_attempt") is True
        return None

    monkeypatch.setattr(bot, "reply_with_deadline", missing_ack)
    state = {"results": {}, "seen": {}, "notifications": {}}
    notice = _seed_mt_result_notice(state, "r23-mt-missing-ack")

    assert bot._mt_flush_notifications(state) == 0
    assert len(calls) == 1
    assert notice["status"] == "needs_reconcile"
    assert notice["reconcile_reason"] == "send_outcome_unknown"
    assert notice["attempts"] == 1
    assert notice.get("sent_at") is None

    assert bot._mt_flush_notifications(state) == 0
    assert len(calls) == 1
    assert notice["attempts"] == 1


@pytest.mark.parametrize("legacy_status", ["sending", "uncertain", "needs_reconcile"])
def test_mt_result_notice_prior_attempt_is_never_auto_resent(
        sched_env, monkeypatch, legacy_status):
    bot = sched_env.bot
    result_path = sched_env.batch_dir.parent / (
        "mt_result_prior_attempt_%s.json" % legacy_status)
    monkeypatch.setattr(bot, "MT_RESULT_STATE", str(result_path))
    calls = []

    def fail_if_sent(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "reply_with_deadline", fail_if_sent)
    state = {"results": {}, "seen": {}, "notifications": {}}
    notice = _seed_mt_result_notice(
        state, "r23-mt-" + legacy_status, status=legacy_status,
        attempts=1, first_attempt_at=BASE_TS)

    assert bot._mt_flush_notifications(state) == 0
    assert calls == []
    assert notice["status"] == "needs_reconcile"
    assert notice["attempts"] == 1
    assert notice.get("sent_at") is None


def test_mt_result_notice_lookup_failure_before_send_recovers_after_reload(
        sched_env, monkeypatch, tmp_path):
    bot = sched_env.bot
    key = "r23-mt-lookup-recovery"
    result_path = tmp_path / "mt_result_lookup_recovery.json"
    monkeypatch.setattr(bot, "MT_RESULT_STATE", str(result_path))
    lookups = []
    sends = []

    def lookup(chat_id, *_args, **_kwargs):
        lookups.append(chat_id)
        if len(lookups) == 1:
            raise bot.ControlPlaneError("isolated HTTP 503")
        return {"customer_id": CUSTOMER_ID}

    def send(chat_id, text, **kwargs):
        sends.append((chat_id, text, kwargs))
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "lookup_customer", lookup)
    monkeypatch.setattr(bot, "reply_with_deadline", send)
    state = {"results": {}, "seen": {}, "notifications": {}}
    notice = _seed_mt_result_notice(state, key)

    assert bot._mt_flush_notifications(state) == 0
    assert len(lookups) == 1
    assert sends == []
    assert notice["status"] == "pending"
    assert notice["attempts"] == 0
    assert notice.get("first_attempt_at") is None
    assert notice["last_error"] == "ControlPlaneError"

    restored = json.loads(result_path.read_text(encoding="utf-8"))
    restored_notice = restored["notifications"][key]
    assert restored_notice["status"] == "pending"
    assert restored_notice["attempts"] == 0
    assert restored_notice.get("first_attempt_at") is None
    assert restored_notice["last_error"] == "ControlPlaneError"
    assert "reconcile_reason" not in restored_notice
    assert "needs_reconcile_at" not in restored_notice

    assert bot._mt_flush_notifications(restored) == 1
    assert len(lookups) == 2
    assert len(sends) == 1
    assert sends[0][2].get("single_attempt") is True
    sent_notice = restored["notifications"][key]
    assert sent_notice["status"] == "sent"
    assert sent_notice["attempts"] == 1
    assert sent_notice.get("sent_at") is not None

    persisted = json.loads(result_path.read_text(encoding="utf-8"))
    persisted_notice = persisted["notifications"][key]
    assert persisted_notice["status"] == "sent"
    assert persisted_notice["attempts"] == 1
    assert persisted_notice.get("sent_at") is not None

    reloaded = json.loads(result_path.read_text(encoding="utf-8"))
    assert bot._mt_flush_notifications(reloaded) == 0
    assert len(lookups) == 2
    assert len(sends) == 1
    assert reloaded["notifications"][key]["status"] == "sent"


@pytest.mark.parametrize(
    ("status", "attempts", "first_attempt_at"),
    [
        ("sending", 0, None),
        ("pending", 1, None),
        ("pending", 0, BASE_TS),
        ("uncertain", 0, None),
        ("unknown", 0, None),
    ],
)
def test_mt_result_notice_lookup_failure_with_attempt_evidence_never_retries(
        sched_env, monkeypatch, tmp_path, status, attempts, first_attempt_at):
    bot = sched_env.bot
    key = "r23-mt-lookup-attempted"
    result_path = tmp_path / "mt_result_lookup_attempted.json"
    monkeypatch.setattr(bot, "MT_RESULT_STATE", str(result_path))
    lookups = []
    sends = []

    def lookup(chat_id, *_args, **_kwargs):
        lookups.append(chat_id)
        if len(lookups) == 1:
            raise bot.ControlPlaneError("isolated HTTP 503")
        return {"customer_id": CUSTOMER_ID}

    def send(*args, **kwargs):
        sends.append((args, kwargs))
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "lookup_customer", lookup)
    monkeypatch.setattr(bot, "reply_with_deadline", send)
    state = {"results": {}, "seen": {}, "notifications": {}}
    notice = _seed_mt_result_notice(
        state, key, status=status, attempts=attempts,
        first_attempt_at=first_attempt_at)

    assert bot._mt_flush_notifications(state) == 0
    assert sends == []
    assert notice["status"] == "needs_reconcile"
    assert notice["attempts"] == attempts

    restored = json.loads(result_path.read_text(encoding="utf-8"))
    assert bot._mt_flush_notifications(restored) == 0
    assert sends == []
    assert restored["notifications"][key]["status"] == "needs_reconcile"
    assert restored["notifications"][key]["attempts"] == attempts


def test_mt_result_notice_needs_reconcile_is_not_reopened_by_lookup_success(
        sched_env, monkeypatch, tmp_path):
    bot = sched_env.bot
    key = "r23-mt-needs-reconcile"
    result_path = tmp_path / "mt_result_needs_reconcile.json"
    monkeypatch.setattr(bot, "MT_RESULT_STATE", str(result_path))
    sends = []

    def send(*args, **kwargs):
        sends.append((args, kwargs))
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "reply_with_deadline", send)
    state = {"results": {}, "seen": {}, "notifications": {}}
    notice = _seed_mt_result_notice(
        state, key, status="needs_reconcile", attempts=0)
    notice["reconcile_reason"] = "send_outcome_unknown"
    bot._save_mt_result_state(state)

    assert bot._mt_flush_notifications(state) == 0
    assert sends == []
    assert notice["status"] == "needs_reconcile"

    restored = json.loads(result_path.read_text(encoding="utf-8"))
    assert bot._mt_flush_notifications(restored) == 0
    assert sends == []
    assert restored["notifications"][key]["status"] == "needs_reconcile"


@pytest.mark.parametrize("initial", ["pending", "binding_changed"])
def test_mt_result_notice_unsent_binding_changed_lookup_failure_recovers(
        sched_env, monkeypatch, tmp_path, initial):
    bot = sched_env.bot
    key = "r25-mt-unsent-binding"
    result_path = tmp_path / (
        "mt_result_unsent_binding_%s.json" % initial)
    monkeypatch.setattr(bot, "MT_RESULT_STATE", str(result_path))
    lookups = []
    sends = []
    actions = (["other-customer", "lookup_error", CUSTOMER_ID]
               if initial == "pending"
               else ["lookup_error", CUSTOMER_ID])

    def lookup(chat_id, *_args, **_kwargs):
        lookups.append(chat_id)
        action = actions.pop(0)
        if action == "lookup_error":
            raise bot.ControlPlaneError("isolated HTTP 503")
        return {"customer_id": action}

    def send(chat_id, text, **kwargs):
        sends.append((chat_id, text, kwargs))
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "lookup_customer", lookup)
    monkeypatch.setattr(bot, "reply_with_deadline", send)
    state = {"results": {}, "seen": {}, "notifications": {}}
    _seed_mt_result_notice(state, key, status=initial)

    if initial == "pending":
        assert bot._mt_flush_notifications(state) == 0
        first = json.loads(result_path.read_text(encoding="utf-8"))
        assert first["notifications"][key]["status"] == "binding_changed"
        assert first["notifications"][key]["attempts"] == 0
        state = first

    assert bot._mt_flush_notifications(state) == 0
    assert sends == []
    restored = json.loads(result_path.read_text(encoding="utf-8"))
    stalled = restored["notifications"][key]
    assert stalled["status"] == "binding_changed"
    assert stalled["attempts"] == 0
    assert stalled.get("first_attempt_at") is None
    assert stalled["last_error"] == "ControlPlaneError"
    assert "reconcile_reason" not in stalled
    assert "needs_reconcile_at" not in stalled

    assert bot._mt_flush_notifications(restored) == 1
    assert len(sends) == 1
    assert sends[0][2].get("single_attempt") is True
    event = restored["notifications"][key]
    assert event["status"] == "sent"
    assert event["attempts"] == 1
    persisted = json.loads(result_path.read_text(encoding="utf-8"))
    assert persisted["notifications"][key]["status"] == "sent"
    expected_lookups = 3 if initial == "pending" else 2
    assert len(lookups) == expected_lookups

    assert bot._mt_flush_notifications(persisted) == 0
    assert len(sends) == 1
    assert len(lookups) == expected_lookups


@pytest.mark.parametrize("initial", ["pending", "binding_changed"])
def test_mt_result_notice_unattempted_binding_recovers_without_outage(
        sched_env, monkeypatch, tmp_path, initial):
    bot = sched_env.bot
    key = "r25-mt-binding-normal"
    result_path = tmp_path / (
        "mt_result_binding_normal_%s.json" % initial)
    monkeypatch.setattr(bot, "MT_RESULT_STATE", str(result_path))
    lookups = []
    sends = []
    actions = (["other-customer", CUSTOMER_ID]
               if initial == "pending" else [CUSTOMER_ID])

    def lookup(chat_id, *_args, **_kwargs):
        lookups.append(chat_id)
        return {"customer_id": actions.pop(0)}

    def send(*args, **kwargs):
        sends.append((args, kwargs))
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "lookup_customer", lookup)
    monkeypatch.setattr(bot, "reply_with_deadline", send)
    state = {"results": {}, "seen": {}, "notifications": {}}
    _seed_mt_result_notice(state, key, status=initial)

    if initial == "pending":
        assert bot._mt_flush_notifications(state) == 0
        restored = json.loads(result_path.read_text(encoding="utf-8"))
        assert restored["notifications"][key]["status"] == "binding_changed"
        state = restored

    assert bot._mt_flush_notifications(state) == 1
    assert len(sends) == 1
    assert state["notifications"][key]["status"] == "sent"
    assert state["notifications"][key]["attempts"] == 1
    expected_lookups = 2 if initial == "pending" else 1
    assert len(lookups) == expected_lookups

    assert bot._mt_flush_notifications(state) == 0
    assert len(sends) == 1
    assert len(lookups) == expected_lookups


@pytest.mark.parametrize(
    "initial", ["sending", "uncertain", "unknown", "needs_reconcile"])
def test_mt_result_notice_binding_mismatch_preserves_stop_state(
        sched_env, monkeypatch, tmp_path, initial):
    bot = sched_env.bot
    key = "r25-mt-binding-stop"
    result_path = tmp_path / (
        "mt_result_binding_stop_%s.json" % initial)
    monkeypatch.setattr(bot, "MT_RESULT_STATE", str(result_path))
    lookups = []
    sends = []
    actions = ["other-customer", CUSTOMER_ID]

    def lookup(chat_id, *_args, **_kwargs):
        lookups.append(chat_id)
        return {"customer_id": actions.pop(0) if actions else CUSTOMER_ID}

    def send(*args, **kwargs):
        sends.append((args, kwargs))
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "lookup_customer", lookup)
    monkeypatch.setattr(bot, "reply_with_deadline", send)
    state = {"results": {}, "seen": {}, "notifications": {}}
    notice = _seed_mt_result_notice(state, key, status=initial)
    if initial == "needs_reconcile":
        notice["reconcile_reason"] = "manual_verification_required"
        notice["needs_reconcile_at"] = BASE_TS
    bot._save_mt_result_state(state)

    assert bot._mt_flush_notifications(state) == 0
    assert sends == []
    restored = json.loads(result_path.read_text(encoding="utf-8"))
    blocked = restored["notifications"][key]
    assert blocked["status"] == "needs_reconcile"
    assert blocked["attempts"] == 0
    assert blocked.get("first_attempt_at") is None
    if initial == "needs_reconcile":
        assert blocked["reconcile_reason"] == "manual_verification_required"
        assert blocked["needs_reconcile_at"] == BASE_TS
    else:
        assert blocked["reconcile_reason"] == "previous_attempt_unknown"

    assert bot._mt_flush_notifications(restored) == 0
    assert sends == []
    reloaded = json.loads(result_path.read_text(encoding="utf-8"))
    assert reloaded["notifications"][key]["status"] == "needs_reconcile"
    assert bot._mt_flush_notifications(reloaded) == 0
    assert sends == []


@pytest.mark.parametrize(
    "initial", ["sending", "uncertain", "unknown", "needs_reconcile"])
def test_mt_result_notice_lookup_failure_keeps_stopped_status(
        sched_env, monkeypatch, tmp_path, initial):
    bot = sched_env.bot
    key = "r25-mt-lookup-stopped"
    result_path = tmp_path / (
        "mt_result_lookup_stopped_%s.json" % initial)
    monkeypatch.setattr(bot, "MT_RESULT_STATE", str(result_path))
    lookups = []
    sends = []

    def lookup(chat_id, *_args, **_kwargs):
        lookups.append(chat_id)
        if len(lookups) == 1:
            raise bot.ControlPlaneError("isolated HTTP 503")
        return {"customer_id": CUSTOMER_ID}

    def send(*args, **kwargs):
        sends.append((args, kwargs))
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "lookup_customer", lookup)
    monkeypatch.setattr(bot, "reply_with_deadline", send)
    state = {"results": {}, "seen": {}, "notifications": {}}
    notice = _seed_mt_result_notice(state, key, status=initial)
    if initial == "needs_reconcile":
        notice["reconcile_reason"] = "manual_verification_required"
        notice["needs_reconcile_at"] = BASE_TS
    bot._save_mt_result_state(state)

    assert bot._mt_flush_notifications(state) == 0
    assert sends == []
    restored = json.loads(result_path.read_text(encoding="utf-8"))
    blocked = restored["notifications"][key]
    assert blocked["status"] == "needs_reconcile"
    assert blocked["attempts"] == 0
    if initial == "needs_reconcile":
        assert blocked["reconcile_reason"] == "manual_verification_required"
        assert blocked["needs_reconcile_at"] == BASE_TS
    else:
        assert blocked["reconcile_reason"] == "send_outcome_unknown"

    assert bot._mt_flush_notifications(restored) == 0
    assert sends == []
    reloaded = json.loads(result_path.read_text(encoding="utf-8"))
    assert reloaded["notifications"][key]["status"] == "needs_reconcile"


@pytest.mark.parametrize(
    "evidence",
    [
        {"attempts": 1},
        {"first_attempt_at": BASE_TS},
        {"attempt_times": [BASE_TS]},
    ],
)
def test_mt_result_notice_binding_changed_with_attempt_evidence_not_recoverable(
        sched_env, monkeypatch, tmp_path, evidence):
    bot = sched_env.bot
    key = "r25-mt-binding-attempted"
    result_path = tmp_path / "mt_result_binding_attempted.json"
    monkeypatch.setattr(bot, "MT_RESULT_STATE", str(result_path))
    lookups = []
    sends = []

    def lookup(chat_id, *_args, **_kwargs):
        lookups.append(chat_id)
        if len(lookups) == 1:
            raise bot.ControlPlaneError("isolated HTTP 503")
        return {"customer_id": CUSTOMER_ID}

    def send(*args, **kwargs):
        sends.append((args, kwargs))
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "lookup_customer", lookup)
    monkeypatch.setattr(bot, "reply_with_deadline", send)
    state = {"results": {}, "seen": {}, "notifications": {}}
    notice = _seed_mt_result_notice(
        state, key, status="binding_changed")
    notice.update(evidence)
    bot._save_mt_result_state(state)

    assert bot._mt_flush_notifications(state) == 0
    assert sends == []
    restored = json.loads(result_path.read_text(encoding="utf-8"))
    blocked = restored["notifications"][key]
    assert blocked["status"] == "needs_reconcile"
    assert blocked["reconcile_reason"] == "send_outcome_unknown"
    assert blocked["attempts"] == evidence.get("attempts", 0)

    assert bot._mt_flush_notifications(restored) == 0
    assert sends == []
    reloaded = json.loads(result_path.read_text(encoding="utf-8"))
    assert reloaded["notifications"][key]["status"] == "needs_reconcile"


def test_mt_result_notice_legacy_binding_changed_reconcile_marker_blocks_send(
        sched_env, monkeypatch, tmp_path):
    bot = sched_env.bot
    key = "r25-mt-binding-reconcile-marker"
    result_path = tmp_path / "mt_result_binding_reconcile_marker.json"
    monkeypatch.setattr(bot, "MT_RESULT_STATE", str(result_path))
    sends = []

    def send(*args, **kwargs):
        sends.append((args, kwargs))
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "reply_with_deadline", send)
    state = {"results": {}, "seen": {}, "notifications": {}}
    notice = _seed_mt_result_notice(
        state, key, status="binding_changed")
    notice["reconcile_reason"] = "dedup_window_expired"
    notice["needs_reconcile_at"] = BASE_TS
    bot._save_mt_result_state(state)

    assert bot._mt_flush_notifications(state) == 0
    assert sends == []
    restored = json.loads(result_path.read_text(encoding="utf-8"))
    blocked = restored["notifications"][key]
    assert blocked["status"] == "needs_reconcile"
    assert blocked["reconcile_reason"] == "dedup_window_expired"
    assert blocked["needs_reconcile_at"] == BASE_TS
    assert blocked["attempts"] == 0

    assert bot._mt_flush_notifications(restored) == 0
    assert sends == []


def test_scheduler_scan_skips_live_inflight_and_ack_marks_sent(
        sched_env, monkeypatch):
    bot = sched_env.bot
    _reset_outbox_state(bot)
    batch_id = "batch-r23-live-inflight"
    path, event_id = _seed_pending_outbox(sched_env, batch_id)
    entered = threading.Event()
    release = threading.Event()
    deliveries = []
    errors = []
    result = []

    def receiver(chat_id, text, *, message_id):
        deliveries.append(message_id)
        entered.set()
        assert release.wait(5)
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "reply", receiver)

    def deliver():
        try:
            result.append(bot._sched_outbox_deliver(batch_id, event_id))
        except BaseException as exc:
            errors.append(repr(exc))

    worker = threading.Thread(target=deliver)
    worker.start()
    try:
        assert entered.wait(3)
        assert _raw_batch(path)["sched_outbox"][event_id]["status"] == "sending"
        assert (batch_id, event_id) in bot._SCHED_OUTBOX_INFLIGHT
        sched_env.clock.now += 31.0
        assert bot._dispatch_due_batches(async_mode=True) == 0
        during = _raw_batch(path)["sched_outbox"][event_id]["status"]
        assert during == "sending"
        assert bot._SCHED_METRICS.get("needs_reconcile", 0) == 0
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive() and not errors
    assert result == [True] and len(deliveries) == 1
    event = _raw_batch(path)["sched_outbox"][event_id]
    assert event["status"] == "sent"
    assert event["sent_at"] == pytest.approx(sched_env.clock.now)
    assert "reconcile_reason" not in event
    assert "needs_reconcile_at" not in event


def test_scheduler_owned_ack_converges_reconciled_attempt_to_sent(
        sched_env, monkeypatch):
    bot = sched_env.bot
    _reset_outbox_state(bot)
    batch_id = "batch-r23-owned-ack"
    path, event_id = _seed_pending_outbox(sched_env, batch_id)
    entered = threading.Event()
    release = threading.Event()
    result = []

    def receiver(chat_id, text, *, message_id):
        entered.set()
        assert release.wait(5)
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "reply", receiver)
    worker = threading.Thread(
        target=lambda: result.append(
            bot._sched_outbox_deliver(batch_id, event_id)))
    worker.start()
    try:
        assert entered.wait(3)
        raw = _raw_batch(path)
        raw["sched_outbox"][event_id]["status"] = "needs_reconcile"
        raw["sched_outbox"][event_id]["reconcile_reason"] = "previous_attempt_unknown"
        raw["sched_outbox"][event_id]["needs_reconcile_at"] = sched_env.clock.now
        path.write_text(json.dumps(raw), encoding="utf-8")
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert result == [True]
    event = _raw_batch(path)["sched_outbox"][event_id]
    assert event["status"] == "sent"
    assert event["sent_at"] == pytest.approx(sched_env.clock.now)
    assert "reconcile_reason" not in event
    assert "needs_reconcile_at" not in event


def test_scheduler_stale_ack_does_not_overwrite_newer_attempt(
        sched_env, monkeypatch):
    bot = sched_env.bot
    _reset_outbox_state(bot)
    batch_id = "batch-r23-stale-ack"
    path, event_id = _seed_pending_outbox(sched_env, batch_id)
    entered = threading.Event()
    release = threading.Event()

    def receiver(chat_id, text, *, message_id):
        entered.set()
        assert release.wait(5)
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "reply", receiver)
    worker = threading.Thread(
        target=bot._sched_outbox_deliver, args=(batch_id, event_id))
    worker.start()
    try:
        assert entered.wait(3)
        raw = _raw_batch(path)
        event = raw["sched_outbox"][event_id]
        event["status"] = "needs_reconcile"
        event["reconcile_reason"] = "previous_attempt_unknown"
        event["attempts"] = 2
        event["attempt_times"].append(sched_env.clock.now + 1.0)
        path.write_text(json.dumps(raw), encoding="utf-8")
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    event = _raw_batch(path)["sched_outbox"][event_id]
    assert event["status"] == "needs_reconcile"
    assert event.get("sent_at") is None
    assert event["attempts"] == 2

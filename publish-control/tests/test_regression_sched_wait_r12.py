"""Deterministic regressions for scheduled dispatch cumulative wait handling.

Covers expiry across saturated rounds, recovery after an item has expired, a
worker that starts after the wait limit and must refuse to refresh/dispatch,
and protection of items that are actively running in ``_run_candidate``.
"""

from __future__ import annotations

import copy
import datetime as dt
import importlib.util
import io
import sys
import time as real_time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest


ROOT = Path(__file__).resolve().parents[1]
BOT_DIR = ROOT / "feishu_publish_bot"
BASE_TS = 1_800_000_000.0
MAX_WAIT = 120.0
CHAT_ID = "chat-r12"
CUSTOMER_ID = "customer-r12"
DEVICE_ID = "device-r12"


@pytest.fixture(scope="module")
def bot_module():
    inserted = str(BOT_DIR) not in sys.path
    if inserted:
        sys.path.insert(0, str(BOT_DIR))
    try:
        spec = importlib.util.spec_from_file_location(
            "bot_regression_sched_wait_r12", BOT_DIR / "bot.py")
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


class _FakeFuture:
    def __init__(self, result=0):
        self._result = result

    def add_done_callback(self, callback):
        callback(self)

    def result(self):
        return self._result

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


class _FakeClock:
    def __init__(self, now):
        self.now = float(now)

    def time(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)

    def __getattr__(self, name):
        return getattr(real_time, name)


def _iso(ts):
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).isoformat()


def _scheduled_batch(*, batch_id, due_ts):
    item = {
        "index": 1,
        "status": "scheduled",
        "schedule_at": _iso(due_ts),
        "plan_id": "plan-r12",
        "content_hash": "b" * 64,
        "confirm_token": "confirm-r12",
        "plan_path": r"C:\data\run\plan-r12.json",
        "preview_path": r"C:\data\run\preview-r12.json",
        "plan_data": {
            "plan_id": "plan-r12",
            "schedule_at": _iso(due_ts),
            "compliance": {"content_hash": "b" * 64},
            "piece": {},
        },
        "device_id": DEVICE_ID,
        "title": "R12 scheduler regression",
    }
    return {
        "batch_id": batch_id,
        "chat_id": CHAT_ID,
        "customer_id": CUSTOMER_ID,
        "device_id": DEVICE_ID,
        "status": "scheduled",
        "draft_revision": 1,
        "items": [item],
    }


@pytest.fixture
def sched_env(bot_module, tmp_path, monkeypatch):
    batch_dir = tmp_path / "mt_batches"
    batch_dir.mkdir()
    monkeypatch.setattr(bot_module, "MT_BATCH_DIR", str(batch_dir))
    monkeypatch.setattr(bot_module, "SCHED_MAX_WAIT_SECONDS", MAX_WAIT)

    with bot_module._SCHED_ACTIVE_LOCK:
        saved_total = bot_module._SCHED_ACTIVE_TOTAL
        saved_by_customer = dict(bot_module._SCHED_ACTIVE_BY_CUSTOMER)
        saved_running = set(bot_module._SCHED_RUNNING_ITEMS)
        saved_metrics = dict(bot_module._SCHED_METRICS)
        bot_module._SCHED_ACTIVE_TOTAL = 0
        bot_module._SCHED_ACTIVE_BY_CUSTOMER.clear()
        bot_module._SCHED_RUNNING_ITEMS.clear()
        bot_module._SCHED_METRICS.clear()
        bot_module._SCHED_METRICS.update({"skipped_late": 0, "saturated": 0})

    clock = _FakeClock(BASE_TS)
    monkeypatch.setattr(bot_module, "time", clock)
    dispatch_pool = _RecordingDispatchPool()
    notify_pool = _ImmediateNotifyPool()
    monkeypatch.setattr(bot_module, "_SCHED_DISPATCH_POOL", dispatch_pool)
    monkeypatch.setattr(bot_module, "_SCHED_NOTIFY_POOL", notify_pool)

    replies = []
    lookups = []
    reschedule_calls = []
    dispatch_calls = []
    enqueued = []

    def _ack_reply(*a, **k):
        replies.append((a, k))
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot_module, "reply", _ack_reply)
    monkeypatch.setattr(
        bot_module, "lookup_customer",
        lambda chat_id, **_kw: lookups.append(chat_id) or {"customer_id": CUSTOMER_ID})
    monkeypatch.setattr(
        bot_module, "_mt_reschedule_item",
        lambda *a, **k: reschedule_calls.append((a, k)))
    monkeypatch.setattr(
        bot_module, "_dispatch_mt_item",
        lambda *a, **k: dispatch_calls.append((a, k)))
    monkeypatch.setattr(
        bot_module, "enqueue_for_chat",
        lambda *a, **k: enqueued.append((a, k)) or {"command": {"command_id": "cmd-r12"}})
    monkeypatch.setattr(bot_module, "_mt_validate_dispatch_binding", lambda _chat, item: item)
    monkeypatch.setattr(bot_module, "_mt_validate_receipt", lambda _plan, _receipt: None)
    monkeypatch.setattr(
        bot_module.receipt_issue, "issue_receipt",
        lambda *a, **k: {"receipt_id": "receipt-r12", "plan_id": "plan-r12"})

    env = SimpleNamespace(
        bot=bot_module,
        batch_dir=batch_dir,
        clock=clock,
        dispatch_pool=dispatch_pool,
        notify_pool=notify_pool,
        replies=replies,
        lookups=lookups,
        reschedule_calls=reschedule_calls,
        dispatch_calls=dispatch_calls,
        enqueued=enqueued,
    )
    try:
        yield env
    finally:
        with bot_module._SCHED_ACTIVE_LOCK:
            bot_module._SCHED_ACTIVE_TOTAL = saved_total
            bot_module._SCHED_ACTIVE_BY_CUSTOMER.clear()
            bot_module._SCHED_ACTIVE_BY_CUSTOMER.update(saved_by_customer)
            bot_module._SCHED_RUNNING_ITEMS.clear()
            bot_module._SCHED_RUNNING_ITEMS.update(saved_running)
            bot_module._SCHED_METRICS.clear()
            bot_module._SCHED_METRICS.update(saved_metrics)


def test_cumulative_wait_expires_once_after_saturated_rounds(sched_env):
    bot = sched_env.bot
    batch = _scheduled_batch(batch_id="batch-r12-0001", due_ts=BASE_TS - 5.0)
    bot.save_mt_batch(copy.deepcopy(batch))
    with bot._SCHED_ACTIVE_LOCK:
        bot._SCHED_ACTIVE_TOTAL = 2
        bot._SCHED_ACTIVE_BY_CUSTOMER[CUSTOMER_ID] = 2

    assert bot._dispatch_due_batches(async_mode=True) == 0
    first = bot.load_mt_batch(batch["batch_id"])
    first_item = first["items"][0]
    assert first_item["status"] == "scheduled"
    assert first_item["wait_started_at"] == pytest.approx(BASE_TS)
    assert "queued_at" not in first_item
    assert "submitted_at" not in first_item
    assert "queue_token" not in first_item
    assert bot._SCHED_METRICS["skipped_late"] == 0
    assert bot._SCHED_METRICS["saturated"] == 1

    sched_env.clock.advance(60.0)
    assert bot._dispatch_due_batches(async_mode=True) == 0
    second = bot.load_mt_batch(batch["batch_id"])
    second_item = second["items"][0]
    assert second_item["status"] == "scheduled"
    assert second_item["wait_started_at"] == pytest.approx(BASE_TS)
    assert "queued_at" not in second_item
    assert bot._SCHED_METRICS["skipped_late"] == 0
    assert bot._SCHED_METRICS["saturated"] == 2

    sched_env.clock.advance(61.0)
    assert bot._dispatch_due_batches(async_mode=True) == 0
    expired = bot.load_mt_batch(batch["batch_id"])
    expired_item = expired["items"][0]
    assert expired["status"] == "expired"
    assert expired_item["status"] == "expired"
    assert "排队超过" in expired_item["error"]
    assert "wait_started_at" not in expired_item
    assert "queued_at" not in expired_item
    assert "submitted_at" not in expired_item
    assert "queue_token" not in expired_item
    assert bot._SCHED_METRICS["skipped_late"] == 1
    assert len(sched_env.replies) == 1
    assert "排队超过" in sched_env.replies[0][0][1]
    assert sched_env.dispatch_pool.calls == []
    assert sched_env.reschedule_calls == []
    assert sched_env.dispatch_calls == []
    assert sched_env.enqueued == []
    assert sched_env.lookups == []


def test_expired_item_stays_expired_when_quota_recovers(sched_env):
    bot = sched_env.bot
    batch = _scheduled_batch(batch_id="batch-r12-0002", due_ts=BASE_TS - 5.0)
    bot.save_mt_batch(copy.deepcopy(batch))
    with bot._SCHED_ACTIVE_LOCK:
        bot._SCHED_ACTIVE_TOTAL = 2
        bot._SCHED_ACTIVE_BY_CUSTOMER[CUSTOMER_ID] = 2

    assert bot._dispatch_due_batches(async_mode=True) == 0
    waiting = bot.load_mt_batch(batch["batch_id"])["items"][0]
    assert waiting["status"] == "scheduled"
    assert waiting["wait_started_at"] == pytest.approx(BASE_TS)
    assert bot._SCHED_METRICS["skipped_late"] == 0

    sched_env.clock.advance(MAX_WAIT + 1.0)
    bot._sched_release(CUSTOMER_ID)
    with bot._SCHED_ACTIVE_LOCK:
        assert bot._SCHED_ACTIVE_TOTAL == 1
        assert bot._SCHED_ACTIVE_BY_CUSTOMER[CUSTOMER_ID] == 1
    assert bot._sched_try_acquire(CUSTOMER_ID) is True
    bot._sched_release(CUSTOMER_ID)

    assert bot._dispatch_due_batches(async_mode=True) == 0
    expired = bot.load_mt_batch(batch["batch_id"])
    assert expired["status"] == "expired"
    assert expired["items"][0]["status"] == "expired"
    assert bot._SCHED_METRICS["skipped_late"] == 1
    assert len(sched_env.replies) == 1
    assert sched_env.dispatch_pool.calls == []
    assert sched_env.reschedule_calls == []
    assert sched_env.dispatch_calls == []
    assert sched_env.enqueued == []
    assert sched_env.lookups == []

    assert bot._dispatch_due_batches(async_mode=True) == 0
    after = bot.load_mt_batch(batch["batch_id"])
    assert after["status"] == "expired"
    assert after["items"][0]["status"] == "expired"
    assert bot._SCHED_METRICS["skipped_late"] == 1
    assert len(sched_env.replies) == 1
    assert sched_env.dispatch_pool.calls == []
    assert sched_env.reschedule_calls == []
    assert sched_env.dispatch_calls == []
    assert sched_env.enqueued == []
    assert sched_env.lookups == []


def test_late_worker_rejects_cumulative_wait_and_releases_quota(sched_env):
    bot = sched_env.bot
    batch = _scheduled_batch(batch_id="batch-r12-0003", due_ts=BASE_TS - 5.0)
    bot.save_mt_batch(copy.deepcopy(batch))
    with bot._SCHED_ACTIVE_LOCK:
        bot._SCHED_ACTIVE_TOTAL = 2
        bot._SCHED_ACTIVE_BY_CUSTOMER[CUSTOMER_ID] = 2

    assert bot._dispatch_due_batches(async_mode=True) == 0
    waiting = bot.load_mt_batch(batch["batch_id"])["items"][0]
    assert waiting["status"] == "scheduled"
    assert waiting["wait_started_at"] == pytest.approx(BASE_TS)
    assert sched_env.dispatch_pool.calls == []

    sched_env.clock.advance(MAX_WAIT - 1.0)
    bot._sched_release(CUSTOMER_ID)
    assert bot._dispatch_due_batches(async_mode=True) == 1
    queued = bot.load_mt_batch(batch["batch_id"])
    queued_item = queued["items"][0]
    assert queued_item["status"] == "queued"
    assert queued_item["wait_started_at"] == pytest.approx(BASE_TS)
    assert queued_item["submitted_at"] == pytest.approx(BASE_TS + MAX_WAIT - 1.0)
    assert len(sched_env.dispatch_pool.calls) == 1
    with bot._SCHED_ACTIVE_LOCK:
        assert bot._SCHED_ACTIVE_TOTAL == 2
        assert bot._SCHED_ACTIVE_BY_CUSTOMER[CUSTOMER_ID] == 2
    assert bot._SCHED_METRICS["skipped_late"] == 0

    worker_fn, worker_args, worker_kwargs = sched_env.dispatch_pool.calls[0]
    sched_env.clock.advance(2.0)
    assert worker_fn(*worker_args, **worker_kwargs) == 0

    reverted = bot.load_mt_batch(batch["batch_id"])
    reverted_item = reverted["items"][0]
    assert reverted_item["status"] == "scheduled"
    assert reverted_item["wait_started_at"] == pytest.approx(BASE_TS)
    assert "queued_at" not in reverted_item
    assert "submitted_at" not in reverted_item
    assert "queue_token" not in reverted_item
    assert sched_env.reschedule_calls == []
    assert sched_env.dispatch_calls == []
    assert sched_env.enqueued == []
    assert sched_env.replies == []
    assert sched_env.lookups == []
    with bot._SCHED_ACTIVE_LOCK:
        assert bot._SCHED_ACTIVE_TOTAL == 1
        assert bot._SCHED_ACTIVE_BY_CUSTOMER[CUSTOMER_ID] == 1
        assert bot._SCHED_RUNNING_ITEMS == set()
    assert bot._SCHED_METRICS["skipped_late"] == 0

    assert bot._dispatch_due_batches(async_mode=True) == 0
    expired = bot.load_mt_batch(batch["batch_id"])
    assert expired["status"] == "expired"
    assert expired["items"][0]["status"] == "expired"
    assert bot._SCHED_METRICS["skipped_late"] == 1
    assert len(sched_env.replies) == 1
    assert len(sched_env.dispatch_pool.calls) == 1
    assert sched_env.reschedule_calls == []
    assert sched_env.dispatch_calls == []
    assert sched_env.enqueued == []
    with bot._SCHED_ACTIVE_LOCK:
        assert bot._SCHED_ACTIVE_TOTAL == 1
        assert bot._SCHED_ACTIVE_BY_CUSTOMER[CUSTOMER_ID] == 1

    assert bot._dispatch_due_batches(async_mode=True) == 0
    assert bot._SCHED_METRICS["skipped_late"] == 1
    assert len(sched_env.replies) == 1


def test_running_item_is_not_reclaimed_or_resubmitted(sched_env):
    bot = sched_env.bot
    batch_id = "batch-r12-0004"
    queue_token = "queue-token-running"
    batch = _scheduled_batch(batch_id=batch_id, due_ts=BASE_TS - 5.0)
    item = batch["items"][0]
    stale_ts = BASE_TS - MAX_WAIT - 5.0
    item["status"] = "queued"
    item["queued_at"] = stale_ts
    item["submitted_at"] = stale_ts
    item["queue_token"] = queue_token
    item["wait_started_at"] = stale_ts
    bot.save_mt_batch(copy.deepcopy(batch))
    before = bot.load_mt_batch(batch_id)
    running_key = (batch_id, 1, queue_token)
    with bot._SCHED_ACTIVE_LOCK:
        bot._SCHED_RUNNING_ITEMS.add(running_key)
        bot._SCHED_ACTIVE_TOTAL = 1
        bot._SCHED_ACTIVE_BY_CUSTOMER[CUSTOMER_ID] = 1

    for _ in range(2):
        assert bot._dispatch_due_batches(async_mode=True) == 0

    after = bot.load_mt_batch(batch_id)
    after_item = after["items"][0]
    assert after["status"] == "scheduled"
    assert after_item["status"] == "queued"
    assert after_item["queue_token"] == queue_token
    assert after_item["queued_at"] == pytest.approx(stale_ts)
    assert after_item["submitted_at"] == pytest.approx(stale_ts)
    assert after_item["wait_started_at"] == pytest.approx(stale_ts)
    assert after["storage_seq"] == before["storage_seq"]
    assert sched_env.dispatch_pool.calls == []
    assert sched_env.reschedule_calls == []
    assert sched_env.dispatch_calls == []
    assert sched_env.enqueued == []
    assert sched_env.replies == []
    assert sched_env.lookups == []
    assert bot._SCHED_METRICS["skipped_late"] == 0
    assert bot._SCHED_METRICS["saturated"] == 0
    with bot._SCHED_ACTIVE_LOCK:
        assert running_key in bot._SCHED_RUNNING_ITEMS
        assert bot._SCHED_ACTIVE_TOTAL == 1
        assert bot._SCHED_ACTIVE_BY_CUSTOMER[CUSTOMER_ID] == 1

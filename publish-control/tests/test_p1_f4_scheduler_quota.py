"""F4 regression: synchronous dispatch must enforce the same quotas as async."""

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
CHAT_ID = "chat-f4"
CUSTOMER_ID = "customer-f4"


@pytest.fixture(scope="module")
def bot_module():
    inserted = str(BOT_DIR) not in sys.path
    if inserted:
        sys.path.insert(0, str(BOT_DIR))
    try:
        spec = importlib.util.spec_from_file_location(
            "bot_p1_f4_quota", BOT_DIR / "bot.py")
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


class _LazyFuture:
    def __init__(self, fn, args, kwargs):
        self._fn = fn
        self._args = args
        self._kwargs = kwargs
        self._done = False
        self._result = None

    def add_done_callback(self, _callback):
        return None

    def result(self):
        if not self._done:
            self._result = self._fn(*self._args, **self._kwargs)
            self._done = True
        return self._result

    def exception(self):
        return None


class _LazyDispatchPool:
    def __init__(self, bot):
        self.bot = bot
        self.calls = []
        self.active_at_submit = []
        self.futures = []

    def submit(self, fn, *args, **kwargs):
        self.calls.append((fn, args, kwargs))
        with self.bot._SCHED_ACTIVE_LOCK:
            self.active_at_submit.append((
                self.bot._SCHED_ACTIVE_TOTAL,
                dict(self.bot._SCHED_ACTIVE_BY_CUSTOMER),
            ))
        future = _LazyFuture(fn, args, kwargs)
        self.futures.append(future)
        return future


class _ImmediateNotifyPool:
    def __init__(self):
        self.calls = []

    def submit(self, fn, *args, **kwargs):
        self.calls.append((fn, args, kwargs))
        try:
            value = fn(*args, **kwargs)
        except Exception as exc:
            value = exc
        return _LazyFuture(lambda: value, (), {})


def _iso(ts):
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).isoformat()


def _batch(batch_id, *, device_id, due_ts):
    return {
        "batch_id": batch_id,
        "chat_id": CHAT_ID,
        "customer_id": CUSTOMER_ID,
        "device_id": device_id,
        "status": "scheduled",
        "draft_revision": 1,
        "items": [{
            "index": 1,
            "status": "scheduled",
            "schedule_at": _iso(due_ts),
            "plan_id": "plan-f4",
            "content_hash": "c" * 64,
            "confirm_token": "confirm-f4",
            "plan_path": r"C:\data\run\plan-f4.json",
            "preview_path": r"C:\data\run\preview-f4.json",
            "plan_data": {
                "plan_id": "plan-f4",
                "schedule_at": _iso(due_ts),
                "compliance": {"content_hash": "c" * 64},
                "piece": {},
            },
            "device_id": device_id,
            "title": "F4 quota regression",
        }],
    }


def _reset_scheduler(bot):
    with bot._SCHED_ACTIVE_LOCK:
        bot._SCHED_ACTIVE_TOTAL = 0
        bot._SCHED_ACTIVE_BY_CUSTOMER.clear()
        bot._SCHED_RUNNING_ITEMS.clear()
        bot._SCHED_METRICS.clear()
        bot._SCHED_METRICS.update({"skipped_late": 0, "saturated": 0})


def _install_env(monkeypatch, bot, tmp_path, *, tag):
    batch_dir = tmp_path / tag
    batch_dir.mkdir()
    monkeypatch.setattr(bot, "MT_BATCH_DIR", str(batch_dir))
    monkeypatch.setattr(bot, "SCHED_MAX_WAIT_SECONDS", MAX_WAIT)
    clock = _FakeClock(BASE_TS)
    monkeypatch.setattr(bot, "time", clock)
    pool = _LazyDispatchPool(bot)
    notify_pool = _ImmediateNotifyPool()
    monkeypatch.setattr(bot, "_SCHED_DISPATCH_POOL", pool)
    monkeypatch.setattr(bot, "_SCHED_NOTIFY_POOL", notify_pool)
    replies = []
    lookups = []
    reschedule_calls = []
    dispatch_calls = []

    def _ack_reply(*a, **k):
        replies.append((a, k))
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(bot, "reply", _ack_reply)
    monkeypatch.setattr(
        bot, "lookup_customer",
        lambda chat_id, **_kw: lookups.append(chat_id)
        or {"customer_id": CUSTOMER_ID})
    monkeypatch.setattr(
        bot, "_mt_reschedule_item",
        lambda *a, **k: reschedule_calls.append((a, k)))
    monkeypatch.setattr(
        bot, "_dispatch_mt_item",
        lambda *a, **k: dispatch_calls.append((a, k)))
    _reset_scheduler(bot)
    return SimpleNamespace(
        batch_dir=batch_dir,
        pool=pool,
        notify_pool=notify_pool,
        replies=replies,
        lookups=lookups,
        reschedule_calls=reschedule_calls,
        dispatch_calls=dispatch_calls,
    )


def test_sync_and_async_enforce_same_per_customer_quota(bot_module, tmp_path, monkeypatch):
    def run(async_mode):
        env = _install_env(
            monkeypatch, bot_module, tmp_path,
            tag="sync" if not async_mode else "async")
        batches = [
            _batch("batch-f4-%d" % index, device_id="device-%d" % index,
                   due_ts=BASE_TS - 5.0)
            for index in range(3)
        ]
        for batch in batches:
            bot_module.save_mt_batch(copy.deepcopy(batch))

        submitted = bot_module._dispatch_due_batches(async_mode=async_mode)
        statuses = {
            batch["batch_id"]: bot_module.load_mt_batch(batch["batch_id"])["items"][0]["status"]
            for batch in batches
        }
        active_at_submit = list(env.pool.active_at_submit)
        saturated = bot_module._SCHED_METRICS["saturated"]
        if async_mode:
            for future in env.pool.futures:
                future.result()
        with bot_module._SCHED_ACTIVE_LOCK:
            active_after = (bot_module._SCHED_ACTIVE_TOTAL,
                            dict(bot_module._SCHED_ACTIVE_BY_CUSTOMER))
        return {
            "submitted": submitted,
            "statuses": statuses,
            "active_at_submit": active_at_submit,
            "saturated": saturated,
            "active_after": active_after,
            "pool_calls": len(env.pool.calls),
            "dispatch_calls": len(env.dispatch_calls),
            "replies": len(env.replies),
        }

    sync_result = run(False)
    async_result = run(True)

    assert sync_result == async_result
    assert async_result["submitted"] == 2
    assert async_result["pool_calls"] == 2
    assert async_result["saturated"] == 1
    assert async_result["active_at_submit"] == [
        (1, {CUSTOMER_ID: 1}),
        (2, {CUSTOMER_ID: 2}),
    ]
    assert async_result["active_after"] == (0, {})
    assert sorted(async_result["statuses"].values()) == ["queued", "queued", "scheduled"]


@pytest.mark.parametrize("async_mode", [False, True])
def test_sync_and_async_enforce_total_quota(
        bot_module, tmp_path, monkeypatch, async_mode):
    env = _install_env(
        monkeypatch, bot_module, tmp_path,
        tag="total-sync" if not async_mode else "total-async")
    batch = _batch("batch-f4-total", device_id="device-total", due_ts=BASE_TS - 5.0)
    bot_module.save_mt_batch(copy.deepcopy(batch))
    with bot_module._SCHED_ACTIVE_LOCK:
        bot_module._SCHED_ACTIVE_TOTAL = bot_module._SCHED_MAX_WORKERS

    submitted = bot_module._dispatch_due_batches(async_mode=async_mode)

    assert submitted == 0
    assert env.pool.calls == []
    assert bot_module._SCHED_METRICS["saturated"] == 1
    stored = bot_module.load_mt_batch(batch["batch_id"])
    assert stored["items"][0]["status"] == "scheduled"
    assert stored["items"][0]["wait_started_at"] == pytest.approx(BASE_TS)
    assert env.replies == []


@pytest.mark.parametrize("async_mode", [False, True])
def test_sync_and_async_expire_late_item_under_saturated_quota(
        bot_module, tmp_path, monkeypatch, async_mode):
    env = _install_env(
        monkeypatch, bot_module, tmp_path,
        tag="late-sync" if not async_mode else "late-async")
    batch = _batch(
        "batch-f4-late", device_id="device-late", due_ts=BASE_TS - 5.0)
    batch["items"][0]["wait_started_at"] = BASE_TS - MAX_WAIT - 5.0
    bot_module.save_mt_batch(copy.deepcopy(batch))
    with bot_module._SCHED_ACTIVE_LOCK:
        bot_module._SCHED_ACTIVE_TOTAL = 2
        bot_module._SCHED_ACTIVE_BY_CUSTOMER[CUSTOMER_ID] = 2

    submitted = bot_module._dispatch_due_batches(async_mode=async_mode)

    assert submitted == 0
    assert env.pool.calls == []
    stored = bot_module.load_mt_batch(batch["batch_id"])
    assert stored["status"] == "expired"
    assert stored["items"][0]["status"] == "expired"
    assert bot_module._SCHED_METRICS["skipped_late"] == 1
    assert len(env.replies) == 1

"""Deterministic regressions for the bot-side fourth/fifth-round fixes.

Covers the queued scheduler hand-off into ``_dispatch_mt_item`` and the legacy
ledger cleanup script delegating to ``named_ops.ledger_unblock(layout)``.
"""

from __future__ import annotations

import copy
import contextlib
import datetime as dt
import importlib.util
import io
import json
import sys
from pathlib import Path
from unittest import mock

import pytest


ROOT = Path(__file__).resolve().parents[1]
CLIENT = ROOT / "client"
BOT_DIR = ROOT / "feishu_publish_bot"


@pytest.fixture(scope="module")
def bot_module():
    inserted = str(BOT_DIR) not in sys.path
    if inserted:
        sys.path.insert(0, str(BOT_DIR))
    try:
        spec = importlib.util.spec_from_file_location(
            "bot_regression_r5", BOT_DIR / "bot.py")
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


def _batch_state(*, batch_id, chat_id, customer_id, device_id, due,
                 item_status="scheduled", queue_token=None):
    item = {
        "index": 1,
        "status": item_status,
        "schedule_at": due.isoformat(),
        "plan_id": "plan-r5",
        "content_hash": "a" * 64,
        "confirm_token": "confirm-token-r5",
        "plan_path": r"C:\data\run\plan-r5.json",
        "preview_path": r"C:\data\run\preview-r5.json",
        "plan_data": {
            "plan_id": "plan-r5",
            "schedule_at": due.isoformat(),
            "compliance": {"content_hash": "a" * 64},
            "piece": {},
        },
        "device_id": device_id,
        "title": "R5 regression",
    }
    if queue_token is not None:
        item["queue_token"] = queue_token
        item["queued_at"] = due.timestamp()
    return {
        "batch_id": batch_id,
        "chat_id": chat_id,
        "customer_id": customer_id,
        "device_id": device_id,
        "status": "scheduled",
        "draft_revision": 1,
        "items": [item],
    }


def _patch_dispatch_externals(monkeypatch, bot, *, customer_id):
    enqueued = []
    replies = []

    def fake_enqueue(chat_id, kind, payload=None, command_id=None,
                     device_id=None, **_kwargs):
        enqueued.append({
            "chat_id": chat_id,
            "kind": kind,
            "payload": payload,
            "command_id": command_id,
            "device_id": device_id,
        })
        return {"command": {"command_id": command_id}}

    def fake_receipt(plan, _approver, **_kwargs):
        return {
            "receipt_id": "receipt-r5",
            "plan_id": (plan or {}).get("plan_id") or "plan-r5",
            "content_hash": "a" * 64,
            "signature": "test-signature",
            "operation_mode": "approved_publish",
        }

    monkeypatch.setattr(
        bot, "lookup_customer", lambda _chat, **_kw: {"customer_id": customer_id})
    monkeypatch.setattr(
        bot, "_mt_validate_dispatch_binding", lambda _chat, item: item)
    monkeypatch.setattr(
        bot, "_mt_validate_receipt", lambda _plan, _receipt: None)
    monkeypatch.setattr(bot, "_mt_reschedule_item", lambda *_a, **_kw: None)
    monkeypatch.setattr(bot, "enqueue_for_chat", fake_enqueue)
    monkeypatch.setattr(bot, "reply", lambda *a, **k: replies.append((a, k)))
    monkeypatch.setattr(bot.receipt_issue, "issue_receipt", fake_receipt)
    return enqueued, replies


def test_queued_scheduler_token_reaches_dispatched(bot_module, tmp_path, monkeypatch):
    batch_dir = tmp_path / "batches"
    batch_dir.mkdir()
    monkeypatch.setattr(bot_module, "MT_BATCH_DIR", str(batch_dir))
    due = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=5)
    batch = _batch_state(
        batch_id="batch-r5-0001",
        chat_id="chat-r5",
        customer_id="customer-r5",
        device_id="device-r5",
        due=due,
    )
    original_save = bot_module.save_mt_batch
    original_save(copy.deepcopy(batch))

    snapshots = []

    def save_and_capture(state):
        result = original_save(state)
        snapshots.append(copy.deepcopy(
            bot_module.load_mt_batch(state["batch_id"])))
        return result

    monkeypatch.setattr(bot_module, "save_mt_batch", save_and_capture)
    enqueued, _replies = _patch_dispatch_externals(
        monkeypatch, bot_module, customer_id="customer-r5")

    dispatched = bot_module._dispatch_due_batches()

    assert dispatched == 1
    assert [snap["items"][0]["status"] for snap in snapshots] == [
        "queued", "dispatching", "dispatched"]
    queued_item = snapshots[0]["items"][0]
    assert queued_item["queue_token"]
    assert "command_id" not in queued_item
    dispatching_item = snapshots[1]["items"][0]
    assert dispatching_item["status"] == "dispatching"
    assert dispatching_item["command_id"]
    assert "queue_token" not in dispatching_item

    final_state = bot_module.load_mt_batch(batch["batch_id"])
    assert final_state["items"][0]["status"] == "dispatched"
    assert len(enqueued) == 1
    assert enqueued[0]["command_id"] == final_state["items"][0]["command_id"]


def test_dispatch_rejects_mismatched_queue_token(bot_module, tmp_path, monkeypatch):
    batch_dir = tmp_path / "batches"
    batch_dir.mkdir()
    monkeypatch.setattr(bot_module, "MT_BATCH_DIR", str(batch_dir))
    due = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=5)
    batch = _batch_state(
        batch_id="batch-r5-0002",
        chat_id="chat-r5",
        customer_id="customer-r5",
        device_id="device-r5",
        due=due,
        item_status="queued",
        queue_token="expected-token",
    )
    bot_module.save_mt_batch(copy.deepcopy(batch))
    loaded = bot_module.load_mt_batch(batch["batch_id"])
    item = loaded["items"][0]
    enqueued, _replies = _patch_dispatch_externals(
        monkeypatch, bot_module, customer_id="customer-r5")

    with pytest.raises(bot_module.MTBindingError, match="持久化条目状态不是待下发"):
        bot_module._dispatch_mt_item(
            batch["chat_id"], loaded, item, expected_queue_token="wrong-token")

    assert enqueued == []
    persisted = bot_module.load_mt_batch(batch["batch_id"])["items"][0]
    assert persisted["status"] == "queued"
    assert persisted["queue_token"] == "expected-token"
    assert "command_id" not in persisted


def _use_real_client_modules(monkeypatch):
    monkeypatch.syspath_prepend(str(CLIENT))
    monkeypatch.delitem(sys.modules, "agent.winport.layout", raising=False)

def _seed_ledger(data_root: Path) -> Path:
    ledger_path = data_root / "run" / "stage2-ledger.json"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(
        json.dumps({
            "entries": {
                "orphan-r7": {"state": "RESERVED", "pid": 999999,
                              "reserved_at": "2020-01-01T00:00:00+00:00"},
                "published-r7": {"state": "CONSUMED"},
            }
        }),
        encoding="utf-8",
    )
    return ledger_path


def _exec_clear_source(source):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        exec(source, {})
    return buf.getvalue()


def test_ledger_auto_clear_source_constructs_layout_and_calls_unblock(
        bot_module, tmp_path, monkeypatch):
    data_root = tmp_path / "client-data"
    system_root = tmp_path / "client-system"
    data_root.mkdir()
    system_root.mkdir()
    monkeypatch.setenv("WINPORT_DATA", str(data_root))
    monkeypatch.setenv("WINPORT_SYSTEM", str(system_root))
    _use_real_client_modules(monkeypatch)
    ledger_path = _seed_ledger(data_root)
    source = bot_module._ledger_auto_clear_source(str(data_root))

    lines = [line.strip() for line in _exec_clear_source(source).splitlines()
             if line.strip()]
    assert lines
    info = json.loads(lines[-1])

    assert info["ok"] is True, info
    assert "orphan-r7" in info["removed"]
    assert "published-r7" not in info["removed"]
    assert Path(info["path"]) == ledger_path
    saved = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert "orphan-r7" not in saved.get("entries", {})
    assert "published-r7" in saved.get("entries", {})


def test_clear_client_ledger_blocks_uses_layout_for_custom_customer(
        bot_module, tmp_path, monkeypatch):
    worker_root = tmp_path / "worker"
    monkeypatch.setattr(bot_module, "WORKER_ROOT", str(worker_root))
    monkeypatch.setattr(bot_module, "CLI_ROOT", str(tmp_path / "cli"))
    monkeypatch.setattr(bot_module, "_use_named_ops", lambda: False)
    _use_real_client_modules(monkeypatch)
    customer_root = worker_root / "customers" / "customer-r7"
    ledger_path = _seed_ledger(customer_root)
    system_root = tmp_path / "cli"
    system_root.mkdir()
    remote_calls = []

    def execute_remotely(code, timeout=60, cwd=None, env=None):
        remote_calls.append((code, env))
        with monkeypatch.context() as mp:
            for k, v in (env or {}).items():
                mp.setenv(k, v)
            stdout = _exec_clear_source(code)
        return {
            "stdout": stdout,
            "stderr": "",
            "exit_code": 0,
        }

    monkeypatch.setattr(bot_module, "_client_exec_code", execute_remotely)

    info = bot_module.clear_client_ledger_blocks(customer_id="customer-r7")

    assert info["ok"] is True, info
    assert "orphan-r7" in info["removed"]
    assert "published-r7" not in info["removed"]
    assert Path(info["path"]) == ledger_path
    assert len(remote_calls) == 1
    generated, env = remote_calls[0]
    assert "ledger_unblock(layout)" in generated
    assert env["WINPORT_DATA"] == str(customer_root)
    saved = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert "orphan-r7" not in saved.get("entries", {})
    assert "published-r7" in saved.get("entries", {})

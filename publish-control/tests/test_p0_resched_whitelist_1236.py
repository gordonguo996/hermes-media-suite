"""F3 regressions: persistent editing ownership between resched_helper and the bot."""

from __future__ import annotations

import base64
import copy
import datetime as dt
import hashlib
import importlib.util
import io
import json
import sys
import time
from pathlib import Path
from unittest import mock

import pytest


ROOT = Path(__file__).resolve().parents[1]
BOT_DIR = ROOT / "feishu_publish_bot"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import resched_helper  # noqa: E402


OLD_SCHEDULE = "2026-12-20T09:30:00+08:00"
NEW_SCHEDULE = "2026-12-21T09:30:00+08:00"
BATCH_ID = "batch-p0b-0001"
CHAT_ID = "chat-p0b"
CUSTOMER_ID = "customer-p0b"
DEVICE_ID = "device-p0b"
PLAN_ID = "plan-p0b"
PLAN_PATH = r"C:\work\plan.json"
PREVIEW_PATH = r"C:\work\preview.json"
TOKEN = "confirm-token-new"


@pytest.fixture(scope="module")
def bot_module():
    inserted = str(BOT_DIR) not in sys.path
    if inserted:
        sys.path.insert(0, str(BOT_DIR))
    try:
        spec = importlib.util.spec_from_file_location(
            "bot_p0_resched_1236", BOT_DIR / "bot.py")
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


@pytest.fixture(autouse=True)
def _contract_source(monkeypatch):
    monkeypatch.setattr(resched_helper, "BOT", str(BOT_DIR / "bot.py"))
    resched_helper._BOT_FUNCS_CACHE.clear()


def _contract():
    return resched_helper._bot_contract_functions()


def _make_plan(schedule_at, *, title="Updated plan", topics=None):
    content_hash_fn, _digest_fn = _contract()
    plan = {
        "plan_id": PLAN_ID,
        "account_id": "acct-p0b",
        "schedule_at": schedule_at,
        "piece": {
            "title": title,
            "copy_body": "copy body",
            "sha256": "material-sha",
            "topics": list(topics if topics is not None else ["#old"]),
            "cover_sha256": {},
            "covers": {},
            "platform_account_id": "",
            "poi": None,
        },
        "compliance": {},
    }
    plan["compliance"]["content_hash"] = content_hash_fn(plan)
    return plan


def _make_preview(plan, token, *, problems=None, confirm_ref=None):
    return {
        "plan_id": plan.get("plan_id"),
        "material_fingerprint": (plan.get("compliance") or {}).get("content_hash"),
        "schedule_at": plan.get("schedule_at"),
        "confirm_token": token,
        "confirm_ref": confirm_ref if confirm_ref is not None else "dryrun:" + token[:16],
        "generated_at": "2026-12-18T10:00:00+00:00",
        "problems": list(problems or []),
        "warnings": [],
        "ok": not problems,
    }


def _valid_digest(state):
    _content_hash_fn, digest_fn = _contract()
    return digest_fn(state)


def _write_batch(tmp_path, monkeypatch, *, batch_status="scheduled",
                 item_status="scheduled", storage_seq=7,
                 batch_id=BATCH_ID, item_overrides=None, state_overrides=None):
    batch_dir = tmp_path / "mt_batches"
    batch_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(resched_helper, "BATCH_DIR", batch_dir)
    old_plan = _make_plan(OLD_SCHEDULE, title="Old plan", topics=["#old"])
    item = {
        "index": 1,
        "status": item_status,
        "draft_revision": 1,
        "plan_path": PLAN_PATH,
        "preview_path": PREVIEW_PATH,
        "schedule_at": OLD_SCHEDULE,
        "plan_id": PLAN_ID,
        "content_hash": old_plan["compliance"]["content_hash"],
        "plan_data": old_plan,
        "device_id": DEVICE_ID,
        "binding_epoch": 1,
        "name": "item-one",
        "title": "Old plan",
        "topics": ["#old"],
    }
    if item_overrides:
        item.update(item_overrides)
    state = {
        "batch_id": batch_id,
        "chat_id": CHAT_ID,
        "customer_id": CUSTOMER_ID,
        "device_id": DEVICE_ID,
        "status": batch_status,
        "storage_seq": storage_seq,
        "draft_revision": 1,
        "snapshot_id": "snapshot-p0b",
        "max_length": 30,
        "topics_answered": True,
        "created_at": time.time() - 60,
        "items": [item],
    }
    if state_overrides:
        state.update(state_overrides)
    state["confirmation_digest"] = _valid_digest(state)
    path = batch_dir / f"{batch_id}.json"
    path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    return batch_id, path, batch_dir, state


def _read_remote_stub(plan, preview, reads=None):
    def fake_remote(op, args, timeout=120):
        if reads is not None:
            reads.append((op, args))
        if op != "read":
            raise AssertionError("unexpected remote op: %s" % op)
        path = args.get("path")
        if path == PLAN_PATH:
            obj = plan
        elif path == PREVIEW_PATH:
            obj = preview
        else:
            return {"error": "missing remote file"}
        encoded = base64.b64encode(json.dumps(obj).encode("utf-8")).decode("ascii")
        return {"ok": True, "base64": encoded}
    return fake_remote


def _install_success(monkeypatch, *, token=TOKEN, sched=NEW_SCHEDULE,
                     plan=None, preview=None, on_resched=None, calls=None,
                     reads=None):
    new_plan = plan or _make_plan(sched, title="New plan", topics=["#old"])
    new_preview = preview or _make_preview(new_plan, token)

    def fake_resched(*args, **kwargs):
        if calls is not None:
            calls.append((args, kwargs))
        if on_resched is not None:
            on_resched()
        return token, "dry-run ok"

    monkeypatch.setattr(resched_helper, "resched", fake_resched)
    monkeypatch.setattr(
        resched_helper, "remote", _read_remote_stub(new_plan, new_preview, reads))
    return new_plan, new_preview


@pytest.mark.parametrize("target", ["batch", "item"])
@pytest.mark.parametrize("status", [
    "queued", "dispatching", "needs_reconcile", "editing", "active",
    "cancelled", "running", "completed",
])
def test_non_reschedulable_status_is_rejected_before_any_remote_call(
        tmp_path, monkeypatch, capsys, target, status):
    kwargs = {"batch_status": status} if target == "batch" else {"item_status": status}
    batch_id, path, _batch_dir, _state = _write_batch(tmp_path, monkeypatch, **kwargs)
    calls = []
    monkeypatch.setattr(
        resched_helper, "resched",
        lambda *a, **k: calls.append("resched") or ("tok", "tail"),
    )
    monkeypatch.setattr(
        resched_helper, "remote",
        lambda *a, **k: calls.append("remote") or {},
    )
    before = path.read_text(encoding="utf-8")

    rc = resched_helper.main(batch_id, 1, NEW_SCHEDULE)

    out = capsys.readouterr().out
    assert rc != 0
    assert calls == []
    assert "RESCHED ABORTED" in out
    assert status in out
    assert path.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("batch_status,item_status", [
    ("scheduled", "scheduled"),
    ("pending", "pending"),
    ("scheduled", "pending"),
])
def test_allowed_status_reconfirms_with_digest_and_refreshed_plan(
        tmp_path, monkeypatch, capsys, batch_status, item_status):
    batch_id, path, _batch_dir, _state = _write_batch(
        tmp_path, monkeypatch, batch_status=batch_status,
        item_status=item_status, storage_seq=7)
    calls = []
    new_plan, new_preview = _install_success(monkeypatch, calls=calls)

    rc = resched_helper.main(batch_id, 1, NEW_SCHEDULE)

    out = capsys.readouterr().out
    assert rc == 0, out
    assert len(calls) == 1
    assert calls[0][0][2] == NEW_SCHEDULE
    assert "OK item 1" in out
    state = json.loads(path.read_text(encoding="utf-8"))
    item = state["items"][0]
    assert state["status"] == "pending"
    assert state["storage_seq"] == 9
    assert state["draft_revision"] == 2
    assert "edit_token" not in state
    assert "edit_started_at" not in state
    assert state["confirmation_digest"] == _valid_digest(state)
    assert state["expires_at"] > time.time()
    assert item["status"] == "pending"
    assert "edit_token" not in item
    assert item["schedule_at"] == NEW_SCHEDULE
    assert item["confirm_token"] == TOKEN
    assert item["confirm_ref"] == "dryrun:" + TOKEN[:16]
    assert item["plan_data"] == new_plan
    assert item["plan_id"] == PLAN_ID
    assert item["content_hash"] == new_plan["compliance"]["content_hash"]
    assert item["preview_plan_id"] == PLAN_ID
    assert item["preview_fingerprint"] == item["content_hash"]
    assert item["preview_schedule_at"] == NEW_SCHEDULE
    assert item["preview_ok"] is True
    assert item["title"] == "New plan"
    assert new_preview["confirm_ref"] == "dryrun:" + TOKEN[:16]


def test_edit_claim_is_persisted_before_remote_and_blocks_bot_scheduler(
        tmp_path, monkeypatch, bot_module):
    batch_id, path, batch_dir, _state = _write_batch(tmp_path, monkeypatch)
    monkeypatch.setattr(bot_module, "MT_BATCH_DIR", str(batch_dir))
    monkeypatch.setattr(
        bot_module, "_mt_reschedule_item",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("scheduler refreshed item")),
    )
    observed = {}

    def during_remote():
        live = json.loads(path.read_text(encoding="utf-8"))
        item = live["items"][0]
        observed.update({
            "batch_status": live["status"],
            "batch_edit_token": live.get("edit_token"),
            "item_status": item.get("status"),
            "item_edit_token": item.get("edit_token"),
            "storage_seq": live.get("storage_seq"),
            "confirmation_digest": live.get("confirmation_digest"),
            "confirm_token": item.get("confirm_token"),
        })
        observed["dispatched"] = bot_module._dispatch_due_batches()
        with pytest.raises(bot_module.MTBindingError):
            bot_module._dispatch_mt_item(live["chat_id"], live, item)

    _install_success(monkeypatch, on_resched=during_remote)
    rc = resched_helper.main(batch_id, 1, NEW_SCHEDULE)

    assert rc == 0
    assert observed["batch_status"] == "editing"
    assert observed["item_status"] == "editing"
    assert observed["batch_edit_token"]
    assert observed["batch_edit_token"] == observed["item_edit_token"]
    assert observed["storage_seq"] == 8
    assert observed["confirmation_digest"] is None
    assert observed["confirm_token"] is None
    assert observed["dispatched"] == 0
    final = json.loads(path.read_text(encoding="utf-8"))
    assert final["status"] == "pending"
    assert final["items"][0]["status"] == "pending"
    assert final["confirmation_digest"] == _valid_digest(final)


def test_scheduler_claim_before_helper_aborts_without_remote_effect(
        tmp_path, monkeypatch, capsys):
    batch_id, path, _batch_dir, _state = _write_batch(
        tmp_path, monkeypatch,
        item_overrides={"status": "queued", "queue_token": "queue-p0b"},
    )
    calls = []
    monkeypatch.setattr(
        resched_helper, "resched",
        lambda *a, **k: calls.append("resched") or ("tok", "tail"),
    )
    monkeypatch.setattr(
        resched_helper, "remote",
        lambda *a, **k: calls.append("remote") or {},
    )
    before = path.read_text(encoding="utf-8")

    rc = resched_helper.main(batch_id, 1, NEW_SCHEDULE)

    out = capsys.readouterr().out
    assert rc != 0
    assert calls == []
    assert "queued" in out
    assert path.read_text(encoding="utf-8") == before


def test_scheduler_claims_first_item_then_helper_rejects_sibling_reschedule(
        tmp_path, monkeypatch, capsys, bot_module):
    batch_id, path, batch_dir, batch = _write_batch(tmp_path, monkeypatch)
    due = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=5)).isoformat()
    later = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).isoformat()
    first = batch["items"][0]
    second = copy.deepcopy(first)
    first.update({
        "schedule_at": due,
        "plan_path": r"C:\work\first-plan.json",
        "preview_path": r"C:\work\first-preview.json",
        "plan_id": "first-plan",
    })
    first["plan_data"].update(schedule_at=due, plan_id="first-plan")
    second.update({
        "index": 2,
        "name": "item-two",
        "title": "Second plan",
        "schedule_at": later,
        "plan_path": r"C:\work\second-plan.json",
        "preview_path": r"C:\work\second-preview.json",
        "plan_id": "second-plan",
    })
    second["plan_data"] = copy.deepcopy(first["plan_data"])
    second["plan_data"].update(schedule_at=later, plan_id="second-plan")
    batch["items"] = [first, second]
    batch["confirmation_digest"] = bot_module._mt_contract_digest(batch)
    path.write_text(json.dumps(batch, ensure_ascii=False, indent=1), encoding="utf-8")

    monkeypatch.setattr(bot_module, "MT_BATCH_DIR", str(batch_dir))
    monkeypatch.setattr(
        bot_module, "lookup_customer",
        lambda *a, **k: {"customer_id": CUSTOMER_ID})
    monkeypatch.setattr(bot_module, "_safe_sched_reply", lambda *a, **k: None)
    monkeypatch.setattr(bot_module, "_mt_validate_dispatch_binding", lambda c, i: i)
    monkeypatch.setattr(
        bot_module.receipt_issue, "issue_receipt",
        lambda *a, **k: {
            "receipt_id": "receipt-p0b",
            "plan_id": PLAN_ID,
            "content_hash": "hash-p0b",
            "operation_mode": "approved_publish",
        })
    monkeypatch.setattr(bot_module, "_mt_validate_receipt", lambda *a, **k: None)
    enqueued = []
    monkeypatch.setattr(
        bot_module, "enqueue_for_chat",
        lambda *a, **k: enqueued.append((a, k)) or {
            "command": {"command_id": k.get("command_id")}})

    remote_calls = []
    monkeypatch.setattr(
        resched_helper, "resched",
        lambda *a, **k: remote_calls.append("resched") or ("tok", "tail"))
    monkeypatch.setattr(
        resched_helper, "remote",
        lambda *a, **k: remote_calls.append("remote") or {})
    observed = {}

    def refresh_first(_chat, item, _schedule_at, **_kwargs):
        assert item["index"] == 1
        live_text = path.read_text(encoding="utf-8")
        live = json.loads(live_text)
        observed["first_status_before_helper"] = live["items"][0]["status"]
        observed["before_digest"] = live["confirmation_digest"]
        observed["helper_rc"] = resched_helper.main(batch_id, 2, NEW_SCHEDULE)
        after_text = path.read_text(encoding="utf-8")
        after = json.loads(after_text)
        observed["bytes_unchanged"] = after_text == live_text
        observed["storage_seq_unchanged"] = after["storage_seq"] == live["storage_seq"]
        observed["digest_unchanged"] = (
            after["confirmation_digest"] == live["confirmation_digest"])
        observed["target_status"] = after["items"][1]["status"]

    monkeypatch.setattr(bot_module, "_mt_reschedule_item", refresh_first)

    dispatched = bot_module._dispatch_due_batches()

    out = capsys.readouterr().out
    final = json.loads(path.read_text(encoding="utf-8"))
    assert observed["first_status_before_helper"] == "queued"
    assert observed["helper_rc"] == 3
    assert remote_calls == []
    assert observed["bytes_unchanged"] is True
    assert observed["storage_seq_unchanged"] is True
    assert observed["digest_unchanged"] is True
    assert observed["target_status"] == "scheduled"
    assert "queued" in out and "RESCHED ABORTED" in out
    assert dispatched == 1
    assert len(enqueued) == 1
    assert final["status"] == "active"
    assert final["items"][0]["status"] == "dispatched"
    assert final["items"][1]["status"] == "scheduled"
    assert final["confirmation_digest"] == observed["before_digest"]
    assert bot_module._mt_contract_digest(final) == observed["before_digest"]


def test_cancel_interleaving_during_remote_does_not_revive_batch(
        tmp_path, monkeypatch, capsys):
    batch_id, path, _batch_dir, _state = _write_batch(tmp_path, monkeypatch)
    calls = []

    def cancel_during_remote():
        live = json.loads(path.read_text(encoding="utf-8"))
        live["cancel_requested"] = True
        live["cancelled_at"] = time.time()
        live["status"] = "cancelled"
        live["storage_seq"] = int(live.get("storage_seq") or 0) + 1
        item = live["items"][0]
        item["status"] = "skipped"
        item["error"] = "cancelled by customer"
        item.pop("edit_token", None)
        item.pop("edit_started_at", None)
        live.pop("edit_token", None)
        path.write_text(json.dumps(live, ensure_ascii=False), encoding="utf-8")

    _install_success(monkeypatch, on_resched=cancel_during_remote, calls=calls)

    rc = resched_helper.main(batch_id, 1, NEW_SCHEDULE)

    out = capsys.readouterr().out
    assert len(calls) == 1
    assert rc != 0
    assert "CONFLICT" in out
    final = json.loads(path.read_text(encoding="utf-8"))
    assert final["status"] == "cancelled"
    assert final["cancel_requested"] is True
    assert final["items"][0]["status"] == "skipped"
    assert final["items"][0]["schedule_at"] == OLD_SCHEDULE
    assert "edit_token" not in final
    assert "edit_token" not in final["items"][0]


@pytest.mark.parametrize("finalize_also_fails", [False, True])
def test_remote_success_local_commit_failure_does_not_leave_schedulable(
        tmp_path, monkeypatch, capsys, finalize_also_fails):
    batch_id, path, batch_dir, _state = _write_batch(tmp_path, monkeypatch)
    _install_success(monkeypatch)
    original_write = resched_helper._atomic_write_json

    def fail_commit(target, value):
        if Path(target) == path and isinstance(value, dict):
            failing = {"pending"}
            if finalize_also_fails:
                failing.add("needs_reconcile")
            if value.get("status") in failing:
                raise OSError("local disk full")
        return original_write(target, value)

    monkeypatch.setattr(resched_helper, "_atomic_write_json", fail_commit)

    rc = resched_helper.main(batch_id, 1, NEW_SCHEDULE)

    out = capsys.readouterr().out
    assert rc == 5, out
    final = json.loads(path.read_text(encoding="utf-8"))
    assert final["status"] not in ("scheduled", "pending")
    if finalize_also_fails:
        assert final["status"] == "editing"
        assert final.get("edit_token")
        assert final["items"][0]["status"] == "editing"
    else:
        assert final["status"] == "needs_reconcile"
        assert "edit_token" not in final
        assert final["items"][0]["status"] == "needs_reconcile"
        assert "edit_token" not in final["items"][0]
    assert batch_dir == path.parent


def test_remote_failure_releases_editing_as_needs_reconcile(
        tmp_path, monkeypatch, capsys):
    batch_id, path, _batch_dir, _state = _write_batch(tmp_path, monkeypatch)
    remote_calls = []
    monkeypatch.setattr(
        resched_helper, "resched",
        lambda *a, **k: remote_calls.append("resched") or (None, "remote failed"),
    )
    monkeypatch.setattr(
        resched_helper, "remote",
        lambda *a, **k: remote_calls.append("read") or {},
    )

    rc = resched_helper.main(batch_id, 1, NEW_SCHEDULE)

    out = capsys.readouterr().out
    assert rc == 2, out
    assert remote_calls == ["resched"]
    final = json.loads(path.read_text(encoding="utf-8"))
    assert final["status"] == "needs_reconcile"
    assert "edit_token" not in final
    assert final["items"][0]["status"] == "needs_reconcile"
    assert "edit_token" not in final["items"][0]
    assert final["items"][0]["schedule_at"] == OLD_SCHEDULE
    assert final.get("confirmation_digest") is None


def test_invalid_remote_readback_aborts_and_releases_editing(
        tmp_path, monkeypatch, capsys):
    batch_id, path, _batch_dir, _state = _write_batch(tmp_path, monkeypatch)
    bad_plan = _make_plan(NEW_SCHEDULE, title="Bad plan")
    bad_preview = _make_preview(bad_plan, TOKEN, confirm_ref="dryrun:wrong")
    _install_success(monkeypatch, plan=bad_plan, preview=bad_preview)

    rc = resched_helper.main(batch_id, 1, NEW_SCHEDULE)

    out = capsys.readouterr().out
    assert rc == 2, out
    assert "confirm_ref" in out
    final = json.loads(path.read_text(encoding="utf-8"))
    assert final["status"] == "needs_reconcile"
    assert "edit_token" not in final
    assert final["items"][0]["status"] == "needs_reconcile"


def test_helper_refreshes_dialog_to_awaiting_confirmation(
        tmp_path, monkeypatch):
    batch_id, path, batch_dir, state = _write_batch(tmp_path, monkeypatch)
    key = hashlib.sha256(json.dumps([CHAT_ID, CUSTOMER_ID]).encode()).hexdigest()
    dialog_path = batch_dir / "dialog" / (key + ".json")
    dialog_path.parent.mkdir(parents=True)
    dialog_path.write_text(json.dumps({
        "chat_id": CHAT_ID,
        "customer_id": CUSTOMER_ID,
        "batch_id": batch_id,
        "revision": 1,
        "status": "scheduled",
        "expires_at": time.time() + 60,
    }), encoding="utf-8")
    _install_success(monkeypatch)

    rc = resched_helper.main(batch_id, 1, NEW_SCHEDULE)

    assert rc == 0
    final = json.loads(path.read_text(encoding="utf-8"))
    dialog = json.loads(dialog_path.read_text(encoding="utf-8"))
    assert final["status"] == "pending"
    assert dialog["status"] == "awaiting_confirmation"
    assert dialog["revision"] == final["draft_revision"]


def test_bot_scheduler_never_claims_editing_batch_or_item(
        bot_module, tmp_path, monkeypatch):
    batch_dir = tmp_path / "mt_batches"
    batch_dir.mkdir()
    monkeypatch.setattr(bot_module, "MT_BATCH_DIR", str(batch_dir))
    due = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=5)
    item = {
        "index": 1,
        "status": "editing",
        "schedule_at": due.isoformat(),
        "plan_id": PLAN_ID,
        "content_hash": "a" * 64,
        "confirm_token": "old",
        "plan_path": PLAN_PATH,
        "preview_path": PREVIEW_PATH,
        "plan_data": {"plan_id": PLAN_ID, "schedule_at": due.isoformat(),
                      "piece": {}, "compliance": {"content_hash": "a" * 64}},
        "device_id": DEVICE_ID,
        "edit_token": "edit-token-1",
    }
    state = {
        "batch_id": "batch-bot-edit-01",
        "chat_id": CHAT_ID,
        "customer_id": CUSTOMER_ID,
        "device_id": DEVICE_ID,
        "status": "editing",
        "edit_token": "edit-token-1",
        "draft_revision": 2,
        "items": [item],
    }
    (batch_dir / "batch-bot-edit-01.json").write_text(
        json.dumps(state), encoding="utf-8")
    enqueued = []
    monkeypatch.setattr(bot_module, "_mt_validate_dispatch_binding",
                        lambda _chat, _item: _item)
    monkeypatch.setattr(bot_module, "enqueue_for_chat",
                        lambda *a, **k: enqueued.append((a, k)))
    monkeypatch.setattr(bot_module, "_mt_reschedule_item",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("editing item was rescheduled")))

    assert bot_module._dispatch_due_batches() == 0
    loaded = bot_module.load_mt_batch("batch-bot-edit-01")
    with pytest.raises(bot_module.MTBindingError, match="editing"):
        bot_module._dispatch_mt_item(CHAT_ID, loaded, loaded["items"][0])
    assert enqueued == []

    item["status"] = "scheduled"
    state["status"] = "scheduled"
    (batch_dir / "batch-bot-edit-01.json").write_text(
        json.dumps(state), encoding="utf-8")
    assert bot_module._dispatch_due_batches() == 0
    assert enqueued == []


def test_bot_cancel_state_clears_editing_claim(bot_module):
    state = {
        "batch_id": "batch-bot-cancel-01",
        "chat_id": CHAT_ID,
        "customer_id": CUSTOMER_ID,
        "status": "editing",
        "edit_token": "edit-token-2",
        "edit_started_at": time.time(),
        "items": [{
            "index": 1,
            "status": "editing",
            "edit_token": "edit-token-2",
            "edit_started_at": time.time(),
            "confirm_token": "stale",
        }],
    }

    bot_module._mt_cancel_state(state)

    assert state["status"] == "cancelled"
    assert "edit_token" not in state
    assert "edit_started_at" not in state
    assert state["items"][0]["status"] == "skipped"
    assert "edit_token" not in state["items"][0]
    assert "confirm_token" not in state["items"][0]


def _bot_batch_for_change(bot_module, batch_dir):
    batch_id = "batch-bot-sched-01"
    old_plan = _make_plan(OLD_SCHEDULE, title="Bot old", topics=["#old"])
    batch = {
        "batch_id": batch_id,
        "chat_id": CHAT_ID,
        "customer_id": CUSTOMER_ID,
        "device_id": DEVICE_ID,
        "status": "scheduled",
        "topics_answered": True,
        "draft_revision": 1,
        "snapshot_id": "snapshot-bot",
        "max_length": 30,
        "items": [{
            "index": 1,
            "status": "scheduled",
            "plan_path": PLAN_PATH,
            "preview_path": PREVIEW_PATH,
            "schedule_at": OLD_SCHEDULE,
            "plan_id": PLAN_ID,
            "content_hash": old_plan["compliance"]["content_hash"],
            "plan_data": old_plan,
            "device_id": DEVICE_ID,
            "binding_epoch": 1,
            "name": "bot-item",
            "title": "Bot old",
            "topics": ["#old"],
        }],
    }
    batch["confirmation_digest"] = bot_module._mt_contract_digest(batch)
    bot_module.save_mt_batch(copy.deepcopy(batch))
    return batch_id, batch


def test_bot_change_schedule_reuses_editing_claim_and_reconfirms(
        bot_module, tmp_path, monkeypatch):
    batch_dir = tmp_path / "mt_batches"
    batch_dir.mkdir()
    monkeypatch.setattr(bot_module, "MT_BATCH_DIR", str(batch_dir))
    batch_id, _batch = _bot_batch_for_change(bot_module, batch_dir)
    chat_id = CHAT_ID
    bot_module.MT_CANCEL_SIGNALS.discard(chat_id)
    fixed_target = dt.datetime(
        2026, 12, 20, 11, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    dialog_path = bot_module._dialog_path(chat_id, CUSTOMER_ID)
    bot_module._dialog_write(dialog_path, {
        "schema": "bot-dialog/1",
        "chat_id": chat_id,
        "customer_id": CUSTOMER_ID,
        "batch_id": batch_id,
        "revision": 1,
        "status": "scheduled",
        "expires_at": time.time() + 600,
        "history": [],
    })
    observed = []
    replies = []
    cards = []
    monkeypatch.setattr(
        bot_module, "lookup_customer",
        lambda *_a, **_k: {"customer_id": CUSTOMER_ID})
    monkeypatch.setattr(bot_module, "_parse_cn_time", lambda _text: fixed_target)
    monkeypatch.setattr(bot_module, "reply",
                        lambda chat, text: replies.append((chat, text)))
    monkeypatch.setattr(bot_module, "send_mt_confirm_card",
                        lambda chat, batch: cards.append((chat, batch)))

    def fake_reschedule(_chat, item, schedule_at, **_kwargs):
        live = bot_module.load_mt_batch(batch_id)
        observed.append({
            "batch_status": live["status"],
            "batch_edit_token": live.get("edit_token"),
            "item_status": live["items"][0]["status"],
            "item_edit_token": live["items"][0].get("edit_token"),
        })
        item["schedule_at"] = schedule_at
        item["confirm_token"] = "bot-new-token"
        return item

    monkeypatch.setattr(bot_module, "_mt_reschedule_item", fake_reschedule)

    bot_module._mt_change_schedule_locked(chat_id, "明天11点")

    assert len(observed) == 1
    assert observed[0]["batch_status"] == "editing"
    assert observed[0]["item_status"] == "editing"
    assert observed[0]["batch_edit_token"]
    assert observed[0]["batch_edit_token"] == observed[0]["item_edit_token"]
    final = bot_module.load_mt_batch(batch_id)
    assert final["status"] == "pending"
    assert "edit_token" not in final
    assert "edit_started_at" not in final
    assert final["draft_revision"] == 2
    assert final["confirmation_digest"] == bot_module._mt_contract_digest(final)
    assert final["items"][0]["status"] == "pending"
    assert "edit_token" not in final["items"][0]
    assert final["items"][0]["confirm_token"] == "bot-new-token"
    dialog = bot_module._dialog_load(chat_id, CUSTOMER_ID)
    assert dialog["status"] == "awaiting_confirmation"
    assert dialog["revision"] == 2
    assert cards
    assert replies


def test_bot_change_schedule_failure_releases_editing(
        bot_module, tmp_path, monkeypatch):
    batch_dir = tmp_path / "mt_batches"
    batch_dir.mkdir()
    monkeypatch.setattr(bot_module, "MT_BATCH_DIR", str(batch_dir))
    batch_id, _batch = _bot_batch_for_change(bot_module, batch_dir)
    bot_module.MT_CANCEL_SIGNALS.discard(CHAT_ID)
    fixed_target = dt.datetime(
        2026, 12, 20, 11, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    bot_module._dialog_write(bot_module._dialog_path(CHAT_ID, CUSTOMER_ID), {
        "schema": "bot-dialog/1",
        "chat_id": CHAT_ID,
        "customer_id": CUSTOMER_ID,
        "batch_id": batch_id,
        "revision": 1,
        "status": "scheduled",
        "expires_at": time.time() + 600,
        "history": [],
    })
    replies = []
    monkeypatch.setattr(
        bot_module, "lookup_customer",
        lambda *_a, **_k: {"customer_id": CUSTOMER_ID})
    monkeypatch.setattr(bot_module, "_parse_cn_time", lambda _text: fixed_target)
    monkeypatch.setattr(bot_module, "reply",
                        lambda chat, text: replies.append((chat, text)))
    monkeypatch.setattr(
        bot_module, "_mt_reschedule_item",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("remote failed")),
    )

    bot_module._mt_change_schedule_locked(CHAT_ID, "明天11点")

    final = bot_module.load_mt_batch(batch_id)
    assert final["status"] == "needs_reconcile"
    assert "edit_token" not in final
    assert "edit_started_at" not in final
    assert final.get("confirmation_digest") is None
    assert final["items"][0]["status"] == "needs_reconcile"
    assert "edit_token" not in final["items"][0]
    assert replies


def test_real_resched_sentinel_shape_is_validated_and_committed(
        tmp_path, monkeypatch, capsys):
    batch_id, path, _batch_dir, _state = _write_batch(tmp_path, monkeypatch)
    new_plan = _make_plan(NEW_SCHEDULE, title="Sentinel plan", topics=["#old"])
    new_preview = _make_preview(new_plan, TOKEN)
    sentinel = {
        "ok": True,
        "plan_id": PLAN_ID,
        "schedule_at": NEW_SCHEDULE,
        "content_hash": new_plan["compliance"]["content_hash"],
        "preview_plan_id": PLAN_ID,
        "preview_fingerprint": new_plan["compliance"]["content_hash"],
        "preview_schedule_at": NEW_SCHEDULE,
        "preview_generated_at": new_preview["generated_at"],
        "confirm_token": TOKEN,
        "confirm_ref": "dryrun:" + TOKEN[:16],
        "dryrun_exit": 0,
        "problems": [],
        "warnings": [],
        "reason": "",
    }
    monkeypatch.setattr(
        resched_helper, "resched",
        lambda *a, **k: (TOKEN, "dry-run ok", sentinel),
    )
    monkeypatch.setattr(
        resched_helper, "remote", _read_remote_stub(new_plan, new_preview),
    )

    rc = resched_helper.main(batch_id, 1, NEW_SCHEDULE)

    out = capsys.readouterr().out
    assert rc == 0, out
    final = json.loads(path.read_text(encoding="utf-8"))
    item = final["items"][0]
    assert final["status"] == "pending"
    assert item["status"] == "pending"
    assert item["schedule_at"] == NEW_SCHEDULE
    assert item["confirm_token"] == TOKEN
    assert item["preview_ok"] is True
    assert item["preview_problems"] == []
    assert item["plan_data"] == new_plan
    assert final["confirmation_digest"] == _valid_digest(final)
    assert "edit_token" not in final and "edit_token" not in item


def test_sentinel_content_hash_mismatch_marks_needs_reconcile(
        tmp_path, monkeypatch, capsys):
    batch_id, path, _batch_dir, _state = _write_batch(tmp_path, monkeypatch)
    new_plan = _make_plan(NEW_SCHEDULE, title="Sentinel mismatch")
    new_preview = _make_preview(new_plan, TOKEN)
    bad_sentinel = {
        "ok": True,
        "plan_id": PLAN_ID,
        "schedule_at": NEW_SCHEDULE,
        "content_hash": "wrong-hash",
        "confirm_token": TOKEN,
        "dryrun_exit": 0,
        "problems": [],
    }
    monkeypatch.setattr(
        resched_helper, "resched",
        lambda *a, **k: (TOKEN, "dry-run ok", bad_sentinel),
    )
    monkeypatch.setattr(
        resched_helper, "remote", _read_remote_stub(new_plan, new_preview),
    )

    rc = resched_helper.main(batch_id, 1, NEW_SCHEDULE)

    out = capsys.readouterr().out
    assert rc == 2, out
    assert "content_hash" in out
    final = json.loads(path.read_text(encoding="utf-8"))
    assert final["status"] == "needs_reconcile"
    assert "edit_token" not in final
    assert final["items"][0]["status"] == "needs_reconcile"
    assert "edit_token" not in final["items"][0]


def test_other_editing_item_aborts_before_remote(
        tmp_path, monkeypatch, capsys):
    batch_id, path, _batch_dir, state = _write_batch(tmp_path, monkeypatch)
    second = copy.deepcopy(state["items"][0])
    second.update({
        "index": 2,
        "status": "editing",
        "edit_token": "someone-else",
        "name": "item-two",
    })
    state["items"].append(second)
    state["confirmation_digest"] = _valid_digest(state)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    calls = []
    monkeypatch.setattr(
        resched_helper, "resched",
        lambda *a, **k: calls.append("resched") or ("tok", "tail"),
    )
    monkeypatch.setattr(
        resched_helper, "remote",
        lambda *a, **k: calls.append("remote") or {},
    )
    before = path.read_text(encoding="utf-8")

    rc = resched_helper.main(batch_id, 1, NEW_SCHEDULE)

    out = capsys.readouterr().out
    assert rc == 3
    assert calls == []
    assert "editing item" in out
    assert path.read_text(encoding="utf-8") == before

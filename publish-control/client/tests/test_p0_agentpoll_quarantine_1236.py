"""P0-A regressions: quarantine failures must keep the only unsaved result."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from winport import agentpoll


def _config(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    return agentpoll.AgentConfig(
        customer_id="customer-p0a",
        token="test-token",
        control_url="http://127.0.0.1:8899",
        data_root=str(tmp_path),
        single_root=True,
        state_file=run / "agentpoll-state.json",
        status_file=run / "agentpoll-status.json",
    )


def _reject(*_args, **_kwargs):
    raise agentpoll.ResultRejectedError("permanent 4xx", status_code=400)


def _unsaved_path(tmp_path, command_id):
    return tmp_path / "run" / "agentpoll-unsaved" / f"{command_id}.json"


def _quarantine_files(tmp_path):
    return sorted((tmp_path / "run" / "agentpoll-quarantine").glob("*.json"))


def _running_with_unsaved(config, command_id, marker):
    state = agentpoll._state_for(config)
    state.claim_or_inspect(command_id, "publish")
    result = {
        "ok": True,
        "status": "done",
        "command_id": command_id,
        "marker": marker,
    }
    state.stage_unsaved(command_id, "publish", result)
    assert state.get(command_id)["status"] == "running"
    assert "result" not in state.get(command_id)
    assert _unsaved_path(Path(config.data_root), command_id).is_file()
    return state, result


class _FailingLock:
    def __enter__(self):
        raise RuntimeError("state lock unavailable")

    def __exit__(self, *_args):
        return False


def test_missing_entry_quarantine_keeps_unsaved(tmp_path, monkeypatch):
    config = _config(tmp_path)
    state = agentpoll._state_for(config)
    poller = agentpoll.AgentPoller(config)
    command_id = "cmd-p0a-missing-entry"
    result = {"ok": True, "status": "done", "marker": "missing-entry"}
    state.stage_unsaved(command_id, "publish", result)
    monkeypatch.setattr(agentpoll, "post_result", _reject)
    unsaved = tmp_path / "run" / "agentpoll-unsaved" / f"{command_id}.json"
    assert unsaved.is_file()

    poller._deliver_result(
        state, {"command_id": command_id, "kind": "publish"}, result,
    )

    assert unsaved.is_file(), "unsaved result was cleared without quarantine proof"
    record = json.loads(unsaved.read_text(encoding="utf-8"))
    assert record["command_id"] == command_id
    assert record["result"]["marker"] == "missing-entry"


def test_process_command_unsaved_result_is_quarantined_with_actual_result(
        tmp_path, monkeypatch):
    config = _config(tmp_path)
    state = agentpoll._state_for(config)
    poller = agentpoll.AgentPoller(config)
    command_id = "cmd-p0a-unsaved-actual"
    command = {"command_id": command_id, "kind": "publish"}
    monkeypatch.setattr(
        agentpoll, "execute_command",
        lambda *_args, **_kwargs: {
            "ok": True, "status": "done", "marker": "ONLY-RESULT",
        },
    )
    monkeypatch.setattr(
        agentpoll.CommandState, "mark_result",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError("transient write failure")),
    )
    result = agentpoll.process_command(config, command)

    assert state.get(command_id)["status"] == "running"
    assert "result" not in state.get(command_id)
    unsaved = _unsaved_path(tmp_path, command_id)
    assert unsaved.is_file()

    monkeypatch.setattr(agentpoll, "post_result", _reject)

    assert poller._deliver_result(state, command, result) is False

    assert not unsaved.exists()
    main_entry = state.get(command_id)
    assert main_entry["quarantined"] is True
    assert main_entry["result"]["marker"] == "ONLY-RESULT"
    assert main_entry["result"]["command_id"] == command_id
    files = _quarantine_files(tmp_path)
    assert len(files) == 1
    snapshot = json.loads(files[0].read_text(encoding="utf-8"))
    assert snapshot["command_id"] == command_id
    assert snapshot["quarantined"] is True
    assert snapshot["result"]["marker"] == "ONLY-RESULT"

    reopened = agentpoll.CommandState(config.state_file)
    assert reopened.get(command_id)["result"]["marker"] == "ONLY-RESULT"


def test_running_entry_without_result_is_not_quarantine_proof(tmp_path):
    config = _config(tmp_path)
    state = agentpoll._state_for(config)
    command_id = "cmd-p0a-running-only"
    state.claim_or_inspect(command_id, "publish")

    assert state.mark_quarantined(command_id, "rejected") is None
    assert _quarantine_files(tmp_path) == []
    assert "result" not in state.get(command_id)
    assert not state.get(command_id).get("quarantined")


def test_existing_result_entry_is_preserved_in_quarantine(tmp_path):
    config = _config(tmp_path)
    state = agentpoll._state_for(config)
    command_id = "cmd-p0a-main-result"
    result = {
        "ok": True,
        "status": "done",
        "command_id": command_id,
        "marker": "main-result",
    }
    state.mark_result(command_id, result)

    snapshot = state.mark_quarantined(command_id, "rejected")

    assert snapshot is not None
    assert snapshot["result"]["marker"] == "main-result"
    assert snapshot["command_id"] == command_id
    assert state.get(command_id)["result"]["marker"] == "main-result"
    assert len(_quarantine_files(tmp_path)) == 1


def test_unsaved_actual_result_overrides_stale_main_result(tmp_path):
    config = _config(tmp_path)
    state = agentpoll._state_for(config)
    command_id = "cmd-p0a-stale-main"
    state.mark_result(command_id, {
        "ok": True,
        "status": "done",
        "command_id": command_id,
        "marker": "stale-result",
    })
    state.stage_unsaved(command_id, "publish", {
        "ok": True,
        "status": "done",
        "command_id": command_id,
        "marker": "actual-result",
    })

    snapshot = state.mark_quarantined(command_id, "rejected")

    assert snapshot is not None
    assert snapshot["result"]["marker"] == "actual-result"
    assert state.get(command_id)["result"]["marker"] == "actual-result"
    assert _unsaved_path(tmp_path, command_id).is_file()
    assert json.loads(_quarantine_files(tmp_path)[0].read_text(
        encoding="utf-8"))["result"]["marker"] == "actual-result"


@pytest.mark.parametrize("mode", ["immediate", "flush"])
@pytest.mark.parametrize("failure", ["lock", "main_write", "quarantine_write"])
def test_quarantine_persistence_failure_keeps_unsaved(
        tmp_path, monkeypatch, caplog, mode, failure):
    config = _config(tmp_path)
    state, result = _running_with_unsaved(
        config, f"cmd-p0a-{mode}-{failure}", f"marker-{mode}-{failure}")
    poller = agentpoll.AgentPoller(config)
    monkeypatch.setattr(agentpoll, "post_result", _reject)
    original_write = agentpoll._write_json_atomic

    if failure == "lock":
        state._file_lock = _FailingLock()
        monkeypatch.setattr(
            agentpoll, "FileLock", lambda *_a, **_k: _FailingLock())
    elif failure == "main_write":
        def fail_main_state(path, data):
            if Path(path) == Path(config.state_file):
                raise OSError("main state disk full")
            return original_write(path, data)
        monkeypatch.setattr(agentpoll, "_write_json_atomic", fail_main_state)
    else:
        def fail_quarantine(path, data):
            if "agentpoll-quarantine" in Path(path).parts:
                raise OSError("quarantine disk full")
            return original_write(path, data)
        monkeypatch.setattr(agentpoll, "_write_json_atomic", fail_quarantine)

    with caplog.at_level("WARNING"):
        if mode == "immediate":
            poller._deliver_result(
                state, {"command_id": result["command_id"], "kind": "publish"},
                result,
            )
        else:
            poller._flush_pending()

    unsaved = _unsaved_path(tmp_path, result["command_id"])
    assert unsaved.is_file(), "unsaved result was consumed before quarantine proof"
    record = json.loads(unsaved.read_text(encoding="utf-8"))
    assert record["result"]["marker"] == result["marker"]
    assert "quarantine" in caplog.text.lower() or "state" in caplog.text.lower()
    for path in _quarantine_files(tmp_path):
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        if snapshot.get("command_id") == result["command_id"]:
            assert snapshot["result"]["marker"] == result["marker"]


def test_flush_pending_quarantines_unsaved_result_after_restart(
        tmp_path, monkeypatch):
    config = _config(tmp_path)
    state, result = _running_with_unsaved(
        config, "cmd-p0a-flush-restart", "flush-only-result")
    poller = agentpoll.AgentPoller(config)
    monkeypatch.setattr(agentpoll, "post_result", _reject)

    poller._flush_pending()

    assert not _unsaved_path(tmp_path, result["command_id"]).exists()
    assert state.get(result["command_id"])["result"]["marker"] == "flush-only-result"
    files = _quarantine_files(tmp_path)
    assert len(files) == 1
    snapshot = json.loads(files[0].read_text(encoding="utf-8"))
    assert snapshot["result"]["marker"] == "flush-only-result"
    assert snapshot["command_id"] == result["command_id"]

    reopened = agentpoll.CommandState(config.state_file)
    assert reopened.get(result["command_id"])["quarantined"] is True
    assert reopened.get(result["command_id"])["result"]["marker"] == "flush-only-result"


def test_existing_quarantine_without_result_is_repaired_from_unsaved(
        tmp_path, monkeypatch):
    config = _config(tmp_path)
    state = agentpoll._state_for(config)
    poller = agentpoll.AgentPoller(config)
    command_id = "cmd-p0a-repair"
    state.mark_running(command_id, "publish")
    data = state._read()
    data["commands"][command_id].update({
        "quarantined": True,
        "quarantined_at": time.time(),
    })
    state._write(data)
    result = {
        "ok": True, "status": "done", "command_id": command_id,
        "marker": "repair-result",
    }
    state.stage_unsaved(command_id, "publish", result)
    monkeypatch.setattr(
        agentpoll, "post_result",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not repost")),
    )

    assert poller._deliver_result(
        state, {"command_id": command_id, "kind": "publish"}, result) is False

    assert not _unsaved_path(tmp_path, command_id).exists()
    assert state.get(command_id)["result"]["marker"] == "repair-result"
    snapshot = json.loads(_quarantine_files(tmp_path)[0].read_text(
        encoding="utf-8"))
    assert snapshot["result"]["marker"] == "repair-result"


def test_stale_quarantined_result_is_replaced_by_actual_unsaved_result(
        tmp_path, monkeypatch):
    config = _config(tmp_path)
    state = agentpoll._state_for(config)
    poller = agentpoll.AgentPoller(config)
    command_id = "cmd-p0a-stale-quarantine"
    stale = {
        "ok": True, "status": "done", "command_id": command_id,
        "marker": "stale-quarantined",
    }
    state.mark_result(command_id, stale)
    assert state.mark_quarantined(
        command_id, "old rejection", result=stale) is not None
    actual = {
        "ok": True, "status": "done", "command_id": command_id,
        "marker": "actual-unsaved",
    }
    state.stage_unsaved(command_id, "publish", actual)
    monkeypatch.setattr(
        agentpoll, "post_result",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not repost")),
    )

    assert poller._deliver_result(
        state, {"command_id": command_id, "kind": "publish"}, actual) is False

    assert not _unsaved_path(tmp_path, command_id).exists()
    assert state.get(command_id)["result"]["marker"] == "actual-unsaved"
    snapshots = [json.loads(path.read_text(encoding="utf-8"))
                 for path in _quarantine_files(tmp_path)]
    assert any(item.get("command_id") == command_id
               and item["result"]["marker"] == "actual-unsaved"
               for item in snapshots)


def test_main_write_failure_then_restart_flush_repairs_and_clears_unsaved(
        tmp_path, monkeypatch):
    config = _config(tmp_path)
    command_id = "cmd-p0a-main-write-recovery"
    state, result = _running_with_unsaved(
        config, command_id, "persisted-after-recovery")
    poller = agentpoll.AgentPoller(config)
    monkeypatch.setattr(agentpoll, "post_result", _reject)
    original_write = agentpoll._write_json_atomic
    failed_once = {"done": False}

    def fail_first_main_write(path, data):
        if (not failed_once["done"]
                and Path(path) == Path(config.state_file)):
            failed_once["done"] = True
            raise OSError("main state write failed once")
        return original_write(path, data)

    monkeypatch.setattr(
        agentpoll, "_write_json_atomic", fail_first_main_write)

    assert poller._deliver_result(
        state, {"command_id": command_id, "kind": "publish"}, result) is False
    assert failed_once["done"] is True
    assert _unsaved_path(tmp_path, command_id).is_file()
    assert "result" not in state.get(command_id)
    proof = [json.loads(path.read_text(encoding="utf-8"))
             for path in _quarantine_files(tmp_path)]
    assert any(item.get("result", {}).get("marker") == "persisted-after-recovery"
               for item in proof)

    monkeypatch.setattr(agentpoll, "_write_json_atomic", original_write)
    agentpoll.AgentPoller(config)._flush_pending()

    assert not _unsaved_path(tmp_path, command_id).exists()
    reopened = agentpoll.CommandState(config.state_file)
    entry = reopened.get(command_id)
    assert entry["quarantined"] is True
    assert entry["result"]["command_id"] == command_id
    assert entry["result"]["marker"] == "persisted-after-recovery"


def test_claim_or_inspect_keeps_unsaved_when_quarantine_differs(
        tmp_path):
    config = _config(tmp_path)
    state = agentpoll._state_for(config)
    command_id = "cmd-p0a-absorb-mismatch"
    stale = {
        "ok": True, "status": "done", "command_id": command_id,
        "marker": "quarantined-old",
    }
    actual = {
        "ok": True, "status": "done", "command_id": command_id,
        "marker": "unsaved-new",
    }
    state.mark_result(command_id, stale)
    assert state.mark_quarantined(command_id, "old", result=stale) is not None
    state.stage_unsaved(command_id, "publish", actual)

    state.claim_or_inspect(command_id, "publish")

    unsaved = _unsaved_path(tmp_path, command_id)
    assert unsaved.is_file()
    assert json.loads(unsaved.read_text(encoding="utf-8"))["result"]["marker"] == "unsaved-new"

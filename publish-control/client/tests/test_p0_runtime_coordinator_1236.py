"""P0-C regressions: every runtime acceptor must share one quiesce contract."""

from __future__ import annotations

import contextlib
import json
import logging
import sys
import threading
import time
import types
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from winport import main as winport_main  # noqa: E402
from winport import remote_agent, remote_channel, updater  # noqa: E402
from winport.paths import Layout  # noqa: E402


def _layout(tmp_path):
    return Layout(
        program=tmp_path / "program",
        data=tmp_path / "data",
        system=tmp_path / "system",
    ).ensure()


def _logger():
    logger = logging.getLogger("test-p0-runtime")
    logger.setLevel(logging.CRITICAL)
    logger.propagate = False
    return logger


@pytest.fixture(autouse=True)
def _reset_remote_agent_runtime():
    remote_agent.reset_runtime_state()
    yield
    remote_agent.reset_runtime_state()


class _Cfg:
    control_url = "http://127.0.0.1:1"
    customer_id = "customer-p0c"
    device_id = ""
    token = "token-p0c"


class _LoopExit(BaseException):
    pass


@contextlib.contextmanager
def _remote_operation(monkeypatch):
    active = threading.Event()
    release = threading.Event()
    done = threading.Event()
    polls = []

    def transport(url, *_args, **_kwargs):
        if url.endswith("remote-poll"):
            polls.append(url)
            return {"op": {"id": "op-p0c", "op": "write", "body": {}}}
        raise _LoopExit()

    def operation(*_args, **_kwargs):
        active.set()
        assert release.wait(5.0)
        return {"ok": True}

    def run():
        try:
            remote_agent._loop(_Cfg(), None)
        except _LoopExit:
            pass
        finally:
            done.set()

    monkeypatch.setattr(remote_agent, "_post", transport)
    monkeypatch.setattr(remote_agent, "execute", operation)
    thread = threading.Thread(target=run, name="test-remote-agent-p0c", daemon=True)
    thread.start()
    try:
        assert active.wait(5.0), "remote operation did not start"
        yield {"active": active, "release": release, "done": done,
               "polls": polls, "thread": thread}
    finally:
        release.set()
        thread.join(5.0)
        assert not thread.is_alive(), "remote agent loop did not exit"


class _FakePoller:
    def __init__(self, *, busy=False, alive=True):
        self.busy = busy
        self.alive = alive
        self.draining = False
        self.drain_calls = 0
        self.cancel_calls = 0
        self.stop_calls = 0

    def is_busy(self):
        return self.busy

    def begin_drain(self, wait=False, timeout=30.0):
        self.drain_calls += 1
        self.draining = True
        return not self.busy

    def cancel_drain(self):
        self.cancel_calls += 1
        self.draining = False

    def stop(self, wait=True, timeout=30.0):
        self.stop_calls += 1
        if self.busy:
            return False
        self.alive = False
        return True

    def is_alive(self):
        return self.alive


def _runtime(slot, *, service=None, channel=None):
    return updater.RuntimeCoordinator(
        poller_slot=slot,
        control_service_getter=lambda: service,
        remote_channel_getter=lambda: channel,
        remote_agent=remote_agent,
        restart_lock=winport_main._AGENTPOLL_RESTART_LOCK,
    )


def _write_valid_control(layout):
    (Path(layout.data) / "control.json").write_text(json.dumps({
        "control_url": "https://control.example.test",
        "customer_id": "customer-p0c",
        "customer_token": "customer-token",
        "device_id": "device-p0c",
        "device_token": "device-token",
        "binding_epoch": 1,
    }), encoding="utf-8")


def test_remote_operation_blocks_verdict_drain_and_stop(tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    runtime = _runtime({"poller": None, "lifecycle": "stopped"})

    with _remote_operation(monkeypatch):
        observed = {
            "remote_operation_active": remote_agent.is_busy(),
            "idle": updater.idle_verdict(layout, runtime=runtime)["idle"],
            "drain": updater._drain_agentpoll(layout, runtime=runtime),
            "stop_and_drain": updater._stop_and_drain_agentpoll(
                layout, runtime=runtime),
        }

        assert observed == {
            "remote_operation_active": True,
            "idle": False,
            "drain": False,
            "stop_and_drain": False,
        }
        assert runtime.is_busy() is True
        assert runtime.is_frozen is True
        assert remote_agent.lifecycle_state() == "draining"

    updater._resume_agentpoll(layout, runtime=runtime)
    assert remote_agent.is_busy() is False
    assert remote_agent.lifecycle_state() == "stopped"
    assert runtime.starts_allowed() is True


def test_remote_result_post_failure_does_not_kill_poll_loop(monkeypatch):
    second_poll = threading.Event()
    counts = {"poll": 0}
    lock = threading.Lock()

    def transport(url, *_args, **_kwargs):
        if url.endswith("remote-poll"):
            with lock:
                counts["poll"] += 1
                number = counts["poll"]
            if number == 1:
                return {"op": {"id": "op-post-fail", "op": "ping", "body": {}}}
            second_poll.set()
            return {"op": None}
        raise RuntimeError("result endpoint temporarily unavailable")

    monkeypatch.setattr(remote_agent, "_post", transport)
    monkeypatch.setattr(remote_agent, "execute",
                        lambda *_a, **_k: {"ok": True})

    thread = remote_agent.start_remote_agent(_Cfg())
    assert thread is not None
    try:
        assert second_poll.wait(5.0), "loop died after result-post failure"
        assert counts["poll"] >= 2
        assert remote_agent.lifecycle_state() == "running"
        assert remote_agent.stop(wait=True, timeout=3.0) is True
        thread.join(2.0)
        assert not thread.is_alive()
        assert remote_agent.lifecycle_state() == "stopped"
    finally:
        if thread is not None and thread.is_alive():
            remote_agent.stop(wait=True, timeout=2.0)


def test_lifecycle_states_and_transitional_none_are_not_stopped(tmp_path):
    layout = _layout(tmp_path)
    disabled = _runtime({"poller": None, "lifecycle": "disabled"})
    assert disabled.current_lifecycle() == "disabled"
    assert updater.idle_verdict(layout, runtime=disabled)["idle"] is True

    transitional = _runtime({"poller": None, "lifecycle": "starting"})
    assert updater._runtime_pollers(transitional) is updater._PENDING
    assert transitional.current_lifecycle() == "starting"
    assert updater.idle_verdict(layout, runtime=transitional)["idle"] is False
    assert updater._agentpoll_busy(layout, runtime=transitional) is True
    assert updater._drain_agentpoll(layout, runtime=transitional) is False
    assert updater._stop_and_drain_agentpoll(
        layout, runtime=transitional) is False
    assert updater._runtime_pollers(transitional) is updater._PENDING

    remote_agent.reset_runtime_state()
    stopped = _runtime({"poller": None, "lifecycle": "stopped"})
    assert stopped.current_lifecycle() == "stopped"
    assert updater.idle_verdict(layout, runtime=stopped)["idle"] is True

    assert remote_agent.lifecycle_state() == "disabled"
    assert updater._remote_agent_busy(layout, stopped) is False
    assert remote_agent._STATE.claim_start() is True
    assert remote_agent.lifecycle_state() == "starting"
    assert remote_agent.is_busy() is True
    assert updater._remote_agent_busy(layout, stopped) is True
    assert updater._drain_remote_agent(layout, stopped) is False
    assert updater._stop_remote_agent(layout, stopped) is False
    remote_agent._STATE.abort_start()
    assert remote_agent.lifecycle_state() == "disabled"

    assert remote_agent._STATE.claim_start() is True
    remote_agent._STATE.enter_loop()
    assert remote_agent.lifecycle_state() == "running"
    running = _runtime({"poller": None, "lifecycle": "stopped"})
    assert running.current_lifecycle() == "running"
    assert updater._drain_remote_agent(layout, running) is True
    assert remote_agent.lifecycle_state() == "draining"
    remote_agent.cancel_drain()
    assert remote_agent.lifecycle_state() == "running"
    remote_agent._STATE.exit_loop()
    assert remote_agent.lifecycle_state() == "stopped"


def test_shared_restart_lock_freezes_restart_recheck_and_remote_start(
        tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    logger = _logger()
    old_poller = _FakePoller()
    slot = {"poller": old_poller, "lifecycle": "running"}
    runtime = _runtime(slot)

    assert runtime.restart_lock is winport_main._AGENTPOLL_RESTART_LOCK
    runtime.begin_update("update")
    assert runtime.is_frozen is True
    assert runtime.starts_allowed() is False
    assert runtime.current_lifecycle() == "draining"

    started = []
    restart = winport_main._restart_agentpoll(
        layout, logger, slot,
        start_poller=lambda *_a, **_k: started.append("start"),
        runtime=runtime,
    )
    assert restart["ok"] is False
    assert started == []
    assert slot["poller"] is old_poller
    assert slot["lifecycle"] == "running"

    _write_valid_control(layout)
    recheck_slot = {"poller": None, "lifecycle": "disabled"}
    monkeypatch.setattr(
        winport_main, "_start_agentpoll",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("frozen recheck started a poller")),
    )
    assert winport_main._control_recheck_once(
        layout, logger, recheck_slot, runtime=runtime) == "frozen"
    assert remote_agent.start_remote_agent(_Cfg(), runtime=runtime) is None
    assert remote_agent._THREAD is None

    acquired = threading.Event()

    def add_freeze():
        runtime.freeze_starts("concurrent-probe")
        acquired.set()

    contender = threading.Thread(target=add_freeze, daemon=True)
    with winport_main._AGENTPOLL_RESTART_LOCK:
        contender.start()
        assert acquired.wait(0.1) is False
    assert acquired.wait(2.0) is True
    contender.join(2.0)
    runtime.unfreeze_starts("concurrent-probe")
    runtime.end_update("update")
    assert runtime.starts_allowed() is True
    assert runtime.is_frozen is False
    assert remote_agent.is_start_frozen() is False

    stop_event = threading.Event()
    stop_event.set()
    monkeypatch.setattr(winport_main, "_start_agentpoll",
                        lambda *_a, **_k: None)
    assert winport_main._control_recheck_once(
        layout, logger, recheck_slot, stop_event=stop_event,
        runtime=runtime) == "stopped"

    transitional_slot = {"poller": None, "lifecycle": "starting"}
    assert winport_main._control_recheck_once(
        layout, logger, transitional_slot, runtime=runtime) == "starting"

    new_poller = _FakePoller()
    monkeypatch.setattr(winport_main, "_start_agentpoll",
                        lambda *_a, **_k: new_poller)
    fresh_slot = {"poller": None, "lifecycle": "disabled"}
    assert winport_main._control_recheck_once(
        layout, logger, fresh_slot, runtime=runtime) == "started"
    assert fresh_slot["poller"] is new_poller
    assert fresh_slot["lifecycle"] == "running"


def test_panel_restart_keeps_busy_poller_and_recovers_start_failure(
        tmp_path):
    layout = _layout(tmp_path)
    logger = _logger()
    busy = _FakePoller(busy=True)
    slot = {"poller": busy, "lifecycle": "running"}
    result = winport_main._restart_agentpoll(
        layout, logger, slot, start_poller=lambda *_a, **_k: _FakePoller(),
    )
    assert result["ok"] is False
    assert slot["poller"] is busy
    assert slot["lifecycle"] == "running"
    assert busy.cancel_calls == 1

    idle = _FakePoller()
    slot = {"poller": idle, "lifecycle": "running"}

    def broken_start(*_args, **_kwargs):
        raise RuntimeError("config reload exploded")

    result = winport_main._restart_agentpoll(
        layout, logger, slot, start_poller=broken_start)
    assert result["ok"] is False
    assert "config reload exploded" in result["reason"]
    assert idle.stop_calls == 1
    assert slot["poller"] is None
    assert slot["lifecycle"] == "stopped"


def test_real_control_service_and_remote_channel_drain(tmp_path):
    layout = _layout(tmp_path)
    logger = _logger()
    service = remote_channel.ControlService(layout, logger)
    assert str(service.lifecycle_state) == "disabled"
    assert service.begin_drain(wait=False) is True
    assert str(service.lifecycle_state) == "draining"
    service.cancel_drain()
    assert str(service.lifecycle_state) == "disabled"

    channel = remote_channel.RemoteChannel(layout)
    channel.service = service
    channel.status = "active"
    runtime = _runtime(
        {"poller": None, "lifecycle": "stopped"},
        service=service, channel=channel,
    )
    service.start()
    try:
        assert str(service.lifecycle_state) == "running"
        assert service.busy.acquire(blocking=False)
        try:
            assert service.is_busy() is True
            assert updater.idle_verdict(
                layout, runtime=runtime)["idle"] is False
            assert updater._drain_control_services(
                layout, runtime=runtime) is False
            assert str(service.lifecycle_state) == "draining"
            with pytest.raises(PermissionError):
                service.dispatch("info", {})
        finally:
            service.busy.release()

        assert updater._drain_control_services(layout, runtime=runtime) is True
        assert str(channel.lifecycle_state) == "draining"
        assert updater.idle_verdict(layout, runtime=runtime)["idle"] is True
        with pytest.raises(PermissionError):
            service.dispatch("info", {})

        updater._resume_control_services(layout, runtime=runtime)
        assert str(service.lifecycle_state) == "running"
        assert str(channel.lifecycle_state) == "running"
        info = service.dispatch("info", {})
        assert info["pid"] and info["version"]
    finally:
        channel.stop()


@pytest.mark.parametrize("initial_status", ["disabled", "unprovisioned", "unsupported"])
def test_cancel_drain_without_prior_drain_preserves_channel_state(
        tmp_path, initial_status):
    layout = _layout(tmp_path)
    channel = remote_channel.RemoteChannel(layout)
    channel.status = initial_status
    assert str(channel.lifecycle_state) == "disabled"

    channel.cancel_drain()
    assert channel.status == initial_status
    assert str(channel.lifecycle_state) == "disabled"

    channel.cancel_drain()
    assert channel.status == initial_status
    assert str(channel.lifecycle_state) == "disabled"


def test_runtime_recovery_without_drain_preserves_disabled_channel_state(
        tmp_path):
    layout = _layout(tmp_path)
    channel = remote_channel.RemoteChannel(layout)
    channel.status = "unsupported"
    runtime = _runtime(
        {"poller": None, "lifecycle": "disabled"}, channel=channel)

    assert updater.idle_verdict(layout, runtime=runtime)["idle"] is True
    runtime.begin_update("update")
    runtime.recover_after_update(layout)
    assert channel.status == "unsupported"
    assert str(channel.lifecycle_state) == "disabled"
    assert updater.idle_verdict(layout, runtime=runtime)["idle"] is True

    runtime.recover_after_update(layout)
    assert channel.status == "unsupported"
    assert str(channel.lifecycle_state) == "disabled"
    assert updater.idle_verdict(layout, runtime=runtime)["idle"] is True


def test_channel_cancel_drain_restores_once_and_repeated_cancel_is_noop(
        tmp_path):
    layout = _layout(tmp_path)
    channel = remote_channel.RemoteChannel(layout)
    channel.status = "unsupported"
    assert channel.begin_drain(wait=False) is True
    assert str(channel.lifecycle_state) == "draining"

    channel.cancel_drain()
    assert channel.status == "unsupported"
    assert str(channel.lifecycle_state) == "disabled"

    channel.cancel_drain()
    assert channel.status == "unsupported"
    assert str(channel.lifecycle_state) == "disabled"


def test_run_update_and_drain_failure_restore_runtime_freeze(
        tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    runtime = _runtime({"poller": None, "lifecycle": "stopped"})
    config = {"enabled": True, "manifest_url": "https://control.example.test/m.json"}

    with _remote_operation(monkeypatch):
        deferred = updater.run_update(
            layout,
            manifest_url=config["manifest_url"],
            health_url="http://127.0.0.1:9/healthz",
            config=config,
            runtime=runtime,
        )
        assert deferred["status"] == "deferred"
        assert runtime.is_frozen is False
        assert remote_agent.is_start_frozen() is False
        assert runtime.starts_allowed() is True

        assert updater._drain_agentpoll(layout, runtime=runtime) is False
        assert runtime.is_frozen is True
        assert remote_agent.is_start_frozen() is True
        assert remote_agent.lifecycle_state() == "draining"
        updater._resume_agentpoll(layout, runtime=runtime)
        assert runtime.is_frozen is False
        assert remote_agent.is_start_frozen() is False
        assert remote_agent.lifecycle_state() == "running"


def _update_recovery_config(monkeypatch, *, spawn=None):
    monkeypatch.setattr(updater, "fetch_manifest", lambda *_a, **_k: {})
    monkeypatch.setattr(
        updater, "validate_manifest",
        lambda *_a, **_k: {
            "ok": True,
            "version": "9.9.9",
            "manifest": {
                "patch_zip_url": "https://control.example.test/patch.zip",
                "patch_zip_sha256": "0" * 64,
            },
            "files": [],
            "removed": [],
        },
    )
    monkeypatch.setattr(
        updater, "_download_zip",
        lambda _url, destination, **_kwargs: destination,
    )
    monkeypatch.setattr(updater, "stage_patch", lambda *_a, **_k: [])
    if spawn is not None:
        monkeypatch.setattr(updater, "spawn_supervisor", spawn)
    return dict(
        updater.DEFAULT_CONFIG,
        manifest_url="https://control.example.test/manifest.json",
    )


def _start_recoverable_remote_agent(monkeypatch, runtime):
    cfg = _Cfg()
    first_poll = threading.Event()
    followup_poll = threading.Event()
    result_posted = threading.Event()
    seen = {"polls": 0, "results": []}
    lock = threading.Lock()

    def transport(url, _token, payload, timeout=30):
        if url.endswith("remote-poll"):
            with lock:
                seen["polls"] += 1
                poll_number = seen["polls"]
            if poll_number == 1:
                first_poll.set()
                return {"op": None}
            if poll_number == 2:
                followup_poll.set()
                return {"op": {"id": "op-after-recovery", "op": "ping", "body": {}}}
            return {"op": None}
        if url.endswith("remote-result"):
            with lock:
                seen["results"].append(payload)
            result_posted.set()
            return {"ok": True}
        raise AssertionError("unexpected remote operation URL: %s" % url)

    monkeypatch.setattr(remote_agent, "_post", transport)
    thread = remote_agent.start_remote_agent(cfg, runtime=runtime)
    assert thread is not None
    assert first_poll.wait(5.0)
    deadline = time.monotonic() + 2.0
    while remote_agent.is_busy() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert remote_agent.is_busy() is False
    return cfg, thread, seen, followup_poll, result_posted


def test_run_update_supervisor_failure_restarts_remote_agent_and_accepts_work(
        tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    runtime = _runtime({"poller": None, "lifecycle": "disabled"})
    cfg, old_thread, seen, followup_poll, result_posted = (
        _start_recoverable_remote_agent(monkeypatch, runtime))

    def failed_spawn(*_args, **_kwargs):
        old_thread.join(2.0)
        assert not old_thread.is_alive()
        raise OSError("injected supervisor creation failure")

    config = _update_recovery_config(monkeypatch, spawn=failed_spawn)
    try:
        result = updater.run_update(
            layout,
            manifest_url=config["manifest_url"],
            current_version="1.0.0",
            health_url="http://127.0.0.1:9/healthz",
            config=config,
            runtime=runtime,
        )

        assert result["status"] == "failed"
        assert "injected supervisor creation failure" in result["reason"]
        assert runtime.is_frozen is False
        assert runtime.starts_allowed() is True
        assert remote_agent.is_alive() is True
        assert remote_agent.lifecycle_state() == "running"
        assert remote_agent._THREAD is not old_thread
        assert remote_agent._STATE._start_config is cfg
        assert followup_poll.wait(5.0)
        assert result_posted.wait(5.0)
        assert any(item.get("id") == "op-after-recovery" for item in seen["results"])
    finally:
        remote_agent.stop(wait=True, timeout=3.0)


def test_run_update_supervisor_ready_failure_restarts_remote_agent(
        tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    runtime = _runtime({"poller": None, "lifecycle": "disabled"})
    _cfg, old_thread, seen, followup_poll, result_posted = (
        _start_recoverable_remote_agent(monkeypatch, runtime))

    class ExitedSupervisor:
        pid = 4242
        returncode = 17

        def poll(self):
            old_thread.join(2.0)
            assert not old_thread.is_alive()
            return self.returncode

    config = _update_recovery_config(
        monkeypatch, spawn=lambda *_a, **_k: ExitedSupervisor())
    try:
        result = updater.run_update(
            layout,
            manifest_url=config["manifest_url"],
            current_version="1.0.0",
            health_url="http://127.0.0.1:9/healthz",
            config=config,
            runtime=runtime,
        )

        assert result["status"] == "failed"
        assert "exited before ready" in result["reason"]
        assert runtime.is_frozen is False
        assert remote_agent.is_alive() is True
        assert remote_agent.lifecycle_state() == "running"
        assert remote_agent._THREAD is not old_thread
        assert followup_poll.wait(5.0)
        assert result_posted.wait(5.0)
        assert any(item.get("id") == "op-after-recovery" for item in seen["results"])
    finally:
        remote_agent.stop(wait=True, timeout=3.0)


def test_run_update_deferred_after_drain_restarts_runtime_acceptors(
        tmp_path, monkeypatch):
    layout = _layout(tmp_path)

    class BusyAfterDrainService:
        def __init__(self):
            self.drained_thread = None
            self.calls = 0
            self.cancel_calls = 0

        def is_busy(self):
            self.calls += 1
            if self.calls == 1:
                return False
            self.drained_thread.join(2.0)
            assert not self.drained_thread.is_alive()
            return True

        def cancel_drain(self):
            self.cancel_calls += 1

    service = BusyAfterDrainService()
    runtime = updater.RuntimeCoordinator(
        poller_slot={"poller": None, "lifecycle": "disabled"},
        control_service_getter=lambda: service,
        remote_channel_getter=lambda: None,
        remote_agent=remote_agent,
        restart_lock=winport_main._AGENTPOLL_RESTART_LOCK,
    )
    _cfg, old_thread, seen, followup_poll, result_posted = (
        _start_recoverable_remote_agent(monkeypatch, runtime))
    service.drained_thread = old_thread
    config = _update_recovery_config(monkeypatch)
    try:
        result = updater.run_update(
            layout,
            manifest_url=config["manifest_url"],
            current_version="1.0.0",
            health_url="http://127.0.0.1:9/healthz",
            config=config,
            runtime=runtime,
        )

        assert result["status"] == "deferred"
        assert "remote control service is busy" in result["reason"]
        assert runtime.is_frozen is False
        assert runtime.starts_allowed() is True
        assert remote_agent.is_alive() is True
        assert remote_agent.lifecycle_state() == "running"
        assert remote_agent._THREAD is not old_thread
        assert service.cancel_calls >= 1
        assert followup_poll.wait(5.0)
        assert result_posted.wait(5.0)
        assert any(item.get("id") == "op-after-recovery" for item in seen["results"])
    finally:
        remote_agent.stop(wait=True, timeout=3.0)


def test_main_registers_runtime_and_defers_quit_during_remote_operation(
        tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    logger = _logger()
    captured = {}

    class FakeGuard:
        instance = None

        def __init__(self, layout, logger=None):
            self.released = False
            self.__class__.instance = self

        def already_running(self):
            return False

        def start_or_focus(self):
            return {"started": True, "focused": False, "reason": "test"}

        def release(self):
            self.released = True

    class FakePoller:
        def __init__(self):
            self.stops = 0

        def stop(self, wait=True, timeout=30.0):
            self.stops += 1
            return True

    class FakeRemoteChannel:
        def __init__(self, layout):
            self.layout = layout
            self.lifecycle = threading.RLock()
            self.service = None
            self.status = "disabled"
            self.started = 0
            self.stopped = 0

        @property
        def lifecycle_state(self):
            return self.status

        def is_busy(self):
            return False

        def start(self):
            self.started += 1
            return True

        def stop(self):
            self.stopped += 1

    class FakeUpdateLoop:
        instances = []

        def __init__(self, *args, **kwargs):
            self.runtime = kwargs.get("runtime")
            self.started = 0
            self.stopped = 0
            self.__class__.instances.append(self)

        def start(self):
            self.started += 1

        def stop(self):
            self.stopped += 1

    class FakeIntegrityWatcher:
        def __init__(self, *args, **kwargs):
            self.stopped = 0

        def start(self):
            return None

        def stop(self):
            self.stopped += 1

    class FakeTray:
        def __init__(self, *args, **kwargs):
            self.on_quit = kwargs.get("on_quit")
            self.stopped = 0
            captured["tray"] = self

        def start(self):
            return None

        def stop(self):
            self.stopped += 1

        def notify(self, *_args, **_kwargs):
            return None

    def invoke_quit():
        try:
            captured["tray"].on_quit()
        except SystemExit:
            pass

    class FakeDaemon:
        def __init__(self, *args, **kwargs):
            self.channel_rows = []
            self.notify = None

        def run_round(self):
            return {}

        def run_forever(self, *, max_rounds=None, stop_event=None):
            click = threading.Thread(target=invoke_quit, daemon=True)
            click.start()
            click.join(5.0)
            assert not click.is_alive()
            assert stop_event is not None
            captured["first_quit_deferred"] = not stop_event.is_set()

            active["release"].set()
            assert active["done"].wait(5.0)

            click = threading.Thread(target=invoke_quit, daemon=True)
            click.start()
            click.join(5.0)
            assert not click.is_alive()
            assert stop_event.wait(2.0)
            return 0

    fake_poller = FakePoller()

    def fake_start(layout_arg, logger_arg, *, start_remote=True, runtime=None):
        captured["start_runtime"] = runtime
        captured["start_remote"] = start_remote
        return fake_poller

    monkeypatch.setattr(winport_main, "InstanceGuard", FakeGuard)
    monkeypatch.setattr(winport_main, "_integrity_gate",
                        lambda *_a, **_k: {"ok": True})
    monkeypatch.setattr(winport_main, "load_settings",
                        lambda *_a, **_k: {})
    monkeypatch.setattr(winport_main, "marker_identity", lambda: {
        "pid": 101, "agent_pid": 102, "pid_chain": [101, 102],
    })
    monkeypatch.setattr(winport_main, "_start_agentpoll", fake_start)
    monkeypatch.setattr(winport_main.signal, "signal", lambda *_a, **_k: None)
    monkeypatch.setattr("winport.updater.recover_interrupted",
                        lambda *_a, **_k: {"recovered": False})
    monkeypatch.setattr("winport.updater.UpdateLoop", FakeUpdateLoop)
    monkeypatch.setattr("winport.daemon.Daemon", FakeDaemon)
    monkeypatch.setattr("winport.daemon._default_downlink",
                        lambda *_a, **_k: None)
    monkeypatch.setattr("winport.platforms.load_registry",
                        lambda *_a, **_k: ([], []))
    monkeypatch.setattr("winport.platforms.panel_binding",
                        lambda *_a, **_k: {"host": "127.0.0.1", "port": 9223})
    monkeypatch.setattr("winport.panel.serve_in_thread",
                        lambda *_a, **_k: {"url": "http://127.0.0.1:9223"})
    monkeypatch.setattr("winport.jsonio.read_json",
                        lambda *_a, **_k: None)
    monkeypatch.setattr("winport.tray.TrayApp", FakeTray)
    monkeypatch.setattr("winport.integrity_guard.IntegrityWatcher",
                        FakeIntegrityWatcher)
    monkeypatch.setattr("winport.integrity_guard.interval_from_settings",
                        lambda *_a, **_k: 60)
    monkeypatch.setattr("winport.remote_channel.RemoteChannel",
                        FakeRemoteChannel)
    monkeypatch.setattr("winport.approval_service.ensure_running",
                        lambda *_a, **_k: {"reason": "already_running"})

    with _remote_operation(monkeypatch) as active:
        result = winport_main._run_agent(
            layout, logger, types.SimpleNamespace(once=False),
        )

    assert result == 0
    assert captured["first_quit_deferred"] is True
    assert captured["start_remote"] is True
    runtime = captured["start_runtime"]
    assert runtime is not None
    assert runtime.remote_agent is remote_agent
    assert runtime.restart_lock is winport_main._AGENTPOLL_RESTART_LOCK
    assert FakeUpdateLoop.instances[-1].runtime is runtime
    assert FakeUpdateLoop.instances[-1].stopped == 1
    assert fake_poller.stops >= 1
    assert FakeGuard.instance.released is True
    assert remote_agent.is_busy() is False
    assert remote_agent.lifecycle_state() in ("stopped", "disabled")


def test_run_update_positive_handoff_with_real_registered_objects(
        tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    logger = _logger()
    poller = _FakePoller()
    service = remote_channel.ControlService(layout, logger)
    channel = remote_channel.RemoteChannel(layout)
    channel.service = service
    channel.status = "disabled"
    slot = {"poller": poller, "lifecycle": "running"}
    runtime = _runtime(slot, service=service, channel=channel)

    def transport(url, *_args, **_kwargs):
        if url.endswith("remote-poll"):
            return {"op": None}
        raise AssertionError("unexpected remote result post: %s" % url)

    monkeypatch.setattr(remote_agent, "_post", transport)
    remote_thread = remote_agent.start_remote_agent(_Cfg(), runtime=runtime)
    assert remote_thread is not None
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if (remote_agent.lifecycle_state() == "running"
                and not remote_agent.is_busy()):
            break
        time.sleep(0.01)
    assert remote_agent.lifecycle_state() == "running"
    assert remote_agent.is_busy() is False

    calls = {"shutdown": 0, "spawned": 0}

    class ReadySupervisor:
        pid = 4242
        returncode = None

        def poll(self):
            return None

    def fake_spawn(_layout, job):
        calls["spawned"] += 1
        updater.write_json(job["ready_path"], {"ready": True, "pid": 4242})
        return ReadySupervisor()

    def fake_shutdown():
        calls["shutdown"] += 1
        return True

    config = dict(
        updater.DEFAULT_CONFIG,
        manifest_url="https://control.example.test/manifest.json",
    )
    monkeypatch.setattr(updater, "fetch_manifest", lambda *_a, **_k: {"version": "9.9.9"})
    monkeypatch.setattr(
        updater, "validate_manifest",
        lambda *_a, **_k: {
            "ok": True,
            "version": "9.9.9",
            "manifest": {
                "patch_zip_url": "https://control.example.test/patch.zip",
                "patch_zip_sha256": "0" * 64,
            },
            "files": [],
            "removed": [],
        },
    )
    monkeypatch.setattr(
        updater, "_download_zip",
        lambda _url, destination, **_kwargs: destination,
    )
    monkeypatch.setattr(updater, "stage_patch", lambda *_a, **_k: [])
    monkeypatch.setattr(updater, "spawn_supervisor", fake_spawn)

    try:
        result = updater.run_update(
            layout,
            manifest_url=config["manifest_url"],
            current_version="1.0.0",
            health_url="http://127.0.0.1:9/healthz",
            shutdown=fake_shutdown,
            config=config,
            runtime=runtime,
        )

        assert result == {
            "status": "restarting", "version": "9.9.9",
            "supervisor_pid": 4242,
        }
        assert calls == {"shutdown": 1, "spawned": 1}
        assert poller.drain_calls >= 1
        assert poller.stop_calls == 1
        assert remote_agent.lifecycle_state() == "stopped"
        assert remote_agent.is_busy() is False
        assert not remote_thread.is_alive()
        assert str(service.lifecycle_state) == "draining"
        assert str(channel.lifecycle_state) == "draining"
        assert runtime.is_frozen is True
        assert runtime.starts_allowed() is False
    finally:
        channel.cancel_drain()
        service.cancel_drain()
        runtime.unfreeze_starts("drain")
        runtime.unfreeze_starts("stop")
        runtime.end_update("update")
        if remote_thread.is_alive():
            remote_agent.stop(wait=True, timeout=2.0)
    assert runtime.is_frozen is False
    assert runtime.starts_allowed() is True

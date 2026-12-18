"""Deterministic regressions for client-side fourth/fifth-round fixes.

No test here touches the network, a real browser, or the developer profile:
subprocess, Playwright, and polling I/O are replaced with small in-process
stubs backed by ``tmp_path``.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from winport import (  # noqa: E402
    agentpoll,
    cli,
    collect_douyin,
    collect_xingtu,
    panel,
    updater,
)
from winport.errors import ConfigError  # noqa: E402
from winport.paths import Layout  # noqa: E402


class _WindowsOS:
    """Expose POSIX os helpers while making panel see ``os.name == 'nt'``."""

    name = "nt"

    def __getattr__(self, name):
        return getattr(os, name)


def _fake_icacls_runner(monkeypatch, target, aces):
    output = "\n".join([str(target), *aces]) + "\n"
    calls = []

    def fake_run(argv, **_kwargs):
        argv = [str(arg) for arg in argv]
        calls.append(argv)
        if "/save" in argv:
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if argv[:2] == ["icacls", str(target)] and len(argv) == 2:
            return SimpleNamespace(returncode=0, stdout=output, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


@pytest.mark.parametrize(
    "bad_ace",
    [r"OTHERDOMAIN\alice:(R)", "Everyone:(R)"],
    ids=["cross-domain-short-name", "everyone"],
)
def test_panel_acl_rejects_non_whitelisted_principal(
        tmp_path, monkeypatch, bad_ace):
    sid = "S-1-5-21-1000-2000-3000-1001"
    target = tmp_path / "panel.token"
    target.write_text("secret", encoding="utf-8")
    calls = _fake_icacls_runner(
        monkeypatch,
        target,
        [f"*{sid}:(F)", "*S-1-5-18:(F)", bad_ace],
    )
    monkeypatch.setattr(panel, "os", _WindowsOS())
    monkeypatch.setattr(panel, "_current_user_sid", lambda: sid)

    with pytest.raises(OSError, match="non-whitelisted principal"):
        panel._harden_private_path(target)

    # fail-closed: the bad principal must make hardening fail (no silent pass)
    assert calls


def test_panel_acl_accepts_only_current_sid_and_system(tmp_path, monkeypatch):
    sid = "S-1-5-21-1000-2000-3000-1001"
    target = tmp_path / "panel.token"
    target.write_text("secret", encoding="utf-8")
    calls = _fake_icacls_runner(
        monkeypatch,
        target,
        [f"*{sid}:(F)", "*S-1-5-18:(F)"],
    )
    monkeypatch.setattr(panel, "os", _WindowsOS())
    monkeypatch.setattr(panel, "_current_user_sid", lambda: sid)

    panel._harden_private_path(target)

    assert calls
    assert not any(any("remove" in arg for arg in argv) for argv in calls)


def _registry_layout(tmp_path):
    layout = Layout(
        program=tmp_path / "program",
        data=tmp_path / "data",
        system=tmp_path / "system",
    ).ensure()
    (layout.config / "environments.json").write_text(json.dumps({
        "environments": [{
            "env_id": "env-A",
            "label": "A",
            "profile": "env_A",
            "debug_port": 9224,
            "platforms": ["douyin", "xingtu"],
            "enabled": True,
        }],
    }), encoding="utf-8")
    return layout


def _install_fake_playwright(monkeypatch):
    reached = []

    class FakeChromium:
        def connect_over_cdp(self, url):
            reached.append(url)
            raise ConfigError("fake-cdp-reached")

    class FakePlaywright:
        chromium = FakeChromium()

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    sync_api = types.ModuleType("playwright.sync_api")
    sync_api.sync_playwright = lambda: FakePlaywright()
    package = types.ModuleType("playwright")
    package.sync_api = sync_api
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    return reached


def test_collect_port_resolves_to_registry_env_and_shares_lock(
        tmp_path, monkeypatch):
    layout = _registry_layout(tmp_path)
    assert cli.resolve_env_id(layout, port=9224) == "env-A"
    reached = _install_fake_playwright(monkeypatch)

    held = cli.acquire_env_lock(layout, "env-A")
    assert held is not None
    try:
        started = time.monotonic()
        with pytest.raises(ConfigError):
            collect_douyin.collect_via_cdp(layout, port=9224)
        assert time.monotonic() - started < 2.0
        assert reached == []

        with pytest.raises(ConfigError):
            collect_xingtu.collect_via_cdp(layout, port=9224)
    finally:
        held.release()

    with pytest.raises(ConfigError):
        collect_douyin.collect_via_cdp(layout, port=9224)
    assert reached == ["http://127.0.0.1:9224"]


def test_resume_agentpoll_starts_dead_thread(tmp_path, monkeypatch):
    layout = Layout(
        program=tmp_path / "program",
        data=tmp_path / "data",
        system=tmp_path / "system",
    ).ensure()
    config = agentpoll.AgentConfig(
        customer_id="customer-r5",
        token="test-token",
        control_url="http://127.0.0.1:8899",
        data_root=str(layout.data),
        single_root=True,
        state_file=layout.run / "agentpoll-state.json",
        status_file=layout.run / "agentpoll-status.json",
    )
    poller = agentpoll.AgentPoller(
        config, logger=logging.getLogger("test-r5-updater"))
    dead = threading.Thread(target=lambda: None, name="dead-agentpoll")
    dead.start()
    dead.join()
    poller.thread = dead
    poller.stop_event.set()
    poller._draining = True

    def fake_run(self):
        self.stop_event.wait(timeout=10)

    monkeypatch.setattr(agentpoll.AgentPoller, "run", fake_run)
    monkeypatch.setattr(
        updater, "_agentpoll_instances", lambda _layout: (agentpoll, [poller]))
    starts = []
    real_start = poller.start

    def spy_start():
        starts.append(True)
        return real_start()

    monkeypatch.setattr(poller, "start", spy_start)
    try:
        updater._resume_agentpoll(layout)

        assert starts == [True]
        assert poller.thread is not None
        assert poller.thread is not dead
        assert poller.thread.is_alive()
        assert not poller.stop_event.is_set()
        assert poller._draining is False
    finally:
        poller.stop(wait=True, timeout=2.0)


def test_mark_result_failure_stages_unsaved_and_flush_reposts(
        tmp_path, monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    config = agentpoll.AgentConfig(
        customer_id="customer-r6",
        token="test-token",
        control_url="http://127.0.0.1:8899",
        data_root=str(tmp_path),
        single_root=True,
        state_file=run / "agentpoll-state.json",
        status_file=run / "agentpoll-status.json",
    )
    command_id = "cmd-r6-unsaved"

    def runner(_argv, **_kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({
                "ok": True,
                "status": "done",
                "marker": "preserve-me",
            }),
            stderr="",
        )

    original_mark_result = agentpoll.CommandState.mark_result

    def fail_mark_result(self, _command_id, _result):
        raise RuntimeError("state lock unavailable")

    monkeypatch.setattr(
        agentpoll.CommandState, "mark_result", fail_mark_result)
    result = agentpoll.process_command(
        config,
        {"command_id": command_id, "kind": "status"},
        runner=runner,
    )

    assert result["ok"] is True
    unsaved = run / "agentpoll-unsaved" / f"{command_id}.json"
    assert unsaved.is_file()
    record = json.loads(unsaved.read_text(encoding="utf-8"))
    assert record["command_id"] == command_id
    assert record["kind"] == "status"
    assert record["result"]["result"]["marker"] == "preserve-me"

    monkeypatch.setattr(
        agentpoll.CommandState, "mark_result", original_mark_result)
    posted = []

    def fake_post_result(_config, command, payload):
        posted.append((command, payload))
        return {"ok": True}

    monkeypatch.setattr(agentpoll, "post_result", fake_post_result)
    poller = agentpoll.AgentPoller(config)
    poller._flush_pending()

    assert len(posted) == 1
    command, payload = posted[0]
    assert command == {"command_id": command_id, "kind": "status"}
    assert payload["result"]["marker"] == "preserve-me"
    assert not unsaved.exists()
    state = agentpoll._state_for(config)
    assert state.pending() == []
    entry = state.get(command_id)
    assert entry is not None
    assert entry["posted"] is True
    assert entry["result"]["result"]["marker"] == "preserve-me"

"""P0-C regressions: updater must fail closed when runtime discovery fails."""

from __future__ import annotations

import gc
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from winport import remote_agent, updater
from winport.paths import Layout


@pytest.fixture(autouse=True)
def _reset_remote_agent_runtime():
    remote_agent.reset_runtime_state()
    yield
    remote_agent.reset_runtime_state()


def _layout(tmp_path):
    return Layout(
        program=tmp_path / "program",
        data=tmp_path / "data",
        system=tmp_path / "system",
    ).ensure()


def test_missing_runtime_objects_refuse_handoff(tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    runtime = updater.RuntimeCoordinator(remote_agent=remote_agent)
    monkeypatch.setattr(
        updater, "_agentpoll_instances", lambda _layout: (object(), []))
    monkeypatch.setattr(gc, "get_referrers", lambda _target: [])

    assert updater._drain_agentpoll(layout, runtime=runtime) is False
    assert updater._stop_and_drain_agentpoll(layout, runtime=runtime) is False
    assert updater._agentpoll_busy(layout, runtime=runtime) is True
    assert updater._control_service_busy(layout, runtime=runtime) is True
    verdict = updater.idle_verdict(layout, runtime=runtime)
    assert verdict["idle"] is False
    assert verdict["reason"]


def test_external_updater_process_without_runtime_instances_is_not_busy(
        tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    monkeypatch.setattr(
        updater, "_agentpoll_instances", lambda _layout: (object(), []))
    monkeypatch.setattr(gc, "get_referrers", lambda _target: [])

    assert updater._agentpoll_busy(layout) is False
    assert updater._control_service_busy(layout) is False
    assert updater._remote_agent_busy(layout) is False
    assert updater.idle_verdict(layout) == {"idle": True, "reason": ""}
    assert updater._drain_agentpoll(layout) is True
    assert updater._drain_control_services(layout) is True
    assert updater._stop_and_drain_agentpoll(layout) is True


def test_gc_discovery_error_refuses_handoff(tmp_path, monkeypatch):
    layout = _layout(tmp_path)

    def broken_get_referrers(_target):
        raise RuntimeError("gc discovery unavailable")

    monkeypatch.setattr(gc, "get_referrers", broken_get_referrers)

    assert updater._agentpoll_busy(layout) is True
    assert updater._control_service_busy(layout) is True
    assert updater._drain_agentpoll(layout) is False
    assert updater._stop_and_drain_agentpoll(layout) is False
    verdict = updater.idle_verdict(layout)
    assert verdict["idle"] is False
    assert verdict["reason"]

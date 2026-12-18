"""Regression: OTA health probes must use the tokenless panel base URL.

1.2.235 changed ``serve_in_thread()["url"]`` to a boot URL containing
``?token=...``.  ``main.py`` then built ``health_url`` from that boot URL,
producing ``http://127.0.0.1:9223/?token=.../healthz``.  The panel answered
HTML for ``/``, so the updater probe failed with ``healthz not reachable`` and
every later OTA update rolled back.
"""

from __future__ import annotations

import json
import http.client
import logging
import sys
import urllib.error
import urllib.request
from argparse import Namespace
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from winport import main as winport_main  # noqa: E402
from winport import panel, remote_agent, updater  # noqa: E402
from winport.paths import Layout  # noqa: E402
from winport.version import VERSION  # noqa: E402


BASE_URL = "http://127.0.0.1:9223/"
BOOT_URL = "http://127.0.0.1:9223/?token=boot-token-secret"
INSTANCE_TOKEN = "0123456789abcdef0123456789abcdef"


def _layout(tmp_path):
    return Layout(
        program=tmp_path / "program",
        data=tmp_path / "data",
        system=tmp_path / "system",
    ).ensure()


def test_serve_in_thread_returns_boot_token_url_and_tokenless_base_url(
        tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    instance_token = "0123456789abcdef0123456789abcdef"
    monkeypatch.setattr(panel, "DEFAULT_PANEL_PORT", 0)
    info = panel.serve_in_thread(
        layout, [], host="127.0.0.1", instance_token=instance_token)
    try:
        boot_url = info["url"]
        base_url = info["base_url"]
        tokens = parse_qs(urlsplit(boot_url).query).get("token") or []
        assert tokens and len(tokens[0]) >= 16
        assert "token=" in boot_url
        assert "token=" not in base_url
        assert "?" not in base_url and "#" not in base_url
        assert boot_url.startswith(base_url + "?token=")
        assert base_url == "http://127.0.0.1:%d/" % info["server"].server_address[1]

        health_url = base_url.rstrip("/") + "/healthz"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(health_url, timeout=2) as response:
            payload = json.loads(response.read().decode("utf-8"))
        assert payload == {
            "ok": True,
            "app": "winport",
            "version": VERSION,
            "instance": instance_token,
        }
    finally:
        info["server"].shutdown()
        info["server"].server_close()
        info["thread"].join(5.0)


def test_legacy_malformed_health_url_passes_old_supervisor_probe(
        tmp_path, monkeypatch):
    """1.2.235/1.2.236 supervisors probe ``/?token=<boot>/healthz``.

    The 1.2.237 panel must answer that historical malformed URL with the same
    health JSON so the first OTA off a buggy release can complete.  The normal
    ``/`` boot URL must still exchange its token for a browser session, and
    ``/api/*`` must still require authentication.
    """
    layout = _layout(tmp_path)
    monkeypatch.setattr(panel, "DEFAULT_PANEL_PORT", 0)
    info = panel.serve_in_thread(
        layout, [], host="127.0.0.1", instance_token=INSTANCE_TOKEN)
    try:
        boot_url = info["url"]
        base_url = info["base_url"]
        legacy_health_url = boot_url.rstrip("/") + "/healthz"
        normal_health_url = base_url.rstrip("/") + "/healthz"
        assert boot_url.startswith(base_url + "?token=")
        assert legacy_health_url == boot_url + "/healthz"
        assert "?token=" in legacy_health_url

        expected = {
            "ok": True,
            "app": "winport",
            "version": VERSION,
            "instance": INSTANCE_TOKEN,
        }
        assert updater._local_http_json(legacy_health_url) == expected
        assert updater._local_http_json(normal_health_url) == expected

        parts = urlsplit(legacy_health_url)
        conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=2)
        try:
            conn.request("GET", parts.path + "?" + parts.query)
            response = conn.getresponse()
            body = response.read().decode("utf-8")
            assert response.status == 200
            assert response.getheader("Set-Cookie") is None
            assert json.loads(body) == expected
        finally:
            conn.close()

        # The malformed health probe must not consume the boot token: opening
        # the marker's real boot URL still yields the session-exchange redirect.
        boot_parts = urlsplit(boot_url)
        conn = http.client.HTTPConnection(
            boot_parts.hostname, boot_parts.port, timeout=2)
        try:
            conn.request("GET", boot_parts.path + "?" + boot_parts.query)
            response = conn.getresponse()
            response.read()
            assert response.status == 302
            assert response.getheader("Location") == "/"
            assert (response.getheader("Set-Cookie") or "").startswith(
                "panel_session=")
        finally:
            conn.close()

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with pytest.raises(urllib.error.HTTPError) as denied:
            opener.open(base_url.rstrip("/") + "/api/state", timeout=2)
        assert denied.value.code == 403

        marker = {
            "ready": True,
            "version": VERSION,
            "instance": INSTANCE_TOKEN,
            "pid": 123,
            "agent_pid": 123,
            "pid_chain": [123],
        }
        monkeypatch.setattr(updater, "_read_marker", lambda job: marker)
        monkeypatch.setattr(
            updater, "_pid_belongs", lambda *args, **kwargs: True)
        monkeypatch.setattr(
            updater, "verify_program", lambda program: {"ok": True})

        legacy_job = {
            "health_url": legacy_health_url,
            "program": str(layout.program),
            "data": str(layout.data),
        }
        assert updater.probe_health(legacy_job, 123, VERSION) == (True, "ok")
        normal_job = dict(legacy_job, health_url=normal_health_url)
        assert updater.probe_health(normal_job, 123, VERSION) == (True, "ok")
    finally:
        info["server"].shutdown()
        info["server"].server_close()
        info["thread"].join(5.0)


@pytest.mark.parametrize("target,expected", [
    ("/?token=abcdef0123456789/healthz", True),
    ("/?token=abcdef0123456789", False),
    ("/?token=abcdef0123456789&env=x/healthz", False),
    ("/?foo=abcdef0123456789/healthz", False),
    ("/healthz", False),
    ("/other?token=abcdef0123456789/healthz", False),
    ("/?token=/healthz", False),
])
def test_legacy_health_matcher_accepts_only_historical_shape(target, expected):
    assert panel._is_legacy_health_probe(urlsplit(target)) is expected


@pytest.mark.parametrize("serve_info", [
    {"url": BOOT_URL, "base_url": BASE_URL},
    {"url": BOOT_URL},
])
def test_update_loop_health_url_uses_tokenless_base_with_healthz(
        tmp_path, monkeypatch, serve_info):
    layout = _layout(tmp_path)
    logger = logging.getLogger("test-ota-health-url")
    logger.setLevel(logging.CRITICAL)
    logger.propagate = False
    captured = {}

    class FakeGuard:
        def __init__(self, layout, logger=None):
            pass

        def already_running(self):
            return False

        def start_or_focus(self):
            return {"started": True, "reason": "ok"}

        def release(self):
            captured["released"] = True

    class FakeRemoteChannel:
        def __init__(self, layout):
            self.service = None
            self.lifecycle = None
            self.started = 0
            self.stopped = 0

        def start(self):
            self.started += 1

        def stop(self):
            self.stopped += 1

    class FakeUpdateLoop:
        instances = []

        def __init__(self, layout, *, health_url, shutdown, logger=None,
                     runtime=None):
            self.health_url = health_url
            self.stopped = 0
            self.__class__.instances.append(self)

        def start(self):
            return None

        def stop(self):
            self.stopped += 1

    class FakeTray:
        def __init__(self, *args, **kwargs):
            self.stopped = 0

        def start(self):
            return None

        def stop(self):
            self.stopped += 1

        def notify(self, *args, **kwargs):
            return None

    class FakeIntegrityWatcher:
        def __init__(self, *args, **kwargs):
            self.stopped = 0

        def start(self):
            return None

        def stop(self):
            self.stopped += 1

    class FakeDaemon:
        def __init__(self, *args, **kwargs):
            self.channel_rows = []
            self.notify = None

        def run_round(self):
            return {}

        def run_forever(self, *, max_rounds=None, stop_event=None):
            marker_path = Path(layout.run) / "agent-ready.json"
            captured["marker"] = json.loads(
                marker_path.read_text(encoding="utf-8"))
            return 0

    monkeypatch.setattr(winport_main, "InstanceGuard", FakeGuard)
    monkeypatch.setattr(winport_main, "_integrity_gate",
                        lambda *args, **kwargs: {"ok": True})
    monkeypatch.setattr(winport_main, "load_settings",
                        lambda *args, **kwargs: {})
    monkeypatch.setattr(winport_main, "marker_identity", lambda: {
        "pid": 101, "agent_pid": 102, "pid_chain": [101, 102],
    })
    monkeypatch.setattr(winport_main, "_start_agentpoll",
                        lambda *args, **kwargs: None)
    monkeypatch.setattr(winport_main.signal, "signal",
                        lambda *args, **kwargs: None)
    monkeypatch.setattr("winport.updater.recover_interrupted",
                        lambda *args, **kwargs: {"recovered": False})
    monkeypatch.setattr("winport.updater.UpdateLoop", FakeUpdateLoop)
    monkeypatch.setattr("winport.daemon.Daemon", FakeDaemon)
    monkeypatch.setattr("winport.daemon._default_downlink",
                        lambda *args, **kwargs: None)
    monkeypatch.setattr("winport.platforms.load_registry",
                        lambda *args, **kwargs: ([], []))
    monkeypatch.setattr("winport.platforms.panel_binding",
                        lambda *args, **kwargs: {"host": "127.0.0.1",
                                                 "port": 9223})
    monkeypatch.setattr("winport.panel.serve_in_thread",
                        lambda *args, **kwargs: dict(serve_info))
    monkeypatch.setattr("winport.jsonio.read_json",
                        lambda *args, **kwargs: None)
    monkeypatch.setattr("winport.tray.TrayApp", FakeTray)
    monkeypatch.setattr("winport.integrity_guard.IntegrityWatcher",
                        FakeIntegrityWatcher)
    monkeypatch.setattr("winport.integrity_guard.interval_from_settings",
                        lambda *args, **kwargs: 60)
    monkeypatch.setattr("winport.remote_channel.RemoteChannel",
                        FakeRemoteChannel)
    monkeypatch.setattr("winport.approval_service.ensure_running",
                        lambda *args, **kwargs: {"reason": "already_running"})

    remote_agent.reset_runtime_state()
    try:
        result = winport_main._run_agent(
            layout, logger, Namespace(once=False))
    finally:
        remote_agent.reset_runtime_state()

    assert result == 0
    assert FakeUpdateLoop.instances
    health_url = FakeUpdateLoop.instances[-1].health_url
    assert health_url == BASE_URL.rstrip("/") + "/healthz"
    assert "token=" not in health_url
    assert health_url.endswith("/healthz")
    assert captured["marker"]["panel_url"] == BOOT_URL
    assert "token=" in captured["marker"]["panel_url"]

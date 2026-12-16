"""1.2.234: tray Quit must stop the resident agent cleanly."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import types
from argparse import Namespace
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from winport import main, tray as tray_mod  # noqa: E402
from winport.paths import Layout  # noqa: E402


def _install_fake_pystray(monkeypatch):
    class FakeMenuItem:
        def __init__(self, text, action, enabled=True):
            self.text = text
            self.action = action
            self.enabled = enabled

    class FakeMenu:
        SEPARATOR = object()

        def __init__(self, *items):
            self.items = list(items)

    class FakeIcon:
        instances = []

        def __init__(self, name, image, title, menu):
            self.name = name
            self.image = image
            self.title = title
            self.menu = menu
            self.stopped = 0
            self.__class__.instances.append(self)

        def run(self):
            return None

        def stop(self):
            self.stopped += 1

    pystray_module = types.ModuleType("pystray")
    pystray_module.MenuItem = FakeMenuItem
    pystray_module.Menu = FakeMenu
    pystray_module.Icon = FakeIcon
    pil_module = types.ModuleType("PIL")
    image_module = types.ModuleType("PIL.Image")
    image_module.new = lambda *args, **kwargs: object()
    pil_module.Image = image_module
    monkeypatch.setitem(sys.modules, "pystray", pystray_module)
    monkeypatch.setitem(sys.modules, "PIL", pil_module)
    monkeypatch.setitem(sys.modules, "PIL.Image", image_module)
    return FakeIcon, FakeMenuItem


def _layout(tmp_path):
    return Layout(program=tmp_path / "program", data=tmp_path / "data",
                  system=tmp_path / "system").ensure()


def _menu_item(icon, menu_item_class, label):
    for item in icon.menu.items:
        if isinstance(item, menu_item_class) and item.text == label:
            return item
    raise AssertionError(f"tray menu missing item: {label}")


def test_tray_menu_has_quit_and_stops_icon(tmp_path, monkeypatch):
    fake_icon, fake_menu_item = _install_fake_pystray(monkeypatch)
    layout = _layout(tmp_path)
    called = []
    app = tray_mod.TrayApp(
        layout,
        on_quit=lambda: called.append("quit"),
        logger=logging.getLogger("test-tray-menu"),
    )

    assert app.start() is True
    icon = fake_icon.instances[-1]
    labels = [item.text for item in icon.menu.items
              if isinstance(item, fake_menu_item)]
    assert "退出" in labels

    quit_item = _menu_item(icon, fake_menu_item, "退出")
    quit_item.action(icon, quit_item)

    assert called == ["quit"]
    assert icon.stopped == 1


def test_tray_quit_writes_clean_exit_marker_and_stops_services(
        tmp_path, monkeypatch):
    fake_icon, fake_menu_item = _install_fake_pystray(monkeypatch)
    layout = _layout(tmp_path)
    monkeypatch.setenv("WINPORT_SUPERVISOR_TOKEN", "launch-token-123")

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
            self.stopped = 0

        def stop(self):
            self.stopped += 1

    class FakeRemoteChannel:
        instances = []

        def __init__(self, layout):
            self.started = False
            self.stopped = 0
            self.__class__.instances.append(self)

        def start(self):
            self.started = True

        def stop(self):
            self.stopped += 1

    class FakeUpdateLoop:
        instances = []

        def __init__(self, *args, **kwargs):
            self.started = False
            self.stopped = 0
            self.__class__.instances.append(self)

        def start(self):
            self.started = True

        def stop(self):
            self.stopped += 1

    class FakeIntegrityWatcher:
        instances = []

        def __init__(self, *args, **kwargs):
            self.started = False
            self.stopped = 0
            self.__class__.instances.append(self)

        def start(self):
            self.started = True

        def stop(self):
            self.stopped += 1

    class FakeDaemon:
        def __init__(self, *args, **kwargs):
            self.channel_rows = []
            self.notify = None

        def run_round(self):
            return {}

        def run_forever(self, *, max_rounds=None, stop_event=None):
            icon = fake_icon.instances[-1]
            quit_item = _menu_item(icon, fake_menu_item, "退出")
            click = threading.Thread(
                target=lambda: quit_item.action(icon, quit_item),
                name="test-tray-quit-click",
            )
            click.start()
            assert stop_event is not None
            assert stop_event.wait(5.0), "tray quit did not request shutdown"
            click.join(5.0)
            assert not click.is_alive()
            return 0

    fake_poller = FakePoller()
    monkeypatch.setattr(main, "InstanceGuard", FakeGuard)
    monkeypatch.setattr(main, "_integrity_gate",
                        lambda *args, **kwargs: {"ok": True})
    monkeypatch.setattr(main, "load_settings", lambda *args, **kwargs: {})
    monkeypatch.setattr(main, "marker_identity", lambda: {
        "pid": 101, "agent_pid": 102, "pid_chain": [101, 102],
    })
    monkeypatch.setattr(main, "_start_agentpoll",
                        lambda *args, **kwargs: fake_poller)
    monkeypatch.setattr(main.signal, "signal", lambda *args, **kwargs: None)
    monkeypatch.setattr("winport.updater.recover_interrupted",
                        lambda *args, **kwargs: {"recovered": False})
    monkeypatch.setattr("winport.updater.UpdateLoop", FakeUpdateLoop)
    monkeypatch.setattr("winport.daemon.Daemon", FakeDaemon)
    monkeypatch.setattr("winport.daemon._default_downlink",
                        lambda *args, **kwargs: None)
    monkeypatch.setattr("winport.platforms.load_registry",
                        lambda *args, **kwargs: ([], []))
    monkeypatch.setattr("winport.platforms.panel_binding",
                        lambda *args, **kwargs: {"host": "127.0.0.1", "port": 9223})
    monkeypatch.setattr("winport.panel.serve_in_thread",
                        lambda *args, **kwargs: {"url": "http://127.0.0.1:9223"})
    monkeypatch.setattr("winport.jsonio.read_json",
                        lambda *args, **kwargs: None)
    monkeypatch.setattr("winport.integrity_guard.IntegrityWatcher",
                        FakeIntegrityWatcher)
    monkeypatch.setattr("winport.integrity_guard.interval_from_settings",
                        lambda *args, **kwargs: 60)
    monkeypatch.setattr("winport.remote_channel.RemoteChannel",
                        FakeRemoteChannel)
    monkeypatch.setattr("winport.approval_service.ensure_running",
                        lambda *args, **kwargs: {"reason": "already_running"})

    result = main._run_agent(layout, logging.getLogger("test-tray-quit"),
                             Namespace(once=False))

    assert result == 0
    marker_path = layout.run / "agent-clean-exit.json"
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    assert marker["pid"] == os.getpid()
    assert marker["token"] == "launch-token-123"
    assert marker["reason"] == "orderly shutdown"
    assert not (layout.run / "agent-ready.json").exists()

    assert FakeGuard.instance.released is True
    assert fake_poller.stopped == 1
    assert FakeRemoteChannel.instances[-1].started is True
    assert FakeRemoteChannel.instances[-1].stopped == 1
    assert FakeUpdateLoop.instances[-1].started is True
    assert FakeUpdateLoop.instances[-1].stopped == 1
    assert FakeIntegrityWatcher.instances[-1].stopped == 1
    assert fake_icon.instances[-1].stopped >= 1

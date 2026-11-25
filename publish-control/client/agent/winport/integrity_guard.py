"""Resident program-tree guard (1.2.228).

The installer proves the freshly extracted tree once.  This module keeps
checking it while the agent is resident:

* full SHA-256 verification against ``MANIFEST.json`` at start-up and then on a
  bounded interval (default 30 minutes);
* on failure: pause NEW publishes (persistent per-channel holds + the publish
  gate), write a Chinese desktop notice, notify the tray, and record the
  machine-readable state used by the panel;
* on recovery: remove only the holds this guard created and delete the desktop
  notice, so a repaired install resumes without manual hold clearing.

The notice and the desktop launcher live OUTSIDE the program directory, which
is why a machine whose install folder was emptied can still tell the customer
what happened.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from . import integrity
from .jsonio import write_json
from .logutil import audit

DEFAULT_INTERVAL_SECONDS = 30 * 60
MIN_INTERVAL_SECONDS = 60
STATE_NAME = "integrity-state.json"
RAW_NAME = "integrity.json"
INTEGRITY_REASON_CODE = "integrity_failed"


def state_path(layout) -> Path:
    return Path(layout.run) / STATE_NAME


def raw_path(layout) -> Path:
    return Path(layout.run) / RAW_NAME


def read_state(layout) -> dict:
    try:
        import json
        value = json.loads(state_path(layout).read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _channel_ids(layout) -> list:
    try:
        from .platforms import load_registry
        _envs, channels = load_registry(layout)
        return [channel.channel_id for channel in channels
                if getattr(channel, "channel_id", None)]
    except Exception:
        return []


def _apply_holds(layout, verdict: dict) -> list:
    try:
        from .publish_guard import PUBLISH_UNKNOWN, PublishHoldStore
        store = PublishHoldStore(Path(layout.run) / "publish_holds.json")
    except Exception:
        return []
    applied = []
    for channel_id in _channel_ids(layout):
        try:
            store.set_hold(
                channel_id, PUBLISH_UNKNOWN,
                {"integrity": "failed", "checked": verdict.get("checked"),
                 "missing": (verdict.get("missing") or [])[:20],
                 "modified": (verdict.get("modified") or [])[:20]},
                reason="程序文件完整性校验未通过，自动发布已暂停。" + integrity.REMEDY_TEXT,
                source="agent", reason_code=INTEGRITY_REASON_CODE)
            applied.append(channel_id)
        except Exception:
            continue
    return applied


def _clear_holds(layout) -> list:
    try:
        from .publish_guard import PublishHoldStore
        store = PublishHoldStore(Path(layout.run) / "publish_holds.json")
        return store.clear_integrity_holds(INTEGRITY_REASON_CODE)
    except Exception:
        return []


def apply_verdict(layout, verdict: dict, *, logger=None, notify=None,
                  desktop=None, version="") -> dict:
    """Persist one verdict, pause/resume publishing and raise/clear the notice."""
    ok = bool(verdict.get("ok"))
    alert_path = ""
    holds = []
    if ok:
        _clear_holds(layout)
        integrity.clear_desktop_alert(desktop)
    else:
        holds = _apply_holds(layout, verdict)
        alert_path = integrity.write_desktop_alert(
            verdict, program=verdict.get("program") or "",
            data=getattr(layout, "data", None), version=version,
            desktop=desktop) or ""
        if notify is not None:
            try:
                notify("漫剧发布助手：程序文件不完整",
                       "自动发布已暂停。桌面已生成" + integrity.DESKTOP_ALERT_NAME
                       + "，按其中步骤加入白名单并重新运行安装包修复。")
            except Exception:
                pass

    state = {
        "ok": ok,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "program": str(verdict.get("program") or ""),
        "version": version,
        "mode": verdict.get("mode") or "full",
        "checked": verdict.get("checked", 0),
        "missing": list(verdict.get("missing") or []),
        "modified": list(verdict.get("modified") or []),
        "extra": list(verdict.get("extra") or []),
        "derived": list(verdict.get("derived") or []),
        "reason": "" if ok else (verdict.get("reason") or "完整性校验未通过"),
        "paused_publish": not ok,
        "holds": holds,
        "desktop_alert": alert_path,
        "next_check_seconds": DEFAULT_INTERVAL_SECONDS,
    }
    try:
        write_json(raw_path(layout), verdict)
    except OSError:
        pass
    try:
        write_json(state_path(layout), state)
    except OSError:
        pass
    try:
        if ok:
            audit(layout.logs, "integrity_ok", checked=state["checked"],
                  mode=state["mode"])
        else:
            audit(layout.logs, "integrity_failed", checked=state["checked"],
                  modified=state["modified"][:50],
                  missing=state["missing"][:50], extra=state["extra"][:50],
                  paused_publish=True)
    except Exception:
        pass
    if logger is not None:
        try:
            if ok:
                logger.info("integrity guard ok (%d files, %s)",
                            state["checked"], state["mode"])
            else:
                logger.error("integrity guard FAILED: %s", state["reason"])
        except Exception:
            pass
    return state


def check_and_apply(layout, *, logger=None, notify=None, desktop=None,
                    version="", program=None) -> dict:
    """Verify the program tree and publish the outcome.  Never raises."""
    root = Path(program) if program is not None else Path(layout.program)
    try:
        from .paths import install_root
        if program is None:
            root = install_root()
    except Exception:
        root = Path(layout.program)
    try:
        verdict = integrity.verify_program(root, full=True)
    except Exception as exc:                    # a check fault is a failure
        verdict = {"ok": False, "mode": "full", "checked": 0,
                   "modified": [], "missing": [], "extra": [], "derived": [],
                   "program": str(root),
                   "reason": "完整性校验无法执行：%s: %s" % (type(exc).__name__, exc)}
    return apply_verdict(layout, verdict, logger=logger, notify=notify,
                         desktop=desktop, version=version)


class IntegrityWatcher:
    """Background periodic checker; one daemon thread, fail-safe."""

    def __init__(self, layout, *, logger=None, notify=None, interval=None,
                 desktop=None, version="", program=None):
        self.layout = layout
        self.logger = logger
        self.notify = notify
        self.desktop = desktop
        self.version = version
        self.program = program
        self.interval = max(MIN_INTERVAL_SECONDS, int(interval or DEFAULT_INTERVAL_SECONDS))
        self._stop = threading.Event()
        self._thread = None
        self.last_state = None

    def check_now(self) -> dict:
        self.last_state = check_and_apply(
            self.layout, logger=self.logger, notify=self.notify,
            desktop=self.desktop, version=self.version, program=self.program)
        try:
            state = dict(self.last_state)
            state["next_check_seconds"] = self.interval
            write_json(state_path(self.layout), state)
        except Exception:
            pass
        return self.last_state

    def _run(self):
        while not self._stop.wait(self.interval):
            try:
                self.check_now()
            except Exception as exc:            # the loop must survive anything
                if self.logger is not None:
                    try:
                        self.logger.error("integrity watcher round failed: %s", exc)
                    except Exception:
                        pass

    def start(self) -> "IntegrityWatcher":
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, daemon=True,
                                            name="integrity-watcher")
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()


def interval_from_settings(settings) -> int:
    try:
        value = ((settings or {}).get("integrity") or {}).get(
            "check_interval_seconds", DEFAULT_INTERVAL_SECONDS)
        return max(MIN_INTERVAL_SECONDS, int(value))
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_SECONDS

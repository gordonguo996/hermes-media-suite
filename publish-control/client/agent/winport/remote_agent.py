"""Operator remote-operations channel over the control plane (HTTPS only).

The customer machine polls the control plane for operator requests and posts
results back. No inbound port, no SSH keys, no extra configuration on the
customer side: the same CUSTOMER_TOKEN used by agentpoll authenticates it.

Supported operations: ping, exec, read, write, ls, materials.  Since 1.2.221
exec / read / write / ls go through remote_policy: product CLI subcommands and
reads inside the data/program folders always; anything else only while the
customer has remote assist switched on.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import threading
import time
import urllib.request

from . import remote_policy
from .subprocess_text import hidden_window_options

MAX_RESULT_BYTES = 200000
MAX_FILE_BYTES = 4 * 1024 * 1024


def _post(url, token, payload, timeout=30):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw.decode("utf-8") or "{}")


def _trim(text):
    raw = text.encode("utf-8", "replace")
    if len(raw) <= MAX_RESULT_BYTES:
        return text
    return raw[:MAX_RESULT_BYTES].decode("utf-8", "replace") + "\n[truncated]"


def _identity(config):
    if not getattr(config, "device_id", ""):
        return {}
    epoch = getattr(config, "binding_epoch", None)
    if epoch is None:
        raise ValueError("binding_epoch is required when device_id is set")
    return {"device_id": config.device_id, "binding_epoch": int(epoch)}


def _op_exec(body, layout=None):
    cmd = body.get("cmd")
    if isinstance(cmd, str) and cmd.strip():
        args = cmd
        shell = True
    elif isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd):
        args = cmd
        shell = False
    else:
        raise ValueError("exec requires cmd (string or string list)")
    timeout = body.get("timeout")
    if not isinstance(timeout, (int, float)) or not 1 <= timeout <= 600:
        timeout = 60
    cwd = body.get("cwd") or None
    # 1.2.221: product CLI subcommands run from the program directory;
    # anything else (string command, shell, other argv) needs assist.
    forced = remote_policy.authorize_exec(
        layout if layout is not None else _policy_layout(None),
        args if not shell else None, channel="control", shell=shell)
    if forced:
        cwd = forced
    # Remote operator commands must never show a console window on the
    # customer's desktop; this channel is separate from remote_channel.execute.
    proc = subprocess.run(args, shell=shell, cwd=cwd, timeout=timeout,
                          capture_output=True,
                          **hidden_window_options(args))
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": _trim(proc.stdout.decode("utf-8", "replace")),
        "stderr": _trim(proc.stderr.decode("utf-8", "replace")),
    }


def _op_read(body):
    path = os.path.expandvars(os.path.expanduser(str(body.get("path") or "")))
    if not path:
        raise ValueError("read requires path")
    with open(path, "rb") as stream:
        data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("file exceeds 4 MiB limit")
    return {"ok": True, "bytes": len(data),
            "base64": base64.b64encode(data).decode("ascii")}


def _op_write(body):
    path = os.path.expandvars(os.path.expanduser(str(body.get("path") or "")))
    if not path:
        raise ValueError("write requires path")
    data = base64.b64decode(str(body.get("base64") or ""), validate=True)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("file exceeds 4 MiB limit")
    parent = os.path.dirname(os.path.abspath(path))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    with open(path, "wb") as stream:
        stream.write(data)
    return {"ok": True, "bytes": len(data)}


def _op_ls(body):
    path = os.path.expandvars(os.path.expanduser(str(body.get("path") or ".")))
    items = []
    for name in sorted(os.listdir(path)):
        full = os.path.join(path, name)
        try:
            stat = os.stat(full)
        except OSError:
            continue
        items.append({"name": name,
                      "dir": os.path.isdir(full),
                      "size": stat.st_size,
                      "mtime": int(stat.st_mtime)})
    return {"ok": True, "path": path, "items": items[:500]}


def execute(op, body=None, config=None):
    if op == "materials":
        if config is None:
            return {"ok": False, "error": "materials_config_required"}
        from .remote_ops import materials
        return materials(config, body)

    if op == "ping":
        return {"ok": True, "host": socket.gethostname(),
                "user": os.environ.get("USERNAME") or os.environ.get("USER") or "",
                "cwd": os.getcwd()}
    layout = _policy_layout(config)
    if op == "named":
        from . import named_ops
        name = (body or {}).get("name")
        remote_policy.audit(layout, "control", "named", name in named_ops.OPERATIONS,
                            {"name": str(name)[:40]})
        return named_ops.dispatch(name, layout, (body or {}).get("args") or {})
    if op == "exec":
        return _op_exec(body, layout)
    if op in ("read", "write", "ls"):
        path = os.path.expandvars(os.path.expanduser(
            str((body or {}).get("path") or ("." if op == "ls" else ""))))
        remote_policy.authorize_path(layout, os.path.abspath(path) if path else "",
                                     op=op, channel="control")
        return {"read": _op_read, "write": _op_write, "ls": _op_ls}[op](body)
    raise ValueError("unsupported op: " + str(op))


def _policy_layout(config):
    """The machine's layout for policy checks.  Fails closed: without a
    config the default layout (and therefore the default policy) applies.

    1.2.223: agentpoll hands us a ``customer_paths.CustomerLayout`` (it has
    ``root``/``base``, no ``data``/``program``).  remote_policy and named_ops
    need the worker layout, so convert it explicitly -- passing the poller
    layout straight through raised ``AttributeError: 'CustomerLayout' object
    has no attribute 'data'`` and broke read/ls/write plus every data-backed
    named op on the control plane.
    """
    layout = getattr(config, "layout", None) if config is not None else None
    if layout is not None and getattr(layout, "data", None) is not None \
            and getattr(layout, "program", None) is not None:
        return layout
    from .paths import Layout
    data = None
    if layout is not None:
        data = getattr(layout, "root", None) or getattr(layout, "base", None)
    return Layout(data=data) if data else Layout()


_LIFECYCLE_STATES = ("disabled", "starting", "running", "draining", "stopped")


class _CallableState(str):
    """A string that also supports ``state()`` callers."""

    def __call__(self):
        return str(self)


class _RemoteAgentState:
    """Process-wide runtime state for the operator poll/execute/result loop.

    It lives on the module (not on a ``Thread`` object) so a loop invoked
    directly by tests or a future owner has the same busy/drain contract as one
    started through :func:`start_remote_agent`.
    """

    def __init__(self):
        self._cond = threading.Condition()
        self._active = 0
        self._inflight_polls = 0
        self._loops = 0
        self._exiting_loops = 0
        self._draining = False
        self._stop_requested = False
        self._freeze_count = 0
        self._lifecycle = "disabled"
        self._ever_started = False
        self._thread = None
        self._thread_key = None
        self._start_config = None
        self._start_logger = None

    @property
    def lifecycle_state(self):
        with self._cond:
            return _CallableState(self._lifecycle)

    @property
    def state(self):
        return self.lifecycle_state

    def reset(self):
        with self._cond:
            self._active = 0
            self._inflight_polls = 0
            self._loops = 0
            self._exiting_loops = 0
            self._draining = False
            self._stop_requested = False
            self._freeze_count = 0
            self._lifecycle = "disabled"
            self._ever_started = False
            self._thread = None
            self._thread_key = None
            self._start_config = None
            self._start_logger = None
            self._cond.notify_all()

    def enter_loop(self):
        with self._cond:
            self._loops += 1
            self._ever_started = True
            if self._stop_requested:
                self._lifecycle = "draining" if self._draining else "stopped"
            elif self._draining:
                self._lifecycle = "draining"
            else:
                self._lifecycle = "running"
            self._cond.notify_all()

    def exit_loop(self):
        with self._cond:
            self._loops = max(0, self._loops - 1)
            if self._loops == 0:
                self._exiting_loops = 0
            elif self._exiting_loops > 0:
                self._exiting_loops = min(self._exiting_loops, self._loops)
            if self._loops == 0:
                if self._stop_requested:
                    self._lifecycle = "stopped"
                elif self._draining:
                    self._lifecycle = "draining"
                else:
                    self._lifecycle = "stopped"
            self._cond.notify_all()

    def set_disabled(self):
        with self._cond:
            if self._loops == 0 and self._active == 0 and self._inflight_polls == 0:
                self._lifecycle = "disabled"

    def claim_start(self, replace=False):
        with self._cond:
            if self._freeze_count > 0 or self._draining or self._stop_requested:
                return False
            if not replace and not self._can_start_locked():
                return False
            if replace and self._lifecycle == "starting":
                return False
            self._lifecycle = "starting" if self._loops == 0 else "running"
            self._stop_requested = False
            self._cond.notify_all()
            return True

    def abort_start(self):
        with self._cond:
            if self._loops == 0 and self._active == 0 and self._inflight_polls == 0:
                self._lifecycle = "stopped" if self._ever_started else "disabled"
            self._cond.notify_all()

    def record_started(self, thread, key, config, logger):
        with self._cond:
            self._thread = thread
            self._thread_key = key
            self._start_config = config
            self._start_logger = logger

    def _can_start_locked(self):
        return (not self._draining and not self._stop_requested
                and self._freeze_count == 0
                and self._lifecycle not in ("draining", "starting")
                and self._loops == 0)

    def can_start(self):
        with self._cond:
            return self._can_start_locked()

    def freeze_start(self):
        with self._cond:
            self._freeze_count += 1

    def unfreeze_start(self):
        with self._cond:
            self._freeze_count = max(0, self._freeze_count - 1)

    def is_start_frozen(self):
        with self._cond:
            return self._freeze_count > 0

    def try_enter_poll(self):
        with self._cond:
            if self._draining or self._stop_requested:
                self._exiting_loops += 1
                self._cond.notify_all()
                return False
            self._inflight_polls += 1
            return True

    def finish_poll(self, has_job):
        with self._cond:
            self._inflight_polls = max(0, self._inflight_polls - 1)
            if has_job:
                self._active += 1
            if self._inflight_polls == 0 and self._active == 0:
                self._cond.notify_all()

    def operation_finished(self):
        with self._cond:
            self._active = max(0, self._active - 1)
            if self._inflight_polls == 0 and self._active == 0:
                self._cond.notify_all()

    def wait_idle(self, timeout=None):
        with self._cond:
            return self._cond.wait_for(
                lambda: (self._active == 0 and self._inflight_polls == 0
                         and self._lifecycle != "starting"),
                timeout=timeout)

    def wait_unless_stopping(self, seconds):
        with self._cond:
            if self._draining or self._stop_requested:
                self._exiting_loops += 1
                self._cond.notify_all()
                return False
            self._cond.wait(timeout=seconds)
            if self._draining or self._stop_requested:
                self._exiting_loops += 1
                self._cond.notify_all()
                return False
            return True

    def begin_drain(self, wait=False, timeout=30.0):
        with self._cond:
            if (self._loops == 0 and self._active == 0
                    and self._inflight_polls == 0
                    and self._lifecycle in ("disabled",)):
                return True
            self._draining = True
            if self._lifecycle != "disabled":
                self._lifecycle = "draining"
            self._cond.notify_all()
            busy = self._active > 0 or self._inflight_polls > 0
            if not wait:
                return not busy
            idle = self._cond.wait_for(
                lambda: (self._active == 0 and self._inflight_polls == 0
                         and self._lifecycle != "starting"),
                timeout=timeout)
        return bool(idle)

    def cancel_drain(self):
        with self._cond:
            self._draining = False
            self._stop_requested = False
            if not self._ever_started:
                self._lifecycle = "disabled"
            elif self._loops > 0 and self._exiting_loops == 0:
                self._lifecycle = "running"
            else:
                self._lifecycle = "stopped"
            self._cond.notify_all()

    def is_loop_active(self):
        with self._cond:
            return (self._loops > 0 and self._exiting_loops == 0
                    and not self._draining and not self._stop_requested)

    def stop(self, wait=True, timeout=30.0):
        with self._cond:
            if (self._loops == 0 and self._active == 0
                    and self._inflight_polls == 0
                    and self._lifecycle in ("disabled", "stopped")):
                self._draining = False
                self._stop_requested = False
                self._lifecycle = "disabled" if self._lifecycle == "disabled" else "stopped"
                self._cond.notify_all()
                return True
            self._draining = True
            self._stop_requested = True
            self._lifecycle = ("draining"
                               if (self._loops or self._active or self._inflight_polls)
                               else "stopped")
            self._cond.notify_all()
            thread = self._thread
            if not wait:
                return self._active == 0 and self._inflight_polls == 0
            deadline = time.monotonic() + max(0.0, float(timeout)) if timeout is not None else None
            idle = self._cond.wait_for(
                lambda: self._active == 0 and self._inflight_polls == 0,
                timeout=timeout)
            remaining = None
            if deadline is not None:
                remaining = max(0.0, deadline - time.monotonic())
        if (thread is not None and thread is not threading.current_thread()
                and callable(getattr(thread, "join", None))):
            try:
                thread.join(timeout=remaining)
            except Exception:
                pass
        with self._cond:
            alive = self._loops > 0
            if idle and not alive:
                self._lifecycle = "stopped"
                self._cond.notify_all()
                return True
            return False

    def is_busy(self):
        with self._cond:
            return (self._active > 0 or self._inflight_polls > 0
                    or self._lifecycle == "starting")

    def is_draining(self):
        with self._cond:
            return self._draining or self._stop_requested

    def active_count(self):
        with self._cond:
            return self._active + self._inflight_polls

    def has_active_loop(self):
        with self._cond:
            return self._loops > 0

    def is_alive(self):
        with self._cond:
            loops = self._loops
            thread = self._thread
        if loops > 0:
            return True
        if thread is not None and callable(getattr(thread, "is_alive", None)):
            try:
                return bool(thread.is_alive())
            except Exception:
                return False
        return False

    def snapshot(self):
        with self._cond:
            return {
                "lifecycle": self._lifecycle,
                "active_count": self._active,
                "inflight_polls": self._inflight_polls,
                "loops": self._loops,
                "exiting_loops": self._exiting_loops,
                "draining": self._draining,
                "stop_requested": self._stop_requested,
                "frozen": self._freeze_count > 0,
            }


_STATE = _RemoteAgentState()
_THREAD = None
_THREAD_KEY = None
_THREAD_LOCK = threading.RLock()


def _loop(config, logger):
    poll_url = config.control_url + "/api/agent/remote-poll"
    result_url = config.control_url + "/api/agent/remote-result"
    _STATE.enter_loop()
    try:
        while True:
            if not _STATE.try_enter_poll():
                break
            job = None
            failed = False
            try:
                reply = _post(poll_url, config.token,
                              {"customer_id": config.customer_id,
                               **_identity(config)}, timeout=35)
                job = reply.get("op")
            except Exception as exc:  # noqa: BLE001 - keep polling
                failed = True
                if logger is not None:
                    logger.debug("remote agent poll failed: %s", exc)
            finally:
                _STATE.finish_poll(bool(job))
            if failed:
                # wait-ok: poll
                if not _STATE.wait_unless_stopping(5):
                    break
                continue
            if job:
                try:
                    job_id = job.get("id") if isinstance(job, dict) else None
                    try:
                        result = execute(str(job.get("op") or ""),
                                         job.get("body") or {}, config=config)
                        ok = bool(result.get("ok", True))
                    except Exception as exc:  # noqa: BLE001 - report, never crash
                        result = {"ok": False, "error": type(exc).__name__ + ": " + str(exc)}
                        ok = False
                    try:
                        _post(result_url, config.token,
                              {"customer_id": config.customer_id, "id": job_id,
                               **_identity(config),
                               "ok": ok, "result": result}, timeout=35)
                    except Exception as exc:  # noqa: BLE001 - keep polling
                        if logger is not None:
                            logger.debug("remote agent result post failed: %s", exc)
                finally:
                    _STATE.operation_finished()
            # wait-ok: poll
            if not _STATE.wait_unless_stopping(2):
                break
    finally:
        _STATE.exit_loop()


def start_remote_agent(config, logger=None, *, runtime=None):
    """Start the operator channel once per binding.

    The panel restarts the poller after a successful re-provision; without this
    guard that path would either leave the operator channel dead (the old bug:
    every queued materials request timed out) or start duplicate threads.
    """
    global _THREAD, _THREAD_KEY
    if runtime is not None and callable(getattr(runtime, "starts_allowed", None)):
        if not runtime.starts_allowed():
            return None
    if _STATE.is_start_frozen() or _STATE.is_draining():
        return None
    key = (getattr(config, "control_url", ""), getattr(config, "customer_id", ""),
           getattr(config, "device_id", ""), getattr(config, "token", ""))
    with _THREAD_LOCK:
        if (_THREAD is not None and _THREAD_KEY == key
                and callable(getattr(_THREAD, "is_alive", None))
                and _THREAD.is_alive()):
            return _THREAD
        replacing = (_THREAD is not None
                     and callable(getattr(_THREAD, "is_alive", None))
                     and _THREAD.is_alive())
        if replacing:
            # A re-provision with a different binding must replace the old
            # acceptor, never leave it polling alongside a second one.
            if not _STATE.stop(wait=True, timeout=5.0):
                _STATE.cancel_drain()
                return None
            _STATE.cancel_drain()
        if not _STATE.claim_start():
            return None
        try:
            thread = threading.Thread(target=_loop, args=(config, logger),
                                      name="remote-agent", daemon=True)
            _THREAD = thread
            _THREAD_KEY = key
            _STATE.record_started(thread, key, config, logger)
            thread.start()
        except BaseException:
            _STATE.abort_start()
            _THREAD = None
            _THREAD_KEY = None
            raise
    if logger is not None:
        logger.info("remote agent started customer=%s device=%s",
                    config.customer_id, getattr(config, "device_id", "") or "-")
    return thread


def is_busy():
    return _STATE.is_busy()


def active_count():
    return _STATE.active_count()


def lifecycle_state():
    return str(_STATE.lifecycle_state)


def is_draining():
    return _STATE.is_draining()


def can_start():
    return _STATE.can_start()


def begin_drain(wait=False, timeout=30.0):
    return _STATE.begin_drain(wait=wait, timeout=timeout)


def cancel_drain():
    _STATE.cancel_drain()


resume_from_drain = cancel_drain


def freeze_start():
    _STATE.freeze_start()


def unfreeze_start():
    _STATE.unfreeze_start()


def is_start_frozen():
    return _STATE.is_start_frozen()


def wait_idle(timeout=None):
    return _STATE.wait_idle(timeout=timeout)


def stop(wait=True, timeout=30.0):
    return _STATE.stop(wait=wait, timeout=timeout)


def is_alive():
    return _STATE.is_alive()


def _confirm_remote_thread(thread, timeout=0.5):
    """Return the thread only after it is provably alive and accepting work."""
    if thread is None:
        return None
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        alive_fn = getattr(thread, "is_alive", None)
        alive = bool(alive_fn()) if callable(alive_fn) else True
        if not alive:
            return None
        state = str(_STATE.lifecycle_state)
        if state == "running":
            return thread
        if state in ("disabled", "stopped", "draining"):
            return None
        if time.monotonic() >= deadline:
            return thread if state == "starting" else None
        # wait-ok: poll
        time.sleep(0.005)


def verify_running(timeout=0.5):
    """Confirm a retained main-owned channel is actually alive."""
    if _STATE._start_config is None:
        return True
    return _confirm_remote_thread(_THREAD, timeout=timeout) is not None


def resume_remote_agent(logger=None, runtime=None):
    """Clear draining and ensure the last main-owned channel is alive."""
    with _THREAD_LOCK:
        old_thread = _THREAD
        _STATE.cancel_drain()
        if (old_thread is not None
                and callable(getattr(old_thread, "is_alive", None))
                and old_thread.is_alive()):
            deadline = time.monotonic() + 1.0
            while (old_thread.is_alive()
                   and not _STATE.is_loop_active()
                   and time.monotonic() < deadline):
                # wait-ok: poll
                time.sleep(0.005)
            if _STATE.is_loop_active():
                return _confirm_remote_thread(old_thread)
            join = getattr(old_thread, "join", None)
            if callable(join) and old_thread is not threading.current_thread():
                try:
                    join(timeout=5.0)
                except Exception:
                    pass
            if old_thread.is_alive():
                if _STATE.is_loop_active():
                    return _confirm_remote_thread(old_thread)
                return None
        config = _STATE._start_config
        if config is None:
            return None
        if not _STATE.can_start():
            return None
        thread = start_remote_agent(config, logger or _STATE._start_logger,
                                    runtime=runtime)
        return _confirm_remote_thread(thread)


def reset_runtime_state():
    """Test helper: clear process-wide tracker state without touching threads."""
    global _THREAD, _THREAD_KEY
    _STATE.reset()
    _THREAD = None
    _THREAD_KEY = None

"""Client-side control-plane poller for the multitenant publish worker.

Run on each customer machine (normally as a daemon thread next to the local
panel, or as a scheduled task)::

    CUSTOMER_ID=c_123 CUSTOMER_TOKEN=... CONTROL_URL=https://control.example \
      python -m agent.winport.agentpoll

Every ``AGENT_POLL_INTERVAL`` seconds (default 20) it calls
``POST /api/agent/poll`` with ``Authorization: Bearer <customer token>``.
A command is executed only when its kind is in :data:`ALLOWED_KINDS`; the
result is posted back to ``POST /api/command`` (falling back to
``/api/agent/result`` for older control planes).

The poller is intentionally standard-library only.  It never shells out with
an arbitrary payload: the command kind maps to a fixed CLI subcommand and only
a small allow-list of structured fields is turned into arguments.  A
``payload.args`` list is rejected outright, and every path field is checked
against the customer data root before it reaches the worker CLI.

Idempotency: the last terminal result for every ``command_id`` is persisted in
``<customer>/run/agentpoll-state.json``.  If the control plane redelivers a
command after a restart, the stored result is replayed and the command is not
executed a second time.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from .customer_paths import (
    DEFAULT_CUSTOMER_ID,
    CustomerLayout,
    customer_root,
    default_data_root,
    normalize_customer_id,
)
from .lock import FileLock
from .secure_io import assert_no_reparse_chain, is_within
from .subprocess_text import hidden_window_options
from .version import VERSION
from .xingtu_tasks import CLIENT_CAPABILITIES

DEFAULT_CONTROL_URL = "http://127.0.0.1:8899"
DEFAULT_POLL_INTERVAL = 20.0
DEFAULT_MAX_BACKOFF = 300.0
DEFAULT_COMMAND_TIMEOUT = 300.0
STATE_VERSION = 1
PROCESS_BOOT_UUID = uuid.uuid4().hex

#: The command kinds the control plane / poller are allowed to execute.
#: ``schedule`` is intentionally absent: this build does not ship bot_ops.py,
#: so accepting it used to degrade into an empty publish-enqueue invocation.
ALLOWED_KINDS = ("publish", "collect", "report", "status", "materials")

#: Kind -> worker CLI subcommand.
COMMAND_SUBCOMMANDS = {
    "publish": "publish",
    "collect": "collect-all",
    "report": "report",
    "status": "state",
}

LOG = logging.getLogger("winport.agentpoll")

_SENSITIVE_FIELD_RE = re.compile(
    r"(?i)((?:confirm_token|receipt|approval_id|signature|private[_ -]?key)"
    r"[\"']?\s*[:=]\s*)(\"[^\"]*\"|\{[^{}]*\}|[^\s,}]+)")
_SENSITIVE_KEYS = frozenset((
    "confirm_token", "receipt", "approval_id", "signature",
    "private_key", "private key", "private-key",
))


def _redact_sensitive(value, *, key=""):
    """Strip credentials/tokens from every control-plane-facing field."""
    key_low = str(key or "").strip().lower().replace(" ", "_")
    if key_low in _SENSITIVE_KEYS:
        return "[redacted]"
    if isinstance(value, dict):
        return {str(k): _redact_sensitive(v, key=k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_sensitive(item) for item in value]
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            return json.dumps(_redact_sensitive(parsed), ensure_ascii=False)
        return _SENSITIVE_FIELD_RE.sub(r'\1"[redacted]"', value)
    return value


class AgentPollError(RuntimeError):
    """Base error for the poller."""


class AuthError(AgentPollError):
    """The control plane rejected the customer token."""


class ControlPlaneError(AgentPollError):
    """The control plane was unreachable or returned an invalid response."""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class ResultRejectedError(ControlPlaneError):
    """The control plane permanently rejected a posted result (e.g. 4xx)."""


class UnsupportedCommand(AgentPollError):
    """The command kind is not on the client-side whitelist."""

    def __init__(self, kind, detail=""):
        message = f"unsupported command kind: {kind!r}"
        if detail:
            message += f" ({detail})"
        super().__init__(message)
        self.kind = kind
        self.detail = detail


def normalize_kind(kind) -> str:
    return str(kind or "").strip().lower()


def is_allowed(kind) -> bool:
    return normalize_kind(kind) in ALLOWED_KINDS


_LOOPBACK_HOSTS = frozenset(("localhost",))


def _is_loopback_host(host) -> bool:
    value = str(host or "").strip().strip("[]").lower()
    if value in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def validate_control_url(value) -> str:
    """Allow HTTPS anywhere, plain HTTP only on loopback.

    A Bearer token is sent on every poll.  Plain HTTP to a remote host would
    expose it to any network observer, so that combination is rejected before
    the first request is made.
    """
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("control_url is required")
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("control_url must use https:// (or http:// on loopback)")
    if parts.username or parts.password:
        raise ValueError("control_url must not contain credentials")
    if not parts.hostname:
        raise ValueError("control_url has no host")
    if parts.fragment:
        raise ValueError("control_url must not contain a fragment")
    if parts.query:
        raise ValueError("control_url must not contain a query string")
    if scheme == "http" and not _is_loopback_host(parts.hostname):
        raise ValueError(
            "http control_url is only allowed for loopback; use https://")
    return raw.rstrip("/")


def _env_bool(value) -> bool:
    return str(value or "").strip().lower() not in ("", "0", "false", "no", "off")


def next_backoff(current, interval=DEFAULT_POLL_INTERVAL,
                 max_backoff=DEFAULT_MAX_BACKOFF) -> float:
    """Exponential backoff helper used by the poll loop (never below 1s)."""
    return min(max(float(current) * 2, float(interval), 1.0), float(max_backoff))


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

class AgentConfig:
    """Runtime configuration for one customer machine.

    ``data_root`` is the base publish-worker data root.  The effective
    customer directory is exposed as :attr:`layout` / :attr:`customer_root`.
    """

    def __init__(
        self,
        customer_id=DEFAULT_CUSTOMER_ID,
        token="",
        control_url=DEFAULT_CONTROL_URL,
        data_root=None,
        poll_interval=DEFAULT_POLL_INTERVAL,
        max_backoff=DEFAULT_MAX_BACKOFF,
        command_timeout=DEFAULT_COMMAND_TIMEOUT,
        cli_python=None,
        cli_root=None,
        program_dir=None,
        state_file=None,
        status_file=None,
        interval=None,
        timeout=None,
        system_root=None,
        single_root=False,
        device_id="",
        binding_epoch=None,
        **kwargs,
    ):
        self.customer_id = normalize_customer_id(customer_id)
        self.token = str(token or "")
        self.device_id = str(device_id or "").strip()
        if self.device_id and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", self.device_id):
            raise ValueError("device_id is not a safe identifier")
        if binding_epoch in (None, ""):
            self.binding_epoch = None
        else:
            try:
                self.binding_epoch = int(binding_epoch)
            except (TypeError, ValueError) as exc:
                raise ValueError("binding_epoch must be an integer") from exc
            if self.binding_epoch < 0:
                raise ValueError("binding_epoch must be >= 0")
        self.control_url = validate_control_url(
            control_url or DEFAULT_CONTROL_URL)
        self.base_data_root = Path(data_root).expanduser() if data_root else default_data_root()
        self.poll_interval = float(
            interval if interval is not None else poll_interval
        )
        self.max_backoff = float(max_backoff)
        self.command_timeout = float(
            timeout if timeout is not None else command_timeout
        )
        self.cli_python = str(cli_python or os.environ.get("CLI_PY") or sys.executable)
        self.cli_root = str(cli_root) if cli_root else None
        self.program_dir = str(program_dir) if program_dir else self.cli_root
        self.state_file = Path(state_file) if state_file else None
        self._status_file = Path(status_file) if status_file else None
        self.single_root = bool(single_root)
        # ``single_root`` is for a dedicated customer machine: the historical
        # publish-worker root stays the data area (so inbox/config/profiles do
        # not move), while CUSTOMER_ID still selects the control-plane queue.
        # Omit it when several customers share one machine; then data is
        # namespaced under customers/<customer_id>/.
        self.layout = CustomerLayout(
            self.base_data_root, self.customer_id,
            scoped=not bool(single_root), system_root=system_root)
        if kwargs.get("ensure"):
            self.layout.ensure()

    @property
    def data_root(self) -> Path:
        return self.layout.root

    @property
    def customer_root(self) -> Path:
        return self.layout.root

    @classmethod
    def from_env(cls, env=None, require_explicit_control_url=False,
                 **overrides):
        env = os.environ if env is None else env
        customer_id = (
            env.get("CUSTOMER_ID")
            or env.get("WINPORT_CUSTOMER_ID")
            or env.get("AGENT_CUSTOMER_ID")
            or DEFAULT_CUSTOMER_ID
        )
        token = (
            env.get("DEVICE_TOKEN")
            or env.get("CUSTOMER_TOKEN")
            or env.get("AGENT_TOKEN")
            or env.get("WINPORT_CUSTOMER_TOKEN")
            or ""
        )
        device_id = (
            env.get("DEVICE_ID")
            or env.get("WINPORT_DEVICE_ID")
            or env.get("AGENT_DEVICE_ID")
            or ""
        )
        binding_epoch = (
            env.get("DEVICE_BINDING_EPOCH")
            or env.get("BINDING_EPOCH")
            or None
        )
        data_root = env.get("WINPORT_DATA") or env.get("WORKER_DATA_ROOT")
        configured_url = env.get("CONTROL_URL")
        if require_explicit_control_url:
            if not configured_url:
                raise ValueError(
                    "CONTROL_URL is required for automatic agentpoll startup")
            if urlsplit(configured_url).scheme.lower() != "https":
                raise ValueError(
                    "automatic agentpoll startup requires an https CONTROL_URL")
        kwargs = dict(
            customer_id=customer_id,
            token=token,
            control_url=configured_url or DEFAULT_CONTROL_URL,
            data_root=data_root,
            poll_interval=env.get("AGENT_POLL_INTERVAL") or DEFAULT_POLL_INTERVAL,
            max_backoff=env.get("AGENT_MAX_BACKOFF") or DEFAULT_MAX_BACKOFF,
            command_timeout=env.get("AGENT_COMMAND_TIMEOUT") or DEFAULT_COMMAND_TIMEOUT,
            cli_python=env.get("CLI_PY") or env.get("WINPORT_PYTHON"),
            cli_root=env.get("CLI_ROOT"),
            program_dir=env.get("WINPORT_PROGRAM") or env.get("CLI_ROOT"),
            state_file=env.get("AGENT_STATE_FILE"),
            status_file=env.get("AGENT_STATUS_FILE"),
            system_root=env.get("WINPORT_SYSTEM"),
            single_root=_env_bool(env.get("WINPORT_CUSTOMER_ROOT")
                                  or env.get("AGENT_SINGLE_ROOT")),
            device_id=device_id,
            binding_epoch=binding_epoch,
        )
        kwargs.update(overrides)
        return cls(**kwargs)

    def to_dict(self) -> dict:
        return {
            "customer_id": self.customer_id,
            "control_url": self.control_url,
            "data_root": str(self.data_root),
            "system_root": str(self.layout.system),
            "single_root": self.single_root,
            "poll_interval": self.poll_interval,
            "max_backoff": self.max_backoff,
            "command_timeout": self.command_timeout,
            "cli_python": self.cli_python,
            "cli_root": self.cli_root,
            "has_token": bool(self.token),
            "device_id": self.device_id or None,
            "binding_epoch": self.binding_epoch,
            "status_file": str(self.status_path),
        }

    @property
    def status_path(self) -> Path:
        return self._status_file or (self.layout.run / "agentpoll-status.json")


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def _headers(config) -> dict:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if config.token:
        # Bearer is the documented form; the legacy header is also accepted by
        # the control plane and by older builds.
        headers["Authorization"] = "Bearer " + config.token
        headers["X-Agent-Token"] = config.token
    return headers


def _http_json(config, method, path, payload=None, timeout=None):
    """Small urllib wrapper. Returns (status, decoded_json)."""
    url = config.control_url.rstrip("/") + path
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=_headers(config), method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout or 15) as response:
            raw = response.read().decode("utf-8", "replace")
            try:
                return response.status, json.loads(raw or "{}")
            except ValueError:
                return response.status, {"raw": raw}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            body = json.loads(raw or "{}")
        except ValueError:
            body = {"raw": raw}
        if exc.code in (401, 403):
            raise AuthError(body.get("error") or "control plane rejected token") from exc
        return exc.code, body
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ControlPlaneError(str(exc)) from exc


def _identity(config) -> dict:
    """Device identity fields sent with every agent-side request."""
    if not config.device_id:
        return {}
    if config.binding_epoch is None:
        raise AgentPollError("binding_epoch is required when device_id is set")
    return {"device_id": config.device_id,
            "binding_epoch": int(config.binding_epoch)}


# ---------------------------------------------------------------------------
# Poll / result protocol
# ---------------------------------------------------------------------------

def poll_once(config, channel=None, include_unaddressed=False):
    """Ask the control plane for one command, optionally scoped to a channel.

    ``channel`` makes one machine able to run several accounts in parallel:
    each worker only claims its own channel's commands.  Only the default
    worker passes ``include_unaddressed`` so legacy commands without a channel
    are still delivered exactly once.

    Returns the command dict, or ``None`` when the queue is empty.
    """
    request = {"customer_id": config.customer_id, **_identity(config)}
    if channel:
        request["channel"] = str(channel)
        if include_unaddressed:
            request["include_unaddressed"] = True
    status, body = _http_json(
        config,
        "POST",
        "/api/agent/poll",
        request,
        timeout=15,
    )
    if status >= 400:
        raise ControlPlaneError(body.get("error") or f"poll failed ({status})")
    command = body.get("command")
    if not command:
        return None
    if not isinstance(command, dict):
        raise ControlPlaneError("invalid command in poll response")
    command_id = command.get("command_id") or command.get("id")
    if command_id:
        command["command_id"] = str(command_id)
        command["id"] = str(command_id)
    return command


def post_result(config, command, result):
    """Post a terminal result. Returns the control-plane response body."""
    command_id = command.get("command_id") or command.get("id")
    status = "done" if result.get("ok") else "failed"
    body = {
        "customer_id": config.customer_id,
        **_identity(config),
        "command_id": command_id,
        "id": command_id,
        "kind": normalize_kind(command.get("kind")),
        "status": status,
        "result": _redact_sensitive(result),
    }
    try:
        code, response = _http_json(config, "POST", "/api/command", body, timeout=20)
        if code in (404, 405):
            code, response = _http_json(config, "POST", "/api/agent/result", body, timeout=20)
    except ControlPlaneError:
        raise
    if code in (408, 429) or code >= 500:
        raise ControlPlaneError(
            response.get("error") or f"result post failed ({code})",
            status_code=code,
        )
    if code >= 400:
        raise ResultRejectedError(
            response.get("error") or f"result rejected ({code})",
            status_code=code,
        )
    return response


# ---------------------------------------------------------------------------
# Command execution
# ---------------------------------------------------------------------------

def _layout(config) -> CustomerLayout:
    return config.layout


def _is_inside(path, root) -> bool:
    return is_within(path, root)


def _tenant_path(config, value, *, suffix=None, must_exist=False,
                 roots=None):
    """Resolve and confine one control-plane supplied path.

    Every path that reaches the worker CLI goes through this check.  A path
    that is relative, outside the tenant root, or of an unexpected type is a
    hard command failure rather than a silently accepted argument.
    """
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("path is required")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ValueError("path must be absolute")
    config.layout.validate()
    allowed = tuple(roots or (config.layout.root,))
    if not any(_is_inside(path, root) for root in allowed):
        raise ValueError("path is outside the customer data area")
    for root in allowed:
        if _is_inside(path, root):
            assert_no_reparse_chain(path, root=root)
    resolved = Path(os.path.abspath(os.fspath(path))).resolve(strict=False)
    if suffix and resolved.suffix.lower() != suffix:
        raise ValueError("unexpected file type")
    if must_exist and not resolved.exists():
        raise ValueError("path does not exist")
    return resolved


def _payload_flag(value) -> bool:
    """Accept only an explicit confirmation flag, never a truthy string."""
    if value is True:
        return True
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return False


def build_argv(config, kind, payload):
    """Translate a whitelisted command into a fixed worker CLI invocation."""
    kind = normalize_kind(kind)
    if kind not in ALLOWED_KINDS:
        detail = ("schedule commands are not shipped in this build"
                  if kind == "schedule" else "")
        raise UnsupportedCommand(kind, detail)
    payload = payload if isinstance(payload, dict) else {}
    if "args" in payload:
        raise UnsupportedCommand(
            kind, "payload.args is not permitted")
    data = str(_layout(config).root)
    program = str(config.program_dir) if config.program_dir else None

    def finish(argv, with_program=True):
        if program and with_program:
            argv.extend(["--program", program])
        return argv

    if kind == "status":
        return finish([config.cli_python, "-m", "agent.winport.cli", "state", "--data", data])

    if kind == "collect":
        argv = [config.cli_python, "-m", "agent.winport.cli", "collect-all", "--data", data]
        if payload.get("day"):
            argv += ["--day", str(payload["day"])]
        if payload.get("collect_only"):
            argv.append("--collect-only")
        if payload.get("report_only"):
            argv.append("--report-only")
        if payload.get("out"):
            argv += ["--out", str(_tenant_path(config, payload["out"]))]
        return finish(argv)

    if kind == "report":
        argv = [config.cli_python, "-m", "agent.winport.cli", "report", "--data", data]
        if payload.get("day"):
            argv += ["--day", str(payload["day"])]
        if payload.get("collection_json"):
            argv += ["--collection-json", str(_tenant_path(
                config, payload["collection_json"], must_exist=True))]
        return finish(argv)

    if kind == "publish":
        op = str(payload.get("op") or payload.get("action") or "").strip().lower()
        if op == "confirm":
            argv = [config.cli_python, "-m", "agent.winport.cli", "publish",
                    "--data", data, "--mode", "approved_publish"]
            for key, flag, suffix in (
                    ("plan", "--plan", ".json"),
                    ("preview", "--preview", ".json"),
                    ("receipt", "--receipt", ".json")):
                if payload.get(key):
                    argv += [flag, str(_tenant_path(
                        config, payload[key], suffix=suffix,
                        must_exist=True))]
            if payload.get("confirm_token"):
                argv += ["--confirm-token", str(payload["confirm_token"])]
            if payload.get("license"):
                argv += ["--license", str(_tenant_path(
                    config, payload["license"], suffix=".json",
                    must_exist=True, roots=(_layout(config).system,)))]
            if _payload_flag(payload.get("allow_submit")):
                argv.append("--allow-submit")
            if _payload_flag(payload.get("canary_armed")):
                argv.append("--canary-armed")
            if payload.get("republish_confirmed"):
                argv.append("--republish-confirmed")
            return finish(argv)
        argv = [config.cli_python, "-m", "agent.winport.cli", "publish", "--data", data]
        for key, flag, suffix in (
                ("plan", "--plan", ".json"),
                ("preview", "--preview", ".json"),
                ("receipt", "--receipt", ".json")):
            if payload.get(key):
                argv += [flag, str(_tenant_path(
                    config, payload[key], suffix=suffix, must_exist=True))]
        for key, flag in (
                ("mode", "--mode"),
                ("confirm_token", "--confirm-token"),
                ("approval_id", "--approval-id")):
            if payload.get(key):
                argv += [flag, str(payload[key])]
        if payload.get("license"):
            argv += ["--license", str(_tenant_path(
                config, payload["license"], suffix=".json",
                must_exist=True, roots=(_layout(config).system,)))]
        if _payload_flag(payload.get("allow_submit")):
            argv.append("--allow-submit")
        return finish(argv)

    raise UnsupportedCommand(kind)


def _parse_worker_output(stdout):
    """Return the last JSON object printed by the worker, if any."""
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


def _worker_env(config) -> dict:
    env = os.environ.copy()
    layout = _layout(config)
    env["WINPORT_DATA"] = str(layout.root)
    env["WINPORT_SYSTEM"] = str(layout.system)
    env["CUSTOMER_ID"] = config.customer_id
    if config.device_id:
        env["DEVICE_ID"] = config.device_id
    if config.binding_epoch is not None:
        env["DEVICE_BINDING_EPOCH"] = str(config.binding_epoch)
    if config.token:
        env["CUSTOMER_TOKEN"] = config.token
    if config.program_dir:
        env["WINPORT_PROGRAM"] = str(config.program_dir)
    return env


def execute_command(config, command, runner=None):
    """Execute one command locally. ``runner`` is injectable for tests."""
    kind = normalize_kind(command.get("kind"))
    if kind not in ALLOWED_KINDS:
        detail = ("schedule commands are not shipped in this build"
                  if kind == "schedule" else "")
        raise UnsupportedCommand(kind, detail)
    payload = command.get("payload") or {}
    if not isinstance(payload, dict):
        payload = {}
    if "args" in payload:
        raise UnsupportedCommand(kind, "payload.args is not permitted")

    op = str(payload.get("op") or payload.get("action") or "").strip().lower()
    if kind == "materials" or (kind == "publish" and op == "materials"):
        from . import remote_ops
        result = remote_ops.materials(config, payload)
        result.setdefault("command_id", command.get("command_id") or command.get("id"))
        result.setdefault("kind", kind)
        result.setdefault("status", "done" if result.get("ok") else "failed")
        return result
    if kind == "publish" and op in ("prepare", "create", "confirm"):
        # The bot's raw "publish" message is queued as op=create.  Older
        # control-plane rows may still carry op=prepare; both mean the same
        # fixed prepare operation (scan inbox + dry-run preview).
        op = "prepare" if op in ("prepare", "create") else "confirm"
        layout = _layout(config)
        try:
            layout.ensure()
        except OSError as exc:
            return {
                "ok": False,
                "status": "failed",
                "error": f"cannot create customer data area: {exc}",
                "kind": kind,
                "command_id": command.get("command_id") or command.get("id"),
            }
        from . import remote_ops
        command_id = command.get("command_id") or command.get("id")
        if op == "prepare":
            result = remote_ops.prepare(config, payload, command_id=command_id)
        else:
            result = remote_ops.confirm(config, payload, command_id=command_id,
                                        runner=runner)
        result.setdefault("command_id", command_id)
        result.setdefault("kind", kind)
        result.setdefault("status", "done" if result.get("ok") else "failed")
        return result

    argv = build_argv(config, kind, payload)
    layout = _layout(config)
    try:
        layout.ensure()
    except OSError as exc:
        return {
            "ok": False,
            "status": "failed",
            "error": f"cannot create customer data area: {exc}",
            "kind": kind,
            "command_id": command.get("command_id") or command.get("id"),
            "argv": argv,
        }

    timeout = payload.get("timeout", config.command_timeout)
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        timeout = config.command_timeout
    timeout = max(1.0, min(timeout, 3600.0))

    runner = runner or subprocess.run
    try:
        proc = runner(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_worker_env(config),
            cwd=config.cli_root or None,
            shell=False,
            **hidden_window_options(argv),
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "status": "failed",
            "error": f"command timed out after {timeout:g}s",
            "kind": kind,
            "command_id": command.get("command_id") or command.get("id"),
            "argv": argv,
            "stdout": _redact_sensitive((exc.stdout or "")
                                        if isinstance(exc.stdout, str) else ""),
            "stderr": _redact_sensitive((exc.stderr or "")
                                        if isinstance(exc.stderr, str) else ""),
            "client_version": VERSION,
            "capabilities": list(CLIENT_CAPABILITIES),
        }
    except Exception as exc:  # noqa: BLE001 - reported, never crashes the loop
        return {
            "ok": False,
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
            "kind": kind,
            "command_id": command.get("command_id") or command.get("id"),
            "argv": argv,
            "client_version": VERSION,
            "capabilities": list(CLIENT_CAPABILITIES),
        }

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", "replace")
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    exit_code = proc.returncode
    parsed = _redact_sensitive(_parse_worker_output(stdout))
    ok = (
        exit_code == 0
        and parsed.get("ok", True) is not False
        and not parsed.get("error")
    )
    return {
        "ok": ok,
        "status": "done" if ok else "failed",
        "kind": kind,
        "command_id": command.get("command_id") or command.get("id"),
        "exit_code": exit_code,
        "stdout": _redact_sensitive(stdout[-20000:]),
        "stderr": _redact_sensitive(stderr[-20000:]),
        "result": parsed,
        "argv": argv,
        "client_version": VERSION,
        "capabilities": list(CLIENT_CAPABILITIES),
    }


# ---------------------------------------------------------------------------
# Durable idempotency state
# ---------------------------------------------------------------------------

class CommandState:
    """Atomic JSON state keyed by command_id (one file per customer)."""

    MAX_POSTED_ENTRIES = 500
    POSTED_TTL_SECONDS = 7 * 86400

    def __init__(self, path, lock=None, file_lock=None, lock_timeout=10.0):
        self.path = Path(path)
        # One lock per state FILE, not per instance: two channel workers hold
        # their own CommandState objects but must serialise on the same file.
        self._thread_lock = lock or threading.RLock()
        self._file_lock = file_lock or FileLock(
            self.path.with_suffix(self.path.suffix + ".lock"),
            timeout=lock_timeout,
        )

    class _StateGuard:
        def __init__(self, tlock, flock):
            self._tlock = tlock
            self._flock = flock

        def __enter__(self):
            self._tlock.acquire()
            try:
                self._flock.__enter__()
            except BaseException:
                self._tlock.release()
                raise
            return self

        def __exit__(self, exc_type, exc, tb):
            try:
                return self._flock.__exit__(exc_type, exc, tb)
            finally:
                self._tlock.release()

    @property
    def _lock(self):
        return self._StateGuard(self._thread_lock, self._file_lock)

    def _read(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8") or "{}")
            if isinstance(data, dict) and isinstance(data.get("commands"), dict):
                return data
        except (OSError, ValueError):
            pass
        return {"version": STATE_VERSION, "commands": {}}

    def _prune(self, commands):
        if not isinstance(commands, dict):
            return
        cutoff = time.time() - self.POSTED_TTL_SECONDS
        terminal = []
        for cid, entry in list(commands.items()):
            if not isinstance(entry, dict):
                commands.pop(cid, None)
                continue
            if not (entry.get("posted") or entry.get("quarantined")):
                continue
            ts = float(
                entry.get("posted_at")
                or entry.get("quarantined_at")
                or entry.get("updated")
                or 0
            )
            if ts and ts < cutoff:
                commands.pop(cid, None)
            else:
                terminal.append((ts, cid))
        if len(terminal) > self.MAX_POSTED_ENTRIES:
            terminal.sort(key=lambda item: item[0])
            for _, cid in terminal[:len(terminal) - self.MAX_POSTED_ENTRIES]:
                commands.pop(cid, None)

    def _write(self, data):
        if isinstance(data, dict) and isinstance(data.get("commands"), dict):
            self._prune(data["commands"])
        _write_json_atomic(self.path, data)

    @property
    def _unsaved_dir(self) -> Path:
        return self.path.parent / "agentpoll-unsaved"

    @staticmethod
    def _safe_cid(command_id) -> str:
        cid = str(command_id)
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", cid)[:80] or "cmd"
        if safe != cid:
            import hashlib
            safe = f"{safe[:64]}-{hashlib.sha256(cid.encode('utf-8', 'replace')).hexdigest()[:12]}"
        return safe

    def stage_unsaved(self, command_id, kind, result):
        cid = str(command_id)
        record = {
            "command_id": cid,
            "kind": kind,
            "result": result,
            "at": time.time(),
        }
        _stage_mem_unsaved(self.path, cid, record)
        try:
            _write_json_atomic(
                self._unsaved_dir / f"{self._safe_cid(cid)}.json",
                record,
            )
        except OSError as exc:
            LOG.warning("could not persist unsaved result %s: %s", cid, exc)

    def _collect_unsaved(self):
        items = _snapshot_mem_unsaved(self.path)
        files = {}
        unsaved_dir = self._unsaved_dir
        try:
            paths = list(unsaved_dir.glob("*.json")) if unsaved_dir.exists() else []
        except OSError:
            paths = []
        for fp in paths:
            try:
                rec = json.loads(fp.read_text(encoding="utf-8") or "{}")
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict):
                continue
            cid = str(rec.get("command_id") or "").strip()
            if not cid or not isinstance(rec.get("result"), dict):
                continue
            files[cid] = fp
            prev = items.get(cid)
            if prev is None or float(rec.get("at") or 0) >= float(prev.get("at") or 0):
                items[cid] = rec
        return items, files

    def _clear_unsaved(self, cid, file_path=None):
        _pop_mem_unsaved(self.path, cid)
        target = file_path or (self._unsaved_dir / f"{self._safe_cid(cid)}.json")
        try:
            Path(target).unlink()
        except OSError:
            pass

    def _absorb_unsaved_locked(self, data):
        items, files = self._collect_unsaved()
        if not items:
            return False
        commands = data.setdefault("commands", {})
        dirty = False
        absorbed = []
        for cid, rec in items.items():
            res = rec.get("result")
            if not isinstance(res, dict):
                continue
            bound = res.get("command_id")
            if bound is not None and str(bound) != str(cid):
                continue
            entry = commands.get(cid)
            if isinstance(entry, dict) and entry.get("posted"):
                self._clear_unsaved(cid, files.get(cid))
                continue
            if isinstance(entry, dict) and entry.get("quarantined"):
                if (self._entry_result_bound(entry, cid)
                        and self._result_matches(entry.get("result"), res)
                        and self.quarantine_has_proof(cid, result=res)):
                    self._clear_unsaved(cid, files.get(cid))
                continue
            entry = dict(entry) if isinstance(entry, dict) else {}
            if rec.get("kind") and not entry.get("kind"):
                entry["kind"] = rec["kind"]
            entry.update(
                {
                    "status": res.get("status") or ("done" if res.get("ok") else "failed"),
                    "result": res,
                    "updated": float(rec.get("at") or time.time()),
                    "posted": bool(entry.get("posted", False)),
                }
            )
            commands[cid] = entry
            dirty = True
            absorbed.append((cid, files.get(cid)))
        if dirty:
            self._write(data)
        for cid, fp in absorbed:
            self._clear_unsaved(cid, fp)
        return dirty

    def absorb_unsaved(self):
        items, _ = self._collect_unsaved()
        if not items:
            return []
        try:
            with self._lock:
                data = self._read()
                self._absorb_unsaved_locked(data)
            return []
        except (RuntimeError, OSError) as exc:
            LOG.warning("could not absorb unsaved results into state: %s", exc)
            fallback = []
            for cid, rec in items.items():
                res = rec.get("result")
                if isinstance(res, dict):
                    fallback.append((cid, {"kind": rec.get("kind"), "result": res}))
            return fallback

    def clear_unsaved(self, command_id):
        self._clear_unsaved(str(command_id))

    def get(self, command_id):
        with self._lock:
            return self._read()["commands"].get(str(command_id))

    def mark_running(self, command_id, kind):
        with self._lock:
            data = self._read()
            data["commands"][str(command_id)] = {
                "status": "running",
                "kind": kind,
                "pid": os.getpid(),
                "instance_id": PROCESS_BOOT_UUID,
                "updated": time.time(),
                "posted": False,
            }
            self._write(data)

    def mark_result(self, command_id, result):
        last_exc = None
        for attempt in range(3):
            try:
                with self._lock:
                    data = self._read()
                    entry = data["commands"].get(str(command_id), {})
                    entry.update(
                        {
                            "status": result.get("status") or ("done" if result.get("ok") else "failed"),
                            "result": result,
                            "updated": time.time(),
                            "posted": False,
                        }
                    )
                    data["commands"][str(command_id)] = entry
                    self._write(data)
                return
            except (RuntimeError, OSError) as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.2 * (attempt + 1))
        raise last_exc

    def claim_or_inspect(self, command_id, kind, *, is_safe_replay=False):
        cid = str(command_id)
        with self._lock:
            data = self._read()
            try:
                self._absorb_unsaved_locked(data)
            except OSError as exc:
                LOG.warning("could not write absorbed unsaved state: %s", exc)
            prior = data["commands"].get(cid)
            if isinstance(prior, dict):
                if prior.get("status") in ("done", "failed", "cancelled"):
                    result = dict(prior.get("result") or {})
                    result["replayed"] = True
                    result["command_id"] = cid
                    return "replay", result
                if prior.get("status") == "running":
                    same_boot = prior.get("instance_id") == PROCESS_BOOT_UUID
                    owner_alive = same_boot or _pid_alive(prior.get("pid"))
                    if owner_alive:
                        return "running", {
                            "ok": False,
                            "status": "running",
                            "error": "command already running",
                            "kind": kind,
                            "command_id": cid,
                            "replayed": True,
                        }
                    if not is_safe_replay:
                        result = {
                            "ok": False,
                            "status": "failed",
                            "error": "interrupted_by_agent_restart",
                            "needs_reconcile": True,
                            "kind": kind,
                            "command_id": cid,
                            "client_version": VERSION,
                            "capabilities": list(CLIENT_CAPABILITIES),
                        }
                        prior.update({
                            "status": "failed",
                            "result": result,
                            "updated": time.time(),
                            "posted": False,
                        })
                        data["commands"][cid] = prior
                        self._write(data)
                        return "interrupted", result
            data["commands"][cid] = {
                "status": "running",
                "kind": kind,
                "pid": os.getpid(),
                "instance_id": PROCESS_BOOT_UUID,
                "updated": time.time(),
                "posted": False,
            }
            self._write(data)
            return "claimed", None

    def mark_posted(self, command_id):
        cid = str(command_id)
        with self._lock:
            data = self._read()
            self._absorb_unsaved_locked(data)
            entry = data["commands"].get(cid)
            if entry is not None:
                entry["posted"] = True
                entry["posted_at"] = time.time()
                self._write(data)
        self._clear_unsaved(cid)

    @staticmethod
    def _entry_result_bound(entry, command_id):
        result = entry.get("result") if isinstance(entry, dict) else None
        if not isinstance(result, dict):
            return False
        bound = result.get("command_id")
        return bound is not None and str(bound) == str(command_id)

    @staticmethod
    def _result_matches(left, right):
        return isinstance(left, dict) and isinstance(right, dict) and left == right

    def _quarantine_file_has_result(self, command_id, result=None):
        cid = str(command_id)
        dead_dir = self.path.parent / "agentpoll-quarantine"
        try:
            paths = sorted(dead_dir.glob("*.json"), reverse=True)
        except OSError:
            return False
        for fp in paths:
            try:
                record = json.loads(fp.read_text(encoding="utf-8") or "{}")
            except (OSError, ValueError):
                continue
            if (isinstance(record, dict)
                    and str(record.get("command_id") or "") == cid
                    and record.get("quarantined")
                    and self._entry_result_bound(record, cid)):
                if result is None or self._result_matches(record.get("result"), result):
                    return True
        return False

    def quarantine_has_proof(self, command_id, entry=None, result=None):
        if result is None and isinstance(entry, dict):
            result = entry.get("result")
        return self._quarantine_file_has_result(str(command_id), result=result)

    def mark_quarantined(self, command_id, reason, result=None):
        """Persist a permanently rejected result outside the pending queue.

        The snapshot must contain the actual result bound to ``command_id``.
        A stale ``running`` entry without a result is not quarantine proof.
        Returns the snapshot only after the quarantine file and main state are
        both written. Callers must keep any unsaved copy on None or exception;
        this method never clears unsaved state itself.
        """
        cid = str(command_id)
        try:
            with self._lock:
                data = self._read()
                entry = data["commands"].get(cid)
                if not isinstance(entry, dict):
                    LOG.warning("cannot quarantine %s: no command entry in state", cid)
                    return None
                unsaved_items, _files = self._collect_unsaved()
                unsaved = unsaved_items.get(cid)
                actual = None
                if isinstance(result, dict):
                    actual = result
                elif isinstance(unsaved, dict) and isinstance(unsaved.get("result"), dict):
                    actual = unsaved["result"]
                elif isinstance(entry.get("result"), dict):
                    actual = entry["result"]
                if not isinstance(actual, dict):
                    LOG.warning(
                        "cannot quarantine %s: no actual result bound to command",
                        cid,
                    )
                    return None
                bound = actual.get("command_id")
                if bound is not None and str(bound) != cid:
                    LOG.warning(
                        "cannot quarantine %s: result belongs to %s", cid, bound,
                    )
                    return None
                actual_copy = dict(actual)
                actual_copy.setdefault("command_id", cid)
                now = time.time()
                snapshot = dict(entry)
                kind = entry.get("kind") or (unsaved or {}).get("kind")
                if kind and not snapshot.get("kind"):
                    snapshot["kind"] = kind
                snapshot.update({
                    "command_id": cid,
                    "status": actual_copy.get("status")
                    or ("done" if actual_copy.get("ok") else "failed"),
                    "result": actual_copy,
                    "updated": now,
                    "posted": False,
                    "quarantined": True,
                    "quarantined_at": now,
                    "quarantine_reason": str(reason or ""),
                })
                dead_dir = self.path.parent / "agentpoll-quarantine"
                try:
                    dead_dir.mkdir(parents=True, exist_ok=True)
                    safe_cid = re.sub(r"[^A-Za-z0-9_.-]", "_", cid)[:80] or "cmd"
                    _write_json_atomic(
                        dead_dir / f"{int(now * 1000)}-{safe_cid}.json",
                        snapshot,
                    )
                except OSError as exc:
                    LOG.warning(
                        "could not persist quarantined command %s: %s", cid, exc,
                    )
                    return None
                entry.update(snapshot)
                try:
                    self._write(data)
                except (OSError, RuntimeError) as exc:
                    LOG.warning(
                        "could not update main state for quarantined command %s: %s",
                        cid, exc,
                    )
                    return None
                return snapshot
        except (OSError, RuntimeError) as exc:
            LOG.warning("could not lock state to quarantine %s: %s", cid, exc)
            return None

    def pending(self):
        with self._lock:
            return [
                (cid, entry)
                for cid, entry in self._read()["commands"].items()
                if isinstance(entry, dict)
                and entry.get("result")
                and not entry.get("posted")
                and not entry.get("quarantined")
            ]


def _pid_alive(pid) -> bool:
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    if pid_int == os.getpid():
        return True
    if os.name == "nt":
        import ctypes
        SYNCHRONIZE = 0x00100000
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        WAIT_OBJECT_0 = 0x00000000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(
            SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid_int)
        if not handle:
            # ERROR_ACCESS_DENIED (5) means the process exists.
            return ctypes.get_last_error() == 5 or kernel32.GetLastError() == 5
        try:
            return kernel32.WaitForSingleObject(handle, 0) != WAIT_OBJECT_0
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid_int, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


_STATE_LOCKS: dict[str, threading.RLock] = {}
_STATE_LOCKS_GUARD = threading.Lock()
_UNSAVED_RESULTS: dict[str, dict[str, dict]] = {}
_UNSAVED_GUARD = threading.Lock()


def _stage_mem_unsaved(state_path: Path, cid: str, record: dict) -> None:
    key = str(state_path)
    with _UNSAVED_GUARD:
        _UNSAVED_RESULTS.setdefault(key, {})[cid] = dict(record)


def _snapshot_mem_unsaved(state_path: Path) -> dict[str, dict]:
    key = str(state_path)
    with _UNSAVED_GUARD:
        bucket = _UNSAVED_RESULTS.get(key)
        return {k: dict(v) for k, v in bucket.items()} if bucket else {}


def _pop_mem_unsaved(state_path: Path, cid: str) -> None:
    key = str(state_path)
    with _UNSAVED_GUARD:
        bucket = _UNSAVED_RESULTS.get(key)
        if bucket is not None:
            bucket.pop(cid, None)


def _state_for(config) -> CommandState:
    path = config.state_file or (_layout(config).run / "agentpoll-state.json")
    key = str(path)
    with _STATE_LOCKS_GUARD:
        lock = _STATE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _STATE_LOCKS[key] = lock
    return CommandState(path, lock=lock)


def _write_json_atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def write_status(config, **fields):
    """Write the observability marker used by startup/supervision.

    The poller itself updates this file on every poll and every error.  The
    startup chain also uses it to record a disabled or failed poller, so a
    silent non-running poller is visible in ``run/agentpoll-status.json``.
    """
    data = {
        "version": STATE_VERSION,
        "customer_id": config.customer_id,
        "control_url": config.control_url,
        "client_version": VERSION,
        "capabilities": list(CLIENT_CAPABILITIES),
        "updated": time.time(),
    }
    data.update(fields)
    try:
        _write_json_atomic(config.status_path, data)
        return True
    except OSError:
        return False


def process_command(config, command, runner=None):
    """Idempotently execute one command and persist its result.

    A command that already has a terminal result is *not* executed again; the
    stored result is returned with ``replayed=True``.
    """
    command_id = str(command.get("command_id") or command.get("id") or "").strip()
    if not command_id:
        return {
            "ok": False,
            "status": "failed",
            "error": "command_id missing",
            "kind": normalize_kind(command.get("kind")),
        }
    kind = normalize_kind(command.get("kind"))
    payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
    op = str(payload.get("op") or payload.get("action") or "").strip().lower()
    is_safe_replay = (
        kind in ("status", "materials", "collect", "report")
        or (kind == "publish" and op in ("prepare", "create", "materials"))
    )
    state = _state_for(config)
    disposition, early_result = state.claim_or_inspect(
        command_id, kind, is_safe_replay=is_safe_replay
    )
    if disposition != "claimed":
        return early_result
    try:
        if kind not in ALLOWED_KINDS:
            raise UnsupportedCommand(kind)
        result = execute_command(config, command, runner=runner)
    except UnsupportedCommand as exc:
        result = {
            "ok": False,
            "status": "failed",
            "error": "unsupported_command",
            "detail": str(exc),
            "kind": kind,
            "command_id": command_id,
        }
    except Exception as exc:  # noqa: BLE001
        result = {
            "ok": False,
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
            "kind": kind,
            "command_id": command_id,
        }
    result.setdefault("command_id", command_id)
    result.setdefault("kind", kind)
    result.setdefault("client_version", VERSION)
    result.setdefault("capabilities", list(CLIENT_CAPABILITIES))
    try:
        state.mark_result(command_id, result)
    except (RuntimeError, OSError) as exc:
        LOG.error(
            "mark_result failed for %s; staging unsaved result: %s",
            command_id, exc,
        )
        state.stage_unsaved(command_id, kind, result)
    return result


# ---------------------------------------------------------------------------
# Long-running loop
# ---------------------------------------------------------------------------

class AgentPoller:
    """Poll loop with network backoff; safe to run in a daemon thread."""

    CONTROL_FAILURE_THRESHOLD = 2

    def __init__(self, config, stop_event=None, runner=None, logger=None,
                 sleep=None):
        self.config = config
        self.stop_event = stop_event or threading.Event()
        self.runner = runner
        self.log = logger or LOG
        self.sleep = sleep or time.sleep
        self._custom_sleep = sleep is not None
        self.thread = None
        self._workers: list[threading.Thread] = []
        self._draining = False
        self._inflight_polls = 0
        self._active_count = 0
        self._idle_cond = threading.Condition()
        self._status_lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._status_data = {
            "state": "starting",
            "consecutive_failures": 0,
            "poll_failures": 0,
            "last_error": None,
            "client_version": VERSION,
            "capabilities": list(CLIENT_CAPABILITIES),
        }

    def is_busy(self) -> bool:
        with self._idle_cond:
            return self._active_count > 0 or self._inflight_polls > 0

    def _try_enter_poll(self) -> bool:
        with self._idle_cond:
            if self._draining or self.stop_event.is_set():
                return False
            self._inflight_polls += 1
            return True

    def _finish_poll(self, has_command: bool):
        with self._idle_cond:
            self._inflight_polls = max(0, self._inflight_polls - 1)
            if has_command:
                self._active_count += 1
            elif self._inflight_polls == 0 and self._active_count == 0:
                self._idle_cond.notify_all()

    def _enter_executing(self):
        with self._idle_cond:
            self._active_count += 1

    def _exit_executing(self):
        with self._idle_cond:
            self._active_count = max(0, self._active_count - 1)
            if self._inflight_polls == 0 and self._active_count == 0:
                self._idle_cond.notify_all()

    def wait_idle(self, timeout=None) -> bool:
        with self._idle_cond:
            return self._idle_cond.wait_for(
                lambda: self._inflight_polls == 0 and self._active_count == 0,
                timeout=timeout)

    def begin_drain(self, wait=False, timeout=30.0) -> bool:
        with self._idle_cond:
            self._draining = True
            busy = self._active_count > 0 or self._inflight_polls > 0
        if not busy:
            self._status(state="draining")
        else:
            self._status()
        if not wait:
            return not busy
        return self.wait_idle(timeout=timeout)

    def cancel_drain(self) -> None:
        with self._idle_cond:
            self._draining = False
            self._idle_cond.notify_all()
            busy = self._active_count > 0 or self._inflight_polls > 0
        if not self.stop_event.is_set():
            if not busy:
                self._status(state="polling")
            else:
                self._status()
        else:
            self._status()

    resume_from_drain = cancel_drain

    def stop(self, wait=True, timeout=30.0) -> bool:
        with self._idle_cond:
            self._draining = True
            busy = self._active_count > 0 or self._inflight_polls > 0
        self.stop_event.set()
        if not busy:
            self._status(state="stopping")
        else:
            self._status()
        if not wait:
            with self._idle_cond:
                idle = self._inflight_polls == 0 and self._active_count == 0
            threads = [self.thread] + list(self._workers)
            alive = any(
                t is not None and t.is_alive() and t is not threading.current_thread()
                for t in threads
            )
            return idle and not alive
        deadline = (time.monotonic() + timeout) if timeout is not None else None
        rem = max(0.0, deadline - time.monotonic()) if deadline is not None else None
        idle = self.wait_idle(timeout=rem)
        threads = [self.thread] + list(self._workers)
        for t in threads:
            if t is not None and t.is_alive() and t is not threading.current_thread():
                rem = max(0.0, deadline - time.monotonic()) if deadline is not None else None
                t.join(timeout=rem)
        with self._idle_cond:
            idle = self._inflight_polls == 0 and self._active_count == 0
        alive = any(
            t is not None and t.is_alive() and t is not threading.current_thread()
            for t in threads
        )
        return bool(idle and not alive)

    def status(self):
        with self._status_lock:
            return dict(self._status_data)

    def _status(self, **fields):
        with self._idle_cond:
            active_count = self._active_count
            draining = self._draining
            inflight_polls = self._inflight_polls
        busy = active_count > 0 or inflight_polls > 0
        with self._status_lock:
            requested_state = fields.get("state")
            if busy and requested_state in ("polling", "idle", "stopping"):
                fields = dict(fields)
                fields["state"] = "executing"
            self._status_data.update(fields)
            self._status_data["active_count"] = active_count
            self._status_data["draining"] = draining
            self._status_data["busy"] = busy
            self._status_data["updated"] = time.time()
            data = dict(self._status_data)
        data.update({
            "version": STATE_VERSION,
            "customer_id": self.config.customer_id,
            "device_id": self.config.device_id or None,
            "binding_epoch": self.config.binding_epoch,
            "control_url": self.config.control_url,
            "client_version": VERSION,
            "capabilities": list(CLIENT_CAPABILITIES),
            "pid": os.getpid(),
            "thread": threading.current_thread().name,
        })
        try:
            _write_json_atomic(self.config.status_path, data)
        except OSError as exc:
            self.log.warning("could not write agentpoll status: %s", exc)

    def _note_error(self, state, exc):
        with self._status_lock:
            failures = int(self._status_data.get(
                "consecutive_failures") or 0) + 1
            poll_failures = int(self._status_data.get("poll_failures") or 0)
            if state in ("auth_error", "poll_error"):
                poll_failures += 1
        self._status(
            state=state,
            last_error=f"{type(exc).__name__}: {exc}",
            last_error_at=time.time(),
            consecutive_failures=failures,
            poll_failures=poll_failures,
        )
        # A single transient failure is only a log entry.  While stopping, an
        # in-flight 401 belongs to the old poller and must not overwrite the
        # new control.json's pending/connected status.
        if (state in ("auth_error", "poll_error")
                and not self.stop_event.is_set()
                and poll_failures >= self.CONTROL_FAILURE_THRESHOLD):
            self._report_control_status(
                "error", self._control_error_reason(state, exc))

    @staticmethod
    def _control_error_reason(state, exc):
        """Customer-friendly control status reason; never includes a token."""
        text = f"{state or ''} {type(exc).__name__} {exc}".lower()
        if str(state or "").lower() in ("auth_error", "auth_failed"):
            return "接入凭据失效"
        if any(token in text for token in (
                "401", "403", "authentication", "unauthorized", "forbidden",
                "鉴权", "认证失败")):
            return "接入凭据失效"
        return "控制面连不上"

    def _report_control_status(self, state, reason=""):
        """Best-effort customer-visible status; write failures never stop polling."""
        try:
            from .control_status import write_status
            token = str(getattr(self.config, "token", "") or "")
            text = str(reason or "")
            if token:
                text = text.replace(token, "[redacted]")
            write_status(_layout(self.config), state, text,
                         customer_id=self.config.customer_id,
                         device_id=self.config.device_id)
        except Exception as exc:  # noqa: BLE001 - observability is not fatal
            self.log.warning("could not write control status: %s", exc)

    def _note_poll_success(self):
        """Record a real successful poll (used for the panel green light)."""
        with self._status_lock:
            self._status_data["consecutive_failures"] = 0
            self._status_data["poll_failures"] = 0
            self._status_data["last_error"] = None
        if not self.stop_event.is_set():
            self._report_control_status("connected")

    def _deliver_result(self, state, command, result):
        command_id = command.get("command_id") or command.get("id")
        with self._flush_lock:
            try:
                existing = state.get(command_id)
            except (RuntimeError, OSError):
                existing = None
            if isinstance(existing, dict):
                if existing.get("posted"):
                    state.clear_unsaved(command_id)
                    return True
                if existing.get("quarantined"):
                    if (state._entry_result_bound(existing, command_id)
                            and state._result_matches(existing.get("result"), result)
                            and state.quarantine_has_proof(command_id, result=result)):
                        state.clear_unsaved(command_id)
                    else:
                        try:
                            repaired = state.mark_quarantined(
                                command_id,
                                existing.get("quarantine_reason")
                                or "repairing quarantine without result",
                                result=result,
                            )
                        except (RuntimeError, OSError) as qexc:
                            repaired = None
                            self.log.warning(
                                "quarantine repair failed for %s: %s",
                                command_id, qexc,
                            )
                        if repaired is not None:
                            state.clear_unsaved(command_id)
                    return False
            if state.quarantine_has_proof(command_id, result=result):
                try:
                    repaired = state.mark_quarantined(
                        command_id,
                        (existing or {}).get("quarantine_reason")
                        or "repairing quarantine record",
                        result=result,
                    )
                except (RuntimeError, OSError) as qexc:
                    repaired = None
                    self.log.warning(
                        "quarantine repair failed for %s: %s", command_id, qexc,
                    )
                if repaired is not None:
                    state.clear_unsaved(command_id)
                return False
            try:
                post_result(self.config, command, result)
                try:
                    state.mark_posted(command_id)
                except (RuntimeError, OSError) as exc:
                    self.log.warning("mark_posted failed for %s: %s", command_id, exc)
                else:
                    state.clear_unsaved(command_id)
                return True
            except ResultRejectedError as exc:
                self.log.error(
                    "result %s permanently rejected by control plane; quarantining: %s",
                    command_id, exc,
                )
                # mark_quarantined returns non-None only after the quarantine
                # proof is durable. None or an exception means the unsaved
                # copy is still the only evidence: never clear it.
                try:
                    quarantined = state.mark_quarantined(
                        command_id, exc, result=result,
                    )
                except (RuntimeError, OSError) as qexc:
                    self.log.warning(
                        "mark_quarantined failed for %s; keeping unsaved result: %s",
                        command_id, qexc,
                    )
                else:
                    if quarantined is not None:
                        state.clear_unsaved(command_id)
                    else:
                        self.log.warning(
                            "mark_quarantined did not persist %s; keeping unsaved result",
                            command_id,
                        )
                self._note_error("result_rejected", exc)
                return False

    def _flush_pending(self):
        if not self._flush_lock.acquire(blocking=False):
            return
        try:
            state = _state_for(self.config)
            try:
                pending_items = list(state.pending())
            except (RuntimeError, OSError) as exc:
                self.log.warning("could not read pending state: %s", exc)
                pending_items = []
            merged = {}
            for cid, entry in pending_items:
                if isinstance(entry, dict) and isinstance(entry.get("result"), dict):
                    merged[str(cid)] = dict(entry)
            unsaved_items, _unsaved_files = state._collect_unsaved()
            for cid, record in unsaved_items.items():
                result = record.get("result") if isinstance(record, dict) else None
                if not isinstance(result, dict):
                    continue
                entry = dict(merged.get(str(cid)) or {})
                if record.get("kind") and not entry.get("kind"):
                    entry["kind"] = record["kind"]
                entry["result"] = result
                merged[str(cid)] = entry
            pending_items = list(merged.items())
            for command_id, entry in pending_items:
                command = {
                    "command_id": command_id,
                    "kind": entry.get("kind"),
                }
                try:
                    existing = state.get(command_id)
                except (RuntimeError, OSError):
                    existing = None
                if isinstance(existing, dict):
                    if existing.get("posted"):
                        state.clear_unsaved(command_id)
                        continue
                    actual_result = entry.get("result")
                    file_proof = state.quarantine_has_proof(
                        command_id, result=actual_result)
                    if existing.get("quarantined") or file_proof:
                        reason = (existing.get("quarantine_reason")
                                  or "quarantining rejected result")
                        if (existing.get("quarantined") and file_proof
                                and state._entry_result_bound(existing, command_id)
                                and state._result_matches(
                                    existing.get("result"), actual_result)):
                            state.clear_unsaved(command_id)
                            continue
                        try:
                            repaired = state.mark_quarantined(
                                command_id, reason, result=actual_result,
                            )
                        except (RuntimeError, OSError) as exc:
                            repaired = None
                            self.log.warning(
                                "quarantine repair failed for %s; keeping unsaved result: %s",
                                command_id, exc,
                            )
                        if repaired is not None:
                            state.clear_unsaved(command_id)
                        continue
                try:
                    post_result(self.config, command, entry.get("result"))
                    try:
                        state.mark_posted(command_id)
                    except (RuntimeError, OSError) as exc:
                        self.log.warning("mark_posted failed for %s: %s", command_id, exc)
                    else:
                        state.clear_unsaved(command_id)
                except ResultRejectedError as exc:
                    self.log.error(
                        "pending result %s permanently rejected; quarantining: %s",
                        command_id, exc,
                    )
                    # Keep the unsaved result unless quarantine persistence is
                    # explicitly confirmed by a non-None return.
                    try:
                        quarantined = state.mark_quarantined(
                            command_id, exc, result=entry.get("result"),
                        )
                    except (RuntimeError, OSError) as qexc:
                        self.log.warning(
                            "mark_quarantined failed for %s; keeping unsaved result: %s",
                            command_id, qexc,
                        )
                    else:
                        if quarantined is not None:
                            state.clear_unsaved(command_id)
                        else:
                            self.log.warning(
                                "mark_quarantined did not persist %s; keeping unsaved result",
                                command_id,
                            )
                    self._note_error("result_rejected", exc)
                except AuthError as exc:
                    self.log.warning("pending result %s auth error: %s", command_id, exc)
                    return
                except ControlPlaneError as exc:
                    self.log.warning("pending result %s not posted yet: %s", command_id, exc)
                    return
        finally:
            self._flush_lock.release()

    def run_once(self):
        """One poll/execute/post cycle. Returns the command result or None."""
        self._flush_pending()
        if not self._try_enter_poll():
            return None
        try:
            command = poll_once(self.config)
        except BaseException as exc:
            self._finish_poll(False)
            if isinstance(exc, Exception):
                self._note_error("poll_error", exc)
            raise
        has_command = bool(command)
        self._finish_poll(has_command)
        self._note_poll_success()
        if not has_command:
            self._status(state="idle", last_poll_at=time.time(),
                         last_error=None, consecutive_failures=0)
            return None
        try:
            command_id = command.get("command_id") or command.get("id")
            kind = normalize_kind(command.get("kind"))
            self.log.info("command %s received: %s", command_id, kind)
            self._status(state="executing", last_poll_at=time.time(),
                         last_command_id=command_id,
                         last_command_kind=kind,
                         last_error=None, consecutive_failures=0)
            result = process_command(self.config, command, runner=self.runner)
            if result.get("status") == "running" and result.get("replayed"):
                # Another worker owns this command; never overwrite its running
                # state with a synthetic failure.
                return result
            state = _state_for(self.config)
            posted_ok = False
            try:
                posted_ok = self._deliver_result(state, command, result)
            except (AuthError, ControlPlaneError) as exc:
                self.log.warning("result %s kept for retry: %s", command_id, exc)
                self._note_error("result_post_error", exc)
            if posted_ok:
                self._status(state="idle", last_result_at=time.time(),
                             last_result_status=result.get("status"))
            return result
        finally:
            self._exit_executing()

    def _worker_channels(self):
        """Enabled Douyin channels on this machine; one worker each."""
        try:
            from .platforms import load_registry
            _envs, channels = load_registry(_layout(self.config))
        except Exception as exc:  # noqa: BLE001 - never block the poller
            self.log.warning("channel registry unavailable: %s", exc)
            return []
        out = []
        for channel in channels:
            if not getattr(channel, "enabled", True):
                continue
            platform = str(getattr(channel, "platform", "") or "")
            if platform and platform != "douyin":
                # Only Douyin has a real publish driver; other platforms would
                # poll forever for commands they can never execute.
                continue
            channel_id = str(getattr(channel, "channel_id", "") or "")
            if channel_id:
                out.append(channel_id)
        return out

    def run(self):
        """Run one worker per publish channel when several are configured."""
        channels = self._worker_channels()
        if len(channels) <= 1:
            return self._run_single()
        layout = _layout(self.config)
        self._status(state="starting", channels=channels)
        try:
            layout.ensure()
        except OSError as exc:
            self.log.error("cannot create customer data area %s: %s",
                           layout.root, exc)
        self.log.info(
            "agent poller started customer=%s control=%s channels=%s",
            self.config.customer_id, self.config.control_url,
            ",".join(channels))
        workers = []
        for index, channel in enumerate(channels):
            thread = threading.Thread(
                target=self._channel_loop, args=(channel, index == 0),
                name="winport-agentpoll-" + channel.replace(":", "-"),
                daemon=True)
            thread.start()
            workers.append(thread)
        self._workers = workers
        try:
            while not self.stop_event.is_set():
                if not any(thread.is_alive() for thread in workers):
                    self.log.error("all channel workers exited; stopping")
                    break
                self._wait(2.0)
            for thread in workers:
                if thread.is_alive():
                    thread.join()
        finally:
            self._status(state="stopped", stopped_at=time.time())

    def _channel_loop(self, channel, is_default):
        """Poll and execute the commands belonging to one channel."""
        delay = max(1.0, self.config.poll_interval)
        while not self.stop_event.is_set():
            try:
                self._flush_pending()
            except Exception as exc:  # noqa: BLE001
                self.log.warning("flush pending failed (%s): %s", channel, exc)
            if not self._try_enter_poll():
                if self.stop_event.is_set():
                    break
                self._wait(min(1.0, self.config.poll_interval))
                continue
            try:
                command = poll_once(self.config, channel=channel,
                                    include_unaddressed=is_default)
            except AuthError as exc:
                self._finish_poll(False)
                self.log.error("authentication failed (%s): %s", channel, exc)
                self._note_error("auth_error", exc)
                self._wait(delay)
                delay = next_backoff(delay, self.config.poll_interval,
                                     self.config.max_backoff)
                continue
            except Exception as exc:  # noqa: BLE001
                self._finish_poll(False)
                self.log.warning("poll failed (%s): %s; retry in %.0fs",
                                 channel, exc, delay)
                self._note_error("poll_error", exc)
                self._wait(delay)
                delay = next_backoff(delay, self.config.poll_interval,
                                     self.config.max_backoff)
                continue
            except BaseException:
                self._finish_poll(False)
                raise
            has_command = bool(command)
            self._finish_poll(has_command)
            self._note_poll_success()
            delay = max(1.0, self.config.poll_interval)
            if not has_command:
                self._status(state="polling", channel=channel,
                             last_poll_at=time.time(), last_error=None,
                             consecutive_failures=0)
                self._wait(self.config.poll_interval)
                continue
            posted_ok = False
            try:
                command_id = command.get("command_id") or command.get("id")
                kind = normalize_kind(command.get("kind"))
                self.log.info("command %s received on %s: %s",
                              command_id, channel, kind)
                self._status(state="executing", channel=channel,
                             last_poll_at=time.time(), last_error=None,
                             consecutive_failures=0,
                             last_command_id=command_id, last_command_kind=kind)
                result = process_command(self.config, command,
                                         runner=self.runner)
                if result.get("status") == "running" and result.get("replayed"):
                    continue
                state = _state_for(self.config)
                posted_ok = False
                try:
                    posted_ok = self._deliver_result(state, command, result)
                except (AuthError, ControlPlaneError) as exc:
                    self.log.warning("result %s kept for retry: %s",
                                     command_id, exc)
                    self._note_error("result_post_error", exc)
            except UnsupportedCommand as exc:
                self.log.warning("ignored unsupported command: %s", exc)
                self._status(state="unsupported_command", channel=channel,
                             last_error=str(exc))
                posted_ok = False
            except Exception as exc:  # noqa: BLE001
                self.log.exception("command processing failed: %s", exc)
                self._note_error("command_error", exc)
                posted_ok = False
            finally:
                self._exit_executing()
            if posted_ok:
                self._status(state="polling", channel=channel,
                             last_result_at=time.time(),
                             last_result_status=result.get("status"))

    def _run_single(self):
        self._status(state="starting")
        layout = _layout(self.config)
        try:
            layout.ensure()
        except OSError as exc:
            self.log.error("cannot create customer data area %s: %s", layout.root, exc)
            self._status(state="startup_error",
                         last_error=f"{type(exc).__name__}: {exc}")
        delay = max(1.0, self.config.poll_interval)
        self.log.info(
            "agent poller started customer=%s control=%s interval=%ss",
            self.config.customer_id,
            self.config.control_url,
            self.config.poll_interval,
        )
        try:
            while not self.stop_event.is_set():
                try:
                    self._flush_pending()
                except Exception as exc:  # noqa: BLE001
                    self.log.warning("flush pending failed: %s", exc)
                if not self._try_enter_poll():
                    if self.stop_event.is_set():
                        break
                    self._wait(min(1.0, self.config.poll_interval))
                    continue
                try:
                    command = poll_once(self.config)
                except AuthError as exc:
                    self._finish_poll(False)
                    self.log.error("authentication failed: %s", exc)
                    self._note_error("auth_error", exc)
                    self._wait(delay)
                    delay = next_backoff(delay, self.config.poll_interval,
                                         self.config.max_backoff)
                    continue
                except (ControlPlaneError, Exception) as exc:  # noqa: BLE001
                    self._finish_poll(False)
                    self.log.warning("poll failed: %s; retry in %.0fs", exc, delay)
                    self._note_error("poll_error", exc)
                    self._wait(delay)
                    delay = next_backoff(delay, self.config.poll_interval,
                                         self.config.max_backoff)
                    continue
                except BaseException:
                    self._finish_poll(False)
                    raise

                has_command = bool(command)
                self._finish_poll(has_command)
                self._note_poll_success()
                delay = max(1.0, self.config.poll_interval)
                if has_command:
                    posted_ok = False
                    try:
                        command_id = command.get("command_id") or command.get("id")
                        kind = normalize_kind(command.get("kind"))
                        self.log.info("command %s received: %s", command_id, kind)
                        self._status(state="executing", last_poll_at=time.time(),
                                     last_error=None, consecutive_failures=0,
                                     last_command_id=command_id,
                                     last_command_kind=kind)
                        result = process_command(self.config, command,
                                                 runner=self.runner)
                        if result.get("status") == "running" and result.get("replayed"):
                            continue
                        state = _state_for(self.config)
                        posted_ok = False
                        try:
                            posted_ok = self._deliver_result(state, command, result)
                        except (AuthError, ControlPlaneError) as exc:
                            self.log.warning(
                                "result %s kept for retry: %s",
                                command_id, exc,
                            )
                            self._note_error("result_post_error", exc)
                    except UnsupportedCommand as exc:
                        self.log.warning("ignored unsupported command: %s", exc)
                        self._status(state="unsupported_command",
                                     last_error=str(exc))
                        posted_ok = False
                    except Exception as exc:  # noqa: BLE001
                        self.log.exception("command processing failed: %s", exc)
                        self._note_error("command_error", exc)
                        posted_ok = False
                    finally:
                        self._exit_executing()
                    if posted_ok:
                        self._status(
                            state="polling",
                            last_result_at=time.time(),
                            last_result_status=result.get("status"),
                        )
                    continue
                self._status(state="polling", last_poll_at=time.time(),
                             last_error=None, consecutive_failures=0)
                self._wait(self.config.poll_interval)
        finally:
            self._status(state="stopped", stopped_at=time.time())

    def _wait(self, seconds):
        # Event.wait makes shutdown immediate; tests can inject a no-op sleep.
        if self._custom_sleep:
            self.sleep(seconds)
        elif hasattr(self.stop_event, "wait"):
            self.stop_event.wait(seconds)
        else:
            self.sleep(seconds)

    def start(self):
        if self.thread and self.thread.is_alive():
            return self.thread
        with self._idle_cond:
            self._draining = False
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run_guarded,
                                       name="winport-agentpoll", daemon=True)
        self.thread.start()
        return self.thread

    def _run_guarded(self):
        failed = False
        try:
            self.run()
        except Exception as exc:  # noqa: BLE001 - must leave a visible marker
            self.log.exception("agent poller stopped unexpectedly: %s", exc)
            self._status(state="fatal", fatal=True,
                         last_error=f"{type(exc).__name__}: {exc}",
                         last_error_at=time.time())
            if not self.stop_event.is_set():
                failed = True
                self._report_control_status(
                    "error",
                    f"接入服务异常退出：{type(exc).__name__}: {exc}")
        if not failed:
            self._report_control_status("disabled", "接入服务已停止")


def start_background(config=None, **kwargs):
    """Convenience entry point for ``main.py``/panel startup."""
    poller = AgentPoller(
        config or AgentConfig.from_env(require_explicit_control_url=True),
        **kwargs)
    poller.start()
    return poller


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _configure_logging(verbose=False):
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="WinPort multitenant control-plane poller")
    parser.add_argument("--customer-id", default=None)
    parser.add_argument("--token", default=None)
    parser.add_argument("--device-id", default=None)
    parser.add_argument("--binding-epoch", type=int, default=None)
    parser.add_argument("--control-url", default=None)
    parser.add_argument("--data-root", default=None)
    parser.add_argument("--interval", type=float, default=None)
    parser.add_argument("--once", action="store_true", help="poll one cycle and exit")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    _configure_logging(args.verbose)
    overrides = {}
    if args.customer_id:
        overrides["customer_id"] = args.customer_id
    if args.token:
        overrides["token"] = args.token
    if args.device_id:
        overrides["device_id"] = args.device_id
    if args.binding_epoch is not None:
        overrides["binding_epoch"] = args.binding_epoch
    if args.control_url:
        overrides["control_url"] = args.control_url
    if args.data_root:
        overrides["data_root"] = args.data_root
    if args.interval is not None:
        overrides["poll_interval"] = args.interval
    try:
        config = AgentConfig.from_env(**overrides)
    except ValueError as exc:
        parser.error(str(exc))
    if not config.token:
        parser.error("CUSTOMER_TOKEN (or --token) is required")
    if bool(config.device_id) != (config.binding_epoch is not None):
        parser.error("DEVICE_ID and DEVICE_BINDING_EPOCH must be set together")
    if args.once:
        result = AgentPoller(config).run_once()
        print(json.dumps(result or {"command": None}, ensure_ascii=False, indent=2))
        return 0
    AgentPoller(config)._run_guarded()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# ---------------------------------------------------------------------------
# Compatibility aliases
# ---------------------------------------------------------------------------

ALLOWED_COMMANDS = ALLOWED_KINDS
WHITELIST = ALLOWED_KINDS
POLL_INTERVAL = DEFAULT_POLL_INTERVAL
AGENT_POLL_INTERVAL = DEFAULT_POLL_INTERVAL
poll = poll_once
execute = execute_command
report_result = post_result

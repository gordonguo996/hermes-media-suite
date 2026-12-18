#!/usr/bin/env python3
"""DyCliProvider — read-only douyin-open-cli sidecar for publish_control.

Stage 1 integration rules (see douyin_open_cli_接入方案.md):

* The CLI is a read-only enhancement layer.  It is never part of the publish
  submission path.
* Supported switches: ``off`` / ``shadow`` / ``primary``.  The global default is
  ``off``; only customer machine A's Douyin channel is whitelisted to ``shadow``
  by default.  Non-Douyin platforms always resolve to ``off``.
* Remote operations go through the production ``publish_control/remote_pc.py``
  CLI contract with ``--customer`` / ``--device`` / ``--timeout`` and a hard
  timeout of <= 50s.  No sandbox substitute is shipped in ``publish_control``.
* Online state is read from the control plane with a zero-queue GET
  ``/api/customers/<cid>/devices/select?device_id=...&require_online=1``.
  ``remote_pc.py ping`` is never used because ping itself queues a remote op.
* The client-side Python wrapper runs under the publish-worker venv, writes a
  no-BOM UTF-8 JSON result file, and the server reads that file back with
  ``remote_pc.py read``.  Production ``read`` output is treated as raw file
  content, while ``exec`` failures are judged by its ``status`` field even when
  the process exits 0.
* CLI arguments are whitelist-only.  ``auth login --begin/--complete`` is only
  callable from the manual auth helper; QR images are displayed on the customer
  PC and never returned through ``remote_pc.py read``.
* Primary readback has a hard total budget <= 30s and a per-device single-flight
  guard.  Every failure degrades to the existing Playwright / Doubao path; an
  empty list or title miss is never treated as a publish failure.
"""

from __future__ import annotations

import argparse
import base64
import copy
import dataclasses
import datetime as _dt
import difflib
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


LOGGER = logging.getLogger("publish_control.dy_cli_provider")

DEFAULT_CUSTOMER_ID = "c_534074e4d7"
DEFAULT_DEVICE_ID = "d_c3f9942072384b0ab42b"
DEFAULT_LOCAL_APPDATA = ""
LOCAL_APPDATA_PLACEHOLDER = "%LOCALAPPDATA%"
DEFAULT_CONTROL_PLANE_URL = "http://127.0.0.1:18977"
DEVICE_ONLINE_SECONDS = 15

EXPECTED_CLI_VERSION = "1.0.12"
CLI_RELATIVE_PATH = r"douyin-open-cli\bin\douyin-open-cli.exe"
WRAPPER_RELATIVE_PATH = r"HuolongAgent\publish-worker\dy_cli\dy_cli_run.py"
DEPLOY_RELATIVE_PATH = r"HuolongAgent\publish-worker\dy_cli\staging\dy_cli_deploy.py"
VENV_PYTHON_RELATIVE_PATH = r"HuolongAgent\publish-worker\.venv\Scripts\python.exe"
RESULTS_RELATIVE_DIR = r"HuolongAgent\publish-worker\dy_cli\results"

VALID_MODES = ("off", "shadow", "primary")
DEFAULT_MODE = "off"
DEFAULT_SWITCHES: Dict[str, Any] = {
    DEFAULT_CUSTOMER_ID: {
        DEFAULT_DEVICE_ID: {
            "douyin": "shadow",
        }
    }
}

MAX_REMOTE_TIMEOUT_S = 50
DEFAULT_EXEC_TIMEOUT_S = 45
DEFAULT_READ_TIMEOUT_S = 15
DEFAULT_ONLINE_TIMEOUT_S = 10
DEFAULT_PROBE_COMMAND_TIMEOUT_S = 15
DEFAULT_SHADOW_WAIT_S = 3.0
PRIMARY_READBACK_BUDGET_S = 27.0
MAX_PRIMARY_READBACK_BUDGET_S = 30.0
MIN_EXEC_READ_BUDGET_S = 10.0
LOCAL_APPDATA_CACHE_TTL_S = 3600.0
EXPECTED_EXE_SHA256 = "9966f2c4e3ad347a84383c18e7009e090385babce2144546cdafd7846aa8f22c"

REQUIRED_SCOPES = (
    "user_info",
    "user.video.list.info",
    "user.video.engagement.records",
)

DOUYIN_PLATFORMS = {"douyin", "dy", "抖音"}

READBACK_WINDOW_BEFORE_MS = 10 * 60 * 1000
READBACK_WINDOW_AFTER_MS = 60 * 1000
READBACK_COUNT = 30
READBACK_MAX_PAGES = 3

PRODUCTION_REMOTE_PC = Path("/home/ubuntu/workflow/projects/publish_control/remote_pc.py")
PRODUCTION_ENV_FILE = Path("/home/ubuntu/workflow/projects/publish_control/.env")
_CLI_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)")
_VIDEO_ID_RE = re.compile(r"^[1-9][0-9]*$")
_ENV_TOKEN_KEYS = ("CONTROL_ADMIN_TOKEN",)
_ENV_BASE_URL_KEYS = (
    "PUBLISH_CONTROL_BASE_URL",
    "PUBLISH_CONTROL_URL",
    "CONTROL_URL",
    "BASE_URL",
)
_ENV_CONTROL_DB_KEYS = (
    "CONTROL_DB_PATH",
    "PUBLISH_CONTROL_DB_PATH",
    "PUBLISH_CONTROL_DB",
)
PENDING_REMOTE_OP_STATUSES = ("queued", "running")
_DY_CLI_OP_MARKERS = ("dy_cli", "dy-cli")
_TRUNCATED_STATUS_RE = re.compile(r'"status"\s*:\s*"([^"]+)"', re.IGNORECASE)
_TRUNCATED_CODE_RE = re.compile(r'"code"\s*:\s*"([^"]+)"', re.IGNORECASE)
_TRUNCATED_LOGID_RE = re.compile(
    r'"(?:logid|log_id|openapi_log_id)"\s*:\s*"([^"]+)"', re.IGNORECASE
)
_TRUNCATED_OPID_RE = re.compile(
    r'"(?:op_id|operation_id|remote_op_id|opId)"\s*:\s*"([^"]+)"',
    re.IGNORECASE,
)
_FAILURE_STATUSES = {
    "failed",
    "error",
    "timeout",
    "timed_out",
    "canceled",
    "cancelled",
    "rejected",
    "expired",
}
_SUCCESS_STATUSES = {"ok", "done", "succeeded", "completed", "success", "finished"}


class RemoteTransportError(RuntimeError):
    """Structured transport/read error that preserves remote error codes."""

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        logid: Optional[str] = None,
        status: Optional[str] = None,
        op_id: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.logid = logid
        self.status = status
        self.op_id = op_id
        self.details = details or {}


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def normalize_platform(value: Any) -> str:
    text = str(value or "").strip().lower()
    if ":" in text:
        text = text.rsplit(":", 1)[-1].strip()
    if text in DOUYIN_PLATFORMS:
        return "douyin"
    return text or "unknown"


def _validate_mode(mode: str) -> str:
    normalized = str(mode or "").strip().lower()
    if normalized not in VALID_MODES:
        raise ValueError(f"invalid DyCli mode {mode!r}; expected one of {VALID_MODES}")
    return normalized


def _normalized_status(value: Any) -> str:
    return str(value or "").strip().lower()


def _is_placeholder_local_appdata(path: Any) -> bool:
    text = str(path or "").strip().lower()
    return not text or text in {
        "%localappdata%",
        "$env:localappdata",
        "%userprofile%\\appdata\\local",
        "~/appdata/local",
    }


def _is_valid_local_appdata(path: Any) -> bool:
    text = str(path or "").strip().rstrip("\\/")
    if _is_placeholder_local_appdata(text):
        return False
    if any(ch in text for ch in ('"', "\r", "\n", "\x00", "%")):
        return False
    return bool(re.match(r"^[A-Za-z]:\\", text) or text.startswith("\\\\"))


def _win_join(base: str, *parts: str) -> str:
    value = str(base or "").rstrip("\\/")
    for part in parts:
        value = value.rstrip("\\/") + "\\" + str(part).lstrip("\\/")
    return value


def _validate_win_path(path: str) -> str:
    text = str(path or "")
    if not text or any(ch in text for ch in ('"', "\r", "\n", "\x00")):
        raise ValueError("invalid Windows path for remote command")
    return text


def _cmd_arg(value: str) -> str:
    """Escape one argument for a Windows cmd.exe command line."""

    text = str(value)
    if any(ch in text for ch in ('"', "%", "\r", "\n", "\x00")):
        raise ValueError("unsafe character in cmd argument")
    return f'"{text}"'


def _cmd_exe_command(executable: str, args: Sequence[str]) -> str:
    parts = [_cmd_arg(_validate_win_path(executable))]
    for arg in args:
        parts.append(_cmd_arg(str(arg)))
    inner = " ".join(parts)
    return f'cmd /c "{inner}"'


def build_wrapper_command(
    target: "RemoteTarget",
    cli_args: Sequence[str],
    result_path: str,
    timeout_s: int,
    *,
    allow_auth_login: bool = False,
    display_qr: bool = False,
) -> str:
    """Build a cmd /c command that runs the client-side Python JSON wrapper."""

    if _is_placeholder_local_appdata(target.local_appdata) or not _is_valid_local_appdata(
        target.local_appdata
    ):
        raise ValueError("local_appdata must be resolved from the customer machine")
    validated_args = validate_cli_args(cli_args, allow_auth_login=allow_auth_login)
    python_path = _validate_win_path(_win_join(target.local_appdata, VENV_PYTHON_RELATIVE_PATH))
    wrapper_path = _validate_win_path(_win_join(target.local_appdata, WRAPPER_RELATIVE_PATH))
    cli_path = _validate_win_path(_win_join(target.local_appdata, CLI_RELATIVE_PATH))
    result_path = _validate_win_path(result_path)
    args_json = json.dumps(validated_args, ensure_ascii=False)
    args_b64 = base64.b64encode(args_json.encode("utf-8")).decode("ascii")
    wrapper_args = [
        wrapper_path,
        "--cli-path",
        cli_path,
        "--result-path",
        result_path,
        "--args-b64",
        args_b64,
        "--timeout-sec",
        str(max(1, min(int(timeout_s), 47))),
    ]
    if allow_auth_login:
        wrapper_args.append("--allow-auth-login")
    if display_qr:
        wrapper_args.append("--display-qr")
    return _cmd_exe_command(python_path, wrapper_args)


def _load_json_text(text: str) -> Any:
    value = (text or "").lstrip("\ufeff").strip()
    if not value:
        return None
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        start_obj = value.find("{")
        start_arr = value.find("[")
        starts = [pos for pos in (start_obj, start_arr) if pos >= 0]
        if not starts:
            return None
        start = min(starts)
        end = max(value.rfind("}"), value.rfind("]"))
        if end <= start:
            return None
        try:
            return json.loads(value[start : end + 1])
        except json.JSONDecodeError:
            return None


def _truncated_failure_payload(text: str) -> Optional[Dict[str, Any]]:
    raw = (text or "").lstrip("\ufeff").strip()
    if not raw.startswith("{"):
        return None
    try:
        json.loads(raw)
        return None
    except json.JSONDecodeError:
        pass
    prefix = raw[:4000]
    status = None
    for status_match in _TRUNCATED_STATUS_RE.finditer(prefix):
        candidate = _normalized_status(status_match.group(1))
        if candidate in _FAILURE_STATUSES:
            status = candidate
            break
    if status is None:
        return None
    code_match = _TRUNCATED_CODE_RE.search(prefix)
    logid_match = _TRUNCATED_LOGID_RE.search(prefix)
    opid_match = _TRUNCATED_OPID_RE.search(prefix)
    payload: Dict[str, Any] = {
        "status": status,
        "code": code_match.group(1) if code_match else "REMOTE_PC_TRUNCATED",
        "logid": logid_match.group(1) if logid_match else None,
        "error": f"remote_pc output was truncated while reporting status={status}",
        "truncated": True,
    }
    if opid_match:
        payload["op_id"] = opid_match.group(1)
    return payload


def _find_first_key(obj: Any, keys: Sequence[str], *, max_depth: int = 8) -> Any:
    wanted = set(keys)

    def walk(node: Any, depth: int) -> Any:
        if depth > max_depth:
            return None
        if isinstance(node, dict):
            for key in keys:
                if key in node and node[key] is not None:
                    return node[key]
            for key, value in node.items():
                if key in wanted:
                    continue
                found = walk(value, depth + 1)
                if found is not None:
                    return found
        elif isinstance(node, list):
            for value in node:
                found = walk(value, depth + 1)
                if found is not None:
                    return found
        return None

    return walk(obj, 0)


def _extract_op_id(value: Any) -> Optional[str]:
    if not isinstance(value, Mapping):
        return None
    for key in ("op_id", "operation_id", "remote_op_id", "remoteOpId", "opId"):
        candidate = value.get(key)
        if candidate not in (None, "") and not isinstance(candidate, bool):
            return str(candidate)
    if value.get("status") is not None or value.get("ok") is not None:
        candidate = value.get("id")
        if candidate not in (None, "") and not isinstance(candidate, bool):
            return str(candidate)
    for key in ("op", "operation", "remote_op"):
        nested = value.get(key)
        if isinstance(nested, Mapping):
            found = _extract_op_id(nested)
            if found:
                return found
    return None


def _row_mentions_dy_cli(row: Mapping[str, Any]) -> bool:
    def contains_marker(value: Any, depth: int = 0) -> bool:
        if depth > 6 or value is None:
            return False
        if isinstance(value, Mapping):
            return any(contains_marker(item, depth + 1) for item in value.values())
        if isinstance(value, (list, tuple, set)):
            return any(contains_marker(item, depth + 1) for item in value)
        if isinstance(value, bytes):
            text = value.decode("utf-8", errors="ignore")
        else:
            text = str(value)
        lowered = text.lower()
        return any(marker in lowered for marker in _DY_CLI_OP_MARKERS)

    return contains_marker(row)


def _normalize_ts_ms(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number <= 0:
            return None
        if number < 1e11:  # seconds
            return int(number * 1000)
        if number < 1e14:  # milliseconds
            return int(number)
        if number < 1e17:  # microseconds
            return int(number / 1000)
        return int(number / 1_000_000)  # nanoseconds
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
            try:
                return _normalize_ts_ms(float(text))
            except ValueError:
                return None
        normalized = text.replace("Z", "+00:00")
        try:
            parsed = _dt.datetime.fromisoformat(normalized)
        except ValueError:
            for fmt in (
                "%Y-%m-%d %H:%M:%S",
                "%Y/%m/%d %H:%M:%S",
                "%Y年%m月%d日 %H:%M:%S",
                "%Y年%m月%d日 %H:%M",
                "%Y-%m-%d",
            ):
                try:
                    parsed = _dt.datetime.strptime(text, fmt)
                    break
                except ValueError:
                    continue
            else:
                return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_dt.timezone.utc)
        return int(parsed.timestamp() * 1000)
    return None


def _parse_dotenv_file(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return values
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            values[key] = value
    return values


def _dotenv_candidates(
    env_file: Optional[str | os.PathLike[str]] = None,
    remote_pc_path: Optional[str | os.PathLike[str]] = None,
) -> List[Path]:
    candidates: List[Path] = []
    if env_file:
        candidates.append(Path(env_file).expanduser())
    if remote_pc_path:
        candidates.append(Path(remote_pc_path).expanduser().resolve().parent / ".env")
    candidates.extend(
        [
            Path(__file__).resolve().parent / ".env",
            PRODUCTION_ENV_FILE,
            Path.cwd() / ".env",
        ]
    )
    seen = set()
    result: List[Path] = []
    for path in candidates:
        key = str(path)
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def resolve_control_plane_setting(
    keys: Sequence[str],
    *,
    explicit: Optional[str] = None,
    env_file: Optional[str | os.PathLike[str]] = None,
    remote_pc_path: Optional[str | os.PathLike[str]] = None,
) -> Optional[str]:
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    for key in keys:
        value = os.environ.get(key)
        if value and value.strip():
            return value.strip()
    for path in _dotenv_candidates(env_file, remote_pc_path):
        values = _parse_dotenv_file(path)
        for key in keys:
            value = values.get(key)
            if value and value.strip():
                return value.strip()
    return None


def _connect_sqlite_ro(db_path: Path, *, timeout: float = 2.0) -> sqlite3.Connection:
    resolved = str(db_path.resolve())
    if os.name == "nt":
        normalized = resolved.replace("\\", "/")
        if not normalized.startswith("/"):
            normalized = "/" + normalized
        uri = "file:" + urllib.parse.quote(normalized, safe="/:") + "?mode=ro"
    else:
        uri = "file:" + urllib.parse.quote(resolved, safe="/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=timeout)


def resolve_control_db_path(
    explicit: Optional[str | os.PathLike[str]] = None,
    *,
    env_file: Optional[str | os.PathLike[str]] = None,
    remote_pc_path: Optional[str | os.PathLike[str]] = None,
) -> Optional[Path]:
    configured = resolve_control_plane_setting(
        _ENV_CONTROL_DB_KEYS,
        explicit=str(explicit) if explicit is not None else None,
        env_file=env_file,
        remote_pc_path=remote_pc_path,
    )
    candidates: List[Path] = []
    if configured:
        candidates.append(Path(configured).expanduser())
    if remote_pc_path:
        candidates.append(Path(remote_pc_path).expanduser().resolve().parent / "control.db")
    candidates.extend(
        [
            PRODUCTION_REMOTE_PC.parent / "control.db",
            Path(__file__).resolve().parent / "control.db",
        ]
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


def _find_device_record(payload: Any, customer_id: str, device_id: str) -> Optional[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    loose: List[Dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            node_device = node.get("device_id") or node.get("deviceId") or node.get("id")
            node_customer = node.get("customer_id") or node.get("customerId") or node.get("customer")
            if str(node_device or "") == device_id and (
                not node_customer or str(node_customer) == customer_id
            ):
                found.append(node)
            elif not node_device and (
                not node_customer or str(node_customer) == customer_id
            ) and any(
                key in node
                for key in (
                    "online",
                    "agent_online",
                    "is_online",
                    "last_seen",
                    "local_appdata",
                    "localAppData",
                )
            ):
                loose.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(payload)
    if not found and loose:
        found = loose
    if not found:
        return None
    for record in found:
        if any(
            key in record
            for key in (
                "online",
                "agent_online",
                "is_online",
                "last_seen",
                "lastSeen",
                "status",
                "local_appdata",
                "localAppData",
            )
        ):
            return record
    return found[0]


def _extract_local_appdata_from_record(record: Optional[Mapping[str, Any]]) -> Optional[str]:
    if not isinstance(record, Mapping):
        return None
    lowered = {str(key).lower(): value for key, value in record.items()}
    for key in (
        "local_appdata",
        "localappdata",
        "local_app_data",
        "appdata_local",
        "app_data_dir",
        "appdata",
    ):
        value = lowered.get(key)
        if _is_valid_local_appdata(value):
            return str(value).strip()
    for key in ("user_profile", "userprofile", "profile_dir", "home_dir", "home"):
        value = lowered.get(key)
        if isinstance(value, str) and value.strip():
            base = value.strip().rstrip("\\/")
            candidate = base if base.lower().endswith("appdata\\local") else _win_join(base, "AppData", "Local")
            if _is_valid_local_appdata(candidate):
                return candidate
    for key in ("device", "data", "result"):
        nested = record.get(key)
        if isinstance(nested, Mapping):
            found = _extract_local_appdata_from_record(nested)
            if found:
                return found
    return None


def _timestamp_online(last_seen: Any, *, now_s: Optional[float] = None) -> Optional[bool]:
    last_seen_ms = _normalize_ts_ms(last_seen)
    if last_seen_ms is None:
        return None
    now = time.time() if now_s is None else now_s
    age_s = now - (last_seen_ms / 1000.0)
    return -5.0 <= age_s <= DEVICE_ONLINE_SECONDS


def _last_seen_online_from_container(container: Any) -> Optional[bool]:
    if not isinstance(container, Mapping):
        return None
    for key in ("last_seen", "lastSeen", "last_seen_at", "last_heartbeat"):
        if key in container and container[key]:
            result = _timestamp_online(container[key])
            if result is not None:
                return result
    return None


def _last_seen_age_seconds(container: Any) -> Optional[float]:
    if not isinstance(container, Mapping):
        return None
    for key in ("last_seen", "lastSeen", "last_seen_at", "last_heartbeat"):
        if key in container and container[key]:
            last_seen_ms = _normalize_ts_ms(container[key])
            if last_seen_ms is not None:
                return time.time() - (last_seen_ms / 1000.0)
    return None


def _online_from_container(container: Any) -> Optional[bool]:
    if not isinstance(container, Mapping):
        return None
    last_seen_online = _last_seen_online_from_container(container)
    for key in ("online", "agent_online", "is_online", "connected"):
        if key in container and container[key] is not None:
            explicit_online = bool(container[key])
            if not explicit_online:
                return False
            return last_seen_online if last_seen_online is not None else True
    status = container.get("status") or container.get("agent_status")
    if isinstance(status, str):
        lowered = status.strip().lower()
        if lowered in ("online", "active", "connected", "ok"):
            return last_seen_online if last_seen_online is not None else True
        if lowered in ("offline", "disconnected", "inactive", "unknown"):
            return False
    return last_seen_online


def _extract_command_stdout(result: Any) -> str:
    if not isinstance(result, Mapping):
        return str(result or "")
    for key in ("stdout", "output", "text", "content"):
        value = result.get(key)
        if isinstance(value, str) and value:
            return value
    for key in ("data", "result"):
        nested = result.get(key)
        if isinstance(nested, Mapping):
            found = _extract_command_stdout(nested)
            if found:
                return found
    raw = result.get("raw")
    return raw if isinstance(raw, str) else ""


def _first_windows_path(text: str) -> Optional[str]:
    value = (text or "").lstrip("\ufeff")
    for raw_line in reversed(value.splitlines()):
        line = raw_line.strip().strip('"').strip("'")
        if not line:
            continue
        match = re.search(r"([A-Za-z]:\\[^\r\n\"'<>|]+)", line)
        if match:
            candidate = match.group(1).strip()
            if _is_valid_local_appdata(candidate):
                return candidate
    return None


class ControlPlaneClient:
    """Zero-queue control-plane reader for device state and remote_ops."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        *,
        env_file: Optional[str | os.PathLike[str]] = None,
        remote_pc_path: Optional[str | os.PathLike[str]] = None,
        control_db_path: Optional[str | os.PathLike[str]] = None,
    ) -> None:
        self.env_file = env_file
        self.remote_pc_path = remote_pc_path
        self.control_db_path = control_db_path
        self.base_url = (
            resolve_control_plane_setting(
                _ENV_BASE_URL_KEYS,
                explicit=base_url,
                env_file=env_file,
                remote_pc_path=remote_pc_path,
            )
            or DEFAULT_CONTROL_PLANE_URL
        ).rstrip("/")
        self.token = resolve_control_plane_setting(
            _ENV_TOKEN_KEYS,
            explicit=token,
            env_file=env_file,
            remote_pc_path=remote_pc_path,
        )

    def check_device_online(
        self,
        customer_id: str,
        device_id: str,
        *,
        timeout: int = DEFAULT_ONLINE_TIMEOUT_S,
    ) -> Dict[str, Any]:
        if not self.token:
            return {
                "ok": False,
                "online": False,
                "reachable": True,
                "authenticated": False,
                "customer_id": customer_id,
                "device_id": device_id,
                "source": "control_plane_http",
                "code": "ADMIN_TOKEN_REQUIRED",
                "error": "CONTROL_ADMIN_TOKEN is required for read-only device online lookup",
            }
        path = f"/api/customers/{urllib.parse.quote(customer_id, safe='')}/devices/select"
        query = urllib.parse.urlencode(
            {"device_id": device_id, "require_online": "1"}, doseq=True
        )
        url = f"{self.base_url}{path}?{query}"
        request = urllib.request.Request(
            url,
            method="GET",
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {self.token}",
                "X-Admin-Token": self.token,
                "User-Agent": "publish-control-dy-cli/1.0",
            },
        )
        http_timeout = max(1, min(int(timeout), 30))
        status = 0
        payload: Any = None
        try:
            with urllib.request.urlopen(request, timeout=http_timeout) as response:
                status = int(response.status)
                raw = response.read()
                payload = _load_json_text(raw.decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            raw = exc.read()
            payload = _load_json_text(raw.decode("utf-8", errors="replace"))
        except urllib.error.URLError as exc:
            return {
                "ok": False,
                "online": False,
                "reachable": False,
                "authenticated": False,
                "customer_id": customer_id,
                "device_id": device_id,
                "source": "control_plane_http",
                "code": "CONTROL_PLANE_UNREACHABLE",
                "error": str(exc.reason),
            }
        except (TimeoutError, OSError) as exc:
            return {
                "ok": False,
                "online": False,
                "reachable": False,
                "authenticated": False,
                "customer_id": customer_id,
                "device_id": device_id,
                "source": "control_plane_http",
                "code": "CONTROL_PLANE_TIMEOUT",
                "error": str(exc),
            }

        base_result: Dict[str, Any] = {
            "ok": False,
            "online": False,
            "reachable": True,
            "authenticated": status not in (401, 403),
            "http_status": status,
            "customer_id": customer_id,
            "device_id": device_id,
            "source": "control_plane_http",
            "device": None,
            "local_appdata": None,
            "code": None,
            "error": None,
        }
        if status in (401, 403):
            code = _find_first_key(payload, ("code", "error_code")) if isinstance(payload, dict) else None
            base_result.update(
                {
                    "code": str(code or ("ADMIN_TOKEN_REQUIRED" if status == 401 else "AUTH_FAILED")),
                    "error": "control-plane authentication failed",
                }
            )
            return base_result
        if status in (404, 409):
            code = _find_first_key(payload, ("code", "error_code")) if isinstance(payload, dict) else None
            base_result.update(
                {
                    "ok": False,
                    "code": str(code or ("AGENT_OFFLINE" if status == 409 else "DEVICE_NOT_FOUND")),
                    "error": "device not found or offline",
                }
            )
            return base_result
        if status >= 400:
            code = _find_first_key(payload, ("code", "error_code")) if isinstance(payload, dict) else None
            base_result.update(
                {
                    "code": str(code or f"HTTP_{status}"),
                    "error": "control-plane online lookup failed",
                }
            )
            return base_result

        record = _find_device_record(payload, customer_id, device_id)
        if record is not None:
            base_result["device"] = record
            base_result["local_appdata"] = _extract_local_appdata_from_record(record)
        if not base_result["local_appdata"] and isinstance(payload, Mapping):
            base_result["local_appdata"] = _extract_local_appdata_from_record(payload)
        online = _online_from_container(record) if record is not None else None
        if online:
            for container in (record, payload):
                tightened = _last_seen_online_from_container(container)
                if tightened is not None:
                    online = tightened
                    break
        if online is None:
            online = _online_from_container(payload)
        payload_ok = payload.get("ok") if isinstance(payload, dict) else None
        payload_code = None
        if isinstance(payload, dict):
            payload_code = _find_first_key(payload, ("code", "error_code"))
            payload_error = payload.get("error") or payload.get("message")
        else:
            payload_error = None
        if online is None:
            if payload_ok is False:
                online = False
            elif record is not None:
                # A 200 response from devices/select?require_online=1 with a matching
                # device record is an online signal even when no last_seen is exposed.
                online = True
            elif isinstance(payload, (list, dict)):
                online = bool(record)
            else:
                online = False
        code = str(payload_code) if payload_code else None
        error = str(payload_error) if payload_ok is False and payload_error else None
        base_result.update(
            {
                "ok": bool(payload_ok is not False and online),
                "online": bool(online),
                "status": "online" if online else "offline",
                "code": code or (None if online is not False else "AGENT_OFFLINE"),
                "error": error or (None if online is not False else "customer device is offline"),
            }
        )
        return base_result

    def check_pending_dy_cli_ops(
        self,
        customer_id: str,
        device_id: str,
        *,
        timeout: float = 2.0,
    ) -> Dict[str, Any]:
        db_path = resolve_control_db_path(
            self.control_db_path,
            env_file=self.env_file,
            remote_pc_path=self.remote_pc_path,
        )
        result: Dict[str, Any] = {
            "ok": False,
            "available": False,
            "pending": False,
            "count": 0,
            "op_ids": [],
            "ops": [],
            "customer_id": customer_id,
            "device_id": device_id,
            "source": "control_db",
            "db_path": str(db_path) if db_path else None,
            "code": None,
            "error": None,
        }
        if db_path is None:
            result.update(
                {
                    "code": "CONTROL_DB_NOT_FOUND",
                    "error": "control.db was not found for read-only remote_ops lookup",
                }
            )
            return result
        sqlite_timeout = max(0.1, min(float(timeout), 2.0))
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _connect_sqlite_ro(db_path, timeout=sqlite_timeout)
            conn.row_factory = sqlite3.Row
            table_info = conn.execute('PRAGMA table_info("remote_ops")').fetchall()
            if not table_info:
                result.update(
                    {
                        "code": "REMOTE_OPS_UNAVAILABLE",
                        "error": "remote_ops table is not available",
                    }
                )
                return result
            columns = [str(row[1]) for row in table_info]
            lower_columns = {column.lower(): column for column in columns}

            def pick(*names: str) -> Optional[str]:
                for name in names:
                    found = lower_columns.get(name.lower())
                    if found:
                        return found
                return None

            def quote(name: str) -> str:
                return '"' + name.replace('"', '""') + '"'

            device_col = pick(
                "device_id", "deviceId", "device", "target_device", "targetDevice"
            )
            status_col = pick("status", "state", "op_status")
            customer_col = pick("customer_id", "customerId", "customer")
            id_col = pick("op_id", "operation_id", "remote_op_id", "id")
            if not device_col or not status_col:
                result.update(
                    {
                        "code": "REMOTE_OPS_SCHEMA_UNSUPPORTED",
                        "error": "remote_ops table lacks device or status columns",
                    }
                )
                return result
            clauses = [
                f"{quote(device_col)} = ?",
                f"LOWER(TRIM(COALESCE({quote(status_col)}, ''))) IN (?, ?)",
            ]
            params: List[Any] = [device_id, *PENDING_REMOTE_OP_STATUSES]
            if customer_col:
                clauses.append(f"{quote(customer_col)} = ?")
                params.append(customer_id)
            sql = f'SELECT * FROM "remote_ops" WHERE ' + " AND ".join(clauses)
            if id_col:
                sql += f" ORDER BY {quote(id_col)} DESC"
            sql += " LIMIT 200"
            rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
        except sqlite3.Error as exc:
            result.update(
                {
                    "code": "REMOTE_OPS_QUERY_FAILED",
                    "error": str(exc),
                }
            )
            return result
        finally:
            if conn is not None:
                conn.close()

        pending_rows = [row for row in rows if _row_mentions_dy_cli(row)]
        op_ids: List[str] = []
        if id_col:
            for row in pending_rows:
                candidate = row.get(id_col)
                if candidate not in (None, "") and not isinstance(candidate, bool):
                    text = str(candidate)
                    if text not in op_ids:
                        op_ids.append(text)
        result.update(
            {
                "ok": True,
                "available": True,
                "pending": bool(pending_rows),
                "count": len(pending_rows),
                "op_ids": op_ids,
                "ops": pending_rows[:20],
            }
        )
        return result


def _validate_output_args(rest: Sequence[str]) -> None:
    index = 0
    seen_output = False
    while index < len(rest):
        token = rest[index]
        if token == "--output":
            if seen_output:
                raise ValueError("duplicate --output argument")
            if index + 1 >= len(rest) or str(rest[index + 1]).lower() != "json":
                raise ValueError("--output only supports json")
            seen_output = True
            index += 2
        else:
            raise ValueError(f"argument not allowed: {token}")


def validate_cli_args(cli_args: Sequence[str], *, allow_auth_login: bool = False) -> List[str]:
    """Enforce the read-only CLI command whitelist.

    Allowed: ``--version``, ``auth status``, ``video list``, ``video text`` and
    (manual-helper only) ``auth login --begin/--complete``.
    """

    args = [str(item) for item in cli_args]
    if not args:
        raise ValueError("empty CLI command")
    for token in args:
        lower = token.lower()
        if lower.startswith("--debug"):
            raise ValueError(f"CLI argument is forbidden: {token}")
        if lower in ("logout", "self", "update", "favorites"):
            raise ValueError(f"CLI command is forbidden: {token}")
    if args == ["--version"]:
        return args
    if args[:2] == ["auth", "status"]:
        _validate_output_args(args[2:])
        return args
    if args[:2] == ["video", "list"]:
        index = 2
        seen = set()
        while index < len(args):
            token = args[index]
            if token in ("--count", "--min-time", "--max-time"):
                if token in seen or index + 1 >= len(args) or not re.fullmatch(r"\d+", args[index + 1]):
                    raise ValueError(f"invalid {token} value")
                value = int(args[index + 1])
                if token == "--count" and not 1 <= value <= 30:
                    raise ValueError("--count must be between 1 and 30")
                if token == "--min-time" and value < 0:
                    raise ValueError("--min-time must be non-negative")
                if token == "--max-time" and value <= 0:
                    raise ValueError("--max-time must be positive")
                seen.add(token)
                index += 2
            elif token == "--output":
                if (
                    "--output" in seen
                    or index + 1 >= len(args)
                    or args[index + 1].lower() != "json"
                ):
                    raise ValueError("--output only supports json once")
                seen.add("--output")
                index += 2
            elif token == "--dry-run":
                if token in seen:
                    raise ValueError("duplicate --dry-run")
                seen.add(token)
                index += 1
            else:
                raise ValueError(f"video list argument not allowed: {token}")
        return args
    if args[:2] == ["video", "text"]:
        index = 2
        seen = set()
        video_id: Optional[str] = None
        while index < len(args):
            token = args[index]
            if token == "--video-id":
                if video_id is not None or index + 1 >= len(args):
                    raise ValueError("invalid --video-id")
                video_id = args[index + 1]
                if not _VIDEO_ID_RE.match(video_id):
                    raise ValueError("--video-id must be a positive integer")
                seen.add("--video-id")
                index += 2
            elif token == "--output":
                if (
                    "--output" in seen
                    or index + 1 >= len(args)
                    or args[index + 1].lower() != "json"
                ):
                    raise ValueError("--output only supports json once")
                seen.add("--output")
                index += 2
            elif token == "--dry-run":
                if token in seen:
                    raise ValueError("duplicate --dry-run")
                seen.add(token)
                index += 1
            else:
                raise ValueError(f"video text argument not allowed: {token}")
        if video_id is None:
            raise ValueError("video text requires --video-id")
        return args
    if args[:2] == ["auth", "login"]:
        if not allow_auth_login:
            raise ValueError("auth login is only allowed through the manual auth helper")
        rest = list(args[2:])
        has_begin = "--begin" in rest
        has_complete = "--complete" in rest
        if has_begin == has_complete:
            raise ValueError("auth login requires exactly one of --begin/--complete")
        allowed = {"--begin", "--complete", "--force", "--output"}
        index = 0
        seen_flags = set()
        while index < len(rest):
            token = rest[index]
            if token in ("--begin", "--complete", "--force"):
                if token in seen_flags:
                    raise ValueError(f"duplicate auth login flag: {token}")
                seen_flags.add(token)
            if token == "--force" and not has_begin:
                raise ValueError("--force is only valid with --begin")
            if token == "--output":
                if "--output" in seen_flags:
                    raise ValueError("duplicate auth login flag: --output")
                seen_flags.add("--output")
                if index + 1 >= len(rest) or rest[index + 1].lower() != "json":
                    raise ValueError("--output only supports json")
                index += 2
            elif token in allowed:
                index += 1
            else:
                raise ValueError(f"auth login argument not allowed: {token}")
        if "--force" in seen_flags and not has_begin:
            raise ValueError("--force is only valid with --begin")
        return args
    raise ValueError(f"CLI command not allowed: {' '.join(args)}")


class _AsyncResult:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Optional[Dict[str, Any]] = None
        self.error: Optional[BaseException] = None


def _to_iso(ms: Optional[int]) -> Optional[str]:
    if ms is None:
        return None
    try:
        return _dt.datetime.fromtimestamp(ms / 1000.0, tz=_dt.timezone.utc).isoformat(
            timespec="seconds"
        )
    except (OverflowError, OSError, ValueError):
        return None


def _normalize_title(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = text.replace("\u200b", "").replace("\ufeff", "")
    text = re.sub(r"\s+", " ", text).strip().lower()
    text = re.sub(r"(?:\.\.\.|…)+$", "", text).strip()
    return text


def _title_similarity(expected: str, actual: str) -> float:
    left = _normalize_title(expected)
    right = _normalize_title(actual)
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    if len(shorter) >= 6 and shorter in longer:
        return 0.95
    return difflib.SequenceMatcher(None, left, right).ratio()


def _title_matches(expected: str, actual: str, threshold: float = 0.86) -> bool:
    left = _normalize_title(expected)
    right = _normalize_title(actual)
    if not left or not right:
        return False
    if left == right:
        return True
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    if len(shorter) >= 6 and shorter in longer:
        return True
    return difflib.SequenceMatcher(None, left, right).ratio() >= threshold


def _extract_error(parsed: Any) -> Tuple[Optional[str], Optional[str]]:
    if not isinstance(parsed, dict):
        return None, None
    code: Optional[str] = None
    message: Optional[str] = None
    error = parsed.get("error")
    if isinstance(error, dict):
        raw_code = error.get("code") or error.get("error_code")
        if raw_code is not None:
            code = str(raw_code)
        raw_message = error.get("message") or error.get("msg") or error.get("error")
        details = error.get("details")
        if not raw_message and isinstance(details, dict):
            raw_message = details.get("message") or details.get("reason")
        if raw_message:
            message = str(raw_message)
        elif not code:
            message = json.dumps(error, ensure_ascii=False)
    elif isinstance(error, str) and error:
        message = error
        raw_code = parsed.get("code")
        if raw_code is not None:
            code = str(raw_code)
    else:
        for key in ("code", "error_code"):
            raw_code = parsed.get(key)
            if raw_code is not None:
                code = str(raw_code)
                break
        for key in ("message", "error_msg", "msg"):
            raw_message = parsed.get(key)
            if isinstance(raw_message, str) and raw_message:
                message = raw_message
                break
    if not code:
        raw_code = _find_first_key(parsed, ("error_code", "errorCode"))
        if raw_code is not None:
            code = str(raw_code)
    if not code and (
        parsed.get("ok") is False
        or _normalized_status(parsed.get("status")) in _FAILURE_STATUSES
    ):
        raw_code = _find_first_key(parsed, ("code",))
        if raw_code is not None:
            code = str(raw_code)
    if not message:
        raw_message = _find_first_key(
            parsed, ("error_msg", "error_message", "description")
        )
        if isinstance(raw_message, str) and raw_message:
            message = raw_message
    return code, message


def _extract_logid(parsed: Any) -> Optional[str]:
    if not isinstance(parsed, (dict, list)):
        return None
    log_keys = {
        "openapi_log_id",
        "openapi_log_ids",
        "log_id",
        "logid",
        "logids",
        "log_id_list",
    }

    def collect(node: Any, depth: int) -> List[Any]:
        found: List[Any] = []
        if depth > 8:
            return found
        if isinstance(node, dict):
            for key, value in node.items():
                if str(key).lower() in log_keys and value not in (None, "", []):
                    found.append(value)
            for value in node.values():
                found.extend(collect(value, depth + 1))
        elif isinstance(node, list):
            for value in node:
                found.extend(collect(value, depth + 1))
        return found

    for candidate in collect(parsed, 0):
        if isinstance(candidate, (list, tuple)):
            parts = [str(item).strip() for item in candidate if item not in (None, "")]
            if parts:
                return ",".join(parts)
        elif str(candidate).strip():
            return str(candidate).strip()
    return None


_SAFE_QR_STATUS_KEYS = {"qr_displayed_local", "qr_display_error"}


def _is_qr_sensitive_key(key: Any) -> bool:
    lower = str(key).lower()
    if lower in _SAFE_QR_STATUS_KEYS:
        return False
    return "qr" in lower or "qrcode" in lower


def _strip_qr_fields(value: Any, *, depth: int = 0) -> Any:
    """Defense-in-depth removal of QR paths/payloads before server return."""

    if depth > 8:
        return "<truncated>"
    if isinstance(value, Mapping):
        return {
            str(key): _strip_qr_fields(item, depth=depth + 1)
            for key, item in value.items()
            if not _is_qr_sensitive_key(key)
        }
    if isinstance(value, list):
        return [_strip_qr_fields(item, depth=depth + 1) for item in value]
    return value


def _scrub_qr_text(text: str) -> str:
    value = str(text or "")
    def replace_json(match: re.Match[str]) -> str:
        key = match.group(1)
        if key.lower() in _SAFE_QR_STATUS_KEYS:
            return match.group(0)
        return f'"{key}": "<local-only>"'

    def replace_kv(match: re.Match[str]) -> str:
        key = match.group(1)
        if key.lower() in _SAFE_QR_STATUS_KEYS:
            return match.group(0)
        return f"{key}=<local-only>"

    value = re.sub(
        r'(?i)"([^"]*(?:qr|qrcode)[^"]*)"\s*:\s*"[^"]*"',
        replace_json,
        value,
    )
    value = re.sub(
        r'(?i)\b((?:qr|qrcode)[A-Za-z0-9_.-]*)\s*[:=]\s*([^\s,;]+)',
        replace_kv,
        value,
    )
    value = re.sub(
        r'(?i)(?:[A-Za-z]:\\|/)[^\s"\']*qr[^\s"\']*\.(?:png|jpe?g)',
        "<local-only>",
        value,
    )
    return value


def _parse_version(text: Any) -> Optional[str]:
    if isinstance(text, dict):
        for key in ("version", "cli_version", "current_version"):
            value = text.get(key)
            if isinstance(value, str):
                match = _CLI_VERSION_RE.search(value)
                if match:
                    return match.group(1)
    if not text:
        return None
    match = _CLI_VERSION_RE.search(str(text))
    return match.group(1) if match else None


def _extract_video_list(data: Any) -> List[Any]:
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []
    for key in (
        "aweme_list",
        "AwemeList",
        "list",
        "List",
        "items",
        "Items",
        "videos",
        "video_list",
        "data_list",
    ):
        value = data.get(key)
        if isinstance(value, list):
            return value
    for key in ("data", "result"):
        nested = data.get(key)
        if isinstance(nested, dict):
            found = _extract_video_list(nested)
            if found:
                return found
    return []


def _extract_cursor(data: Any) -> Any:
    if not isinstance(data, dict):
        return None
    for key in ("cursor", "Cursor", "max_cursor", "MaxCursor", "next_cursor", "NextCursor"):
        value = data.get(key)
        if value not in (None, "", 0, "0"):
            return value
    for key in ("data", "result"):
        nested = data.get(key)
        if isinstance(nested, dict):
            value = _extract_cursor(nested)
            if value is not None:
                return value
    return None


def _extract_has_more(data: Any) -> Optional[bool]:
    if not isinstance(data, dict):
        return None
    for key in ("has_more", "HasMore", "hasMore"):
        if key in data and data[key] is not None:
            return bool(data[key])
    for key in ("data", "result"):
        nested = data.get(key)
        if isinstance(nested, dict):
            value = _extract_has_more(nested)
            if value is not None:
                return value
    return None


def _normalize_video_item(item: Any) -> Dict[str, Any]:
    if not isinstance(item, dict):
        return {"video_id": "", "title": "", "published_at_ms": None, "published_at": None, "raw": item}
    video_id = (
        item.get("aweme_id")
        or item.get("item_id")
        or item.get("id")
        or item.get("video_id")
        or item.get("AwemeId")
        or item.get("ItemId")
    )
    title = (
        item.get("desc")
        or item.get("title")
        or item.get("description")
        or item.get("Desc")
        or item.get("Title")
        or ""
    )
    raw_time = (
        item.get("create_time")
        or item.get("publish_time")
        or item.get("CreateTime")
        or item.get("PublishTime")
        or item.get("createTime")
        or item.get("published_at")
        or item.get("published_at_ms")
    )
    published_ms = _normalize_ts_ms(raw_time)
    return {
        "video_id": str(video_id) if video_id is not None else "",
        "title": str(title) if title is not None else "",
        "published_at_ms": published_ms,
        "published_at": _to_iso(published_ms),
        "raw": item,
    }


def _result_mapping(value: Any) -> Dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if dataclasses.is_dataclass(value):
        return dataclasses.asdict(value)
    if hasattr(value, "__dict__"):
        return dict(vars(value))
    if isinstance(value, bool):
        return {"matched": value}
    return {}


def _normalize_legacy_result(value: Any, *, default_title: Optional[str] = None) -> Dict[str, Any]:
    result = _result_mapping(value)
    if not result:
        result = {"matched": bool(value)}
    if "matched" not in result:
        result["matched"] = bool(result.get("ok"))
    result.setdefault("video_id", None)
    result.setdefault("title", default_title)
    result.setdefault("published_at", None)
    if not result.get("via"):
        result["via"] = "legacy"
    return result


def _published_ms_of(result: Mapping[str, Any]) -> Optional[int]:
    for key in ("published_at_ms", "publish_time_ms", "published_at", "publish_time", "time"):
        if key in result:
            value = _normalize_ts_ms(result.get(key))
            if value is not None:
                return value
    return None


def _compare_shadow(legacy: Mapping[str, Any], cli: Mapping[str, Any]) -> Dict[str, Any]:
    legacy_matched = bool(legacy.get("matched"))
    cli_matched = bool(cli.get("matched"))
    diff_fields: List[str] = []
    if legacy_matched != cli_matched:
        diff_fields.append("matched")
    if legacy_matched and cli_matched:
        legacy_id = legacy.get("video_id")
        cli_id = cli.get("video_id")
        if legacy_id and cli_id and str(legacy_id) != str(cli_id):
            diff_fields.append("video_id")
        legacy_title = str(legacy.get("title") or "")
        cli_title = str(cli.get("title") or "")
        if legacy_title and cli_title and not _title_matches(legacy_title, cli_title):
            diff_fields.append("title")
        legacy_ms = _published_ms_of(legacy)
        cli_ms = _published_ms_of(cli)
        if legacy_ms is not None and cli_ms is not None:
            if abs(legacy_ms - cli_ms) > 10 * 60 * 1000:
                diff_fields.append("published_at")
    return {
        "match": not diff_fields,
        "diff_fields": diff_fields,
        "legacy_matched": legacy_matched,
        "cli_matched": cli_matched,
    }


# ---------------------------------------------------------------------------
# Switch table and target
# ---------------------------------------------------------------------------


class SwitchTable:
    """Per customer / device / platform switch.

    Global default is ``off``.  The unconfigured default table whitelists only
    customer machine A's Douyin channel to ``shadow``.
    """

    def __init__(
        self,
        default_mode: str = DEFAULT_MODE,
        switches: Optional[Mapping[str, Any]] = None,
        *,
        global_mode: Optional[str] = None,
    ) -> None:
        self.default_mode = _validate_mode(default_mode)
        self.global_mode = _validate_mode(global_mode) if global_mode else None
        if switches is None:
            self.switches: Dict[str, Any] = copy.deepcopy(DEFAULT_SWITCHES)
        else:
            self.switches = copy.deepcopy(dict(switches))
        self._lock = threading.RLock()

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "SwitchTable":
        default_mode = data.get("default_mode") or data.get("mode") or DEFAULT_MODE
        switches = data.get("switches") if isinstance(data.get("switches"), Mapping) else None
        global_mode = data.get("global_mode")
        return cls(
            default_mode=str(default_mode),
            switches=switches,
            global_mode=str(global_mode) if global_mode else None,
        )

    @classmethod
    def from_file(cls, path: str | os.PathLike[str]) -> "SwitchTable":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("DyCli switch config must be a JSON object")
        return cls.from_mapping(raw)

    def mode_for(self, customer_id: str, device_id: str, platform: str) -> str:
        normalized_platform = normalize_platform(platform)
        if normalized_platform != "douyin":
            return "off"
        if self.global_mode:
            return self.global_mode
        lookup = [
            (customer_id, device_id, "douyin"),
            (customer_id, device_id, "*"),
            (customer_id, "*", "douyin"),
            (customer_id, "*", "*"),
            ("*", "*", "douyin"),
            ("*", "*", "*"),
        ]
        with self._lock:
            switches = self.switches
        for customer_key, device_key, platform_key in lookup:
            if customer_key not in switches:
                continue
            customer_node = switches.get(customer_key)
            if isinstance(customer_node, str):
                if device_key == "*" and platform_key in ("douyin", "*"):
                    return _validate_mode(customer_node)
                continue
            if not isinstance(customer_node, Mapping):
                continue
            device_node = customer_node.get(device_key)
            if isinstance(device_node, str):
                if platform_key in ("douyin", "*"):
                    return _validate_mode(device_node)
                continue
            if not isinstance(device_node, Mapping):
                continue
            value = device_node.get(platform_key)
            if isinstance(value, str):
                return _validate_mode(value)
        return self.default_mode

    def set_mode(self, customer_id: str, device_id: str, platform: str, mode: str) -> None:
        normalized_mode = _validate_mode(mode)
        normalized_platform = normalize_platform(platform)
        with self._lock:
            customer_node = self.switches.setdefault(customer_id, {})
            if not isinstance(customer_node, dict):
                customer_node = {}
                self.switches[customer_id] = customer_node
            device_node = customer_node.setdefault(device_id, {})
            if not isinstance(device_node, dict):
                device_node = {}
                customer_node[device_id] = device_node
            device_node[normalized_platform] = normalized_mode

    def to_mapping(self) -> Dict[str, Any]:
        with self._lock:
            payload: Dict[str, Any] = {
                "default_mode": self.default_mode,
                "switches": copy.deepcopy(self.switches),
            }
            if self.global_mode:
                payload["global_mode"] = self.global_mode
            return payload


@dataclasses.dataclass(frozen=True)
class RemoteTarget:
    customer_id: str = DEFAULT_CUSTOMER_ID
    device_id: str = DEFAULT_DEVICE_ID
    local_appdata: str = DEFAULT_LOCAL_APPDATA
    platform: str = "douyin"


# ---------------------------------------------------------------------------
# Remote transport
# ---------------------------------------------------------------------------


class SubprocessRemoteTransport:
    """Invoke the production publish_control/remote_pc.py as a subprocess.

    Every operation is bounded by ``MAX_REMOTE_TIMEOUT_S``.  Failures are
    returned as structured dicts rather than raised so the provider can
    degrade to the legacy path.  Online checks are zero-queue HTTP GETs and
    never call ``remote_pc.py ping``.
    """

    def __init__(
        self,
        remote_pc_path: Optional[str | os.PathLike[str]] = None,
        *,
        python_executable: Optional[str] = None,
        base_url: Optional[str] = None,
        admin_token: Optional[str] = None,
        env_file: Optional[str | os.PathLike[str]] = None,
        control_plane_client: Optional[ControlPlaneClient] = None,
        control_db_path: Optional[str | os.PathLike[str]] = None,
    ) -> None:
        if remote_pc_path:
            self.remote_pc_path = Path(remote_pc_path).expanduser()
        else:
            self.remote_pc_path = PRODUCTION_REMOTE_PC
        self.python_executable = python_executable or sys.executable or "python3"
        self.control_plane = control_plane_client or ControlPlaneClient(
            base_url=base_url,
            token=admin_token,
            env_file=env_file,
            remote_pc_path=self.remote_pc_path,
            control_db_path=control_db_path,
        )

    def _clamp(self, timeout: Optional[int], default: int) -> int:
        try:
            value = int(timeout) if timeout is not None else int(default)
        except (TypeError, ValueError):
            value = int(default)
        return max(1, min(value, MAX_REMOTE_TIMEOUT_S))

    def _run_raw(
        self,
        target: RemoteTarget,
        subcommand: str,
        extra_args: Sequence[str],
        timeout: int,
    ) -> Dict[str, Any]:
        op_timeout = self._clamp(timeout, DEFAULT_EXEC_TIMEOUT_S)
        outer_timeout = min(MAX_REMOTE_TIMEOUT_S + 5, op_timeout + 5)
        if not self.remote_pc_path.is_file():
            return {
                "ok": False,
                "error": f"remote_pc.py not found: {self.remote_pc_path}",
                "code": "REMOTE_PC_NOT_FOUND",
                "exit_code": 127,
            }
        cmd = [
            self.python_executable,
            str(self.remote_pc_path),
            subcommand,
            "--customer",
            target.customer_id,
            "--device",
            target.device_id,
            "--timeout",
            str(op_timeout),
            *extra_args,
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=outer_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout
            stderr = exc.stderr
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", errors="replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
            stdout_text = str(stdout or "")
            stderr_text = str(stderr or "")
            timeout_result: Dict[str, Any] = {
                "ok": False,
                "error": "remote_pc subprocess timed out",
                "code": "REMOTE_PC_TIMEOUT",
                "timed_out": True,
                "exit_code": 124,
                "stdout": stdout_text,
                "stderr": stderr_text,
            }
            op_id = _extract_op_id(_load_json_text(stdout_text))
            if not op_id:
                match = _TRUNCATED_OPID_RE.search(stdout_text[:4000])
                if match:
                    op_id = match.group(1)
            if op_id:
                timeout_result["op_id"] = op_id
            return timeout_result
        except OSError as exc:
            return {
                "ok": False,
                "error": f"remote_pc launch failed: {exc}",
                "code": "REMOTE_PC_LAUNCH_FAILED",
                "exit_code": 127,
                "stdout": "",
                "stderr": "",
            }
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout or "",
            "stderr": proc.stderr or "",
        }

    def _run(
        self,
        target: RemoteTarget,
        subcommand: str,
        extra_args: Sequence[str],
        timeout: int,
    ) -> Dict[str, Any]:
        raw_result = self._run_raw(target, subcommand, extra_args, timeout)
        if "returncode" not in raw_result:
            return raw_result
        returncode = int(raw_result.get("returncode") or 0)
        stdout = str(raw_result.get("stdout") or "")
        stderr = str(raw_result.get("stderr") or "").strip()
        truncated = _truncated_failure_payload(stdout)
        if truncated is not None:
            truncated.update(
                {
                    "ok": False,
                    "raw": stdout[:4000].strip(),
                    "exit_code": returncode,
                    "stderr": stderr,
                    "error_code": truncated.get("code"),
                }
            )
            if truncated.get("status") in ("timeout", "timed_out"):
                truncated["timed_out"] = True
            return truncated
        parsed = _load_json_text(stdout)
        if not isinstance(parsed, dict):
            if returncode != 0:
                return {
                    "ok": False,
                    "raw": stdout.strip(),
                    "error": stderr or stdout.strip() or f"remote_pc exited with {returncode}",
                    "code": "REMOTE_PC_FAILED",
                    "exit_code": returncode,
                    "stderr": stderr,
                }
            return {
                "ok": True,
                "raw": stdout.strip(),
                "exit_code": 0,
                "stderr": stderr,
            }

        result = dict(parsed)
        status = _normalized_status(result.get("status"))
        if returncode != 0:
            ok = False
        elif status in _FAILURE_STATUSES:
            ok = False
        elif status in _SUCCESS_STATUSES:
            ok = True
        elif status:
            # Production remote_pc.py can exit 0 while reporting a failure in
            # the status field.  Never treat an unknown non-empty status as
            # success.
            ok = False
        elif isinstance(result.get("ok"), bool):
            ok = bool(result["ok"])
        else:
            ok = True
        result["ok"] = ok
        result["exit_code"] = result.get("exit_code", returncode)
        if status:
            result["status"] = status
        if status in ("timeout", "timed_out"):
            result["timed_out"] = True
        if stderr:
            result.setdefault("stderr", stderr)
        op_id = _extract_op_id(result)
        if op_id and not result.get("op_id"):
            result["op_id"] = op_id
        logid = _extract_logid(result)
        if logid:
            result.setdefault("logid", logid)
        if not ok:
            parsed_code, parsed_message = _extract_error(result)
            code = parsed_code or (
                _find_first_key(result, ("code", "error_code")) if isinstance(result, dict) else None
            )
            if not code:
                if status:
                    code = f"REMOTE_STATUS_{status.upper()}"
                elif returncode:
                    code = f"REMOTE_EXIT_{returncode}"
                else:
                    code = "REMOTE_PC_FAILED"
            result.setdefault("code", str(code))
            result.setdefault("error_code", str(code))
            if not result.get("error"):
                error_value = (
                    parsed_message
                    or result.get("message")
                    or stderr
                    or f"remote_pc status={status or returncode}"
                )
                result["error"] = str(error_value)
        return result

    def check_online(self, target: RemoteTarget, timeout: int = DEFAULT_ONLINE_TIMEOUT_S) -> Dict[str, Any]:
        return self.control_plane.check_device_online(
            target.customer_id,
            target.device_id,
            timeout=self._clamp(timeout, DEFAULT_ONLINE_TIMEOUT_S),
        )

    def check_pending_ops(self, target: RemoteTarget, timeout: float = 2.0) -> Dict[str, Any]:
        checker = getattr(self.control_plane, "check_pending_dy_cli_ops", None)
        if not callable(checker):
            return {
                "ok": False,
                "available": False,
                "pending": False,
                "source": "control_db",
                "code": "REMOTE_OPS_QUERY_UNAVAILABLE",
                "error": "control plane client does not expose remote_ops lookup",
            }
        return checker(target.customer_id, target.device_id, timeout=timeout)

    def exec(self, target: RemoteTarget, command: str, timeout: int = DEFAULT_EXEC_TIMEOUT_S) -> Dict[str, Any]:
        return self._run(
            target,
            "exec",
            ["--", command],
            self._clamp(timeout, DEFAULT_EXEC_TIMEOUT_S),
        )

    def write_file(
        self,
        target: RemoteTarget,
        remote_path: str,
        local_path: str | os.PathLike[str],
        timeout: int = DEFAULT_EXEC_TIMEOUT_S,
    ) -> Dict[str, Any]:
        return self._run(
            target,
            "write",
            ["--path", remote_path, "--file", str(local_path)],
            self._clamp(timeout, DEFAULT_EXEC_TIMEOUT_S),
        )

    def read_text(
        self,
        target: RemoteTarget,
        remote_path: str,
        timeout: int = DEFAULT_READ_TIMEOUT_S,
    ) -> str:
        op_timeout = self._clamp(timeout, DEFAULT_READ_TIMEOUT_S)
        raw_result = self._run_raw(target, "read", ["--path", remote_path], op_timeout)
        if "returncode" not in raw_result:
            raise RemoteTransportError(
                str(raw_result.get("error") or "remote read failed"),
                code=str(raw_result.get("code") or "REMOTE_READ_FAILED"),
                logid=raw_result.get("logid"),
                status=raw_result.get("status"),
                op_id=_extract_op_id(raw_result),
                details=raw_result,
            )
        returncode = int(raw_result.get("returncode") or 0)
        raw_stdout = str(raw_result.get("stdout") or "")
        failure_payload = _load_json_text(raw_stdout)
        if returncode != 0:
            failure_code: Optional[str] = None
            failure_message: Optional[str] = None
            failure_status: Optional[str] = None
            failure_logid: Optional[str] = None
            if isinstance(failure_payload, dict):
                failure_code, failure_message = _extract_error(failure_payload)
                failure_status = _normalized_status(failure_payload.get("status")) or None
                failure_logid = _extract_logid(failure_payload)
            failure_op_id = (
                _extract_op_id(failure_payload)
                if isinstance(failure_payload, dict)
                else None
            ) or _extract_op_id(raw_result)
            message = (
                failure_message
                or raw_result.get("error")
                or raw_result.get("stderr")
                or "remote read failed"
            )
            raise RemoteTransportError(
                str(message),
                code=str(
                    failure_code
                    or raw_result.get("code")
                    or raw_result.get("error_code")
                    or "REMOTE_READ_FAILED"
                ),
                logid=failure_logid or raw_result.get("logid"),
                status=failure_status,
                op_id=failure_op_id,
                details=raw_result,
            )
        text = raw_stdout.lstrip("\ufeff")
        if not text.strip():
            raise RemoteTransportError(
                "remote read returned no content",
                code="REMOTE_READ_EMPTY",
                details=raw_result,
            )
        truncated = _truncated_failure_payload(text)
        if truncated is not None:
            raise RemoteTransportError(
                str(truncated.get("error") or "remote read returned truncated failure JSON"),
                code=str(truncated.get("code") or "REMOTE_READ_TRUNCATED"),
                logid=truncated.get("logid") or raw_result.get("logid"),
                status=truncated.get("status"),
                op_id=truncated.get("op_id") or _extract_op_id(raw_result),
                details=truncated,
            )
        parsed = _load_json_text(text)
        if isinstance(parsed, dict):
            status = _normalized_status(parsed.get("status"))
            file_markers = {
                "cli_ok",
                "command_args",
                "result_path",
                "parsed",
                "timed_out",
                "fetched_at",
                "timeout_sec",
                "cli_path",
            }
            looks_like_result_file = any(key in parsed for key in file_markers) or (
                {"exit_code", "stdout", "stderr"}.issubset(parsed.keys()) and not status
            )
            if not looks_like_result_file:
                if status in _FAILURE_STATUSES:
                    code, message = _extract_error(parsed)
                    raise RemoteTransportError(
                        str(message or parsed.get("error") or f"remote read status={status}"),
                        code=str(code or parsed.get("code") or f"REMOTE_READ_{status.upper()}"),
                        logid=_extract_logid(parsed),
                        status=status,
                        op_id=_extract_op_id(parsed) or _extract_op_id(raw_result),
                        details=parsed,
                    )
                if status in _SUCCESS_STATUSES or parsed.get("ok") is True:
                    if isinstance(parsed.get("content"), str):
                        return parsed["content"].lstrip("\ufeff")
                    if isinstance(parsed.get("content_b64"), str):
                        return base64.b64decode(parsed["content_b64"]).decode(
                            "utf-8", errors="replace"
                        ).lstrip("\ufeff")
                    if status in _SUCCESS_STATUSES and isinstance(parsed.get("stdout"), str):
                        return parsed["stdout"].lstrip("\ufeff")
                    if status in _SUCCESS_STATUSES and isinstance(parsed.get("data"), str):
                        return parsed["data"].lstrip("\ufeff")
        # Production remote_pc.py read writes the file content directly to stdout.
        # A JSON result file (including ok=false CLI envelopes) must be returned
        # verbatim so the caller can preserve error codes and LogIDs.
        return text


# ---------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------


class DyCliProvider:
    """Server-side adapter with ``probe`` / ``list_videos`` / ``get_text`` / ``readback``."""

    def __init__(
        self,
        transport: Optional[Any] = None,
        *,
        remote_pc_path: Optional[str | os.PathLike[str]] = None,
        remote_pc_python: Optional[str] = None,
        control_db_path: Optional[str | os.PathLike[str]] = None,
        pending_ops_checker: Optional[Callable[[RemoteTarget], Any]] = None,
        default_customer_id: str = DEFAULT_CUSTOMER_ID,
        default_device_id: str = DEFAULT_DEVICE_ID,
        default_local_appdata: str = DEFAULT_LOCAL_APPDATA,
        expected_version: str = EXPECTED_CLI_VERSION,
        switch_table: Optional[SwitchTable] = None,
        mode: Optional[str] = None,
        probe_cache_ttl_s: float = 30.0,
        online_cache_ttl_s: float = 15.0,
        text_cache_ttl_s: float = 24 * 3600.0,
        text_cache_path: Optional[str] = None,
        metrics_path: Optional[str] = None,
        exec_timeout_s: int = DEFAULT_EXEC_TIMEOUT_S,
        probe_command_timeout_s: int = DEFAULT_PROBE_COMMAND_TIMEOUT_S,
        read_timeout_s: int = DEFAULT_READ_TIMEOUT_S,
        online_timeout_s: int = DEFAULT_ONLINE_TIMEOUT_S,
        shadow_wait_timeout_s: float = DEFAULT_SHADOW_WAIT_S,
        primary_budget_s: float = PRIMARY_READBACK_BUDGET_S,
        readback_window_before_ms: int = READBACK_WINDOW_BEFORE_MS,
        readback_window_after_ms: int = READBACK_WINDOW_AFTER_MS,
        readback_count: int = READBACK_COUNT,
        readback_max_pages: int = READBACK_MAX_PAGES,
    ) -> None:
        if transport is None:
            transport = SubprocessRemoteTransport(
                remote_pc_path=remote_pc_path,
                python_executable=remote_pc_python,
                control_db_path=control_db_path,
            )
        self.transport = transport
        self.pending_ops_checker = pending_ops_checker
        self.default_customer_id = default_customer_id
        self.default_device_id = default_device_id
        self.default_local_appdata = default_local_appdata
        self.expected_version = str(expected_version).lstrip("v").strip()
        self.switch_table = switch_table or self._switch_table_from_env(mode)
        self.probe_cache_ttl_s = float(probe_cache_ttl_s)
        self.online_cache_ttl_s = float(online_cache_ttl_s)
        self.text_cache_ttl_s = float(text_cache_ttl_s)
        self.text_cache_path = Path(text_cache_path) if text_cache_path else None
        self.metrics_path = Path(metrics_path) if metrics_path else None
        self.exec_timeout_s = self._clamp_timeout(exec_timeout_s, DEFAULT_EXEC_TIMEOUT_S)
        self.probe_command_timeout_s = self._clamp_timeout(
            probe_command_timeout_s, DEFAULT_PROBE_COMMAND_TIMEOUT_S
        )
        self.read_timeout_s = self._clamp_timeout(read_timeout_s, DEFAULT_READ_TIMEOUT_S)
        self.online_timeout_s = self._clamp_timeout(online_timeout_s, DEFAULT_ONLINE_TIMEOUT_S)
        self.shadow_wait_timeout_s = max(0.0, float(shadow_wait_timeout_s))
        self.primary_budget_s = max(
            1.0, min(float(primary_budget_s), MAX_PRIMARY_READBACK_BUDGET_S)
        )
        self.readback_window_before_ms = max(0, int(readback_window_before_ms))
        self.readback_window_after_ms = max(0, int(readback_window_after_ms))
        self.readback_count = max(1, min(30, int(readback_count)))
        self.readback_max_pages = max(1, int(readback_max_pages))

        self._lock = threading.RLock()
        self._probe_cache: Dict[Tuple[str, str, str], Tuple[float, Dict[str, Any]]] = {}
        self._online_cache: Dict[Tuple[str, str], Tuple[float, bool]] = {}
        self._last_online: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._local_appdata_cache: Dict[Tuple[str, str], Tuple[float, str]] = {}
        self._text_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._metrics: Dict[str, int] = {}
        self._inflight: Dict[Tuple[str, str], _AsyncResult] = {}
        self._bg_threads: List[threading.Thread] = []
        self._last_pending_ops: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._needs_reconcile_ops: List[Dict[str, Any]] = []
        self._load_text_cache()

    @staticmethod
    def _switch_table_from_env(mode: Optional[str]) -> SwitchTable:
        config_path = os.environ.get("PUBLISH_CONTROL_DY_CLI_CONFIG") or os.environ.get(
            "DY_CLI_CONFIG"
        )
        if config_path and Path(config_path).is_file():
            table = SwitchTable.from_file(config_path)
        else:
            table = SwitchTable(default_mode=DEFAULT_MODE)
        explicit_global = (
            mode
            or os.environ.get("PUBLISH_CONTROL_DY_CLI_MODE")
            or os.environ.get("DY_CLI_MODE")
        )
        if explicit_global:
            table.global_mode = _validate_mode(explicit_global)
        return table

    # -- switch handling -------------------------------------------------

    def mode_for(self, device: Any = None, platform: Optional[str] = None) -> str:
        if isinstance(device, Mapping):
            customer_id = device.get("customer_id") or device.get("customer")
            device_value = device.get("device_id") or device.get("device")
            if isinstance(device_value, Mapping):
                device_value = (
                    device_value.get("device_id")
                    or device_value.get("deviceId")
                    or device_value.get("id")
                )
            if not customer_id or not device_value:
                return "off"
        target = self._resolve_target(device, default_platform=platform or "douyin")
        return self.switch_table.mode_for(target.customer_id, target.device_id, target.platform)

    def set_mode(self, mode: str, device: Any = None, platform: Optional[str] = None) -> None:
        target = self._resolve_target(device, default_platform=platform or "douyin")
        self.switch_table.set_mode(target.customer_id, target.device_id, target.platform, mode)

    # -- target / timeout helpers ---------------------------------------

    def _resolve_target(self, device: Any = None, default_platform: str = "douyin") -> RemoteTarget:
        if isinstance(device, RemoteTarget):
            target = device
        elif isinstance(device, Mapping):
            nested_device = device.get("device")
            merged: Dict[str, Any] = {}
            if isinstance(nested_device, Mapping):
                merged.update(nested_device)
            merged.update(device)
            device_id_value = merged.get("device_id")
            if not device_id_value and isinstance(nested_device, (str, int)):
                device_id_value = nested_device
            target = RemoteTarget(
                customer_id=str(
                    merged.get("customer_id")
                    or merged.get("customer")
                    or self.default_customer_id
                ),
                device_id=str(
                    device_id_value
                    or (nested_device.get("device_id") if isinstance(nested_device, Mapping) else None)
                    or self.default_device_id
                ),
                local_appdata=str(
                    merged.get("local_appdata")
                    or merged.get("local_app_data")
                    or self.default_local_appdata
                    or ""
                ),
                platform=str(
                    merged.get("platform") or merged.get("channel") or default_platform
                ),
            )
        elif isinstance(device, str) and device.strip():
            target = RemoteTarget(
                customer_id=self.default_customer_id,
                device_id=device.strip(),
                local_appdata=self.default_local_appdata,
                platform=default_platform,
            )
        else:
            target = RemoteTarget(
                customer_id=self.default_customer_id,
                device_id=self.default_device_id,
                local_appdata=self.default_local_appdata,
                platform=default_platform,
            )
        if not target.device_id:
            raise ValueError("device_id is required")
        return target

    @staticmethod
    def _clamp_timeout(timeout: Optional[int], default: int) -> int:
        try:
            value = int(timeout) if timeout is not None else int(default)
        except (TypeError, ValueError):
            value = int(default)
        return max(1, min(value, MAX_REMOTE_TIMEOUT_S))

    # -- caches ----------------------------------------------------------

    def _cache_get(
        self, store: Dict[Any, Tuple[float, Any]], key: Any
    ) -> Any:
        now = time.monotonic()
        with self._lock:
            entry = store.get(key)
            if not entry:
                return None
            expires_at, value = entry
            if expires_at <= now:
                store.pop(key, None)
                return None
            return copy.deepcopy(value)

    def _cache_set(
        self,
        store: Dict[Any, Tuple[float, Any]],
        key: Any,
        value: Any,
        ttl_s: float,
    ) -> None:
        if ttl_s <= 0:
            return
        with self._lock:
            if len(store) > 1000:
                now = time.monotonic()
                for stale_key in [k for k, (exp, _) in store.items() if exp <= now]:
                    store.pop(stale_key, None)
                if len(store) > 1000:
                    oldest = min(store.items(), key=lambda item: item[1][0])[0]
                    store.pop(oldest, None)
            store[key] = (time.monotonic() + ttl_s, copy.deepcopy(value))

    def _load_text_cache(self) -> None:
        if not self.text_cache_path or not self.text_cache_path.is_file():
            return
        try:
            raw = json.loads(self.text_cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        now_wall = time.time()
        for key, entry in raw.items():
            if not isinstance(entry, dict):
                continue
            expires_wall = float(entry.get("expires_at") or 0)
            value = entry.get("value")
            if expires_wall > now_wall and isinstance(value, dict):
                ttl_remaining = max(1.0, expires_wall - now_wall)
                self._text_cache[str(key)] = (time.monotonic() + ttl_remaining, value)

    def _persist_text_cache(self) -> None:
        if not self.text_cache_path:
            return
        now_mono = time.monotonic()
        now_wall = time.time()
        safe_keys = ("text", "source", "ok", "logid", "fetched_at", "video_id")
        with self._lock:
            payload = {
                key: {
                    "expires_at": now_wall + max(0.0, entry[0] - now_mono),
                    "value": {
                        safe_key: entry[1].get(safe_key)
                        for safe_key in safe_keys
                        if isinstance(entry[1], dict) and safe_key in entry[1]
                    },
                }
                for key, entry in self._text_cache.items()
                if entry[0] > now_mono and isinstance(entry[1], dict)
            }
        try:
            self.text_cache_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=self.text_cache_path.name + ".",
                suffix=".tmp",
                dir=str(self.text_cache_path.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
                os.replace(tmp_name, self.text_cache_path)
            finally:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
        except OSError:
            LOGGER.debug("failed to persist DyCli text cache", exc_info=True)

    # -- metrics ---------------------------------------------------------

    def _record_metric(
        self,
        op: str,
        *,
        target: Optional[RemoteTarget] = None,
        **fields: Any,
    ) -> None:
        with self._lock:
            self._metrics[op] = self._metrics.get(op, 0) + 1
            if fields.get("ok") is True:
                self._metrics[f"{op}_ok"] = self._metrics.get(f"{op}_ok", 0) + 1
            elif fields.get("ok") is False:
                self._metrics[f"{op}_fail"] = self._metrics.get(f"{op}_fail", 0) + 1
            if fields.get("cache_hit"):
                self._metrics[f"{op}_cache_hit"] = self._metrics.get(f"{op}_cache_hit", 0) + 1
            if fields.get("shadow_diff"):
                self._metrics["shadow_diff"] = self._metrics.get("shadow_diff", 0) + 1
        if not self.metrics_path:
            return
        row: Dict[str, Any] = {"ts": utc_now_iso(), "op": op}
        if target is not None:
            row.update(
                {
                    "customer_id": target.customer_id,
                    "device_id": target.device_id,
                    "platform": normalize_platform(target.platform),
                }
            )
        row.update(fields)
        try:
            self.metrics_path.parent.mkdir(parents=True, exist_ok=True)
            with self.metrics_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        except OSError:
            LOGGER.debug("failed to write DyCli metric", exc_info=True)

    def metrics_snapshot(self) -> Dict[str, int]:
        with self._lock:
            return dict(self._metrics)

    # -- online / CLI invocation ----------------------------------------

    @staticmethod
    def _interpret_online(result: Any) -> bool:
        if not isinstance(result, Mapping):
            return False
        if result.get("authenticated") is False or result.get("reachable") is False:
            return False
        online: Optional[bool] = None
        for key in ("online", "agent_online", "is_online"):
            if key in result and result[key] is not None:
                online = bool(result[key])
                break
        if online is None:
            status = _normalized_status(result.get("status"))
            if status in ("online", "active", "connected"):
                online = True
            elif status in ("offline", "disconnected", "inactive", "unknown"):
                online = False
            else:
                online = result.get("ok") is True
        if online:
            for container in (result, result.get("device"), result.get("data")):
                tightened = _last_seen_online_from_container(container)
                if tightened is not None:
                    return tightened
        return bool(online)

    def _is_online(
        self,
        target: RemoteTarget,
        *,
        force: bool = False,
        timeout: Optional[int] = None,
    ) -> bool:
        key = (target.customer_id, target.device_id)
        if not force:
            cached = self._cache_get(self._online_cache, key)
            if cached is not None:
                return bool(cached)
        online_timeout = self._clamp_timeout(
            timeout if timeout is not None else self.online_timeout_s,
            self.online_timeout_s,
        )
        checker = getattr(self.transport, "check_online", None)
        if not callable(checker):
            result: Any = {
                "ok": False,
                "online": False,
                "reachable": False,
                "code": "ONLINE_CHECK_UNAVAILABLE",
                "error": "transport does not expose a zero-queue online check",
            }
        else:
            try:
                result = checker(target, timeout=online_timeout)
            except Exception as exc:  # degrade, never break the publish path
                LOGGER.debug("DyCli online lookup failed: %s", exc)
                result = {
                    "ok": False,
                    "online": False,
                    "reachable": False,
                    "error": str(exc),
                }
        online = self._interpret_online(result)
        if isinstance(result, Mapping):
            last_online = copy.deepcopy(dict(result))
        else:
            last_online = {"ok": False, "online": False, "error": str(result)}
        if online:
            last_online["ok"] = True
            last_online["online"] = True
        else:
            last_online["ok"] = False
            last_online["online"] = False
            if _normalized_status(last_online.get("status")) in (
                "",
                "online",
                "active",
                "connected",
                "ok",
            ):
                last_online["status"] = "offline"
            if not last_online.get("code"):
                last_online["code"] = "AGENT_OFFLINE"
            if not last_online.get("error"):
                last_online["error"] = (
                    "customer device is offline or last_seen is older than "
                    f"{int(DEVICE_ONLINE_SECONDS)}s"
                )
        with self._lock:
            self._last_online[key] = last_online
        appdata = _extract_local_appdata_from_record(last_online)
        if appdata:
            self._cache_set(
                self._local_appdata_cache,
                key,
                appdata,
                LOCAL_APPDATA_CACHE_TTL_S,
            )
        ttl = self.online_cache_ttl_s if online else min(5.0, self.online_cache_ttl_s)
        if online and isinstance(result, Mapping):
            for container in (result, result.get("device"), result.get("data")):
                age_s = _last_seen_age_seconds(container)
                if age_s is not None:
                    ttl = min(ttl, max(0.25, DEVICE_ONLINE_SECONDS - age_s))
                    break
        self._cache_set(self._online_cache, key, online, ttl)
        return online

    def _online_details(self, target: RemoteTarget) -> Dict[str, Any]:
        key = (target.customer_id, target.device_id)
        with self._lock:
            value = self._last_online.get(key)
            return copy.deepcopy(value) if isinstance(value, dict) else {}

    def check_online(
        self,
        device: Any = None,
        *,
        force: bool = True,
        timeout: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Return zero-queue online state for a device from the control plane."""

        target = self._resolve_target(device)
        online = self._is_online(target, force=force, timeout=timeout)
        info = self._online_details(target) or {
            "customer_id": target.customer_id,
            "device_id": target.device_id,
        }
        info["ok"] = bool(online)
        info["online"] = bool(online)
        info.setdefault("customer_id", target.customer_id)
        info.setdefault("device_id", target.device_id)
        return info

    @staticmethod
    def _deadline_remaining(deadline: Optional[float]) -> Optional[float]:
        if deadline is None:
            return None
        return deadline - time.monotonic()

    def _target_key(self, target: RemoteTarget) -> Tuple[str, str]:
        return (target.customer_id, target.device_id)

    @staticmethod
    def _normalize_pending_ops_result(raw: Any) -> Dict[str, Any]:
        base: Dict[str, Any] = {
            "ok": False,
            "available": False,
            "pending": False,
            "count": 0,
            "op_ids": [],
            "ops": [],
            "source": "unavailable",
            "code": "REMOTE_OPS_QUERY_UNAVAILABLE",
            "error": None,
        }
        if isinstance(raw, bool):
            return {
                **base,
                "ok": True,
                "available": True,
                "pending": raw,
                "source": "checker",
                "code": None,
            }
        if isinstance(raw, (list, tuple, set)):
            ops = [dict(item) if isinstance(item, Mapping) else {"value": item} for item in raw]
            op_ids: List[str] = []
            for item in ops:
                candidate = item.get("op_id") or item.get("id")
                if candidate not in (None, "", False):
                    text = str(candidate)
                    if text not in op_ids:
                        op_ids.append(text)
            return {
                **base,
                "ok": True,
                "available": True,
                "pending": bool(ops),
                "count": len(ops),
                "op_ids": op_ids,
                "ops": ops[:20],
                "source": "checker",
                "code": None,
            }
        if not isinstance(raw, Mapping):
            return base
        available = raw.get("available")
        ok = raw.get("ok")
        if available is None:
            available = bool(ok) if ok is not None else True
        if ok is None:
            ok = bool(available)
        raw_op_ids = raw.get("op_ids")
        op_ids: List[str] = []
        if isinstance(raw_op_ids, (list, tuple, set)):
            for item in raw_op_ids:
                if item not in (None, "", False):
                    text = str(item)
                    if text not in op_ids:
                        op_ids.append(text)
        raw_ops = raw.get("ops")
        ops = list(raw_ops) if isinstance(raw_ops, (list, tuple)) else []
        pending = raw.get("pending")
        if pending is None:
            count_value = raw.get("count")
            pending = (
                bool(count_value)
                if isinstance(count_value, int)
                else bool(ops or op_ids)
            )
        normalized = dict(raw)
        normalized.update(
            {
                "ok": bool(ok),
                "available": bool(available),
                "pending": bool(available and pending),
                "count": int(raw.get("count") or len(ops) or len(op_ids)),
                "op_ids": op_ids,
                "ops": ops[:20],
                "source": raw.get("source") or "checker",
            }
        )
        normalized.setdefault("code", None if available else "REMOTE_OPS_QUERY_UNAVAILABLE")
        normalized.setdefault("error", None)
        return normalized

    def _pending_ops_for_target(self, target: RemoteTarget) -> Dict[str, Any]:
        key = self._target_key(target)
        raw: Any = None
        source = "unavailable"
        try:
            if callable(self.pending_ops_checker):
                raw = self.pending_ops_checker(target)
                source = "injected"
            else:
                transport_checker = getattr(self.transport, "check_pending_ops", None)
                if callable(transport_checker):
                    raw = transport_checker(target)
                    source = "transport"
            if raw is None and not callable(self.pending_ops_checker):
                control_plane = getattr(self.transport, "control_plane", None) or getattr(
                    self.transport, "control_plane_client", None
                )
                checker = getattr(control_plane, "check_pending_dy_cli_ops", None)
                if callable(checker):
                    raw = checker(target.customer_id, target.device_id, timeout=2.0)
                    source = "control_plane"
        except Exception as exc:
            LOGGER.debug("DyCli remote_ops pending lookup failed: %s", exc)
            raw = {
                "ok": False,
                "available": False,
                "pending": False,
                "error": str(exc),
                "code": "REMOTE_OPS_QUERY_FAILED",
                "source": source,
            }
        normalized = self._normalize_pending_ops_result(raw)
        if normalized.get("source") in (None, "", "unavailable") and source != "unavailable":
            normalized["source"] = source
        with self._lock:
            self._last_pending_ops[key] = copy.deepcopy(normalized)
        return normalized

    def pending_ops_snapshot(
        self, device: Any = None
    ) -> Dict[str, Any]:
        if device is None:
            with self._lock:
                return copy.deepcopy(self._last_pending_ops)
        target = self._resolve_target(device)
        with self._lock:
            return copy.deepcopy(self._last_pending_ops.get(self._target_key(target), {}))

    def _record_needs_reconcile(
        self,
        target: RemoteTarget,
        op_ids: Sequence[Any],
        *,
        reason: str,
        error_code: Optional[str] = None,
        source: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        normalized_ids: List[Optional[str]] = []
        for item in op_ids:
            if item not in (None, "", False):
                text = str(item)
                if text not in normalized_ids:
                    normalized_ids.append(text)
        if not normalized_ids:
            normalized_ids = [None]
        created: List[Dict[str, Any]] = []
        with self._lock:
            existing = {
                (entry.get("customer_id"), entry.get("device_id"), entry.get("op_id"))
                for entry in self._needs_reconcile_ops
            }
            for op_id in normalized_ids:
                identity = (target.customer_id, target.device_id, op_id)
                if identity in existing:
                    continue
                entry = {
                    "status": "needs_reconcile",
                    "op_id": op_id,
                    "customer_id": target.customer_id,
                    "device_id": target.device_id,
                    "platform": normalize_platform(target.platform),
                    "reason": reason,
                    "error_code": error_code,
                    "source": source,
                    "recorded_at": utc_now_iso(),
                }
                self._needs_reconcile_ops.append(entry)
                existing.add(identity)
                created.append(entry)
        for entry in created:
            LOGGER.warning(
                "dy_cli remote op needs reconciliation: customer=%s device=%s op_id=%s reason=%s",
                target.customer_id,
                target.device_id,
                entry.get("op_id"),
                reason,
            )
        if created:
            self._record_metric(
                "needs_reconcile",
                target=target,
                ok=False,
                reason=reason,
                error_code=error_code,
                op_id=created[0].get("op_id"),
                op_ids=[entry.get("op_id") for entry in created],
                source=source,
            )
        return copy.deepcopy(created)

    def needs_reconcile_ops(self) -> List[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._needs_reconcile_ops)

    @staticmethod
    def _op_metadata(*sources: Any) -> Dict[str, Any]:
        op_ids: List[str] = []
        needs_reconcile = False
        for source in sources:
            if not isinstance(source, Mapping):
                continue
            candidates: List[Any] = [source.get("op_id")]
            raw_ids = source.get("op_ids")
            if isinstance(raw_ids, (list, tuple, set)):
                candidates.extend(raw_ids)
            for candidate in candidates:
                if candidate in (None, "", False):
                    continue
                text = str(candidate)
                if text not in op_ids:
                    op_ids.append(text)
            if source.get("needs_reconcile"):
                needs_reconcile = True
        return {
            "op_id": op_ids[0] if op_ids else None,
            "op_ids": op_ids,
            "needs_reconcile": needs_reconcile,
        }

    def _start_cli_readback(
        self,
        target: RemoteTarget,
        title: str,
        published_at_ms: Optional[int],
        *,
        deadline: float,
    ) -> Tuple[_AsyncResult, bool]:
        """Start or reuse the single in-flight CLI readback for one device."""

        key = self._target_key(target)
        with self._lock:
            existing = self._inflight.get(key)
            if existing is not None and not existing.event.is_set():
                return existing, False
        pending_ops = self._pending_ops_for_target(target)
        if pending_ops.get("available") and pending_ops.get("pending"):
            skipped = _AsyncResult()
            skipped.result = self._no_match_result(
                via="dy_cli",
                mode="primary",
                title=title,
                reason="device_queue_busy",
                error="remote_ops still has queued/running dy_cli operations for this device",
                ok=False,
                pending=True,
                skipped_inflight=True,
                pending_ops=pending_ops,
            )
            skipped.event.set()
            return skipped, False
        with self._lock:
            existing = self._inflight.get(key)
            if existing is not None and not existing.event.is_set():
                return existing, False
            async_result = _AsyncResult()
            self._inflight[key] = async_result

        def worker() -> None:
            try:
                async_result.result = self._cli_readback(
                    target,
                    title,
                    published_at_ms,
                    deadline=deadline,
                )
            except BaseException as exc:  # surfaced to the waiting caller
                async_result.error = exc
            finally:
                async_result.event.set()
                with self._lock:
                    if self._inflight.get(key) is async_result:
                        self._inflight.pop(key, None)
                    try:
                        self._bg_threads.remove(thread)
                    except ValueError:
                        pass

        thread = threading.Thread(
            target=worker,
            name=f"dy-cli-readback-{target.customer_id}-{target.device_id[-8:]}",
            daemon=True,
        )
        with self._lock:
            self._bg_threads.append(thread)
        try:
            thread.start()
        except BaseException:
            with self._lock:
                if self._inflight.get(key) is async_result:
                    self._inflight.pop(key, None)
                try:
                    self._bg_threads.remove(thread)
                except ValueError:
                    pass
            raise
        return async_result, True

    def wait_for_background_tasks(self, timeout_s: float = 5.0) -> bool:
        """Join background shadow readbacks and verify no thread is left leaked."""

        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            with self._lock:
                threads = list(self._bg_threads)
            alive = [thread for thread in threads if thread.is_alive()]
            if not alive:
                with self._lock:
                    self._bg_threads = [t for t in self._bg_threads if t.is_alive()]
                return not self._bg_threads
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            for thread in alive:
                thread.join(timeout=min(0.1, remaining))

    def shutdown(self, *, wait: bool = True, timeout_s: Optional[float] = None) -> bool:
        """Wait for in-flight CLI readbacks and collect finished threads."""

        with self._lock:
            threads = list(self._bg_threads)
        if wait:
            deadline = (
                None
                if timeout_s is None
                else time.monotonic() + max(0.0, float(timeout_s))
            )
            for thread in threads:
                if deadline is None:
                    thread.join()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    thread.join(timeout=remaining)
        with self._lock:
            self._bg_threads = [thread for thread in self._bg_threads if thread.is_alive()]
            return not self._bg_threads

    def close(self) -> bool:
        return self.shutdown(wait=True)

    def __enter__(self) -> "DyCliProvider":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.shutdown(wait=True)
        return False

    def resolve_local_appdata(
        self,
        target: RemoteTarget,
        *,
        online_info: Optional[Mapping[str, Any]] = None,
        deadline: Optional[float] = None,
    ) -> Optional[str]:
        """Resolve ``%LOCALAPPDATA%`` from the customer machine, never a default profile."""

        if _is_valid_local_appdata(target.local_appdata):
            return str(target.local_appdata).strip()
        key = (target.customer_id, target.device_id)
        cached = self._cache_get(self._local_appdata_cache, key)
        if isinstance(cached, str) and _is_valid_local_appdata(cached):
            return cached
        for container in (online_info, self._online_details(target)):
            if isinstance(container, Mapping):
                candidate = _extract_local_appdata_from_record(container)
                if candidate:
                    self._cache_set(
                        self._local_appdata_cache,
                        key,
                        candidate,
                        LOCAL_APPDATA_CACHE_TTL_S,
                    )
                    return candidate
        remaining = self._deadline_remaining(deadline)
        if remaining is not None and remaining < MIN_EXEC_READ_BUDGET_S:
            return None
        online_timeout = 10 if remaining is None else max(1, min(10, int(remaining)))
        if not self._is_online(target, timeout=online_timeout):
            return None
        remaining = self._deadline_remaining(deadline)
        if remaining is not None and remaining < MIN_EXEC_READ_BUDGET_S:
            return None
        exec_timeout = 10 if remaining is None else max(1, min(10, int(remaining)))
        try:
            result = self.transport.exec(
                target, "cmd /c echo %LOCALAPPDATA%", timeout=exec_timeout
            )
        except Exception as exc:
            LOGGER.debug("failed to read LOCALAPPDATA from customer machine: %s", exc)
            return None
        if not isinstance(result, Mapping):
            return None
        status = _normalized_status(result.get("status"))
        if result.get("ok") is False or status in _FAILURE_STATUSES:
            return None
        text = _extract_command_stdout(result)
        parsed = _load_json_text(text)
        if isinstance(parsed, Mapping):
            text = _extract_command_stdout(parsed) or text
        candidate = _first_windows_path(text)
        if candidate:
            self._cache_set(
                self._local_appdata_cache,
                key,
                candidate,
                LOCAL_APPDATA_CACHE_TTL_S,
            )
            return candidate
        return None

    @staticmethod
    def _with_local_appdata(target: RemoteTarget, local_appdata: str) -> RemoteTarget:
        if target.local_appdata == local_appdata:
            return target
        return dataclasses.replace(target, local_appdata=local_appdata)

    def _invoke_cli(
        self,
        target: RemoteTarget,
        cli_args: Sequence[str],
        *,
        timeout: Optional[int] = None,
        deadline: Optional[float] = None,
        allow_auth_login: bool = False,
        display_qr: bool = False,
    ) -> Dict[str, Any]:
        started = time.monotonic()
        try:
            validated_args = validate_cli_args(
                cli_args, allow_auth_login=allow_auth_login
            )
        except ValueError as exc:
            return {
                "transport_ok": False,
                "timed_out": False,
                "exit_code": None,
                "cli_ok": False,
                "parsed": None,
                "stdout": "",
                "stderr": "",
                "error": str(exc),
                "error_code": "CLI_COMMAND_FORBIDDEN",
                "error_message": str(exc),
                "logid": None,
                "fetched_at": utc_now_iso(),
                "result_path": None,
                "command": None,
                "exec": None,
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
        remaining = self._deadline_remaining(deadline)
        if remaining is not None and remaining < MIN_EXEC_READ_BUDGET_S:
            error_message = "primary CLI readback budget exhausted before command"
            return {
                "transport_ok": False,
                "timed_out": True,
                "exit_code": None,
                "cli_ok": False,
                "parsed": None,
                "stdout": "",
                "stderr": "",
                "error": error_message,
                "error_code": "PRIMARY_BUDGET_EXHAUSTED",
                "error_message": error_message,
                "logid": None,
                "fetched_at": utc_now_iso(),
                "result_path": None,
                "command": None,
                "exec": None,
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
        local_appdata = self.resolve_local_appdata(target, deadline=deadline)
        if not local_appdata:
            remaining = self._deadline_remaining(deadline)
            if remaining is not None and remaining < MIN_EXEC_READ_BUDGET_S:
                error_message = "primary CLI readback budget exhausted before command"
                return {
                    "transport_ok": False,
                    "timed_out": True,
                    "exit_code": None,
                    "cli_ok": False,
                    "parsed": None,
                    "stdout": "",
                    "stderr": "",
                    "error": error_message,
                    "error_code": "PRIMARY_BUDGET_EXHAUSTED",
                    "error_message": error_message,
                    "logid": None,
                    "fetched_at": utc_now_iso(),
                    "result_path": None,
                    "command": None,
                    "exec": None,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                }
            error_message = "LOCALAPPDATA could not be resolved from the customer machine"
            return {
                "transport_ok": False,
                "timed_out": False,
                "exit_code": None,
                "cli_ok": False,
                "parsed": None,
                "stdout": "",
                "stderr": "",
                "error": error_message,
                "error_code": "LOCAL_APPDATA_UNRESOLVED",
                "error_message": error_message,
                "logid": None,
                "fetched_at": utc_now_iso(),
                "result_path": None,
                "command": None,
                "exec": None,
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
        target = self._with_local_appdata(target, local_appdata)
        op_timeout = self._clamp_timeout(timeout, self.exec_timeout_s)
        remaining = self._deadline_remaining(deadline)
        if remaining is not None:
            if remaining < MIN_EXEC_READ_BUDGET_S:
                error_message = "primary CLI readback budget too low for exec+read"
                return {
                    "transport_ok": False,
                    "timed_out": True,
                    "exit_code": None,
                    "cli_ok": False,
                    "parsed": None,
                    "stdout": "",
                    "stderr": "",
                    "error": error_message,
                    "error_code": "PRIMARY_BUDGET_EXHAUSTED",
                    "error_message": error_message,
                    "logid": None,
                    "fetched_at": utc_now_iso(),
                    "result_path": None,
                    "command": None,
                    "exec": None,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                }
            op_cap = int(remaining - 5)
            op_timeout = max(1, min(op_timeout, max(1, op_cap)))
        wrapper_timeout = max(1, min(MAX_REMOTE_TIMEOUT_S - 3, op_timeout - 3))
        stamp = f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
        result_path = _win_join(target.local_appdata, RESULTS_RELATIVE_DIR, f"cli_{stamp}.json")
        try:
            command = build_wrapper_command(
                target,
                validated_args,
                result_path,
                wrapper_timeout,
                allow_auth_login=allow_auth_login,
                display_qr=display_qr,
            )
        except ValueError as exc:
            return {
                "transport_ok": False,
                "timed_out": False,
                "exit_code": None,
                "cli_ok": False,
                "parsed": None,
                "stdout": "",
                "stderr": "",
                "error": f"invalid_wrapper_path: {exc}",
                "error_code": "INVALID_PATH",
                "error_message": str(exc),
                "logid": None,
                "fetched_at": utc_now_iso(),
                "result_path": result_path,
                "command": None,
                "exec": None,
                "duration_ms": int((time.monotonic() - started) * 1000),
            }

        exec_result: Dict[str, Any] = {}
        exec_error: Optional[str] = None
        queued_operation = False
        op_ids: List[str] = []

        def remember_op_ids(value: Any) -> None:
            candidate = _extract_op_id(value)
            if candidate and candidate not in op_ids:
                op_ids.append(candidate)
            if isinstance(value, Mapping):
                raw_ids = value.get("op_ids")
                if isinstance(raw_ids, (list, tuple, set)):
                    for raw_id in raw_ids:
                        if raw_id not in (None, "", False):
                            text = str(raw_id)
                            if text not in op_ids:
                                op_ids.append(text)

        try:
            queued_operation = True
            exec_result = self.transport.exec(target, command, timeout=op_timeout)
        except Exception as exc:
            exec_error = f"exec_transport_error: {exc}"
            exc_op_id = getattr(exc, "op_id", None)
            exc_status = _normalized_status(getattr(exc, "status", None))
            exc_timed_out = (
                isinstance(exc, TimeoutError)
                or exc_status in ("timeout", "timed_out")
                or "timeout" in str(exc).lower()
            )
            if exc_timed_out or exc_op_id:
                exec_result = {
                    "ok": False,
                    "status": exc_status or ("timeout" if exc_timed_out else "failed"),
                    "timed_out": bool(exc_timed_out),
                    "code": getattr(exc, "code", None)
                    or ("EXEC_TIMEOUT" if exc_timed_out else "EXEC_TRANSPORT_ERROR"),
                    "error": str(exc),
                    "op_id": exc_op_id,
                }
                queued_operation = True
            else:
                queued_operation = False
        remember_op_ids(exec_result)

        # Always try to read the UTF-8 JSON result file, even after a timeout.
        envelope: Optional[Dict[str, Any]] = None
        read_error: Optional[str] = None
        read_code: Optional[str] = None
        read_message: Optional[str] = None
        read_logid: Optional[str] = None
        read_remaining = self._deadline_remaining(deadline)
        if read_remaining is not None and read_remaining <= 0.25:
            read_code = "PRIMARY_BUDGET_EXHAUSTED"
            read_message = "primary CLI readback budget exhausted before result read"
            read_error = read_message
        else:
            read_timeout = self.read_timeout_s
            if read_remaining is not None:
                read_cap = int(read_remaining - 5)
                if read_cap < 1:
                    read_code = "PRIMARY_BUDGET_EXHAUSTED"
                    read_message = "primary CLI readback budget exhausted before result read"
                    read_error = read_message
                else:
                    read_timeout = max(1, min(read_timeout, read_cap))
            if not read_code:
                try:
                    text = self.transport.read_text(
                        target, result_path, timeout=read_timeout
                    )
                    parsed_text = _load_json_text(text)
                    if isinstance(parsed_text, dict):
                        if (
                            isinstance(parsed_text.get("content"), str)
                            and "exit_code" not in parsed_text
                            and "cli_ok" not in parsed_text
                        ):
                            nested = _load_json_text(parsed_text["content"])
                            if isinstance(nested, dict):
                                parsed_text = nested
                        envelope = parsed_text
                    elif text and text.strip():
                        read_error = "result_file_not_json"
                        read_code = "RESULT_FILE_NOT_JSON"
                except RemoteTransportError as exc:
                    read_error = f"result_read_error: {exc}"
                    read_code = exc.code
                    read_message = str(exc)
                    read_logid = exc.logid
                    if exc.op_id and str(exc.op_id) not in op_ids:
                        op_ids.append(str(exc.op_id))
                except Exception as exc:
                    read_error = f"result_read_error: {exc}"
                    read_message = str(exc)

        if envelope is None:
            # Fallback: some production remote_pc.py versions return command
            # output directly; only use it to recover the JSON envelope/text.
            fallback_stdout = ""
            if isinstance(exec_result, dict):
                maybe = exec_result.get("stdout")
                if isinstance(maybe, str):
                    fallback_stdout = maybe
                if not fallback_stdout and isinstance(exec_result.get("raw"), str):
                    fallback_stdout = exec_result["raw"]
            truncated_fallback = _truncated_failure_payload(fallback_stdout)
            parsed_stdout = (
                None if truncated_fallback is not None else _load_json_text(fallback_stdout)
            )
            if truncated_fallback is not None:
                envelope = {
                    "ok": False,
                    "exit_code": (
                        exec_result.get("exit_code", 0)
                        if isinstance(exec_result, dict)
                        else 0
                    ),
                    "timed_out": truncated_fallback.get("status")
                    in ("timeout", "timed_out"),
                    "stdout": fallback_stdout,
                    "stderr": (
                        exec_result.get("stderr", "")
                        if isinstance(exec_result, dict)
                        else ""
                    ),
                    "parsed": None,
                    "parse_error": None,
                    "error": truncated_fallback.get("error"),
                    "error_code": truncated_fallback.get("code"),
                    "logid": truncated_fallback.get("logid"),
                    "truncated": True,
                    "op_id": truncated_fallback.get("op_id"),
                    "fetched_at": utc_now_iso(),
                }
            elif isinstance(parsed_stdout, dict) and "exit_code" in parsed_stdout:
                envelope = parsed_stdout
            elif fallback_stdout.strip() and exec_result.get("ok"):
                envelope = {
                    "ok": True,
                    "exit_code": exec_result.get("exit_code", 0),
                    "stdout": fallback_stdout,
                    "stderr": exec_result.get("stderr", ""),
                    "parsed": parsed_stdout,
                    "fetched_at": utc_now_iso(),
                }
            else:
                error_message = (
                    read_message
                    or read_error
                    or exec_error
                    or (exec_result.get("error") if isinstance(exec_result, dict) else None)
                    or "result_file_unavailable"
                )
                error_code = read_code or "RESULT_FILE_UNAVAILABLE"
                if isinstance(exec_result, dict):
                    exec_code = exec_result.get("code") or exec_result.get("error_code")
                    generic_read_codes = {
                        None,
                        "RESULT_FILE_UNAVAILABLE",
                        "RESULT_FILE_NOT_JSON",
                        "REMOTE_READ_FAILED",
                        "REMOTE_READ_EMPTY",
                    }
                    if exec_code and error_code in generic_read_codes:
                        error_code = str(exec_code)
                    elif exec_result.get("timed_out") and error_code in generic_read_codes:
                        error_code = "EXEC_TIMEOUT"
                    if exec_result.get("error") and not exec_code:
                        error_message = str(exec_result["error"])
                exec_timed_out = False
                if isinstance(exec_result, dict):
                    exec_timed_out = bool(exec_result.get("timed_out")) or (
                        _normalized_status(exec_result.get("status"))
                        in ("timeout", "timed_out")
                    )
                timed_out = exec_timed_out or read_code == "PRIMARY_BUDGET_EXHAUSTED"
                needs_reconcile = False
                if timed_out and queued_operation:
                    needs_reconcile = True
                    reconcile_ids = list(op_ids)
                    if not reconcile_ids:
                        pending = self._pending_ops_for_target(target)
                        if pending.get("available") and pending.get("op_ids"):
                            reconcile_ids.extend(str(item) for item in pending["op_ids"])
                    for item in reconcile_ids:
                        if item not in (None, "") and str(item) not in op_ids:
                            op_ids.append(str(item))
                    self._record_needs_reconcile(
                        target,
                        reconcile_ids,
                        reason=str(error_code or "timeout"),
                        error_code=str(error_code) if error_code else None,
                        source="dy_cli_readback",
                    )
                return {
                    "transport_ok": False,
                    "timed_out": timed_out,
                    "exit_code": (exec_result or {}).get("exit_code") if isinstance(exec_result, dict) else None,
                    "cli_ok": False,
                    "parsed": None,
                    "stdout": (exec_result or {}).get("stdout", "") if isinstance(exec_result, dict) else "",
                    "stderr": (exec_result or {}).get("stderr", "") if isinstance(exec_result, dict) else "",
                    "error": error_message,
                    "error_code": error_code,
                    "error_message": error_message,
                    "logid": read_logid
                    or (_extract_logid(exec_result) if isinstance(exec_result, dict) else None),
                    "fetched_at": utc_now_iso(),
                    "result_path": result_path,
                    "command": command,
                    "exec": exec_result,
                    "read_error": read_error,
                    "op_id": op_ids[0] if op_ids else None,
                    "op_ids": list(op_ids),
                    "needs_reconcile": needs_reconcile,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                }

        stdout = str(envelope.get("stdout") or "")
        stderr = str(envelope.get("stderr") or "")
        parsed = envelope.get("parsed")
        if parsed is None and stdout.strip() and not envelope.get("truncated"):
            maybe_parsed = _load_json_text(stdout)
            if isinstance(maybe_parsed, (dict, list)):
                parsed = maybe_parsed
        exit_code = envelope.get("exit_code")
        exec_status = (
            _normalized_status(exec_result.get("status"))
            if isinstance(exec_result, dict)
            else ""
        )
        timed_out = (
            bool(envelope.get("timed_out"))
            or bool(
                (exec_result or {}).get("timed_out")
                if isinstance(exec_result, dict)
                else False
            )
            or exec_status in ("timeout", "timed_out")
        )
        remember_op_ids(envelope)
        remember_op_ids(exec_result)
        needs_reconcile = False
        cli_ok = envelope.get("cli_ok")
        if cli_ok is None and isinstance(parsed, dict) and "ok" in parsed:
            cli_ok = bool(parsed["ok"])
        parsed_code, parsed_message = (
            _extract_error(parsed) if isinstance(parsed, dict) else (None, None)
        )
        envelope_code = envelope.get("error_code") or envelope.get("code")
        envelope_message = (
            envelope.get("error_message")
            or envelope.get("error")
            or envelope.get("message")
        )
        error_code = (
            parsed_code
            or (str(envelope_code) if envelope_code else None)
            or read_code
            or (_extract_error(exec_result)[0] if isinstance(exec_result, dict) else None)
        )
        error_message = (
            parsed_message
            or (str(envelope_message) if envelope_message else None)
            or read_message
            or (_extract_error(exec_result)[1] if isinstance(exec_result, dict) else None)
        )
        logid = (
            _extract_logid(parsed)
            or _extract_logid(envelope)
            or envelope.get("logid")
            or read_logid
            or (_extract_logid(exec_result) if isinstance(exec_result, dict) else None)
        )
        envelope_ok = envelope.get("ok")
        if not isinstance(envelope_ok, bool):
            envelope_ok = exit_code in (0, None) and not timed_out
        error: Optional[str] = None
        if timed_out:
            error = "cli_timeout"
            error_code = error_code or "CLI_TIMEOUT"
            error_message = error_message or "CLI command exceeded timeout"
        elif exit_code not in (0, None):
            error = (stderr.strip() or error_message or f"cli exit code {exit_code}")
            error_code = error_code or "CLI_EXIT_NONZERO"
            error_message = error_message or error
        elif not envelope_ok:
            error = error_message or "cli_wrapper_failed"
            error_code = error_code or "CLI_WRAPPER_FAILED"
            error_message = error_message or error
        elif parsed is None and not stdout.strip() and stderr.strip():
            error = stderr.strip()
            error_code = error_code or "CLI_STDERR"
            error_message = error
        elif envelope.get("parse_error") and parsed is None:
            error = str(envelope.get("parse_error"))
            error_code = error_code or "CLI_OUTPUT_PARSE_ERROR"
            error_message = error
        elif cli_ok is False:
            error = error_message or "cli_business_error"
            error_code = error_code or "CLI_ERROR"
            error_message = error_message or error

        if timed_out and queued_operation:
            needs_reconcile = True
            reconcile_ids = list(op_ids)
            if not reconcile_ids:
                pending = self._pending_ops_for_target(target)
                if pending.get("available") and pending.get("op_ids"):
                    reconcile_ids.extend(str(item) for item in pending["op_ids"])
            for item in reconcile_ids:
                if item not in (None, "") and str(item) not in op_ids:
                    op_ids.append(str(item))
            self._record_needs_reconcile(
                target,
                reconcile_ids,
                reason=str(error_code or "timeout"),
                error_code=str(error_code) if error_code else None,
                source="dy_cli_readback",
            )

        result_parsed = parsed
        result_stdout = stdout
        if allow_auth_login and validated_args[:2] == ["auth", "login"]:
            # QR material must never travel back through remote_pc read and be
            # retained by control.db.  The wrapper displays it locally; this is
            # an additional guard for non-wrapper transports and older clients.
            result_parsed = _strip_qr_fields(parsed)
            if isinstance(result_parsed, (dict, list)):
                result_stdout = json.dumps(result_parsed, ensure_ascii=False)
            else:
                result_stdout = _scrub_qr_text(stdout)

        result: Dict[str, Any] = {
            "transport_ok": bool(envelope_ok)
            and not timed_out
            and exit_code in (0, None),
            "timed_out": timed_out,
            "exit_code": exit_code,
            "cli_ok": cli_ok,
            "parsed": result_parsed,
            "stdout": result_stdout,
            "stderr": stderr,
            "error": error,
            "error_code": error_code,
            "error_message": error_message,
            "logid": logid,
            "fetched_at": str(envelope.get("fetched_at") or utc_now_iso()),
            "result_path": result_path,
            "command": command,
            "exec": exec_result,
            "read_error": read_error,
            "op_id": op_ids[0] if op_ids else None,
            "op_ids": list(op_ids),
            "needs_reconcile": needs_reconcile,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
        if isinstance(envelope.get("qr_displayed_local"), bool):
            result["qr_displayed_local"] = envelope["qr_displayed_local"]
        if isinstance(envelope.get("qr_display_error"), str):
            result["qr_display_error"] = envelope["qr_display_error"]
        return result

    def _offline_cli_result(
        self, target: RemoteTarget, online_info: Mapping[str, Any]
    ) -> Dict[str, Any]:
        code = str(online_info.get("code") or "AGENT_OFFLINE")
        message = str(
            online_info.get("error")
            or "agent is offline or remote_pc unavailable; no CLI op was queued"
        )
        return {
            "transport_ok": False,
            "timed_out": False,
            "exit_code": None,
            "cli_ok": False,
            "parsed": None,
            "stdout": "",
            "stderr": "",
            "error": message,
            "error_code": code,
            "error_message": message,
            "logid": online_info.get("logid"),
            "fetched_at": utc_now_iso(),
            "result_path": None,
            "command": None,
            "exec": None,
            "duration_ms": 0,
            "online_check": copy.deepcopy(dict(online_info)),
        }

    def invoke_cli_command(
        self,
        device: Any,
        cli_args: Sequence[str],
        *,
        timeout: Optional[int] = None,
        check_online: bool = True,
    ) -> Dict[str, Any]:
        """Low-level helper for ops scripts (never used inside the publish loop)."""

        target = self._resolve_target(device)
        try:
            validated_args = validate_cli_args(cli_args, allow_auth_login=False)
        except ValueError as exc:
            return {
                "transport_ok": False,
                "timed_out": False,
                "exit_code": None,
                "cli_ok": False,
                "parsed": None,
                "stdout": "",
                "stderr": "",
                "error": str(exc),
                "error_code": "CLI_COMMAND_FORBIDDEN",
                "error_message": str(exc),
                "logid": None,
                "fetched_at": utc_now_iso(),
                "result_path": None,
                "command": None,
                "exec": None,
                "duration_ms": 0,
            }
        if check_online and not self._is_online(target):
            return self._offline_cli_result(target, self._online_details(target))
        return self._invoke_cli(target, validated_args, timeout=timeout)

    def invoke_manual_auth_command(
        self,
        device: Any,
        cli_args: Sequence[str],
        *,
        timeout: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Manual-login-only entry point; QR stays on the customer machine."""

        target = self._resolve_target(device)
        try:
            validated_args = validate_cli_args(cli_args, allow_auth_login=True)
        except ValueError as exc:
            return {
                "transport_ok": False,
                "timed_out": False,
                "exit_code": None,
                "cli_ok": False,
                "parsed": None,
                "stdout": "",
                "stderr": "",
                "error": str(exc),
                "error_code": "CLI_COMMAND_FORBIDDEN",
                "error_message": str(exc),
                "logid": None,
                "fetched_at": utc_now_iso(),
                "result_path": None,
                "command": None,
                "exec": None,
                "duration_ms": 0,
            }
        if not self._is_online(target):
            return self._offline_cli_result(target, self._online_details(target))
        return self._invoke_cli(
            target,
            validated_args,
            timeout=timeout,
            allow_auth_login=True,
            display_qr="--begin" in validated_args,
        )

    # -- probe -----------------------------------------------------------

    def probe(
        self,
        device: Any = None,
        *,
        force: bool = False,
        deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Inspect CLI installation, version, login state and required scopes.

        Returns ``{installed, version, logged_in, missing_scopes, available}``
        plus diagnostics.  No remote op is queued when the agent is offline or
        when the switch is ``off``.
        """

        target = self._resolve_target(device)
        platform = normalize_platform(target.platform)
        mode = self.switch_table.mode_for(target.customer_id, target.device_id, platform)
        base: Dict[str, Any] = {
            "installed": False,
            "version": None,
            "version_ok": False,
            "logged_in": False,
            "missing_scopes": [],
            "missing_required_scopes": list(REQUIRED_SCOPES),
            "available": False,
            "mode": mode,
            "online": False,
            "applicable": platform == "douyin",
            "customer_id": target.customer_id,
            "device_id": target.device_id,
            "platform": platform,
            "expected_version": self.expected_version,
            "fetched_at": utc_now_iso(),
        }
        if platform != "douyin":
            base.update(
                {
                    "skipped": True,
                    "error": "platform_not_supported",
                    "reason": "platform_not_supported",
                }
            )
            return base
        if mode == "off" and not force:
            base.update({"skipped": True, "error": "mode_off", "reason": "mode_off"})
            return base

        cache_key = (target.customer_id, target.device_id, platform)
        if not force:
            cached = self._cache_get(self._probe_cache, cache_key)
            if cached is not None:
                cached["cached"] = True
                return cached

        started = time.monotonic()
        remaining = self._deadline_remaining(deadline)
        if remaining is not None and remaining <= 0.25:
            base.update(
                {
                    "error": "primary CLI readback budget exhausted",
                    "error_code": "PRIMARY_BUDGET_EXHAUSTED",
                    "reason": "budget_exhausted",
                }
            )
            base["duration_ms"] = int((time.monotonic() - started) * 1000)
            self._record_metric("probe", target=target, ok=False, error="budget_exhausted", mode=mode)
            return base
        online_timeout = 10 if remaining is None else max(1, min(10, int(remaining)))
        if not self._is_online(target, force=force, timeout=online_timeout):
            online_info = self._online_details(target)
            online_code = online_info.get("code") if isinstance(online_info, dict) else None
            reason = (
                "online_check_failed"
                if online_code
                in (
                    "ADMIN_TOKEN_REQUIRED",
                    "AUTH_FAILED",
                    "CONTROL_PLANE_UNREACHABLE",
                    "CONTROL_PLANE_TIMEOUT",
                    "ONLINE_CHECK_UNAVAILABLE",
                )
                else "agent_offline"
            )
            base.update(
                {
                    "online": False,
                    "available": False,
                    "error": reason,
                    "error_code": online_code,
                    "reason": reason,
                    "online_check": online_info,
                    "cached": False,
                }
            )
            base["duration_ms"] = int((time.monotonic() - started) * 1000)
            self._record_metric("probe", target=target, ok=False, error=reason, mode=mode)
            self._cache_set(self._probe_cache, cache_key, base, 5.0)
            return base
        base["online"] = True

        version_call = self._invoke_cli(
            target,
            ["--version"],
            timeout=self.probe_command_timeout_s,
            deadline=deadline,
        )
        base.update(self._op_metadata(version_call))
        version_text = version_call.get("stdout") or ""
        if not version_text and isinstance(version_call.get("parsed"), dict):
            version_text = version_call["parsed"]
        version = _parse_version(version_text) or _parse_version(version_call.get("parsed"))
        installed = bool(
            version_call.get("transport_ok")
            and version_call.get("exit_code") in (0, None)
            and version
        )
        base.update(
            {
                "installed": installed,
                "version": version,
                "version_ok": bool(version and version == self.expected_version),
                "logid": version_call.get("logid"),
            }
        )
        if not installed:
            version_code = version_call.get("error_code")
            if version_code == "PRIMARY_BUDGET_EXHAUSTED":
                reason = "budget_exhausted"
            elif version_code in ("CLI_TIMEOUT", "EXEC_TIMEOUT", "REMOTE_PC_TIMEOUT"):
                reason = "cli_timeout"
            else:
                reason = "cli_not_installed"
            base.update(
                {
                    "available": False,
                    "error": version_call.get("error") or "cli_not_installed",
                    "error_code": version_code or "CLI_NOT_INSTALLED",
                    "reason": reason,
                }
            )
            base["duration_ms"] = int((time.monotonic() - started) * 1000)
            self._record_metric(
                "probe",
                target=target,
                ok=False,
                error=base["error"],
                mode=mode,
                version=version,
            )
            self._cache_set(self._probe_cache, cache_key, base, 5.0)
            return base

        if not base["version_ok"]:
            base.update(
                {
                    "available": False,
                    "logged_in": False,
                    "error": "version_mismatch",
                    "reason": "version_mismatch",
                    "error_code": "VERSION_MISMATCH",
                }
            )
            base["duration_ms"] = int((time.monotonic() - started) * 1000)
            self._record_metric(
                "probe",
                target=target,
                ok=False,
                error="version_mismatch",
                mode=mode,
                version=version,
            )
            self._cache_set(self._probe_cache, cache_key, base, 5.0)
            return base

        status_call = self._invoke_cli(
            target,
            ["auth", "status", "--output", "json"],
            timeout=self.probe_command_timeout_s,
            deadline=deadline,
        )
        base.update(self._op_metadata(version_call, status_call))
        parsed = status_call.get("parsed")
        status_data: Dict[str, Any] = {}
        if isinstance(parsed, dict):
            nested = parsed.get("data")
            if isinstance(nested, dict):
                status_data = nested
            else:
                status_data = parsed
        auth_ok = bool(status_call.get("transport_ok")) and bool(
            status_call.get("cli_ok") is not False
        )
        if not auth_ok:
            status_error_code = status_call.get("error_code") or "AUTH_STATUS_FAILED"
            status_reason = (
                "budget_exhausted"
                if status_error_code == "PRIMARY_BUDGET_EXHAUSTED"
                else "auth_status_failed"
            )
            base.update(
                {
                    "logged_in": False,
                    "available": False,
                    "error": status_call.get("error")
                    or status_call.get("error_message")
                    or "auth_status_failed",
                    "error_code": status_error_code,
                    "reason": status_reason,
                    "logid": _extract_logid(parsed) or base.get("logid"),
                }
            )
            base["duration_ms"] = int((time.monotonic() - started) * 1000)
            self._record_metric(
                "probe", target=target, ok=False, error=base["error"], mode=mode, version=version
            )
            self._cache_set(self._probe_cache, cache_key, base, 5.0)
            return base

        logged_in = bool(status_data.get("logged_in"))
        missing_scopes = list(status_data.get("missing_scopes") or [])
        required_scopes = list(status_data.get("required_scopes") or REQUIRED_SCOPES)
        missing_required = [scope for scope in REQUIRED_SCOPES if scope in set(missing_scopes)]
        credential_status = status_data.get("credential_status")
        token_expired = bool(status_data.get("token_expired"))
        reauthorization_required = bool(status_data.get("reauthorization_required"))
        scope_verification = status_data.get("scope_verification")
        available = bool(installed and base["version_ok"] and logged_in and not missing_required)
        error: Optional[str] = None
        if not available:
            if not logged_in:
                error = "not_logged_in"
            elif missing_required:
                error = "missing_scopes"
            else:
                error = "auth_unavailable"
        base.update(
            {
                "logged_in": logged_in,
                "missing_scopes": missing_scopes,
                "missing_required_scopes": missing_required,
                "available": available,
                "credential_status": credential_status,
                "token_expired": token_expired,
                "reauthorization_required": reauthorization_required,
                "required_scopes": required_scopes,
                "scope_verification": scope_verification,
                "auth_logid": _extract_logid(parsed),
                "logid": _extract_logid(parsed) or base.get("logid"),
                "error": error,
                "error_code": status_call.get("error_code"),
                "reason": error,
                "auth_data": status_data,
            }
        )
        base["duration_ms"] = int((time.monotonic() - started) * 1000)
        self._record_metric(
            "probe",
            target=target,
            ok=available,
            error=error,
            mode=mode,
            version=version,
        )
        self._cache_set(
            self._probe_cache,
            cache_key,
            base,
            self.probe_cache_ttl_s if available else 5.0,
        )
        return base

    # -- list_videos -----------------------------------------------------

    def list_videos(
        self,
        device: Any = None,
        min_time_ms: int = 0,
        max_time_ms: int = 0,
        count: int = 20,
        *,
        force_online_check: bool = False,
        deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Call ``video list`` and return ``{items, cursor, ok, logid}``.

        ``MinTime`` is inclusive and ``MaxTime`` is exclusive, both in ms.
        """

        target = self._resolve_target(device)
        platform = normalize_platform(target.platform)
        mode = self.switch_table.mode_for(target.customer_id, target.device_id, platform)
        started = time.monotonic()
        base: Dict[str, Any] = {
            "items": [],
            "cursor": None,
            "has_more": None,
            "ok": False,
            "logid": None,
            "via": "dy_cli",
            "mode": mode,
            "customer_id": target.customer_id,
            "device_id": target.device_id,
            "platform": platform,
            "fetched_at": utc_now_iso(),
        }
        if platform != "douyin":
            base.update({"skipped": True, "error": "platform_not_supported", "reason": "platform_not_supported"})
            return base
        if mode == "off":
            base.update({"skipped": True, "error": "mode_off", "reason": "mode_off"})
            return base
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 30:
            base.update({"error": "invalid_count", "reason": "invalid_count"})
            return base
        min_ms = 0 if min_time_ms is None else int(min_time_ms)
        max_ms = int(max_time_ms) if max_time_ms else int(time.time() * 1000)
        if min_ms < 0 or max_ms <= 0 or max_ms <= min_ms:
            base.update({"error": "invalid_time_range", "reason": "invalid_time_range"})
            return base
        remaining = self._deadline_remaining(deadline)
        if remaining is not None and remaining <= 0.5:
            base.update(
                {
                    "error": "primary CLI readback budget exhausted",
                    "reason": "budget_exhausted",
                    "error_code": "PRIMARY_BUDGET_EXHAUSTED",
                }
            )
            return base
        online_timeout = 10 if remaining is None else max(1, min(10, int(remaining)))
        if not self._is_online(
            target, force=force_online_check, timeout=online_timeout
        ):
            online_info = self._online_details(target)
            online_code = online_info.get("code") if isinstance(online_info, dict) else None
            base.update(
                {
                    "error": "agent_offline",
                    "reason": "agent_offline",
                    "error_code": online_code or "AGENT_OFFLINE",
                    "online_check": online_info,
                    "degraded": True,
                }
            )
            base["duration_ms"] = int((time.monotonic() - started) * 1000)
            self._record_metric("list_videos", target=target, ok=False, error="agent_offline", mode=mode)
            return base

        call = self._invoke_cli(
            target,
            [
                "video",
                "list",
                "--count",
                str(count),
                "--min-time",
                str(min_ms),
                "--max-time",
                str(max_ms),
                "--output",
                "json",
            ],
            timeout=self.exec_timeout_s,
            deadline=deadline,
        )
        parsed = call.get("parsed")
        data = parsed.get("data") if isinstance(parsed, dict) else None
        if data is None and isinstance(parsed, (list, dict)):
            data = parsed
        items_raw = _extract_video_list(data)
        items = [_normalize_video_item(item) for item in items_raw]
        cursor = _extract_cursor(data)
        has_more = _extract_has_more(data)
        error_code, error_message = _extract_error(parsed) if isinstance(parsed, dict) else (None, None)
        if isinstance(parsed, dict) and isinstance(parsed.get("ok"), bool):
            api_ok = bool(parsed["ok"])
        else:
            api_ok = bool(call.get("transport_ok")) and not call.get("error")
        if not call.get("transport_ok") and not isinstance(parsed, dict):
            api_ok = False
            error_code = error_code or call.get("error_code")
            error_message = error_message or call.get("error")
        if not api_ok:
            error_code = error_code or call.get("error_code")
            error_message = error_message or call.get("error_message") or call.get("error")
        logid = _extract_logid(parsed) or call.get("logid")
        base.update(
            {
                "items": items,
                "cursor": cursor,
                "has_more": has_more,
                "ok": api_ok,
                "logid": logid,
                "data": data,
                "raw": parsed,
                "error": None if api_ok else (error_message or call.get("error")),
                "error_code": error_code or (None if api_ok else call.get("error_code")),
                "error_message": error_message,
                "count": count,
                "min_time_ms": min_ms,
                "max_time_ms": max_ms,
                "items_returned": len(items),
                **self._op_metadata(call),
            }
        )
        base["duration_ms"] = int((time.monotonic() - started) * 1000)
        self._record_metric(
            "list_videos",
            target=target,
            ok=api_ok,
            error=base.get("error_code") or base.get("error"),
            mode=mode,
            items=len(items),
        )
        return base

    # -- get_text --------------------------------------------------------

    def _text_cache_key(self, target: RemoteTarget, video_id: str) -> str:
        return f"{target.customer_id}|{target.device_id}|{video_id}"

    def get_text(
        self,
        device: Any = None,
        video_id: Any = None,
        *,
        use_cache: bool = True,
    ) -> Dict[str, Any]:
        """Fetch ``high_quality_text`` for a real Douyin video id."""

        target = self._resolve_target(device)
        platform = normalize_platform(target.platform)
        mode = self.switch_table.mode_for(target.customer_id, target.device_id, platform)
        started = time.monotonic()
        video_id_text = "" if video_id is None else str(video_id).strip()
        base: Dict[str, Any] = {
            "text": "",
            "source": "none",
            "ok": False,
            "logid": None,
            "fetched_at": utc_now_iso(),
            "video_id": video_id_text,
            "via": "dy_cli",
            "mode": mode,
            "customer_id": target.customer_id,
            "device_id": target.device_id,
            "platform": platform,
        }
        if platform != "douyin":
            base.update({"skipped": True, "error": "platform_not_supported", "reason": "platform_not_supported"})
            return base
        if mode == "off":
            base.update({"skipped": True, "error": "mode_off", "reason": "mode_off"})
            return base
        if not _VIDEO_ID_RE.match(video_id_text):
            base.update({"error": "invalid_video_id", "reason": "invalid_video_id"})
            return base

        cache_key = self._text_cache_key(target, video_id_text)
        if use_cache:
            cached = self._cache_get(self._text_cache, cache_key)
            if isinstance(cached, dict):
                result = dict(cached)
                result["cached"] = True
                self._record_metric("get_text", target=target, ok=True, cache_hit=True, mode=mode)
                return result

        if not self._is_online(target):
            online_info = self._online_details(target)
            online_code = online_info.get("code") if isinstance(online_info, dict) else None
            base.update(
                {
                    "error": "agent_offline",
                    "reason": "agent_offline",
                    "error_code": online_code or "AGENT_OFFLINE",
                    "online_check": online_info,
                    "degraded": True,
                }
            )
            base["duration_ms"] = int((time.monotonic() - started) * 1000)
            self._record_metric("get_text", target=target, ok=False, error="agent_offline", mode=mode)
            return base

        call = self._invoke_cli(
            target,
            [
                "video",
                "text",
                "--video-id",
                video_id_text,
                "--output",
                "json",
            ],
            timeout=self.exec_timeout_s,
        )
        parsed = call.get("parsed")
        api_ok = isinstance(parsed, dict) and parsed.get("ok") is not False
        if not isinstance(parsed, dict):
            api_ok = False
        error_code, error_message = _extract_error(parsed) if isinstance(parsed, dict) else (None, None)
        combined_error = f"{error_code or ''} {error_message or ''} {call.get('error') or ''}".lower()
        reason: Optional[str] = None
        if "item_id not available" in combined_error or "item_id_not_available" in combined_error:
            reason = "item_id_not_available"
            error_code = error_code or "ITEM_ID_NOT_AVAILABLE"
        elif not api_ok:
            reason = error_code or call.get("error_code") or "cli_error"
            error_code = error_code or call.get("error_code")
            error_message = error_message or call.get("error_message") or call.get("error")
        text_value = _find_first_key(parsed, ("high_quality_text", "HighQualityText")) if isinstance(parsed, dict) else None
        if isinstance(text_value, dict):
            text_value = text_value.get("text") or text_value.get("content")
        text = str(text_value).strip() if text_value is not None else ""
        if not text and reason is None:
            reason = "no_text"
        ok = bool(api_ok) and bool(text)
        logid = _extract_logid(parsed) or call.get("logid")
        fetched_at = utc_now_iso()
        base.update(
            {
                "text": text,
                "source": "douyin_open_cli" if ok else "none",
                "ok": ok,
                "api_ok": api_ok,
                "logid": logid,
                "fetched_at": fetched_at,
                "raw": parsed,
                "error": None if ok else (error_message or call.get("error") or reason),
                "error_code": error_code if not ok else None,
                "error_message": error_message,
                "reason": None if ok else reason,
                **self._op_metadata(call),
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
        )
        self._record_metric(
            "get_text",
            target=target,
            ok=ok,
            error=None if ok else (base.get("error_code") or base.get("reason")),
            mode=mode,
            chars=len(text),
        )
        if ok:
            self._cache_set(self._text_cache, cache_key, base, self.text_cache_ttl_s)
            self._persist_text_cache()
        return base

    # -- readback --------------------------------------------------------

    @staticmethod
    def _record_target_fields(record: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str]]:
        nested_device = record.get("device")
        customer_id = record.get("customer_id") or record.get("customer")
        device_id: Any = None
        if isinstance(nested_device, Mapping):
            customer_id = customer_id or nested_device.get("customer_id") or nested_device.get("customer")
            device_id = (
                nested_device.get("device_id")
                or nested_device.get("deviceId")
                or nested_device.get("id")
            )
        else:
            device_id = record.get("device_id") or (nested_device if nested_device else None)
        return (
            str(customer_id).strip() if customer_id else None,
            str(device_id).strip() if device_id else None,
        )

    def _target_from_record(self, record: Mapping[str, Any]) -> RemoteTarget:
        customer_id, device_id = self._record_target_fields(record)
        if not customer_id or not device_id:
            raise ValueError("publish record is missing customer_id or device_id")
        return RemoteTarget(
            customer_id=customer_id,
            device_id=device_id,
            local_appdata=str(
                record.get("local_appdata") or record.get("local_app_data") or ""
            ),
            platform=str(
                record.get("platform")
                or record.get("channel")
                or record.get("env")
                or "douyin"
            ),
        )

    def _no_match_result(
        self,
        *,
        via: str,
        mode: str,
        title: Optional[str],
        reason: Optional[str] = None,
        error: Optional[str] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "matched": False,
            "video_id": None,
            "title": title or None,
            "published_at": None,
            "via": via,
            "mode": mode,
            "reason": reason,
            "error": error,
        }
        result.update(extra)
        return result

    def _call_legacy(self, record: Mapping[str, Any]) -> Any:
        reader = record.get("legacy_reader")
        if callable(reader):
            return reader(record)
        if "legacy_result" in record and record.get("legacy_result") is not None:
            return copy.deepcopy(record.get("legacy_result"))
        if "legacy" in record and record.get("legacy") is not None:
            return copy.deepcopy(record.get("legacy"))
        return None

    def _has_legacy(self, record: Mapping[str, Any]) -> bool:
        if callable(record.get("legacy_reader")):
            return True
        if record.get("legacy_result") is not None:
            return True
        if record.get("legacy") is not None:
            return True
        return False

    def _cli_readback(
        self,
        target: RemoteTarget,
        title: str,
        published_at_ms: Optional[int],
        *,
        deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        probe_result = self.probe(target, deadline=deadline)
        metadata_sources: List[Any] = [probe_result]
        if not probe_result.get("available"):
            return self._no_match_result(
                via="dy_cli",
                mode="primary",
                title=title,
                reason=probe_result.get("reason") or probe_result.get("error") or "provider_unavailable",
                error=probe_result.get("error"),
                error_code=probe_result.get("error_code"),
                ok=False,
                probe=probe_result,
                needs_legacy_confirmation=True,
                **self._op_metadata(*metadata_sources),
            )
        if not title.strip():
            return self._no_match_result(
                via="dy_cli",
                mode="primary",
                title=title,
                reason="missing_expected_title",
                error="title is required for readback matching",
                error_code="MISSING_EXPECTED_TITLE",
                ok=False,
                probe=probe_result,
                needs_legacy_confirmation=True,
                **self._op_metadata(*metadata_sources),
            )

        now_ms = int(time.time() * 1000)
        anchor_ms = published_at_ms if published_at_ms is not None else now_ms
        min_time_ms = max(0, anchor_ms - self.readback_window_before_ms)
        max_time_ms = max(min_time_ms + 1, now_ms + self.readback_window_after_ms)
        cursor: Any = None
        pages = 0
        items_seen = 0
        logids: List[str] = []
        last_error: Optional[Dict[str, Any]] = None

        for _ in range(self.readback_max_pages):
            remaining = self._deadline_remaining(deadline)
            if remaining is not None and remaining <= 0.25:
                last_error = {
                    "reason": "budget_exhausted",
                    "error": "primary CLI readback budget exhausted",
                    "error_code": "PRIMARY_BUDGET_EXHAUSTED",
                }
                break
            page_max_time = max_time_ms
            if cursor is not None:
                parsed_cursor = _normalize_ts_ms(cursor)
                if parsed_cursor is None:
                    break
                page_max_time = parsed_cursor
            page = self.list_videos(
                target,
                min_time_ms=min_time_ms,
                max_time_ms=page_max_time,
                count=self.readback_count,
                deadline=deadline,
            )
            metadata_sources.append(page)
            pages += 1
            if page.get("logid"):
                logids.append(str(page["logid"]))
            if not page.get("ok") and not page.get("items"):
                last_error = page
                break
            items = page.get("items") or []
            items_seen += len(items)
            match = self._match_video_items(
                items,
                expected_title=title,
                target_ms=published_at_ms,
                min_time_ms=min_time_ms,
                max_time_ms=max_time_ms,
            )
            if match is not None:
                return {
                    "matched": True,
                    "video_id": match.get("video_id") or None,
                    "title": match.get("title") or title,
                    "published_at": match.get("published_at"),
                    "published_at_ms": match.get("published_at_ms"),
                    "via": "dy_cli",
                    "mode": "primary",
                    "ok": True,
                    "logid": ",".join(logids) if logids else None,
                    "pages_fetched": pages,
                    "items_seen": items_seen,
                    "raw_item": match.get("raw"),
                    "probe": probe_result,
                    **self._op_metadata(*metadata_sources),
                }
            remaining = self._deadline_remaining(deadline)
            if remaining is not None and remaining <= 0.25:
                last_error = {
                    "reason": "budget_exhausted",
                    "error": "primary CLI readback budget exhausted",
                    "error_code": "PRIMARY_BUDGET_EXHAUSTED",
                }
                break
            next_cursor = page.get("cursor")
            if not self._valid_next_cursor(next_cursor, cursor, page_max_time, min_time_ms):
                break
            cursor = next_cursor

        if last_error is not None:
            return self._no_match_result(
                via="dy_cli",
                mode="primary",
                title=title,
                reason=last_error.get("reason") or last_error.get("error") or "list_videos_failed",
                error=last_error.get("error"),
                error_code=last_error.get("error_code"),
                ok=False,
                logid=",".join(logids) if logids else last_error.get("logid"),
                pages_fetched=pages,
                items_seen=items_seen,
                probe=probe_result,
                needs_legacy_confirmation=True,
                last_list_result=last_error,
                **self._op_metadata(*metadata_sources),
            )
        return self._no_match_result(
            via="dy_cli",
            mode="primary",
            title=title,
            reason="no_match",
            ok=True,
            logid=",".join(logids) if logids else None,
            pages_fetched=pages,
            items_seen=items_seen,
            probe=probe_result,
            needs_legacy_confirmation=True,
            **self._op_metadata(*metadata_sources),
        )

    @staticmethod
    def _valid_next_cursor(
        next_cursor: Any,
        previous_cursor: Any,
        max_time_ms: int,
        min_time_ms: int,
    ) -> bool:
        if next_cursor is None:
            return False
        parsed = _normalize_ts_ms(next_cursor)
        if parsed is None:
            return False
        if parsed <= min_time_ms or parsed >= max_time_ms:
            return False
        if previous_cursor is not None:
            previous = _normalize_ts_ms(previous_cursor)
            if previous is not None and parsed >= previous:
                return False
        return True

    @staticmethod
    def _match_video_items(
        items: Sequence[Mapping[str, Any]],
        *,
        expected_title: str,
        target_ms: Optional[int],
        min_time_ms: int,
        max_time_ms: int,
    ) -> Optional[Dict[str, Any]]:
        candidates: List[Tuple[int, float, Dict[str, Any]]] = []
        for item in items:
            if not isinstance(item, Mapping):
                continue
            item_title = str(item.get("title") or "")
            if not _title_matches(expected_title, item_title):
                continue
            published_ms = item.get("published_at_ms")
            if isinstance(published_ms, (int, float)):
                published_int = int(published_ms)
                if published_int < min_time_ms or published_int > max_time_ms:
                    continue
                distance = abs(published_int - target_ms) if target_ms is not None else (max_time_ms - published_int)
            else:
                distance = 10**18
            similarity = _title_similarity(expected_title, item_title)
            candidates.append((distance, -similarity, dict(item)))
        if not candidates:
            return None
        candidates.sort(key=lambda row: (row[0], row[1]))
        return candidates[0][2]

    def _cli_result_belongs_to_record(
        self,
        cli_result: Mapping[str, Any],
        *,
        title: str,
        published_at_ms: Optional[int],
    ) -> bool:
        result_title = str(cli_result.get("title") or "")
        if not title or not result_title or not _title_matches(title, result_title):
            return False
        if published_at_ms is None:
            return True
        result_ms = _published_ms_of(cli_result)
        if result_ms is None:
            return False
        min_ms = max(0, published_at_ms - self.readback_window_before_ms)
        max_ms = max(min_ms + 1, int(time.time() * 1000) + self.readback_window_after_ms)
        return min_ms <= result_ms <= max_ms

    def readback(self, publish_record: Mapping[str, Any]) -> Dict[str, Any]:
        """Match a publish record against own Douyin videos.

        ``publish_record`` can carry:
        * ``title`` / ``expected_title``
        * ``published_at`` / ``publish_time`` / ``started_at``
        * ``customer_id``, ``device_id``, ``local_appdata``, ``platform``/``channel``
        * ``legacy_reader`` (callable) and/or ``legacy_result`` (mapping)

        Contract: ``{matched, video_id, title, published_at, via}`` plus
        diagnostics.  In ``shadow`` the legacy decision is always returned;
        in ``primary`` CLI is tried first and any miss/error falls back to
        legacy.  A miss is never a publish failure.
        """

        record = dict(publish_record or {})
        started = time.monotonic()
        title = str(
            record.get("title")
            or record.get("expected_title")
            or record.get("desc")
            or ""
        ).strip()
        published_at_ms = _normalize_ts_ms(
            record.get("published_at")
            or record.get("publish_time")
            or record.get("published_at_ms")
            or record.get("started_at")
            or record.get("created_at")
        )
        has_legacy = self._has_legacy(record)

        # A publish record without an explicit customer/device must never fall
        # back to machine A or any other default target.
        customer_id, device_id = self._record_target_fields(record)
        if not customer_id or not device_id:
            if has_legacy:
                legacy = self._call_legacy(record)
                return _normalize_legacy_result(legacy, default_title=title or None)
            return self._no_match_result(
                via="legacy",
                mode="off",
                title=title,
                reason="missing_customer_or_device",
                error="publish record lacks customer_id or device_id; no default target was used",
            )

        target = self._target_from_record(record)
        platform = normalize_platform(target.platform)
        mode = self.switch_table.mode_for(customer_id, device_id, platform)

        # --- off or non-Douyin: always legacy, never touch the CLI ---------
        if platform != "douyin" or mode == "off":
            if has_legacy:
                legacy = self._call_legacy(record)
                return _normalize_legacy_result(legacy, default_title=title or None)
            return self._no_match_result(
                via="legacy",
                mode="off" if platform == "douyin" else mode,
                title=title,
                reason="platform_not_supported" if platform != "douyin" else "mode_off",
            )

        # --- shadow: observe CLI in parallel, never switch the decision -----
        if mode == "shadow":
            shadow_deadline = time.monotonic() + self.shadow_wait_timeout_s
            cli_deadline = time.monotonic() + self.primary_budget_s
            async_result, started_cli = self._start_cli_readback(
                target,
                title,
                published_at_ms,
                deadline=cli_deadline,
            )
            if not started_cli:
                skipped_reason = "shadow_inflight_skip"
                skipped_error = "another CLI readback is already running for this device"
                skipped_pending_ops: Optional[Dict[str, Any]] = None
                if async_result.event.is_set() and isinstance(async_result.result, Mapping):
                    existing_reason = async_result.result.get("reason")
                    if existing_reason == "device_queue_busy":
                        skipped_reason = "device_queue_busy"
                        skipped_error = str(
                            async_result.result.get("error")
                            or "remote_ops still has queued/running dy_cli operations"
                        )
                        pending_value = async_result.result.get("pending_ops")
                        if isinstance(pending_value, Mapping):
                            skipped_pending_ops = copy.deepcopy(dict(pending_value))
                if has_legacy:
                    legacy_raw = self._call_legacy(record)
                    legacy_result = _normalize_legacy_result(
                        legacy_raw, default_title=title or None
                    )
                else:
                    legacy_result = self._no_match_result(
                        via="legacy_required",
                        mode="shadow",
                        title=title,
                        reason="legacy_result_unavailable",
                    ).copy()
                metric_name = (
                    "readback_device_queue_skip"
                    if skipped_reason == "device_queue_busy"
                    else "readback_shadow_inflight_skip"
                )
                self._record_metric(
                    metric_name,
                    target=target,
                    ok=False,
                    mode="shadow",
                )
                skipped = self._no_match_result(
                    via="dy_cli",
                    mode="shadow",
                    title=title,
                    reason=skipped_reason,
                    error=skipped_error,
                    ok=False,
                    pending=True,
                    skipped_inflight=True,
                    skipped_device_queue=skipped_reason == "device_queue_busy",
                    pending_ops=skipped_pending_ops,
                )
                diff = {
                    "match": None,
                    "diff_fields": [],
                    "legacy_matched": bool(legacy_result.get("matched")),
                    "cli_matched": None,
                    "pending": True,
                    "skipped_inflight": True,
                    "skipped_device_queue": skipped_reason == "device_queue_busy",
                }
                shadow_result = copy.deepcopy(legacy_result)
                shadow_result["mode"] = "shadow"
                shadow_result["decision_source"] = "legacy"
                shadow_result["shadow_diff"] = diff
                shadow_result["dy_cli_shadow"] = skipped
                return shadow_result

            if not has_legacy:
                completed = async_result.event.is_set() or async_result.event.wait(
                    timeout=max(0.0, shadow_deadline - time.monotonic())
                )
                if completed and async_result.error is None:
                    cli_result = copy.deepcopy(async_result.result or {})
                elif completed:
                    cli_result = self._no_match_result(
                        via="dy_cli",
                        mode="shadow",
                        title=title,
                        reason="cli_exception",
                        error=str(async_result.error),
                        ok=False,
                    )
                else:
                    cli_result = self._no_match_result(
                        via="dy_cli",
                        mode="shadow",
                        title=title,
                        reason="shadow_pending",
                        error="CLI readback still running; legacy result returned without waiting",
                        ok=False,
                        pending=True,
                    )
                    self._record_metric(
                        "readback_shadow_pending",
                        target=target,
                        ok=False,
                        mode="shadow",
                    )
                self._record_metric(
                    "readback_shadow_observation",
                    target=target,
                    ok=bool(cli_result.get("matched")),
                    mode="shadow",
                )
                return self._no_match_result(
                    via="legacy_required",
                    mode="shadow",
                    title=title,
                    reason="legacy_result_unavailable",
                    error="shadow mode requires legacy_reader or legacy_result",
                    cli_shadow=cli_result,
                    needs_legacy_confirmation=True,
                )

            try:
                legacy_raw = self._call_legacy(record)  # legacy errors must not be hidden
            except Exception:
                raise
            legacy_result = _normalize_legacy_result(legacy_raw, default_title=title or None)
            completed = async_result.event.is_set() or async_result.event.wait(
                timeout=max(0.0, shadow_deadline - time.monotonic())
            )
            if not completed:
                cli_result = self._no_match_result(
                    via="dy_cli",
                    mode="shadow",
                    title=title,
                    reason="shadow_pending",
                    error="CLI readback still running; legacy result returned without waiting",
                    ok=False,
                    pending=True,
                )
                self._record_metric(
                    "readback_shadow_pending", target=target, ok=False, mode="shadow"
                )
                diff = {
                    "match": None,
                    "diff_fields": [],
                    "legacy_matched": bool(legacy_result.get("matched")),
                    "cli_matched": None,
                    "pending": True,
                }
            elif async_result.error is not None:
                cli_result = self._no_match_result(
                    via="dy_cli",
                    mode="shadow",
                    title=title,
                    reason="cli_exception",
                    error=str(async_result.error),
                    ok=False,
                )
                diff = _compare_shadow(legacy_result, cli_result)
            else:
                cli_result = copy.deepcopy(async_result.result or {})
                diff = _compare_shadow(legacy_result, cli_result)
            shadow_result = copy.deepcopy(legacy_result)
            shadow_result["mode"] = "shadow"
            shadow_result["decision_source"] = "legacy"
            shadow_result["shadow_diff"] = diff
            shadow_result["dy_cli_shadow"] = cli_result
            self._record_metric(
                "readback_shadow",
                target=target,
                ok=bool(legacy_result.get("matched")),
                mode="shadow",
                shadow_diff=diff.get("match") is False,
                diff_fields=diff["diff_fields"],
            )
            return shadow_result

        # --- primary: CLI first, immediate legacy fallback ------------------
        primary_deadline = time.monotonic() + self.primary_budget_s
        async_result, started_cli = self._start_cli_readback(
            target,
            title,
            published_at_ms,
            deadline=primary_deadline,
        )
        if not started_cli:
            skip_reason = "primary_inflight_skip"
            skip_error = "another CLI readback is already running for this device"
            skipped_pending_ops: Optional[Dict[str, Any]] = None
            if async_result.event.is_set() and isinstance(async_result.result, Mapping):
                existing_reason = async_result.result.get("reason")
                if existing_reason == "device_queue_busy":
                    skip_reason = "device_queue_busy"
                    skip_error = str(
                        async_result.result.get("error")
                        or "remote_ops still has queued/running dy_cli operations"
                    )
                    pending_value = async_result.result.get("pending_ops")
                    if isinstance(pending_value, Mapping):
                        skipped_pending_ops = copy.deepcopy(dict(pending_value))
            cli_result = self._no_match_result(
                via="dy_cli",
                mode="primary",
                title=title,
                reason=skip_reason,
                error=skip_error,
                ok=False,
                pending=True,
                skipped_inflight=True,
                skipped_device_queue=skip_reason == "device_queue_busy",
                pending_ops=skipped_pending_ops,
            )
            self._record_metric(
                "readback_device_queue_skip"
                if skip_reason == "device_queue_busy"
                else "readback_primary_inflight_skip",
                target=target,
                ok=False,
                mode="primary",
            )
        else:
            remaining = max(0.0, primary_deadline - time.monotonic())
            completed = async_result.event.is_set() or async_result.event.wait(timeout=remaining)
            if completed and async_result.error is not None:
                cli_result = self._no_match_result(
                    via="dy_cli",
                    mode="primary",
                    title=title,
                    reason="cli_exception",
                    error=str(async_result.error),
                    ok=False,
                )
            elif completed:
                cli_result = copy.deepcopy(async_result.result or {})
            else:
                cli_result = self._no_match_result(
                    via="dy_cli",
                    mode="primary",
                    title=title,
                    reason="budget_exhausted",
                    error="primary CLI readback budget exhausted; falling back to legacy",
                    error_code="PRIMARY_BUDGET_EXHAUSTED",
                    ok=False,
                    pending=True,
                )
                self._record_metric(
                    "readback_primary_budget_exhausted",
                    target=target,
                    ok=False,
                    mode="primary",
                )
        if cli_result.get("matched") and not self._cli_result_belongs_to_record(
            cli_result,
            title=title,
            published_at_ms=published_at_ms,
        ):
            cli_result = self._no_match_result(
                via="dy_cli",
                mode="primary",
                title=title,
                reason="result_scope_mismatch",
                error="CLI result title or publish time does not belong to this publish record",
                ok=False,
            )
        if cli_result.get("matched"):
            cli_result["mode"] = "primary"
            cli_result["via"] = "dy_cli"
            cli_result["fallback"] = False
            cli_result["duration_ms"] = int((time.monotonic() - started) * 1000)
            self._record_metric("readback_primary", target=target, ok=True, mode="primary", via="dy_cli")
            return cli_result

        fallback_reason = cli_result.get("reason") or cli_result.get("error") or "cli_no_match"
        if has_legacy:
            try:
                legacy_raw = self._call_legacy(record)
            except Exception as exc:
                self._record_metric(
                    "readback_primary_fallback",
                    target=target,
                    ok=False,
                    mode="primary",
                    error="legacy_reader_error",
                )
                return self._no_match_result(
                    via="dy_cli",
                    mode="primary",
                    title=title,
                    reason=fallback_reason,
                    error=str(exc),
                    ok=bool(cli_result.get("ok")),
                    fallback_from="dy_cli",
                    fallback_error=str(exc),
                    dy_cli_attempt=cli_result,
                    needs_legacy_confirmation=True,
                    **self._op_metadata(cli_result),
                )
            legacy_result = _normalize_legacy_result(legacy_raw, default_title=title or None)
            if not legacy_raw or not (isinstance(legacy_raw, Mapping) and legacy_raw.get("via")):
                legacy_result["via"] = "legacy_fallback"
            legacy_result["mode"] = "primary"
            legacy_result["fallback_from"] = "dy_cli"
            legacy_result["fallback_reason"] = fallback_reason
            legacy_result["dy_cli_attempt"] = cli_result
            legacy_result.update(self._op_metadata(cli_result))
            legacy_result["duration_ms"] = int((time.monotonic() - started) * 1000)
            self._record_metric(
                "readback_primary_fallback",
                target=target,
                ok=bool(legacy_result.get("matched")),
                mode="primary",
                error=fallback_reason,
            )
            return legacy_result

        cli_result["mode"] = "primary"
        cli_result["via"] = "dy_cli"
        cli_result["fallback"] = False
        cli_result["duration_ms"] = int((time.monotonic() - started) * 1000)
        cli_result["needs_legacy_confirmation"] = True
        self._record_metric(
            "readback_primary",
            target=target,
            ok=bool(cli_result.get("matched")),
            mode="primary",
            error=fallback_reason,
        )
        return cli_result


# ---------------------------------------------------------------------------
# Manual smoke CLI
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="DyCliProvider smoke / ops CLI")
    parser.add_argument("--customer", default=DEFAULT_CUSTOMER_ID)
    parser.add_argument("--device", default=DEFAULT_DEVICE_ID)
    parser.add_argument("--local-appdata", default=DEFAULT_LOCAL_APPDATA)
    parser.add_argument("--remote-pc", default=None)
    parser.add_argument("--mode", choices=VALID_MODES, default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    probe_p = sub.add_parser("probe", help="inspect CLI install/auth state")
    probe_p.add_argument("--force", action="store_true", help="ignore caches and mode-off skip")

    list_p = sub.add_parser("list", help="list own Douyin videos")
    list_p.add_argument("--min-time", type=int, default=0, help="inclusive lower bound in ms")
    list_p.add_argument("--max-time", type=int, default=0, help="exclusive upper bound in ms")
    list_p.add_argument("--count", type=int, default=5)

    text_p = sub.add_parser("text", help="fetch high_quality_text for a video id")
    text_p.add_argument("--video-id", required=True)
    text_p.add_argument("--no-cache", action="store_true")

    mode_p = sub.add_parser("mode", help="show effective switch mode")
    mode_p.add_argument("--platform", default="douyin")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    provider = DyCliProvider(
        remote_pc_path=args.remote_pc,
        mode=args.mode,
        default_customer_id=args.customer,
        default_device_id=args.device,
        default_local_appdata=args.local_appdata,
    )
    target = RemoteTarget(
        customer_id=args.customer,
        device_id=args.device,
        local_appdata=args.local_appdata,
    )
    if args.command == "probe":
        result = provider.probe(target, force=args.force)
        exit_code = 0 if result.get("available") else 1
    elif args.command == "list":
        result = provider.list_videos(
            target, min_time_ms=args.min_time, max_time_ms=args.max_time, count=args.count
        )
        exit_code = 0 if result.get("ok") else 1
    elif args.command == "text":
        result = provider.get_text(target, args.video_id, use_cache=not args.no_cache)
        exit_code = 0 if result.get("ok") else 1
    elif args.command == "mode":
        platform = args.platform
        result = {
            "customer_id": args.customer,
            "device_id": args.device,
            "platform": normalize_platform(platform),
            "mode": provider.switch_table.mode_for(args.customer, args.device, platform),
            "valid_modes": list(VALID_MODES),
        }
        exit_code = 0
    else:  # pragma: no cover - argparse enforces choices
        parser.error("unknown command")
        return 2
    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2, default=str) + "\n")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

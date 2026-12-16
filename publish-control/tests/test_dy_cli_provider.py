#!/usr/bin/env python3
"""Stage-1 contract tests for the read-only douyin-open-cli provider.

The tests exercise the production stdout contracts (raw ``read`` output,
exit-0 JSON status failures, preserved AUTH_REQUIRED/LogID), the zero-queue
online check, off/shadow defaults, Python wrapper, command whitelist,
customer-side QR handling, deployment splitting, and readback budgets/threads.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "dy_cli_client", ROOT / "scripts"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import dy_cli_provider as dy  # noqa: E402
import dy_cli_run as wrapper  # noqa: E402


A_CUSTOMER = dy.DEFAULT_CUSTOMER_ID
A_DEVICE = dy.DEFAULT_DEVICE_ID
A_TARGET = dy.RemoteTarget()
CUSTOMER_LOCAL_APPDATA = r"C:\Users\example\AppData\Local"

DEFAULT_AUTH_STATUS: Dict[str, Any] = {
    "ok": True,
    "data": {
        "logged_in": True,
        "credential_status": "valid",
        "missing_scopes": [],
        "required_scopes": list(dy.REQUIRED_SCOPES),
        "token_expired": False,
        "reauthorization_required": False,
        "scope_verification": "verified",
    },
    "log_id": "LOG-AUTH-STATUS",
}


def make_wrapper_envelope(
    cli_args: Sequence[str],
    *,
    parsed: Any = None,
    stdout: Optional[str] = None,
    stderr: str = "",
    exit_code: int = 0,
    timed_out: bool = False,
    cli_ok: Optional[bool] = None,
    ok: Optional[bool] = None,
    extra: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    if stdout is None:
        stdout = json.dumps(parsed, ensure_ascii=False) if parsed is not None else ""
    if cli_ok is None and isinstance(parsed, dict) and isinstance(parsed.get("ok"), bool):
        cli_ok = bool(parsed["ok"])
    if ok is None:
        ok = (not timed_out) and exit_code == 0
    envelope: Dict[str, Any] = {
        "ok": ok,
        "cli_ok": cli_ok,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "stdout": stdout,
        "stderr": stderr,
        "parsed": parsed,
        "parse_error": None,
        "fetched_at": "2026-12-16T00:00:00Z",
        "command_args": list(cli_args),
        "cli_path": r"C:\Users\example\AppData\Local\douyin-open-cli\bin\douyin-open-cli.exe",
        "result_path": r"C:\Users\example\AppData\Local\HuolongAgent\publish-worker\dy_cli\results\cli.json",
        "timeout_sec": 15,
    }
    if extra:
        envelope.update(extra)
    return envelope


def _extract_quoted_arg(command: str, flag: str) -> Optional[str]:
    match = re.search(re.escape(flag) + r'"\s+"([^"]*)"', command)
    if match:
        return match.group(1)
    match = re.search(re.escape(flag) + r'\s+"([^"]*)"', command)
    return match.group(1) if match else None


def parse_wrapper_command(command: str) -> Dict[str, Any]:
    if "dy_cli_run.py" not in command:
        raise AssertionError(f"not a wrapper command: {command}")
    args_b64 = _extract_quoted_arg(command, "--args-b64")
    if not args_b64:
        raise AssertionError(f"missing --args-b64: {command}")
    args = json.loads(base64.b64decode(args_b64).decode("utf-8"))
    return {
        "command": command,
        "args": args,
        "result_path": _extract_quoted_arg(command, "--result-path"),
        "cli_path": _extract_quoted_arg(command, "--cli-path"),
        "timeout_sec": _extract_quoted_arg(command, "--timeout-sec"),
        "allow_auth_login": "--allow-auth-login" in command,
        "display_qr": "--display-qr" in command,
    }


def video_list_payload(title: str = "expected title", video_id: int = 123456789) -> Dict[str, Any]:
    now_ms = int(time.time() * 1000)
    return {
        "ok": True,
        "data": {
            "items": [
                {
                    "item_id": video_id,
                    "title": title,
                    "create_time": now_ms,
                }
            ],
            "cursor": None,
            "has_more": False,
        },
        "log_id": "LOG-LIST",
    }


class FakeCliRouter:
    """Route wrapper commands to deterministic JSON result envelopes."""

    def __init__(
        self,
        responses: Optional[Sequence[Any]] = None,
        *,
        version: str = "1.0.12",
        version_envelope: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.responses = list(responses or [])
        self.version = version
        self.version_envelope = dict(version_envelope) if version_envelope else None
        self.seen_args: List[List[str]] = []
        self.seen_commands: List[str] = []

    def handle(self, command: str) -> tuple[str, str]:
        parsed_command = parse_wrapper_command(command)
        args = list(parsed_command["args"])
        self.seen_args.append(args)
        self.seen_commands.append(command)
        if args == ["--version"]:
            if self.version_envelope is not None:
                envelope = copy.deepcopy(self.version_envelope)
            else:
                envelope = make_wrapper_envelope(
                    args,
                    parsed=None,
                    stdout=f"douyin-open-cli version {self.version}\n",
                    cli_ok=None,
                )
        else:
            item: Any = (
                self.responses.pop(0)
                if self.responses
                else {"ok": True, "data": {}, "log_id": "LOG-DEFAULT"}
            )
            if callable(item):
                item = item(args)
            if isinstance(item, dict) and item.get("__wrapper_envelope__"):
                envelope = copy.deepcopy(item)
                envelope.pop("__wrapper_envelope__", None)
                envelope.setdefault("command_args", args)
            else:
                envelope = make_wrapper_envelope(args, parsed=item)
        result_path = parsed_command["result_path"]
        if not result_path:
            raise AssertionError(f"missing result path: {command}")
        return result_path, json.dumps(envelope, ensure_ascii=False)


class FakeTransport:
    """In-memory remote transport; deliberately has no ping method."""

    def __init__(
        self,
        router: Optional[FakeCliRouter] = None,
        *,
        online: bool = True,
        online_result: Optional[Mapping[str, Any]] = None,
        local_appdata: Optional[str] = CUSTOMER_LOCAL_APPDATA,
        local_appdata_output: Optional[str] = None,
        online_delay: float = 0.0,
        exec_started_event: Optional[threading.Event] = None,
        block_exec_event: Optional[threading.Event] = None,
        pending_ops_result: Optional[Mapping[str, Any]] = None,
        exec_override: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.router = router
        self.online = online
        self.online_result = dict(online_result) if online_result is not None else None
        self.local_appdata = local_appdata
        self.local_appdata_output = local_appdata_output
        self.online_delay = online_delay
        self.exec_started_event = exec_started_event
        self.block_exec_event = block_exec_event
        self.pending_ops_result = (
            copy.deepcopy(dict(pending_ops_result))
            if pending_ops_result is not None
            else None
        )
        self.exec_override = (
            copy.deepcopy(dict(exec_override)) if exec_override is not None else None
        )
        self.files: Dict[str, str] = {}
        self.online_calls: List[Any] = []
        self.exec_calls: List[Dict[str, Any]] = []
        self.read_calls: List[str] = []
        self.write_calls: List[Dict[str, Any]] = []
        self.pending_ops_calls: List[Dict[str, Any]] = []
        self.ping_calls: List[Any] = []

    def check_online(self, target: dy.RemoteTarget, timeout: int = 10) -> Dict[str, Any]:
        self.online_calls.append({"target": target, "timeout": timeout})
        if self.online_delay:
            time.sleep(self.online_delay)
        if self.online_result is not None:
            return copy.deepcopy(self.online_result)
        if self.online:
            result: Dict[str, Any] = {
                "ok": True,
                "online": True,
                "reachable": True,
                "authenticated": True,
                "status": "online",
                "source": "control_plane_http",
            }
            if self.local_appdata:
                result["local_appdata"] = self.local_appdata
            return result
        return {
            "ok": False,
            "online": False,
            "reachable": True,
            "authenticated": True,
            "status": "offline",
            "code": "AGENT_OFFLINE",
            "error": "customer device offline",
            "source": "control_plane_http",
        }

    def exec(self, target: dy.RemoteTarget, command: str, timeout: int = 45) -> Dict[str, Any]:
        self.exec_calls.append(
            {"target": target, "command": command, "timeout": timeout}
        )
        if self.exec_started_event is not None:
            self.exec_started_event.set()
        if self.block_exec_event is not None:
            self.block_exec_event.wait(5.0)
        if self.exec_override is not None:
            return copy.deepcopy(self.exec_override)
        if "echo %LOCALAPPDATA%" in command:
            output = (
                self.local_appdata_output
                if self.local_appdata_output is not None
                else (self.local_appdata or "") + "\r\n"
            )
            return {"ok": True, "status": "done", "exit_code": 0, "stdout": output, "stderr": ""}
        if self.router is None:
            return {"ok": True, "status": "done", "exit_code": 0, "stdout": "", "stderr": ""}
        result_path, payload = self.router.handle(command)
        self.files[result_path] = payload
        return {"ok": True, "status": "done", "exit_code": 0, "stdout": "", "stderr": ""}

    def check_pending_ops(
        self, target: dy.RemoteTarget, timeout: float = 2.0
    ) -> Dict[str, Any]:
        self.pending_ops_calls.append({"target": target, "timeout": timeout})
        if self.pending_ops_result is not None:
            return copy.deepcopy(self.pending_ops_result)
        return {
            "ok": False,
            "available": False,
            "pending": False,
            "count": 0,
            "op_ids": [],
            "ops": [],
            "source": "fake_transport",
            "code": "REMOTE_OPS_QUERY_UNAVAILABLE",
            "error": None,
        }

    def read_text(
        self, target: dy.RemoteTarget, remote_path: str, timeout: int = 15
    ) -> str:
        self.read_calls.append(remote_path)
        if remote_path in self.files:
            return self.files[remote_path]
        raise dy.RemoteTransportError("remote result file not found", code="REMOTE_READ_FAILED")

    def write_file(
        self,
        target: dy.RemoteTarget,
        remote_path: str,
        local_path: str | os.PathLike[str],
        timeout: int = 45,
    ) -> Dict[str, Any]:
        data = Path(local_path).read_bytes()
        self.write_calls.append(
            {
                "remote_path": remote_path,
                "local_path": str(local_path),
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
        return {"ok": True, "status": "done", "exit_code": 0, "bytes": len(data)}

    def exec_commands(self) -> List[str]:
        return [row["command"] for row in self.exec_calls]


class FakeControlPlane:
    def __init__(
        self,
        online: bool = True,
        *,
        local_appdata: str = CUSTOMER_LOCAL_APPDATA,
    ) -> None:
        self.online = online
        self.local_appdata = local_appdata
        self.calls: List[Dict[str, Any]] = []

    def check_device_online(
        self, customer_id: str, device_id: str, *, timeout: int = 10
    ) -> Dict[str, Any]:
        self.calls.append(
            {"customer_id": customer_id, "device_id": device_id, "timeout": timeout}
        )
        if not self.online:
            return {
                "ok": False,
                "online": False,
                "reachable": True,
                "authenticated": True,
                "status": "offline",
                "code": "AGENT_OFFLINE",
                "error": "offline",
                "source": "control_plane_http",
            }
        return {
            "ok": True,
            "online": True,
            "reachable": True,
            "authenticated": True,
            "status": "online",
            "local_appdata": self.local_appdata,
            "source": "control_plane_http",
        }


FAKE_REMOTE_PC_TEMPLATE = r'''#!/usr/bin/env python3
import base64
import hashlib
import json
import re
import sys

STATE_PATH = __STATE_PATH__


def load_state():
    with open(STATE_PATH, "r", encoding="utf-8") as handle:
        return json.load(handle)


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False)


def parse_args(argv):
    flags = {}
    rest = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            rest = argv[index + 1 :]
            break
        if token.startswith("--"):
            name = token[2:]
            if index + 1 < len(argv) and not argv[index + 1].startswith("--"):
                flags[name] = argv[index + 1]
                index += 2
            else:
                flags[name] = True
                index += 1
        else:
            rest.append(token)
            index += 1
    return flags, rest


def finish(state, payload, exit_code=0):
    save_state(state)
    raw = json.dumps(payload, ensure_ascii=False)
    limit = state.get("truncate_stdout_chars")
    if isinstance(limit, int) and limit > 0:
        raw = raw[:limit]
    sys.stdout.write(raw)
    raise SystemExit(exit_code)


argv = sys.argv[1:]
subcommand = argv[0]
flags, rest = parse_args(argv[1:])
state = load_state()
state.setdefault("calls", []).append(
    {"sub": subcommand, "argv": argv[1:], "flags": flags, "rest": rest}
)

if subcommand == "ping":
    finish(
        state,
        state.get(
            "ping_response",
            {"status": "failed", "code": "PING_FORBIDDEN", "error": "ping is not allowed"},
        ),
    )

if subcommand == "write":
    raw = open(flags["file"], "rb").read()
    state.setdefault("files", {})[flags["path"]] = base64.b64encode(raw).decode("ascii")
    state.setdefault("writes", []).append(
        {
            "path": flags["path"],
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
    )
    finish(state, {"status": "done", "ok": True, "path": flags["path"], "bytes": len(raw)})

if subcommand == "read":
    path = flags["path"]
    failures = state.get("read_failures", {})
    if path in failures:
        failure = failures[path]
        exit_code = int(failure.pop("_exit_code", 0)) if isinstance(failure, dict) else 0
        finish(state, failure, exit_code)
    files = state.get("files", {})
    if path not in files:
        finish(
            state,
            state.get(
                "missing_read",
                {"status": "failed", "code": "FILE_NOT_FOUND", "logid": "LOG-MISSING"},
            ),
        )
    text = base64.b64decode(files[path]).decode("utf-8", errors="replace")
    save_state(state)
    sys.stdout.write(text)
    raise SystemExit(0)

if subcommand == "exec":
    override = state.get("exec_override")
    if override is not None:
        if override.pop("_once", False):
            state.pop("exec_override", None)
        finish(state, override)
    command = rest[0] if rest else ""
    path_match = re.search(r'--result-path"\s+"([^"]+)"', command)
    if path_match:
        result_path = path_match.group(1)
        if "deploy_result.json" in result_path:
            payload = state.get(
                "deploy_result",
                {
                    "ok": True,
                    "installed": True,
                    "zip_sha256_ok": True,
                    "wrapper_ok": True,
                    "version_ok": True,
                    "cli_sha256": state.get("expected_exe_sha256", ""),
                    "errors": [],
                },
            )
        else:
            b64_match = re.search(r'--args-b64"\s+"([^"]+)"', command)
            cli_args = (
                json.loads(base64.b64decode(b64_match.group(1)).decode("utf-8"))
                if b64_match
                else []
            )
            if cli_args == ["--version"]:
                payload = state.get(
                    "version_payload",
                    {
                        "ok": True,
                        "cli_ok": None,
                        "exit_code": 0,
                        "timed_out": False,
                        "stdout": "douyin-open-cli version 1.0.12\n",
                        "stderr": "",
                        "parsed": None,
                        "parse_error": None,
                        "fetched_at": "2026-12-16T00:00:00Z",
                    },
                )
            else:
                key = json.dumps(cli_args, ensure_ascii=False)
                payload = state.get("payload_by_args", {}).get(key)
                if payload is None:
                    payload = state.get(
                        "wrapper_payload",
                        {
                            "ok": True,
                            "cli_ok": True,
                            "exit_code": 0,
                            "timed_out": False,
                            "stdout": "",
                            "stderr": "",
                            "parsed": {"ok": True, "data": {}},
                            "parse_error": None,
                            "fetched_at": "2026-12-16T00:00:00Z",
                        },
                    )
        state.setdefault("files", {})[result_path] = base64.b64encode(
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
        ).decode("ascii")
    finish(state, state.get("exec_success", {"status": "done", "ok": True, "exit_code": 0}))

finish(state, {"status": "failed", "code": "UNKNOWN_SUBCOMMAND", "error": subcommand})
'''


def write_state(root: Path, state: Mapping[str, Any]) -> None:
    (root / "remote_state.json").write_text(
        json.dumps(dict(state), ensure_ascii=False), encoding="utf-8"
    )


def read_state(root: Path) -> Dict[str, Any]:
    return json.loads((root / "remote_state.json").read_text(encoding="utf-8"))


def make_fake_remote_pc(root: Path, state: Mapping[str, Any]) -> Path:
    write_state(root, state)
    script = root / "fake_remote_pc.py"
    script.write_text(
        FAKE_REMOTE_PC_TEMPLATE.replace(
            "__STATE_PATH__", json.dumps(str(root / "remote_state.json"))
        ),
        encoding="utf-8",
    )
    return script


class FakeHTTPResponse:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self.status = status
        self._data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> "FakeHTTPResponse":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


class BaseProviderTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dy_cli_test_")
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = Path(self._tmp.name)
        self._providers: List[dy.DyCliProvider] = []

    def tearDown(self) -> None:
        for provider in self._providers:
            provider.shutdown(wait=True)

    def make_provider(
        self,
        *,
        online: bool = True,
        responses: Optional[Sequence[Any]] = None,
        online_result: Optional[Mapping[str, Any]] = None,
        local_appdata: Optional[str] = CUSTOMER_LOCAL_APPDATA,
        pending_ops_result: Optional[Mapping[str, Any]] = None,
        exec_override: Optional[Mapping[str, Any]] = None,
        **provider_kwargs: Any,
    ) -> tuple[dy.DyCliProvider, FakeTransport, FakeCliRouter]:
        router = FakeCliRouter(responses=responses)
        transport = FakeTransport(
            router,
            online=online,
            online_result=online_result,
            local_appdata=local_appdata,
            pending_ops_result=pending_ops_result,
            exec_override=exec_override,
        )
        provider = dy.DyCliProvider(transport=transport, **provider_kwargs)
        self._providers.append(provider)
        return provider, transport, router


class C1ProductionRemotePcTests(BaseProviderTestCase):
    def test_sandbox_remote_pc_is_removed_and_production_path_is_explicit(self) -> None:
        self.assertFalse((ROOT / "publish_control" / "remote_pc.py").exists())
        self.assertTrue((ROOT / "remote_pc.py").is_file())
        self.assertEqual(
            str(dy.PRODUCTION_REMOTE_PC),
            "/home/ubuntu/workflow/projects/publish_control/remote_pc.py",
        )
        transport = dy.SubprocessRemoteTransport()
        self.assertEqual(transport.remote_pc_path, dy.PRODUCTION_REMOTE_PC)
        self.assertFalse(hasattr(transport, "ping"))

    def test_missing_remote_pc_returns_structured_error_without_spawning(self) -> None:
        missing = self.tmpdir / "missing_remote_pc.py"
        transport = dy.SubprocessRemoteTransport(
            remote_pc_path=missing, python_executable=sys.executable
        )
        with mock.patch.object(dy.subprocess, "run") as run_mock:
            result = transport.exec(A_TARGET, "echo hi")
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "REMOTE_PC_NOT_FOUND")
        run_mock.assert_not_called()

    def test_control_plane_token_uses_control_admin_token(self) -> None:
        with mock.patch.dict(
            os.environ, {"CONTROL_ADMIN_TOKEN": "env-admin-token"}, clear=False
        ):
            client = dy.ControlPlaneClient(
                base_url="http://control.test",
                env_file=self.tmpdir / "does-not-exist.env",
            )
        self.assertEqual(client.token, "env-admin-token")
        self.assertEqual(dy._ENV_TOKEN_KEYS, ("CONTROL_ADMIN_TOKEN",))


class C2ProductionStdoutContractTests(BaseProviderTestCase):
    def _transport(self, state: Mapping[str, Any]) -> dy.SubprocessRemoteTransport:
        script = make_fake_remote_pc(self.tmpdir, state)
        return dy.SubprocessRemoteTransport(
            remote_pc_path=script, python_executable=sys.executable
        )

    def test_exec_uses_customer_device_timeout_and_status_field(self) -> None:
        transport = self._transport(
            {
                "exec_override": {
                    "status": "failed",
                    "code": "AUTH_REQUIRED",
                    "logid": "LOG-C2-FAIL",
                    "error": "auth required",
                }
            }
        )
        result = transport.exec(A_TARGET, "echo hi", timeout=12)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["code"], "AUTH_REQUIRED")
        self.assertEqual(result["logid"], "LOG-C2-FAIL")
        self.assertFalse(result.get("timed_out", False))
        call = read_state(self.tmpdir)["calls"][-1]
        self.assertEqual(call["sub"], "exec")
        self.assertEqual(call["flags"]["customer"], A_CUSTOMER)
        self.assertEqual(call["flags"]["device"], A_DEVICE)
        self.assertEqual(call["flags"]["timeout"], "12")

        write_state(
            self.tmpdir,
            {
                "exec_override": {
                    "status": "timeout",
                    "code": "REMOTE_TIMEOUT",
                    "logid": "LOG-T",
                }
            },
        )
        timed_out = transport.exec(A_TARGET, "echo hi")
        self.assertFalse(timed_out["ok"])
        self.assertEqual(timed_out["status"], "timeout")
        self.assertTrue(timed_out["timed_out"])
        self.assertEqual(timed_out["code"], "REMOTE_TIMEOUT")
        self.assertEqual(timed_out["logid"], "LOG-T")

        write_state(self.tmpdir, {"exec_override": {"status": "queued_unknown"}})
        unknown = transport.exec(A_TARGET, "echo hi")
        self.assertFalse(unknown["ok"])
        self.assertEqual(unknown["code"], "REMOTE_STATUS_QUEUED_UNKNOWN")

    def test_exec_status_done_is_success(self) -> None:
        transport = self._transport(
            {"exec_success": {"status": "done", "ok": True, "stdout": "fine"}}
        )
        result = transport.exec(A_TARGET, "echo hi")
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["stdout"], "fine")

    def test_read_success_is_raw_file_content_even_for_failed_cli_json(self) -> None:
        version_path = r"C:\remote\version.txt"
        wrapper_path = r"C:\remote\cli_result.json"
        raw_cli_path = r"C:\remote\direct_cli_error.json"
        wrapper_envelope = make_wrapper_envelope(
            ["auth", "status", "--output", "json"],
            parsed={
                "ok": False,
                "error": {"code": "AUTH_REQUIRED", "message": "login required"},
                "log_id": "LOG-CLI-77",
            },
            cli_ok=False,
        )
        direct_cli = {
            "ok": False,
            "error": {"code": "AUTH_REQUIRED", "message": "login required"},
            "log_id": "LOG-CLI-88",
        }
        files = {
            version_path: base64.b64encode(
                b"douyin-open-cli version 1.0.12\n"
            ).decode("ascii"),
            wrapper_path: base64.b64encode(
                json.dumps(wrapper_envelope, ensure_ascii=False).encode("utf-8")
            ).decode("ascii"),
            raw_cli_path: base64.b64encode(
                json.dumps(direct_cli, ensure_ascii=False).encode("utf-8")
            ).decode("ascii"),
        }
        transport = self._transport({"files": files})
        self.assertEqual(
            transport.read_text(A_TARGET, version_path),
            "douyin-open-cli version 1.0.12\n",
        )
        wrapper_text = transport.read_text(A_TARGET, wrapper_path)
        self.assertEqual(json.loads(wrapper_text), wrapper_envelope)
        self.assertIn("AUTH_REQUIRED", wrapper_text)
        self.assertIn("LOG-CLI-77", wrapper_text)
        direct_text = transport.read_text(A_TARGET, raw_cli_path)
        self.assertEqual(json.loads(direct_text), direct_cli)
        self.assertIn("LOG-CLI-88", direct_text)

    def test_read_failure_status_json_preserves_code_and_logid(self) -> None:
        path = r"C:\remote\missing.json"
        for exit_code in (0, 3):
            with self.subTest(exit_code=exit_code):
                transport = self._transport(
                    {
                        "read_failures": {
                            path: {
                                "_exit_code": exit_code,
                                "status": "failed",
                                "code": "AUTH_REQUIRED",
                                "logid": f"LOG-READ-{exit_code}",
                                "error": "auth required",
                            }
                        }
                    }
                )
                with self.assertRaises(dy.RemoteTransportError) as caught:
                    transport.read_text(A_TARGET, path)
                self.assertEqual(caught.exception.code, "AUTH_REQUIRED")
                self.assertEqual(caught.exception.logid, f"LOG-READ-{exit_code}")
                self.assertEqual(caught.exception.status, "failed")

    def test_probe_reads_raw_version_and_auth_status_through_fake_production(self) -> None:
        auth_args = ["auth", "status", "--output", "json"]
        state = {
            "payload_by_args": {
                json.dumps(auth_args, ensure_ascii=False): make_wrapper_envelope(
                    auth_args, parsed=DEFAULT_AUTH_STATUS
                )
            }
        }
        script = make_fake_remote_pc(self.tmpdir, state)
        transport = dy.SubprocessRemoteTransport(
            remote_pc_path=script,
            python_executable=sys.executable,
            control_plane_client=FakeControlPlane(True),
        )
        provider = dy.DyCliProvider(transport=transport)
        self._providers.append(provider)
        result = provider.probe(A_TARGET)
        self.assertTrue(result["installed"])
        self.assertEqual(result["version"], "1.0.12")
        self.assertTrue(result["version_ok"])
        self.assertTrue(result["logged_in"])
        self.assertTrue(result["available"])
        self.assertEqual(result["logid"], "LOG-AUTH-STATUS")
        self.assertNotIn("ping", [row["sub"] for row in read_state(self.tmpdir)["calls"]])

    def test_probe_preserves_auth_required_and_logid(self) -> None:
        auth_args = ["auth", "status", "--output", "json"]
        error_payload = {
            "ok": False,
            "error": {"code": "AUTH_REQUIRED", "message": "login required"},
            "log_id": "LOG-CLI-9",
        }
        state = {
            "payload_by_args": {
                json.dumps(auth_args, ensure_ascii=False): make_wrapper_envelope(
                    auth_args, parsed=error_payload, cli_ok=False
                )
            }
        }
        script = make_fake_remote_pc(self.tmpdir, state)
        transport = dy.SubprocessRemoteTransport(
            remote_pc_path=script,
            python_executable=sys.executable,
            control_plane_client=FakeControlPlane(True),
        )
        provider = dy.DyCliProvider(transport=transport)
        self._providers.append(provider)
        result = provider.probe(A_TARGET)
        self.assertFalse(result["available"])
        self.assertEqual(result["error_code"], "AUTH_REQUIRED")
        self.assertEqual(result["logid"], "LOG-CLI-9")

    def test_list_videos_preserves_cli_business_error_and_logid(self) -> None:
        provider, _transport, _router = self.make_provider(
            responses=[
                {
                    "ok": False,
                    "error": {"code": "AUTH_REQUIRED", "message": "login required"},
                    "log_id": "LOG-LIST-ERR",
                }
            ]
        )
        result = provider.list_videos(A_TARGET, count=5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "AUTH_REQUIRED")
        self.assertEqual(result["logid"], "LOG-LIST-ERR")

    def test_truncated_failed_exec_stdout_is_failure_not_ok(self) -> None:
        for status, code in (
            ("failed", "REMOTE_WRAPPER_FAILED"),
            ("timeout", "REMOTE_TIMEOUT"),
        ):
            with self.subTest(status=status):
                transport = self._transport(
                    {
                        "truncate_stdout_chars": 4000,
                        "exec_override": {
                            "status": status,
                            "code": code,
                            "logid": f"LOG-TRUNC-{status}",
                            "op_id": f"op-trunc-{status}",
                            "stderr": "traceback line " * 600,
                        },
                    }
                )
                result = transport.exec(A_TARGET, "echo hi")
                self.assertFalse(result["ok"])
                self.assertTrue(result["truncated"])
                self.assertEqual(result["status"], status)
                self.assertEqual(result["code"], code)
                self.assertEqual(result["error_code"], code)
                self.assertEqual(result["logid"], f"LOG-TRUNC-{status}")
                self.assertEqual(result["op_id"], f"op-trunc-{status}")
                self.assertEqual(bool(result.get("timed_out")), status == "timeout")

    def test_provider_does_not_wrap_truncated_failure_as_success(self) -> None:
        truncated_text = json.dumps(
            {
                "status": "failed",
                "code": "WRAPPER_CRASH",
                "logid": "LOG-TRUNC-PROVIDER",
                "error": "wrapper crashed",
                "stderr": "x" * 5000,
            },
            ensure_ascii=False,
        )[:4000]
        provider, transport, _router = self.make_provider(
            exec_override={
                "ok": True,
                "status": "done",
                "exit_code": 0,
                "stdout": truncated_text,
                "stderr": "",
            }
        )
        target = dy.RemoteTarget(
            customer_id=A_CUSTOMER,
            device_id=A_DEVICE,
            local_appdata=CUSTOMER_LOCAL_APPDATA,
        )
        result = provider._invoke_cli(target, ["--version"])
        self.assertFalse(result["transport_ok"])
        self.assertEqual(result["error_code"], "WRAPPER_CRASH")
        self.assertEqual(result["logid"], "LOG-TRUNC-PROVIDER")
        self.assertEqual(len(transport.exec_calls), 1)


class C3ZeroQueueOnlineTests(BaseProviderTestCase):
    def test_control_plane_online_check_is_get_require_online(self) -> None:
        payload = {
            "device": {
                "customer_id": "c_other",
                "device_id": "d_other",
                "online": True,
                "local_appdata": CUSTOMER_LOCAL_APPDATA,
            }
        }
        with mock.patch(
            "urllib.request.urlopen", return_value=FakeHTTPResponse(payload)
        ) as urlopen_mock:
            client = dy.ControlPlaneClient(
                base_url="http://control.test/", token="admin-token-x"
            )
            result = client.check_device_online("c_other", "d_other")
        request = urlopen_mock.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(
            request.full_url,
            "http://control.test/api/customers/c_other/devices/select"
            "?device_id=d_other&require_online=1",
        )
        headers = {key.lower(): value for key, value in request.header_items()}
        self.assertEqual(headers.get("authorization"), "Bearer admin-token-x")
        self.assertEqual(headers.get("x-admin-token"), "admin-token-x")
        self.assertTrue(result["online"])
        self.assertEqual(result["local_appdata"], CUSTOMER_LOCAL_APPDATA)
        self.assertEqual(result["source"], "control_plane_http")

    def test_control_plane_offline_response_is_zero_queue(self) -> None:
        with mock.patch(
            "urllib.request.urlopen", return_value=FakeHTTPResponse({"devices": []})
        ):
            client = dy.ControlPlaneClient(
                base_url="http://control.test", token="admin-token-x"
            )
            result = client.check_device_online("c_other", "d_other")
        self.assertFalse(result["online"])
        self.assertEqual(result["code"], "AGENT_OFFLINE")

    def test_offline_readback_does_not_call_exec_read_or_write(self) -> None:
        provider, transport, _router = self.make_provider(online=False)
        result = provider.readback(
            {
                "customer_id": A_CUSTOMER,
                "device_id": A_DEVICE,
                "platform": "douyin",
                "title": "x",
                "legacy_reader": lambda _record: {"matched": True, "video_id": "123"},
            }
        )
        self.assertTrue(provider.wait_for_background_tasks(1.0))
        self.assertTrue(result["matched"])
        self.assertEqual(transport.exec_calls, [])
        self.assertEqual(transport.read_calls, [])
        self.assertEqual(transport.write_calls, [])
        self.assertGreaterEqual(len(transport.online_calls), 1)

    def test_offline_control_plane_never_invokes_remote_pc_subprocess(self) -> None:
        script = make_fake_remote_pc(self.tmpdir, {"calls": []})
        transport = dy.SubprocessRemoteTransport(
            remote_pc_path=script,
            python_executable=sys.executable,
            control_plane_client=FakeControlPlane(False),
        )
        provider = dy.DyCliProvider(transport=transport)
        self._providers.append(provider)
        result = provider.list_videos(A_TARGET, count=5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "AGENT_OFFLINE")
        self.assertEqual(read_state(self.tmpdir)["calls"], [])

    def test_control_plane_last_seen_tightens_online_window_to_fifteen_seconds(self) -> None:
        now_s = time.time()
        for age_s, expected_online in ((20, False), (5, True)):
            with self.subTest(age_s=age_s):
                payload = {
                    "device": {
                        "customer_id": "c_other",
                        "device_id": "d_other",
                        "online": True,
                        "last_seen": int((now_s - age_s) * 1000),
                        "local_appdata": CUSTOMER_LOCAL_APPDATA,
                    }
                }
                with mock.patch(
                    "urllib.request.urlopen", return_value=FakeHTTPResponse(payload)
                ):
                    client = dy.ControlPlaneClient(
                        base_url="http://control.test", token="admin-token-x"
                    )
                    result = client.check_device_online("c_other", "d_other")
                self.assertEqual(result["online"], expected_online)
                if not expected_online:
                    self.assertEqual(result["status"], "offline")
                    self.assertEqual(result["code"], "AGENT_OFFLINE")

    def test_provider_online_check_tightens_last_seen_from_transport(self) -> None:
        now_ms = int(time.time() * 1000)
        for age_s, expected_online in ((20, False), (5, True)):
            with self.subTest(age_s=age_s):
                provider, _transport, _router = self.make_provider(
                    online_result={
                        "ok": True,
                        "online": True,
                        "reachable": True,
                        "authenticated": True,
                        "status": "online",
                        "last_seen": now_ms - age_s * 1000,
                        "local_appdata": CUSTOMER_LOCAL_APPDATA,
                    }
                )
                result = provider.check_online(A_TARGET, force=True)
                self.assertEqual(result["online"], expected_online)
                if not expected_online:
                    self.assertEqual(result["status"], "offline")


class C4DefaultsAndTargetTests(BaseProviderTestCase):
    def test_global_default_is_off_and_only_machine_a_douyin_is_shadow(self) -> None:
        self.assertEqual(dy.DEFAULT_MODE, "off")
        self.assertEqual(
            dy.DEFAULT_SWITCHES,
            {A_CUSTOMER: {A_DEVICE: {"douyin": "shadow"}}},
        )
        provider, _transport, _router = self.make_provider()
        self.assertEqual(
            provider.mode_for(
                {"customer_id": A_CUSTOMER, "device_id": A_DEVICE, "platform": "douyin"}
            ),
            "shadow",
        )
        self.assertEqual(
            provider.mode_for(
                {
                    "customer_id": A_CUSTOMER,
                    "device_id": A_DEVICE,
                    "platform": "env_2:douyin",
                }
            ),
            "shadow",
        )
        self.assertEqual(
            provider.mode_for(
                {"customer_id": "c_other", "device_id": A_DEVICE, "platform": "douyin"}
            ),
            "off",
        )
        self.assertEqual(
            provider.mode_for(
                {"customer_id": A_CUSTOMER, "device_id": "d_other", "platform": "douyin"}
            ),
            "off",
        )
        self.assertEqual(
            provider.mode_for(
                {"customer_id": A_CUSTOMER, "device_id": A_DEVICE, "platform": "kuaishou"}
            ),
            "off",
        )
        self.assertEqual(
            provider.mode_for({"customer_id": "c_other", "device_id": "d_other"}),
            "off",
        )

    def test_readback_missing_customer_or_device_uses_legacy_without_default_target(self) -> None:
        provider, transport, _router = self.make_provider()
        result = provider.readback(
            {
                "title": "x",
                "channel": "env_2:douyin",
                "legacy_reader": lambda _record: {
                    "matched": True,
                    "video_id": "555",
                    "via": "legacy",
                },
            }
        )
        self.assertTrue(result["matched"])
        self.assertEqual(result["video_id"], "555")
        self.assertEqual(result["via"], "legacy")
        self.assertEqual(transport.online_calls, [])
        self.assertEqual(transport.exec_calls, [])
        self.assertEqual(transport.read_calls, [])

        no_legacy = provider.readback({"title": "x", "channel": "env_2:douyin"})
        self.assertFalse(no_legacy["matched"])
        self.assertEqual(no_legacy["via"], "legacy")
        self.assertEqual(no_legacy["reason"], "missing_customer_or_device")
        self.assertEqual(transport.exec_calls, [])

    def test_local_appdata_is_read_from_customer_machine(self) -> None:
        self.assertEqual(dy.DEFAULT_LOCAL_APPDATA, "")
        provider, transport, _router = self.make_provider(
            local_appdata=None,
            online_result={
                "ok": True,
                "online": True,
                "reachable": True,
                "authenticated": True,
                "status": "online",
            },
        )
        transport.local_appdata_output = r"C:\Users\example\AppData\Local" + "\r\n"
        result = provider.invoke_cli_command(A_TARGET, ["--version"])
        self.assertTrue(result["transport_ok"])
        commands = transport.exec_commands()
        self.assertIn("echo %LOCALAPPDATA%", commands[0])
        self.assertIn(
            r"C:\Users\example\AppData\Local\HuolongAgent\publish-worker\.venv\Scripts\python.exe",
            commands[1],
        )
        self.assertNotIn("huang", " ".join(commands))

    def test_local_appdata_from_control_plane_record_avoids_fallback_exec(self) -> None:
        customer_appdata = r"D:\Profiles\bob\AppData\Local"
        provider, transport, _router = self.make_provider(
            online_result={
                "ok": True,
                "online": True,
                "reachable": True,
                "authenticated": True,
                "status": "online",
                "local_appdata": customer_appdata,
            }
        )
        result = provider.invoke_cli_command(A_TARGET, ["--version"])
        self.assertTrue(result["transport_ok"])
        commands = transport.exec_commands()
        self.assertEqual(len(commands), 1)
        self.assertIn(customer_appdata + r"\HuolongAgent\publish-worker\dy_cli\dy_cli_run.py", commands[0])
        self.assertNotIn("echo %LOCALAPPDATA%", commands[0])

    def test_missing_local_appdata_degrades_without_hardcoded_profile(self) -> None:
        provider, transport, _router = self.make_provider(
            local_appdata=None,
            online_result={
                "ok": True,
                "online": True,
                "reachable": True,
                "authenticated": True,
                "status": "online",
            },
        )
        transport.local_appdata_output = "\r\n"
        result = provider.invoke_cli_command(A_TARGET, ["--version"])
        self.assertFalse(result["transport_ok"])
        self.assertEqual(result["error_code"], "LOCAL_APPDATA_UNRESOLVED")
        self.assertEqual(len(transport.exec_calls), 1)


class C5PythonWrapperTests(BaseProviderTestCase):
    def test_wrapper_command_uses_publish_worker_venv_python(self) -> None:
        target = dy.RemoteTarget(
            customer_id=A_CUSTOMER,
            device_id=A_DEVICE,
            local_appdata=r"C:\Users\example\AppData\Local",
        )
        command = dy.build_wrapper_command(
            target,
            ["--version"],
            r"C:\Users\example\AppData\Local\HuolongAgent\publish-worker\dy_cli\results\cli.json",
            15,
        )
        self.assertTrue(command.startswith("cmd /c "))
        self.assertIn(
            r"C:\Users\example\AppData\Local\HuolongAgent\publish-worker\.venv\Scripts\python.exe",
            command,
        )
        self.assertIn(
            r"C:\Users\example\AppData\Local\HuolongAgent\publish-worker\dy_cli\dy_cli_run.py",
            command,
        )
        self.assertNotIn("powershell", command.lower())
        self.assertNotIn("dy_cli_run.ps1", command.lower())
        parsed = parse_wrapper_command(command)
        self.assertEqual(parsed["args"], ["--version"])
        self.assertEqual(parsed["timeout_sec"], "15")

    def test_placeholder_local_appdata_is_rejected(self) -> None:
        for value in ("", "%LOCALAPPDATA%", "$env:LOCALAPPDATA"):
            with self.subTest(value=value):
                target = dy.RemoteTarget(local_appdata=value)
                with self.assertRaises(ValueError):
                    dy.build_wrapper_command(target, ["--version"], r"C:\x\out.json", 15)

    def test_powershell_artifacts_are_removed(self) -> None:
        self.assertFalse((ROOT / "client" / "dy_cli_run.ps1").exists())
        self.assertFalse((ROOT / "scripts" / "deploy_dy_cli.ps1").exists())
        self.assertFalse((ROOT / "client" / "dy_cli_run.py").exists())
        self.assertFalse((ROOT / "client" / "dy_cli_deploy.py").exists())
        self.assertTrue((ROOT / "dy_cli_client" / "dy_cli_run.py").is_file())
        self.assertTrue((ROOT / "dy_cli_client" / "dy_cli_deploy.py").is_file())


class C6WhitelistAndQrTests(BaseProviderTestCase):
    def test_cli_whitelist_allows_only_read_commands(self) -> None:
        allowed = [
            ["--version"],
            ["auth", "status", "--output", "json"],
            ["video", "list", "--count", "5", "--output", "json"],
            ["video", "list", "--min-time", "0", "--max-time", "2000"],
            ["video", "text", "--video-id", "123", "--output", "json"],
            ["video", "text", "--video-id", "123", "--dry-run"],
        ]
        for args in allowed:
            with self.subTest(args=args):
                self.assertEqual(dy.validate_cli_args(args), args)

        allowed_manual = [
            ["auth", "login", "--begin", "--output", "json"],
            ["auth", "login", "--begin", "--force"],
            ["auth", "login", "--complete", "--output", "json"],
        ]
        for args in allowed_manual:
            with self.subTest(args=args):
                self.assertEqual(
                    dy.validate_cli_args(args, allow_auth_login=True), args
                )

        rejected = [
            ["auth", "logout"],
            ["--debug-unsafe"],
            ["auth", "status", "--debug"],
            ["self", "update"],
            ["video", "list", "--unknown"],
            ["video", "text", "--video-id", "abc"],
            ["video", "list", "--count", "31"],
            ["video", "list", "--count", "5", "--count", "6"],
            ["auth", "login", "--begin"],
            ["auth", "login", "--begin", "--complete"],
        ]
        for args in rejected:
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    dy.validate_cli_args(args)
        with self.assertRaises(ValueError):
            dy.validate_cli_args(
                ["auth", "login", "--complete", "--force"], allow_auth_login=True
            )

    def test_invoke_cli_command_rejects_auth_login_and_debug_without_transport(self) -> None:
        provider, transport, _router = self.make_provider()
        for args in (
            ["auth", "login", "--begin"],
            ["auth", "logout"],
            ["self", "update"],
            ["--debug-unsafe"],
            ["video", "list", "--debug"],
        ):
            with self.subTest(args=args):
                result = provider.invoke_cli_command(A_TARGET, args)
                self.assertEqual(result["error_code"], "CLI_COMMAND_FORBIDDEN")
        self.assertEqual(transport.online_calls, [])
        self.assertEqual(transport.exec_calls, [])

    def test_manual_auth_displays_qr_locally_and_never_returns_qr_payload(self) -> None:
        qr_path = r"C:\Users\example\AppData\Local\Temp\dy-login-qr.png"
        pending = {
            "ok": True,
            "data": {
                "status": "pending",
                "expires_at": "2026-12-16T01:00:00Z",
                "retry_after_seconds": 5,
                "qr_image_path": qr_path,
                "qr_content": "SECRET-QR-PAYLOAD",
                "qr_base64": "U0VDUkVULVFS",
            },
            "log_id": "LOG-LOGIN-BEGIN",
        }
        provider, transport, router = self.make_provider(responses=[])
        router.responses.append(
            {
                "__wrapper_envelope__": True,
                **make_wrapper_envelope(
                    ["auth", "login", "--begin", "--output", "json"],
                    parsed=pending,
                    extra={
                        "qr_displayed_local": True,
                        "qr_display_error": None,
                    },
                ),
            }
        )
        result = provider.invoke_manual_auth_command(
            A_TARGET, ["auth", "login", "--begin", "--output", "json"]
        )
        self.assertTrue(result["transport_ok"])
        self.assertTrue(result["cli_ok"])
        self.assertTrue(result["qr_displayed_local"])
        serialized = json.dumps(result, ensure_ascii=False)
        for forbidden in ("qr_image_path", "SECRET-QR-PAYLOAD", "U0VDUkVULVFS", qr_path):
            self.assertNotIn(forbidden, serialized)
        command = transport.exec_calls[-1]["command"]
        self.assertIn("--allow-auth-login", command)
        self.assertIn("--display-qr", command)
        self.assertIn(".venv\\Scripts\\python.exe", command)
        self.assertNotIn("powershell", command.lower())

        router.responses.append({"ok": True, "data": {"status": "success"}})
        provider.invoke_manual_auth_command(
            A_TARGET, ["auth", "login", "--complete", "--output", "json"]
        )
        complete_command = transport.exec_calls[-1]["command"]
        self.assertIn("--allow-auth-login", complete_command)
        self.assertNotIn("--display-qr", complete_command)

    def test_client_wrapper_displays_qr_locally_and_strips_it_from_result(self) -> None:
        qr_path = self.tmpdir / "login-qr.png"
        qr_path.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        result_path = self.tmpdir / "result.json"
        fake_cli = self.tmpdir / "douyin-open-cli.exe"
        fake_cli.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            f"print(json.dumps({{'ok': True, 'data': {{'status': 'pending', "
            f"'qr_image_path': {str(qr_path)!r}, 'qr_content': 'SECRET-QR', "
            f"'qr_displayed_local': True}}}}, ensure_ascii=False))\n",
            encoding="utf-8",
        )
        fake_cli.chmod(0o755)
        args_b64 = base64.b64encode(
            json.dumps(["auth", "login", "--begin", "--output", "json"]).encode("utf-8")
        ).decode("ascii")
        displayed: List[str] = []
        with mock.patch.object(
            wrapper, "display_qr_local", side_effect=lambda path: displayed.append(path)
        ):
            envelope = wrapper.run_cli(
                cli_path=str(fake_cli),
                result_path=str(result_path),
                args_b64=args_b64,
                timeout_sec=5,
                allow_auth_login=True,
                display_qr=True,
            )
        self.assertEqual(displayed, [str(qr_path)])
        self.assertTrue(envelope["ok"])
        self.assertTrue(envelope["qr_displayed_local"])
        serialized = json.dumps(envelope, ensure_ascii=False)
        self.assertNotIn("qr_image_path", serialized)
        self.assertNotIn("SECRET-QR", serialized)
        self.assertEqual(envelope["parsed"]["data"]["status"], "pending")
        wrapper.write_result_json(result_path, envelope)
        raw_result = result_path.read_bytes()
        self.assertFalse(raw_result.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"qr_image_path", raw_result)
        self.assertNotIn(b"SECRET-QR", raw_result)

    def test_client_wrapper_maps_qr_display_errors_and_scrubs_non_json(self) -> None:
        qr_path = self.tmpdir / "login-qr.png"
        qr_path.write_bytes(b"png")
        result_path = self.tmpdir / "result.json"
        fake_cli = self.tmpdir / "douyin-open-cli.exe"
        fake_cli.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            f"print(json.dumps({{'ok': True, 'data': {{'status': 'pending', "
            f"'qr_image_path': {str(qr_path)!r}}}}}))\n",
            encoding="utf-8",
        )
        fake_cli.chmod(0o755)
        args_b64 = base64.b64encode(
            json.dumps(["auth", "login", "--begin"]).encode("utf-8")
        ).decode("ascii")
        with mock.patch.object(wrapper, "display_qr_local", side_effect=FileNotFoundError("x")):
            envelope = wrapper.run_cli(
                cli_path=str(fake_cli),
                result_path=str(result_path),
                args_b64=args_b64,
                timeout_sec=5,
                allow_auth_login=True,
                display_qr=True,
            )
        self.assertFalse(envelope["qr_displayed_local"])
        self.assertEqual(envelope["qr_display_error"], "qr_image_missing")

        non_json_cli = self.tmpdir / "non-json-cli.exe"
        non_json_cli.write_text(
            "#!/usr/bin/env python3\n"
            f"print('qr_image_path={qr_path}')\n",
            encoding="utf-8",
        )
        non_json_cli.chmod(0o755)
        raw_envelope = wrapper.run_cli(
            cli_path=str(non_json_cli),
            result_path=str(result_path),
            args_b64=args_b64,
            timeout_sec=5,
            allow_auth_login=True,
            display_qr=True,
        )
        self.assertNotIn(str(qr_path), raw_envelope["stdout"])
        self.assertIn("<local-only>", raw_envelope["stdout"])
        self.assertEqual(wrapper._scrub_qr_text('qr_displayed_local": true'), 'qr_displayed_local": true')


class C8BudgetConcurrencyCleanupTests(BaseProviderTestCase):
    def test_primary_budget_default_and_hard_cap(self) -> None:
        provider, _transport, _router = self.make_provider()
        self.assertEqual(provider.primary_budget_s, 27.0)
        capped = dy.DyCliProvider(transport=FakeTransport(), primary_budget_s=99)
        self._providers.append(capped)
        self.assertEqual(capped.primary_budget_s, 30.0)

    def test_primary_budget_timeout_falls_back_to_legacy_and_cleans_thread(self) -> None:
        provider, transport, _router = self.make_provider(
            responses=[DEFAULT_AUTH_STATUS, video_list_payload()]
        )
        provider.switch_table.set_mode(A_CUSTOMER, A_DEVICE, "douyin", "primary")
        provider.primary_budget_s = 0.3
        transport.online_delay = 0.6
        result = provider.readback(
            {
                "customer_id": A_CUSTOMER,
                "device_id": A_DEVICE,
                "platform": "douyin",
                "title": "expected title",
                "legacy_result": {
                    "matched": True,
                    "video_id": "legacy-1",
                    "via": "legacy",
                },
            }
        )
        self.assertTrue(result["matched"])
        self.assertEqual(result["via"], "legacy")
        self.assertEqual(result["fallback_from"], "dy_cli")
        self.assertEqual(result["fallback_reason"], "budget_exhausted")
        self.assertEqual(
            provider.metrics_snapshot().get("readback_primary_budget_exhausted"), 1
        )
        self.assertTrue(provider.wait_for_background_tasks(2.0))
        self.assertEqual(provider._bg_threads, [])
        self.assertEqual(provider._inflight, {})
        self.assertTrue(provider.shutdown(wait=True))

    def test_shadow_single_flight_skips_and_records_metric(self) -> None:
        provider, transport, _router = self.make_provider(
            responses=[DEFAULT_AUTH_STATUS, video_list_payload()]
        )
        provider.shadow_wait_timeout_s = 0.02
        transport.exec_started_event = threading.Event()
        transport.block_exec_event = threading.Event()
        record = {
            "customer_id": A_CUSTOMER,
            "device_id": A_DEVICE,
            "platform": "douyin",
            "title": "expected title",
            "legacy_reader": lambda _record: {
                "matched": True,
                "video_id": "legacy-1",
                "via": "legacy",
            },
        }
        first = provider.readback(record)
        self.assertTrue(first["matched"])
        self.assertTrue(transport.exec_started_event.wait(1.0))
        second = provider.readback(record)
        self.assertTrue(second["dy_cli_shadow"]["skipped_inflight"])
        self.assertEqual(second["dy_cli_shadow"]["reason"], "shadow_inflight_skip")
        self.assertEqual(
            provider.metrics_snapshot().get("readback_shadow_inflight_skip"), 1
        )
        self.assertEqual(len(transport.exec_calls), 1)
        transport.block_exec_event.set()
        self.assertTrue(provider.wait_for_background_tasks(2.0))
        self.assertEqual(provider._bg_threads, [])
        self.assertEqual(provider._inflight, {})

    def test_thread_start_failure_does_not_leak_bookkeeping(self) -> None:
        provider, _transport, _router = self.make_provider()
        with mock.patch.object(
            threading.Thread, "start", side_effect=RuntimeError("cannot start")
        ):
            with self.assertRaises(RuntimeError):
                provider._start_cli_readback(
                    A_TARGET,
                    "title",
                    None,
                    deadline=time.monotonic() + 5.0,
                )
        self.assertEqual(provider._bg_threads, [])
        self.assertEqual(provider._inflight, {})


class C8R1R2ReviewFixTests(BaseProviderTestCase):
    def test_primary_concurrent_titles_do_not_reuse_other_records_readback(self) -> None:
        now_ms = int(time.time() * 1000)
        provider, transport, router = self.make_provider(
            responses=[
                DEFAULT_AUTH_STATUS,
                video_list_payload(title="标题甲", video_id=111),
            ]
        )
        provider.switch_table.set_mode(A_CUSTOMER, A_DEVICE, "douyin", "primary")
        transport.exec_started_event = threading.Event()
        transport.block_exec_event = threading.Event()
        self.addCleanup(transport.block_exec_event.set)
        alpha_result: Dict[str, Any] = {}

        def run_alpha() -> None:
            alpha_result.update(
                provider.readback(
                    {
                        "customer_id": A_CUSTOMER,
                        "device_id": A_DEVICE,
                        "platform": "douyin",
                        "title": "标题甲",
                        "published_at": now_ms,
                        "legacy_reader": lambda _record: {
                            "matched": False,
                            "video_id": None,
                            "via": "legacy",
                        },
                    }
                )
            )

        alpha_thread = threading.Thread(target=run_alpha)
        alpha_thread.start()
        self.assertTrue(transport.exec_started_event.wait(1.0))

        beta_result = provider.readback(
            {
                "customer_id": A_CUSTOMER,
                "device_id": A_DEVICE,
                "platform": "douyin",
                "title": "完全不同的乙视频",
                "published_at": now_ms,
                "legacy_reader": lambda _record: {
                    "matched": True,
                    "video_id": "legacy-beta",
                    "via": "legacy",
                },
            }
        )
        self.assertTrue(beta_result["matched"])
        self.assertEqual(beta_result["video_id"], "legacy-beta")
        self.assertEqual(beta_result["via"], "legacy")
        self.assertEqual(beta_result["fallback_from"], "dy_cli")
        self.assertEqual(beta_result["fallback_reason"], "primary_inflight_skip")
        self.assertNotEqual(beta_result["video_id"], "111")
        self.assertFalse(beta_result["dy_cli_attempt"]["matched"])
        self.assertEqual(
            provider.metrics_snapshot().get("readback_primary_inflight_skip"), 1
        )

        transport.block_exec_event.set()
        alpha_thread.join(timeout=3.0)
        self.assertFalse(alpha_thread.is_alive())
        self.assertTrue(alpha_result["matched"])
        self.assertEqual(alpha_result["video_id"], "111")
        self.assertEqual(alpha_result["title"], "标题甲")
        self.assertEqual(alpha_result["via"], "dy_cli")
        self.assertEqual(
            sum(1 for args in router.seen_args if args == ["--version"]), 1
        )
        self.assertTrue(provider.wait_for_background_tasks(2.0))

    def test_primary_scope_validation_requires_title_and_time_match(self) -> None:
        provider, _transport, _router = self.make_provider()
        now_ms = int(time.time() * 1000)
        result = {"title": "标题甲", "published_at_ms": now_ms}
        self.assertTrue(
            provider._cli_result_belongs_to_record(
                result, title="标题甲", published_at_ms=now_ms
            )
        )
        self.assertFalse(
            provider._cli_result_belongs_to_record(
                result, title="完全不同的乙视频", published_at_ms=now_ms
            )
        )
        stale = {"title": "标题甲", "published_at_ms": now_ms - 30 * 60 * 1000}
        self.assertFalse(
            provider._cli_result_belongs_to_record(
                stale, title="标题甲", published_at_ms=now_ms
            )
        )

    def test_budget_below_ten_seconds_never_enqueues_exec(self) -> None:
        provider, transport, _router = self.make_provider()
        target = dy.RemoteTarget(
            customer_id=A_CUSTOMER,
            device_id=A_DEVICE,
            local_appdata=CUSTOMER_LOCAL_APPDATA,
        )
        for remaining in (9.9, 6.0, 0.5):
            with self.subTest(remaining=remaining):
                result = provider._invoke_cli(
                    target,
                    ["--version"],
                    deadline=time.monotonic() + remaining,
                )
                self.assertFalse(result["transport_ok"])
                self.assertEqual(result["error_code"], "PRIMARY_BUDGET_EXHAUSTED")
        self.assertEqual(transport.exec_calls, [])
        self.assertEqual(transport.read_calls, [])
        self.assertIsNone(
            provider.resolve_local_appdata(
                dy.RemoteTarget(customer_id=A_CUSTOMER, device_id=A_DEVICE),
                deadline=time.monotonic() + 5.0,
            )
        )
        self.assertEqual(transport.exec_calls, [])

    def test_remote_ops_readonly_query_filters_pending_dy_cli_ops(self) -> None:
        db_path = self.tmpdir / "control.db"
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "CREATE TABLE remote_ops ("
                "id TEXT PRIMARY KEY, customer_id TEXT, device_id TEXT, "
                "command TEXT, status TEXT)"
            )
            conn.executemany(
                "INSERT INTO remote_ops VALUES (?, ?, ?, ?, ?)",
                [
                    ("op-queued", A_CUSTOMER, A_DEVICE, "dy_cli_run.py --version", "queued"),
                    ("op-running", A_CUSTOMER, A_DEVICE, "cmd /c dy-cli-wrapper", "running"),
                    ("op-done", A_CUSTOMER, A_DEVICE, "dy_cli_run.py", "done"),
                    ("op-other-cmd", A_CUSTOMER, A_DEVICE, "publish video", "queued"),
                    ("op-other-device", A_CUSTOMER, "d_other", "dy_cli_run.py", "queued"),
                    ("op-other-customer", "c_other", A_DEVICE, "dy_cli_run.py", "running"),
                ],
            )
            conn.commit()
        finally:
            conn.close()
        before = db_path.read_bytes()
        client = dy.ControlPlaneClient(
            base_url="http://control.test",
            token="admin-token-x",
            control_db_path=db_path,
        )
        with mock.patch("sqlite3.connect", wraps=sqlite3.connect) as connect_mock:
            result = client.check_pending_dy_cli_ops(A_CUSTOMER, A_DEVICE, timeout=1.0)
        self.assertTrue(result["available"])
        self.assertTrue(result["pending"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(set(result["op_ids"]), {"op-queued", "op-running"})
        uri = connect_mock.call_args.args[0]
        self.assertIn("mode=ro", uri)
        self.assertTrue(connect_mock.call_args.kwargs.get("uri"))
        self.assertEqual(db_path.read_bytes(), before)

        other_device = client.check_pending_dy_cli_ops(A_CUSTOMER, "d_other")
        self.assertTrue(other_device["available"])
        self.assertEqual(other_device["op_ids"], ["op-other-device"])
        idle = client.check_pending_dy_cli_ops(A_CUSTOMER, "d_none")
        self.assertTrue(idle["available"])
        self.assertFalse(idle["pending"])
        self.assertEqual(idle["op_ids"], [])

    def test_device_queue_busy_skips_primary_and_shadow_without_exec(self) -> None:
        pending = {
            "ok": True,
            "available": True,
            "pending": True,
            "count": 1,
            "op_ids": ["op-stale"],
            "ops": [{"id": "op-stale", "status": "running", "command": "dy_cli_run.py"}],
            "source": "control_db",
        }
        for mode in ("primary", "shadow"):
            with self.subTest(mode=mode):
                provider, transport, _router = self.make_provider(
                    pending_ops_result=pending
                )
                provider.switch_table.set_mode(A_CUSTOMER, A_DEVICE, "douyin", mode)
                result = provider.readback(
                    {
                        "customer_id": A_CUSTOMER,
                        "device_id": A_DEVICE,
                        "platform": "douyin",
                        "title": "expected title",
                        "legacy_reader": lambda _record: {
                            "matched": True,
                            "video_id": "legacy-1",
                            "via": "legacy",
                        },
                    }
                )
                self.assertTrue(result["matched"])
                self.assertEqual(result["video_id"], "legacy-1")
                cli = (
                    result["dy_cli_attempt"]
                    if mode == "primary"
                    else result["dy_cli_shadow"]
                )
                self.assertFalse(cli["matched"])
                self.assertEqual(cli["reason"], "device_queue_busy")
                self.assertTrue(cli["skipped_device_queue"])
                self.assertEqual(cli["pending_ops"]["op_ids"], ["op-stale"])
                self.assertEqual(transport.exec_calls, [])
                self.assertEqual(transport.online_calls, [])
                self.assertEqual(len(transport.pending_ops_calls), 1)
                self.assertEqual(
                    provider.metrics_snapshot().get("readback_device_queue_skip"), 1
                )

    def test_subprocess_transport_skips_when_control_db_has_pending_op(self) -> None:
        db_path = self.tmpdir / "control.db"
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "CREATE TABLE remote_ops ("
                "id TEXT PRIMARY KEY, customer_id TEXT, device_id TEXT, "
                "command TEXT, status TEXT)"
            )
            conn.execute(
                "INSERT INTO remote_ops VALUES (?, ?, ?, ?, ?)",
                ("op-db-1", A_CUSTOMER, A_DEVICE, "dy_cli_run.py --version", "queued"),
            )
            conn.commit()
        finally:
            conn.close()
        script = make_fake_remote_pc(self.tmpdir, {"calls": []})
        client = dy.ControlPlaneClient(
            base_url="http://127.0.0.1:1",
            token="admin-token-x",
            control_db_path=db_path,
        )
        transport = dy.SubprocessRemoteTransport(
            remote_pc_path=script,
            python_executable=sys.executable,
            control_plane_client=client,
        )
        provider = dy.DyCliProvider(transport=transport)
        self._providers.append(provider)
        provider.switch_table.set_mode(A_CUSTOMER, A_DEVICE, "douyin", "primary")
        result = provider.readback(
            {
                "customer_id": A_CUSTOMER,
                "device_id": A_DEVICE,
                "platform": "douyin",
                "title": "expected title",
                "legacy_result": {
                    "matched": True,
                    "video_id": "legacy-1",
                    "via": "legacy",
                },
            }
        )
        self.assertTrue(result["matched"])
        self.assertEqual(result["video_id"], "legacy-1")
        self.assertEqual(result["fallback_reason"], "device_queue_busy")
        self.assertTrue(result["dy_cli_attempt"]["skipped_device_queue"])
        self.assertEqual(
            result["dy_cli_attempt"]["pending_ops"]["op_ids"], ["op-db-1"]
        )
        self.assertEqual(read_state(self.tmpdir)["calls"], [])

    def test_exec_timeout_primary_readback_records_op_id_needs_reconcile(self) -> None:
        provider, transport, _router = self.make_provider(
            exec_override={
                "ok": False,
                "status": "timeout",
                "timed_out": True,
                "code": "REMOTE_TIMEOUT",
                "op_id": "op-timeout-42",
                "error": "remote op timed out",
                "stdout": "",
                "stderr": "",
                "exit_code": 124,
            }
        )
        provider.switch_table.set_mode(A_CUSTOMER, A_DEVICE, "douyin", "primary")
        result = provider.readback(
            {
                "customer_id": A_CUSTOMER,
                "device_id": A_DEVICE,
                "platform": "douyin",
                "title": "expected title",
                "published_at": int(time.time() * 1000),
                "legacy_result": {
                    "matched": True,
                    "video_id": "legacy-1",
                    "via": "legacy",
                },
            }
        )
        self.assertTrue(result["matched"])
        self.assertEqual(result["video_id"], "legacy-1")
        self.assertEqual(result["fallback_from"], "dy_cli")
        self.assertTrue(result["needs_reconcile"])
        self.assertEqual(result["op_id"], "op-timeout-42")
        reconcile = provider.needs_reconcile_ops()
        self.assertEqual(len(reconcile), 1)
        self.assertEqual(reconcile[0]["status"], "needs_reconcile")
        self.assertEqual(reconcile[0]["op_id"], "op-timeout-42")
        self.assertEqual(provider.metrics_snapshot().get("needs_reconcile"), 1)
        self.assertEqual(len(transport.exec_calls), 1)
        self.assertTrue(provider.wait_for_background_tasks(2.0))

    def test_exec_timeout_without_op_id_uses_pending_ops_for_reconcile(self) -> None:
        provider, transport, _router = self.make_provider(
            pending_ops_result={
                "ok": True,
                "available": True,
                "pending": True,
                "count": 1,
                "op_ids": ["op-pending-9"],
                "ops": [{"id": "op-pending-9", "status": "running"}],
                "source": "control_db",
            },
            exec_override={
                "ok": False,
                "status": "timeout",
                "code": "REMOTE_TIMEOUT",
                "error": "remote op timed out",
                "stdout": "",
                "stderr": "",
                "exit_code": 124,
            },
        )
        target = dy.RemoteTarget(
            customer_id=A_CUSTOMER,
            device_id=A_DEVICE,
            local_appdata=CUSTOMER_LOCAL_APPDATA,
        )
        result = provider._invoke_cli(target, ["--version"])
        self.assertTrue(result["timed_out"])
        self.assertTrue(result["needs_reconcile"])
        self.assertEqual(result["op_id"], "op-pending-9")
        self.assertIn("op-pending-9", result["op_ids"])
        reconcile = provider.needs_reconcile_ops()
        self.assertEqual(len(reconcile), 1)
        self.assertEqual(reconcile[0]["op_id"], "op-pending-9")
        self.assertTrue(transport.pending_ops_calls)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Stage-1 deployment, installer and manual-login script contract tests."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
for _path in (
    ROOT,
    ROOT / "scripts",
    ROOT / "dy_cli_client",
    Path(__file__).resolve().parent,
):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import deploy_dy_cli_server as deploy  # noqa: E402
import dy_cli_auth as auth  # noqa: E402
import dy_cli_deploy as client_deploy  # noqa: E402
import dy_cli_provider as dy  # noqa: E402
import dy_cli_run as client_wrapper  # noqa: E402
from test_dy_cli_provider import (  # noqa: E402
    A_CUSTOMER,
    A_DEVICE,
    A_TARGET,
    CUSTOMER_LOCAL_APPDATA,
    DEFAULT_AUTH_STATUS,
    FakeCliRouter,
    FakeTransport,
    make_wrapper_envelope,
    parse_wrapper_command,
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def make_install_zip(
    root: Path, *, version: str = "1.0.12"
) -> tuple[Path, str, str]:
    exe_script = root / "source-douyin-open-cli.exe"
    exe_script.write_text(
        "#!/usr/bin/env python3\n"
        f"print('douyin-open-cli version {version}')\n",
        encoding="utf-8",
    )
    exe_script.chmod(0o755)
    exe_bytes = exe_script.read_bytes()
    zip_path = root / "douyin-open-cli-1.0.12-windows-amd64.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("douyin-open-cli.exe", exe_bytes)
        archive.writestr("../outside.txt", b"must not be extracted")
    return zip_path, _sha256_bytes(exe_bytes), _sha256_file(zip_path)


def parse_json_stdout(text: str) -> Dict[str, Any]:
    return json.loads(text)


class DeployAwareTransport(FakeTransport):
    """Fake transport that simulates the deploy and wrapper result files."""

    def __init__(
        self,
        router: FakeCliRouter,
        *,
        online: bool = True,
        local_appdata: str = CUSTOMER_LOCAL_APPDATA,
        deploy_result: Optional[Mapping[str, Any]] = None,
    ) -> None:
        super().__init__(router, online=online, local_appdata=local_appdata)
        self.deploy_result = dict(deploy_result) if deploy_result is not None else None

    def exec(
        self, target: dy.RemoteTarget, command: str, timeout: int = 45
    ) -> Dict[str, Any]:
        if "dy_cli_deploy.py" not in command:
            return super().exec(target, command, timeout)
        self.exec_calls.append(
            {"target": target, "command": command, "timeout": timeout}
        )
        match = __import__("re").search(r'--result-path"\s+"([^"]+)"', command)
        if match:
            result_path = match.group(1)
            payload = self.deploy_result or {
                "ok": True,
                "installed": True,
                "zip_sha256_ok": True,
                "wrapper_ok": True,
                "version_ok": True,
                "cli_sha256": deploy.EXPECTED_EXE_SHA256,
                "errors": [],
            }
            self.files[result_path] = json.dumps(payload, ensure_ascii=False)
        return {"ok": True, "status": "done", "exit_code": 0, "stdout": "", "stderr": ""}


class ChunkAndInstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dy_cli_stage1_")
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = Path(self._tmp.name)

    def test_chunk_plan_and_reassembly_stay_within_3mb(self) -> None:
        payload_size = deploy.MAX_CHUNK_BYTES + 123
        source = self.tmpdir / "package.zip"
        source.write_bytes(b"x" * payload_size)
        plan = deploy.build_chunk_plan(source)
        self.assertEqual(len(plan), 2)
        self.assertTrue(all(row["size"] <= deploy.MAX_CHUNK_BYTES for row in plan))
        self.assertEqual(plan[0]["size"], deploy.MAX_CHUNK_BYTES)
        self.assertEqual(plan[1]["size"], 123)
        self.assertEqual(plan[0]["offset"], 0)
        self.assertEqual(plan[1]["offset"], deploy.MAX_CHUNK_BYTES)

        parts_dir = self.tmpdir / "parts"
        rows = deploy.write_chunk_files(source, parts_dir, plan)
        self.assertEqual([row["name"] for row in rows], [row["name"] for row in plan])
        reassembled = self.tmpdir / "reassembled.zip"
        digest, count, total = client_deploy.reassemble_parts(
            parts_dir, source.name + ".part", reassembled
        )
        self.assertEqual(count, 2)
        self.assertEqual(total, payload_size)
        self.assertEqual(digest, _sha256_file(source))
        self.assertEqual(reassembled.read_bytes(), source.read_bytes())
        with self.assertRaises(ValueError):
            deploy.build_chunk_plan(source, deploy.MAX_CHUNK_BYTES + 1)

    def test_build_deploy_exec_command_uses_venv_python_not_powershell(self) -> None:
        target = dy.RemoteTarget(
            local_appdata=r"D:\Profiles\ops\AppData\Local"
        )
        command = deploy.build_deploy_exec_command(
            target,
            deploy_script=r"D:\Profiles\ops\AppData\Local\HuolongAgent\publish-worker\dy_cli\staging\dy_cli_deploy.py",
            zip_path=r"D:\Profiles\ops\AppData\Local\HuolongAgent\publish-worker\dy_cli\staging\douyin-open-cli-1.0.12-windows-amd64.zip",
            parts_dir=r"D:\Profiles\ops\AppData\Local\HuolongAgent\publish-worker\dy_cli\staging\parts",
            parts_prefix="douyin-open-cli-1.0.12-windows-amd64.zip.part",
            expected_zip_sha256=deploy.EXPECTED_ZIP_SHA256,
            expected_exe_sha256=deploy.EXPECTED_EXE_SHA256,
            wrapper_source=r"D:\Profiles\ops\AppData\Local\HuolongAgent\publish-worker\dy_cli\staging\dy_cli_run.py",
            result_path=r"D:\Profiles\ops\AppData\Local\HuolongAgent\publish-worker\dy_cli\results\deploy_result.json",
            expected_version="1.0.12",
            bin_dir=r"D:\Profiles\ops\AppData\Local\douyin-open-cli\bin",
            wrapper_dir=r"D:\Profiles\ops\AppData\Local\HuolongAgent\publish-worker\dy_cli",
        )
        self.assertTrue(command.startswith("cmd /c "))
        self.assertIn(
            r"D:\Profiles\ops\AppData\Local\HuolongAgent\publish-worker\.venv\Scripts\python.exe",
            command,
        )
        self.assertIn("dy_cli_deploy.py", command)
        self.assertIn("--expected-exe-sha256", command)
        self.assertNotIn("powershell", command.lower())
        self.assertNotIn("huang", command.lower())

    def test_client_python_installer_reassembles_verifies_and_installs(self) -> None:
        zip_path, exe_sha, zip_sha = make_install_zip(self.tmpdir)
        plan = deploy.build_chunk_plan(zip_path, chunk_size=64)
        parts_dir = self.tmpdir / "parts"
        deploy.write_chunk_files(zip_path, parts_dir, plan)
        wrapper_source = self.tmpdir / "wrapper_source.py"
        wrapper_source.write_text("print('wrapper')\n", encoding="utf-8")
        bin_dir = self.tmpdir / "local" / "douyin-open-cli" / "bin"
        wrapper_dir = self.tmpdir / "local" / "HuolongAgent" / "publish-worker" / "dy_cli"
        install_zip = self.tmpdir / "assembled" / zip_path.name
        result_path = self.tmpdir / "deploy_result.json"

        args = [
            "--zip-path",
            str(install_zip),
            "--parts-dir",
            str(parts_dir),
            "--parts-prefix",
            zip_path.name + ".part",
            "--expected-zip-sha256",
            zip_sha,
            "--expected-exe-sha256",
            exe_sha,
            "--wrapper-source",
            str(wrapper_source),
            "--result-path",
            str(result_path),
            "--expected-version",
            "1.0.12",
            "--bin-dir",
            str(bin_dir),
            "--wrapper-dir",
            str(wrapper_dir),
            "--version-timeout-sec",
            "5",
        ]
        code = client_deploy.main(args)
        self.assertEqual(code, 0)
        raw_result = result_path.read_bytes()
        self.assertFalse(raw_result.startswith(b"\xef\xbb\xbf"))
        result = json.loads(raw_result.decode("utf-8"))
        self.assertTrue(result["ok"])
        self.assertTrue(result["installed"])
        self.assertTrue(result["zip_sha256_ok"])
        self.assertTrue(result["cli_sha256_ok"])
        self.assertEqual(result["cli_sha256"], exe_sha)
        self.assertTrue(result["wrapper_ok"])
        self.assertTrue(result["version_ok"])
        self.assertEqual(result["version"], "1.0.12")
        self.assertEqual(result["parts_count"], len(plan))
        self.assertTrue((bin_dir / "douyin-open-cli.exe").is_file())
        self.assertTrue((wrapper_dir / "dy_cli_run.py").is_file())
        self.assertFalse((self.tmpdir / "outside.txt").exists())
        self.assertFalse((bin_dir.parent / "outside.txt").exists())

        mismatch_result = self.tmpdir / "deploy_mismatch.json"
        mismatch_args = list(args)
        mismatch_args[mismatch_args.index("--expected-exe-sha256") + 1] = "0" * 64
        mismatch_args[mismatch_args.index("--result-path") + 1] = str(mismatch_result)
        mismatch_code = client_deploy.main(mismatch_args)
        self.assertEqual(mismatch_code, 1)
        mismatch = json.loads(mismatch_result.read_text(encoding="utf-8"))
        self.assertFalse(mismatch["ok"])
        self.assertFalse(mismatch["cli_sha256_ok"])
        self.assertTrue(mismatch["errors"])


class DeployOrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dy_cli_deploy_")
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = Path(self._tmp.name)
        self.zip_path, self.exe_sha, self.zip_sha = make_install_zip(self.tmpdir)
        self.remote_pc = self.tmpdir / "production_remote_pc.py"
        self.remote_pc.write_text("raise SystemExit('should not execute')\n", encoding="utf-8")
        self.output_dir = self.tmpdir / "out"

    def _run_deploy(
        self,
        transport: DeployAwareTransport,
        *,
        extra_args: Optional[Sequence[str]] = None,
    ) -> tuple[int, Dict[str, Any]]:
        stdout = io.StringIO()
        argv = [
            "--customer",
            A_CUSTOMER,
            "--device",
            A_DEVICE,
            "--remote-pc",
            str(self.remote_pc),
            "--base-url",
            "http://control.test",
            "--zip",
            str(self.zip_path),
            "--wrapper",
            str(ROOT / "dy_cli_client" / "dy_cli_run.py"),
            "--deploy-script",
            str(ROOT / "dy_cli_client" / "dy_cli_deploy.py"),
            "--output-dir",
            str(self.output_dir),
            *(list(extra_args) if extra_args else []),
        ]
        with mock.patch.object(deploy, "EXPECTED_ZIP_SHA256", self.zip_sha), mock.patch.object(
            deploy, "EXPECTED_EXE_SHA256", self.exe_sha
        ), mock.patch.object(
            deploy, "control_plane_health", return_value={"ok": True, "status": 200}
        ), mock.patch.object(
            deploy, "SubprocessRemoteTransport", return_value=transport
        ):
            with contextlib.redirect_stdout(stdout):
                code = deploy.main(argv)
        return code, parse_json_stdout(stdout.getvalue())

    def test_full_deploy_flow_chunks_checks_sha_and_uses_zero_queue_online(self) -> None:
        router = FakeCliRouter()
        transport = DeployAwareTransport(router, online=True)
        code, report = self._run_deploy(transport)
        self.assertEqual(code, 0, report)
        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "succeeded")
        self.assertEqual(report["local_appdata"], CUSTOMER_LOCAL_APPDATA)
        self.assertTrue(report["online_check"]["online"])
        self.assertLessEqual(
            report["chunk_plan"]["max_chunk_bytes"], deploy.MAX_CHUNK_BYTES
        )
        self.assertEqual(
            report["chunk_plan"]["chunk_count"], len(report["chunk_plan"]["chunks"])
        )
        self.assertTrue(
            all(
                row["size"] <= deploy.MAX_CHUNK_BYTES
                for row in report["chunk_plan"]["chunks"]
            )
        )
        self.assertEqual(len(transport.write_calls), report["chunk_plan"]["chunk_count"] + 2)
        self.assertTrue(
            all(row["size"] <= deploy.MAX_CHUNK_BYTES for row in transport.write_calls)
        )
        self.assertTrue(
            all("huang" not in row["remote_path"] for row in transport.write_calls)
        )
        self.assertIn(".venv\\Scripts\\python.exe", report["deploy_command"])
        self.assertNotIn("powershell", report["deploy_command"].lower())
        self.assertEqual(report["deploy_result"]["cli_sha256"], self.exe_sha)
        self.assertTrue(report["verify_result"]["ok"])
        self.assertEqual(report["verified_version"], "1.0.12")
        steps = {row["step"]: row for row in report["steps"]}
        self.assertTrue(steps["check_online_zero_queue"]["ok"])
        self.assertTrue(steps["read_deploy_result"]["ok"])
        self.assertFalse(hasattr(transport, "ping"))
        self.assertEqual(transport.ping_calls, [])

    def test_offline_deploy_queues_nothing(self) -> None:
        router = FakeCliRouter()
        transport = DeployAwareTransport(router, online=False)
        code, report = self._run_deploy(transport)
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["error_code"] if "error_code" in report else report["reason"], "AGENT_OFFLINE")
        self.assertEqual(transport.write_calls, [])
        self.assertEqual(transport.exec_calls, [])
        self.assertEqual(transport.read_calls, [])

    def test_dry_run_prints_zero_queue_get_plan_without_transport(self) -> None:
        stdout = io.StringIO()
        argv = [
            "--customer",
            A_CUSTOMER,
            "--device",
            A_DEVICE,
            "--remote-pc",
            str(self.remote_pc),
            "--base-url",
            "http://control.test",
            "--zip",
            str(self.zip_path),
            "--wrapper",
            str(ROOT / "dy_cli_client" / "dy_cli_run.py"),
            "--deploy-script",
            str(ROOT / "dy_cli_client" / "dy_cli_deploy.py"),
            "--output-dir",
            str(self.output_dir),
            "--dry-run",
        ]
        with mock.patch.object(deploy, "EXPECTED_ZIP_SHA256", self.zip_sha), mock.patch.object(
            deploy, "EXPECTED_EXE_SHA256", self.exe_sha
        ), mock.patch.object(
            deploy, "control_plane_health", return_value={"ok": True, "status": 200}
        ), mock.patch.object(
            deploy,
            "SubprocessRemoteTransport",
            side_effect=AssertionError("dry-run must not construct transport"),
        ):
            with contextlib.redirect_stdout(stdout):
                code = deploy.main(argv)
        self.assertEqual(code, 0)
        report = parse_json_stdout(stdout.getvalue())
        self.assertEqual(report["status"], "dry_run")
        planned = report["planned_commands"]
        self.assertEqual(
            planned["online_check"],
            "GET http://control.test/api/customers/"
            f"{A_CUSTOMER}/devices/select?device_id={A_DEVICE}&require_online=1",
        )
        self.assertNotIn("ping", json.dumps(planned).lower())
        self.assertLessEqual(
            report["chunk_plan"]["max_chunk_bytes"], deploy.MAX_CHUNK_BYTES
        )
        self.assertNotIn("huang", json.dumps(report).lower())


class ManualAuthScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dy_cli_auth_")
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = Path(self._tmp.name)
        self.output_dir = self.tmpdir / "out"
        self._providers: List[dy.DyCliProvider] = []

    def tearDown(self) -> None:
        for provider in self._providers:
            provider.shutdown(wait=True)

    def make_provider(
        self,
        *,
        responses: Optional[Sequence[Any]] = None,
        online: bool = True,
    ) -> tuple[dy.DyCliProvider, FakeTransport, FakeCliRouter]:
        router = FakeCliRouter(responses=responses)
        transport = FakeTransport(
            router,
            online=online,
            local_appdata=CUSTOMER_LOCAL_APPDATA,
        )
        provider = dy.DyCliProvider(transport=transport)
        self._providers.append(provider)
        return provider, transport, router

    def test_manual_instructions_use_python_wrapper_no_powershell(self) -> None:
        text = "\n".join(
            auth.manual_instructions(
                A_CUSTOMER, A_DEVICE, Path("/prod/publish_control/remote_pc.py")
            )
        )
        self.assertIn(r".venv\Scripts\python.exe", text)
        self.assertIn("dy_cli_run.py", text)
        self.assertIn("--allow-auth-login", text)
        self.assertIn("--display-qr", text)
        self.assertNotIn("powershell", text.lower())
        self.assertIn("严禁通过 remote_pc read", text)

    def test_sanitize_output_removes_qr_and_credentials(self) -> None:
        cleaned = auth.sanitize_for_output(
            {
                "access_token": "SECRET-TOKEN",
                "private_key": "SECRET-KEY",
                "qr_image_path": r"C:\Users\example\qr.png",
                "qr_anything": "SECRET-QR",
                "qr_displayed_local": True,
            }
        )
        serialized = json.dumps(cleaned, ensure_ascii=False)
        self.assertNotIn("SECRET", serialized)
        self.assertNotIn("qr.png", serialized)
        self.assertTrue(cleaned["qr_displayed_local"])
        self.assertTrue(cleaned["qr_image_path_present"])

    def test_begin_uses_manual_entry_and_never_persists_qr(self) -> None:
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
            "log_id": "LOG-AUTH-BEGIN",
        }
        provider, transport, router = self.make_provider(
            responses=[
                {
                    "__wrapper_envelope__": True,
                    **make_wrapper_envelope(
                        ["auth", "login", "--begin", "--output", "json"],
                        parsed=pending,
                        extra={"qr_displayed_local": True, "qr_display_error": None},
                    ),
                }
            ]
        )
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = auth.action_begin(
                provider,
                A_TARGET,
                Path("/prod/publish_control/remote_pc.py"),
                self.output_dir,
                45,
            )
        self.assertEqual(code, 0, stdout.getvalue())
        report = parse_json_stdout(stdout.getvalue())
        self.assertEqual(report["status"], "pending")
        self.assertTrue(report["qr_displayed_local"])
        self.assertEqual(router.seen_args, [["auth", "login", "--begin", "--output", "json"]])
        command = transport.exec_calls[-1]["command"]
        parsed_command = parse_wrapper_command(command)
        self.assertTrue(parsed_command["allow_auth_login"])
        self.assertTrue(parsed_command["display_qr"])
        self.assertIn(".venv\\Scripts\\python.exe", command)
        self.assertNotIn("powershell", command.lower())

        serialized_stdout = stdout.getvalue()
        persisted_text = (
            self.output_dir / "dy_cli_auth_begin_latest.json"
        ).read_text(encoding="utf-8")
        for forbidden in (
            "qr_image_path",
            "SECRET-QR-PAYLOAD",
            "U0VDUkVULVFS",
            qr_path,
            "access_token",
            "private_key",
        ):
            self.assertNotIn(forbidden, serialized_stdout)
            self.assertNotIn(forbidden, persisted_text)

    def test_status_preserves_auth_required_and_logid(self) -> None:
        provider, _transport, _router = self.make_provider(
            responses=[
                {
                    "ok": False,
                    "error": {"code": "AUTH_REQUIRED", "message": "login required"},
                    "log_id": "LOG-AUTH-REQ",
                }
            ]
        )
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = auth.action_status(
                provider,
                A_TARGET,
                Path("/prod/publish_control/remote_pc.py"),
                self.output_dir,
                45,
            )
        self.assertEqual(code, 3)
        report = parse_json_stdout(stdout.getvalue())
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["error_code"], "AUTH_REQUIRED")
        self.assertEqual(report["logid"], "LOG-AUTH-REQ")

    def test_complete_pending_does_not_requery(self) -> None:
        provider, _transport, router = self.make_provider(
            responses=[{"ok": True, "data": {"status": "pending", "retry_after_seconds": 4}}]
        )
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = auth.action_complete(
                provider,
                A_TARGET,
                Path("/prod/publish_control/remote_pc.py"),
                self.output_dir,
                45,
            )
        self.assertEqual(code, 1)
        report = parse_json_stdout(stdout.getvalue())
        self.assertEqual(report["status"], "pending")
        self.assertFalse(report["ok"])
        self.assertEqual(
            router.seen_args,
            [["auth", "login", "--complete", "--output", "json"]],
        )

    def test_complete_success_then_verifies_auth_status(self) -> None:
        provider, _transport, router = self.make_provider(
            responses=[
                {"ok": True, "data": {"status": "success"}},
                DEFAULT_AUTH_STATUS,
            ]
        )
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = auth.action_complete(
                provider,
                A_TARGET,
                Path("/prod/publish_control/remote_pc.py"),
                self.output_dir,
                45,
            )
        self.assertEqual(code, 0, stdout.getvalue())
        report = parse_json_stdout(stdout.getvalue())
        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "success")
        self.assertTrue(report["logged_in"])
        self.assertEqual(
            router.seen_args,
            [
                ["auth", "login", "--complete", "--output", "json"],
                ["auth", "status", "--output", "json"],
            ],
        )

    def test_status_offline_blocks_and_queues_nothing(self) -> None:
        provider, transport, router = self.make_provider(online=False)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = auth.action_status(
                provider,
                A_TARGET,
                Path("/prod/publish_control/remote_pc.py"),
                self.output_dir,
                45,
            )
        self.assertEqual(code, 2)
        report = parse_json_stdout(stdout.getvalue())
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(transport.exec_calls, [])
        self.assertEqual(transport.read_calls, [])
        self.assertEqual(router.seen_args, [])
        self.assertFalse(hasattr(transport, "ping"))

    def test_resolve_remote_pc_has_no_sandbox_candidate(self) -> None:
        missing_prod = self.tmpdir / "missing_prod_remote_pc.py"
        explicit = self.tmpdir / "explicit_remote_pc.py"
        explicit.write_text("# explicit\n", encoding="utf-8")
        env_file = self.tmpdir / "env_remote_pc.py"
        env_file.write_text("# env\n", encoding="utf-8")
        with mock.patch.object(
            auth, "PRODUCTION_REMOTE_PC", missing_prod
        ), mock.patch.dict(
            os.environ,
            {"REMOTE_PC_PATH": "", "PUBLISH_CONTROL_REMOTE_PC": ""},
            clear=False,
        ):
            self.assertIsNone(auth.resolve_remote_pc(None))
            self.assertEqual(auth.resolve_remote_pc(str(explicit)), explicit)
        with mock.patch.object(
            auth, "PRODUCTION_REMOTE_PC", missing_prod
        ), mock.patch.dict(
            os.environ,
            {"REMOTE_PC_PATH": str(env_file), "PUBLISH_CONTROL_REMOTE_PC": ""},
            clear=False,
        ):
            self.assertEqual(auth.resolve_remote_pc(None), env_file)
        self.assertFalse((ROOT / "publish_control" / "remote_pc.py").exists())
        self.assertTrue((ROOT / "remote_pc.py").is_file())


class ClientWrapperWhitelistTests(unittest.TestCase):
    def test_wrapper_whitelist_matches_server_contract(self) -> None:
        for args in (
            ["--version"],
            ["auth", "status", "--output", "json"],
            ["video", "list", "--count", "5", "--output", "json"],
            ["video", "text", "--video-id", "123", "--output", "json"],
        ):
            with self.subTest(args=args):
                self.assertEqual(client_wrapper.validate_cli_args(args), args)
        for args in (
            ["auth", "login", "--begin"],
            ["auth", "logout"],
            ["self", "update"],
            ["--debug-unsafe"],
        ):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    client_wrapper.validate_cli_args(args)
        self.assertEqual(
            client_wrapper.validate_cli_args(
                ["auth", "login", "--begin"], allow_auth_login=True
            ),
            ["auth", "login", "--begin"],
        )


if __name__ == "__main__":
    unittest.main()

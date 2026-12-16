#!/usr/bin/env python3
"""Stage-1 deployment orchestrator for douyin-open-cli on customer machine A.

All remote operations use the production ``publish_control/remote_pc.py`` with
``--customer`` / ``--device`` / ``--timeout`` (clamped to <= 50s).  Online state
is checked through the zero-queue control-plane HTTP endpoint; ``remote_pc.py
ping`` is never used because ping itself queues a remote op.

The Windows ZIP is split into chunks <= 3 MB, pushed with ``remote_pc.py
write``, reassembled on the customer machine, hash-verified, and extracted by
the customer-side Python installer running under the publish-worker venv.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import posixpath
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


ROOT = Path(__file__).resolve().parents[1]
for _candidate in (ROOT / "publish_control", ROOT):
    if (_candidate / "dy_cli_provider.py").is_file():
        if str(_candidate) not in sys.path:
            sys.path.insert(0, str(_candidate))

from dy_cli_provider import (  # noqa: E402
    CLI_RELATIVE_PATH,
    DEFAULT_CUSTOMER_ID,
    DEFAULT_DEVICE_ID,
    EXPECTED_CLI_VERSION,
    EXPECTED_EXE_SHA256,
    MAX_REMOTE_TIMEOUT_S,
    PRODUCTION_REMOTE_PC,
    RESULTS_RELATIVE_DIR,
    VENV_PYTHON_RELATIVE_PATH,
    DyCliProvider,
    RemoteTarget,
    SubprocessRemoteTransport,
    _cmd_exe_command,
    _extract_command_stdout,
    _extract_local_appdata_from_record,
    _is_valid_local_appdata,
    _load_json_text,
    _parse_version,
    _win_join,
    build_wrapper_command,
)


ZIP_NAME = "douyin-open-cli-1.0.12-windows-amd64.zip"
EXPECTED_ZIP_SHA256 = "4b591df97558135e681aa449396fe9a629fae6fb9c3b1d02972c873ac85ce77b"
DEFAULT_BASE_URL = "http://127.0.0.1:18977"
MAX_CHUNK_BYTES = 3 * 1024 * 1024
STAGING_RELATIVE = r"HuolongAgent\publish-worker\dy_cli\staging"
PARTS_SUBDIR = "parts"
WRAPPER_REMOTE_NAME = "dy_cli_run.py"
DEPLOY_REMOTE_NAME = "dy_cli_deploy.py"


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def clamp_timeout(value: int, default: int = 45) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(parsed, MAX_REMOTE_TIMEOUT_S))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def server_zip_exe_sha256(zip_path: Path) -> Tuple[Optional[str], Optional[str], Optional[int]]:
    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                normalized = info.filename.replace("\\", "/")
                if posixpath.basename(normalized).lower() == "douyin-open-cli.exe":
                    digest = hashlib.sha256()
                    size = 0
                    with archive.open(info, "r") as handle:
                        while True:
                            block = handle.read(1024 * 1024)
                            if not block:
                                break
                            digest.update(block)
                            size += len(block)
                    return digest.hexdigest(), info.filename, size
    except (OSError, zipfile.BadZipFile):
        return None, None, None
    return None, None, None


def build_chunk_plan(zip_path: Path, chunk_size: int = MAX_CHUNK_BYTES) -> List[Dict[str, Any]]:
    if chunk_size <= 0 or chunk_size > MAX_CHUNK_BYTES:
        raise ValueError(f"chunk_size must be between 1 and {MAX_CHUNK_BYTES} bytes")
    total = zip_path.stat().st_size
    if total <= 0:
        raise ValueError("zip file is empty")
    rows: List[Dict[str, Any]] = []
    offset = 0
    index = 0
    while offset < total:
        length = min(chunk_size, total - offset)
        rows.append(
            {
                "index": index,
                "name": f"{zip_path.name}.part{index:03d}",
                "offset": offset,
                "size": length,
            }
        )
        offset += length
        index += 1
    return rows


def write_chunk_files(
    zip_path: Path,
    output_dir: Path,
    plan: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    output_dir.mkdir(parents=True, exist_ok=True)
    rows: List[Dict[str, Any]] = []
    with zip_path.open("rb") as handle:
        for item in plan:
            offset = int(item["offset"])
            size = int(item["size"])
            handle.seek(offset)
            remaining = size
            digest = hashlib.sha256()
            target = output_dir / str(item["name"])
            with target.open("wb") as out_handle:
                while remaining > 0:
                    block = handle.read(min(1024 * 1024, remaining))
                    if not block:
                        raise IOError("unexpected EOF while splitting zip")
                    out_handle.write(block)
                    digest.update(block)
                    remaining -= len(block)
            row = dict(item)
            row.update(
                {
                    "local_path": str(target),
                    "sha256": digest.hexdigest(),
                }
            )
            rows.append(row)
    return rows


def resolve_remote_pc(explicit: Optional[str]) -> Tuple[Optional[Path], List[Path]]:
    candidates: List[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env_value = os.environ.get("REMOTE_PC_PATH") or os.environ.get("PUBLISH_CONTROL_REMOTE_PC")
    if env_value:
        candidates.append(Path(env_value).expanduser())
    candidates.append(PRODUCTION_REMOTE_PC)
    seen = set()
    deduped: List[Path] = []
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(candidate)
        if candidate.is_file():
            return candidate, deduped
    return None, deduped


def control_plane_health(base_url: str) -> Dict[str, Any]:
    try:
        with urllib.request.urlopen(f"{base_url.rstrip('/')}/health", timeout=3) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed: Any = json.loads(raw)
            except json.JSONDecodeError:
                parsed = {"raw": raw}
            return {"ok": resp.status == 200, "status": resp.status, "body": parsed}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "status": exc.code, "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def build_deploy_exec_command(
    target: RemoteTarget,
    *,
    deploy_script: str,
    zip_path: str,
    parts_dir: str,
    parts_prefix: str,
    expected_zip_sha256: str,
    expected_exe_sha256: str,
    wrapper_source: str,
    result_path: str,
    expected_version: str,
    bin_dir: str,
    wrapper_dir: str,
    version_timeout_s: int = 20,
) -> str:
    if not _is_valid_local_appdata(target.local_appdata):
        raise ValueError("local_appdata must be resolved from the customer machine")
    python_path = _win_join(target.local_appdata, VENV_PYTHON_RELATIVE_PATH)
    script_args = [
        deploy_script,
        "--zip-path",
        zip_path,
        "--parts-dir",
        parts_dir,
        "--parts-prefix",
        parts_prefix,
        "--expected-zip-sha256",
        expected_zip_sha256,
        "--expected-exe-sha256",
        expected_exe_sha256,
        "--wrapper-source",
        wrapper_source,
        "--result-path",
        result_path,
        "--expected-version",
        expected_version,
        "--bin-dir",
        bin_dir,
        "--wrapper-dir",
        wrapper_dir,
        "--version-timeout-sec",
        str(max(1, min(int(version_timeout_s), 45))),
    ]
    return _cmd_exe_command(python_path, script_args)


def parse_result_text(text: str) -> Optional[Dict[str, Any]]:
    value = _load_json_text(text or "")
    return value if isinstance(value, dict) else None


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Stage-1 deploy douyin-open-cli v1.0.12 to customer machine A"
    )
    parser.add_argument("--customer", default=DEFAULT_CUSTOMER_ID)
    parser.add_argument("--device", default=DEFAULT_DEVICE_ID)
    parser.add_argument("--local-appdata", default="")
    parser.add_argument("--remote-pc", default=None)
    parser.add_argument(
        "--base-url", default=os.environ.get("PUBLISH_CONTROL_BASE_URL", DEFAULT_BASE_URL)
    )
    parser.add_argument("--timeout", type=int, default=45, help="remote_pc op timeout (<=50s)")
    parser.add_argument("--online-timeout", type=int, default=10)
    parser.add_argument("--chunk-size", type=int, default=MAX_CHUNK_BYTES)
    parser.add_argument("--zip", default=str(ROOT / "dist" / ZIP_NAME))
    parser.add_argument("--wrapper", default=str(ROOT / "dy_cli_client" / "dy_cli_run.py"))
    parser.add_argument("--deploy-script", default=str(ROOT / "dy_cli_client" / "dy_cli_deploy.py"))
    parser.add_argument("--output-dir", default=str(ROOT / "outputs"))
    parser.add_argument("--dry-run", action="store_true", help="validate and print plan without remote ops")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    started_at = utc_now_iso()
    timeout_s = clamp_timeout(args.timeout, 45)
    online_timeout_s = clamp_timeout(args.online_timeout, 10)
    chunk_size = int(args.chunk_size)
    target_hint = RemoteTarget(
        customer_id=args.customer,
        device_id=args.device,
        local_appdata=args.local_appdata,
        platform="douyin",
    )

    report: Dict[str, Any] = {
        "ok": False,
        "status": "failed",
        "task": "stage1_deploy_douyin_open_cli",
        "customer_id": target_hint.customer_id,
        "device_id": target_hint.device_id,
        "local_appdata": args.local_appdata or None,
        "platform": "windows-amd64",
        "expected_version": EXPECTED_CLI_VERSION,
        "timeouts": {
            "op_timeout_s": timeout_s,
            "online_timeout_s": online_timeout_s,
            "max_allowed_s": MAX_REMOTE_TIMEOUT_S,
        },
        "chunk_plan": {
            "chunk_size_bytes": chunk_size,
            "max_allowed_bytes": MAX_CHUNK_BYTES,
            "chunk_count": 0,
            "chunks": [],
        },
        "artifacts": {},
        "remote_paths": {},
        "steps": [],
        "started_at": started_at,
        "finished_at": None,
        "error": None,
        "reason": None,
        "next_steps": [],
        "control_plane_health": None,
        "remote_pc_candidates": [],
        "remote_pc_path": None,
        "online_check": None,
    }

    def add_step(name: str, ok: bool, **extra: Any) -> None:
        row = {"step": name, "ok": bool(ok)}
        row.update(extra)
        report["steps"].append(row)

    def finish(status: str, reason: Optional[str], error: Optional[str], exit_code: int) -> int:
        report["status"] = status
        report["ok"] = status in ("succeeded", "dry_run")
        report["reason"] = reason
        report["error"] = error
        report["finished_at"] = utc_now_iso()
        output_dir = Path(args.output_dir).expanduser()
        stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        final_path = output_dir / f"stage1_deploy_{stamp}.json"
        latest_path = output_dir / "stage1_deploy_latest.json"
        write_json(final_path, report)
        write_json(latest_path, report)
        report["output_lines"] = [str(final_path), str(latest_path)]
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False) + "\n")
        return exit_code

    zip_path = Path(args.zip).expanduser()
    wrapper_path = Path(args.wrapper).expanduser()
    deploy_script_path = Path(args.deploy_script).expanduser()

    # ---- local artifact validation ------------------------------------
    artifacts = {
        "zip": zip_path,
        "wrapper": wrapper_path,
        "deploy_script": deploy_script_path,
    }
    local_ok = True
    for name, path in artifacts.items():
        if not path.is_file():
            report["artifacts"][name] = {"path": str(path), "exists": False}
            local_ok = False
            continue
        row: Dict[str, Any] = {
            "path": str(path),
            "exists": True,
            "size": path.stat().st_size,
            "sha256": sha256_file(path),
        }
        if name == "zip":
            row["expected_sha256"] = EXPECTED_ZIP_SHA256
            row["sha256_ok"] = row["sha256"] == EXPECTED_ZIP_SHA256
            if not row["sha256_ok"]:
                local_ok = False
            exe_sha, entry, exe_size = server_zip_exe_sha256(path)
            row["exe_sha256"] = exe_sha
            row["exe_entry"] = entry
            row["exe_size"] = exe_size
            row["expected_exe_sha256"] = EXPECTED_EXE_SHA256
            row["exe_sha256_ok"] = exe_sha == EXPECTED_EXE_SHA256
            if not row["exe_sha256_ok"]:
                local_ok = False
        report["artifacts"][name] = row
    try:
        chunk_plan = build_chunk_plan(zip_path, chunk_size)
        report["chunk_plan"].update(
            {
                "chunk_count": len(chunk_plan),
                "chunks": chunk_plan,
                "max_chunk_bytes": max((row["size"] for row in chunk_plan), default=0),
            }
        )
        chunk_ok = bool(chunk_plan) and all(
            row["size"] <= MAX_CHUNK_BYTES for row in chunk_plan
        )
    except Exception as exc:
        chunk_ok = False
        report["chunk_plan"]["error"] = str(exc)
    add_step("validate_local_artifacts_and_chunk_plan", local_ok and chunk_ok)
    if not local_ok or not chunk_ok:
        report["next_steps"] = [
            "Restore the official Windows ZIP and Python client scripts.",
            "Re-check SHA256SUMS-1.0.12 and keep chunks <= 3 MB.",
        ]
        return finish(
            "failed",
            "LOCAL_ARTIFACTS_INVALID",
            report["chunk_plan"].get("error") or "local artifact validation failed",
            3,
        )

    # ---- resolve production remote_pc.py + control-plane health -------
    remote_pc_path, remote_pc_candidates = resolve_remote_pc(args.remote_pc)
    report["remote_pc_candidates"] = [str(item) for item in remote_pc_candidates]
    report["remote_pc_path"] = str(remote_pc_path) if remote_pc_path else None
    report["control_plane_health"] = control_plane_health(args.base_url)
    add_step("resolve_remote_pc", remote_pc_path is not None, path=report["remote_pc_path"])

    if args.dry_run:
        local_for_plan = (
            args.local_appdata if _is_valid_local_appdata(args.local_appdata) else "%LOCALAPPDATA%"
        )
        staging = _win_join(local_for_plan, STAGING_RELATIVE)
        parts_dir = _win_join(staging, PARTS_SUBDIR)
        results_dir = _win_join(local_for_plan, RESULTS_RELATIVE_DIR)
        report["remote_paths"] = {
            "staging_dir": staging,
            "parts_dir": parts_dir,
            "zip_path": _win_join(staging, ZIP_NAME),
            "wrapper_path": _win_join(staging, WRAPPER_REMOTE_NAME),
            "deploy_script_path": _win_join(staging, DEPLOY_REMOTE_NAME),
            "deploy_result_path": _win_join(results_dir, "deploy_result.json"),
            "verify_result_path": _win_join(results_dir, "verify_version.json"),
            "cli_path": _win_join(local_for_plan, CLI_RELATIVE_PATH),
            "parts_prefix": ZIP_NAME + ".part",
        }
        report["planned_commands"] = {
            "online_check": (
                f"GET {args.base_url.rstrip('/')}/api/customers/{target_hint.customer_id}"
                f"/devices/select?device_id={target_hint.device_id}&require_online=1"
            ),
            "write_chunks": [
                {
                    "part": row["name"],
                    "size": row["size"],
                    "remote_path": _win_join(parts_dir, row["name"]),
                }
                for row in chunk_plan
            ],
            "exec_deploy": (
                "remote_pc.py exec (Python venv wrapper; paths resolved from customer LOCALAPPDATA)"
            ),
            "verify_version": "remote_pc.py exec wrapper --version + read UTF-8 JSON result",
        }
        report["next_steps"] = [
            "Run without --dry-run on the publish_control host with CONTROL_ADMIN_TOKEN configured.",
            "Manual QR login remains a separate human step after installation.",
        ]
        return finish("dry_run", None, None, 0)

    if remote_pc_path is None:
        report["next_steps"] = [
            "Run on the publish_control host where /home/ubuntu/workflow/projects/publish_control/remote_pc.py exists (or pass --remote-pc explicitly).",
            "Set CONTROL_ADMIN_TOKEN in the environment or publish_control/.env.",
            "Ensure customer machine A is online, then rerun.",
        ]
        return finish(
            "blocked",
            "REMOTE_PC_NOT_FOUND",
            "production remote_pc.py is not available in this environment",
            2,
        )

    transport = SubprocessRemoteTransport(
        remote_pc_path=remote_pc_path,
        base_url=args.base_url,
    )
    provider = DyCliProvider(transport=transport)

    # ---- zero-queue online check before any write/exec ----------------
    online_info = provider.check_online(
        target_hint, force=True, timeout=online_timeout_s
    )
    report["online_check"] = online_info
    online = bool(online_info.get("online"))
    add_step(
        "check_online_zero_queue",
        online,
        online=online,
        code=online_info.get("code"),
        source=online_info.get("source"),
    )
    if not online:
        code = str(online_info.get("code") or "AGENT_OFFLINE")
        message = str(online_info.get("error") or "customer device is offline or lookup failed")
        report["next_steps"] = [
            "No write/exec remote op was queued because the zero-queue online check failed.",
            "Verify customer machine A is online and CONTROL_ADMIN_TOKEN is valid; retry when online.",
        ]
        return finish("blocked", code, message, 2)

    # ---- resolve %LOCALAPPDATA% from the customer machine -------------
    local_appdata = ""
    if _is_valid_local_appdata(args.local_appdata):
        local_appdata = args.local_appdata
    else:
        local_appdata = _extract_local_appdata_from_record(online_info) or ""
        if not local_appdata:
            local_appdata = provider.resolve_local_appdata(target_hint, online_info=online_info) or ""
    target = RemoteTarget(
        customer_id=target_hint.customer_id,
        device_id=target_hint.device_id,
        local_appdata=local_appdata,
        platform="douyin",
    )
    add_step("resolve_local_appdata", _is_valid_local_appdata(local_appdata), value=local_appdata or None)
    if not _is_valid_local_appdata(local_appdata):
        report["next_steps"] = [
            "Resolve LOCALAPPDATA from the customer machine and pass --local-appdata only if necessary.",
            "No package files were written.",
        ]
        return finish(
            "failed",
            "LOCAL_APPDATA_UNRESOLVED",
            "LOCALAPPDATA could not be resolved from the customer machine",
            3,
        )
    report["local_appdata"] = local_appdata

    staging_dir = _win_join(local_appdata, STAGING_RELATIVE)
    parts_dir = _win_join(staging_dir, PARTS_SUBDIR)
    results_dir = _win_join(local_appdata, RESULTS_RELATIVE_DIR)
    remote_paths = {
        "staging_dir": staging_dir,
        "parts_dir": parts_dir,
        "zip_path": _win_join(staging_dir, ZIP_NAME),
        "wrapper_path": _win_join(staging_dir, WRAPPER_REMOTE_NAME),
        "deploy_script_path": _win_join(staging_dir, DEPLOY_REMOTE_NAME),
        "deploy_result_path": _win_join(results_dir, "deploy_result.json"),
        "verify_result_path": _win_join(results_dir, "verify_version.json"),
        "cli_path": _win_join(local_appdata, CLI_RELATIVE_PATH),
        "parts_prefix": ZIP_NAME + ".part",
    }
    report["remote_paths"] = remote_paths

    # ---- push chunks <= 3 MB, wrapper and Python deployer -------------
    with tempfile.TemporaryDirectory(prefix="dy_cli_parts_") as tmp_dir:
        chunk_rows = write_chunk_files(zip_path, Path(tmp_dir), chunk_plan)
        report["chunk_plan"]["chunks"] = [
            {key: row[key] for key in ("index", "name", "offset", "size", "sha256")}
            for row in chunk_rows
        ]
        for row in chunk_rows:
            remote_part_path = _win_join(parts_dir, row["name"])
            write_result = transport.write_file(
                target, remote_part_path, row["local_path"], timeout=timeout_s
            )
            add_step(
                f"write_chunk_{row['index']:03d}",
                bool(write_result.get("ok")),
                remote_path=remote_part_path,
                bytes=row["size"],
                code=write_result.get("code"),
            )
            if not write_result.get("ok"):
                report["next_steps"] = [
                    "Inspect the chunk write error; no deploy exec was run.",
                    "Retry after confirming remote assist write permission and disk space.",
                ]
                return finish(
                    "failed",
                    str(write_result.get("code") or "REMOTE_WRITE_FAILED"),
                    str(write_result.get("error") or f"write failed for {row['name']}"),
                    3,
                )

        for name, source, remote_path in (
            ("write_wrapper", wrapper_path, remote_paths["wrapper_path"]),
            ("write_deploy_script", deploy_script_path, remote_paths["deploy_script_path"]),
        ):
            write_result = transport.write_file(
                target, remote_path, source, timeout=timeout_s
            )
            add_step(
                name,
                bool(write_result.get("ok")),
                remote_path=remote_path,
                code=write_result.get("code"),
            )
            if not write_result.get("ok"):
                report["next_steps"] = ["Inspect the write error; no deploy exec was run."]
                return finish(
                    "failed",
                    str(write_result.get("code") or "REMOTE_WRITE_FAILED"),
                    str(write_result.get("error") or f"write failed for {name}"),
                    3,
                )

    # ---- exec customer-side Python deployer ---------------------------
    deploy_cmd = build_deploy_exec_command(
        target,
        deploy_script=remote_paths["deploy_script_path"],
        zip_path=remote_paths["zip_path"],
        parts_dir=parts_dir,
        parts_prefix=remote_paths["parts_prefix"],
        expected_zip_sha256=EXPECTED_ZIP_SHA256,
        expected_exe_sha256=EXPECTED_EXE_SHA256,
        wrapper_source=remote_paths["wrapper_path"],
        result_path=remote_paths["deploy_result_path"],
        expected_version=EXPECTED_CLI_VERSION,
        bin_dir=_win_join(local_appdata, r"douyin-open-cli\bin"),
        wrapper_dir=_win_join(local_appdata, r"HuolongAgent\publish-worker\dy_cli"),
        version_timeout_s=min(20, timeout_s),
    )
    report["deploy_command"] = deploy_cmd
    try:
        deploy_exec = transport.exec(target, deploy_cmd, timeout=timeout_s)
    except Exception as exc:
        deploy_exec = {"ok": False, "error": str(exc), "code": "DEPLOY_EXEC_FAILED"}
    add_step("exec_deploy", bool(deploy_exec.get("ok")), result=deploy_exec)

    deploy_result: Optional[Dict[str, Any]] = None
    deploy_read_error: Optional[str] = None
    try:
        deploy_text = transport.read_text(
            target, remote_paths["deploy_result_path"], timeout=min(20, timeout_s)
        )
        deploy_result = parse_result_text(deploy_text)
        if deploy_result is None:
            deploy_read_error = "deploy result file was not valid JSON"
    except Exception as exc:
        deploy_read_error = str(exc)
    report["deploy_result"] = deploy_result
    report["deploy_read_error"] = deploy_read_error

    expected_exe_sha = EXPECTED_EXE_SHA256
    deploy_ok = bool(
        deploy_result
        and deploy_result.get("ok") is True
        and deploy_result.get("installed") is True
        and deploy_result.get("zip_sha256_ok") is True
        and deploy_result.get("wrapper_ok") is True
        and str(deploy_result.get("cli_sha256") or "").lower() == expected_exe_sha
    )
    add_step(
        "read_deploy_result",
        deploy_ok,
        error=deploy_read_error,
        cli_sha256=(deploy_result or {}).get("cli_sha256"),
    )
    if not deploy_ok:
        report["next_steps"] = [
            "Inspect deploy_result.errors and deploy_read_error in this report.",
            "The ZIP parts and scripts remain under the staging directory for retry.",
        ]
        return finish(
            "failed",
            "DEPLOY_SCRIPT_FAILED",
            deploy_read_error or "deploy script did not confirm installed exe SHA256",
            3,
        )
    report["installed_exe_sha256"] = deploy_result.get("cli_sha256")
    report["installed_wrapper_sha256"] = deploy_result.get("wrapper_sha256")

    # ---- verify wrapper --version via JSON result file ----------------
    verify_timeout_s = min(20, timeout_s)
    wrapper_timeout_s = max(1, min(15, verify_timeout_s - 3))
    verify_cmd = build_wrapper_command(
        target, ["--version"], remote_paths["verify_result_path"], wrapper_timeout_s
    )
    report["verify_command"] = verify_cmd
    try:
        verify_exec = transport.exec(target, verify_cmd, timeout=verify_timeout_s)
    except Exception as exc:
        verify_exec = {"ok": False, "error": str(exc), "code": "VERIFY_EXEC_FAILED"}
    add_step("exec_verify_version", bool(verify_exec.get("ok")), result=verify_exec)

    verify_result: Optional[Dict[str, Any]] = None
    verify_read_error: Optional[str] = None
    try:
        verify_text = transport.read_text(
            target, remote_paths["verify_result_path"], timeout=min(20, timeout_s)
        )
        verify_result = parse_result_text(verify_text)
        if verify_result is None:
            verify_read_error = "verify result file was not valid JSON"
    except Exception as exc:
        verify_read_error = str(exc)
    report["verify_result"] = verify_result
    report["verify_read_error"] = verify_read_error

    version = None
    if isinstance(verify_result, dict):
        version = _parse_version(verify_result.get("stdout")) or _parse_version(
            verify_result.get("parsed")
        )
    version_ok = bool(
        verify_result
        and verify_result.get("ok") is True
        and verify_result.get("exit_code") == 0
        and verify_result.get("timed_out") is not True
        and version == EXPECTED_CLI_VERSION
    )
    report["verified_version"] = version
    add_step(
        "read_verify_version",
        version_ok,
        error=verify_read_error,
        version=version,
    )
    if not version_ok:
        report["next_steps"] = [
            "Inspect verify_result.stdout/stderr and verify_result.exit_code.",
            "Confirm the publish-worker venv Python and CLI executable are usable by the agent account.",
        ]
        return finish(
            "failed",
            "VERSION_VERIFY_FAILED",
            verify_read_error or "CLI --version did not return expected version 1.0.12",
            3,
        )

    report["next_steps"] = [
        "CLI installation, exe SHA256 check and wrapper --version verification succeeded on machine A.",
        "Login is manual: run python3 scripts/dy_cli_auth.py begin --customer c_534074e4d7 --device d_c3f9942072384b0ab42b.",
        "The QR image opens locally on machine A; never return it through remote_pc read.",
        "Wait retry_after_seconds, then run scripts/dy_cli_auth.py complete after the operator confirms scanning.",
        "Run read-only smoke: scripts/dy_cli_auth.py status -> probe -> video list --dry-run -> list --count 5 -> video text --video-id <real_id>.",
    ]
    return finish("succeeded", None, None, 0)


if __name__ == "__main__":
    raise SystemExit(main())

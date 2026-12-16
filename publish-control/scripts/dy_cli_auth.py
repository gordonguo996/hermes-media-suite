#!/usr/bin/env python3
"""Manual QR-login helper for douyin-open-cli on customer machine A.

The login itself is a human step.  This script only prepares and runs the
official non-blocking ``auth login --begin`` / ``--complete`` invocations via
``remote_pc.py`` (fixed customer/device, timeout <= 50s), prints the operator
instructions, and verifies the result with ``auth status``.

It never scans the QR code, never polls concurrently, never re-requests a code
while one is pending, and never persists tokens, private keys, or QR images.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional


ROOT = Path(__file__).resolve().parents[1]
for _candidate in (ROOT, ROOT / "publish_control"):
    if (_candidate / "dy_cli_provider.py").is_file():
        if str(_candidate) not in sys.path:
            sys.path.insert(0, str(_candidate))

from dy_cli_provider import (  # noqa: E402
    DEFAULT_CUSTOMER_ID,
    DEFAULT_DEVICE_ID,
    DEFAULT_LOCAL_APPDATA,
    DyCliProvider,
    EXPECTED_CLI_VERSION,
    MAX_REMOTE_TIMEOUT_S,
    PRODUCTION_REMOTE_PC,
    RemoteTarget,
    SubprocessRemoteTransport,
    _extract_error,
    _extract_logid,
)


CLI_USAGE_GUIDE_URL = (
    "https://lf3-cdn-tos.draftstatic.com/obj/ies-hotsoon-draft/microapp/"
    "86028a46-aa98-44d8-96eb-7b6add11cbe9.html"
)
QR_HUMAN_PROMPT = (
    "请用抖音「扫一扫」扫描下方二维码，完成登录。在使用前请阅读"
    f"[CLI使用说明]({CLI_USAGE_GUIDE_URL})并知悉可能风险，完成后回复「已确认」，我会核对登录结果。"
)


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def clamp_timeout(value: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = 45
    return max(1, min(parsed, MAX_REMOTE_TIMEOUT_S))


def resolve_remote_pc(explicit: Optional[str]) -> Optional[Path]:
    candidates: List[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env_value = os.environ.get("REMOTE_PC_PATH") or os.environ.get("PUBLISH_CONTROL_REMOTE_PC")
    if env_value:
        candidates.append(Path(env_value).expanduser())
    candidates.append(PRODUCTION_REMOTE_PC)
    seen = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_file():
            return candidate
    return None


def sanitize_for_output(value: Any, *, depth: int = 0) -> Any:
    """Never persist tokens, private keys, cookies or raw QR payloads."""

    if depth > 8:
        return "<truncated>"
    sensitive = (
        "token",
        "secret",
        "private_key",
        "privatekey",
        "pem",
        "cookie",
        "authorization",
        "access_key",
        "refresh_key",
    )
    if isinstance(value, dict):
        cleaned: Dict[str, Any] = {}
        for key, item in value.items():
            lower = str(key).lower()
            if lower in (
                "token_expired",
                "credential_status",
                "logged_in",
                "missing_scopes",
                "required_scopes",
                "reauthorization_required",
                "scope_verification",
            ):
                cleaned[str(key)] = sanitize_for_output(item, depth=depth + 1)
            elif any(part in lower for part in sensitive):
                cleaned[str(key)] = "<redacted>"
            elif (
                ("qr" in lower or "qrcode" in lower)
                and lower not in ("qr_displayed_local", "qr_display_error")
            ):
                cleaned[str(key) + "_present"] = bool(item)
            else:
                cleaned[str(key)] = sanitize_for_output(item, depth=depth + 1)
        return cleaned
    if isinstance(value, list):
        return [sanitize_for_output(item, depth=depth + 1) for item in value[:50]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def write_private_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n").encode("utf-8")
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def manual_instructions(
    customer: str,
    device: str,
    remote_pc_path: Optional[Path],
) -> List[str]:
    remote_pc = str(remote_pc_path or PRODUCTION_REMOTE_PC)
    return [
        "人工扫码步骤（不在自动发布循环里执行）：",
        f"1) 确认客户机 A（{customer} / {device}）在线，且 agent 以扫码的同一 Windows 用户运行。",
        f"2) 在服务器执行 begin（通过 {remote_pc}，超时<=50s），由客户机本机打开二维码：",
        f"   python3 {ROOT / 'scripts' / 'dy_cli_auth.py'} begin --customer {customer} --device {device}",
        "3) 若返回 data.status=success，表示复用已有登录态，无需扫码；仅 pending 才在本机展示二维码。",
        "4) 二维码只在客户机 A 本机展示；严禁通过 remote_pc read 回传、上传公网或写入 control.db。",
        "5) 客户回复「已确认」后，按 retry_after_seconds 等待，再串行执行一次 complete（不并发轮询、不重复请码）：",
        f"   python3 {str(ROOT / 'scripts' / 'dy_cli_auth.py')} complete --customer {customer} --device {device}",
        "6) complete 成功后必须再用 auth status 复核；pending 不算登录成功。",
        "A 机本地等价的调用使用 publish-worker venv Python 运行 dy_cli_run.py，并带 --allow-auth-login --display-qr：",
        r"   %LOCALAPPDATA%\HuolongAgent\publish-worker\.venv\Scripts\python.exe "
        r"%LOCALAPPDATA%\HuolongAgent\publish-worker\dy_cli\dy_cli_run.py "
        r"--cli-path %LOCALAPPDATA%\douyin-open-cli\bin\douyin-open-cli.exe --allow-auth-login --display-qr",
        f"CLI 固定路径：%LOCALAPPDATA%\\douyin-open-cli\\bin\\douyin-open-cli.exe（期望版本 {EXPECTED_CLI_VERSION}）。",
    ]


def print_human_lines(lines: List[str]) -> None:
    for line in lines:
        print(line)


def extract_status_data(parsed: Any) -> Dict[str, Any]:
    if not isinstance(parsed, dict):
        return {}
    data = parsed.get("data")
    if isinstance(data, dict):
        return data
    return parsed


def call_cli(
    provider: Any,
    target: RemoteTarget,
    cli_args: List[str],
    timeout_s: int,
    *,
    manual_auth: bool = False,
) -> Dict[str, Any]:
    if manual_auth:
        return provider.invoke_manual_auth_command(target, cli_args, timeout=timeout_s)
    return provider.invoke_cli_command(target, cli_args, timeout=timeout_s)


def check_online(provider: Any, target: RemoteTarget, timeout_s: int) -> Dict[str, Any]:
    """Zero-queue online check; never calls remote_pc ping."""

    online = bool(provider._is_online(target, force=True, timeout=timeout_s))
    info = provider._online_details(target)
    if not isinstance(info, dict):
        info = {}
    info = dict(info)
    info["ok"] = online
    info["online"] = online
    return {"online": online, "online_check": info}


def save_report(output_dir: Path, action: str, payload: Dict[str, Any]) -> Path:
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = output_dir / f"dy_cli_auth_{action}_{stamp}.json"
    write_private_json(path, sanitize_for_output(payload))
    latest = output_dir / f"dy_cli_auth_{action}_latest.json"
    write_private_json(latest, sanitize_for_output(payload))
    return path


def finish_action(
    *,
    action: str,
    output_dir: Path,
    report: Dict[str, Any],
    exit_code: int,
) -> int:
    report["written_at"] = utc_now_iso()
    path = save_report(output_dir, action, report)
    report["output_path"] = str(path)
    sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False) + "\n")
    return exit_code


def action_status(
    provider: Any,
    target: RemoteTarget,
    remote_pc: Optional[Path],
    output_dir: Path,
    timeout_s: int,
) -> int:
    report: Dict[str, Any] = {
        "ok": False,
        "action": "auth_status",
        "customer_id": target.customer_id,
        "device_id": target.device_id,
        "note": "Credentials are not printed or persisted; only status metadata is saved.",
    }
    online_info = check_online(provider, target, 10)
    report["online"] = online_info["online"]
    if not online_info["online"]:
        code, message = _extract_error(online_info.get("online_check") or {})
        report.update(
            {
                "status": "blocked",
                "error_code": code or "AGENT_OFFLINE",
                "error": message or "customer machine A is offline or unreachable",
                "manual_instructions": manual_instructions(
                    target.customer_id, target.device_id, remote_pc
                ),
            }
        )
        return finish_action(action="status", output_dir=output_dir, report=report, exit_code=2)

    call = call_cli(provider, target, ["auth", "status", "--output", "json"], timeout_s)
    parsed = call.get("parsed")
    status_data = extract_status_data(parsed)
    report["cli_transport_ok"] = bool(call.get("transport_ok"))
    report["cli_ok"] = call.get("cli_ok")
    report["logid"] = _extract_logid(parsed) or call.get("logid")
    report["auth_status"] = sanitize_for_output(status_data)
    report["result_file_path"] = call.get("result_path")

    if not call.get("transport_ok") or not isinstance(parsed, dict) or call.get("cli_ok") is False:
        code, message = _extract_error(parsed)
        report.update(
            {
                "status": "failed",
                "error_code": code or call.get("error_code"),
                "error": message or call.get("error") or "auth status failed",
                "manual_instructions": manual_instructions(
                    target.customer_id, target.device_id, remote_pc
                ),
            }
        )
        return finish_action(action="status", output_dir=output_dir, report=report, exit_code=3)

    logged_in = bool(status_data.get("logged_in"))
    missing_scopes = list(status_data.get("missing_scopes") or [])
    required_scopes = list(status_data.get("required_scopes") or [])
    report.update(
        {
            "ok": logged_in,
            "status": "logged_in" if logged_in else "not_logged_in",
            "logged_in": logged_in,
            "credential_status": status_data.get("credential_status"),
            "missing_scopes": missing_scopes,
            "required_scopes": required_scopes,
            "token_expired": bool(status_data.get("token_expired")),
            "reauthorization_required": bool(status_data.get("reauthorization_required")),
            "scope_verification": status_data.get("scope_verification"),
        }
    )
    if not logged_in:
        report["next_steps"] = manual_instructions(target.customer_id, target.device_id, remote_pc)
    return finish_action(
        action="status",
        output_dir=output_dir,
        report=report,
        exit_code=0 if logged_in else 1,
    )


def action_begin(
    provider: Any,
    target: RemoteTarget,
    remote_pc: Optional[Path],
    output_dir: Path,
    timeout_s: int,
    *,
    force: bool = False,
) -> int:
    report: Dict[str, Any] = {
        "ok": False,
        "action": "auth_login_begin",
        "customer_id": target.customer_id,
        "device_id": target.device_id,
        "force": bool(force),
        "note": "QR scanning is a human step. No token, private key or QR image is printed or persisted.",
    }
    online_info = check_online(provider, target, 10)
    report["online"] = online_info["online"]
    if not online_info["online"]:
        code, message = _extract_error(online_info.get("online_check") or {})
        report.update(
            {
                "status": "blocked",
                "error_code": code or "AGENT_OFFLINE",
                "error": message or "customer machine A is offline or unreachable",
                "manual_instructions": manual_instructions(
                    target.customer_id, target.device_id, remote_pc
                ),
            }
        )
        return finish_action(action="begin", output_dir=output_dir, report=report, exit_code=2)

    cli_args = ["auth", "login", "--begin", "--output", "json"]
    if force:
        cli_args.append("--force")
    call = call_cli(provider, target, cli_args, timeout_s, manual_auth=True)
    parsed = call.get("parsed")
    status_data = extract_status_data(parsed)
    report["cli_transport_ok"] = bool(call.get("transport_ok"))
    report["cli_ok"] = call.get("cli_ok")
    report["logid"] = _extract_logid(parsed) or call.get("logid")
    report["result_file_path"] = call.get("result_path")

    if not call.get("transport_ok") or not isinstance(parsed, dict) or call.get("cli_ok") is False:
        code, message = _extract_error(parsed)
        report.update(
            {
                "status": "failed",
                "error_code": code or call.get("error_code"),
                "error": message or call.get("error") or "auth login --begin failed",
                "manual_instructions": manual_instructions(
                    target.customer_id, target.device_id, remote_pc
                ),
            }
        )
        return finish_action(action="begin", output_dir=output_dir, report=report, exit_code=3)

    login_status = str(status_data.get("status") or parsed.get("status") or "").lower()
    if login_status == "success" or (status_data.get("logged_in") is True and not login_status):
        report.update(
            {
                "ok": True,
                "status": "success",
                "logged_in": True,
                "qr_required": False,
                "message": "现有登录态有效，无需扫码；可执行 status 复核。",
            }
        )
        return finish_action(action="begin", output_dir=output_dir, report=report, exit_code=0)

    if login_status != "pending":
        report.update(
            {
                "status": "unknown",
                "error_code": "UNEXPECTED_LOGIN_STATUS",
                "error": f"unexpected auth login --begin status: {login_status or '<missing>'}",
                "manual_instructions": manual_instructions(
                    target.customer_id, target.device_id, remote_pc
                ),
            }
        )
        return finish_action(action="begin", output_dir=output_dir, report=report, exit_code=3)

    expires_at = status_data.get("expires_at") or parsed.get("expires_at")
    retry_after = status_data.get("retry_after_seconds")
    if retry_after is None:
        retry_after = parsed.get("retry_after_seconds") if isinstance(parsed, dict) else None
    qr_displayed_local = bool(call.get("qr_displayed_local"))
    qr_display_error = call.get("qr_display_error")

    report.update(
        {
            "ok": True,
            "status": "pending",
            "logged_in": False,
            "qr_required": True,
            "qr_displayed_local": qr_displayed_local,
            "qr_display_error": qr_display_error,
            "expires_at": expires_at,
            "retry_after_seconds": retry_after,
            "human_message": QR_HUMAN_PROMPT,
            "next_command": (
                f"python3 {ROOT / 'scripts' / 'dy_cli_auth.py'} complete "
                f"--customer {target.customer_id} --device {target.device_id}"
            ),
        }
    )

    report["operator_instructions"] = [
        QR_HUMAN_PROMPT,
        f"二维码有效截止时间（以本次返回为准）：{expires_at or '<未返回>'}",
        (
            "二维码已在客户机 A 本机打开，请直接在该机扫码。"
            if qr_displayed_local
            else f"客户机本机未能自动打开二维码（{qr_display_error or 'unknown'}）；请到 A 机处理，不要回传二维码。"
        ),
        "严禁通过 remote_pc read 取回二维码或写入 control.db；本脚本不回传任何二维码内容。",
        "等待客户回复「已确认」后再执行 complete；不要并发轮询，不要重复调用 begin/请码。",
        (
            f"等待 {retry_after} 秒后执行：{report['next_command']}"
            if retry_after is not None
            else f"按返回的 retry_after_seconds 等待后执行：{report['next_command']}"
        ),
        "complete 成功后再执行 auth status 复核；pending 不算登录成功。",
    ]
    return finish_action(action="begin", output_dir=output_dir, report=report, exit_code=0)


def action_complete(
    provider: Any,
    target: RemoteTarget,
    remote_pc: Optional[Path],
    output_dir: Path,
    timeout_s: int,
) -> int:
    report: Dict[str, Any] = {
        "ok": False,
        "action": "auth_login_complete",
        "customer_id": target.customer_id,
        "device_id": target.device_id,
        "note": "Runs --complete once; pending is not treated as success.",
    }
    online_info = check_online(provider, target, 10)
    report["online"] = online_info["online"]
    if not online_info["online"]:
        code, message = _extract_error(online_info.get("online_check") or {})
        report.update(
            {
                "status": "blocked",
                "error_code": code or "AGENT_OFFLINE",
                "error": message or "customer machine A is offline or unreachable",
                "manual_instructions": manual_instructions(
                    target.customer_id, target.device_id, remote_pc
                ),
            }
        )
        return finish_action(action="complete", output_dir=output_dir, report=report, exit_code=2)

    call = call_cli(
        provider,
        target,
        ["auth", "login", "--complete", "--output", "json"],
        timeout_s,
        manual_auth=True,
    )
    parsed = call.get("parsed")
    status_data = extract_status_data(parsed)
    report["cli_transport_ok"] = bool(call.get("transport_ok"))
    report["cli_ok"] = call.get("cli_ok")
    report["logid"] = _extract_logid(parsed) or call.get("logid")
    report["result_file_path"] = call.get("result_path")

    if not call.get("transport_ok") or not isinstance(parsed, dict) or call.get("cli_ok") is False:
        code, message = _extract_error(parsed)
        report.update(
            {
                "status": "failed",
                "error_code": code or call.get("error_code"),
                "error": message or call.get("error") or "auth login --complete failed",
                "manual_instructions": manual_instructions(
                    target.customer_id, target.device_id, remote_pc
                ),
            }
        )
        return finish_action(action="complete", output_dir=output_dir, report=report, exit_code=3)

    login_status = str(status_data.get("status") or parsed.get("status") or "").lower()
    if login_status == "pending":
        retry_after = status_data.get("retry_after_seconds")
        report.update(
            {
                "status": "pending",
                "ok": False,
                "logged_in": False,
                "retry_after_seconds": retry_after,
                "message": "仍在等待扫码确认；保留原二维码，不重新请码。",
                "next_command": (
                    f"python3 {ROOT / 'scripts' / 'dy_cli_auth.py'} complete "
                    f"--customer {target.customer_id} --device {target.device_id}"
                ),
            }
        )
        return finish_action(action="complete", output_dir=output_dir, report=report, exit_code=1)

    if login_status not in ("success", "ok", "completed") and not status_data.get("logged_in"):
        report.update(
            {
                "status": "unknown",
                "error_code": "UNEXPECTED_LOGIN_STATUS",
                "error": f"unexpected auth login --complete status: {login_status or '<missing>'}",
                "manual_instructions": manual_instructions(
                    target.customer_id, target.device_id, remote_pc
                ),
            }
        )
        return finish_action(action="complete", output_dir=output_dir, report=report, exit_code=3)

    # Re-check with auth status; only logged_in=true counts as success.
    status_call = call_cli(provider, target, ["auth", "status", "--output", "json"], timeout_s)
    status_parsed = status_call.get("parsed")
    status_info = extract_status_data(status_parsed)
    report["auth_status"] = sanitize_for_output(status_info)
    report["status_logid"] = _extract_logid(status_parsed) or status_call.get("logid")
    logged_in = bool(status_info.get("logged_in"))
    report.update(
        {
            "ok": logged_in,
            "status": "success" if logged_in else "completed_but_not_logged_in",
            "logged_in": logged_in,
            "missing_scopes": list(status_info.get("missing_scopes") or []),
            "credential_status": status_info.get("credential_status"),
            "reauthorization_required": bool(status_info.get("reauthorization_required")),
        }
    )
    if not logged_in:
        report["next_steps"] = manual_instructions(target.customer_id, target.device_id, remote_pc)
    return finish_action(
        action="complete",
        output_dir=output_dir,
        report=report,
        exit_code=0 if logged_in else 1,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manual QR login helper for douyin-open-cli")
    parser.add_argument("action", choices=("begin", "complete", "status"))
    parser.add_argument("--customer", default=DEFAULT_CUSTOMER_ID)
    parser.add_argument("--device", default=DEFAULT_DEVICE_ID)
    parser.add_argument("--local-appdata", default=DEFAULT_LOCAL_APPDATA)
    parser.add_argument("--remote-pc", default=None)
    parser.add_argument("--timeout", type=int, default=45, help="remote_pc op timeout (clamped to <=50s)")
    parser.add_argument("--output-dir", default=str(ROOT / "outputs"))
    parser.add_argument("--force", action="store_true", help="pass --force to auth login --begin (only when justified)")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    timeout_s = clamp_timeout(args.timeout)
    output_dir = Path(args.output_dir).expanduser()
    target = RemoteTarget(
        customer_id=args.customer,
        device_id=args.device,
        local_appdata=args.local_appdata,
    )
    remote_pc = resolve_remote_pc(args.remote_pc)
    if remote_pc is None:
        report = {
            "ok": False,
            "action": f"auth_{args.action}",
            "customer_id": target.customer_id,
            "device_id": target.device_id,
            "status": "blocked",
            "error_code": "REMOTE_PC_NOT_FOUND",
            "error": "production remote_pc.py is not available; no remote op was queued",
            "manual_instructions": manual_instructions(
                target.customer_id, target.device_id, remote_pc
            ),
            "written_at": utc_now_iso(),
        }
        path = save_report(output_dir, args.action, report)
        report["output_path"] = str(path)
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False) + "\n")
        return 2

    transport = SubprocessRemoteTransport(remote_pc_path=remote_pc, python_executable=sys.executable)
    provider = DyCliProvider(transport=transport, remote_pc_path=remote_pc)

    if args.action == "status":
        return action_status(provider, target, remote_pc, output_dir, timeout_s)
    if args.action == "begin":
        return action_begin(provider, target, remote_pc, output_dir, timeout_s, force=args.force)
    return action_complete(provider, target, remote_pc, output_dir, timeout_s)


if __name__ == "__main__":
    raise SystemExit(main())

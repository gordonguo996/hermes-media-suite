#!/usr/bin/env python3
"""Customer-side Python wrapper for douyin-open-cli.

Run with the publish-worker virtualenv Python (no PowerShell):

    %LOCALAPPDATA%\\HuolongAgent\\publish-worker\\.venv\\Scripts\\python.exe \
        dy_cli_run.py --cli-path ... --result-path ... --args-b64 ... --timeout-sec 15

The wrapper enforces the CLI command whitelist, captures UTF-8 stdout/stderr,
kills timed-out processes, and atomically writes a no-BOM UTF-8 JSON result
file for the server to read back with ``remote_pc.py read``.

For manual ``auth login --begin``, the QR image is displayed on the customer
machine only.  QR paths, payloads and image bytes are never included in the
result JSON, because a remote read is retained by the control-plane database.
"""

from __future__ import annotations

import argparse
import base64
import datetime as _dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence


MAX_WRAPPER_TIMEOUT_S = 47
VIDEO_ID_RE = re.compile(r"^[1-9][0-9]*$")
QR_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}
QR_KEY_NAMES = {
    "qr_image_path",
    "qrimagepath",
    "qr_image",
    "qr_image_base64",
    "qr_image_bytes",
    "qr_png",
    "qr_code",
    "qrcode",
    "qr_content",
    "qr_data",
    "qr_payload",
    "qrcode_image",
    "qr_base64",
}
QR_SAFE_STATUS_KEYS = {"qr_displayed_local", "qr_display_error"}
SAFE_STATUS_KEYS = {
    "token_expired",
    "credential_status",
    "logged_in",
    "missing_scopes",
    "required_scopes",
    "reauthorization_required",
    "scope_verification",
}
SECRET_KEY_PARTS = (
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


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def clamp_timeout(value: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = 15
    return max(1, min(parsed, MAX_WRAPPER_TIMEOUT_S))


def _validate_output_only(rest: Sequence[str]) -> None:
    index = 0
    seen_output = False
    while index < len(rest):
        token = rest[index]
        if token == "--output":
            if seen_output:
                raise ValueError("duplicate --output argument")
            if index + 1 >= len(rest) or rest[index + 1].lower() != "json":
                raise ValueError("--output only supports json")
            seen_output = True
            index += 2
        else:
            raise ValueError(f"argument not allowed: {token}")


def validate_cli_args(cli_args: Sequence[str], *, allow_auth_login: bool = False) -> List[str]:
    """Mirror the server-side read-only CLI whitelist."""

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
        _validate_output_only(args[2:])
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
                if "--output" in seen or index + 1 >= len(args) or args[index + 1].lower() != "json":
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
                if not VIDEO_ID_RE.match(video_id):
                    raise ValueError("--video-id must be a positive integer")
                seen.add("--video-id")
                index += 2
            elif token == "--output":
                if "--output" in seen or index + 1 >= len(args) or args[index + 1].lower() != "json":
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
        rest = args[2:]
        has_begin = "--begin" in rest
        has_complete = "--complete" in rest
        if has_begin == has_complete:
            raise ValueError("auth login requires exactly one of --begin/--complete")
        allowed_flags = {"--begin", "--complete", "--force", "--output"}
        seen = set()
        index = 0
        while index < len(rest):
            token = rest[index]
            if token in ("--begin", "--complete", "--force"):
                if token in seen:
                    raise ValueError(f"duplicate auth login flag: {token}")
                if token == "--force" and not has_begin:
                    raise ValueError("--force is only valid with --begin")
                seen.add(token)
                index += 1
            elif token == "--output":
                if "--output" in seen or index + 1 >= len(rest) or rest[index + 1].lower() != "json":
                    raise ValueError("--output only supports json once")
                seen.add("--output")
                index += 2
            elif token in allowed_flags:
                raise ValueError(f"duplicate auth login flag: {token}")
            else:
                raise ValueError(f"auth login argument not allowed: {token}")
        return args

    raise ValueError(f"CLI command not allowed: {' '.join(args)}")


def decode_args_b64(value: str) -> List[str]:
    try:
        raw = base64.b64decode(value, validate=True)
        decoded = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"invalid ArgsB64: {exc}") from exc
    if not isinstance(decoded, list):
        raise ValueError("ArgsB64 must decode to a JSON array")
    args: List[str] = []
    for item in decoded:
        if item is None:
            continue
        if isinstance(item, (dict, list)):
            raise ValueError("ArgsB64 array items must be scalars")
        args.append(str(item))
    return args


def _is_sensitive_key(key: str) -> bool:
    lower = key.lower()
    if lower in SAFE_STATUS_KEYS:
        return False
    return any(part in lower for part in SECRET_KEY_PARTS)


def _is_qr_key(key: str) -> bool:
    lower = key.lower()
    if lower in QR_SAFE_STATUS_KEYS:
        return False
    return lower in QR_KEY_NAMES or "qr" in lower or "qrcode" in lower


def _scrub_qr_text(text: str) -> str:
    value = str(text or "")
    def replace_json(match: re.Match[str]) -> str:
        key = match.group(1)
        if key.lower() in QR_SAFE_STATUS_KEYS:
            return match.group(0)
        return f'"{key}": "<local-only>"'

    def replace_kv(match: re.Match[str]) -> str:
        key = match.group(1)
        if key.lower() in QR_SAFE_STATUS_KEYS:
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


def sanitize_payload(value: Any, *, strip_qr: bool) -> Any:
    """Remove QR image data and credential-like keys before persistence."""

    if isinstance(value, Mapping):
        cleaned: Dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if strip_qr and _is_qr_key(key_text):
                continue
            if _is_sensitive_key(key_text):
                cleaned[key_text] = "<redacted>"
            else:
                cleaned[key_text] = sanitize_payload(item, strip_qr=strip_qr)
        return cleaned
    if isinstance(value, list):
        return [sanitize_payload(item, strip_qr=strip_qr) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _find_qr_image_path(value: Any, depth: int = 0) -> Optional[str]:
    if depth > 8:
        return None
    if isinstance(value, Mapping):
        for key, item in value.items():
            lower = str(key).lower()
            if lower in ("qr_image_path", "qrimagepath") and isinstance(item, str) and item.strip():
                return item.strip()
        for item in value.values():
            found = _find_qr_image_path(item, depth + 1)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_qr_image_path(item, depth + 1)
            if found:
                return found
    return None


def _open_qr_file(path: Path) -> None:
    """Open a QR image with the customer machine's local default viewer."""

    if os.name == "nt":
        startfile = getattr(os, "startfile", None)
        if not callable(startfile):
            raise RuntimeError("os.startfile is unavailable")
        startfile(str(path))
        return
    if sys.platform == "darwin":
        subprocess.Popen(
            ["open", str(path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        raise RuntimeError("no local GUI session available to display QR image")
    opener = shutil.which("xdg-open")
    if not opener:
        raise RuntimeError("xdg-open is unavailable")
    subprocess.Popen(
        [opener, str(path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def display_qr_local(qr_path_text: str) -> None:
    path = Path(qr_path_text).expanduser()
    if not path.is_file():
        raise FileNotFoundError("QR image file does not exist")
    if path.suffix.lower() not in QR_IMAGE_SUFFIXES:
        raise ValueError("QR image must be PNG or JPEG")
    if path.stat().st_size <= 0:
        raise ValueError("QR image is empty")
    _open_qr_file(path)


def _login_status(parsed: Any) -> Optional[str]:
    if not isinstance(parsed, Mapping):
        return None
    data = parsed.get("data")
    if isinstance(data, Mapping) and data.get("status") is not None:
        return str(data.get("status")).strip().lower()
    if parsed.get("status") is not None:
        return str(parsed.get("status")).strip().lower()
    return None


def write_result_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    safe_payload = sanitize_payload(payload, strip_qr=True)
    data = (
        json.dumps(safe_payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    ).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _base_result(cli_path: str, result_path: str, timeout_s: int) -> Dict[str, Any]:
    return {
        "ok": False,
        "cli_ok": None,
        "exit_code": None,
        "timed_out": False,
        "stdout": "",
        "stderr": "",
        "parsed": None,
        "parse_error": None,
        "fetched_at": utc_now_iso(),
        "command_args": [],
        "cli_path": cli_path,
        "result_path": result_path,
        "timeout_sec": timeout_s,
    }


def run_cli(
    *,
    cli_path: str,
    result_path: str,
    args_b64: str,
    timeout_sec: int,
    allow_auth_login: bool = False,
    display_qr: bool = False,
) -> Dict[str, Any]:
    timeout_s = clamp_timeout(timeout_sec)
    envelope = _base_result(cli_path, result_path, timeout_s)
    try:
        command_args = decode_args_b64(args_b64)
        envelope["command_args"] = command_args
        validated = validate_cli_args(command_args, allow_auth_login=allow_auth_login)
    except ValueError as exc:
        message = str(exc)
        envelope.update(
            {
                "stderr": message,
                "parse_error": message,
                "error": message,
                "error_code": "CLI_COMMAND_FORBIDDEN",
                "exit_code": -1,
            }
        )
        return envelope

    cli = Path(cli_path)
    if not cli.is_file():
        message = f"CLI executable not found: {cli_path}"
        envelope.update(
            {
                "stderr": message,
                "error": message,
                "error_code": "CLI_NOT_INSTALLED",
                "exit_code": -1,
            }
        )
        return envelope

    is_auth_login = validated[:2] == ["auth", "login"]
    try:
        proc = subprocess.Popen(
            [str(cli), *validated],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cli.parent),
        )
    except OSError as exc:
        message = f"failed to launch CLI: {exc}"
        envelope.update(
            {
                "stderr": message,
                "error": message,
                "error_code": "CLI_LAUNCH_FAILED",
                "exit_code": -1,
            }
        )
        return envelope

    timed_out = False
    try:
        stdout_bytes, stderr_bytes = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            proc.kill()
        except OSError:
            pass
        try:
            stdout_bytes, stderr_bytes = proc.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            stdout_bytes, stderr_bytes = b"", b"stdout streams did not close after kill"
    stdout = (stdout_bytes or b"").decode("utf-8", errors="replace")
    stderr = (stderr_bytes or b"").decode("utf-8", errors="replace")
    exit_code = proc.returncode

    parsed: Any = None
    parse_error: Optional[str] = None
    trimmed = stdout.lstrip("\ufeff").strip()
    if trimmed:
        try:
            parsed = json.loads(trimmed)
        except json.JSONDecodeError as exc:
            if trimmed.startswith("{") or trimmed.startswith("["):
                parse_error = str(exc)

    cli_ok: Optional[bool] = None
    if isinstance(parsed, Mapping) and isinstance(parsed.get("ok"), bool):
        cli_ok = bool(parsed.get("ok"))

    if is_auth_login:
        status = _login_status(parsed)
        qr_path = _find_qr_image_path(parsed)
        if status == "pending":
            if display_qr:
                if not qr_path:
                    envelope["qr_displayed_local"] = False
                    envelope["qr_display_error"] = "qr_image_path_missing"
                else:
                    try:
                        display_qr_local(qr_path)
                        envelope["qr_displayed_local"] = True
                    except FileNotFoundError:
                        envelope["qr_displayed_local"] = False
                        envelope["qr_display_error"] = "qr_image_missing"
                    except ValueError:
                        envelope["qr_displayed_local"] = False
                        envelope["qr_display_error"] = "qr_image_invalid"
                    except Exception:
                        envelope["qr_displayed_local"] = False
                        envelope["qr_display_error"] = "qr_display_failed"
            else:
                envelope["qr_displayed_local"] = False
                envelope["qr_display_error"] = "qr_display_not_requested"
        sanitized_parsed = sanitize_payload(parsed, strip_qr=True)
        if isinstance(sanitized_parsed, (dict, list)):
            stdout = json.dumps(sanitized_parsed, ensure_ascii=False)
        else:
            stdout = _scrub_qr_text(str(stdout))
            if qr_path:
                stdout = stdout.replace(qr_path, "<local-only>")
        parsed = sanitized_parsed
    else:
        sanitized_parsed = sanitize_payload(parsed, strip_qr=False)
        if sanitized_parsed != parsed:
            parsed = sanitized_parsed
            if isinstance(parsed, (dict, list)):
                stdout = json.dumps(parsed, ensure_ascii=False)

    ok = (not timed_out) and exit_code == 0
    envelope.update(
        {
            "ok": ok,
            "cli_ok": cli_ok,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "stdout": stdout,
            "stderr": stderr,
            "parsed": parsed,
            "parse_error": parse_error,
            "fetched_at": utc_now_iso(),
        }
    )
    if timed_out:
        envelope["error_code"] = "CLI_TIMEOUT"
        envelope["error"] = "CLI command exceeded wrapper timeout"
    elif exit_code != 0:
        envelope["error_code"] = "CLI_EXIT_NONZERO"
        envelope["error"] = stderr.strip() or f"CLI exited with code {exit_code}"
    elif parse_error:
        envelope["error_code"] = "CLI_OUTPUT_PARSE_ERROR"
        envelope["error"] = parse_error
    return envelope


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run douyin-open-cli and write a UTF-8 JSON result")
    parser.add_argument("--cli-path", required=True)
    parser.add_argument("--result-path", required=True)
    parser.add_argument("--args-b64", required=True)
    parser.add_argument("--timeout-sec", type=int, default=15)
    parser.add_argument("--allow-auth-login", action="store_true")
    parser.add_argument("--display-qr", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    result_path = Path(args.result_path)
    envelope = run_cli(
        cli_path=args.cli_path,
        result_path=args.result_path,
        args_b64=args.args_b64,
        timeout_sec=args.timeout_sec,
        allow_auth_login=args.allow_auth_login,
        display_qr=args.display_qr,
    )
    try:
        write_result_json(result_path, envelope)
    except OSError as exc:
        sys.stderr.write(f"failed to write result file: {exc}\n")
        return 1
    if envelope.get("ok"):
        return 0
    if envelope.get("timed_out"):
        return 124
    if envelope.get("error_code") == "CLI_COMMAND_FORBIDDEN":
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

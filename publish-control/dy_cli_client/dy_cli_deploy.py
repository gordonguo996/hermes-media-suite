#!/usr/bin/env python3
"""Customer-side installer for douyin-open-cli v1.0.12 (Windows).

Executed with the publish-worker venv Python.  The server pushes the ZIP in
chunks <= 3 MB; this script reassembles the chunks, verifies the ZIP SHA256,
streams only ``douyin-open-cli.exe`` out of the archive, installs it under
``%LOCALAPPDATA%\\douyin-open-cli\\bin``, installs the Python wrapper under
``%LOCALAPPDATA%\\HuolongAgent\\publish-worker\\dy_cli``, computes SHA256
hashes on the customer machine, and writes a no-BOM UTF-8 JSON result file.

It never extracts arbitrary archive paths, never touches winport or MANIFEST
files, and never invokes PowerShell.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


CLI_EXE_NAME = "douyin-open-cli.exe"
WRAPPER_NAME = "dy_cli_run.py"
MAX_EXE_BYTES = 200 * 1024 * 1024
VERSION_RE = re.compile(r"(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)")


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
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


def write_json_no_bom(path: Path, payload: Dict[str, Any]) -> None:
    data = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n").encode(
        "utf-8"
    )
    _write_bytes_atomic(path, data)


def reassemble_parts(
    parts_dir: Path,
    prefix: str,
    target_zip: Path,
) -> Tuple[str, int, int]:
    """Concatenate numbered parts into target_zip and return (sha256, count, bytes)."""

    pattern = re.compile(r"^" + re.escape(prefix) + r"(\d+)$")
    indexed: List[Tuple[int, Path]] = []
    if not parts_dir.is_dir():
        raise FileNotFoundError(f"parts directory not found: {parts_dir}")
    for path in parts_dir.iterdir():
        if not path.is_file():
            continue
        match = pattern.match(path.name)
        if match:
            indexed.append((int(match.group(1)), path))
    if not indexed:
        raise FileNotFoundError(f"no ZIP parts matching {prefix}* in {parts_dir}")
    indexed.sort(key=lambda item: item[0])
    expected_indices = list(range(len(indexed)))
    actual_indices = [index for index, _ in indexed]
    if actual_indices != expected_indices:
        raise ValueError(
            f"non-contiguous ZIP parts: expected {expected_indices}, got {actual_indices}"
        )

    target_zip.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=target_zip.name + ".", suffix=".tmp", dir=str(target_zip.parent)
    )
    digest = hashlib.sha256()
    total_bytes = 0
    try:
        with os.fdopen(fd, "wb") as out_handle:
            for _, part_path in indexed:
                with part_path.open("rb") as in_handle:
                    while True:
                        block = in_handle.read(1024 * 1024)
                        if not block:
                            break
                        digest.update(block)
                        out_handle.write(block)
                        total_bytes += len(block)
            out_handle.flush()
            os.fsync(out_handle.fileno())
        os.replace(tmp_name, target_zip)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return digest.hexdigest(), len(indexed), total_bytes


def extract_only_exe(zip_path: Path, bin_dir: Path) -> Dict[str, Any]:
    """Stream only douyin-open-cli.exe from the ZIP to a temp file in bin_dir."""

    bin_dir.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    selected_name: Optional[str] = None
    size = 0
    digest = hashlib.sha256()
    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            selected = None
            for info in archive.infolist():
                if info.is_dir():
                    continue
                normalized = info.filename.replace("\\", "/")
                if posixpath.basename(normalized).lower() == CLI_EXE_NAME:
                    selected = info
                    selected_name = info.filename
                    break
            if selected is None:
                raise FileNotFoundError(f"{CLI_EXE_NAME} not found in {zip_path}")
            if selected.file_size <= 0 or selected.file_size > MAX_EXE_BYTES:
                raise ValueError(f"invalid {CLI_EXE_NAME} size: {selected.file_size}")
            fd, tmp_name = tempfile.mkstemp(
                prefix=CLI_EXE_NAME + ".", suffix=".tmp", dir=str(bin_dir)
            )
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "wb") as out_handle, archive.open(selected, "r") as in_handle:
                while True:
                    block = in_handle.read(1024 * 1024)
                    if not block:
                        break
                    out_handle.write(block)
                    digest.update(block)
                    size += len(block)
                out_handle.flush()
                os.fsync(out_handle.fileno())
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    if os.name != "nt" and tmp_path is not None:
        try:
            os.chmod(tmp_path, 0o755)
        except OSError:
            pass
    return {
        "archive_entry": selected_name,
        "temp_path": tmp_path,
        "size": size,
        "sha256": digest.hexdigest(),
    }


def install_wrapper(wrapper_source: Path, wrapper_dir: Path) -> Dict[str, Any]:
    if not wrapper_source.is_file():
        raise FileNotFoundError(f"wrapper source not found: {wrapper_source}")
    if wrapper_source.stat().st_size <= 0:
        raise ValueError(f"wrapper source is empty: {wrapper_source}")
    wrapper_dir.mkdir(parents=True, exist_ok=True)
    target = wrapper_dir / WRAPPER_NAME
    if wrapper_source.resolve() != target.resolve():
        _write_bytes_atomic(target, wrapper_source.read_bytes())
    return {
        "wrapper_path": target,
        "wrapper_sha256": sha256_file(target),
        "wrapper_ok": target.is_file() and target.stat().st_size > 0,
    }


def verify_version(cli_path: Path, timeout_s: int = 15) -> Dict[str, Any]:
    timeout = max(1, min(int(timeout_s), 45))
    result: Dict[str, Any] = {
        "version_exit_code": None,
        "version_timed_out": False,
        "version_output": "",
        "version_stderr": "",
        "version": None,
    }
    try:
        proc = subprocess.run(
            [str(cli_path), "--version"],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        result["version_timed_out"] = True
        result["version_output"] = (exc.stdout or b"").decode("utf-8", errors="replace")
        result["version_stderr"] = (exc.stderr or b"").decode("utf-8", errors="replace")
        return result
    except OSError as exc:
        result["version_stderr"] = str(exc)
        return result
    stdout = (proc.stdout or b"").decode("utf-8", errors="replace")
    stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
    result.update(
        {
            "version_exit_code": proc.returncode,
            "version_output": stdout,
            "version_stderr": stderr,
        }
    )
    match = VERSION_RE.search(stdout)
    if match:
        result["version"] = match.group(1)
    return result


def _default_dirs() -> Tuple[Optional[Path], Optional[Path]]:
    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_appdata or "%" in local_appdata:
        return None, None
    base = Path(local_appdata)
    return base / "douyin-open-cli" / "bin", base / "HuolongAgent" / "publish-worker" / "dy_cli"


def build_parser() -> argparse.ArgumentParser:
    bin_dir, wrapper_dir = _default_dirs()
    parser = argparse.ArgumentParser(description="Install douyin-open-cli on the customer machine")
    parser.add_argument("--zip-path", required=True)
    parser.add_argument("--expected-zip-sha256", default="")
    parser.add_argument("--expected-exe-sha256", default="")
    parser.add_argument("--parts-dir", default="")
    parser.add_argument("--parts-prefix", default="")
    parser.add_argument("--wrapper-source", required=True)
    parser.add_argument("--result-path", required=True)
    parser.add_argument("--expected-version", default="1.0.12")
    parser.add_argument("--bin-dir", default=str(bin_dir) if bin_dir else "")
    parser.add_argument("--wrapper-dir", default=str(wrapper_dir) if wrapper_dir else "")
    parser.add_argument("--version-timeout-sec", type=int, default=15)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    zip_path = Path(args.zip_path).expanduser()
    result_path = Path(args.result_path).expanduser()
    wrapper_source = Path(args.wrapper_source).expanduser()
    bin_dir = Path(args.bin_dir).expanduser() if args.bin_dir else None
    wrapper_dir = Path(args.wrapper_dir).expanduser() if args.wrapper_dir else None
    expected_zip_sha = str(args.expected_zip_sha256 or "").strip().lower()
    expected_exe_sha = str(args.expected_exe_sha256 or "").strip().lower()
    expected_version = str(args.expected_version or "").strip()
    result: Dict[str, Any] = {
        "ok": False,
        "installed": False,
        "version": None,
        "expected_version": expected_version,
        "version_ok": False,
        "version_exit_code": None,
        "version_timed_out": False,
        "version_output": "",
        "version_stderr": "",
        "zip_path": str(zip_path),
        "expected_zip_sha256": expected_zip_sha,
        "zip_sha256": None,
        "zip_sha256_ok": False,
        "parts_count": 0,
        "bin_dir": str(bin_dir) if bin_dir else "",
        "cli_path": str(bin_dir / CLI_EXE_NAME) if bin_dir else "",
        "expected_exe_sha256": expected_exe_sha,
        "cli_sha256": None,
        "cli_sha256_ok": False,
        "cli_size": 0,
        "wrapper_source": str(wrapper_source),
        "wrapper_path": str(wrapper_dir / WRAPPER_NAME) if wrapper_dir else "",
        "wrapper_sha256": None,
        "wrapper_ok": False,
        "result_path": str(result_path),
        "stage": "init",
        "errors": [],
        "checked_at": utc_now_iso(),
    }
    errors: List[str] = result["errors"]
    temp_exe: Optional[Path] = None
    try:
        if bin_dir is None or wrapper_dir is None:
            raise RuntimeError("LOCALAPPDATA is unavailable; pass --bin-dir and --wrapper-dir")
        result["stage"] = "assemble_zip"
        if args.parts_dir:
            parts_dir = Path(args.parts_dir).expanduser()
            prefix = args.parts_prefix or (zip_path.name + ".part")
            zip_sha, parts_count, _ = reassemble_parts(parts_dir, prefix, zip_path)
            result["zip_sha256"] = zip_sha
            result["parts_count"] = parts_count
        else:
            if not zip_path.is_file():
                raise FileNotFoundError(f"zip not found: {zip_path}")
            result["zip_sha256"] = sha256_file(zip_path)
            result["parts_count"] = 1
        if expected_zip_sha:
            result["zip_sha256_ok"] = result["zip_sha256"] == expected_zip_sha
            if not result["zip_sha256_ok"]:
                raise ValueError(
                    f"zip sha256 mismatch: got {result['zip_sha256']} expected {expected_zip_sha}"
                )
        else:
            result["zip_sha256_ok"] = True

        result["stage"] = "extract_exe"
        extracted = extract_only_exe(zip_path, bin_dir)
        temp_exe = extracted["temp_path"]
        result["cli_size"] = extracted["size"]
        result["cli_sha256"] = extracted["sha256"]
        if expected_exe_sha:
            result["cli_sha256_ok"] = extracted["sha256"] == expected_exe_sha
            if not result["cli_sha256_ok"]:
                raise ValueError(
                    f"exe sha256 mismatch: got {extracted['sha256']} expected {expected_exe_sha}"
                )
        else:
            result["cli_sha256_ok"] = True
        cli_path = bin_dir / CLI_EXE_NAME
        os.replace(temp_exe, cli_path)
        temp_exe = None
        result["installed"] = cli_path.is_file() and cli_path.stat().st_size > 0
        result["cli_sha256"] = sha256_file(cli_path)
        result["cli_sha256_ok"] = True
        if expected_exe_sha:
            result["cli_sha256_ok"] = result["cli_sha256"] == expected_exe_sha
            if not result["cli_sha256_ok"]:
                raise ValueError("installed exe sha256 mismatch")

        result["stage"] = "install_wrapper"
        wrapper_info = install_wrapper(wrapper_source, wrapper_dir)
        result.update(
            {
                "wrapper_path": str(wrapper_info["wrapper_path"]),
                "wrapper_sha256": wrapper_info["wrapper_sha256"],
                "wrapper_ok": wrapper_info["wrapper_ok"],
            }
        )
        if not result["wrapper_ok"]:
            raise RuntimeError("wrapper install failed")

        result["stage"] = "verify_version"
        version_info = verify_version(cli_path, args.version_timeout_sec)
        result.update(version_info)
        result["version_ok"] = bool(
            expected_version
            and result["version"] == expected_version
            and result["version_exit_code"] == 0
            and not result["version_timed_out"]
        )
        if not result["version_ok"]:
            raise ValueError(
                f"CLI version verification failed: got {result['version']!r}, expected {expected_version!r}"
            )

        result["ok"] = bool(
            result["zip_sha256_ok"]
            and result["installed"]
            and result["cli_sha256_ok"]
            and result["wrapper_ok"]
            and result["version_ok"]
        )
        if not result["ok"]:
            raise RuntimeError("deployment checks did not all pass")
        result["stage"] = "done"
    except Exception as exc:
        errors.append(f"{result['stage']}: {exc}")
        result["ok"] = False
    finally:
        if temp_exe is not None and temp_exe.exists():
            try:
                temp_exe.unlink()
            except OSError:
                pass
        result["checked_at"] = utc_now_iso()
        try:
            write_json_no_bom(result_path, result)
        except OSError as exc:
            sys.stderr.write(f"failed to write deploy result: {exc}\n")
            return 1
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

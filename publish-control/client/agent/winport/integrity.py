"""Program-tree integrity check (GPT review 1.2.4 item 5; full-tree 1.2.228).

The delivered package ships ``MANIFEST.json`` (per-file SHA-256).  At startup the
agent re-hashes its OWN code / scripts / config against that manifest, so a
swapped-out ``agent/winport/*.py`` or a rewritten ``scripts/*.vbs`` shows up as a
tamper event instead of being loaded silently.

Capability boundary (documented, deliberately honest): an OFFLINE client cannot
stop a user who has full local control from editing files AND the manifest.
1.2.228 (field failure: a 360-protected machine ended up with only
``uninstall.exe`` inside the install folder): the installer and the resident
agent now verify the WHOLE program tree, not just the startup chain.  The
installer refuses to report success (and NSIS rolls back) when a shipped file is
missing or modified; the agent repeats the check periodically so a later
deletion/tamper pauses new publishing and raises a Chinese desktop notice.

This check raises the cost of a casual swap and gives the operator evidence; it
is NOT a substitute for the server-side licence being the final authority.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from .hashing import cache_source_rel, sha256_bytes, sha256_file

#: path prefixes that make up the legacy "startup chain" subset.  The default
#: check is now FULL (every manifest entry); these scopes remain for callers
#: that explicitly ask for the cheap startup-only check.
DEFAULT_SCOPES = ("agent/", "scripts/", "config/", "assets/", "tools/", "tests/")
#: 1.2.213: these two files are written by the client itself AFTER install --
#: ``activation.json`` by the panel auto-activation (activation.py) and
#: ``license.json`` by the offline import -- so they are legitimately absent
#: from the shipped MANIFEST.  Treating them as "manifest-external tamper"
#: turned every activated install RED and silently blocked publishing.
#: The allowlist is by EXACT relative path: nothing else under config/ is
#: exempt, so a smuggled .py/.ps1/.exe/archive there is still an EXTRA.
RUNTIME_STATE_FILES = frozenset((
    "config/activation.json",
    "config/license.json",
))

#: loose files at the program root that are part of the launch chain.
ROOT_FILES = ("bootstrap.bat", "show-machine-code.bat", "import-license.bat",
              "selftest.bat", "requirements.txt")

#: files produced by build_bundle.py itself; they are the index, not payload.
# 1.2.230: the installer writes ``uninstall.exe`` and the installer writes
# ``selfcheck.bat`` into the program directory; neither exists at build
# time, so the full-tree check used to call them "清单外文件" and pause
# publishing on a perfectly healthy install.
IGNORED_ROOT_FILES = frozenset(("MANIFEST.json", "SHA256SUMS.txt",
                                "uninstall.exe", "selfcheck.bat"))

#: 1.2.231 (2026-12-01): the vendored Python tree under
#: ``runtime/Lib/site-packages`` is not authored by us -- it is materialised by
#: pip from wheels at install time and differs from the build stage (wheel
#: metadata, ``tests/`` sub-packages, ``__pycache__``).  Treating every such
#: untracked file as tamper paused publishing on healthy machines: 1.2.230
#: reported 286 "清单外文件", all of them under this prefix.  Files that ARE in
#: the manifest are still hashed here (a swapped dependency is still caught);
#: only the untracked surplus is downgraded from FAIL to a reported note.
#: 2026-12-01 field evidence: ``runtime/Scripts/{idna,normalizer,wsdump}.exe``
#: are pip console-script launchers created the same way -- same rule applies.
VENDOR_TREES = ("runtime/Lib/site-packages/", "runtime/Scripts/")


def _in_vendor_tree(rel: str) -> bool:
    return any(rel.startswith(prefix) for prefix in VENDOR_TREES)

#: build_bundle.py records the package binding in its canonical form with this
#: field zeroed, so the binding can name the manifest that names the binding.
#: A raw sha256 of the finished file would never equal that manifest entry.
SELF_BINDING_REL = "PACKAGE_BINDING.json"
SELF_BINDING_FIELD = "snapshot_manifest_sha256"
ZERO_SHA256 = "0" * 64

#: ``bootstrap_py.step_runtime_dlls`` restores these two files from a shipped
#: ``*.dll.__rt`` immediately before runtime/python.exe starts (360 blocks the
#: original names during unzip).  They cannot be listed under their final name
#: in MANIFEST.json because they do not exist at build time.  They are allowed
#: ONLY when their bytes equal the manifest-tracked ``.__rt`` source -- not as
#: a blanket path exemption.
DERIVED_RUNTIME_FILES = {
    "runtime/vcruntime140.dll": "runtime/vcruntime140.dll.__rt",
    "runtime/vcruntime140_1.dll": "runtime/vcruntime140_1.dll.__rt",
}

DESKTOP_ALERT_NAME = "漫剧发布助手-完整性告警.txt"

#: one shared customer-facing remedy, used by the panel, desktop notice and log.
REMEDY_TEXT = (
    "处置办法：1) 先不要继续发布；2) 把程序目录和数据目录加入安全软件白名单"
    "（桌面上的《安全软件白名单-漫剧发布助手.txt》有逐步说明，可直接截图）；"
    "3) 重新运行 setup-1.2.228.exe 修复安装（不需要先手动删除任何文件）；"
    "4) 若仍失败，把桌面 install-log.txt 和 logs/install-integrity.json 发给服务商。"
)


def _is_runtime_state(rel: str) -> bool:
    """True only for the two client-written state files under config/."""
    return rel in RUNTIME_STATE_FILES


def _self_binding_digest(path: Path) -> str:
    """Hash PACKAGE_BINDING.json exactly as build_bundle.py records it."""
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or SELF_BINDING_FIELD not in data:
        raise ValueError("self-binding file lacks " + SELF_BINDING_FIELD)
    data[SELF_BINDING_FIELD] = ZERO_SHA256
    canonical = (json.dumps(data, ensure_ascii=True, indent=2, sort_keys=True)
                 + "\n").encode("utf-8")
    return sha256_bytes(canonical)


def _entry_digest(path: Path, info: dict) -> str:
    """Manifest digest for one real file (canonical for the self-binding)."""
    if info.get("self_binding"):
        return _self_binding_digest(path)
    return sha256_file(path)


def _version_matches(path: Path, manifest: dict) -> bool:
    """True when the VERSION file names the manifest's version, any line ending."""
    try:
        text = path.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return False
    return text == str(manifest.get("version") or "").strip()


def _in_scope(rel: str, scopes) -> bool:
    if rel in ROOT_FILES:
        return True
    return any(rel.startswith(prefix) for prefix in scopes)


def _short_list(items, limit=12) -> str:
    values = [str(item) for item in items]
    if len(values) <= limit:
        return "、".join(values)
    return "、".join(values[:limit]) + " …（另有 %d 项）" % (len(values) - limit)


def verify_program(program, *, manifest_name="MANIFEST.json",
                   scopes=DEFAULT_SCOPES, full=True) -> dict:
    """Re-hash the program tree against MANIFEST.json.  Never raises.

    ``full=True`` (default since 1.2.228) checks EVERY manifest entry plus
    manifest-external files anywhere in the tree.  ``full=False`` keeps the
    historical startup-chain-only behaviour for callers that explicitly want a
    cheap check.

    1.2.5 (GPT review item 5): this is STRICT about the product tree --
      * an empty / malformed manifest is a FAILURE, not "0 files, all fine";
      * an EXTRA in-scope file that the manifest does not list is a FAILURE
        (how a stray ``.py``/``.ps1``/receipt/``.pyc`` would ride along
        unnoticed).  A bytecode cache is NOT exempted: "the .py source exists"
        does not prove the cached bytes are trustworthy, and the shipped tree
        carries no ``__pycache__`` (bytecode writing is disabled at runtime).
    """
    program = Path(program)
    manifest_path = program / manifest_name
    verdict = {"ok": False, "mode": "full" if full else "startup",
               "checked": 0, "modified": [], "missing": [], "extra": [],
               "vendor_extra": [],
               "derived": [], "manifest": str(manifest_path),
               "program": str(program), "reason": ""}
    if not manifest_path.exists():
        verdict["reason"] = "MANIFEST.json not found in the program folder"
        return verdict
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        verdict["reason"] = f"MANIFEST.json unreadable: {exc}"
        return verdict
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, dict) or not files:
        verdict["reason"] = ("MANIFEST.json carries no file list "
                             "(empty/blank manifest) -- refusing to trust it")
        return verdict
    if not manifest.get("version") and not manifest.get("schema_version"):
        verdict["reason"] = "MANIFEST.json has no version/schema_version"
        return verdict

    known = set(files)
    checked = 0
    for rel in sorted(files):
        if not full and not _in_scope(rel, scopes):
            continue
        checked += 1
        target = program / rel
        if not target.exists():
            verdict["missing"].append(rel)
            continue
        try:
            # 1.2.232: VERSION is a label, not code.  The updater rewrites it with
            # a trailing newline while the installer writes it bare, so hashing the
            # bytes flagged a perfectly correct upgrade as "VERSION modified" and
            # rolled 1.2.231 back on a live machine.  Compare the version string
            # instead of the byte layout.
            if rel == "VERSION":
                if not _version_matches(target, manifest):
                    verdict["modified"].append(rel)
                continue
            if _entry_digest(target, files[rel] or {}) != (files[rel] or {}).get("sha256"):
                verdict["modified"].append(rel)
        except OSError as exc:
            verdict["modified"].append(f"{rel} (unreadable: {exc})")
        except (ValueError, KeyError) as exc:
            verdict["modified"].append(f"{rel} (invalid self-binding: {exc})")

    # The two VC-runtime files restored from ``*.dll.__rt`` are validated against
    # their shipped source entry, never blindly trusted.
    for rel, source_rel in DERIVED_RUNTIME_FILES.items():
        source_info = files.get(source_rel)
        if not source_info:
            continue
        target = program / rel
        if not target.exists():
            verdict["missing"].append(rel)
            continue
        checked += 1
        try:
            if sha256_file(target) == (source_info or {}).get("sha256"):
                verdict["derived"].append(rel)
            else:
                verdict["modified"].append(
                    f"{rel} (derived runtime file != {source_rel})")
        except OSError as exc:
            verdict["modified"].append(f"{rel} (unreadable: {exc})")
    verdict["checked"] = checked

    for path in sorted(program.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(program).as_posix()
        if rel in known or rel in IGNORED_ROOT_FILES or rel in DERIVED_RUNTIME_FILES:
            continue
        if not full and not _in_scope(rel, scopes):
            continue
        # 1.2.35 / 1.2.228: a bytecode cache is produced by this machine itself
        # and can never stand in for a modified/missing source file (those are
        # still hashed above).  Only a .pyc whose .py source is manifest-tracked
        # is ignorable; a rogue cache with no source stays an EXTRA.
        if cache_source_rel(rel, known) is not None:
            continue
        # 1.2.213: the two client-written state files are not launch chain.
        if _is_runtime_state(rel):
            continue
        # 1.2.231: pip-installed surplus inside the vendored dependency tree is
        # reported, not fatal (see VENDOR_TREES).
        if _in_vendor_tree(rel):
            verdict["vendor_extra"].append(rel)
            continue
        verdict["extra"].append(rel)

    if checked == 0:
        verdict["reason"] = "MANIFEST.json lists no in-scope file to verify"
        return verdict
    verdict["ok"] = not (verdict["modified"] or verdict["missing"]
                         or verdict["extra"])
    if not verdict["ok"]:
        parts = []
        if verdict["modified"]:
            parts.append("被改动 " + _short_list(verdict["modified"]))
        if verdict["missing"]:
            parts.append("缺失 " + _short_list(verdict["missing"]))
        if verdict["extra"]:
            parts.append("清单外文件 " + _short_list(verdict["extra"]))
        verdict["reason"] = (
            "程序树完整性校验失败：%d 个文件被改动、%d 个缺失、%d 个清单外文件"
            "（共校验 %d 个）。%s%s"
            % (len(verdict["modified"]), len(verdict["missing"]),
               len(verdict["extra"]), checked, "；".join(parts) + "。" if parts else "",
               REMEDY_TEXT))
    else:
        verdict["reason"] = ""
        verdict["summary"] = "程序树完整性校验通过：共校验 %d 个文件。" % checked
        if verdict["vendor_extra"]:
            verdict["summary"] += ("该机依赖目录另有 %d 个非内置文件（pip 安装产生），"
                                   "不影响发布。" % len(verdict["vendor_extra"]))
    return verdict


def desktop_alert_path(desktop=None) -> Path:
    """Path of the customer-visible integrity notice (outside the program dir)."""
    if desktop is None:
        try:
            from .desktop import desktop_dir
            desktop = desktop_dir()
        except Exception:
            desktop = Path.home() / "Desktop"
    return Path(desktop) / DESKTOP_ALERT_NAME


def alert_text(verdict: dict, *, program, data=None, version="") -> str:
    """Chinese, screenshot-friendly notice for the Desktop."""
    lines = [
        "漫剧发布助手：程序文件完整性告警",
        "=" * 40,
        "时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S"),
        "版本：%s" % (version or "未知"),
        "程序目录：%s" % program,
    ]
    if data is not None:
        lines.append("数据目录：%s" % data)
    lines += [
        "",
        "结论：校验未通过，自动发布已暂停（抓数和历史数据不受影响）。",
        "原因：%s" % (verdict.get("reason") or "程序文件缺失或被改动"),
        "",
        "被改动：%s" % (_short_list(verdict.get("modified") or [], 20) or "无"),
        "缺失：%s" % (_short_list(verdict.get("missing") or [], 20) or "无"),
        "清单外文件：%s" % (_short_list(verdict.get("extra") or [], 20) or "无"),
        "",
        "请按下面步骤处理（可把本文件截图发给服务商）：",
        "1. 先不要继续发布，也不要手动删除或修改程序目录里的文件。",
        "2. 打开桌面《安全软件白名单-漫剧发布助手.txt》，按其中步骤把",
        "   程序目录和数据目录加入 360 / 腾讯管家 / 火绒 / Defender 白名单。",
        "3. 重新运行 setup-1.2.228.exe 修复安装；安装程序会重新校验全部文件。",
        "4. 若仍失败，把桌面 install-log.txt 和",
        "   数据目录\\logs\\install-integrity.json 发给服务商。",
        "",
        "说明：本提示由桌面启动入口/后台守护写入，程序目录被清空时仍会保留。",
    ]
    return "\r\n".join(lines) + "\r\n"


def write_desktop_alert(verdict: dict, *, program, data=None, version="",
                        desktop=None) -> str | None:
    """Write the UTF-8-BOM desktop notice; never raises."""
    target = desktop_alert_path(desktop)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(alert_text(verdict, program=program, data=data,
                                     version=version), encoding="utf-8-sig")
        return str(target)
    except OSError:
        return None


def clear_desktop_alert(desktop=None) -> None:
    try:
        desktop_alert_path(desktop).unlink(missing_ok=True)
    except OSError:
        pass

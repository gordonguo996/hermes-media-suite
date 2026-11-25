"""Security-software coexistence (1.2.228).

Field context: a customer machine with 360 Total Security ended up with only
``uninstall.exe`` left in the install folder.  The installer must therefore

* detect 360 / Tencent PC Manager / Huorong / Microsoft Defender from trusted
  signals (running process names and documented install paths) -- it does NOT
  guess undocumented registry keys;
* configure Microsoft Defender exclusions ONLY through its supported PowerShell
  interface, and read the result back (requires elevation);
* for products without a trustworthy command-line interface, write a Desktop
  UTF-8-BOM notice with the exact paths and step-by-step whitelist directions
  the customer can screenshot.

Nothing here disables real-time protection.  Adding an exclusion is the only
change offered, and it is verified by reading the effective list back.
"""

from __future__ import annotations

import base64
import csv
import json
import os
import subprocess
import time
from pathlib import Path

WHITELIST_NAME = "安全软件白名单-漫剧发布助手.txt"
JSON_NAME = "security-coexistence.json"

PRODUCT_SIGNATURES = (
    {
        "id": "360",
        "name": "360 安全卫士 / 360 杀毒",
        "processes": ("360tray.exe", "360sd.exe", "360rp.exe", "360safe.exe",
                      "zhudongfangyu.exe", "qhsafe.exe"),
        "paths": (r"%ProgramFiles(x86)%\360\360Safe",
                  r"%ProgramFiles%\360\360Safe",
                  r"%ProgramFiles(x86)%\360\360sd",
                  r"%ProgramFiles%\360\360sd"),
    },
    {
        "id": "tencent",
        "name": "腾讯电脑管家",
        "processes": ("qqpctray.exe", "qqpcmgr.exe",
                      "qqpcrealtimespeedup.exe", "qqpcsafety.exe"),
        "paths": (r"%ProgramFiles(x86)%\Tencent\QQPCMgr",
                  r"%ProgramFiles%\Tencent\QQPCMgr"),
    },
    {
        "id": "huorong",
        "name": "火绒安全",
        "processes": ("hipstray.exe", "hipsdaemon.exe", "hipsmain.exe",
                      "hrsword.exe"),
        "paths": (r"%ProgramFiles%\Huorong\Sysdiag",
                  r"%ProgramFiles(x86)%\Huorong\Sysdiag"),
    },
    {
        "id": "defender",
        "name": "Microsoft Defender",
        "processes": ("msmpeng.exe", "nissrv.exe"),
        "paths": (r"%ProgramFiles%\Windows Defender",
                  r"%ProgramData%\Microsoft\Windows Defender"),
    },
)

NON_DEFENDER_IDS = {"360", "tencent", "huorong"}


def _default_processes() -> set:
    if os.name != "nt":
        return set()
    try:
        proc = subprocess.run(["tasklist", "/FO", "CSV", "/NH"],
                              capture_output=True, timeout=20)
        if proc.returncode != 0:
            return set()
        text = _decode(proc.stdout)
        names = set()
        for row in csv.reader(text.splitlines()):
            if row:
                names.add(row[0].strip().lower())
        return names
    except (OSError, subprocess.SubprocessError):
        return set()


def _decode(raw: bytes) -> str:
    if not raw:
        return ""
    for encoding in ("utf-8-sig", "utf-16-le", "gbk", "latin-1"):
        try:
            return raw.decode(encoding)
        except (UnicodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def detect_products(*, processes=None, path_exists=None) -> list:
    """Return detected products with the evidence that matched."""
    names = ({str(item).strip().lower() for item in processes}
             if processes is not None else _default_processes())
    exists = path_exists or (lambda value: Path(value).exists())
    found = []
    for signature in PRODUCT_SIGNATURES:
        evidence = []
        for name in signature["processes"]:
            if name.lower() in names:
                evidence.append("进程 " + name)
        for raw in signature["paths"]:
            expanded = os.path.expandvars(raw)
            try:
                if exists(expanded):
                    evidence.append("路径 " + expanded)
            except Exception:
                continue
        if evidence:
            found.append({"id": signature["id"], "name": signature["name"],
                          "evidence": evidence})
    return found


def whitelist_paths(program, data) -> list:
    program = Path(program)
    data = Path(data)
    rows = [
        ("%LOCALAPPDATA%\\Programs\\HuolongAgent", program.parent,
         "程序上一级目录（推荐整目录加入）"),
        ("程序目录", program, "漫剧发布助手程序文件"),
        ("数据目录", data, "账号、授权、日志和浏览器配置"),
        ("浏览器内核", program / "browsers", "内置 Playwright 浏览器"),
        ("转码工具", program / "bin" / "ffmpeg.exe", "视频转码程序"),
        ("Chrome 离线安装包", program / "chrome-offline",
         "首次安装 Chrome 时使用"),
    ]
    out = []
    seen = set()
    for label, path, purpose in rows:
        value = str(path)
        key = os.path.normcase(os.path.abspath(value))
        if key in seen:
            continue
        seen.add(key)
        out.append({"label": label, "path": value, "purpose": purpose})
    return out


def _bullets(paths) -> str:
    return "\r\n".join("  %d. %s（%s）\r\n     %s"
                       % (index + 1, item["path"], item["label"], item["purpose"])
                       for index, item in enumerate(paths))


def build_whitelist_text(products, paths, *, program, data, now=None) -> str:
    when = now or time.strftime("%Y-%m-%d %H:%M:%S")
    detected = "、".join(item["name"] for item in products) or "未识别到（仍建议按下方路径加白）"
    lines = [
        "漫剧发布助手：安全软件白名单设置说明",
        "=" * 48,
        "生成时间：%s" % when,
        "程序目录：%s" % program,
        "数据目录：%s" % data,
        "检测到的安全软件：%s" % detected,
        "",
        "为什么需要这一步：",
        "  360/腾讯管家/火绒/Defender 可能把安装文件或运行时当成风险文件隔离，",
        "  导致程序目录只剩 uninstall.exe、桌面图标没反应或后台失联。",
        "  只把下面这些路径加入信任区/白名单即可，不需要关闭杀毒软件。",
        "",
        "需要加入白名单的路径：",
        _bullets(paths),
        "",
        "逐步操作（不同版本菜单名称可能略有差异，认准“信任区/白名单/排除项”）：",
        "",
        "一、360 安全卫士 / 360 杀毒",
        "  1. 打开 360 安全卫士，进入“木马查杀”或“防护中心”。",
        "  2. 找到“信任区/白名单/添加信任”。",
        "  3. 选择“添加目录”，依次加入上面的路径；弹窗选择“信任/允许”。",
        "  4. 如果安装了 360 杀毒，再到其“设置/白名单”重复一次。",
        "",
        "二、腾讯电脑管家",
        "  1. 打开腾讯电脑管家，进入“病毒查杀”。",
        "  2. 打开“信任区/白名单”。",
        "  3. 点击“添加目录”，加入上面的路径。",
        "",
        "三、火绒安全",
        "  1. 打开火绒安全，进入“防护中心”。",
        "  2. 打开“信任区”。",
        "  3. 点击“添加目录”，加入上面的路径。",
        "",
        "四、Microsoft Defender（Windows 安全中心）",
        "  1. 打开“Windows 安全中心 → 病毒和威胁防护”。",
        "  2. 进入“病毒和威胁防护设置 → 管理设置”。",
        "  3. 在“排除项”中点击“添加或删除排除项 → 添加排除项 → 文件夹”。",
        "  4. 加入上面的路径。",
        "  说明：如果安装程序是以管理员身份运行，安装时会自动写入并读回排除项；",
        "  普通权限下需要按本说明手动添加。",
        "",
        "完成后：",
        "  1. 重新运行 setup-1.2.228.exe 修复安装（不需要先手动删除文件）。",
        "  2. 打开桌面“漫剧发布助手”确认面板启动。",
        "  3. 如仍失败，把本文件截图 + 桌面 install-log.txt 发给服务商。",
        "",
        "注意：不要长期关闭杀毒软件，也不要把整个磁盘加入白名单；只加以上路径。",
        "",
    ]
    return "\r\n".join(lines)


def write_whitelist(path, text) -> str:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8-sig", newline="\r\n")
    return str(target)


def _is_elevated() -> bool:
    if os.name != "nt":
        try:
            return os.geteuid() == 0
        except AttributeError:
            return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _normalise_path(value: str) -> str:
    return os.path.normcase(os.path.abspath(str(value))).rstrip("\\/")


def configure_defender(paths, *, elevated=None, runner=None) -> dict:
    """Add Defender folder exclusions and prove them by reading them back."""
    elevated = _is_elevated() if elevated is None else bool(elevated)
    result = {"attempted": False, "applied": False, "elevated": elevated,
              "requested": [item["path"] for item in paths],
              "effective": [], "reason": "", "output": ""}
    if not elevated:
        result["reason"] = "not_elevated"
        return result
    script_lines = [
        "$ErrorActionPreference='Stop'",
        "$targets=@(" + ",".join(_ps_quote(item["path"]) for item in paths) + ")",
        "foreach($p in $targets){ Add-MpPreference -ExclusionPath $p -ErrorAction Stop }",
        "$current=@((Get-MpPreference).ExclusionPath)",
        "$current | ConvertTo-Json -Compress",
    ]
    encoded = base64.b64encode(
        "\r\n".join(script_lines).encode("utf-16-le")).decode("ascii")
    argv = ["powershell.exe", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded]
    run = runner or subprocess.run
    result["attempted"] = True
    try:
        proc = run(argv, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        result["reason"] = "powershell_unavailable: %s" % exc
        return result
    stdout = _decode(getattr(proc, "stdout", b"") or b"")
    stderr = _decode(getattr(proc, "stderr", b"") or b"")
    result["output"] = (stdout + "\n" + stderr).strip()[-2000:]
    if getattr(proc, "returncode", 1) != 0:
        result["reason"] = "add_or_readback_failed rc=%s" % getattr(proc, "returncode", "?")
        return result
    effective = []
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, str):
            effective = [value]
        elif isinstance(value, list):
            effective = [str(item) for item in value if item]
        break
    result["effective"] = effective
    have = {_normalise_path(item) for item in effective}
    missing = [item["path"] for item in paths
               if _normalise_path(item["path"]) not in have]
    if missing:
        result["reason"] = "readback_missing: " + "; ".join(missing[:5])
        return result
    result["applied"] = True
    result["reason"] = "exclusions_written_and_read_back"
    return result


def _write_json(path, value) -> str:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                      encoding="utf-8")
    return str(target)


def run(program, data, *, logger=None, desktop=None, processes=None,
        path_exists=None, elevated=None, runner=None, now=None) -> dict:
    """Detect, configure Defender when possible, and write the customer notice."""
    program = Path(program)
    data = Path(data)
    products = detect_products(processes=processes, path_exists=path_exists)
    paths = whitelist_paths(program, data)
    defender = next((item for item in products if item["id"] == "defender"), None)
    defender_result = (configure_defender(paths, elevated=elevated, runner=runner)
                       if defender else {"attempted": False, "applied": False,
                                         "elevated": bool(elevated),
                                         "reason": "defender_not_detected"})
    need_notice = (any(item["id"] in NON_DEFENDER_IDS for item in products)
                   or (defender is not None and not defender_result.get("applied")))
    if desktop is None:
        try:
            from .desktop import desktop_dir
            desktop = desktop_dir()
        except Exception:
            desktop = Path.home() / "Desktop"
    notice_path = ""
    notice_error = ""
    if need_notice:
        try:
            notice_path = write_whitelist(
                Path(desktop) / WHITELIST_NAME,
                build_whitelist_text(products, paths, program=program,
                                     data=data, now=now))
        except OSError as exc:
            notice_error = str(exc)
    result = {
        "generated_at": now or time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "program": str(program),
        "data": str(data),
        "products": products,
        "paths": paths,
        "defender": defender_result,
        "whitelist_notice": notice_path,
        "whitelist_error": notice_error,
        "notice_required": need_notice,
    }
    try:
        result["json_path"] = _write_json(data / "logs" / JSON_NAME, result)
    except OSError as exc:
        result["json_error"] = str(exc)
    if logger is not None:
        names = "、".join(item["name"] for item in products) or "未识别到"
        logger("security coexistence: detected=%s" % names)
        if defender:
            logger("security coexistence: Defender exclusions attempted=%s applied=%s reason=%s"
                   % (defender_result.get("attempted"), defender_result.get("applied"),
                      defender_result.get("reason")))
        if notice_path:
            logger("security coexistence: 桌面白名单说明已生成 %s" % notice_path)
        elif notice_error:
            logger("security coexistence: 白名单说明写入失败 %s" % notice_error)
    return result

#!/usr/bin/env python3
"""Operator helper: reschedule one prepared item on the client, refresh token, mark batch scheduled."""
import base64, fcntl, json, os, re, sqlite3, sys, time, urllib.request, uuid
from pathlib import Path

ROOT = os.environ.get(
    "PUBLISH_CONTROL_HOME",
    "/home/ubuntu/workflow/projects/publish_control",
)
ENV = os.path.join(ROOT, ".env")

def _env_val(key, default=None):
    v = os.environ.get(key)
    if v:
        return v.strip()
    if os.path.exists(ENV):
        with open(ENV, encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if s.startswith("export "):
                    s = s[7:].strip()
                if s.startswith(key + "="):
                    return s.split("=", 1)[1].strip().strip("'\"")
    return default

BASE = (_env_val("CONTROL_URL") or f"http://127.0.0.1:{_env_val('CONTROL_PORT', '8899')}").rstrip("/")
DB = os.path.join(ROOT, "control.db")
BOT_DIR = os.environ.get(
    "PUBLISH_BOT_DIR", os.path.join(os.path.dirname(ROOT), "feishu_publish_bot"))
BOT = os.path.join(BOT_DIR, "bot.py")
BATCH_DIR = Path(os.path.join(BOT_DIR, "mt_batches"))
CID = os.environ.get("PUBLISH_CUSTOMER_ID", "")

def token():
    t = _env_val("CONTROL_ADMIN_TOKEN")
    if t:
        return t
    raise SystemExit("no token")

def remote(op, args, timeout=120):
    body = json.dumps({"customer_id": CID, "op": op, "args": args}).encode()
    req = urllib.request.Request(BASE + "/api/remote/exec", data=body,
                                 headers={"Content-Type": "application/json",
                                          "Authorization": "Bearer " + token()})
    oid = json.load(urllib.request.urlopen(req, timeout=15))["id"]
    for _ in range(timeout + 30):
        row = sqlite3.connect(DB).execute("select status,result from remote_ops where id=?", (oid,)).fetchone()
        if row and row[0] in ("done", "failed"):
            return json.loads(row[1] or "{}")
        time.sleep(1)
    return {"error": "timeout"}

def _bot_source():
    with open(BOT, encoding="utf-8") as fh:
        return fh.read()

def template():
    src = _bot_source()
    m = re.search(r'_MT_RESCHED = r"""(.*?)"""', src, re.S)
    if not m:
        raise RuntimeError("_MT_RESCHED not found in " + BOT)
    return m.group(1)

def _build_bat(py_path):
    src = _bot_source()
    py_cands = []
    for p in re.findall(r'[A-Za-z]:\\[^"\'\r\n:*?<>|%]*?python\.exe', src, re.I):
        norm = p
        while "\\\\" in norm:
            norm = norm.replace("\\\\", "\\")
        if norm not in py_cands:
            py_cands.append(norm)
    lines = [
        "@echo off",
        "setlocal EnableDelayedExpansion",
        "set PYTHONIOENCODING=utf-8",
        "set PYTHONUTF8=1",
        'set "PY="',
    ]
    for p in py_cands:
        lines.append(f'if not defined PY if exist "{p}" set "PY={p}"')
    lines.extend([
        'if not defined PY for /f "delims=" %%I in (\'where python 2^>nul\') do (',
        '    set "_C=%%I"',
        '    if "!_C:WindowsApps=!"=="!_C!" if not defined PY set "PY=%%I"',
        ')',
        'if not defined PY for /d %%D in ("%LOCALAPPDATA%\\Programs\\Python\\Python3*" "C:\\Program Files\\Python3*" "C:\\Python3*") do if exist "%%~fD\\python.exe" set "PY=%%~fD\\python.exe"',
        'if not defined PY set "PY=python"',
        f'"%PY%" "{py_path}"',
        'set "_EC=%ERRORLEVEL%"',
        f'del /f /q "{py_path}" >nul 2>&1',
        '(del /f /q "%~f0" >nul 2>&1 & exit /b %_EC%)',
    ])
    return "\r\n".join(lines) + "\r\n"

def resched(plan, preview, sched, topics=None):
    code = template() % {"plan": json.dumps(plan, ensure_ascii=True),
                         "sched": json.dumps(sched, ensure_ascii=True),
                         "preview": json.dumps(preview or "", ensure_ascii=True),
                         "topics": "None" if topics is None else json.dumps(topics, ensure_ascii=True)}
    tag = uuid.uuid4().hex[:12]
    py_path = rf"C:\ProgramData\mt_resched_{tag}.py"
    bat_path = rf"C:\ProgramData\mt_resched_{tag}.bat"
    bat = _build_bat(py_path)
    w1 = remote("write", {"path": py_path,
                          "base64": base64.b64encode(code.encode("utf-8")).decode()}, timeout=60)
    if w1.get("error"):
        return None, f"write py failed: {w1}"
    w2 = remote("write", {"path": bat_path,
                          "base64": base64.b64encode(bat.encode("utf-8")).decode()}, timeout=60)
    if w2.get("error"):
        return None, f"write bat failed: {w2}"
    d = remote("exec", {"cmd": ["cmd", "/c", bat_path], "timeout": 420}, timeout=460)
    out = (d.get("stdout") or "") + "\n" + (d.get("stderr") or "")
    if d.get("error") and not out.strip():
        out = str(d["error"])
    hits = re.findall(r'"confirm_token"\s*:\s*"([^"]+)"', out)
    return (hits[-1] if hits else None), out[-500:]

TERMINAL_STATUSES = {"cancelled", "canceled", "completed", "done", "published"}

def main(batch_id, index, sched):
    f = BATCH_DIR / (batch_id + ".json")
    lock_path = BATCH_DIR / (batch_id + ".json.lock")
    with open(lock_path, "a", encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        state = json.loads(f.read_text(encoding="utf-8"))
    if state.get("status") in TERMINAL_STATUSES:
        print("RESCHED ABORTED: batch status is", state.get("status"))
        return 3
    base_seq = int(state.get("storage_seq") or 0)
    init_batch_rev = state.get("draft_revision")
    item = next(i for i in state["items"] if int(i.get("index") or 0) == int(index))
    if item.get("status") in TERMINAL_STATUSES:
        print("RESCHED ABORTED: item status is", item.get("status"))
        return 3
    init_item_rev = item.get("draft_revision")
    tok, tail = resched(item["plan_path"], item.get("preview_path"), sched)
    if not tok:
        print("RESCHED FAILED", tail)
        return 2
    with open(lock_path, "a", encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        state = json.loads(f.read_text(encoding="utf-8"))
        if state.get("status") in TERMINAL_STATUSES:
            print("RESCHED CONFLICT: batch already", state.get("status"))
            return 3
        cur_seq = int(state.get("storage_seq") or 0)
        if cur_seq != base_seq:
            print("RESCHED CONFLICT: storage_seq changed", base_seq, "->", cur_seq)
            return 4
        if state.get("draft_revision") != init_batch_rev:
            print("RESCHED CONFLICT: batch draft_revision changed", init_batch_rev, "->", state.get("draft_revision"))
            return 4
        item = next(i for i in state["items"] if int(i.get("index") or 0) == int(index))
        if item.get("status") in TERMINAL_STATUSES:
            print("RESCHED CONFLICT: item already", item.get("status"))
            return 3
        if item.get("draft_revision") != init_item_rev:
            print("RESCHED CONFLICT: item draft_revision changed", init_item_rev, "->", item.get("draft_revision"))
            return 4
        item["schedule_at"] = sched
        item["confirm_token"] = tok
        item["status"] = "scheduled"
        item.pop("error", None)
        state["status"] = "scheduled"
        state["storage_seq"] = cur_seq + 1
        tmp = BATCH_DIR / f".{batch_id}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, f)
    print("OK item", index, sched, "token", tok[:10], "| tail:", tail[-160:].replace("\n", " "))
    return 0

if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3]))

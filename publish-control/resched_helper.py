#!/usr/bin/env python3
"""Operator helper: claim one item for editing, reschedule it remotely, and require re-confirmation."""
import ast, base64, contextlib, fcntl, hashlib, json, os, re, sqlite3, sys, tempfile, time, urllib.request, uuid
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
    sentinel = None
    for line in reversed(out.splitlines()):
        stripped = line.strip()
        if stripped.startswith("MT_RESCHED_RESULT="):
            try:
                sentinel = json.loads(stripped.split("=", 1)[1])
            except ValueError:
                sentinel = None
            break
    hits = re.findall(r'"confirm_token"\s*:\s*"([^"]+)"', out)
    if isinstance(sentinel, dict) and sentinel.get("confirm_token"):
        token = str(sentinel["confirm_token"])
    else:
        token = hits[-1] if hits else None
    return token, out[-500:], sentinel

# Whitelist, not a terminal-status blacklist: only these pre-dispatch states
# have a plan that can still be safely rewritten remotely. In-flight or
# reconciliation states (queued/dispatching/dispatched/running/needs_reconcile)
# and terminal states must be rejected before any remote call because the
# local storage_seq CAS cannot undo an already-rewritten remote plan.
RESCHEDULABLE_BATCH_STATUSES = frozenset({"pending", "scheduled"})
RESCHEDULABLE_ITEM_STATUSES = frozenset({"pending", "scheduled"})
PENDING_TTL_SECONDS = 30 * 60
_CREDENTIAL_KEYS = (
    "confirm_token", "confirm_ref", "preview_plan_id",
    "preview_fingerprint", "preview_schedule_at",
    "preview_generated_at", "preview_ok", "preview_problems",
    "preview_warnings", "preview_exit_code", "receipt_id",
    "receipt_plan_id", "receipt_content_hash", "receipt_mode",
)


class _Abort(Exception):
    def __init__(self, message, code=3):
        super().__init__(message)
        self.code = code


class _RemoteFailure(Exception):
    pass


def _atomic_write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp",
                               dir=str(path.parent))
    tmp_path = Path(tmp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(value, fh, ensure_ascii=False, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


@contextlib.contextmanager
def _batch_lock(lock_path):
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a", encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def _fallback_content_hash(plan):
    plan = plan if isinstance(plan, dict) else {}
    piece = plan.get("piece") or {}
    payload = {
        "schema": "publish-content/3",
        "account_id": plan.get("account_id") or "",
        "title": piece.get("title") or "",
        "copy_body": piece.get("copy_body") or "",
        "sha256": piece.get("sha256") or "",
        "topics": piece.get("topics") or [],
        "cover_sha256": piece.get("cover_sha256") or {},
        "covers_requested": sorted(
            key for key, value in (piece.get("covers") or {}).items() if value),
        "platform_account_id": piece.get("platform_account_id") or "",
        "poi": piece.get("poi"),
    }
    return hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")).hexdigest()


def _fallback_contract_digest(batch):
    value = {k: batch.get(k) for k in (
        "customer_id", "device_id", "chat_id", "batch_id",
        "draft_revision", "snapshot_id", "max_length")}
    value["items"] = [{k: i.get(k) for k in (
        "name", "title", "topics", "content_hash", "schedule_at",
        "plan_id", "device_id", "binding_epoch")} for i in batch.get("items", [])]
    value["plans"] = [{k: (i.get("plan_data") or {}).get(k) for k in (
        "plan_id", "account_id", "channel_id", "env_id", "platform",
        "piece", "schedule_at")} for i in batch.get("items", [])]
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


_BOT_FUNCS_CACHE = {}


def _bot_contract_functions():
    """Load the bot's exact pure hash functions so both processes agree."""
    path = os.path.abspath(BOT)
    try:
        stat = os.stat(path)
    except OSError:
        return _fallback_content_hash, _fallback_contract_digest
    key = (path, stat.st_mtime_ns, stat.st_size)
    cached = _BOT_FUNCS_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
        wanted = {"_mt_content_hash", "_mt_contract_digest"}
        body = [node for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name in wanted]
        if len(body) != 2:
            raise ValueError("pure contract functions missing from " + path)
        namespace = {"hashlib": hashlib, "json": json}
        exec(compile(ast.Module(body=body, type_ignores=[]), path, "exec"), namespace)
        result = (namespace["_mt_content_hash"], namespace["_mt_contract_digest"])
    except Exception:
        result = (_fallback_content_hash, _fallback_contract_digest)
    _BOT_FUNCS_CACHE[key] = result
    return result


def _clear_credentials(item):
    for key in _CREDENTIAL_KEYS:
        item.pop(key, None)


def _batch_is_cancelled(state):
    if state.get("cancel_requested"):
        return True
    if str(state.get("status") or "") in ("cancelled", "cancelling"):
        return True
    chat_id = state.get("chat_id")
    customer_id = state.get("customer_id")
    if not chat_id or not customer_id:
        return False
    key = hashlib.sha256(json.dumps(
        [str(chat_id), str(customer_id)]).encode()).hexdigest()
    path = BATCH_DIR / "dialog" / (key + ".cancel.json")
    try:
        intent = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(intent, dict):
        return False
    if state.get("batch_id") in (intent.get("batches") or {}):
        return True
    try:
        before = float(intent.get("before") or 0)
        created = float(state.get("created_at") or 0)
    except (TypeError, ValueError):
        return False
    return (before > 0 and created > 0 and created <= before
            and str(state.get("status") or "") not in
            ("completed", "expired", "cancelled"))


def _find_item(state, index):
    return next((item for item in (state.get("items") or [])
                 if isinstance(item, dict)
                 and int(item.get("index") or 0) == int(index)), None)


def _claim_edit(f, lock_path, batch_id, index, sched):
    with _batch_lock(lock_path):
        try:
            state = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise _Abort("RESCHED ABORTED: batch state unreadable: %s" % exc, 3)
        batch_status = state.get("status")
        if batch_status not in RESCHEDULABLE_BATCH_STATUSES:
            raise _Abort(
                "RESCHED ABORTED: batch status %r is not reschedulable (allowed: %s)"
                % (batch_status, ", ".join(sorted(RESCHEDULABLE_BATCH_STATUSES))),
                3,
            )
        if _batch_is_cancelled(state):
            raise _Abort("RESCHED ABORTED: batch is cancelled", 3)
        if state.get("edit_token"):
            raise _Abort("RESCHED ABORTED: batch is already being edited", 3)
        item = _find_item(state, index)
        if item is None:
            raise _Abort("RESCHED ABORTED: item %r not found" % (index,), 3)
        for other in state.get("items") or []:
            if not isinstance(other, dict):
                raise _Abort("RESCHED ABORTED: batch contains an invalid item", 3)
            if other.get("edit_token") or str(other.get("status") or "") == "editing":
                raise _Abort("RESCHED ABORTED: batch contains an editing item", 3)
            other_status = str(other.get("status") or "")
            if other_status not in RESCHEDULABLE_ITEM_STATUSES:
                raise _Abort(
                    "RESCHED ABORTED: item %r status %r is not reschedulable (allowed: %s)"
                    % (other.get("index"), other.get("status"),
                       ", ".join(sorted(RESCHEDULABLE_ITEM_STATUSES))),
                    3,
                )
            if other.get("command_id") or other.get("queue_token"):
                if other is item:
                    raise _Abort("RESCHED ABORTED: item is already claimed", 3)
                raise _Abort(
                    "RESCHED ABORTED: item %r is already claimed" % (other.get("index"),),
                    3,
                )
        plan_path = str(item.get("plan_path") or "")
        preview_path = str(item.get("preview_path") or "")
        if not plan_path or not preview_path:
            raise _Abort("RESCHED ABORTED: plan/preview path is missing", 3)
        base_seq = int(state.get("storage_seq") or 0)
        claimed_seq = base_seq + 1
        base_batch_rev = state.get("draft_revision")
        claimed_batch_rev = int(base_batch_rev or 0) + 1
        base_item_rev = item.get("draft_revision")
        now = time.time()
        edit_token = uuid.uuid4().hex
        state["status"] = "editing"
        state["confirmation_digest"] = None
        state["draft_revision"] = claimed_batch_rev
        state["edit_token"] = edit_token
        state["edit_started_at"] = now
        item["status"] = "editing"
        item["edit_token"] = edit_token
        item["edit_started_at"] = now
        for key in ("wait_started_at", "queued_at", "submitted_at", "queue_token", "command_id"):
            item.pop(key, None)
        _clear_credentials(item)
        state["storage_seq"] = claimed_seq
        _atomic_write_json(f, state)
        return {
            "edit_token": edit_token,
            "claimed_seq": claimed_seq,
            "claimed_batch_rev": claimed_batch_rev,
            "base_item_rev": base_item_rev,
            "base_plan_id": str(item.get("plan_id") or ""),
            "base_content_hash": str(item.get("content_hash") or ""),
            "plan_path": plan_path,
            "preview_path": preview_path,
            "desired_topics": item.get("desired_topics"),
        }


def _read_remote_json(path):
    raw = remote("read", {"path": str(path)})
    if not isinstance(raw, dict):
        raise _RemoteFailure("remote read returned no object for %s" % path)
    if raw.get("error"):
        raise _RemoteFailure("remote read failed for %s: %s" % (path, raw["error"]))
    payload = raw
    if "base64" not in payload and isinstance(raw.get("result"), dict):
        payload = raw["result"]
    value = payload.get("base64")
    if not value:
        raise _RemoteFailure("remote read missing base64 for %s" % path)
    try:
        decoded = base64.b64decode(value).decode("utf-8-sig")
        obj = json.loads(decoded)
    except Exception as exc:
        raise _RemoteFailure("remote file is not valid JSON: %s (%s)" % (path, exc))
    if not isinstance(obj, dict):
        raise _RemoteFailure("remote file is not a JSON object: %s" % path)
    return obj


def _run_remote_reschedule(claim, sched):
    args = (claim["plan_path"], claim["preview_path"], sched)
    if claim.get("desired_topics") is not None:
        result = resched(*args, topics=claim["desired_topics"])
    else:
        result = resched(*args)
    sentinel = None
    tail = ""
    if isinstance(result, dict):
        sentinel = result
        token = result.get("confirm_token")
        tail = str(result.get("error") or "")
    elif isinstance(result, (tuple, list)):
        if len(result) >= 3:
            token, tail, sentinel = result[0], result[1], result[2]
        elif len(result) >= 2:
            token, tail = result[0], result[1]
        elif result:
            token = result[0]
        else:
            token = None
    else:
        token = result
    sentinel = sentinel if isinstance(sentinel, dict) else {}
    if not token:
        raise _RemoteFailure("remote reschedule failed: %s" % (tail or "no confirm token"))
    if sentinel.get("ok") is False:
        raise _RemoteFailure("remote reschedule failed: %s" % (
            sentinel.get("error") or tail or "unknown error"))
    return str(token), str(tail or ""), sentinel


def _validate_reschedule(claim, sched, token, sentinel):
    content_hash_fn, _digest_fn = _bot_contract_functions()
    plan = _read_remote_json(claim["plan_path"])
    preview = _read_remote_json(claim["preview_path"])
    plan_id = str(plan.get("plan_id") or "")
    if not plan_id:
        raise _RemoteFailure("rewritten plan missing plan_id")
    if claim.get("base_plan_id") and str(claim["base_plan_id"]) != plan_id:
        raise _RemoteFailure("plan_id changed: %s -> %s" % (claim["base_plan_id"], plan_id))
    if str(plan.get("schedule_at") or "") != str(sched):
        raise _RemoteFailure(
            "plan schedule_at mismatch: %r != %r" % (plan.get("schedule_at"), sched))
    content_hash = str((plan.get("compliance") or {}).get("content_hash") or "")
    canonical_hash = content_hash_fn(plan)
    if not content_hash or canonical_hash != content_hash:
        raise _RemoteFailure(
            "plan content_hash cannot be recomputed: plan=%s calc=%s"
            % (content_hash, canonical_hash))
    if sentinel.get("content_hash") and str(sentinel["content_hash"]) != content_hash:
        raise _RemoteFailure("reschedule sentinel content_hash does not match plan")
    if str(preview.get("plan_id") or "") != plan_id:
        raise _RemoteFailure("preview.plan_id does not match plan.plan_id")
    if str(preview.get("material_fingerprint") or "") != content_hash:
        raise _RemoteFailure("preview.material_fingerprint does not match plan content_hash")
    if str(preview.get("schedule_at") or "") != str(plan.get("schedule_at") or ""):
        raise _RemoteFailure("preview.schedule_at does not match plan.schedule_at")
    preview_token = str(preview.get("confirm_token") or "")
    if not preview_token or preview_token != str(token):
        raise _RemoteFailure("preview.confirm_token does not match reschedule token")
    confirm_ref = str(preview.get("confirm_ref") or "")
    if confirm_ref != "dryrun:" + str(token)[:16]:
        raise _RemoteFailure("preview.confirm_ref does not match confirm_token")
    problems = preview.get("problems") or sentinel.get("problems") or []
    warnings = preview.get("warnings") or sentinel.get("warnings") or []
    fatal = [problem for problem in problems
             if not isinstance(problem, dict) or str(problem.get("code") or "") != "SCHEDULE_OUT_OF_WINDOW"]
    if fatal:
        messages = []
        for problem in fatal:
            text = (str(problem.get("message") or problem.get("code") or "").strip()
                    if isinstance(problem, dict) else str(problem).strip())
            if text and text not in messages:
                messages.append(text)
        raise _RemoteFailure("dry-run reported blocking problems: %s" % ("; ".join(messages) or "unknown"))
    exit_code = sentinel.get("dryrun_exit")
    if exit_code is None:
        exit_code = preview.get("dryrun_exit")
    updates = {
        "plan_data": plan,
        "plan_id": plan_id,
        "content_hash": content_hash,
        "schedule_at": str(plan.get("schedule_at") or sched),
        "confirm_token": str(token),
        "confirm_ref": confirm_ref,
        "preview_plan_id": str(preview.get("plan_id") or ""),
        "preview_fingerprint": str(preview.get("material_fingerprint") or ""),
        "preview_schedule_at": str(preview.get("schedule_at") or ""),
        "preview_generated_at": str(preview.get("generated_at") or ""),
        "preview_ok": not problems and exit_code in (0, None, "0"),
        "preview_problems": problems,
        "preview_warnings": warnings,
        "preview_exit_code": exit_code,
    }
    title = str((plan.get("piece") or {}).get("title") or "")
    if title:
        updates["title"] = title
    return updates


def _commit_edit(f, lock_path, batch_id, index, claim, updates):
    with _batch_lock(lock_path):
        try:
            state = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return None, "RESCHED CONFLICT: batch state unreadable: %s" % exc, 4
        if _batch_is_cancelled(state):
            return None, "RESCHED CONFLICT: batch cancelled during edit", 4
        if (str(state.get("status") or "") != "editing"
                or state.get("edit_token") != claim["edit_token"]):
            return None, "RESCHED CONFLICT: edit ownership lost (batch status %r)" % (
                state.get("status"),), 3
        if state.get("draft_revision") != claim["claimed_batch_rev"]:
            return None, "RESCHED CONFLICT: batch draft_revision changed %s -> %s" % (
                claim["claimed_batch_rev"], state.get("draft_revision")), 4
        cur_seq = int(state.get("storage_seq") or 0)
        if cur_seq != claim["claimed_seq"]:
            return None, "RESCHED CONFLICT: storage_seq changed %s -> %s" % (
                claim["claimed_seq"], cur_seq), 4
        item = _find_item(state, index)
        if item is None:
            return None, "RESCHED CONFLICT: item missing", 3
        if (str(item.get("status") or "") != "editing"
                or item.get("edit_token") != claim["edit_token"]):
            return None, "RESCHED CONFLICT: item edit ownership lost (item status %r)" % (
                item.get("status"),), 3
        if item.get("draft_revision") != claim["base_item_rev"]:
            return None, "RESCHED CONFLICT: item draft_revision changed %s -> %s" % (
                claim["base_item_rev"], item.get("draft_revision")), 4
        if claim.get("base_plan_id") and str(item.get("plan_id") or "") != claim["base_plan_id"]:
            return None, "RESCHED CONFLICT: item plan_id changed", 4
        item.update(updates)
        item["status"] = "pending"
        item.pop("edit_token", None)
        item.pop("edit_started_at", None)
        item.pop("wait_started_at", None)
        item.pop("queued_at", None)
        item.pop("submitted_at", None)
        item.pop("queue_token", None)
        item.pop("command_id", None)
        item.pop("error", None)
        state["status"] = "pending"
        state.pop("edit_token", None)
        state.pop("edit_started_at", None)
        state["expires_at"] = time.time() + PENDING_TTL_SECONDS
        state["confirmation_digest"] = None
        _content_hash_fn, digest_fn = _bot_contract_functions()
        state["confirmation_digest"] = digest_fn(state)
        state["storage_seq"] = claim["claimed_seq"] + 1
        _atomic_write_json(f, state)
        return state, None, 0


def _finalize_failure(f, lock_path, batch_id, index, claim, reason):
    """Release editing ownership after a failed edit without reviving cancellation."""
    try:
        with _batch_lock(lock_path):
            try:
                state = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return False
            if _batch_is_cancelled(state):
                return False
            if (str(state.get("status") or "") != "editing"
                    or state.get("edit_token") != claim["edit_token"]
                    or state.get("draft_revision") != claim["claimed_batch_rev"]
                    or int(state.get("storage_seq") or 0) != claim["claimed_seq"]):
                return False
            state["status"] = "needs_reconcile"
            state["reason"] = str(reason or "reschedule failed")[:500]
            state["confirmation_digest"] = None
            state.pop("edit_token", None)
            state.pop("edit_started_at", None)
            for item in state.get("items") or []:
                if not isinstance(item, dict):
                    continue
                if (item.get("index") == int(index)
                        and (item.get("edit_token") == claim["edit_token"]
                             or item.get("status") == "editing")):
                    item["status"] = "needs_reconcile"
                    item["error"] = str(reason or "reschedule failed")[:500]
                    item.pop("edit_token", None)
                    item.pop("edit_started_at", None)
                    item.pop("queued_at", None)
                    item.pop("submitted_at", None)
                    item.pop("queue_token", None)
                    _clear_credentials(item)
            state["storage_seq"] = claim["claimed_seq"] + 1
            _atomic_write_json(f, state)
            return True
    except OSError as exc:
        print("RESCHED WARNING: could not persist failure state:", exc)
        return False


def _write_latest(state):
    chat_id = state.get("chat_id")
    batch_id = state.get("batch_id")
    if not chat_id or not batch_id:
        return
    key = hashlib.sha1(str(chat_id).encode("utf-8")).hexdigest()[:16]
    try:
        _atomic_write_json(BATCH_DIR / ("latest_" + key + ".json"), {
            "batch_id": batch_id,
            "updated_at": time.time(),
        })
    except OSError:
        pass


def _refresh_dialog(batch, expected_rev):
    chat_id = batch.get("chat_id")
    customer_id = batch.get("customer_id")
    batch_id = batch.get("batch_id")
    if not chat_id or not customer_id or not batch_id:
        return False
    key = hashlib.sha256(json.dumps(
        [str(chat_id), str(customer_id)]).encode()).hexdigest()
    path = BATCH_DIR / "dialog" / (key + ".json")
    try:
        dialog = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(dialog, dict) or dialog.get("batch_id") != batch_id:
        return False
    dialog["status"] = "awaiting_confirmation"
    dialog["revision"] = expected_rev
    dialog["expires_at"] = time.time() + PENDING_TTL_SECONDS
    try:
        _atomic_write_json(path, dialog)
    except OSError:
        return False
    return True

def main(batch_id, index, sched):
    f = BATCH_DIR / (batch_id + ".json")
    lock_path = BATCH_DIR / (batch_id + ".json.lock")
    try:
        claim = _claim_edit(f, lock_path, batch_id, index, sched)
    except _Abort as exc:
        print(str(exc))
        return exc.code
    except OSError as exc:
        print("RESCHED FAILED: could not persist edit claim:", exc)
        return 2
    try:
        try:
            token, tail, sentinel = _run_remote_reschedule(claim, sched)
            updates = _validate_reschedule(claim, sched, token, sentinel)
        except Exception as exc:
            reason = "reschedule remote step failed: %s" % exc
            print("RESCHED FAILED", exc)
            _finalize_failure(f, lock_path, batch_id, index, claim, reason)
            return 2
        try:
            committed, conflict, conflict_code = _commit_edit(
                f, lock_path, batch_id, index, claim, updates)
        except Exception as exc:
            reason = "remote reschedule succeeded but local commit failed: %s" % exc
            print("RESCHED FAILED", reason)
            _finalize_failure(f, lock_path, batch_id, index, claim, reason)
            return 5
        if conflict_code:
            print(conflict)
            return conflict_code
        _write_latest(committed)
        _refresh_dialog(committed, claim["claimed_batch_rev"])
        print("OK item", index, sched, "token", token[:10], "status",
              committed.get("status"), "| tail:", tail[-160:].replace("\n", " "))
        return 0
    except BaseException:
        _finalize_failure(f, lock_path, batch_id, index, claim,
                          "unexpected reschedule helper error")
        raise

if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3]))

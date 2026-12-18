#!/usr/bin/env python3
"""Run a command on the customer PC with an explicit cwd (inherited cwd is stale)."""
import contextlib, json, os, sqlite3, sys, time, urllib.parse, urllib.request


def _sqlite_ro_uri(path):
    p = os.path.abspath(path)
    if os.name == "nt":
        p = "/" + p.replace("\\", "/").lstrip("/")
        safe = "/:"
    else:
        safe = "/"
    return f"file:{urllib.parse.quote(p, safe=safe)}?mode=ro"

CUST = os.environ.get("PUBLISH_CUSTOMER_ID", "")
ROOT = os.environ.get(
    "PUBLISH_CONTROL_HOME",
    "/home/ubuntu/workflow/projects/publish_control",
)
DB = os.path.join(ROOT, "control.db")


def _load_env():
    env = {}
    env_path = os.path.join(ROOT, ".env")
    if os.path.isfile(env_path):
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"\'')
    return env


def _get_token(env):
    tok = os.environ.get("CONTROL_ADMIN_TOKEN") or env.get("CONTROL_ADMIN_TOKEN")
    if not tok:
        raise RuntimeError("CONTROL_ADMIN_TOKEN not configured")
    return tok


def _get_base_url(env):
    url = os.environ.get("CONTROL_URL") or env.get("CONTROL_URL")
    if url:
        return url.rstrip("/")
    port = os.environ.get("CONTROL_PORT") or env.get("CONTROL_PORT") or "8899"
    return f"http://127.0.0.1:{port}"


def fire(op, args, wait=90):
    env = _load_env()
    tok = _get_token(env)
    base_url = _get_base_url(env)
    body = json.dumps({"customer_id": CUST, "op": op, "args": args}).encode()
    r = urllib.request.Request(f"{base_url}/api/remote/exec", data=body, method="POST")
    r.add_header("Content-Type", "application/json")
    r.add_header("Authorization", "Bearer " + tok)
    with urllib.request.urlopen(r, timeout=15) as resp:
        oid = json.loads(resp.read())["id"]
    end = time.time() + wait
    db_uri = _sqlite_ro_uri(DB)
    while time.time() < end:
        with contextlib.closing(sqlite3.connect(db_uri, uri=True)) as conn:
            row = conn.execute("select status,result from remote_ops where id=?", (oid,)).fetchone()
        if row and row[0] in ("done", "failed"):
            return row[0], json.loads(row[1] or "{}")
        time.sleep(1)
    return "timeout", {}


if __name__ == "__main__":
    ns = sys.argv[1:]
    if ns and ns[0] == "put":
        import base64 as b64
        data = open(ns[1], "rb").read()
        st, res = fire("write", {"path": ns[2], "base64": b64.b64encode(data).decode()}, wait=120)
        print(st, res.get("ok"), res.get("bytes"), res.get("error") or "")
    elif ns and ns[0] == "save":
        st, res = fire("read", {"path": ns[1]}, wait=120)
        if st == "done" and res.get("base64"):
            import base64 as b64
            data = b64.b64decode(res["base64"])
            open(ns[2], "wb").write(data)
            print("saved", ns[2], len(data), "bytes")
        else:
            print(st, res.get("error") or "no data")
    elif ns and ns[0] in ("ping", "ls", "read"):
        print(json.dumps(fire(ns[0], {"path": ns[1]} if len(ns) > 1 and ns[0] != "ping" else {}), ensure_ascii=False)[:8000])
    else:
        cwd = "C:\\Windows"
        if ns and ns[0].startswith("cwd="):
            cwd = ns[0][4:]
            ns = ns[1:]
        status, res = fire("exec", {"cmd": ns, "cwd": cwd, "timeout": 60})
        print(status, res.get("returncode"))
        print((res.get("stdout") or "")[:8000])
        if res.get("stderr"):
            print("STDERR:", (res.get("stderr") or "")[:2000])
        if res.get("error"):
            print("ERROR:", res["error"])

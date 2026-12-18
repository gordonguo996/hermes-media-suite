"""环境 → 真实抖音昵称缓存。

创作者后台页面会报当前登录账号的昵称（``/web/api/media/user/info/``）。
发布过程中顺手把它记下来，机器人下次就能显示「1号（漫半拍）」，
不用再让客户手填名字。只缓存昵称与时间，不含任何 cookie/token。
"""

from __future__ import annotations

import time
from pathlib import Path

from .jsonio import read_json, write_json
from .lock import FileLock

FILENAME = "account_names.json"


def _path(layout) -> Path:
    return Path(layout.run) / FILENAME


def load(layout) -> dict:
    """{env_id: {"nickname": str, "updated": int}}；读不出来就当空。"""
    try:
        data = read_json(_path(layout), {})
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def record(layout, env_id, nickname) -> bool:
    """记下一个环境登录的抖音昵称；没有变化返回 False。"""
    env_id = str(env_id or "").strip()
    nickname = str(nickname or "").strip()[:24]
    if not env_id or not nickname:
        return False
    path = _path(layout)
    lock = FileLock(path.with_suffix(".lock"))
    if not lock.acquire(timeout=5.0):
        return False
    try:
        data = load(layout)
        entry = data.get(env_id)
        entry = dict(entry) if isinstance(entry, dict) else {}
        if entry.get("nickname") == nickname:
            return False
        entry["nickname"] = nickname
        entry["updated"] = int(time.time())
        data[env_id] = entry
        write_json(path, data, indent=1)
    except Exception:
        return False
    finally:
        lock.release()
    return True

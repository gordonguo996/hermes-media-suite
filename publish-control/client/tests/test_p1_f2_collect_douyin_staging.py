"""F2 regression: Douyin exports must use per-operation staging files."""

from __future__ import annotations

import json
import sys
import threading
import types
import zipfile
from pathlib import Path

import pytest


CLIENT = Path(__file__).resolve().parents[1]
AGENT = CLIENT / "agent"
if str(AGENT) not in sys.path:
    sys.path.insert(0, str(AGENT))

from winport import collect_douyin  # noqa: E402
from winport.minimal_xlsx import write_xlsx  # noqa: E402
from winport.paths import Layout  # noqa: E402


HEADER = [
    "作品标题", "播放量", "点赞", "评论", "分享", "收藏", "完播率",
    "涨粉", "发布时间", "作品类型", "作品状态", "作品ID", "备注",
]


def _layout(tmp_path):
    return Layout(
        program=tmp_path / "program",
        data=tmp_path / "data",
        system=tmp_path / "system",
    ).ensure()


def _export_bytes(tmp_path, title):
    path = tmp_path / (title + ".xlsx")
    write_xlsx(path, [
        HEADER,
        [title, "10", "2", "1", "0", "1", "50%", "1", "2026-12-18",
         "视频", "公开", "item-" + title, ""],
    ])
    return path.read_bytes()


def _install_fake_playwright(monkeypatch, datasets):
    class _Response:
        def __init__(self, *, payload=None, body=b"", ok=True):
            self._payload = payload
            self._body = body
            self.ok = ok

        def json(self):
            return self._payload

        def body(self):
            return self._body

    class _Request:
        def __init__(self, dataset):
            self.dataset = dataset

        def get(self, url, timeout=None):
            if "media/user/info" in url:
                return _Response(payload={
                    "data": {"uid": self.dataset["uid"],
                             "nickname": self.dataset["name"]},
                })
            if "item/list/download" in url:
                return _Response(body=self.dataset["body"])
            raise AssertionError("unexpected URL: %s" % url)

    class _Page:
        def __init__(self, dataset):
            self.url = "https://creator.douyin.com/creator-micro/content/manage"
            self.request = _Request(dataset)

        def close(self):
            return None

    class _Context:
        def __init__(self, dataset):
            self.pages = [_Page(dataset)]

        def new_page(self):
            return _Page(self.pages[0].request.dataset)

    class _Browser:
        def __init__(self, dataset):
            self.contexts = [_Context(dataset)]

    class _Chromium:
        def connect_over_cdp(self, url):
            port = int(str(url).rsplit(":", 1)[1])
            return _Browser(datasets[port])

    class _Playwright:
        chromium = _Chromium()

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    sync_api = types.ModuleType("playwright.sync_api")
    sync_api.sync_playwright = lambda: _Playwright()
    package = types.ModuleType("playwright")
    package.sync_api = sync_api
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)


def test_two_envs_interleaved_write_and_read_keep_reports_bound(tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    title_a, title_b = "视频-A", "视频-B"
    datasets = {
        9224: {"uid": "uid-A", "name": "账号甲",
               "body": _export_bytes(tmp_path, title_a)},
        9225: {"uid": "uid-B", "name": "账号乙",
               "body": _export_bytes(tmp_path, title_b)},
    }
    _install_fake_playwright(monkeypatch, datasets)

    real_collect_offline = collect_douyin.collect_offline
    gate = threading.Barrier(2)
    read_paths = []
    read_lock = threading.Lock()

    def gated_collect_offline(layout_arg, xlsx_path, **kw):
        with read_lock:
            read_paths.append(str(xlsx_path))
        gate.wait(timeout=10)
        return real_collect_offline(layout_arg, xlsx_path, **kw)

    monkeypatch.setattr(collect_douyin, "collect_offline", gated_collect_offline)

    results = {}
    errors = []

    def run(env_id, port):
        try:
            results[env_id] = collect_douyin.collect_via_cdp(
                layout, port=port, env_id=env_id)
        except Exception as exc:
            errors.append((env_id, exc))

    threads = [
        threading.Thread(target=run, args=("env-A", 9224)),
        threading.Thread(target=run, args=("env-B", 9225)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert errors == []
    assert set(results) == {"env-A", "env-B"}
    expected = {
        "env-A": ("uid-A", "账号甲", title_a),
        "env-B": ("uid-B", "账号乙", title_b),
    }
    for env_id, (uid, account_name, title) in expected.items():
        result = results[env_id]
        normalized = result["normalized"]
        assert normalized["account"]["uid"] == uid
        assert normalized["account_name"] == account_name
        assert normalized["records"][0]["作品标题"] == title
        with open(result["outputs"]["json"], encoding="utf-8") as fh:
            saved = json.load(fh)
        assert saved["account"]["uid"] == uid
        assert saved["account_name"] == account_name
        assert saved["records"][0]["作品标题"] == title

    assert len(set(read_paths)) == 2
    assert all(Path(path).name != "douyin-export.xlsx" for path in read_paths)
    leftovers = [path.name for path in layout.run.iterdir()
                 if "douyin-export" in path.name]
    assert leftovers == []


def test_staging_file_is_cleaned_after_parse_failure(tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    _install_fake_playwright(monkeypatch, {
        9224: {"uid": "uid-A", "name": "账号甲", "body": b"not-an-xlsx"},
    })

    with pytest.raises(zipfile.BadZipFile):
        collect_douyin.collect_via_cdp(layout, port=9224, env_id="env-A")

    leftovers = [path.name for path in layout.run.iterdir()
                 if "douyin-export" in path.name]
    assert leftovers == []


def test_same_nickname_different_uid_keeps_reports_isolated(tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    title_a, title_b = "同名-A", "同名-B"
    _install_fake_playwright(monkeypatch, {
        9224: {"uid": "uid-A", "name": "同名账号",
               "body": _export_bytes(tmp_path, title_a)},
        9225: {"uid": "uid-B", "name": "同名账号",
               "body": _export_bytes(tmp_path, title_b)},
    })

    a = collect_douyin.collect_via_cdp(layout, port=9224, env_id="env-A")
    b = collect_douyin.collect_via_cdp(layout, port=9225, env_id="env-B")

    assert a["outputs"]["json"] != b["outputs"]["json"]
    assert a["outputs"]["csv"] != b["outputs"]["csv"]
    saved_a = json.loads(Path(a["outputs"]["json"]).read_text(encoding="utf-8"))
    saved_b = json.loads(Path(b["outputs"]["json"]).read_text(encoding="utf-8"))
    assert saved_a["account"]["uid"] == "uid-A"
    assert saved_a["account_name"] == "同名账号"
    assert saved_a["records"][0]["作品标题"] == title_a
    assert saved_b["account"]["uid"] == "uid-B"
    assert saved_b["account_name"] == "同名账号"
    assert saved_b["records"][0]["作品标题"] == title_b
    assert title_a in Path(a["outputs"]["csv"]).read_text(encoding="utf-8-sig")
    assert title_b in Path(b["outputs"]["csv"]).read_text(encoding="utf-8-sig")


def test_distinct_operation_ids_use_distinct_staging_paths(tmp_path, monkeypatch):
    layout = _layout(tmp_path)
    title_a, title_b = "操作-A", "操作-B"
    _install_fake_playwright(monkeypatch, {
        9224: {"uid": "uid-A", "name": "甲",
               "body": _export_bytes(tmp_path, title_a)},
        9225: {"uid": "uid-B", "name": "乙",
               "body": _export_bytes(tmp_path, title_b)},
    })

    real = collect_douyin.collect_offline
    staged_paths = []
    nested = {"done": False}

    def interleaved(layout_arg, path, **kw):
        staged_paths.append(str(path))
        if not nested["done"]:
            nested["done"] = True
            collect_douyin.collect_via_cdp(
                layout, port=9225, env_id="env-B", operation_id="a?b")
        return real(layout_arg, path, **kw)

    monkeypatch.setattr(collect_douyin, "collect_offline", interleaved)
    result = collect_douyin.collect_via_cdp(
        layout, port=9224, env_id="env-A", operation_id="a/b")

    assert len(staged_paths) == 2
    assert staged_paths[0] != staged_paths[1]
    saved = json.loads(Path(result["outputs"]["json"]).read_text(encoding="utf-8"))
    assert saved["account"]["uid"] == "uid-A"
    assert saved["records"][0]["作品标题"] == title_a
    leftovers = [path.name for path in layout.run.iterdir()
                 if "douyin-export" in path.name]
    assert leftovers == []


def test_missing_account_identity_uses_independent_paths(tmp_path):
    layout = _layout(tmp_path)
    normalized = {
        "header": list(HEADER),
        "column_count": len(HEADER),
        "column_count_ok": True,
        "row_count": 1,
        "account_name": "未识别账号",
        "records": [{"作品标题": "无身份作品"}],
    }
    first = collect_douyin.write_outputs(layout, normalized, day="20261218")
    second = collect_douyin.write_outputs(layout, normalized, day="20261218")
    assert first["json"] != second["json"]
    assert first["csv"] != second["csv"]
    assert Path(first["json"]).is_file()
    assert Path(second["json"]).is_file()

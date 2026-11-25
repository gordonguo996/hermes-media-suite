"""1.2.228: security-software detection and whitelist notice contract."""
from __future__ import annotations

import json
import types
from pathlib import Path

from agent.winport import security_coexist as av


def test_detects_360_tencent_huorong_from_processes_and_paths():
    found = av.detect_products(
        processes={"360tray.exe", "QQPCTray.exe", "hipstray.exe"},
        path_exists=lambda _path: False)
    assert {item["id"] for item in found} == {"360", "tencent", "huorong"}
    assert all(item["evidence"] for item in found)


def test_detects_defender_from_documented_path_only():
    found = av.detect_products(processes=set(),
                               path_exists=lambda path: path.lower().endswith(
                                   "\\windows defender"))
    assert [item["id"] for item in found] == ["defender"]
    assert any("Windows Defender" in item for item in found[0]["evidence"])


def test_whitelist_text_has_paths_steps_and_utf8_bom(tmp_path):
    program = tmp_path / "程序" / "publish-assistant"
    data = tmp_path / "数据" / "publish-worker"
    products = [{"id": "360", "name": "360 安全卫士 / 360 杀毒",
                 "evidence": ["进程 360tray.exe"]}]
    paths = av.whitelist_paths(program, data)
    text = av.build_whitelist_text(products, paths, program=program, data=data,
                                   now="2026-11-25 12:00:00")
    assert str(program) in text and str(data) in text
    assert "信任区" in text and "排除项" in text and "setup-1.2.228.exe" in text
    target = tmp_path / av.WHITELIST_NAME
    av.write_whitelist(target, text)
    raw = target.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in raw
    assert "安全软件白名单" in raw.decode("utf-8-sig")


def test_defender_not_elevated_does_not_call_powershell(tmp_path):
    calls = []
    result = av.configure_defender(
        av.whitelist_paths(tmp_path / "p", tmp_path / "d"), elevated=False,
        runner=lambda *a, **k: calls.append(a))
    assert result["attempted"] is False and result["applied"] is False
    assert result["reason"] == "not_elevated"
    assert calls == []


def test_defender_elevated_writes_and_reads_back(tmp_path):
    paths = av.whitelist_paths(tmp_path / "p", tmp_path / "d")
    effective = [item["path"] for item in paths]
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        return types.SimpleNamespace(
            returncode=0, stdout=(json.dumps(effective) + "\n").encode("utf-8"),
            stderr=b"")

    result = av.configure_defender(paths, elevated=True, runner=runner)
    assert result["attempted"] is True
    assert result["applied"] is True
    assert result["effective"] == effective
    assert "-EncodedCommand" in calls[0][0]
    assert "-NoProfile" in calls[0][0]


def test_defender_readback_missing_is_not_reported_as_success(tmp_path):
    paths = av.whitelist_paths(tmp_path / "p", tmp_path / "d")

    def runner(argv, **kwargs):
        return types.SimpleNamespace(
            returncode=0, stdout=(json.dumps([paths[0]["path"]]) + "\n").encode("utf-8"),
            stderr=b"")

    result = av.configure_defender(paths, elevated=True, runner=runner)
    assert result["applied"] is False
    assert result["reason"].startswith("readback_missing")


def test_run_writes_notice_and_machine_readable_json(tmp_path):
    desktop = tmp_path / "desktop"
    result = av.run(
        tmp_path / "p", tmp_path / "d", desktop=desktop,
        processes={"360tray.exe"}, path_exists=lambda _path: False,
        elevated=False, now="2026-11-25T12:00:00+08:00")
    assert result["notice_required"] is True
    assert Path(result["whitelist_notice"]).is_file()
    payload = json.loads(Path(result["json_path"]).read_text(encoding="utf-8"))
    assert payload["products"][0]["id"] == "360"
    assert payload["defender"]["attempted"] is False


def test_no_registry_guessing_in_source():
    source = Path(av.__file__).read_text(encoding="utf-8")
    assert "winreg" not in source
    assert "HKEY_" not in source

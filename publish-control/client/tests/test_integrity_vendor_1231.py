"""1.2.231: pip-installed surplus under runtime/Lib/site-packages must not pause publishing."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from agent.winport import integrity


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_program(tmp_path: Path) -> Path:
    prog = tmp_path / "prog"
    (prog / "agent" / "winport").mkdir(parents=True)
    (prog / "runtime" / "Lib" / "site-packages" / "certifi").mkdir(parents=True)
    (prog / "agent" / "winport" / "cli.py").write_text("print('x')\n", encoding="utf-8")
    (prog / "runtime" / "Lib" / "site-packages" / "certifi" / "core.py").write_text(
        "CA = ''\n", encoding="utf-8")
    files = {
        "agent/winport/cli.py": {"sha256": _sha(prog / "agent/winport/cli.py")},
        "runtime/Lib/site-packages/certifi/core.py": {
            "sha256": _sha(prog / "runtime/Lib/site-packages/certifi/core.py")},
    }
    (prog / "MANIFEST.json").write_text(
        json.dumps({"schema_version": "1.0", "version": "1.2.231", "files": files}),
        encoding="utf-8")
    (prog / "SHA256SUMS.txt").write_text("", encoding="utf-8")
    return prog


def test_pip_surplus_in_vendor_tree_is_reported_not_fatal(tmp_path):
    prog = _make_program(tmp_path)
    extra = prog / "runtime/Lib/site-packages/certifi/tests"
    extra.mkdir()
    (extra / "test_certify.py").write_text("def test_a(): pass\n", encoding="utf-8")
    (prog / "runtime/Lib/site-packages/certifi/py.typed").write_text("", encoding="utf-8")

    verdict = integrity.verify_program(prog, full=True)

    assert verdict["ok"] is True, verdict
    assert verdict["extra"] == []
    assert "runtime/Lib/site-packages/certifi/py.typed" in verdict["vendor_extra"]
    assert any("非内置文件" in verdict["summary"] for _ in [0])


def test_tracked_vendor_file_still_hashed(tmp_path):
    prog = _make_program(tmp_path)
    (prog / "runtime/Lib/site-packages/certifi/core.py").write_text(
        "CA = 'tampered'\n", encoding="utf-8")

    verdict = integrity.verify_program(prog, full=True)

    assert verdict["ok"] is False, verdict
    assert "runtime/Lib/site-packages/certifi/core.py" in verdict["modified"]


def test_extra_outside_vendor_tree_is_still_fatal(tmp_path):
    prog = _make_program(tmp_path)
    (prog / "agent" / "evil.py").write_text("print('boom')\n", encoding="utf-8")

    verdict = integrity.verify_program(prog, full=True)

    assert verdict["ok"] is False, verdict
    assert "agent/evil.py" in verdict["extra"]


def test_version_label_tolerates_trailing_newline(tmp_path):
    """1.2.232: installer writes '1.2.231', updater writes '1.2.231\\n'."""
    prog = _make_program(tmp_path)
    (prog / "VERSION").write_text("1.2.231\n", encoding="utf-8")
    files = json.loads((prog / "MANIFEST.json").read_text(encoding="utf-8"))
    files["files"]["VERSION"] = {"sha256": "deadbeef"}
    (prog / "MANIFEST.json").write_text(json.dumps(files), encoding="utf-8")

    verdict = integrity.verify_program(prog, full=True)

    assert verdict["ok"] is True, verdict


def test_version_label_still_catches_wrong_version(tmp_path):
    prog = _make_program(tmp_path)
    (prog / "VERSION").write_text("1.2.199\n", encoding="utf-8")
    files = json.loads((prog / "MANIFEST.json").read_text(encoding="utf-8"))
    files["files"]["VERSION"] = {"sha256": "deadbeef"}
    (prog / "MANIFEST.json").write_text(json.dumps(files), encoding="utf-8")

    verdict = integrity.verify_program(prog, full=True)

    assert verdict["ok"] is False, verdict
    assert "VERSION" in verdict["modified"]


def test_pip_console_scripts_in_runtime_scripts_are_vendor(tmp_path):
    prog = _make_program(tmp_path)
    scripts = prog / "runtime/Scripts"
    scripts.mkdir(parents=True)
    (scripts / "wsdump.exe").write_bytes(b"MZ")

    verdict = integrity.verify_program(prog, full=True)

    assert verdict["ok"] is True, verdict
    assert "runtime/Scripts/wsdump.exe" in verdict["vendor_extra"]

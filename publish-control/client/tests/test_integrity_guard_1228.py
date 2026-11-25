"""1.2.228: full-tree integrity, install gate and resident guard."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from agent.winport import integrity, integrity_guard
from agent.winport.paths import Layout
from agent.winport.publish_guard import PublishHoldStore

CLIENT = Path(__file__).resolve().parents[1]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_program(tmp_path: Path) -> Path:
    prog = tmp_path / "prog"
    (prog / "agent" / "winport").mkdir(parents=True)
    (prog / "runtime").mkdir(parents=True)
    (prog / "wheels").mkdir(parents=True)
    (prog / "config").mkdir(parents=True)
    (prog / "agent" / "winport" / "cli.py").write_text("print('x')\n", encoding="utf-8")
    (prog / "agent" / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    (prog / "wheels" / "pkg.whl").write_bytes(b"wheel-bytes")
    (prog / "runtime" / "vcruntime140.dll.__rt").write_bytes(b"vc-runtime")
    (prog / "runtime" / "vcruntime140.dll").write_bytes(b"vc-runtime")
    (prog / "config" / "activation.json").write_text("{}", encoding="utf-8")
    files = {}
    for rel in ("agent/winport/cli.py", "agent/module.py", "wheels/pkg.whl",
                "runtime/vcruntime140.dll.__rt"):
        path = prog / rel
        files[rel] = {"sha256": _sha(path), "bytes": path.stat().st_size}
    manifest = {"schema_version": "1.0", "version": "1.2.228", "files": files}
    (prog / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    (prog / "SHA256SUMS.txt").write_text("", encoding="utf-8")
    return prog


def test_full_check_covers_runtime_wheels_and_derived_dll(tmp_path):
    prog = _make_program(tmp_path)
    verdict = integrity.verify_program(prog, full=True)
    assert verdict["ok"] is True, verdict
    assert verdict["mode"] == "full"
    assert "runtime/vcruntime140.dll" in verdict["derived"]


def test_full_check_flags_extra_outside_startup_chain(tmp_path):
    prog = _make_program(tmp_path)
    (prog / "runtime" / "evil.dll").write_bytes(b"evil")
    verdict = integrity.verify_program(prog)
    assert verdict["ok"] is False
    assert "runtime/evil.dll" in verdict["extra"]


def test_full_check_hashes_wheels_and_derived_bytes(tmp_path):
    prog = _make_program(tmp_path)
    (prog / "wheels" / "pkg.whl").write_bytes(b"tampered")
    (prog / "runtime" / "vcruntime140.dll").write_bytes(b"different")
    verdict = integrity.verify_program(prog)
    assert verdict["ok"] is False
    assert "wheels/pkg.whl" in verdict["modified"]
    assert any(item.startswith("runtime/vcruntime140.dll") for item in verdict["modified"])


def test_pycache_with_known_source_is_ignored_but_rogue_pyc_is_extra(tmp_path):
    prog = _make_program(tmp_path)
    cache = prog / "agent" / "__pycache__"
    cache.mkdir()
    (cache / "module.cpython-311.pyc").write_bytes(b"cache")
    assert integrity.verify_program(prog)["ok"] is True
    (cache / "rogue.cpython-311.pyc").write_bytes(b"rogue")
    verdict = integrity.verify_program(prog)
    assert verdict["ok"] is False
    assert "agent/__pycache__/rogue.cpython-311.pyc" in verdict["extra"]


def test_activation_state_is_not_extra_but_is_hashed_when_tracked(tmp_path):
    prog = _make_program(tmp_path)
    act = prog / "config" / "activation.json"
    act.write_text('{"endpoint": "https://x"}', encoding="utf-8")
    assert integrity.verify_program(prog)["ok"] is True     # untracked state
    manifest = json.loads((prog / "MANIFEST.json").read_text(encoding="utf-8"))
    manifest["files"]["config/activation.json"] = {"sha256": _sha(act),
                                                   "bytes": act.stat().st_size}
    (prog / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert integrity.verify_program(prog)["ok"] is True
    act.write_text("{}", encoding="utf-8")
    verdict = integrity.verify_program(prog)
    assert verdict["ok"] is False
    assert "config/activation.json" in verdict["modified"]


def test_guard_pauses_and_recovers_with_desktop_notice(tmp_path, monkeypatch):
    prog = _make_program(tmp_path)
    data = tmp_path / "data"
    for sub in ("run", "logs"):
        (data / sub).mkdir(parents=True)
    layout = Layout(program=prog, data=data, system=tmp_path / "system")
    desktop = tmp_path / "desktop"
    monkeypatch.setattr(integrity_guard, "_channel_ids", lambda _layout: ["ch-1"])
    (prog / "agent" / "winport" / "cli.py").write_text("hacked\n", encoding="utf-8")
    state = integrity_guard.check_and_apply(
        layout, program=prog, desktop=desktop, version="1.2.228")
    assert state["ok"] is False and state["paused_publish"] is True
    alert = desktop / integrity.DESKTOP_ALERT_NAME
    assert alert.is_file()
    assert alert.read_bytes().startswith(b"\xef\xbb\xbf")
    text = alert.read_text(encoding="utf-8-sig")
    assert "自动发布已暂停" in text and "setup-1.2.228.exe" in text
    hold = PublishHoldStore(data / "run" / "publish_holds.json").get("ch-1")
    assert hold and hold.get("reason_code") == "integrity_failed"

    (prog / "agent" / "winport" / "cli.py").write_text("print('x')\n", encoding="utf-8")
    state = integrity_guard.check_and_apply(
        layout, program=prog, desktop=desktop, version="1.2.228")
    assert state["ok"] is True and state["paused_publish"] is False
    assert not alert.exists()
    assert PublishHoldStore(data / "run" / "publish_holds.json").get("ch-1") is None


def test_installer_and_launcher_wire_the_full_check():
    boot = (CLIENT / "scripts" / "bootstrap_py.py").read_text(encoding="utf-8")
    nsi = (CLIENT / "installer" / "setup.nsi").read_text(encoding="utf-8-sig")
    bat = (CLIENT / "bootstrap.bat").read_bytes()
    build = (CLIENT / "tools" / "build_setup.py").read_text(encoding="utf-8")
    assert "install-integrity.json" in boot
    assert "step_integrity_verify" in boot
    assert "程序文件缺失" in boot and "utf-16-le" in boot
    assert "install-integrity.json" in nsi and "StrCpy $0 7" in nsi
    assert b"-B" in bat and b"PYTHONDONTWRITEBYTECODE" in bat
    assert "run_panel.py" in build and "selftest.bat" in build


def test_self_binding_uses_canonical_zeroed_hash(tmp_path):
    """A full-tree check must use build_bundle's canonical binding digest.

    Regression: hashing PACKAGE_BINDING.json raw would report every packaged
    install as modified, so the installer would roll back forever.
    """
    prog = _make_program(tmp_path)
    binding = {"schema_version": "1.0",
               "snapshot_manifest_sha256": "a" * 64,
               "version": "1.2.228"}
    target = prog / "PACKAGE_BINDING.json"
    target.write_text(json.dumps(binding, ensure_ascii=True, indent=2,
                                 sort_keys=True) + "\n", encoding="utf-8")
    zeroed = dict(binding)
    zeroed["snapshot_manifest_sha256"] = "0" * 64
    canonical = (json.dumps(zeroed, ensure_ascii=True, indent=2,
                            sort_keys=True) + "\n").encode("utf-8")
    manifest = json.loads((prog / "MANIFEST.json").read_text(encoding="utf-8"))
    manifest["files"]["PACKAGE_BINDING.json"] = {
        "sha256": hashlib.sha256(canonical).hexdigest(),
        "bytes": target.stat().st_size, "self_binding": True}
    (prog / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")

    assert integrity.verify_program(prog)["ok"] is True
    binding["snapshot_manifest_sha256"] = "b" * 64
    target.write_text(json.dumps(binding, ensure_ascii=True, indent=2,
                                 sort_keys=True) + "\n", encoding="utf-8")
    assert integrity.verify_program(prog)["ok"] is True
    binding["version"] = "9.9.9"
    target.write_text(json.dumps(binding, ensure_ascii=True, indent=2,
                                 sort_keys=True) + "\n", encoding="utf-8")
    verdict = integrity.verify_program(prog)
    assert verdict["ok"] is False
    assert "PACKAGE_BINDING.json" in verdict["modified"]

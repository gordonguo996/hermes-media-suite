"""Windows launch entries must separate browser boot URLs from health probes.

The readiness marker's ``panel_url`` carries the browser boot token
(``/?token=...``).  The VBS and PowerShell launchers must keep opening that
boot URL in the browser, but append ``/healthz`` only to a queryless loopback
base URL.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest


CLIENT = Path(__file__).resolve().parents[1]
SCRIPTS = CLIENT / "scripts"
BASE_URL = "http://127.0.0.1:9223/"
BOOT_URL = BASE_URL + "?token=" + ("A" * 43)


def _read_script(name: str) -> str:
    data = (SCRIPTS / name).read_bytes()
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _vbs_function(source: str, name: str) -> str:
    match = re.search(
        r"(?ims)^Function\s+" + re.escape(name) + r"\b.*?^End Function\b",
        source)
    assert match, f"VBS function {name} not found"
    return match.group(0)


@pytest.mark.parametrize("name", ["launcher.vbs", "run-agent.vbs"])
def test_vbs_health_probe_uses_queryless_loopback_base(name):
    source = _read_script(name)
    panel_url = _vbs_function(source, "PanelUrl")
    base_fn = _vbs_function(source, "PanelBaseUrl")
    answers = _vbs_function(source, "PanelAnswers")

    # Marker validation still requires loopback and an explicit valid port.
    assert r"^https?://(127\.0\.0\.1|localhost|\[::1\]):([0-9]{1,5})/" in panel_url
    assert "port = CLng(m(0).SubMatches(1))" in panel_url
    assert "gPanelPort = port" in panel_url
    assert "PanelUrl = url" in panel_url

    # The probe base strips query/fragment and must be the exact loopback root.
    assert 'InStr(base, "?")' in base_fn
    assert 'InStr(base, "#")' in base_fn
    assert base_fn.count("Left(base, p - 1)") >= 2
    base_match = re.search(r're\.Pattern = "([^"]+)"', base_fn)
    assert base_match
    base_pattern = base_match.group(1)
    assert base_pattern == (
        r"^https?://(127\.0\.0\.1|localhost|\[::1\]):([0-9]{1,5})/$")
    assert re.match(base_pattern, BASE_URL, re.I)
    assert not re.match(base_pattern, BOOT_URL, re.I)

    # /healthz is appended to that base, never to the token-bearing boot URL.
    assert "baseUrl = PanelBaseUrl(url)" in answers
    assert 'If baseUrl = "" Then Exit Function' in answers
    assert 'http.Open "GET", baseUrl & "healthz", False' in answers
    assert 'url & "healthz"' not in source
    assert "?token" not in answers


def test_launcher_keeps_boot_url_for_browser_and_appends_env_correctly():
    source = _read_script("launcher.vbs")
    finish = _vbs_function(source, "Finish")
    assert "u = gPanelUrl" in finish
    assert "shell.Run u, 1, False" in finish
    assert 'If InStr(u, "?") > 0 Then' in finish
    assert 'u = u & "&env=" & gEnvId & "#" & gEnvId' in finish
    assert 'u = u & "?env=" & gEnvId & "#" & gEnvId' in finish
    assert 'If gEnvId <> "" Then u = u & "?env="' not in source

    # The browser still receives the full marker boot URL with its token.
    panel_url = _vbs_function(source, "PanelUrl")
    assert "gPanelUrl = url" in panel_url
    assert "PanelUrl = url" in panel_url


def test_panel_ps1_splits_boot_url_and_probe_base():
    source = _read_script("panel.ps1")

    boot_match = re.search(r"\$bootUrl -notmatch '([^']+)'", source)
    assert boot_match
    boot_pattern = boot_match.group(1)
    assert r"127\.0\.0\.1|localhost|\[::1\]" in boot_pattern
    assert "(https?://" in boot_pattern
    assert "([0-9]{1,5})/" in boot_pattern
    py_boot = re.compile(boot_pattern.replace("(?i)", "", 1), re.I)
    assert py_boot.match(BOOT_URL)
    assert py_boot.match(BASE_URL)
    assert not py_boot.match("http://127.0.0.1:9223/extra?token=x")
    assert not py_boot.match("http://127.0.0.1:9223@evil.invalid/?token=x")
    assert not py_boot.match("http://evil.invalid:9223/?token=x")

    assert "$baseUrl = [string]$Matches[1]" in source
    assert "$port = [int]$Matches[3]" in source
    assert "Test-PanelHealth $baseUrl $token" in source
    assert "Url = $bootUrl; BaseUrl = $baseUrl" in source

    assert "function Test-PanelHealth([string]$BaseUrl, [string]$Token)" in source
    base_match = re.search(r"\$BaseUrl -notmatch '([^']+)'", source)
    assert base_match
    base_pattern = base_match.group(1)
    py_base = re.compile(base_pattern.replace("(?i)", "", 1), re.I)
    assert py_base.match(BASE_URL)
    assert not py_base.match(BOOT_URL)
    assert "Create($BaseUrl + 'healthz')" in source
    assert "Create($url + 'healthz')" not in source
    assert "Create($Url + 'healthz')" not in source

    # Browser opens the boot URL (token kept), and env joins with & if a query exists.
    assert "$openUrl = $panel.Url" in source
    assert "$sep = '?'" in source
    assert "if ($openUrl.Contains('?')) { $sep = '&' }" in source
    assert "$openUrl = $openUrl + $sep + 'env=' + $escaped + '#' + $escaped" in source
    assert "$openUrl = $openUrl + '?env='" not in source


def test_boot_url_query_is_stripped_before_appending_healthz():
    health_url = BOOT_URL.split("#", 1)[0].split("?", 1)[0] + "healthz"
    assert health_url == "http://127.0.0.1:9223/healthz"
    assert "token=" not in health_url
    assert "?" not in health_url

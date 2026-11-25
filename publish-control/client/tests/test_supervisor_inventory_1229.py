"""One unreadable process must not keep the customer's panel closed.

A customer machine refused to start with ``Startup failed: process name
unreadable``: psutil returned an empty name for a protected process while
enumerating supervisors, and run_panel treated that as fatal.
"""
import sys
import types

import run_panel


class _Error(Exception):
    pass


class _AccessDenied(_Error):
    pass


class _NoSuchProcess(_Error):
    pass


class _Proc:
    def __init__(self, pid, name, cmdline=None, name_error=None, cmdline_error=None):
        self.pid = pid
        self._name = name
        self._cmdline = cmdline
        self._name_error = name_error
        self._cmdline_error = cmdline_error

    def name(self):
        if self._name_error:
            raise self._name_error
        return self._name

    def cmdline(self):
        if self._cmdline_error:
            raise self._cmdline_error
        return self._cmdline


def _install_fake_psutil(procs, monkeypatch):
    fake = types.ModuleType("psutil")
    fake.Error = _Error
    fake.AccessDenied = _AccessDenied
    fake.NoSuchProcess = _NoSuchProcess
    fake.process_iter = lambda: iter(procs)
    monkeypatch.setitem(sys.modules, "psutil", fake)


def test_unreadable_processes_are_skipped(monkeypatch):
    supervisor = r"C:\app\scripts\run-agent-task.vbs"
    procs = [
        _Proc(0, "", name_error=_AccessDenied()),
        _Proc(4, ""),
        _Proc(8, "chrome.exe", cmdline=[r"C:\chrome.exe"]),
        _Proc(16, "WSCRIPT.EXE", cmdline_error=_AccessDenied()),
        _Proc(32, "wscript.exe", [r"C:\Windows\System32\wscript.exe",
                                  "//nologo", supervisor]),
    ]
    _install_fake_psutil(procs, monkeypatch)

    assert run_panel.supervisor_processes() == [(32, supervisor)]

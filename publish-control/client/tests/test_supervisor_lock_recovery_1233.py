"""1.2.233 P0 regression: stale supervisor guard self-heals without breaking single instance.

Windows reproduction (run as the same user that starts the supervisor):

1. Stop the supervisor and agent, then create
   ``%LOCALAPPDATA%\\HuolongAgent\\publish-worker\\run\\supervisor.lock.guard``.
2. Set that folder's CreationTime to two minutes ago, leave no ``supervisor.lock``
   or leave ``supervisor.lock\\owner.txt`` missing/empty, and start
   ``wscript.exe scripts\\run-agent-task.vbs``.  The guard is removed, a new
   owner.txt is written, and the supervisor starts instead of logging error 58.
3. Repeat with a live ``supervisor.lock`` whose owner.txt contains a running
   supervisor PID and a guard older than 30 seconds.  The live owner's guard
   must remain and the second supervisor must exit without deleting it.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path


CLIENT = Path(__file__).resolve().parents[1]
VBS = CLIENT / "scripts" / "run-agent-task.vbs"


def _read_vbs() -> str:
    return VBS.read_text(encoding="ascii")


def _function_body(source: str, name: str) -> str:
    match = re.search(
        r"(?ms)^Function\s+" + re.escape(name) + r"\b.*?^End Function\b",
        source,
    )
    if not match:
        raise AssertionError(f"missing VBScript function: {name}")
    return match.group(0)


def _sub_body(source: str, name: str) -> str:
    match = re.search(
        r"(?ms)^Sub\s+" + re.escape(name) + r"\b.*?^End Sub\b",
        source,
    )
    if not match:
        raise AssertionError(f"missing VBScript sub: {name}")
    return match.group(0)


class SupervisorGuardRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        raw = VBS.read_bytes()
        self.assertTrue(raw.startswith(b"' run-agent-task.vbs"))
        self.assertNotIn(b"\r\n\n", raw)
        self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"))
        self.raw = raw
        self.source = _read_vbs()

    def test_guard_create_error_58_attempts_recovery_then_retries_once(self) -> None:
        body = _function_body(self.source, "AcquireSupervisorLock")
        self.assertIn("If Err.Number = 58 Then", body)
        self.assertIn("RecoverStaleSupervisorGuard(guard)", body)
        self.assertIn("fso.CreateFolder guard", body)
        self.assertIn("createdGuard", body)
        self.assertIn("If Not createdGuard Then", body)
        # Never delete a guard that this process failed to create.
        self.assertLess(body.index("If Not createdGuard Then"), body.index("fso.DeleteFolder guard, True"))
        self.assertEqual(self.source.count("fso.DeleteFolder guard, True"), 2)

    def test_stale_guard_requires_elapsed_grace_and_dead_or_missing_owner(self) -> None:
        body = _function_body(self.source, "RecoverStaleSupervisorGuard")
        self.assertIn('DateDiff("s", f.DateCreated, Now)', body)
        self.assertIn("If age <= 30 Then", body)
        self.assertIn("If fso.FolderExists(lockDir) Then", body)
        self.assertIn('JsonNumberField(txt, "pid")', body)
        self.assertIn("If SupervisorAlive(ownerPid) Then", body)
        self.assertIn("AnyOtherSupervisorAlive()", body)
        self.assertLess(body.index("If SupervisorAlive(ownerPid) Then"), body.index("fso.DeleteFolder guard, True"))
        alive_branch = body[body.index("If SupervisorAlive(ownerPid) Then"):body.index("ElseIf AnyOtherSupervisorAlive() Then")]
        self.assertIn("Exit Function", alive_branch)
        self.assertIn("refusing to delete guard", alive_branch)

    def test_missing_or_empty_owner_recovers_without_another_live_supervisor(self) -> None:
        inner = _function_body(self.source, "AcquireSupervisorLockInner")
        self.assertNotIn("Unknown ownership is never evidence of death", inner)
        self.assertIn("If ownerPid > 0 Then", inner)
        self.assertIn("ElseIf AnyOtherSupervisorAlive() Then", inner)
        self.assertIn("fso.DeleteFolder lockDir, True", inner)
        helper = _function_body(self.source, "AnyOtherSupervisorAlive")
        self.assertIn("Win32_Process", helper)
        self.assertIn("AnyOtherSupervisorAlive = True", helper)
        self.assertIn("run-agent-task.vbs", helper)

    def test_release_only_removes_lock_owned_by_this_supervisor(self) -> None:
        body = _sub_body(self.source, "ReleaseSupervisorLock")
        self.assertIn('JsonNumberField(ReadAllText(lockOwner), "pid") = supervisorPid', body)
        self.assertIn("fso.DeleteFolder lockDir, True", body)


if __name__ == "__main__":
    unittest.main()

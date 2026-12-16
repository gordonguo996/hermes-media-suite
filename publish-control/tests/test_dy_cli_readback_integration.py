"""Integration contract: dy_cli is wired only into the works-list readback entry."""

from __future__ import annotations

import contextlib
import datetime as _dt
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
for _path in (ROOT, ROOT / "feishu_publish_bot", ROOT / "dy_cli_client", ROOT / "scripts", TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import dy_cli_provider as dy  # noqa: E402
from test_dy_cli_provider import (  # noqa: E402
    A_CUSTOMER,
    A_DEVICE,
    DEFAULT_AUTH_STATUS,
    FakeCliRouter,
    FakeTransport,
    video_list_payload,
)


def _load_bot():
    spec = importlib.util.spec_from_file_location(
        "bot_dy_cli_readback_1233", ROOT / "feishu_publish_bot" / "bot.py"
    )
    module = importlib.util.module_from_spec(spec)
    with mock.patch("sys.stderr", io.StringIO()):
        spec.loader.exec_module(module)
    return module


class DyCliReadbackIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bot = _load_bot()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dy_cli_bot_")
        self.addCleanup(self._tmp.cleanup)
        self.now = _dt.datetime.now().replace(microsecond=0)
        self.timestamp = self.now.strftime("%Y-%m-%d %H:%M:%S")
        self.since_ts = self.now.timestamp() - 5
        self.cli_calls = []
        self.client_calls = []
        self._patch = mock.patch.object(
            self.bot, "run_cli", side_effect=self._fake_run_cli
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self._on_client_patch = mock.patch.object(
            self.bot, "run_on_client", side_effect=self._fake_run_on_client
        )
        self._on_client_patch.start()
        self.addCleanup(self._on_client_patch.stop)
        self._provider_patch = mock.patch.object(self.bot, "_DY_CLI_PROVIDER", None)
        self._provider_patch.start()
        self.addCleanup(self._provider_patch.stop)

    def _fake_run_cli(self, args, timeout=115, customer_id=None):
        self.cli_calls.append({"args": list(args), "timeout": timeout, "customer_id": customer_id})
        return {"stdout": "{}", "stderr": "", "exit_code": 0}

    def _fake_run_on_client(self, code, timeout=45):
        self.client_calls.append({"code": code, "timeout": timeout})
        records = [["expected title", self.timestamp]]
        return json.dumps(records, ensure_ascii=False)

    def _provider(self, *, transport=None, mode=None, shadow_wait=0.05, budget=15.0):
        provider = dy.DyCliProvider(
            transport=transport or FakeTransport(FakeCliRouter(), online=True),
            mode=mode,
            shadow_wait_timeout_s=shadow_wait,
            primary_budget_s=budget,
        )
        self.addCleanup(provider.shutdown, wait=True)
        return provider

    def test_missing_identity_skips_provider_and_uses_legacy(self) -> None:
        with mock.patch.object(
            self.bot,
            "_get_dy_cli_provider",
            side_effect=AssertionError("provider must not be constructed without explicit identity"),
        ):
            ok, info = self.bot.verify_published("expected title", self.since_ts)
        self.assertTrue(ok)
        self.assertEqual(info, self.timestamp)
        self.assertEqual(len(self.client_calls), 1)
        self.assertEqual(self.cli_calls[0]["customer_id"], None)

    def test_legacy_readback_matches_1232_with_explicit_identity(self) -> None:
        with mock.patch.object(self.bot, "_get_dy_cli_provider", return_value=None):
            ok, info = self.bot.verify_published(
                "expected title",
                self.since_ts,
                timeout=321,
                customer_id=A_CUSTOMER,
                device_id=A_DEVICE,
            )
        self.assertTrue(ok)
        self.assertEqual(info, self.timestamp)
        self.assertEqual(
            self.cli_calls,
            [{
                "args": ["collect-all", "--skip-xingtu"],
                "timeout": 321,
                "customer_id": None,
            }],
        )
        expected_root = (self.bot.WORKER_ROOT + r"\out\douyin").replace("\\", "\\\\")
        self.assertIn(expected_root, self.client_calls[0]["code"])
        customer_root = (
            self.bot.customer_data_root(A_CUSTOMER) + r"\out\douyin"
        ).replace("\\", "\\\\")
        self.assertNotIn(customer_root, self.client_calls[0]["code"])

    def test_machine_a_shadow_keeps_legacy_decision_and_observes_cli(self) -> None:
        router = FakeCliRouter(
            responses=[DEFAULT_AUTH_STATUS, video_list_payload(title="different title")]
        )
        transport = FakeTransport(router, online=True)
        provider = self._provider(transport=transport, shadow_wait=2.0)
        with mock.patch.object(self.bot, "_DY_CLI_PROVIDER", provider):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ok, info = self.bot.verify_published(
                    "expected title",
                    self.since_ts,
                    customer_id=A_CUSTOMER,
                    device_id=A_DEVICE,
                )
        self.assertTrue(ok)
        self.assertEqual(info, self.timestamp)
        self.assertEqual(len(self.client_calls), 1)
        self.assertEqual(
            self.cli_calls[0],
            {
                "args": ["collect-all", "--skip-xingtu"],
                "timeout": 420,
                "customer_id": None,
            },
        )
        self.assertTrue(provider.wait_for_background_tasks(2.0))
        self.assertTrue(transport.exec_calls)
        self.assertIn("mode=shadow", out.getvalue())
        self.assertGreaterEqual(provider.metrics_snapshot().get("readback_shadow", 0), 1)

    def test_non_whitelisted_customer_is_off_and_never_touches_cli(self) -> None:
        transport = FakeTransport(FakeCliRouter(), online=True)
        provider = self._provider(transport=transport)
        with mock.patch.object(self.bot, "_DY_CLI_PROVIDER", provider):
            ok, info = self.bot.verify_published(
                "expected title",
                self.since_ts,
                customer_id="c_other_customer",
                device_id=A_DEVICE,
            )
        self.assertTrue(ok)
        self.assertEqual(info, self.timestamp)
        self.assertEqual(transport.online_calls, [])
        self.assertEqual(transport.exec_calls, [])
        self.assertEqual(transport.read_calls, [])

    def test_provider_exception_falls_back_to_legacy(self) -> None:
        class BrokenProvider:
            def readback(self, _record):
                raise RuntimeError("provider exploded")

        with mock.patch.object(self.bot, "_DY_CLI_PROVIDER", BrokenProvider()):
            ok, info = self.bot.verify_published(
                "expected title",
                self.since_ts,
                customer_id=A_CUSTOMER,
                device_id=A_DEVICE,
            )
        self.assertTrue(ok)
        self.assertEqual(info, self.timestamp)
        self.assertEqual(len(self.client_calls), 1)

    def test_provider_malformed_result_falls_back_to_legacy(self) -> None:
        class MalformedProvider:
            def readback(self, _record):
                return None

        with mock.patch.object(self.bot, "_DY_CLI_PROVIDER", MalformedProvider()):
            ok, info = self.bot.verify_published(
                "expected title",
                self.since_ts,
                customer_id=A_CUSTOMER,
                device_id=A_DEVICE,
            )
        self.assertTrue(ok)
        self.assertEqual(info, self.timestamp)
        self.assertEqual(len(self.client_calls), 1)

    def test_provider_legacy_required_result_falls_back_to_legacy(self) -> None:
        class LegacyRequiredProvider:
            def readback(self, _record):
                return {
                    "matched": False,
                    "via": "legacy_required",
                    "needs_legacy_confirmation": True,
                    "reason": "legacy_result_unavailable",
                }

        with mock.patch.object(self.bot, "_DY_CLI_PROVIDER", LegacyRequiredProvider()):
            ok, info = self.bot.verify_published(
                "expected title",
                self.since_ts,
                customer_id=A_CUSTOMER,
                device_id=A_DEVICE,
            )
        self.assertTrue(ok)
        self.assertEqual(info, self.timestamp)
        self.assertEqual(len(self.client_calls), 1)

    def test_primary_auth_required_falls_back_to_legacy(self) -> None:
        auth_required = {
            "ok": False,
            "error": {"code": "AUTH_REQUIRED", "message": "login required"},
            "log_id": "LOG-AUTH-REQ",
        }
        router = FakeCliRouter(responses=[auth_required])
        transport = FakeTransport(router, online=True)
        provider = self._provider(transport=transport, mode="primary")
        with mock.patch.object(self.bot, "_DY_CLI_PROVIDER", provider):
            ok, info = self.bot.verify_published(
                "expected title",
                self.since_ts,
                customer_id=A_CUSTOMER,
                device_id=A_DEVICE,
            )
        self.assertTrue(ok)
        self.assertEqual(info, self.timestamp)
        self.assertEqual(len(self.client_calls), 1)

    def test_primary_failure_degrades_to_legacy(self) -> None:
        transport = FakeTransport(FakeCliRouter(), online=False)
        provider = self._provider(transport=transport, mode="primary")
        with mock.patch.object(self.bot, "_DY_CLI_PROVIDER", provider):
            ok, info = self.bot.verify_published(
                "expected title",
                self.since_ts,
                customer_id=A_CUSTOMER,
                device_id=A_DEVICE,
            )
        self.assertTrue(ok)
        self.assertEqual(info, self.timestamp)
        self.assertEqual(len(self.client_calls), 1)

    def test_identity_lookup_never_defaults_to_machine_a(self) -> None:
        with mock.patch.object(self.bot, "CONTROL_URL", "http://control.test"), mock.patch.object(
            self.bot,
            "lookup_customer",
            return_value={"customer_id": "c_other", "active_device_id": "d_other"},
        ):
            self.assertEqual(
                self.bot._readback_identity_for_chat("chat-1"),
                ("c_other", "d_other"),
            )
        with mock.patch.object(self.bot, "CONTROL_URL", ""):
            self.assertEqual(self.bot._readback_identity_for_chat("chat-1"), (None, None))


if __name__ == "__main__":
    unittest.main()

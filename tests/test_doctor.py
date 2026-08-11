from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import doctor
from config import ConfigError, DialpadSettings, TaskSettings


def make_task_settings() -> TaskSettings:
    return TaskSettings(
        groq_api_key="groq-secret",
        google_oauth_token_file=Path("unused-authorized-user.json"),
        google_sheet_id="sheet-id",
        timezone=ZoneInfo("America/Toronto"),
        groq_model="expected-model",
        default_assignee="Casey",
    )


def make_dialpad_settings() -> DialpadSettings:
    return DialpadSettings(
        api_key="dialpad-secret",
        webhook_secret="w" * 32,
        bot_number="+14165550100",
        target_id=123,
        allowed_phone_numbers=frozenset({"+14165550101"}),
        admin_phone_numbers=frozenset({"+14165550101"}),
        state_file=Path("state/dialpad.sqlite3"),
        contact_names={"+14165550101": "Example"},
    )


class DoctorConfigurationChecksTest(unittest.IsolatedAsyncioTestCase):
    async def test_task_configuration_error_lists_only_affected_fields(self) -> None:
        def bad_task_loader() -> TaskSettings:
            raise ConfigError(
                "Invalid configuration:\n"
                "- GOOGLE_SHEET_ID is required\n"
                "- GROQ_API_KEY contained do-not-print-this"
            )

        result, settings = doctor.check_task_configuration(bad_task_loader)

        self.assertIsNone(settings)
        self.assertEqual(
            result.detail,
            "invalid settings: GROQ_API_KEY, GOOGLE_SHEET_ID",
        )
        self.assertNotIn("do-not-print-this", result.render())

    async def test_dialpad_configuration_error_lists_only_affected_fields(self) -> None:
        def bad_dialpad_loader() -> DialpadSettings:
            raise ConfigError(
                "Invalid configuration:\n"
                "- DIALPAD_API_KEY is required\n"
                "- DIALPAD_WEBHOOK_SECRET contained do-not-print-this"
            )

        result, settings = doctor.check_dialpad_configuration(bad_dialpad_loader)

        self.assertIsNone(settings)
        self.assertEqual(
            result.detail,
            "invalid settings: DIALPAD_API_KEY, DIALPAD_WEBHOOK_SECRET",
        )
        self.assertNotIn("do-not-print-this", result.render())

    async def test_invalid_task_configuration_stops_external_checks(self) -> None:
        secret = "must-not-appear"

        def bad_task_loader() -> TaskSettings:
            raise ValueError(f"invalid token: {secret}")

        groq_factory = Mock()
        inspector = Mock()

        results = await doctor.run_diagnostics(
            task_loader=bad_task_loader,
            dialpad_loader=make_dialpad_settings,
            groq_factory=groq_factory,
            worksheet_inspector=inspector,
        )

        self.assertEqual(len(results), 2)
        self.assertFalse(results[0].passed)
        self.assertTrue(results[1].passed)
        self.assertNotIn(secret, results[0].render())
        groq_factory.assert_not_called()
        inspector.assert_not_called()

    async def test_invalid_dialpad_configuration_stops_external_checks(self) -> None:
        def bad_dialpad_loader() -> DialpadSettings:
            raise ConfigError("Invalid configuration:\n- DIALPAD_TARGET_ID is required")

        groq_factory = Mock()
        inspector = Mock()

        results = await doctor.run_diagnostics(
            task_loader=make_task_settings,
            dialpad_loader=bad_dialpad_loader,
            groq_factory=groq_factory,
            worksheet_inspector=inspector,
        )

        self.assertEqual(len(results), 2)
        self.assertTrue(results[0].passed)
        self.assertFalse(results[1].passed)
        groq_factory.assert_not_called()
        inspector.assert_not_called()

    async def test_valid_configuration_runs_only_read_only_integrations(self) -> None:
        client = Mock()
        client.models.list.return_value = SimpleNamespace(
            data=[SimpleNamespace(id="expected-model")]
        )
        groq_factory = Mock(return_value=client)
        inspector = Mock(return_value="ready")

        results = await doctor.run_diagnostics(
            task_loader=make_task_settings,
            dialpad_loader=make_dialpad_settings,
            groq_factory=groq_factory,
            worksheet_inspector=inspector,
        )

        self.assertEqual(
            [result.name for result in results],
            ["Task configuration", "Dialpad configuration", "Groq", "Sheets"],
        )
        self.assertTrue(all(result.passed for result in results))
        inspector.assert_called_once_with(make_task_settings())


class DoctorServiceChecksTest(unittest.TestCase):
    def test_groq_passes_only_when_configured_model_is_listed(self) -> None:
        client = Mock()
        client.models.list.return_value = SimpleNamespace(
            data=[
                SimpleNamespace(id="other-model"),
                SimpleNamespace(id="expected-model"),
            ]
        )
        factory = Mock(return_value=client)

        result = doctor.check_groq(make_task_settings(), factory)

        self.assertTrue(result.passed)
        factory.assert_called_once_with(
            api_key="groq-secret",
            timeout=15.0,
            max_retries=1,
        )
        client.models.list.assert_called_once_with()
        client.close.assert_called_once_with()

    def test_groq_fails_when_configured_model_is_missing(self) -> None:
        client = Mock()
        client.models.list.return_value = SimpleNamespace(data=[SimpleNamespace(id="other-model")])

        result = doctor.check_groq(make_task_settings(), Mock(return_value=client))

        self.assertFalse(result.passed)
        self.assertEqual(result.detail, "configured model is unavailable")

    def test_groq_error_is_sanitized(self) -> None:
        secret = "groq-secret"
        client = Mock()
        client.models.list.side_effect = RuntimeError(f"bad {secret}")

        result = doctor.check_groq(make_task_settings(), Mock(return_value=client))

        self.assertFalse(result.passed)
        self.assertIn("RuntimeError", result.detail)
        self.assertNotIn(secret, result.detail)

    def test_sheets_accepts_ready_empty_and_legacy_without_writing(self) -> None:
        ready_inspector = Mock(return_value="ready")
        empty_inspector = Mock(return_value="empty")
        legacy_inspector = Mock(return_value="legacy")

        ready = doctor.check_sheets(make_task_settings(), ready_inspector)
        empty = doctor.check_sheets(make_task_settings(), empty_inspector)
        legacy = doctor.check_sheets(make_task_settings(), legacy_inspector)

        self.assertTrue(ready.passed)
        self.assertTrue(empty.passed)
        self.assertTrue(legacy.passed)
        ready_inspector.assert_called_once_with(make_task_settings())
        empty_inspector.assert_called_once_with(make_task_settings())
        legacy_inspector.assert_called_once_with(make_task_settings())

    def test_sheets_mismatch_fails(self) -> None:
        inspector = Mock(side_effect=doctor.sheets.WorksheetSchemaError("unexpected secret"))

        result = doctor.check_sheets(make_task_settings(), inspector)

        self.assertFalse(result.passed)
        self.assertEqual(result.detail, "header schema mismatch")
        self.assertNotIn("unexpected secret", result.detail)

    def test_sheets_unknown_state_fails(self) -> None:
        result = doctor.check_sheets(make_task_settings(), Mock(return_value="surprise"))

        self.assertFalse(result.passed)
        self.assertEqual(result.detail, "inspection returned an unknown state")

    def test_main_exit_code_and_output(self) -> None:
        async def passing_runner() -> list[doctor.CheckResult]:
            return [doctor.CheckResult("Configuration", True, "settings are valid")]

        output = io.StringIO()
        with redirect_stdout(output):
            exit_code = doctor.main(passing_runner)

        self.assertEqual(exit_code, 0)
        self.assertEqual(output.getvalue(), "PASS Configuration: settings are valid\n")

    def test_main_returns_nonzero_for_any_failed_check(self) -> None:
        async def failing_runner() -> list[doctor.CheckResult]:
            return [doctor.CheckResult("Sheets", False, "header schema mismatch")]

        with redirect_stdout(io.StringIO()):
            exit_code = doctor.main(failing_runner)

        self.assertEqual(exit_code, 1)

    def test_main_returns_nonzero_when_runner_returns_no_checks(self) -> None:
        async def empty_runner() -> list[doctor.CheckResult]:
            return []

        with redirect_stdout(io.StringIO()):
            exit_code = doctor.main(empty_runner)

        self.assertEqual(exit_code, 1)


if __name__ == "__main__":
    unittest.main()

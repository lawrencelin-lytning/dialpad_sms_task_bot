from pathlib import Path

import pytest

import config


def valid_task_env(token_file: Path) -> dict[str, str]:
    return {
        "GROQ_API_KEY": "groq-key",
        "GOOGLE_OAUTH_TOKEN_FILE": str(token_file),
        "GOOGLE_SHEET_ID": "spreadsheet-id",
        "TIMEZONE": "America/Toronto",
        "GROQ_MODEL": "test-model",
        "DEFAULT_ASSIGNEE": "Casey",
    }


def test_load_task_settings_returns_validated_values(tmp_path):
    token_file = tmp_path / "authorized-user.json"
    token_file.write_text("{}", encoding="utf-8")

    settings = config.load_task_settings(valid_task_env(token_file))

    assert settings.groq_api_key == "groq-key"
    assert settings.google_oauth_token_file == token_file.resolve()
    assert settings.google_sheet_id == "spreadsheet-id"
    assert settings.timezone.key == "America/Toronto"
    assert settings.groq_model == "test-model"
    assert settings.default_assignee == "Casey"


def test_load_task_settings_reports_all_missing_values_at_once():
    with pytest.raises(config.ConfigError) as exc_info:
        config.load_task_settings({}, require_oauth_token=False)

    message = str(exc_info.value)
    assert message.startswith("Invalid configuration:")
    for name in (
        "GROQ_API_KEY",
        "GOOGLE_OAUTH_TOKEN_FILE",
        "GOOGLE_SHEET_ID",
        "TIMEZONE",
    ):
        assert f"- {name} is required" in message


def test_relative_oauth_token_path_is_resolved_from_project_root():
    token_path = Path("credentials") / "authorized-user.json"
    env = valid_task_env(token_path)

    settings = config.load_task_settings(env, require_oauth_token=False)

    assert settings.google_oauth_token_file == (config.PROJECT_ROOT / token_path).resolve()


def test_invalid_timezone_and_missing_oauth_token_are_aggregated(tmp_path):
    missing_token = tmp_path / "missing-authorized-user.json"
    env = valid_task_env(missing_token)
    env["TIMEZONE"] = "Mars/Olympus_Mons"

    with pytest.raises(config.ConfigError) as exc_info:
        config.load_task_settings(env)

    message = str(exc_info.value)
    assert "GOOGLE_OAUTH_TOKEN_FILE must point to an existing authorized-user file" in message
    assert str(missing_token.resolve()) in message
    assert "TIMEZONE must be a valid IANA timezone" in message


def test_blank_model_falls_back_to_default(tmp_path):
    token_file = tmp_path / "authorized-user.json"
    token_file.write_text("{}", encoding="utf-8")
    env = valid_task_env(token_file)
    env["GROQ_MODEL"] = "   "

    settings = config.load_task_settings(env)

    assert settings.groq_model == config.DEFAULT_GROQ_MODEL


def test_load_task_settings_uses_default_model(tmp_path):
    token_file = tmp_path / "authorized-user.json"
    token_file.write_text("{}", encoding="utf-8")

    settings = config.load_task_settings(
        {
            "GROQ_API_KEY": "groq-key",
            "GOOGLE_OAUTH_TOKEN_FILE": str(token_file),
            "GOOGLE_SHEET_ID": "spreadsheet-id",
            "TIMEZONE": "America/Toronto",
        }
    )

    assert settings == config.TaskSettings(
        groq_api_key="groq-key",
        google_oauth_token_file=token_file.resolve(),
        google_sheet_id="spreadsheet-id",
        timezone=config.ZoneInfo("America/Toronto"),
        groq_model=config.DEFAULT_GROQ_MODEL,
        default_assignee=config.DEFAULT_ASSIGNEE,
    )


def test_load_task_settings_rejects_invalid_default_assignee(tmp_path):
    token_file = tmp_path / "authorized-user.json"
    token_file.write_text("{}", encoding="utf-8")
    env = valid_task_env(token_file)
    env["DEFAULT_ASSIGNEE"] = "x" * 81

    with pytest.raises(config.ConfigError, match="DEFAULT_ASSIGNEE"):
        config.load_task_settings(env)


def test_google_oauth_paths_can_be_loaded_before_the_rest_of_app_config(tmp_path):
    client_file = tmp_path / "oauth-client.json"
    client_file.write_text("{}", encoding="utf-8")
    token_file = tmp_path / "authorized-user.json"

    paths = config.load_google_oauth_paths(
        {
            "GOOGLE_OAUTH_CLIENT_FILE": str(client_file),
            "GOOGLE_OAUTH_TOKEN_FILE": str(token_file),
        }
    )

    assert paths.client_file == client_file.resolve()
    assert paths.token_file == token_file.resolve()


def test_google_oauth_paths_can_require_an_existing_token(tmp_path):
    client_file = tmp_path / "oauth-client.json"
    client_file.write_text("{}", encoding="utf-8")

    with pytest.raises(config.ConfigError, match="GOOGLE_OAUTH_TOKEN_FILE"):
        config.load_google_oauth_paths(
            {
                "GOOGLE_OAUTH_CLIENT_FILE": str(client_file),
                "GOOGLE_OAUTH_TOKEN_FILE": str(tmp_path / "missing-token.json"),
            },
            require_token=True,
        )


def valid_dialpad_env(tmp_path: Path) -> dict[str, str]:
    return {
        "DIALPAD_API_KEY": "dialpad-api-key",
        "DIALPAD_WEBHOOK_SECRET": "w" * 32,
        "DIALPAD_BOT_NUMBER": "+14165550100",
        "DIALPAD_TARGET_ID": "123456789",
        "ALLOWED_PHONE_NUMBERS": "+14165550101,+14165550102",
        "DIALPAD_ADMIN_PHONE_NUMBERS": "+14165550101",
        "DIALPAD_CONTACTS": "+14165550101:Alex,+14165550102:Casey",
        "DIALPAD_STATE_FILE": str(tmp_path / "dialpad.sqlite3"),
        "DIALPAD_API_BASE_URL": "https://sandbox.dialpad.com/api/v2/",
    }


def test_load_dialpad_settings_returns_fail_closed_values(tmp_path):
    settings = config.load_dialpad_settings(valid_dialpad_env(tmp_path))

    assert settings.api_key == "dialpad-api-key"
    assert settings.webhook_secret == "w" * 32
    assert settings.bot_number == "+14165550100"
    assert settings.target_id == 123456789
    assert settings.allowed_phone_numbers == frozenset({"+14165550101", "+14165550102"})
    assert settings.admin_phone_numbers == frozenset({"+14165550101"})
    assert settings.contact_names == {
        "+14165550101": "Alex",
        "+14165550102": "Casey",
    }
    assert settings.contact_name("+14165550101") == "Alex"
    assert settings.contact_name("+14165550999") == "Unknown"
    assert settings.state_file == (tmp_path / "dialpad.sqlite3").resolve()
    assert settings.api_base_url == "https://sandbox.dialpad.com/api/v2"


def test_load_dialpad_settings_reports_all_missing_values():
    with pytest.raises(config.ConfigError) as exc_info:
        config.load_dialpad_settings({})

    message = str(exc_info.value)
    for name in (
        "DIALPAD_API_KEY",
        "DIALPAD_WEBHOOK_SECRET",
        "DIALPAD_BOT_NUMBER",
        "DIALPAD_TARGET_ID",
        "ALLOWED_PHONE_NUMBERS",
        "DIALPAD_ADMIN_PHONE_NUMBERS",
    ):
        assert f"- {name} is required" in message


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("DIALPAD_WEBHOOK_SECRET", "short", "at least 32"),
        ("DIALPAD_BOT_NUMBER", "4165550100", "E.164"),
        ("DIALPAD_TARGET_ID", "0", "positive integer"),
        ("ALLOWED_PHONE_NUMBERS", "+14165550101,not-a-number", "E.164"),
        ("DIALPAD_ADMIN_PHONE_NUMBERS", "+14165550999", "also be allowlisted"),
        ("DIALPAD_ADMIN_PHONE_NUMBERS", "not-a-number", "E.164"),
        ("DIALPAD_CONTACTS", "+14165550101", "formatted as"),
        ("DIALPAD_CONTACTS", "+14165550101:Alex", "name every allowlisted"),
        ("DIALPAD_API_BASE_URL", "http://dialpad.test/api/v2", "HTTPS"),
    ],
)
def test_load_dialpad_settings_rejects_insecure_values(tmp_path, field, value, expected):
    env = valid_dialpad_env(tmp_path)
    env[field] = value

    with pytest.raises(config.ConfigError, match=expected):
        config.load_dialpad_settings(env)

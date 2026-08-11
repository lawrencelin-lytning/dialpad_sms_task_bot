import pytest

import admin_commands


@pytest.mark.parametrize(
    ("text", "phone_number", "display_name"),
    [
        ("add +14165550123 to whitelist", "+14165550123", "Unknown"),
        ("Add +1 (416) 555-0123 to the whitelist as Jane Smith.", "+14165550123", "Jane Smith"),
        ("whitelist add +14165550123 as Jane", "+14165550123", "Jane"),
    ],
)
def test_parse_add_sender_commands(text, phone_number, display_name):
    assert admin_commands.parse_admin_command(text) == admin_commands.AddAuthorizedSenderCommand(
        phone_number,
        display_name,
    )


@pytest.mark.parametrize(
    "text",
    [
        "File the report by Friday",
        "Review the customer whitelist policy",
        "Add a task to review the whitelist policy",
    ],
)
def test_ordinary_task_messages_are_not_commands(text):
    assert admin_commands.parse_admin_command(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "add 4165550123 to whitelist",
        "add +123 to whitelist",
        "whitelist add not-a-number",
        f"add +14165550123 to whitelist as {'x' * 81}",
        "add +14165550123 to whitelist as \t",
    ],
)
def test_invalid_command_intent_is_rejected(text):
    with pytest.raises(admin_commands.InvalidAdminCommandError):
        admin_commands.parse_admin_command(text)

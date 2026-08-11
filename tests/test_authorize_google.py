from unittest.mock import Mock, patch

import pytest

import authorize_google
from config import GoogleOAuthPaths


def test_authorize_runs_local_flow_without_launching_an_external_browser(tmp_path):
    paths = GoogleOAuthPaths(
        client_file=tmp_path / "oauth-client.json",
        token_file=tmp_path / "authorized-user.json",
    )
    credentials = Mock()
    flow = Mock()
    flow.run_local_server.return_value = credentials
    flow_factory = Mock(return_value=flow)

    with patch.object(authorize_google.sheets, "save_authorized_user_credentials") as save:
        result = authorize_google.authorize(paths, flow_factory)

    assert result == paths.token_file
    flow_factory.assert_called_once_with(
        str(paths.client_file),
        scopes=authorize_google.sheets.SCOPES,
    )
    flow.run_local_server.assert_called_once_with(
        host="localhost",
        port=0,
        open_browser=False,
        timeout_seconds=300,
        access_type="offline",
        prompt="consent",
        authorization_prompt_message=(
            "Open this URL in the signed-in browser to authorize Google Sheets access:\n{url}"
        ),
        success_message="Google Sheets authorization completed. You can close this tab.",
    )
    save.assert_called_once_with(credentials, paths.token_file)


def test_main_sanitizes_authorization_errors():
    with patch.object(
        authorize_google,
        "load_google_oauth_paths",
        side_effect=RuntimeError("secret detail"),
    ):
        assert authorize_google.main() == 1


def test_authorize_rejects_success_without_refresh_token(tmp_path):
    paths = GoogleOAuthPaths(
        client_file=tmp_path / "oauth-client.json",
        token_file=tmp_path / "authorized-user.json",
    )
    credentials = Mock(refresh_token=None)
    flow = Mock()
    flow.run_local_server.return_value = credentials

    with (
        patch.object(authorize_google.sheets, "save_authorized_user_credentials") as save,
        pytest.raises(authorize_google.sheets.GoogleAuthorizationError),
    ):
        authorize_google.authorize(paths, Mock(return_value=flow))

    save.assert_not_called()

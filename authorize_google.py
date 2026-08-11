"""One-time local Google Sheets OAuth authorization."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow  # type: ignore[import-untyped]

import sheets
from config import ConfigError, GoogleOAuthPaths, load_google_oauth_paths

FlowFactory = Callable[..., Any]


def authorize(
    paths: GoogleOAuthPaths,
    flow_factory: FlowFactory | None = None,
) -> Path:
    """Run the browser consent flow and securely store the resulting refresh token."""

    if flow_factory is None:
        flow_factory = InstalledAppFlow.from_client_secrets_file

    flow = flow_factory(str(paths.client_file), scopes=sheets.SCOPES)
    credentials: Credentials = flow.run_local_server(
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
    if not credentials.refresh_token:
        raise sheets.GoogleAuthorizationError(
            "Google did not return a refresh token; revoke access and authorize again"
        )
    sheets.save_authorized_user_credentials(credentials, paths.token_file)
    return paths.token_file


def main() -> int:
    try:
        paths = load_google_oauth_paths()
        token_file = authorize(paths)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Google authorization failed ({type(exc).__name__})", file=sys.stderr)
        return 1

    print(f"Google authorization saved to {token_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

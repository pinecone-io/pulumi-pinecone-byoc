"""The Pinecone CLI's login, read at the moment a call needs it."""

import json
import subprocess

CLI = "pc"
LOGIN_COMMAND = f"{CLI} login"
TARGET_COMMAND = f"{CLI} target"
INSTALL_COMMAND = "curl -fsSL https://pinecone.io/install.sh | sh"


class PineconeLoginRequired(Exception):
    pass


def _status() -> dict:
    """What the CLI says of its login. It holds a credential: nothing of it is logged or
    put in an error."""
    try:
        status = subprocess.run(
            [CLI, "auth", "status", "--json"], capture_output=True, text=True, timeout=60
        )
        parsed = json.loads(status.stdout)
    except FileNotFoundError:
        raise PineconeLoginRequired(
            f"the Pinecone CLI ({CLI}) is not installed. Install it with "
            f"`{INSTALL_COMMAND}`, then run '{LOGIN_COMMAND}'."
        ) from None
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def access_token() -> str:
    """The signed-in user's access token, which the CLI refreshes before printing."""
    token = _status().get("token")
    token = token.get("access_token") if isinstance(token, dict) else None
    if not token:
        raise PineconeLoginRequired(
            f"the Pinecone CLI holds no login for this run. Run '{LOGIN_COMMAND}' again."
        )
    return token


def signed_in_organization_id() -> str | None:
    """The organization the access token acts for, or None when the CLI does not say."""
    organization = _status().get("token_organization_id")
    return organization if isinstance(organization, str) and organization else None

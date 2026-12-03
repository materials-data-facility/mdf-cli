"""Globus authentication for MDF CLI.

This module provides authentication utilities for connecting to MDF Connect
and related Globus services. It supports both token-based authentication
(for automation) and interactive OAuth2 login (for human users).
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import sys
from pathlib import Path
from typing import Iterator, Optional
import webbrowser

from globus_sdk import (
    AccessTokenAuthorizer,
    GlobusAppConfig,
    NativeAppAuthClient,
    RefreshTokenAuthorizer,
    UserApp,
)
from globus_sdk.tokenstorage import JSONTokenStorage

from mdf.core import config as core_config
from mdf.core.exceptions import AuthRequired

# =============================================================================
# MDF CLI Globus app credentials
# =============================================================================

# Native app client ID (registered at developers.globus.org)
MDF_AGENT_CLIENT_ID = "074cebcc-19ad-4332-bbf2-78402291b659"
REDIRECT_URI = "https://auth.globus.org/v2/web/auth-code"
APP_NAME = "MDF_Agent"

# Default token storage location
DEFAULT_TOKEN_PATH = Path("~/.config/mdf/tokens.json").expanduser()

# =============================================================================
# MDF Connect Scopes
# =============================================================================

# Production MDF Connect
MDF_CONNECT_SCOPE = "https://auth.globus.org/scopes/4d5f8e8b-a61d-40d8-bb58-5a3f5d1d200a/connect"
MDF_CONNECT_RESOURCE_SERVER = "4d5f8e8b-a61d-40d8-bb58-5a3f5d1d200a"

# Development MDF Connect
MDF_CONNECT_DEV_SCOPE = "https://auth.globus.org/scopes/0e0a9538-ce45-43c1-998a-d3a7031a83f0/connect"
MDF_CONNECT_DEV_RESOURCE_SERVER = "0e0a9538-ce45-43c1-998a-d3a7031a83f0"

# =============================================================================
# Related Service Scopes (for clone, transfer, search)
# =============================================================================

TRANSFER_SCOPE = "urn:globus:auth:scope:transfer.api.globus.org:all"
SEARCH_SCOPE = "urn:globus:auth:scope:search.api.globus.org:search"
SEARCH_INGEST_SCOPE = "urn:globus:auth:scope:search.api.globus.org:all"
# NCSA MDF collection — the HTTPS endpoint requires a scope tied to the
# collection UUID, not the hostname.
NCSA_MDF_COLLECTION_UUID = "82f1b5c6-6e9b-11e5-ba47-22000b92c6ec"
DATA_MDF_SCOPE = f"https://auth.globus.org/scopes/{NCSA_MDF_COLLECTION_UUID}/https"
GROUPS_SCOPE = "urn:globus:auth:scope:groups.api.globus.org:view_my_groups_and_memberships"

# Scope sets for different operations
PUBLISH_SCOPES = [MDF_CONNECT_SCOPE]
PUBLISH_DEV_SCOPES = [MDF_CONNECT_DEV_SCOPE]
CLONE_SCOPES = [DATA_MDF_SCOPE, TRANSFER_SCOPE]
TRANSFER_SCOPES = [TRANSFER_SCOPE, DATA_MDF_SCOPE]


def get_scopes_for_service(service_instance: Optional[str] = None) -> tuple[str, str]:
    """Get the appropriate scope and resource server for a service instance.

    Args:
        service_instance: Either "prod" or "dev"

    Returns:
        Tuple of (scope, resource_server_id)
    """
    resolved_service = core_config.resolve_service(service_instance).strip().lower()
    if resolved_service in ("dev", "development"):
        return MDF_CONNECT_DEV_SCOPE, MDF_CONNECT_DEV_RESOURCE_SERVER
    # staging uses prod auth (same Globus introspection)
    return MDF_CONNECT_SCOPE, MDF_CONNECT_RESOURCE_SERVER


def _scope_to_resource_server(scope: str) -> str:
    """Extract resource server ID from a scope string."""
    if "/scopes/" in scope:
        return scope.split("/scopes/")[1].split("/")[0]
    elif ":" in scope:
        parts = scope.split(":")
        return parts[4] if len(parts) > 4 else scope
    return scope


def _build_scope_requirements(scopes: list[str]) -> dict[str, list[str]]:
    """Build scope requirements mapping resource servers to lists of scopes."""
    scope_reqs: dict[str, list[str]] = {}
    for scope in scopes:
        resource_server = _scope_to_resource_server(scope)
        if resource_server not in scope_reqs:
            scope_reqs[resource_server] = []
        scope_reqs[resource_server].append(scope)
    return scope_reqs


#: Env values that count as "true" for MDF_NO_BROWSER.
_TRUTHY = {"1", "true", "yes", "on", "y"}


def should_open_browser(no_browser: bool = False) -> bool:
    """Decide whether to auto-open a browser for the OAuth2 code-paste flow.

    Auto-opening is only ever an optimization — the code-paste flow is the real
    login path. On a headless box ``webbrowser.open`` happily launches a
    blocking text browser (lynx/w3m) that takes over the terminal, so the user
    never gets to see or copy the URL. Opt in only when all of:

    * the caller did not pass ``--no-browser``;
    * ``MDF_NO_BROWSER`` is not set to a truthy value;
    * stdout is a TTY (not a pipe, CI log, or captured subprocess);
    * the platform has a real GUI: macOS/Windows, or ``DISPLAY`` /
      ``WAYLAND_DISPLAY`` is set on Linux/BSD.
    """
    if no_browser:
        return False
    if not sys.stdout.isatty():
        return False
    if (os.environ.get("MDF_NO_BROWSER") or "").strip().lower() in _TRUTHY:
        return False
    if sys.platform in ("darwin", "win32", "cygwin"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


#: Whether a login may prompt when the caller passes ``interactive=None``.
#: Library default is True (the SDK has always prompted, and foundry relies on
#: it); the CLI narrows it per command with :func:`interactive_login`.
_INTERACTIVE_DEFAULT: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mdf_interactive_login", default=True
)


@contextlib.contextmanager
def interactive_login(allowed: bool) -> Iterator[None]:
    """Set whether logins started inside this block may prompt.

    Applies to every ``get_authorizer*`` / ``BackendClient.authenticated`` call
    that does not pass ``interactive`` explicitly, including ones made deep
    inside :class:`mdf.core.agent.MDFAgent`. With ``allowed=False`` a missing
    login raises :class:`~mdf.core.exceptions.AuthRequired` instead.
    """
    reset_token = _INTERACTIVE_DEFAULT.set(bool(allowed))
    try:
        yield
    finally:
        _INTERACTIVE_DEFAULT.reset(reset_token)


def _interactive_allowed(interactive: Optional[bool]) -> bool:
    return _INTERACTIVE_DEFAULT.get() if interactive is None else bool(interactive)


def _require_login(app: UserApp, *, interactive: Optional[bool], no_browser: bool) -> None:
    """Log in if the token store cannot satisfy ``app``'s scopes.

    Prompts (the URL, the code prompt) go to stderr so stdout stays clean for
    data. When prompting is not allowed, raises ``AuthRequired`` instead.
    """
    if not app.login_required():
        return
    if not _interactive_allowed(interactive):
        raise AuthRequired("No cached Globus login for this command")
    print("Visit this URL, sign in, and paste the code:", file=sys.stderr)
    _login_with_browser_fallback(app, no_browser=no_browser)


def _login_with_browser_fallback(app: UserApp, no_browser: bool = False) -> None:
    """Run the interactive login flow, printing the URL before touching a browser.

    The URL is ALWAYS printed first: if a browser open blocks (headless text
    browser) the user has already seen the URL and can act on it.

    globus_sdk prints the URL and the code prompt to stdout; the flow runs with
    stdout redirected to stderr so a caller's stdout (``--json``, a pipe) is
    never polluted. ``input()`` follows ``sys.stdout``, so its prompt moves too.
    """
    open_browser = should_open_browser(no_browser)

    if hasattr(app, "_login_flow_manager"):
        flow_manager = app._login_flow_manager
        orig_print = getattr(flow_manager, "print_authorize_url", None)
        if callable(orig_print):
            def _print_then_open(url: str) -> None:
                orig_print(url)
                if open_browser:
                    try:
                        webbrowser.open(url)
                    except Exception:
                        pass

            flow_manager.print_authorize_url = _print_then_open

    with contextlib.redirect_stdout(sys.stderr):
        app.login()


def get_authorizer(
    token: Optional[str] = None,
    client_id: Optional[str] = None,
    scope: Optional[str] = None,
    service_instance: Optional[str] = None,
    app_name: str = APP_NAME,
    token_path: Path = DEFAULT_TOKEN_PATH,
    no_browser: bool = False,
    interactive: Optional[bool] = None,
) -> AccessTokenAuthorizer | RefreshTokenAuthorizer:
    """Get a Globus authorizer for MDF Connect.

    This function supports three authentication methods:
    1. Direct token (passed as argument or via MDF_CONNECT_TOKEN env var)
    2. Interactive OAuth2 login (opens browser, user authenticates)
    3. Cached tokens from previous login (stored in ~/.config/mdf/)

    Args:
        token: Optional access token. If not provided, checks MDF_CONNECT_TOKEN env var.
        client_id: Optional Globus client ID. Defaults to MDF_AGENT_CLIENT_ID.
        scope: Optional scope. If not provided, uses appropriate MDF Connect scope.
        service_instance: "prod" or "dev" - determines which MDF Connect instance to use.
        app_name: Application name for OAuth2 flow.
        token_path: Path to store cached tokens.
        no_browser: If True, do not attempt to open a web browser automatically.
        interactive: Whether a missing login may prompt. ``None`` (default)
            follows :func:`interactive_login`, which is True unless a caller
            narrowed it.

    Returns:
        A Globus authorizer ready for API calls.

    Raises:
        AuthRequired: If a login is needed and prompting is not allowed.
        RuntimeError: If authentication fails or no valid auth method available.

    Examples:
        # Using environment variable
        >>> os.environ["MDF_CONNECT_TOKEN"] = "my-token"
        >>> auth = get_authorizer()

        # Using interactive login
        >>> auth = get_authorizer(service_instance="dev")

        # Using specific token
        >>> auth = get_authorizer(token="my-access-token")
    """
    # Check for direct token (argument or environment variable)
    token = token or os.getenv("MDF_CONNECT_TOKEN")
    if token:
        return AccessTokenAuthorizer(token)

    # Use defaults if not provided
    client_id = client_id or MDF_AGENT_CLIENT_ID

    # Get appropriate scope for service instance
    if scope is None:
        scope, resource_server = get_scopes_for_service(service_instance)
    else:
        resource_server = _scope_to_resource_server(scope)

    # Ensure token directory exists with owner-only permissions
    core_config.ensure_config_dir(token_path.parent)

    # Set up token storage and app config
    storage = JSONTokenStorage(str(token_path))
    config = GlobusAppConfig(
        token_storage=storage,
        request_refresh_tokens=True,
    )

    # Create UserApp with scope requirements
    app = UserApp(
        app_name,
        client_id=client_id,
        config=config,
    )

    # Add the required scope
    app.add_scope_requirements({resource_server: [scope]})

    _require_login(app, interactive=interactive, no_browser=no_browser)

    return app.get_authorizer(resource_server)


def _default_token_path() -> Path:
    return Path.home() / ".config" / "mdf" / "tokens.json"


def get_authorizer_for_scopes(
    scopes: list[str],
    client_id: Optional[str] = None,
    app_name: str = APP_NAME,
    token_path: Optional[Path] = None,
    no_browser: bool = False,
    interactive: Optional[bool] = None,
) -> dict[str, AccessTokenAuthorizer | RefreshTokenAuthorizer]:
    """Get authorizers for multiple scopes (e.g., for clone + transfer).

    Args:
        scopes: List of scope URIs to request.
        client_id: Optional Globus client ID.
        app_name: Application name for OAuth2 flow.
        token_path: Path to store cached tokens.
        no_browser: If True, do not attempt to open a web browser automatically.
        interactive: Whether a missing login may prompt (see :func:`get_authorizer`).

    Returns:
        Dictionary mapping resource server IDs to authorizers.

    Raises:
        AuthRequired: If a login is needed and prompting is not allowed.
    """
    client_id = client_id or MDF_AGENT_CLIENT_ID
    token_path = token_path or _default_token_path()

    core_config.ensure_config_dir(token_path.parent)
    storage = JSONTokenStorage(str(token_path))
    config = GlobusAppConfig(
        token_storage=storage,
        request_refresh_tokens=True,
    )

    app = UserApp(app_name, client_id=client_id, config=config)

    scope_reqs = _build_scope_requirements(scopes)
    app.add_scope_requirements(scope_reqs)

    _require_login(app, interactive=interactive, no_browser=no_browser)

    # UserApp always adds openid/profile/email for auth.globus.org;
    # include that authorizer so callers can use it for identity.
    all_servers = list(scope_reqs.keys())
    if "auth.globus.org" not in all_servers:
        all_servers.append("auth.globus.org")

    result = {}
    for rs in all_servers:
        try:
            result[rs] = app.get_authorizer(rs)
        except Exception:
            pass
    return result


def logout(
    token_path: Optional[Path] = None,
    client_id: Optional[str] = None,
) -> bool:
    """Revoke (best-effort) and clear cached tokens.

    Args:
        token_path: Path to token storage file.
        client_id: Optional Globus client ID. Defaults to MDF_AGENT_CLIENT_ID.

    Returns:
        True if tokens were cleared, False if no tokens existed.
    """
    token_path = token_path or _default_token_path()
    try:
        if not token_path.exists() and not token_path.is_symlink():
            return False
    except OSError:
        return False

    if not token_path.is_symlink():
        try:
            storage = JSONTokenStorage(str(token_path))
            config = GlobusAppConfig(
                token_storage=storage,
                request_refresh_tokens=True,
            )
            app = UserApp(
                APP_NAME,
                client_id=client_id or MDF_AGENT_CLIENT_ID,
                config=config,
            )
            app.logout()
        except Exception:
            # Best-effort revocation: always proceed to clear local tokens even
            # if offline, corrupted, or the Globus Auth endpoint is unreachable.
            pass

    token_path.unlink(missing_ok=True)
    return True


def login_required_for(
    scopes: list[str] | None = None,
    *,
    service: str | None = None,
    client_id: Optional[str] = None,
    token_path: Optional[Path] = None,
) -> bool:
    """Check if login is required for a set of scopes.

    Returns True if the cached token store lacks any of the given scopes.
    Performs no interactive prompting and makes no network requests.

    Args:
        scopes: List of scope URIs to check. Defaults to the full set used by
            BackendClient (Connect, Data, Transfer, Groups).
        service: Service instance ("prod", "staging", "dev").
        client_id: Optional Globus client ID.
        token_path: Path to token storage file.

    Returns:
        True if login is required (tokens missing/insufficient), False otherwise.
    """
    token_path = token_path or _default_token_path()
    try:
        if not token_path.exists():
            return True
    except OSError:
        return True

    if scopes is None:
        connect_scope, _ = get_scopes_for_service(service)
        scopes = [connect_scope, DATA_MDF_SCOPE, TRANSFER_SCOPE, GROUPS_SCOPE]

    client_id = client_id or MDF_AGENT_CLIENT_ID
    storage = JSONTokenStorage(str(token_path))
    config = GlobusAppConfig(token_storage=storage, request_refresh_tokens=True)
    app = UserApp(APP_NAME, client_id=client_id, config=config)

    scope_reqs = _build_scope_requirements(scopes)
    app.add_scope_requirements(scope_reqs)

    return bool(app.login_required())


def is_logged_in(
    service_instance: Optional[str] = None,
    client_id: Optional[str] = None,
    token_path: Optional[Path] = None,
) -> bool:
    """Check if user has valid cached tokens.

    Args:
        service_instance: "prod" or "dev"
        client_id: Optional Globus client ID.
        token_path: Path to token storage file.

    Returns:
        True if valid cached tokens exist.
    """
    return not login_required_for(
        service=service_instance,
        client_id=client_id,
        token_path=token_path,
    )

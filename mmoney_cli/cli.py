#!/usr/bin/env python3
from __future__ import annotations

# Monarch Money CLI - Command line interface for the Monarch Money API.
import asyncio
import csv
import functools
import io
import json
import sys
from collections.abc import Callable, Coroutine
from datetime import date
from pathlib import Path
from typing import Any, NoReturn, TypeVar

import click
import keyring
from monarchmoney import MonarchMoney

T = TypeVar("T")

# Context keys
_ALLOW_MUTATIONS = "allow_mutations"
_OUTPUT_FORMAT = "output_format"

# Config directory in user's home
_CONFIG_DIR = Path.home() / ".mmoney"
_SESSION_FILE = _CONFIG_DIR / "session.pickle"
_CONFIG_FILE = _CONFIG_DIR / "config.json"

# Environment variable names
_ENV_DEVICE_ID = "MMONEY_DEVICE_ID"


def _ensure_config_dir() -> None:
    """Create config directory if it doesn't exist."""
    _CONFIG_DIR.mkdir(parents=True, exist_ok=True)


def _load_config() -> dict[str, Any]:
    """Load config from file."""
    if _CONFIG_FILE.exists():
        try:
            return json.loads(_CONFIG_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def _save_config(config: dict[str, Any]) -> None:
    """Save config to file."""
    _ensure_config_dir()
    _CONFIG_FILE.write_text(json.dumps(config, indent=2))


def _get_device_id() -> str | None:
    """Get device ID from env var or config file.

    Priority: env var > config file
    """
    import os

    # Check environment variable first
    env_device_id = os.environ.get(_ENV_DEVICE_ID)
    if env_device_id:
        return env_device_id

    # Fall back to config file
    config = _load_config()
    return config.get("device_id")


__version__ = "0.1.4"


# ============================================================================
# Exit Codes
# ============================================================================


class ExitCode:
    """Standard exit codes for agent-friendly error handling."""

    SUCCESS = 0
    GENERAL_ERROR = 1
    AUTH_ERROR = 2
    NOT_FOUND = 3
    VALIDATION_ERROR = 4
    API_ERROR = 5
    MUTATION_BLOCKED = 6


# ============================================================================
# Error Codes
# ============================================================================


class ErrorCode:
    """Error codes for structured error responses."""

    # Authentication errors
    AUTH_REQUIRED = "AUTH_REQUIRED"
    AUTH_FAILED = "AUTH_FAILED"
    AUTH_MFA_REQUIRED = "AUTH_MFA_REQUIRED"
    AUTH_MFA_FAILED = "AUTH_MFA_FAILED"
    AUTH_INVALID_TOKEN = "AUTH_INVALID_TOKEN"

    # Validation errors
    VALIDATION_MISSING_FIELD = "VALIDATION_MISSING_FIELD"
    VALIDATION_INVALID_VALUE = "VALIDATION_INVALID_VALUE"
    VALIDATION_INVALID_DATE = "VALIDATION_INVALID_DATE"

    # API errors
    API_ERROR = "API_ERROR"
    API_TIMEOUT = "API_TIMEOUT"
    API_RATE_LIMIT = "API_RATE_LIMIT"

    # Resource errors
    NOT_FOUND = "NOT_FOUND"
    ALREADY_EXISTS = "ALREADY_EXISTS"

    # Permission errors
    MUTATION_BLOCKED = "MUTATION_BLOCKED"

    # General errors
    UNKNOWN_ERROR = "UNKNOWN_ERROR"


def output_error(
    code: str,
    message: str,
    details: str | None = None,
    exit_code: int = ExitCode.GENERAL_ERROR,
) -> NoReturn:
    """Output a structured error and exit.

    Args:
        code: Machine-readable error code (e.g., "AUTH_REQUIRED")
        message: Human-readable error message
        details: Optional additional details or suggestions
        exit_code: Process exit code (default: 1)

    Output format:
        {
            "error": {
                "code": "AUTH_REQUIRED",
                "message": "Authentication required",
                "details": "Run 'mmoney auth login' first."
            }
        }
    """
    error_data = {
        "error": {
            "code": code,
            "message": message,
        }
    }
    if details:
        error_data["error"]["details"] = details

    click.echo(json.dumps(error_data, indent=2), err=True)
    sys.exit(exit_code)


# ============================================================================
# Output Formats
# ============================================================================


class OutputFormat:
    """Available output formats."""

    JSON = "json"
    JSONL = "jsonl"
    CSV = "csv"
    TEXT = "text"


def _flatten_dict(d: dict[str, Any], parent_key: str = "", sep: str = ".") -> dict[str, Any]:
    """Flatten nested dictionary for CSV/text output."""
    items: list[tuple[str, Any]] = []
    for k, v in d.items():
        new_key = f"{parent_key}{sep}{k}" if parent_key else k
        if isinstance(v, dict):
            items.extend(_flatten_dict(v, new_key, sep).items())
        elif isinstance(v, list):
            # Convert list to string representation
            items.append((new_key, json.dumps(v, default=str) if v else ""))
        else:
            items.append((new_key, v))
    return dict(items)


def _extract_records(data: Any) -> list[dict[str, Any]]:
    """Extract a list of records from API response for tabular output.

    Handles common API response patterns:
    - {"accounts": [...]} -> [...]
    - {"allTransactions": {"results": [...]}} -> [...]
    - {...} -> [{...}]
    """
    if isinstance(data, list):
        return list(data)

    if isinstance(data, dict):
        # Try common keys that contain record lists
        list_keys = [
            "accounts",
            "results",
            "transactions",
            "categories",
            "householdTransactionTags",
            "credentials",
            "budgetData",
            "recurringTransactions",
            "splits",
            "snapshots",
            "history",
        ]

        # Check for nested results (e.g., allTransactions.results)
        for key, value in data.items():
            if isinstance(value, dict) and "results" in value:
                results = value["results"]
                return list(results) if isinstance(results, list) else []
            if key in list_keys and isinstance(value, list):
                return list(value)

        # Single record - wrap in list
        return [dict(data)]

    return []


def output_json(data: Any, pretty: bool = True) -> None:
    """Output data as JSON."""
    if pretty:
        click.echo(json.dumps(data, indent=2, default=str))
    else:
        click.echo(json.dumps(data, default=str))


def output_jsonl(data: Any) -> None:
    """Output data as JSON Lines (one JSON object per line).

    Good for streaming and line-by-line processing.
    """
    records = _extract_records(data)
    for record in records:
        click.echo(json.dumps(record, default=str))


def output_csv(data: Any) -> None:
    """Output data as CSV.

    Good for tabular data like transactions and accounts.
    """
    records = _extract_records(data)
    if not records:
        return

    # Flatten all records to get all possible keys
    flattened = [_flatten_dict(r) if isinstance(r, dict) else {"value": r} for r in records]

    # Collect all keys from all records
    all_keys: set[str] = set()
    for record in flattened:
        all_keys.update(record.keys())
    fieldnames = sorted(all_keys)

    # Write CSV
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for record in flattened:
        writer.writerow({k: str(v) if v is not None else "" for k, v in record.items()})

    click.echo(output.getvalue().rstrip())


def output_text(data: Any) -> None:
    """Output data as simple key=value text.

    Good for grep/awk and simple extraction.
    """
    records = _extract_records(data)
    for i, record in enumerate(records):
        if i > 0:
            click.echo("---")  # Record separator
        if isinstance(record, dict):
            flat = _flatten_dict(record)
            for key, value in sorted(flat.items()):
                click.echo(f"{key}={value if value is not None else ''}")
        else:
            click.echo(str(record))


def output_data(data: Any, format: str = OutputFormat.JSON) -> None:
    """Output data in the specified format.

    Args:
        data: Data to output (usually API response dict)
        format: Output format (json, jsonl, csv, text)
    """
    if format == OutputFormat.JSONL:
        output_jsonl(data)
    elif format == OutputFormat.CSV:
        output_csv(data)
    elif format == OutputFormat.TEXT:
        output_text(data)
    else:
        output_json(data)


def run_async(coro: Coroutine[Any, Any, T]) -> T:
    """Run an async coroutine."""
    return asyncio.run(coro)


# ============================================================================
# Keychain Storage
# ============================================================================

_KEYRING_SERVICE = "mmoney-cli"
_KEYRING_USERNAME = "monarch-token"


def save_token_to_keychain(token: str) -> bool:
    """Save auth token to system keychain.

    Returns True if successful, False if keyring is not available.
    """
    try:
        keyring.set_password(_KEYRING_SERVICE, _KEYRING_USERNAME, token)
        return True
    except Exception:
        return False


def load_token_from_keychain() -> str | None:
    """Load auth token from system keychain.

    Returns the token if found, None otherwise.
    """
    try:
        return keyring.get_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
    except Exception:
        return None


def delete_token_from_keychain() -> bool:
    """Delete auth token from system keychain.

    Returns True if successful, False otherwise.
    """
    try:
        keyring.delete_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
        return True
    except Exception:
        return False


def get_client() -> MonarchMoney:
    """Get a MonarchMoney client with loaded session.

    Tries keychain first, then falls back to pickle file in ~/.mmoney/.
    """
    mm = MonarchMoney(session_file=str(_SESSION_FILE))

    # Try keychain first
    token = load_token_from_keychain()
    if token:
        mm.set_token(token)
        mm._headers["Authorization"] = f"Token {token}"
        return mm

    # Fall back to pickle file
    try:
        if _SESSION_FILE.exists():
            mm.load_session(str(_SESSION_FILE))
    except Exception:
        pass
    return mm


def get_output_format() -> str:
    """Get the output format from the current Click context."""
    ctx = click.get_current_context()
    # Walk up to root context to get format
    root = ctx
    while root.parent:
        root = root.parent
    result: str = (root.obj or {}).get(_OUTPUT_FORMAT, OutputFormat.TEXT)
    return result


def output_result(data: Any) -> None:
    """Output result in the format specified by --format option."""
    output_data(data, get_output_format())


def require_mutations(f: Callable[..., T]) -> Callable[..., T]:
    """Decorator that blocks mutation commands in read-only mode.

    Apply this to any command that creates, updates, or deletes data.
    Users must pass --allow-mutations to use these commands.
    """

    @functools.wraps(f)
    def wrapper(*args: Any, **kwargs: Any) -> T:
        ctx = click.get_current_context()
        # Walk up to root context to get allow_mutations flag
        root = ctx
        while root.parent:
            root = root.parent
        if not (root.obj or {}).get(_ALLOW_MUTATIONS, False):
            output_error(
                code=ErrorCode.MUTATION_BLOCKED,
                message="This command modifies data. Use --allow-mutations to enable.",
                details="Example: mmoney --allow-mutations accounts create ...",
                exit_code=ExitCode.MUTATION_BLOCKED,
            )
        return f(*args, **kwargs)

    return wrapper


# ============================================================================
# Main CLI Group
# ============================================================================


@click.group()
@click.version_option(version=__version__, prog_name="mmoney")
@click.option(
    "--allow-mutations",
    is_flag=True,
    default=False,
    help="Enable commands that modify data (create, update, delete). Default: read-only.",
)
@click.option(
    "--format",
    "-f",
    type=click.Choice(["json", "jsonl", "csv", "text"]),
    default="text",
    help="Output format: text (default, key=value), json, jsonl (streaming), csv (tabular).",
)
@click.pass_context
def cli(ctx, allow_mutations, format):
    """Monarch Money CLI - Access your financial data from the command line.

    DISCLAIMER: This is an unofficial, community-built tool. Not affiliated
    with, endorsed by, or supported by Monarch Money. Use at your own risk.

    Built on top of the monarchmoneycommunity library.

    By default, runs in READ-ONLY mode for safety (ideal for AI agents).
    Use --allow-mutations to enable commands that modify data.

    \b
    OUTPUT FORMATS:
    - text: Key=value pairs (default, simple extraction, grep/awk)
    - json: Pretty-printed JSON (nested data, backward compatible)
    - jsonl: One JSON object per line (streaming, line processing)
    - csv: Comma-separated values (tabular data, spreadsheets)
    """
    ctx.ensure_object(dict)
    ctx.obj[_ALLOW_MUTATIONS] = allow_mutations
    ctx.obj[_OUTPUT_FORMAT] = format


# ============================================================================
# Auth Commands
# ============================================================================


@cli.group()
def auth():
    """Authentication and session management."""
    pass


@auth.command("login")
@click.option("--email", "-e", help="Email address")
@click.option("--password", "-p", help="Password")
@click.option("--mfa-secret", help="MFA secret key for automatic TOTP")
@click.option("--mfa-code", help="One-time MFA code (6 digits)")
@click.option("--token", "-t", help="Auth token from browser (bypasses captcha)")
@click.option("--device-uuid", "-d", help="Device UUID from browser (bypasses MFA)")
@click.option("--interactive/--no-interactive", "-i", default=True, help="Use interactive login")
def auth_login(email, password, mfa_secret, mfa_code, token, device_uuid, interactive):
    """Login to Monarch Money.

    AUTHENTICATION METHODS (in order of preference):

    1. EMAIL + PASSWORD + MFA SECRET (Best - longest lasting, fully automated):

    \b
       Enable MFA in Monarch settings. When setting up your authenticator app,
       copy the secret key (shown alongside the QR code). This lets the CLI
       generate TOTP codes automatically.
       mmoney auth login -e EMAIL -p PASSWORD --mfa-secret YOUR_SECRET --no-interactive

    2. EMAIL + PASSWORD + MFA CODE (Requires manual code entry):

    \b
       Use the 6-digit code from your authenticator app.
       mmoney auth login -e EMAIL -p PASSWORD --mfa-code 123456

    3. EMAIL + PASSWORD + DEVICE UUID (Requires browser):

    \b
       Get device UUID from browser to bypass MFA requirement:
       a. Open https://app.monarch.com and log in
       b. Open DevTools Console (F12 > Console tab)
       c. Run: copy(localStorage.getItem('monarchDeviceUUID'))
       d. Run: mmoney auth login -e EMAIL -p PASSWORD --device-uuid YOUR_UUID --no-interactive

    4. TOKEN FROM BROWSER (Shortest lived):

    \b
       Get token from browser Network tab:
       a. Open https://app.monarch.com and log in
       b. Open DevTools Network tab, refresh page
       c. Click any 'graphql' request
       d. In Headers, find 'Authorization: Token YOUR_TOKEN'
       e. Copy the token value (after 'Token ')
       f. Run: mmoney auth login --token YOUR_TOKEN
    """
    mm = MonarchMoney(session_file=str(_SESSION_FILE))

    if token:
        mm.set_token(token)
        if save_token_to_keychain(token):
            click.echo("Token saved to system keychain.")
        else:
            _ensure_config_dir()
            mm.save_session(str(_SESSION_FILE))
            click.echo(f"Token saved to file ({_SESSION_FILE}).")
        return

    # Get device ID: CLI arg > env var > config file
    effective_device_id = device_uuid or _get_device_id()
    if effective_device_id:
        mm._headers["Device-UUID"] = effective_device_id
        if not device_uuid:
            # Using stored device ID, inform user
            click.echo(f"Using stored device ID: {effective_device_id[:8]}...")

    if mfa_code:
        # One-time MFA code login
        if not email or not password:
            output_error(
                code=ErrorCode.VALIDATION_MISSING_FIELD,
                message="--email and --password required with --mfa-code",
                details="Provide both email and password when using MFA code authentication.",
                exit_code=ExitCode.VALIDATION_ERROR,
            )
        try:
            run_async(mm.multi_factor_authenticate(email=email, password=password, code=mfa_code))
            if mm.token and save_token_to_keychain(mm.token):
                click.echo("Session saved to system keychain.")
            else:
                _ensure_config_dir()
                mm.save_session(str(_SESSION_FILE))
                click.echo(f"Session saved to file ({_SESSION_FILE}).")
        except Exception as e:
            error_str = str(e)
            if "429" in error_str or "Too Many Requests" in error_str:
                output_error(
                    code=ErrorCode.API_RATE_LIMIT,
                    message="Rate limited - too many login attempts",
                    details="Wait a few minutes before trying again.",
                    exit_code=ExitCode.AUTH_ERROR,
                )
            elif "403" in error_str or "Forbidden" in error_str:
                output_error(
                    code=ErrorCode.AUTH_MFA_FAILED,
                    message="MFA code rejected",
                    details="The MFA code may be expired or incorrect. Codes are valid for 30 seconds. "
                    "Note: Repeated 403 errors may indicate rate limiting - wait a few minutes.",
                    exit_code=ExitCode.AUTH_ERROR,
                )
            else:
                output_error(
                    code=ErrorCode.AUTH_MFA_FAILED,
                    message="MFA login failed",
                    details=error_str,
                    exit_code=ExitCode.AUTH_ERROR,
                )
    elif interactive:
        run_async(mm.interactive_login(save_session=False))
        # Save to keychain after interactive login
        if mm.token and save_token_to_keychain(mm.token):
            click.echo("Session saved to system keychain.")
        else:
            _ensure_config_dir()
            mm.save_session(str(_SESSION_FILE))
            click.echo(f"Session saved to file ({_SESSION_FILE}).")
    else:
        if not email or not password:
            output_error(
                code=ErrorCode.VALIDATION_MISSING_FIELD,
                message="--email and --password required for non-interactive login",
                details="Provide both email and password for non-interactive authentication.",
                exit_code=ExitCode.VALIDATION_ERROR,
            )
        try:
            run_async(
                mm.login(
                    email=email, password=password, mfa_secret_key=mfa_secret, save_session=False
                )
            )
            # Save to keychain after successful login
            if mm.token and save_token_to_keychain(mm.token):
                click.echo("Session saved to system keychain.")
            else:
                _ensure_config_dir()
                mm.save_session(str(_SESSION_FILE))
                click.echo(f"Session saved to file ({_SESSION_FILE}).")
        except Exception as e:
            error_str = str(e)
            # Provide more helpful error messages
            if "429" in error_str or "Too Many Requests" in error_str:
                output_error(
                    code=ErrorCode.API_RATE_LIMIT,
                    message="Rate limited - too many login attempts",
                    details="Wait a few minutes before trying again.",
                    exit_code=ExitCode.AUTH_ERROR,
                )
            elif "Multi-Factor Auth Required" in error_str:
                output_error(
                    code=ErrorCode.AUTH_MFA_REQUIRED,
                    message="MFA required but not provided or invalid",
                    details="Use --mfa-secret YOUR_SECRET or --mfa-code 123456. "
                    "If using --mfa-secret, verify the secret is correct and your system clock is synced.",
                    exit_code=ExitCode.AUTH_ERROR,
                )
            elif "403" in error_str or "Forbidden" in error_str:
                output_error(
                    code=ErrorCode.AUTH_FAILED,
                    message="Authentication forbidden",
                    details="Check your credentials. If MFA is enabled, use --mfa-secret or --mfa-code. "
                    "Note: Repeated 403 errors may indicate rate limiting - wait a few minutes.",
                    exit_code=ExitCode.AUTH_ERROR,
                )
            elif "404" in error_str or "Not Found" in error_str:
                output_error(
                    code=ErrorCode.AUTH_FAILED,
                    message="Login endpoint not found",
                    details="The Monarch Money API may be temporarily unavailable. Try again later.",
                    exit_code=ExitCode.AUTH_ERROR,
                )
            else:
                output_error(
                    code=ErrorCode.AUTH_FAILED,
                    message="Login failed",
                    details=error_str,
                    exit_code=ExitCode.AUTH_ERROR,
                )

    click.echo("Login successful!")


@auth.command("logout")
def auth_logout():
    """Delete saved session from keychain and file."""
    # Delete from keychain
    keychain_deleted = delete_token_from_keychain()

    # Also delete pickle file if it exists
    file_deleted = False
    if _SESSION_FILE.exists():
        try:
            _SESSION_FILE.unlink()
            file_deleted = True
        except Exception:
            pass

    if keychain_deleted or file_deleted:
        click.echo("Session deleted.")
    else:
        click.echo("No session found.")


@auth.command("status")
def auth_status():
    """Check authentication status."""
    # Check keychain first
    token = load_token_from_keychain()
    if token:
        click.echo("Authenticated (keychain)")
        return

    # Fall back to pickle file in ~/.mmoney/
    if _SESSION_FILE.exists():
        mm = MonarchMoney(session_file=str(_SESSION_FILE))
        try:
            mm.load_session(str(_SESSION_FILE))
            if mm.token:
                click.echo(f"Authenticated (file: {_SESSION_FILE})")
                return
        except Exception:
            pass

    click.echo("Not authenticated")


# ============================================================================
# Config Commands
# ============================================================================


@cli.group()
def config():
    """Configuration management.

    Store settings like device ID for reuse across commands.
    Config is stored in ~/.mmoney/config.json
    """
    pass


@config.command("set")
@click.argument("key")
@click.argument("value")
def config_set(key: str, value: str) -> None:
    """Set a configuration value.

    Supported keys:
      device-id    Device UUID from browser (bypasses MFA requirement)

    Example:
      mmoney config set device-id YOUR_UUID

    To get device UUID from browser:
      1. Open https://app.monarchmoney.com and login
      2. Open DevTools Console (F12)
      3. Run: localStorage.getItem('monarchDeviceUUID')

    Ways to avoid manual MFA entry:
      - device-id: Device is trusted, no MFA needed
      - --mfa-secret: CLI generates TOTP code automatically

    With device-id set, login only needs email + password:
      mmoney auth login -e EMAIL -p PASSWORD --no-interactive
    """
    # Normalize key
    key_normalized = key.lower().replace("-", "_")

    if key_normalized not in ("device_id",):
        output_error(
            code=ErrorCode.VALIDATION_INVALID_VALUE,
            message=f"Unknown config key: {key}",
            details="Supported keys: device-id",
            exit_code=ExitCode.VALIDATION_ERROR,
        )

    cfg = _load_config()
    cfg[key_normalized] = value
    _save_config(cfg)
    click.echo(f"Set {key} = {value}")


@config.command("get")
@click.argument("key")
def config_get(key: str) -> None:
    """Get a configuration value.

    Example:
      mmoney config get device-id
    """
    import os

    key_normalized = key.lower().replace("-", "_")

    if key_normalized not in ("device_id",):
        output_error(
            code=ErrorCode.VALIDATION_INVALID_VALUE,
            message=f"Unknown config key: {key}",
            details="Supported keys: device-id",
            exit_code=ExitCode.VALIDATION_ERROR,
        )

    # Check env var first
    env_var = f"MMONEY_{key_normalized.upper()}"
    env_value = os.environ.get(env_var)
    if env_value:
        click.echo(f"{env_value} (from {env_var})")
        return

    # Check config file
    cfg = _load_config()
    value = cfg.get(key_normalized)
    if value:
        click.echo(value)
    else:
        click.echo(f"Not set (use 'mmoney config set {key} VALUE' or set {env_var})")


@config.command("unset")
@click.argument("key")
def config_unset(key: str) -> None:
    """Remove a configuration value.

    Example:
      mmoney config unset device-id
    """
    key_normalized = key.lower().replace("-", "_")

    if key_normalized not in ("device_id",):
        output_error(
            code=ErrorCode.VALIDATION_INVALID_VALUE,
            message=f"Unknown config key: {key}",
            details="Supported keys: device-id",
            exit_code=ExitCode.VALIDATION_ERROR,
        )

    cfg = _load_config()
    if key_normalized in cfg:
        del cfg[key_normalized]
        _save_config(cfg)
        click.echo(f"Unset {key}")
    else:
        click.echo(f"{key} was not set")


@config.command("list")
def config_list() -> None:
    """List all configuration values."""
    import os

    cfg = _load_config()

    # Check for env overrides
    env_device_id = os.environ.get(_ENV_DEVICE_ID)

    if not cfg and not env_device_id:
        click.echo("No configuration set")
        return

    click.echo("Configuration:")
    if env_device_id:
        click.echo(f"  device-id: {env_device_id} (from {_ENV_DEVICE_ID})")
    elif cfg.get("device_id"):
        click.echo(f"  device-id: {cfg['device_id']}")


# ============================================================================
# Accounts Commands
# ============================================================================


@cli.group()
def accounts():
    """Account management."""
    pass


@accounts.command("list")
def accounts_list():
    """List all accounts."""
    mm = get_client()
    result = run_async(mm.get_accounts())
    output_result(result)


@accounts.command("types")
def accounts_types():
    """List available account types."""
    mm = get_client()
    result = run_async(mm.get_account_type_options())
    output_result(result)


@accounts.command("create")
@click.option("--name", "-n", required=True, help="Account name")
@click.option("--type", "account_type", required=True, help="Account type")
@click.option("--subtype", required=True, help="Account subtype")
@click.option("--balance", "-b", default=0.0, type=float, help="Initial balance")
@click.option("--in-net-worth/--not-in-net-worth", default=True, help="Include in net worth")
@require_mutations
def accounts_create(name, account_type, subtype, balance, in_net_worth):
    """Create a manual account."""
    mm = get_client()
    result = run_async(
        mm.create_manual_account(
            account_type=account_type,
            account_sub_type=subtype,
            is_in_net_worth=in_net_worth,
            account_name=name,
            account_balance=balance,
        )
    )
    output_result(result)


@accounts.command("update")
@click.argument("account_id")
@click.option("--name", "-n", help="Account name")
@click.option("--balance", "-b", type=float, help="Account balance")
@click.option("--type", "account_type", help="Account type")
@click.option("--subtype", help="Account subtype")
@click.option("--in-net-worth", type=bool, help="Include in net worth")
@click.option("--hide-from-summary", type=bool, help="Hide from summary list")
@click.option("--hide-transactions", type=bool, help="Hide transactions from reports")
@require_mutations
def accounts_update(
    account_id,
    name,
    balance,
    account_type,
    subtype,
    in_net_worth,
    hide_from_summary,
    hide_transactions,
):
    """Update an account."""
    mm = get_client()
    result = run_async(
        mm.update_account(
            account_id=account_id,
            account_name=name,
            account_balance=balance,
            account_type=account_type,
            account_sub_type=subtype,
            include_in_net_worth=in_net_worth,
            hide_from_summary_list=hide_from_summary,
            hide_transactions_from_reports=hide_transactions,
        )
    )
    output_result(result)


@accounts.command("delete")
@click.argument("account_id")
@click.confirmation_option(prompt="Are you sure you want to delete this account?")
@require_mutations
def accounts_delete(account_id):
    """Delete an account."""
    mm = get_client()
    result = run_async(mm.delete_account(account_id))
    output_result(result)


@accounts.command("refresh")
@click.option("--account-ids", "-a", multiple=True, help="Account IDs to refresh (default: all)")
@click.option("--wait/--no-wait", default=True, help="Wait for refresh to complete")
@click.option("--timeout", default=300, type=int, help="Timeout in seconds (for --wait)")
def accounts_refresh(account_ids, wait, timeout):
    """Refresh account data from institutions."""
    mm = get_client()
    account_list = list(account_ids) if account_ids else None

    if wait:
        result = run_async(
            mm.request_accounts_refresh_and_wait(account_ids=account_list, timeout=timeout)
        )
        click.echo(f"Refresh complete: {result}")
    else:
        result = run_async(mm.request_accounts_refresh(account_list or []))
        click.echo(f"Refresh started: {result}")


@accounts.command("refresh-status")
@click.option("--account-ids", "-a", multiple=True, help="Account IDs to check")
def accounts_refresh_status(account_ids):
    """Check if account refresh is complete."""
    mm = get_client()
    account_list = list(account_ids) if account_ids else None
    result = run_async(mm.is_accounts_refresh_complete(account_list))
    click.echo(f"Refresh complete: {result}")


# ============================================================================
# Holdings Commands
# ============================================================================


@cli.group()
def holdings():
    """Account holdings and history."""
    pass


@holdings.command("list")
@click.argument("account_id")
def holdings_list(account_id):
    """List holdings for an account."""
    mm = get_client()
    result = run_async(mm.get_account_holdings(int(account_id)))
    output_result(result)


@holdings.command("history")
@click.argument("account_id")
def holdings_history(account_id):
    """Get account balance history."""
    mm = get_client()
    result = run_async(mm.get_account_history(int(account_id)))
    output_result(result)


@holdings.command("snapshots")
@click.option("--start-date", "-s", help="Start date (YYYY-MM-DD)")
@click.option("--end-date", "-e", help="End date (YYYY-MM-DD)")
@click.option("--account-type", "-t", help="Filter by account type")
def holdings_snapshots(start_date, end_date, account_type):
    """Get aggregate balance snapshots."""
    mm = get_client()

    # Validate dates, but pass JSON-serializable ISO strings to the GraphQL client.
    start = date.fromisoformat(start_date).isoformat() if start_date else None
    end = date.fromisoformat(end_date).isoformat() if end_date else None

    result = run_async(
        mm.get_aggregate_snapshots(
            # The library annotates these as date, but sends them directly as JSON variables.
            start_date=start,  # pyright: ignore[reportArgumentType]
            end_date=end,  # pyright: ignore[reportArgumentType]
            account_type=account_type,
        )
    )
    output_result(result)


@holdings.command("balances")
@click.option("--start-date", "-s", help="Start date (YYYY-MM-DD)")
def holdings_balances(start_date):
    """Get recent account balances."""
    mm = get_client()
    result = run_async(mm.get_recent_account_balances(start_date=start_date))
    output_result(result)


# ============================================================================
# Transactions Commands
# ============================================================================


@cli.group()
def transactions():
    """Transaction management."""
    pass


@transactions.command("list")
@click.option("--limit", "-l", default=100, type=int, help="Number of transactions")
@click.option("--offset", default=0, type=int, help="Offset for pagination")
@click.option("--start-date", "-s", help="Start date (YYYY-MM-DD)")
@click.option("--end-date", "-e", help="End date (YYYY-MM-DD)")
@click.option("--search", "-q", default="", help="Search query")
@click.option("--category-id", "-c", multiple=True, help="Filter by category ID")
@click.option("--account-id", "-a", multiple=True, help="Filter by account ID")
@click.option("--tag-id", "-t", multiple=True, help="Filter by tag ID")
@click.option("--has-attachments", type=bool, help="Filter by attachment presence")
@click.option("--has-notes", type=bool, help="Filter by notes presence")
@click.option("--is-split", type=bool, help="Filter split transactions")
@click.option("--is-recurring", type=bool, help="Filter recurring transactions")
def transactions_list(
    limit,
    offset,
    start_date,
    end_date,
    search,
    category_id,
    account_id,
    tag_id,
    has_attachments,
    has_notes,
    is_split,
    is_recurring,
):
    """List transactions."""
    mm = get_client()
    result = run_async(
        mm.get_transactions(
            limit=limit,
            offset=offset,
            start_date=start_date,
            end_date=end_date,
            search=search,
            category_ids=list(category_id),
            account_ids=list(account_id),
            tag_ids=list(tag_id),
            has_attachments=has_attachments,
            has_notes=has_notes,
            is_split=is_split,
            is_recurring=is_recurring,
        )
    )
    output_result(result)


@transactions.command("get")
@click.argument("transaction_id")
def transactions_get(transaction_id):
    """Get transaction details."""
    mm = get_client()
    result = run_async(mm.get_transaction_details(transaction_id))
    output_result(result)


@transactions.command("summary")
def transactions_summary():
    """Get transactions summary."""
    mm = get_client()
    result = run_async(mm.get_transactions_summary())
    output_result(result)


@transactions.command("splits")
@click.argument("transaction_id")
def transactions_splits(transaction_id):
    """Get transaction splits."""
    mm = get_client()
    result = run_async(mm.get_transaction_splits(transaction_id))
    output_result(result)


@transactions.command("create")
@click.option("--date", "-d", required=True, help="Transaction date (YYYY-MM-DD)")
@click.option("--account-id", "-a", required=True, help="Account ID")
@click.option("--amount", required=True, type=float, help="Amount (negative for expense)")
@click.option("--merchant", "-m", required=True, help="Merchant name")
@click.option("--category-id", "-c", required=True, help="Category ID")
@click.option("--notes", "-n", default="", help="Notes")
@click.option("--update-balance/--no-update-balance", default=False, help="Update account balance")
@require_mutations
def transactions_create(date, account_id, amount, merchant, category_id, notes, update_balance):
    """Create a transaction."""
    mm = get_client()
    result = run_async(
        mm.create_transaction(
            date=date,
            account_id=account_id,
            amount=amount,
            merchant_name=merchant,
            category_id=category_id,
            notes=notes,
            update_balance=update_balance,
        )
    )
    output_result(result)


@transactions.command("update")
@click.argument("transaction_id")
@click.option("--category-id", "-c", help="Category ID")
@click.option("--merchant", "-m", help="Merchant name")
@click.option("--amount", type=float, help="Amount")
@click.option("--date", "-d", help="Date (YYYY-MM-DD)")
@click.option("--notes", "-n", help="Notes")
@click.option("--hide-from-reports", type=bool, help="Hide from reports")
@click.option("--needs-review", type=bool, help="Needs review flag")
@require_mutations
def transactions_update(
    transaction_id,
    category_id,
    merchant,
    amount,
    date,
    notes,
    hide_from_reports,
    needs_review,
):
    """Update a transaction."""
    mm = get_client()
    result = run_async(
        mm.update_transaction(
            transaction_id=transaction_id,
            category_id=category_id,
            merchant_name=merchant,
            amount=amount,
            date=date,
            notes=notes,
            hide_from_reports=hide_from_reports,
            needs_review=needs_review,
        )
    )
    output_result(result)


@transactions.command("delete")
@click.argument("transaction_id")
@click.confirmation_option(prompt="Are you sure you want to delete this transaction?")
@require_mutations
def transactions_delete(transaction_id):
    """Delete a transaction."""
    mm = get_client()
    result = run_async(mm.delete_transaction(transaction_id))
    click.echo(f"Deleted: {result}")


# ============================================================================
# Categories Commands
# ============================================================================


@cli.group()
def categories():
    """Transaction categories."""
    pass


@categories.command("list")
def categories_list():
    """List all categories."""
    mm = get_client()
    result = run_async(mm.get_transaction_categories())
    output_result(result)


@categories.command("groups")
def categories_groups():
    """List category groups."""
    mm = get_client()
    result = run_async(mm.get_transaction_category_groups())
    output_result(result)


@categories.command("create")
@click.option("--group-id", "-g", required=True, help="Category group ID")
@click.option("--name", "-n", required=True, help="Category name")
@click.option("--icon", default="❓", help="Category icon")
@click.option("--rollover/--no-rollover", default=False, help="Enable rollover")
@require_mutations
def categories_create(group_id, name, icon, rollover):
    """Create a category."""
    mm = get_client()
    result = run_async(
        mm.create_transaction_category(
            group_id=group_id,
            transaction_category_name=name,
            icon=icon,
            rollover_enabled=rollover,
        )
    )
    output_result(result)


@categories.command("delete")
@click.argument("category_id")
@click.confirmation_option(prompt="Are you sure you want to delete this category?")
@require_mutations
def categories_delete(category_id):
    """Delete a category."""
    mm = get_client()
    result = run_async(mm.delete_transaction_category(category_id))
    click.echo(f"Deleted: {result}")


# ============================================================================
# Tags Commands
# ============================================================================


@cli.group()
def tags():
    """Transaction tags."""
    pass


@tags.command("list")
def tags_list():
    """List all tags."""
    mm = get_client()
    result = run_async(mm.get_transaction_tags())
    output_result(result)


@tags.command("create")
@click.option("--name", "-n", required=True, help="Tag name")
@click.option("--color", "-c", default="blue", help="Tag color")
@require_mutations
def tags_create(name, color):
    """Create a tag."""
    mm = get_client()
    result = run_async(mm.create_transaction_tag(name=name, color=color))
    output_result(result)


@tags.command("set")
@click.argument("transaction_id")
@click.option("--tag-id", "-t", multiple=True, required=True, help="Tag IDs to set")
@require_mutations
def tags_set(transaction_id, tag_id):
    """Set tags on a transaction."""
    mm = get_client()
    result = run_async(mm.set_transaction_tags(transaction_id=transaction_id, tag_ids=list(tag_id)))
    output_result(result)


# ============================================================================
# Budgets Commands
# ============================================================================


@cli.group()
def budgets():
    """Budget management."""
    pass


@budgets.command("list")
@click.option("--start-date", "-s", help="Start date (YYYY-MM-DD)")
@click.option("--end-date", "-e", help="End date (YYYY-MM-DD)")
def budgets_list(start_date, end_date):
    """List budgets."""
    mm = get_client()
    result = run_async(mm.get_budgets(start_date=start_date, end_date=end_date))
    output_result(result)


@budgets.command("set")
@click.option("--amount", "-a", required=True, type=float, help="Budget amount")
@click.option("--category-id", "-c", help="Category ID")
@click.option("--category-group-id", "-g", help="Category group ID")
@click.option("--timeframe", default="month", help="Timeframe (month, etc.)")
@click.option("--start-date", "-s", help="Start date (YYYY-MM-DD)")
@click.option(
    "--apply-to-future/--no-apply-to-future",
    default=False,
    help="Apply to future months",
)
@require_mutations
def budgets_set(amount, category_id, category_group_id, timeframe, start_date, apply_to_future):
    """Set a budget amount."""
    mm = get_client()
    result = run_async(
        mm.set_budget_amount(
            amount=amount,
            category_id=category_id,
            category_group_id=category_group_id,
            timeframe=timeframe,
            start_date=start_date,
            apply_to_future=apply_to_future,
        )
    )
    output_result(result)


# ============================================================================
# Cashflow Commands
# ============================================================================


@cli.group()
def cashflow():
    """Cashflow reports."""
    pass


@cashflow.command("summary")
@click.option("--start-date", "-s", help="Start date (YYYY-MM-DD)")
@click.option("--end-date", "-e", help="End date (YYYY-MM-DD)")
@click.option("--limit", "-l", default=100, type=int, help="Record limit")
def cashflow_summary(start_date, end_date, limit):
    """Get cashflow summary (income, expenses, savings)."""
    mm = get_client()
    result = run_async(
        mm.get_cashflow_summary(limit=limit, start_date=start_date, end_date=end_date)
    )
    output_result(result)


@cashflow.command("details")
@click.option("--start-date", "-s", help="Start date (YYYY-MM-DD)")
@click.option("--end-date", "-e", help="End date (YYYY-MM-DD)")
@click.option("--limit", "-l", default=100, type=int, help="Record limit")
def cashflow_details(start_date, end_date, limit):
    """Get detailed cashflow (by category, merchant)."""
    mm = get_client()
    result = run_async(mm.get_cashflow(limit=limit, start_date=start_date, end_date=end_date))
    output_result(result)


# ============================================================================
# Recurring Commands
# ============================================================================


@cli.group()
def recurring():
    """Recurring transactions."""
    pass


@recurring.command("list")
@click.option("--start-date", "-s", help="Start date (YYYY-MM-DD)")
@click.option("--end-date", "-e", help="End date (YYYY-MM-DD)")
def recurring_list(start_date, end_date):
    """List recurring transactions."""
    mm = get_client()
    result = run_async(mm.get_recurring_transactions(start_date=start_date, end_date=end_date))
    output_result(result)


# ============================================================================
# Institutions Commands
# ============================================================================


@cli.group()
def institutions():
    """Linked institutions."""
    pass


@institutions.command("list")
def institutions_list():
    """List linked institutions."""
    mm = get_client()
    result = run_async(mm.get_institutions())
    output_result(result)


# ============================================================================
# Subscription Commands
# ============================================================================


@cli.group()
def subscription():
    """Subscription status."""
    pass


@subscription.command("status")
def subscription_status():
    """Get subscription details."""
    mm = get_client()
    result = run_async(mm.get_subscription_details())
    output_result(result)


# ============================================================================
# Transaction Rules Commands
# ============================================================================

_TRANSACTION_RULE_MUTATION_ERRORS = """
fragment PayloadErrorFields on PayloadError {
    fieldErrors {
        field
        messages
        __typename
    }
    message
    code
    __typename
}
"""


def _has_payload_errors(errors: Any) -> bool:
    """Check whether a GraphQL mutation payload contains non-empty errors."""
    if not errors:
        return False
    if isinstance(errors, dict):
        return bool(errors.get("message") or errors.get("fieldErrors") or errors.get("code"))
    return True


async def _create_transaction_rule(
    mm: MonarchMoney,
    *,
    set_category_id: str | None = None,
    merchant_criteria: list[dict[str, str]] | None = None,
    merchant_criteria_use_original_statement: bool = False,
    amount_criteria: dict[str, Any] | None = None,
    category_ids: list[str] | None = None,
    account_ids: list[str] | None = None,
    apply_to_existing_transactions: bool = False,
    set_merchant_name: str | None = None,
    add_tag_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Create a Monarch transaction rule via SDK method or GraphQL fallback."""
    create_fn: Callable[..., Coroutine[Any, Any, dict[str, Any]]] | None = getattr(
        mm, "create_transaction_rule", None
    )
    if callable(create_fn):
        return await create_fn(
            set_category_id=set_category_id,
            merchant_criteria=merchant_criteria,
            merchant_criteria_use_original_statement=merchant_criteria_use_original_statement,
            amount_criteria=amount_criteria,
            category_ids=category_ids,
            account_ids=account_ids,
            apply_to_existing_transactions=apply_to_existing_transactions,
            set_merchant_name=set_merchant_name,
            add_tag_ids=add_tag_ids,
        )

    from gql import gql

    query = gql(
        """
        mutation Common_CreateTransactionRuleMutationV2($input: CreateTransactionRuleInput!) {
            createTransactionRuleV2(input: $input) {
                errors {
                    ...PayloadErrorFields
                    __typename
                }
                transactionRule {
                    id
                    __typename
                }
                __typename
            }
        }
        """
        + _TRANSACTION_RULE_MUTATION_ERRORS
    )
    rule_input: dict[str, Any] = {
        "merchantCriteria": merchant_criteria,
        "merchantCriteriaUseOriginalStatement": merchant_criteria_use_original_statement,
        "amountCriteria": amount_criteria,
        "categoryIds": category_ids,
        "accountIds": account_ids,
        "setCategoryAction": set_category_id,
        "applyToExistingTransactions": apply_to_existing_transactions,
    }
    if set_merchant_name is not None:
        rule_input["setMerchantAction"] = set_merchant_name
    if add_tag_ids:
        rule_input["addTagsAction"] = add_tag_ids

    response = await mm.gql_call(
        operation="Common_CreateTransactionRuleMutationV2",
        graphql_query=query,  # pyright: ignore[reportArgumentType]
        variables={"input": rule_input},
    )
    payload = response["createTransactionRuleV2"]
    if _has_payload_errors(payload.get("errors")) or not payload.get("transactionRule"):
        raise RuntimeError(str(payload.get("errors") or "Failed to create transaction rule"))
    return payload["transactionRule"]


async def _delete_transaction_rule(mm: MonarchMoney, rule_id: str) -> bool:
    """Delete a Monarch transaction rule via SDK method or GraphQL fallback."""
    delete_fn: Callable[..., Coroutine[Any, Any, bool]] | None = getattr(
        mm, "delete_transaction_rule", None
    )
    if callable(delete_fn):
        return bool(await delete_fn(rule_id))

    from gql import gql

    query = gql(
        """
        mutation Common_DeleteTransactionRule($id: ID!) {
            deleteTransactionRule(id: $id) {
                deleted
                errors {
                    ...PayloadErrorFields
                    __typename
                }
                __typename
            }
        }
        """
        + _TRANSACTION_RULE_MUTATION_ERRORS
    )
    response = await mm.gql_call(
        operation="Common_DeleteTransactionRule",
        graphql_query=query,  # pyright: ignore[reportArgumentType]
        variables={"id": rule_id},
    )
    payload = response["deleteTransactionRule"]
    if _has_payload_errors(payload.get("errors")):
        raise RuntimeError(str(payload.get("errors")))
    return True


@cli.group()
def rules():
    """Transaction rules management."""
    pass


@rules.command("list")
def rules_list():
    """List all transaction rules."""
    mm = get_client()
    result = run_async(mm.get_transaction_rules())  # pyright: ignore[reportAttributeAccessIssue]
    output_result(result)


@rules.command("create")
@click.option(
    "--merchant-contains",
    multiple=True,
    help="Match merchant containing text (repeatable)",
)
@click.option(
    "--merchant-equals",
    multiple=True,
    help="Match exact merchant text (repeatable)",
)
@click.option(
    "--original-statement/--no-original-statement",
    default=False,
    help="Match merchant criteria against original bank statement text",
)
@click.option(
    "--amount",
    type=float,
    help="Match transaction amount (negative infers expense unless --expense/--income is set)",
)
@click.option(
    "--amount-op",
    type=click.Choice(["eq", "gt", "lt"], case_sensitive=False),
    default="eq",
    help="Amount comparison operator (default: eq)",
)
@click.option(
    "--expense/--income",
    "is_expense",
    default=None,
    help="Match expense or income for --amount",
)
@click.option(
    "--account-id",
    "-a",
    "account_ids",
    multiple=True,
    help="Only match transactions in these account IDs (repeatable)",
)
@click.option(
    "--from-category-id",
    "from_category_ids",
    multiple=True,
    help="Only match transactions currently in these category IDs (repeatable)",
)
@click.option("--category-id", "-c", help="Category ID to assign when rule matches")
@click.option("--set-merchant", "-m", help="Rename matching transactions' merchant to this name")
@click.option(
    "--tag-id",
    "-t",
    "tag_ids",
    multiple=True,
    help="Tag ID to add when rule matches (repeatable)",
)
@click.option(
    "--apply-to-existing/--no-apply-to-existing",
    default=False,
    help="Also apply the rule to existing matching transactions",
)
@require_mutations
def rules_create(
    merchant_contains: tuple[str, ...],
    merchant_equals: tuple[str, ...],
    original_statement: bool,
    amount: float | None,
    amount_op: str,
    is_expense: bool | None,
    account_ids: tuple[str, ...],
    from_category_ids: tuple[str, ...],
    category_id: str | None,
    set_merchant: str | None,
    tag_ids: tuple[str, ...],
    apply_to_existing: bool,
) -> None:
    """Create a transaction rule."""
    if category_id is None and set_merchant is None and not tag_ids:
        output_error(
            code=ErrorCode.VALIDATION_MISSING_FIELD,
            message="At least one action is required",
            details="Provide --category-id, --set-merchant, or --tag-id.",
            exit_code=ExitCode.VALIDATION_ERROR,
        )

    merchant_criteria: list[dict[str, str]] = [
        {"operator": "contains", "value": val} for val in merchant_contains
    ] + [{"operator": "eq", "value": val} for val in merchant_equals]

    amount_criteria: dict[str, Any] | None = None
    if amount is not None:
        expense_flag = is_expense if is_expense is not None else (amount < 0)
        amount_criteria = {
            "operator": amount_op.lower(),
            "isExpense": expense_flag,
            "value": abs(amount),
            "valueRange": None,
        }

    if (
        not merchant_criteria
        and amount_criteria is None
        and not account_ids
        and not from_category_ids
    ):
        output_error(
            code=ErrorCode.VALIDATION_MISSING_FIELD,
            message="At least one matching criterion is required",
            details="Provide --merchant-contains, --merchant-equals, --amount, --account-id, or --from-category-id.",
            exit_code=ExitCode.VALIDATION_ERROR,
        )

    mm = get_client()
    result = run_async(
        _create_transaction_rule(
            mm,
            set_category_id=category_id,
            merchant_criteria=merchant_criteria or None,
            merchant_criteria_use_original_statement=original_statement,
            amount_criteria=amount_criteria,
            category_ids=list(from_category_ids) or None,
            account_ids=list(account_ids) or None,
            apply_to_existing_transactions=apply_to_existing,
            set_merchant_name=set_merchant,
            add_tag_ids=list(tag_ids) or None,
        )
    )
    output_result(result)


@rules.command("delete")
@click.argument("rule_id")
@click.confirmation_option(prompt="Are you sure you want to delete this transaction rule?")
@require_mutations
def rules_delete(rule_id: str) -> None:
    """Delete a transaction rule."""
    mm = get_client()
    result = run_async(_delete_transaction_rule(mm, rule_id))
    click.echo(f"Deleted: {result}")


# ============================================================================
# Entry Point
# ============================================================================

if __name__ == "__main__":
    cli()

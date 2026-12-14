"""Create initial admin user with password authentication.

Issue #51: Password + MFA login for initial admin.
Requires Docker API container to be running (reads env vars from it).

Usage:
    cd backend && python -m src.cli.create_admin
    python -m src.cli.create_admin --skip-mcp-json  # skip .mcp.json file write
"""

import argparse
import getpass
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from sqlalchemy import create_engine, func, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from auth.api_keys import APIKeyManager  # noqa: E402
from auth.password import hash_password  # noqa: E402
from auth.password_policy import (  # noqa: E402
    PASSWORD_REQUIREMENT_LINES,
    PasswordPolicyError,
    validate_password_policy,
)
from auth.recovery_codes import issue_codes  # noqa: E402
from auth.totp import generate_totp_secret, get_provisioning_uri, verify_totp  # noqa: E402
from cli import _env_guard  # noqa: E402
from cli.db import get_sync_database_url  # noqa: E402
from models.auth import APIKey, ExternalAPIKey, User, Workspace, WorkspaceMember  # noqa: E402
from utils.datetime import utcnow  # noqa: E402

# Project root for the .mcp.json output (the repo root on host).
# Inside the Docker container this resolves to "/" (WORKDIR=/app, code at
# /app/src/cli/create_admin.py → 4 parents = /), which is not a repo, so
# Docker runs use MCP_JSON_DIR or the smart fallback in
# _resolve_mcp_json_path() below.
_project_root = Path(__file__).parent.parent.parent.parent


def _resolve_mcp_json_path() -> Path | None:
    """Resolve the .mcp.json output path.

    Priority:
    1. MCP_JSON_DIR env var (explicit operator override)
    2. _project_root if it looks like a real repo (has pyproject.toml or .git)
    3. $HOME if HOME is set and writable
    4. cwd if writable
    5. None → caller should skip and print fallback config to stdout
    """
    if env_dir := os.environ.get("MCP_JSON_DIR"):
        return Path(env_dir) / ".mcp.json"

    # On host, _project_root is the repo root (has .git, and backend/pyproject.toml
    # one level down). In Docker it resolves to "/" which has neither → fall through.
    # Repo root does NOT have a top-level pyproject.toml (it lives under backend/),
    # so .git is the authoritative marker; pyproject.toml is kept only for worktree
    # / submodule edge cases where .git may be a file or absent.
    if (_project_root / ".git").exists() or (_project_root / "pyproject.toml").exists():
        return _project_root / ".mcp.json"

    candidates: list[Path] = []
    if home := os.environ.get("HOME"):
        candidates.append(Path(home))
    candidates.append(Path.cwd())

    for candidate in candidates:
        # W_OK alone is insufficient: a directory needs X_OK to traverse into it,
        # and a non-directory path that happens to be writable would still fail
        # on write_text(). Require both is_dir() and W_OK | X_OK.
        if candidate.is_dir() and os.access(candidate, os.W_OK | os.X_OK):
            return candidate / ".mcp.json"

    return None


def _leftover_owned_workspaces(db: Session, user_id: str) -> int:
    """How many workspaces, soft-deleted ones included, still name ``user_id``
    as their owner although no such account exists (#2406).

    The admin's user_id is derived from its login ID, so a new admin with a
    deleted one's login ID would silently own whatever that deletion left
    behind (``owner_user_id`` has no foreign key)."""
    return (
        db.execute(
            select(func.count())
            .select_from(Workspace)
            .where(
                Workspace.owner_user_id == user_id,
                ~select(User.id).where(User.user_id == user_id).exists(),
            )
        ).scalar()
        or 0
    )


def _create_workspace(db: Session, user_id: str) -> Workspace:
    """Create personal workspace and membership for admin."""
    workspace = Workspace(
        name="Personal Workspace",
        owner_user_id=user_id,
        plan_name="pro",
    )
    db.add(workspace)
    db.flush()

    member = WorkspaceMember(
        workspace_id=workspace.id,
        user_id=user_id,
        role="owner",
    )
    db.add(member)
    db.flush()
    return workspace


def _create_api_key(db: Session, user_id: str, workspace_id) -> str:
    """Create an API key for the admin user scoped to workspace."""
    from utils.encryption import get_encryptor  # noqa: E402

    raw_key = APIKeyManager._generate_key()
    key_hash = APIKeyManager._hash_key(raw_key)
    key_prefix = raw_key[:16]

    encryptor = get_encryptor()
    plaintext_encrypted = encryptor.encrypt(raw_key)

    api_key = APIKey(
        key_hash=key_hash,
        key_prefix=key_prefix,
        name="admin-cli",
        user_id=user_id,
        workspace_id=workspace_id,
        visibility_expires_at=utcnow() + timedelta(minutes=10),
        plaintext_encrypted=plaintext_encrypted,
    )
    db.add(api_key)
    db.flush()
    return raw_key


def _build_mcp_config(api_key: str) -> dict:
    # The API key is workspace-scoped, so the bare /mcp endpoint is enough;
    # /mcp/w/<id> only pins an OAuth connector to one workspace (#1836). The bare
    # URL lists the core tool profile (#1849); ?profile=full lists every tool.
    return {
        "mcpServers": {
            "kagura-memory": {
                "type": "http",
                "url": "http://localhost:8080/mcp",
                "headers": {"Authorization": f"Bearer {api_key}"},
            }
        }
    }


def _write_mcp_json(api_key: str) -> bool:
    """Write .mcp.json. Best-effort: on failure prints config to stdout.

    Returns True if file was written, False if skipped/fell back to stdout.
    Never raises — admin creation has already been committed by the caller.
    """
    mcp_config = _build_mcp_config(api_key)
    mcp_path = _resolve_mcp_json_path()

    if mcp_path is None:
        print("  ⚠ No writable directory found for .mcp.json.")
        _print_mcp_config_fallback(mcp_config)
        return False

    try:
        mcp_path.write_text(json.dumps(mcp_config, indent=2) + "\n")
    except OSError as e:
        print(f"  ⚠ Could not write {mcp_path}: {e}")
        print("    (Admin account was created successfully — this is only the convenience file.)")
        _print_mcp_config_fallback(mcp_config)
        return False

    print(f"  → {mcp_path}")
    return True


def _print_mcp_config_fallback(mcp_config: dict) -> None:
    """Print the .mcp.json content so the operator can copy-paste it manually."""
    print("    Copy the following into a writable .mcp.json location")
    print("    (or set MCP_JSON_DIR and re-run to write it automatically):")
    print("    " + "-" * 60)
    for line in json.dumps(mcp_config, indent=2).splitlines():
        print(f"    {line}")
    print("    " + "-" * 60)


def _configure_embedding_provider(db: Session, user_id: str, workspace_id) -> str | None:
    """Auto-detect and configure embedding provider.

    Priority: OPENAI_API_KEY env → self-hosted backend running → warn.
    Returns provider name or None.
    """
    from utils.encryption import get_encryptor  # noqa: E402

    # 1. Check OPENAI_API_KEY (Docker/env.local first, host env as fallback)
    openai_key = _env_guard.get_env_from_api_container("OPENAI_API_KEY") or os.getenv(
        "OPENAI_API_KEY"
    )
    if openai_key:
        encryptor = get_encryptor()
        ext_key = ExternalAPIKey(
            key_name="OPENAI_API_KEY",
            provider="openai",
            encrypted_value=encryptor.encrypt(openai_key),
            user_id=user_id,
            workspace_id=workspace_id,
            enabled=True,
        )
        db.add(ext_key)
        db.flush()
        return "openai"

    # 2. Check self-hosted backend (OpenAI-compatible /v1/models — Ollama, vLLM)
    self_hosted_url = (
        os.getenv("SELF_HOSTED_BASE_URL")
        or _env_guard.get_env_from_api_container("SELF_HOSTED_BASE_URL")
        or "http://localhost:11434"
    )
    self_hosted_key = os.getenv("SELF_HOSTED_API_KEY") or _env_guard.get_env_from_api_container(
        "SELF_HOSTED_API_KEY"
    )
    from cli._env_probe import probe_self_hosted_available

    if probe_self_hosted_available(self_hosted_url, self_hosted_key):
        return "self_hosted"

    return None


def create_admin(skip_mcp_json: bool = False):
    """Interactive admin user creation."""
    print("=" * 50)
    print("Kagura Memory Cloud - Create Admin")
    print("=" * 50)

    # API_KEY_SECRET first (environment, then the API container), then the
    # settings: they are cached for the process and the encryptor reads the
    # key from them, so the other order would encrypt the admin's API key and
    # TOTP secret with this host's default instead of the API's key (#2239).
    # The settings also run the production secret guard before any DB work.
    settings = _env_guard.require_settings(api_key_secret=_env_guard.require_api_key_secret())
    if not getattr(settings, "password_login_enabled", True):
        # #3162: the CLI still writes the password; the API refuses it.
        print(
            "⚠ PASSWORD_LOGIN_ENABLED=false: this admin cannot sign in with the password"
            " until it is true and the API is restarted."
        )

    engine = create_engine(get_sync_database_url())

    with Session(engine) as db:
        # Check if password admin already exists. ``login_id IS NOT NULL``:
        # an account created by email sign-up (#1734) also has
        # ``auth_method='password'`` and may hold ``role='admin'``, but it is
        # not the CLI admin.
        admin_count = db.execute(
            select(func.count())
            .select_from(User)
            .where(
                User.auth_method == "password",
                User.role == "admin",
                User.login_id.is_not(None),
            )
        ).scalar()
        if admin_count and admin_count > 0:
            print("\n✗ Password admin already exists.")
            print("  To change password:  python -m src.cli.reset_password")
            print("  To delete and redo:  python -m src.cli.delete_admin")
            sys.exit(1)

        # Login ID
        print("\nEnter a login ID (arbitrary string, e.g., 'admin'):")
        login_id = input("  Login ID: ").strip()
        if not login_id or len(login_id) > 255:
            print("✗ Login ID must be 1-255 characters.")
            sys.exit(1)
        leftover = _leftover_owned_workspaces(db, f"local:{login_id}")
        if leftover:
            print(
                f"✗ {leftover} workspace(s) left by a deleted account still name "
                f"local:{login_id} as their owner."
            )
            print("  Choose another login ID, or clean them up first (docs/deployment.md, #2406).")
            sys.exit(1)

        # Password (retry on failure)
        while True:
            print("\nPassword requirements:")
            for line in PASSWORD_REQUIREMENT_LINES:
                print(f"  - {line}")
            password = getpass.getpass("\n  Password: ")

            # The shared policy: composition, UTF-8 (#1718), bcrypt's 72 bytes
            # (#1707) — refused before the confirmation prompt.
            try:
                validate_password_policy(password)
            except PasswordPolicyError as exc:
                print(f"  ✗ {exc} Try again.")
                continue

            password_confirm = getpass.getpass("  Confirm:  ")
            if password != password_confirm:
                print("  ✗ Passwords do not match. Try again.")
                continue

            break

        # MFA (default: on)
        totp_secret = None
        totp_enabled = False

        print("\nMFA (TOTP) is recommended for admin accounts.")
        mfa_choice = input("  Enable MFA? [Y/n]: ").strip().lower()

        if mfa_choice != "n":
            totp_secret = generate_totp_secret()
            uri = get_provisioning_uri(totp_secret, login_id)

            print(f"\n  Scan this URI with your authenticator app:\n  {uri}")

            try:
                import qrcode
                import qrcode.constants

                qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_L)
                qr.add_data(uri)
                qr.make(fit=True)
                qr.print_ascii(invert=True)
            except ImportError:
                print("  (Install 'qrcode' package to display QR code in terminal)")

            verify_code = input("\n  Enter 6-digit code to verify: ").strip()

            if not verify_totp(totp_secret, verify_code):
                print("✗ Invalid code. MFA setup aborted. You can enable MFA later.")
                totp_secret = None
            else:
                totp_enabled = True
                print("  ✓ MFA verified!")

                from utils.encryption import get_encryptor  # noqa: E402

                totp_secret = get_encryptor().encrypt(totp_secret)

        admin = User(
            login_id=login_id,
            email=f"{login_id}@local",
            user_id=f"local:{login_id}",
            name=login_id,
            role="admin",
            auth_method="password",
            password_hash=hash_password(password),
            totp_secret=totp_secret,
            totp_enabled=totp_enabled,
            is_initial_admin=(admin_count == 0),
            last_login_at=utcnow(),
            # #2803: a local admin created from the shell.
            admitted_via="admin_cli",
        )
        recovery_codes = []
        if totp_enabled:
            recovery_codes, admin.totp_recovery_hashes = issue_codes()
        db.add(admin)
        db.flush()

        # Create workspace
        print("\n==> Creating workspace...")
        workspace = _create_workspace(db, admin.user_id)
        admin.current_workspace_id = workspace.id
        print(f"  Workspace: {workspace.name} ({workspace.id})")

        # Generate API key (scoped to workspace)
        print("\n==> Generating API key...")
        api_key = _create_api_key(db, admin.user_id, workspace.id)
        print(f"  API Key: {api_key}")

        # Auto-configure embedding provider
        print("\n==> Configuring embedding provider...")
        provider = _configure_embedding_provider(db, admin.user_id, workspace.id)
        if provider == "openai":
            print("  ✓ OpenAI API key registered for workspace")
        elif provider == "self_hosted":
            print(
                "  ✓ Self-hosted backend detected — set EMBEDDING_PROVIDER=self_hosted "
                "in .env.local"
            )
        else:
            print("  ⚠ No embedding provider found.")
            print(
                "    Set OPENAI_API_KEY in .env.local, or start a self-hosted backend (e.g. Ollama)."
            )
            print("    Memory features (remember/recall) require an embedding provider.")

        # Commit BEFORE any best-effort file writes so a PermissionError
        # on .mcp.json can never roll back admin / workspace / API key.
        db.commit()

        if recovery_codes:
            print("Save these single-use MFA recovery codes now:")
            print("\n".join(recovery_codes))

        # Best-effort .mcp.json write (never raises — falls back to stdout).
        mcp_written = False
        if skip_mcp_json:
            print("\n==> Skipping .mcp.json (--skip-mcp-json)")
            _print_mcp_config_fallback(_build_mcp_config(api_key))
        else:
            print("\n==> Writing .mcp.json...")
            mcp_written = _write_mcp_json(api_key)

        print("\n" + "=" * 50)
        print("✓ Admin setup complete!")
        print(f"  Login ID:     {login_id}")
        print(f"  MFA:          {'enabled' if totp_enabled else 'disabled'}")
        print(f"  Workspace ID: {workspace.id}")
        print(f"  API Key:      {api_key}")
        print("  MCP URL:      http://localhost:8080/mcp  (core tools; ?profile=full for all)")
        print(f"  MCP:          {'.mcp.json written' if mcp_written else 'config printed above'}")
        print("  Login:        http://localhost:3000/login")
        print("=" * 50)

    engine.dispose()


def _main() -> None:
    parser = argparse.ArgumentParser(
        prog="create_admin",
        description="Create initial admin user for Kagura Memory Cloud.",
    )
    parser.add_argument(
        "--skip-mcp-json",
        action="store_true",
        help="Skip writing .mcp.json file (useful in Docker/CI). "
        "The config is printed to stdout so it can be copied manually.",
    )
    args = parser.parse_args()
    create_admin(skip_mcp_json=args.skip_mcp_json)


if __name__ == "__main__":
    _main()

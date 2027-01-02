"""OAuth2 authentication manager for Google services"""

import json
import logging
import os
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

from cryptography.fernet import Fernet
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow, InstalledAppFlow

from auth import oauth_endpoints
from auth.config import AuthConfig
from auth.exceptions import (
    InvalidCredentialsError,
    NotAuthenticatedError,
    TokenRefreshError,
)
from config.host_profile_google import ProfileGoogleClient
from utils.datetime import utcnow

logger = logging.getLogger(__name__)


# The claims request for ``auth_time`` (#1818). ``essential`` per OIDC Core 5.5.
_AUTH_TIME_CLAIMS = json.dumps(
    {"id_token": {"auth_time": {"essential": True}}}, separators=(",", ":")
)


_CERT_FETCH_TIMEOUT_SECONDS = 10
# Per connect / per read of the web-flow requests, not a deadline for the whole
# call: a response that trickles in can still hold the worker thread the
# callback runs them in (#2501) for longer.
_GOOGLE_HTTP_TIMEOUT_SECONDS = 10


def _cert_request(*args: Any, **kwargs: Any) -> Any:
    """Fetch Google's ID-token certificates with a short timeout (#1818).

    The library default is 120 s; a link-proof callback should fail fast (and
    prove nothing) rather than hold a worker that long when Google is slow.
    """
    kwargs.setdefault("timeout", _CERT_FETCH_TIMEOUT_SECONDS)
    return Request()(*args, **kwargs)


# A Fernet key is 32 bytes, url-safe base64: 44 characters on disk.
_FERNET_KEY_LENGTH = 44
# How long a reader waits for a key file that another process is still writing.
_KEY_WAIT_SECONDS = 2.0
_KEY_POLL_SECONDS = 0.02


def _load_or_create_key(key_file: Path) -> bytes:
    """Return the credential encryption key in ``key_file``, creating it once.

    Every API worker builds an ``OAuth2Manager`` at startup, so on a fresh
    config directory several processes get here at the same moment (#2673).
    The key is written to a temporary file in the same directory and published
    with ``os.link``, which never replaces an existing file: exactly one process
    installs its key and the others read that one, and a crash mid-write leaves
    a stray temporary file, never a partial key file.

    Args:
        key_file: Path of the key file (``<config dir>/.key``).

    Returns:
        The key, checked to be a valid Fernet key.

    Raises:
        ValueError: If the existing file does not hold a valid Fernet key. It
            is not replaced: credentials encrypted with it depend on it.
    """
    try:
        key = _read_key(key_file)
    except FileNotFoundError:
        key = _create_key(key_file)
    try:
        Fernet(key)
    except ValueError as exc:
        raise ValueError(
            f"Encryption key file {key_file} does not hold a valid Fernet key"
        ) from exc
    return key


def _read_key(key_file: Path) -> bytes:
    """Read ``key_file``, waiting briefly while it is shorter than a key.

    A file is only seen partly written on a filesystem without hard links,
    where ``_create_key_exclusive`` writes it in place.
    """
    deadline = time.monotonic() + _KEY_WAIT_SECONDS
    key = key_file.read_bytes()
    while len(key) < _FERNET_KEY_LENGTH and time.monotonic() < deadline:
        time.sleep(_KEY_POLL_SECONDS)
        key = key_file.read_bytes()
    return key


def _create_key(key_file: Path) -> bytes:
    """Generate a key and publish it as ``key_file`` unless another process did."""
    key = Fernet.generate_key()
    # mkstemp creates the file with mode 0o600; the link shares that inode.
    fd, tmp_name = tempfile.mkstemp(dir=key_file.parent, prefix=".key.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as tmp:
            tmp.write(key)
            tmp.flush()
            os.fsync(tmp.fileno())
        try:
            os.link(tmp_name, key_file)
        except FileExistsError:
            return _read_key(key_file)
        except OSError:
            return _create_key_exclusive(key_file, key)
    finally:
        Path(tmp_name).unlink(missing_ok=True)
    logger.info(f"Generated new encryption key: {key_file}")
    return key


def _create_key_exclusive(key_file: Path, key: bytes) -> bytes:
    """Fallback for a filesystem without hard links: create the file with O_EXCL."""
    try:
        fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _read_key(key_file)
    with os.fdopen(fd, "wb") as out:
        out.write(key)
        out.flush()
        os.fsync(out.fileno())
    logger.info(f"Generated new encryption key: {key_file}")
    return key


class OAuth2Manager:
    """OAuth2 authentication manager for Google services

    Handles OAuth2 authentication flow, token management, and secure credential storage.

    Args:
        provider: OAuth2 provider name (default: "google")
        config: Optional AuthConfig instance

    Example:
        >>> auth = OAuth2Manager(provider="google")
        >>> auth.login()  # Opens browser for authentication
        >>> creds = auth.get_credentials()  # Returns valid credentials
        >>> token = auth.get_token()  # Returns access token

    Security:
        - Credentials are encrypted using Fernet (AES-128)
        - Encryption key stored separately with 0o600 permissions
        - Credentials file has 0o600 permissions
        - Automatic token refresh when expired
    """

    SCOPES = {
        "google": [
            "https://www.googleapis.com/auth/generative-language",  # For Gemini API (CLI only)
            "openid",
        ]
    }

    # Web-specific scopes (for web dashboard login)
    WEB_SCOPES = {
        "google": [
            "openid",
            "https://www.googleapis.com/auth/userinfo.email",
            "https://www.googleapis.com/auth/userinfo.profile",
        ]
    }

    def __init__(self, provider: str = "google", config: AuthConfig | None = None):
        """Initialize OAuth2 manager

        Args:
            provider: OAuth2 provider name
            config: Optional authentication configuration
        """
        self.provider = provider
        self.config = config or AuthConfig(provider=provider)

        # Setup configuration directory
        from config.paths import get_config_dir

        self.config_dir = get_config_dir()
        self.config_dir.mkdir(exist_ok=True, parents=True)

        # File paths
        self.creds_file = self.config_dir / "credentials.json.enc"
        self.key_file = self.config_dir / ".key"
        self.client_secrets_file = (
            self.config.client_secrets_path or self.config_dir / "client_secrets.json"
        )

        # Setup encryption
        self._setup_encryption()

        logger.debug(f"Initialized OAuth2Manager for {provider} (config_dir: {self.config_dir})")

    def _setup_encryption(self) -> None:
        """Setup encryption key for credential storage"""
        self.cipher = Fernet(_load_or_create_key(self.key_file))

    def login(self) -> None:
        """Launch browser for OAuth2 authentication

        Raises:
            FileNotFoundError: If client_secrets.json not found
            InvalidCredentialsError: If authentication fails
        """
        if not self.client_secrets_file.exists():
            raise FileNotFoundError(
                f"Client secrets file not found: {self.client_secrets_file}\n\n"
                "Please download client_secrets.json from Google Cloud Console:\n"
                "1. Go to https://console.cloud.google.com/apis/credentials\n"
                "2. Create OAuth 2.0 Client ID (Desktop application)\n"
                "3. Download JSON and save as: {self.client_secrets_file}"
            )

        try:
            logger.info(f"Starting OAuth2 flow for {self.provider}")
            flow = InstalledAppFlow.from_client_secrets_file(
                str(self.client_secrets_file),
                self.config.scopes or self.SCOPES[self.provider],
            )

            # Run local server for OAuth2 callback
            creds_result = flow.run_local_server(port=0)

            # Ensure we have OAuth2 Credentials (not ExternalAccountCredentials)
            if not isinstance(creds_result, Credentials):
                raise InvalidCredentialsError(
                    "Received unexpected credential type from OAuth2 flow"
                )

            # Save encrypted credentials
            self._save_credentials(creds_result)

            logger.info("Authentication successful")
            print("✓ Authentication successful!")
            print(f"✓ Credentials saved to: {self.creds_file}")

        except Exception as e:
            logger.error(f"Authentication failed: {e}")
            raise InvalidCredentialsError(f"Authentication failed: {e}") from e

    def logout(self) -> None:
        """Remove stored credentials

        Raises:
            NotAuthenticatedError: If not authenticated
        """
        if not self.is_authenticated():
            raise NotAuthenticatedError(self.provider)

        logger.info(f"Logging out from {self.provider}")
        self.creds_file.unlink()
        print(f"✓ Logged out from {self.provider}")

    def is_authenticated(self) -> bool:
        """Check if user is authenticated

        Returns:
            True if valid credentials exist
        """
        return self.creds_file.exists()

    def get_credentials(self) -> Credentials:
        """Get valid credentials with automatic refresh

        Returns:
            Valid Google OAuth2 credentials

        Raises:
            NotAuthenticatedError: If not authenticated
            TokenRefreshError: If token refresh fails
        """
        if not self.is_authenticated():
            raise NotAuthenticatedError(self.provider)

        # Load credentials
        creds = self._load_credentials()

        # Refresh if expired
        if hasattr(creds, "expired") and creds.expired and creds.refresh_token:
            try:
                logger.info("Refreshing expired token")
                creds.refresh(Request())
                self._save_credentials(creds)
                logger.debug("Token refreshed successfully")
            except Exception as e:
                logger.error(f"Token refresh failed: {e}")
                raise TokenRefreshError(self.provider, reason=str(e)) from e

        return creds

    def get_token(self) -> str:
        """Get access token for API calls

        Returns:
            Access token string

        Raises:
            NotAuthenticatedError: If not authenticated
            TokenRefreshError: If token refresh fails
        """
        creds = self.get_credentials()
        if not creds.token:
            raise InvalidCredentialsError("No access token available")
        return creds.token

    def _save_credentials(self, creds: Credentials) -> None:
        """Encrypt and save credentials

        Args:
            creds: Google OAuth2 credentials to save
        """
        # Prepare credentials data for encryption
        creds_data = {
            "token": creds.token,
            "refresh_token": creds.refresh_token,
            "token_uri": creds.token_uri,
            "client_id": creds.client_id,
            "client_secret": creds.client_secret,
            "scopes": creds.scopes,
        }

        # Save expiry as ISO format string with timezone
        if creds.expiry:
            # Ensure expiry has timezone info before saving

            expiry_to_save = creds.expiry
            if expiry_to_save.tzinfo is None:
                # If naive, assume UTC
                expiry_to_save = expiry_to_save.replace(tzinfo=UTC)
            creds_data["expiry"] = expiry_to_save.isoformat()
        else:
            creds_data["expiry"] = None

        # Encrypt credentials
        encrypted = self.cipher.encrypt(json.dumps(creds_data).encode())

        # Save with secure permissions
        self.creds_file.write_bytes(encrypted)
        self.creds_file.chmod(0o600)

        logger.debug(f"Credentials saved to {self.creds_file}")

    def _load_credentials(self) -> Credentials:
        """Decrypt and load credentials

        Returns:
            Google OAuth2 credentials

        Raises:
            InvalidCredentialsError: If decryption fails
        """
        try:
            # Decrypt credentials
            encrypted = self.creds_file.read_bytes()
            decrypted = self.cipher.decrypt(encrypted)
            creds_data = json.loads(decrypted)

            # Extract expiry separately (not part of from_authorized_user_info)
            expiry_str = creds_data.pop("expiry", None)

            # Reconstruct Credentials object
            creds = Credentials.from_authorized_user_info(
                creds_data, self.config.scopes or self.SCOPES[self.provider]
            )

            # Restore expiry if it exists
            if expiry_str:
                from datetime import datetime

                # Parse ISO format datetime (preserves timezone from string)
                expiry_dt = datetime.fromisoformat(expiry_str)
                # IMPORTANT: Google auth library's _helpers.utcnow() is timezone-NAIVE
                # We must store expiry as naive UTC datetime to match
                if expiry_dt.tzinfo is not None:
                    # Convert to UTC and make naive
                    expiry_dt = expiry_dt.astimezone(UTC).replace(tzinfo=None)
                # Now expiry_dt is naive UTC datetime, matching Google's expectations
                creds.expiry = expiry_dt

            return creds

        except Exception as e:
            logger.error(f"Failed to load credentials: {e}")
            raise InvalidCredentialsError(f"Failed to decrypt credentials: {e}") from e

    # ========================================================================
    # Web OAuth2 Flow (Issue #650)
    # ========================================================================

    def get_authorization_url_web(
        self,
        redirect_uri: str,
        state: str,
        select_account: bool = False,
        request_auth_time: bool = False,
        client: ProfileGoogleClient | None = None,
    ) -> str:
        """Get OAuth2 authorization URL for Web flow.

        Args:
            redirect_uri: Callback URL (e.g., https://your-domain.com/auth/callback)
            state: CSRF state token
            select_account: Ask Google to show the account chooser (#1488).
            request_auth_time: Ask for the ``auth_time`` claim in the ID token
                (#1818), for a sign-in that proves an account for an identity
                link. Google returns it only to a verified app with Session age
                claims enabled. It does not change the prompt: Google has no
                ``prompt=login`` and does not honour ``max_age``.
            client: The client of an additional host profile; absent: the one
                of the default host (``GOOGLE_CLIENT_ID``).

        Returns:
            Authorization URL to redirect user to

        Example:
            >>> manager = OAuth2Manager()
            >>> url = manager.get_authorization_url_web(
            ...     redirect_uri="https://your-domain.com/auth/callback",
            ...     state="random_csrf_token"
            ... )
        """
        client_id = client.client_id if client else os.getenv("GOOGLE_CLIENT_ID")
        if not client_id:
            raise ValueError("GOOGLE_CLIENT_ID environment variable not set")

        # Use web-specific scopes (openid, email, profile)
        scopes = self.WEB_SCOPES[self.provider]
        scope_str = " ".join(scopes)

        # `prompt=consent` alone re-consents with whoever is ALREADY signed in at
        # Google, with no chooser. For an ordinary login that is what we want.
        #
        # For "add another account" (#1488) it is exactly wrong: a user with one
        # Google session is handed back the identity they already have, the
        # callback re-adds it idempotently, and the switcher still shows a single
        # account. From the UI that is indistinguishable from the feature being
        # broken — which is how it was reported.
        #
        # `select_account` is added rather than substituted: dropping `consent`
        # would stop Google issuing a refresh token, which the manual-refresh
        # flow (#515) depends on. Google accepts a space-separated list.
        prompt = quote("select_account consent") if select_account else "consent"

        auth_url = (
            f"{oauth_endpoints.google_auth_url()}?"
            f"client_id={client_id}&"
            f"redirect_uri={redirect_uri}&"
            f"response_type=code&"
            f"scope={scope_str}&"
            f"state={state}&"
            f"access_type=offline&"
            f"prompt={prompt}"
        )
        if request_auth_time:
            auth_url += f"&claims={quote(_AUTH_TIME_CLAIMS, safe='')}"

        return auth_url

    def exchange_code_web(
        self, code: str, redirect_uri: str, client: ProfileGoogleClient | None = None
    ) -> Credentials:
        """Exchange authorization code for credentials (Web flow).

        Args:
            code: Authorization code from Google
            redirect_uri: Same redirect_uri used in authorization
            client: As for ``get_authorization_url_web``

        Returns:
            Google OAuth2 credentials

        Raises:
            InvalidCredentialsError: If code exchange fails

        Blocking (HTTP to Google's token endpoint): call it off the event loop.
        """
        client_id = client.client_id if client else os.getenv("GOOGLE_CLIENT_ID")
        client_secret = client.client_secret if client else os.getenv("GOOGLE_CLIENT_SECRET")

        if not client_id or not client_secret:
            raise ValueError("GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET required")

        try:
            client_config = {
                "web": {
                    "client_id": client_id,
                    "client_secret": client_secret,
                    # auth_uri is metadata only — Flow.fetch_token uses token_uri,
                    # never auth_uri — so keep the original literal to avoid any
                    # behavior change. Only token_uri is routed through the
                    # resolver (it IS used for the exchange, and is what a mock
                    # IdP must override).
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": oauth_endpoints.google_token_url(),
                    "redirect_uris": [redirect_uri],
                }
            }

            flow = Flow.from_client_config(
                client_config,
                scopes=self.WEB_SCOPES[self.provider],
                redirect_uri=redirect_uri,
            )

            flow.fetch_token(code=code, timeout=_GOOGLE_HTTP_TIMEOUT_SECONDS)
            logger.info("Code exchange successful")
            # Flow.credentials is typed as Credentials | OAuth2Token, but the
            # web flow always populates Credentials after a successful
            # fetch_token. Cast to satisfy the declared return type.
            return cast(Credentials, flow.credentials)

        except Exception as e:
            logger.error(f"Code exchange failed: {e}")
            raise InvalidCredentialsError(f"Code exchange failed: {e}") from e

    def verified_auth_time(self, credentials: Credentials, sub: str) -> datetime | None:
        """When the user last authenticated with Google, from the ID token (#1818).

        The ID token is verified (Google's signature, ``aud`` = our client id,
        ``iss``, ``exp``) and must name ``sub``, the identity userinfo returned.
        Naive UTC like ``utcnow()``. A time up to the verifier's 10-second skew
        ahead of ours reads as now; one further ahead is refused, as the
        session's own check refuses a future time. None when there is no ID
        token, it does not verify, it names another identity, or it carries no
        usable ``auth_time`` — the caller treats all of those as "not proved".
        Blocking (fetches Google's certificates): call it off the event loop.
        """
        from google.oauth2 import id_token as google_id_token

        token = getattr(credentials, "id_token", None)
        client_id = os.getenv("GOOGLE_CLIENT_ID")
        if not token or not client_id:
            return None
        try:
            claims = google_id_token.verify_oauth2_token(
                token, _cert_request, audience=client_id, clock_skew_in_seconds=10
            )
        except Exception as e:
            logger.warning(f"ID token verification failed: {e}")
            return None
        if claims.get("sub") != sub:
            logger.warning("ID token names another identity than userinfo")
            return None
        auth_time = claims.get("auth_time")
        if isinstance(auth_time, bool) or not isinstance(auth_time, int | float):
            return None
        when = datetime.fromtimestamp(auth_time, UTC).replace(tzinfo=None)
        now = utcnow()
        if when > now + timedelta(seconds=10):
            logger.warning("ID token auth_time is ahead of the server clock")
            return None
        return min(when, now)

    def get_user_info_web(self, credentials: Credentials) -> dict[str, Any]:
        """Get user info from Google.

        Args:
            credentials: Google OAuth2 credentials

        Returns:
            User info dict with sub, email, name, picture

        Blocking (HTTP to Google's userinfo endpoint): call it off the event loop.
        """
        import requests

        headers = {"Authorization": f"Bearer {credentials.token}"}
        response = requests.get(
            oauth_endpoints.google_userinfo_url(),
            headers=headers,
            timeout=_GOOGLE_HTTP_TIMEOUT_SECONDS,
        )
        response.raise_for_status()

        return response.json()

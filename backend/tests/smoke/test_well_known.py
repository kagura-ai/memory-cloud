"""Smoke tests for .well-known OAuth2 metadata endpoints.

These endpoints must be publicly accessible (no auth required)
for MCP client discovery.
"""

import pytest
from fastapi.testclient import TestClient

from api.main import app


@pytest.fixture
def client():
    """Create test client without auth overrides."""
    with TestClient(app) as c:
        yield c


class TestWellKnownEndpoints:
    """Test .well-known OAuth2/OIDC metadata endpoints."""

    def test_oauth_protected_resource(self, client):
        """GET /.well-known/oauth-protected-resource returns metadata."""
        response = client.get("/.well-known/oauth-protected-resource")
        assert response.status_code == 200
        data = response.json()
        assert "resource" in data or "issuer" in data

    def test_oauth_protected_resource_honest_fields(self, client):
        """Protected-resource metadata must not advertise misleading optional fields (#993).

        Tokens are opaque (introspection-validated, never signed), so a signing-alg
        list would invite a doomed signature check; and there is no published policy
        document, so resource_policy_uri (which used to point at the Swagger UI) is
        dropped. #1740: the Kagura extension names the Streamable HTTP endpoint
        (``mcp_endpoint``); ``mcp_sse_endpoint`` pointed at the removed SSE
        transport (410 since #248) and is gone.
        """
        data = client.get("/.well-known/oauth-protected-resource").json()
        assert "resource_signing_alg_values_supported" not in data
        assert "resource_policy_uri" not in data
        assert "mcp_sse_endpoint" not in data
        assert data["mcp_endpoint"] == data["resource"]

    def test_device_code_grant_advertised(self, client):
        """Both AS-metadata docs advertise the live device-code grant + endpoint (#993).

        The device flow is wired end-to-end; under-advertising it in a frozen-at-1.0
        metadata doc is a compat trap. RFC 8628 §4 requires the device_authorization
        endpoint to accompany the grant so a client can actually start the flow.
        """
        device_grant = "urn:ietf:params:oauth:grant-type:device_code"
        for endpoint in (
            "/.well-known/openid-configuration",
            "/.well-known/oauth-authorization-server",
        ):
            data = client.get(endpoint).json()
            assert device_grant in data["grant_types_supported"], endpoint
            assert data["device_authorization_endpoint"].endswith(
                "/api/v1/oauth/device/authorize"
            ), endpoint

    def test_oauth_protected_resource_mcp(self, client):
        """GET /.well-known/oauth-protected-resource/mcp returns MCP metadata."""
        response = client.get("/.well-known/oauth-protected-resource/mcp")
        assert response.status_code == 200

    def test_openid_configuration(self, client):
        """GET /.well-known/openid-configuration returns OIDC discovery."""
        response = client.get("/.well-known/openid-configuration")
        assert response.status_code == 200
        data = response.json()
        # Should have standard OIDC fields
        assert "issuer" in data or "authorization_endpoint" in data

    def test_oauth_authorization_server(self, client):
        """GET /.well-known/oauth-authorization-server returns AS metadata."""
        response = client.get("/.well-known/oauth-authorization-server")
        assert response.status_code == 200
        data = response.json()
        assert "issuer" in data or "authorization_endpoint" in data

    def test_revocation_and_introspection_auth_methods(self, client):
        """Both AS-metadata docs advertise the client authentication the
        revocation and introspection endpoints enforce (#1741).

        Introspection needs a confidential client's credentials (RFC 7662
        §2.1), so ``none`` is not offered there; revocation also accepts a
        public client by ``client_id`` (RFC 7009 §2.1).
        """
        for endpoint in (
            "/.well-known/openid-configuration",
            "/.well-known/oauth-authorization-server",
        ):
            data = client.get(endpoint).json()
            assert set(data["introspection_endpoint_auth_methods_supported"]) == {
                "client_secret_basic",
                "client_secret_post",
            }, endpoint
            assert set(data["revocation_endpoint_auth_methods_supported"]) == {
                "none",
                "client_secret_basic",
                "client_secret_post",
            }, endpoint


class TestGoogleConnectedAppsVerification:
    """``/.well-known/google-connected-apps`` serves the console's tokens (#2773)."""

    PATH = "/.well-known/google-connected-apps"

    def test_tokens_are_served_as_json_without_a_redirect(self, client, monkeypatch):
        from config.settings import get_settings

        monkeypatch.setattr(
            get_settings(), "google_connected_apps_verification_tokens", "token-one,token-two"
        )

        response = client.get(self.PATH, follow_redirects=False)

        assert response.status_code == 200
        assert response.headers["content-type"] == "application/json"
        assert response.json() == {"verification_tokens": ["token-one", "token-two"]}

    def test_unset_is_404(self, client, monkeypatch):
        from config.settings import get_settings

        monkeypatch.setattr(get_settings(), "google_connected_apps_verification_tokens", "")

        response = client.get(self.PATH, follow_redirects=False)

        assert response.status_code == 404

    def test_tokens_are_not_logged(self, client, monkeypatch):
        from structlog.testing import capture_logs

        from config.settings import get_settings

        monkeypatch.setattr(
            get_settings(), "google_connected_apps_verification_tokens", "token-not-in-logs"
        )

        with capture_logs() as logs:
            assert client.get(self.PATH).status_code == 200

        assert "token-not-in-logs" not in repr(logs)


class TestMuseChallenge:
    """``/.well-known/muse-challenge/<token>`` serves a configured token (#3335)."""

    TOKEN = "0123456789abcdef" * 4
    PATH = f"/.well-known/muse-challenge/{TOKEN}"

    def test_a_configured_token_is_served_as_plain_text_without_a_redirect(
        self, client, monkeypatch
    ):
        from config.settings import get_settings

        monkeypatch.setattr(get_settings(), "muse_challenge_tokens", f"other-token,{self.TOKEN}")

        response = client.get(self.PATH, follow_redirects=False)

        assert response.status_code == 200
        assert "location" not in response.headers
        assert response.headers["content-type"] == "text/plain; charset=utf-8"
        assert response.text == f"muse-challenge={self.TOKEN}"

    def test_no_credentials_are_needed(self, client, monkeypatch):
        from config.settings import get_settings

        monkeypatch.setattr(get_settings(), "muse_challenge_tokens", self.TOKEN)
        client.cookies.clear()

        response = client.get(self.PATH, headers={"Authorization": ""}, follow_redirects=False)

        assert response.status_code == 200
        assert "www-authenticate" not in response.headers

    def test_another_token_is_404(self, client, monkeypatch):
        from config.settings import get_settings

        monkeypatch.setattr(get_settings(), "muse_challenge_tokens", self.TOKEN)

        response = client.get("/.well-known/muse-challenge/not-configured", follow_redirects=False)

        assert response.status_code == 404
        assert "not-configured" not in response.text

    def test_unset_is_404(self, client, monkeypatch):
        from config.settings import get_settings

        monkeypatch.setattr(get_settings(), "muse_challenge_tokens", "")

        assert client.get(self.PATH, follow_redirects=False).status_code == 404

    @pytest.mark.parametrize("suffix", ["/extra", ".txt"])
    def test_only_the_exact_path_answers(self, client, monkeypatch, suffix):
        from config.settings import get_settings

        monkeypatch.setattr(get_settings(), "muse_challenge_tokens", self.TOKEN)

        response = client.get(self.PATH + suffix, follow_redirects=False)

        assert response.status_code == 404
        assert "location" not in response.headers

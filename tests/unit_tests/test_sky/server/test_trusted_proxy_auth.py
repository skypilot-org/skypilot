"""Tests for the trusted-proxy auth enforcement (in-cluster bypass fix).

When SKYPILOT_SERVER_TRUSTED_PROXY_SECRET is set (the Helm chart sets it
whenever authentication is enforced at the ingress), the API server must:
- reject anonymous requests that did not pass the front proxy (they bypassed
  the ingress, e.g., a pod reaching the ClusterIP Service directly, and were
  previously treated as admin);
- ignore identity headers (X-Auth-Request-Email) on those requests, so they
  cannot mint an identity;
- keep every other path unchanged: anonymous requests presenting the shared
  secret (they passed the ingress, which authenticated them), the server's
  own internal requests, /api/health, and deployments without the env
  var (local servers, built-in auth).
"""

from unittest import mock

import fastapi.testclient
import pytest
import starlette.websockets

from sky.server import constants as server_constants
from sky.server import server
from sky.skylet import constants as skylet_constants
from sky.users import permission

_SECRET = 'a' * 32
_INTERNAL_TOKEN = 'b' * 32


def _async_return(value):

    async def _call(*args, **kwargs):
        del args, kwargs
        return value

    return _call


def _deadline_returning(value):
    """A `call_with_deadline` stub: `value` for every lookup, and an allow for
    the RBAC check."""

    async def _call(fn, *args, **kwargs):
        del args, kwargs
        if getattr(fn, '__name__', None) == 'authorize_endpoint':
            return permission.EndpointAuthorization(blocked=False,
                                                    skip_workspace_check=False)
        return value

    return _call


class TestTrustedProxyAuth:
    """End-to-end middleware behavior with and without the proxy secret."""

    @pytest.fixture
    def client(self):
        return fastapi.testclient.TestClient(server.app)

    @staticmethod
    def _enable_trusted_proxy(monkeypatch, secret=_SECRET):
        monkeypatch.setenv(server_constants.TRUSTED_PROXY_SECRET_ENV_VAR,
                           secret)

    @staticmethod
    def _role(client: fastapi.testclient.TestClient, **kwargs):
        return client.get('/users/role', **kwargs)

    def test_no_secret_legacy_behavior(self, client):
        """Without the env var, anonymous requests are still treated as
        admin."""
        response = self._role(client)
        assert response.status_code == 200
        assert response.json()['role'] == 'admin'

    def test_secret_rejects_anonymous_direct_request(self, client, monkeypatch):
        """Anonymous request without the proxy secret bypassed the ingress."""
        self._enable_trusted_proxy(monkeypatch)
        response = self._role(client)
        assert response.status_code == 401

    def test_secret_ignores_spoofed_identity_header(self, client, monkeypatch):
        """A spoofed identity header must not mint an identity or bypass."""
        self._enable_trusted_proxy(monkeypatch)
        response = self._role(
            client, headers={'X-Auth-Request-Email': 'evil@attacker.test'})
        assert response.status_code == 401

    def test_secret_wrong_value_rejected(self, client, monkeypatch):
        self._enable_trusted_proxy(monkeypatch)
        response = self._role(
            client,
            headers={server_constants.TRUSTED_PROXY_AUTH_HEADER: 'b' * 32})
        assert response.status_code == 401

    def test_secret_matching_header_keeps_legacy_semantics(
            self, client, monkeypatch):
        """Requests that passed the ingress (secret matches) behave as
        before."""
        self._enable_trusted_proxy(monkeypatch)
        headers = {server_constants.TRUSTED_PROXY_AUTH_HEADER: _SECRET}
        response = self._role(client, headers=headers)
        assert response.status_code == 200
        assert response.json()['role'] == 'admin'

    def test_health_stays_reachable_anonymously(self, client, monkeypatch):
        self._enable_trusted_proxy(monkeypatch)
        response = client.get('/api/health')
        assert response.status_code == 200

    @staticmethod
    def _loopback_client(monkeypatch):
        monkeypatch.setenv(skylet_constants.ENV_VAR_INTERNAL_AUTH_TOKEN,
                           _INTERNAL_TOKEN)
        monkeypatch.delenv(skylet_constants.ENV_VAR_SERVER_LOCAL_ONLY,
                           raising=False)
        return fastapi.testclient.TestClient(server.app,
                                             client=('127.0.0.1', 50000))

    def test_internal_requests_allowed(self, monkeypatch):
        """The server's own internal requests keep legacy behavior."""
        self._enable_trusted_proxy(monkeypatch)
        client = self._loopback_client(monkeypatch)
        response = self._role(
            client,
            headers={server_constants.INTERNAL_AUTH_HEADER: _INTERNAL_TOKEN})
        assert response.status_code == 200
        assert response.json()['role'] == 'admin'

    def test_loopback_without_internal_token_rejected(self, monkeypatch):
        """A loopback peer without the internal token (kubectl port-forward,
        a sidecar) is not trusted: no anonymous access, and its identity
        header does not mint a user."""
        self._enable_trusted_proxy(monkeypatch)
        client = self._loopback_client(monkeypatch)
        assert self._role(client).status_code == 401
        response = self._role(client,
                              headers={'X-Auth-Request-Email': 'bob@x.test'})
        assert response.status_code == 401

    def test_proxy_verified_identity_header_mints_user(self, client,
                                                       monkeypatch):
        """With the secret verified, the identity header is honored as
        before.

        The header is trusted only because the request proved it passed the
        front proxy; overwriting the client-supplied value is the ingress's
        job (auth-response-headers in oauth2-proxy mode, header clearing in
        basic auth mode).
        """
        self._enable_trusted_proxy(monkeypatch)
        # AuthProxyMiddleware offloads the user upsert through db_lookup;
        # newly_added=False means the role was seeded before.
        monkeypatch.setattr(server.db_lookup, 'call_with_deadline',
                            _deadline_returning(False))
        monkeypatch.setattr(server.db_lookup,
                            'ensure_role_for_authenticated_user',
                            _async_return(None))
        monkeypatch.setattr(server.permission.permission_service,
                            'get_user_roles', lambda user_id: ['admin'])
        headers = {
            server_constants.TRUSTED_PROXY_AUTH_HEADER: _SECRET,
            'X-Auth-Request-Email': 'user@company.test',
        }
        response = self._role(client, headers=headers)
        assert response.status_code == 200
        body = response.json()
        assert body['name'] == 'user@company.test'
        assert body['role'] == 'admin'

    def test_spoofed_identity_without_secret_env(self, client, monkeypatch):
        """Legacy mode (no env var): the header still mints an identity.

        Documents the unchanged behavior for deployments that did not opt
        into the trusted-proxy enforcement (local servers, built-in auth).
        """
        monkeypatch.delenv(server_constants.TRUSTED_PROXY_SECRET_ENV_VAR,
                           raising=False)
        monkeypatch.setattr(server.db_lookup, 'call_with_deadline',
                            _deadline_returning(False))
        monkeypatch.setattr(server.db_lookup,
                            'ensure_role_for_authenticated_user',
                            _async_return(None))
        monkeypatch.setattr(server.permission.permission_service,
                            'get_user_roles', lambda user_id: ['admin'])
        response = self._role(client,
                              headers={'X-Auth-Request-Email': 'x@y.test'})
        assert response.status_code == 200
        assert response.json()['name'] == 'x@y.test'

    def test_service_account_token_bypasses_proxy_check(self, client,
                                                        monkeypatch):
        """A direct request with a valid service account token still works.

        Programmatic clients reach the API server without the ingress secret;
        the check must run after BearerTokenMiddleware so the authenticated
        principal is seen. Fails if the middleware order regresses.
        """
        self._enable_trusted_proxy(monkeypatch)

        # Accept the token without a real signing secret or database: the
        # point is the middleware order, not token verification.
        monkeypatch.setenv(server.constants.ENV_VAR_ENABLE_SERVICE_ACCOUNTS,
                           'true')
        service = server.token_service.token_service
        monkeypatch.setattr(service, 'secret_loaded', lambda: True)
        monkeypatch.setattr(
            service, 'verify_token', lambda token: {
                'sub': 'sa-123',
                'name': 'ci-bot',
                'token_id': 'tok-1'
            })
        monkeypatch.setattr(
            server.sa_token_cache, 'get', lambda token_hash: ({
                'token_id': 'tok-1',
                'expires_at': None,
                'last_used_at': 2**40,
            }, server.models.User(id='sa-123', name='ci-bot')))
        monkeypatch.setattr(server.permission.permission_service,
                            'get_user_roles', lambda user_id: ['user'])
        monkeypatch.setattr(
            server.permission.permission_service, 'authorize_endpoint',
            lambda *args, **kwargs: permission.EndpointAuthorization(
                blocked=False, skip_workspace_check=False))
        response = self._role(client,
                              headers={'Authorization': 'Bearer sky_token'})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body['id'] == 'sa-123'
        assert body['name'] == 'ci-bot'

    def test_websocket_handshake_rejected_without_secret(
            self, client, monkeypatch):
        """WebSocket endpoints (e.g., the SSH proxy) are enforced too."""
        self._enable_trusted_proxy(monkeypatch)
        with pytest.raises(starlette.websockets.WebSocketDisconnect) as exc:
            with client.websocket_connect(
                    '/kubernetes-pod-ssh-proxy?cluster_name=c') as ws:
                ws.receive_bytes()
        assert exc.value.code == 4401

    def test_websocket_handshake_with_secret_passes_check(
            self, client, monkeypatch):
        """A handshake presenting the secret reaches the endpoint handler."""
        self._enable_trusted_proxy(monkeypatch)

        async def _close_and_stop(websocket, *args):
            del args  # cluster_name, cloud
            await websocket.close(code=1000)
            return None

        reached = mock.AsyncMock(side_effect=_close_and_stop)
        monkeypatch.setattr(server, '_validate_cluster_for_ssh_proxy_ws',
                            reached)
        headers = {server_constants.TRUSTED_PROXY_AUTH_HEADER: _SECRET}
        with pytest.raises(starlette.websockets.WebSocketDisconnect) as exc:
            with client.websocket_connect(
                    '/kubernetes-pod-ssh-proxy?cluster_name=c',
                    headers=headers) as ws:
                ws.receive_bytes()
        # The handler ran (proving the middleware let the request through)
        # and the stubbed lookup closed the connection normally.
        reached.assert_awaited_once()
        assert exc.value.code == 1000

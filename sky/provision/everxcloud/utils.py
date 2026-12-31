"""EverXCloud API client and helpers.

EverXCloud (https://everxcloud.ai) exposes a small REST API. Every response is
wrapped in an envelope: ``{"success": true, "data": ...}`` or
``{"success": false, "error": {"code", "message", "request_id"}}``. Prices are
integer micro-dollars (1 USD = 1_000_000).
"""
import base64
import os
import time
import typing
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sky import sky_logging
from sky.adaptors import common as adaptors_common
from sky.utils import common_utils

if typing.TYPE_CHECKING:
    import requests
else:
    requests = adaptors_common.LazyImport('requests')

logger = sky_logging.init_logger(__name__)

API_ENDPOINT = 'https://api.everxcloud.ai'
API_KEY_ENV_VAR = 'EVERXCLOUD_API_KEY'
API_KEY_PATH = '~/.everxcloud/api_key'
DEFAULT_TEMPLATE_ID = 'ubuntu-cuda'
# Instance names are limited to 60 characters by the API.
MAX_INSTANCE_NAME_LENGTH = 60
# The CDN in front of the API rejects the default urllib user agent, so every
# request identifies itself.
USER_AGENT = 'skypilot/everxcloud'
_REQUEST_TIMEOUT_SECONDS = 30
_MAX_RETRIES = 3
_PAGE_SIZE = 100

# The EverXCloud instance is an unprivileged container (user `ubuntu`) without
# a `sudo` binary, on purpose. SkyPilot's runtime setup wraps a few commands
# in `sudo`. This installs a minimal `sudo` in ~/.local/bin that runs the
# command as the current user, so that those commands work when they do not
# actually need root and fail loudly (with their own error) when they do. It is
# a no-op when a working `sudo` is already available.
_SUDO_SHIM = r"""#!/bin/sh
# Installed by SkyPilot: this host has no privilege escalation, so run the
# command as the current user.
while [ $# -gt 0 ]; do
  case "$1" in
    --) shift; break ;;
    -u|-g|-U|-h|-p|-C|-r|-t|-T|-D|-R) shift 2 ;;
    -k|-K|-v) exit 0 ;;
    -*) shift ;;
    *) break ;;
  esac
done
[ $# -gt 0 ] || exit 0
exec env "$@"
"""
_SUDO_SHIM_B64 = base64.b64encode(_SUDO_SHIM.encode()).decode()
_PATH_LINE = 'export PATH="$HOME/.local/bin:$PATH"'
SUDO_SHIM_INSTALL_CMD = (
    'if [ "$(id -u)" != 0 ] && ! sudo -n true >/dev/null 2>&1; then '
    'mkdir -p ~/.local/bin && '
    f'echo {_SUDO_SHIM_B64} | base64 -d > ~/.local/bin/sudo && '
    'chmod +x ~/.local/bin/sudo && '
    f'for f in ~/.profile ~/.bashrc; do '
    f'grep -qF \'{_PATH_LINE}\' $f 2>/dev/null || '
    f'{{ {{ echo \'{_PATH_LINE}\'; cat $f 2>/dev/null; }} > $f.skytmp && '
    f'mv $f.skytmp $f; }}; done; '
    f'{_PATH_LINE}; fi;')


class EverXCloudError(Exception):
    """An error returned by the EverXCloud API."""

    def __init__(self,
                 message: str,
                 code: Optional[str] = None,
                 status: Optional[int] = None,
                 request_id: Optional[str] = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.request_id = request_id

    def __str__(self) -> str:
        parts = [self.message]
        if self.code:
            parts.append(f'code={self.code}')
        if self.status:
            parts.append(f'http={self.status}')
        if self.request_id:
            parts.append(f'request_id={self.request_id}')
        return ' '.join([parts[0]] + [f'({p})' for p in parts[1:]])


def read_api_key() -> Optional[str]:
    """Returns the API key from $EVERXCLOUD_API_KEY or ~/.everxcloud/api_key."""
    key = os.environ.get(API_KEY_ENV_VAR, '').strip()
    if key:
        return key
    path = os.path.expanduser(API_KEY_PATH)
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return f.read().strip() or None
    except OSError:
        return None


def make_instance_type(gpu_model: str, gpu_count: int) -> str:
    """One SkyPilot instance type per (gpu_model, gpu_count)."""
    return f'{gpu_model}_{gpu_count}x'


def parse_instance_type(instance_type: str) -> Tuple[str, int]:
    """Inverse of make_instance_type."""
    gpu_model, sep, count = instance_type.rpartition('_')
    if not sep or not gpu_model or not count.endswith(
            'x') or not count[:-1].isdigit():
        raise ValueError(f'Invalid EverXCloud instance type: {instance_type!r}')
    return gpu_model, int(count[:-1])


def select_offer(offers: List[Dict[str, Any]],
                 *,
                 gpu_model: str,
                 gpu_count: int,
                 region: str,
                 use_spot: bool,
                 template_id: Optional[str],
                 max_hourly_price_micro: Optional[int] = None,
                 min_disk_gb: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Returns the cheapest available offer matching the request, or None.

    `max_hourly_price_micro` is the user's `max_hourly_cost` and
    `min_disk_gb` an explicitly requested `disk_size`: offers above the
    budget or with a smaller (or unknown) disk are skipped.
    """
    candidates = []
    for offer in offers:
        if offer.get('gpu_model') != gpu_model:
            continue
        if offer.get('gpu_count') != gpu_count:
            continue
        if offer.get('region') != region:
            continue
        if offer.get('currency', 'USD') != 'USD':
            continue
        if offer.get('availability', 'available') != 'available':
            continue
        if bool(offer.get('interruptible')) != use_spot:
            continue
        if (max_hourly_price_micro is not None and
                offer.get('hourly_price_micro', 0) > max_hourly_price_micro):
            continue
        if min_disk_gb is not None and (offer.get('disk_gb') or
                                        0) < min_disk_gb:
            continue
        templates = offer.get('template_ids')
        if template_id is not None and templates and (template_id
                                                      not in templates):
            continue
        candidates.append(offer)
    if not candidates:
        return None
    return min(candidates, key=lambda o: o['hourly_price_micro'])


class EverXCloudClient:
    """Thin client over the EverXCloud REST API."""

    def __init__(self, api_key: Optional[str] = None) -> None:
        self._api_key = api_key if api_key is not None else read_api_key()
        if not self._api_key:
            raise EverXCloudError(
                'EverXCloud API key not found. Set $EVERXCLOUD_API_KEY or '
                f'save it to {API_KEY_PATH}.')

    def _headers(self, idempotency_key: Optional[str]) -> Dict[str, str]:
        headers = {
            'Authorization': f'Bearer {self._api_key}',
            'User-Agent': USER_AGENT,
            'Accept': 'application/json',
        }
        if idempotency_key is not None:
            headers['Idempotency-Key'] = idempotency_key
        return headers

    def _request_full(self,
                      method: str,
                      path: str,
                      *,
                      params: Optional[Dict[str, Any]] = None,
                      body: Optional[Dict[str, Any]] = None,
                      idempotency_key: Optional[str] = None) -> Dict[str, Any]:
        """Returns the whole response envelope."""
        if method in ('POST', 'DELETE') and idempotency_key is None:
            idempotency_key = str(uuid.uuid4())
        headers = self._headers(idempotency_key)
        last_error: Optional[Exception] = None
        for attempt in range(_MAX_RETRIES):
            try:
                resp = requests.request(method,
                                        f'{API_ENDPOINT}{path}',
                                        headers=headers,
                                        params=params,
                                        json=body,
                                        timeout=_REQUEST_TIMEOUT_SECONDS)
            except requests.exceptions.RequestException as e:
                last_error = EverXCloudError(
                    f'{method} {path} failed: {type(e).__name__}')
                time.sleep(2**attempt)
                continue
            if resp.status_code in (429, 502, 503,
                                    504) and (attempt < _MAX_RETRIES - 1):
                time.sleep(2**attempt)
                continue
            try:
                payload = resp.json()
            except ValueError:
                payload = {}
            if resp.status_code >= 400 or not payload.get('success', True):
                err = payload.get('error') or {}
                raise EverXCloudError(err.get('message') or
                                      f'{method} {path} failed',
                                      code=err.get('code'),
                                      status=resp.status_code,
                                      request_id=err.get('request_id'))
            return payload
        assert last_error is not None
        raise last_error

    def _request(self, *args: Any, **kwargs: Any) -> Any:
        return self._request_full(*args, **kwargs).get('data')

    def _paginate(self, path: str, params: Dict[str, Any]) -> List[Any]:
        items: List[Any] = []
        params = dict(params, limit=_PAGE_SIZE)
        while True:
            payload = self._request_full('GET', path, params=params)
            items.extend(payload.get('data') or [])
            cursor = (payload.get('meta') or {}).get('next_cursor')
            if not cursor:
                return items
            params['cursor'] = cursor

    # SSH keys
    def list_ssh_keys(self) -> List[Dict[str, Any]]:
        return self._request('GET', '/v1/ssh-keys') or []

    def create_ssh_key(self, name: str, public_key: str) -> Dict[str, Any]:
        return self._request('POST',
                             '/v1/ssh-keys',
                             body={
                                 'name': name,
                                 'public_key': public_key
                             })

    # Offers and instances
    def list_offers(self, gpu_model: str, gpu_count: int,
                    region: str) -> List[Dict[str, Any]]:
        return self._paginate(
            '/v1/offers', {
                'currency': 'USD',
                'available_now': 'true',
                'gpu_model': gpu_model,
                'gpu_count': gpu_count,
                'region': region,
            })

    def create_instance(
            self,
            body: Dict[str, Any],
            idempotency_key: Optional[str] = None) -> Dict[str, Any]:
        return self._request('POST',
                             '/v1/instances',
                             body=body,
                             idempotency_key=idempotency_key)

    def get_instance(self, instance_id: str) -> Dict[str, Any]:
        return self._request('GET', f'/v1/instances/{instance_id}')

    def delete_instance(self, instance_id: str) -> Any:
        return self._request('DELETE', f'/v1/instances/{instance_id}')

    def list_instances_by_name_prefix(self,
                                      name_prefix: str) -> List[Dict[str, Any]]:
        """Lists the instances whose name starts with `name_prefix`.

        The server filters on `name_prefix`; older servers ignore the
        parameter, so the result is filtered again on the client.
        """
        instances = self._paginate('/v1/instances',
                                   {'name_prefix': name_prefix})
        return [
            i for i in instances
            if (i.get('name') or '').startswith(name_prefix)
        ]

    def verify_credentials(self) -> None:
        """Raises EverXCloudError if the API key is not accepted."""
        self._request('GET', '/v1/ssh-keys')

    def get_organization_id(self) -> Optional[str]:
        """Returns the id of the organization that owns the API key."""
        me = self._request('GET', '/v1/me') or {}
        return me.get('organization_id')


def get_client() -> EverXCloudClient:
    return EverXCloudClient()


def ensure_ssh_key(public_key: str,
                   client: Optional[EverXCloudClient] = None) -> str:
    """Registers `public_key` on the account if needed; returns its id."""
    client = client or get_client()
    key_body = ' '.join(public_key.split()[:2])
    for key in client.list_ssh_keys():
        if ' '.join((key.get('public_key') or '').split()[:2]) == key_body:
            return key['id']
    name = f'skypilot-{common_utils.get_user_hash()[:8]}'
    return client.create_ssh_key(name, public_key.strip())['id']

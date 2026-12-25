"""Fluence adaptor: credentials and a small client for the GPU API (v3)."""

import os
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

DEFAULT_API_URL = 'https://api.fluence.dev'
API_KEY_PATH = '~/.fluence/api_key'
API_KEY_ENV_VAR = 'FLUENCE_API_KEY'
API_URL_ENV_VAR = 'FLUENCE_API_URL'

_GPU_API_PREFIX = '/v3/gpu'
_REQUEST_TIMEOUT_SECONDS = 30
_MAX_ATTEMPTS = 3
_RETRY_STATUS_CODES = (429, 502, 503, 504)
_PAGE_SIZE = 200


class FluenceAPIError(Exception):
    """An error answer from the Fluence API.

    Attributes:
        status_code: The HTTP status code.
        code: The machine-readable error code of the answer, such as
            `no_offer_matches` or `unauthenticated`.
        message: The human-readable message of the answer.
    """

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(f'{message} (code: {code}, HTTP {status_code})')
        self.status_code = status_code
        self.code = code
        self.message = message


def _read_api_key() -> Optional[str]:
    api_key = os.environ.get(API_KEY_ENV_VAR)
    if api_key and api_key.strip():
        return api_key.strip()
    path = os.path.expanduser(API_KEY_PATH)
    if os.path.exists(path):
        with open(path, 'r', encoding='utf-8') as f:
            api_key = f.read().strip()
        if api_key:
            return api_key
    return None


def get_fluence_configuration() -> Tuple[bool, Optional[str]]:
    """Checks that a Fluence API key is available.

    Returns:
        (True, None) when a key is set in FLUENCE_API_KEY or in
        ~/.fluence/api_key, else (False, a message that says how to set it).
    """
    try:
        if _read_api_key() is not None:
            return True, None
    except (OSError, IOError) as e:
        return False, f'Error reading {API_KEY_PATH}: {e}'
    return False, ('Fluence API key not found. To set it up:\n'
                   '    1. Create an API key with the gpu:read and gpu:write '
                   'scopes in the Fluence console (https://console.fluence.ai).'
                   '\n'
                   '    2. Save it to a file:\n'
                   '        $ mkdir -p ~/.fluence\n'
                   f'        $ echo "<your-api-key>" > {API_KEY_PATH}\n'
                   '        $ chmod 600 ~/.fluence/api_key\n'
                   f'       or export it as {API_KEY_ENV_VAR}.')


class FluenceClient:
    """A minimal client for the Fluence GPU API."""

    def __init__(self,
                 api_key: Optional[str] = None,
                 base_url: Optional[str] = None):
        self._api_key = api_key
        self._base_url = (base_url or os.environ.get(API_URL_ENV_VAR) or
                          DEFAULT_API_URL).rstrip('/')

    def _headers(self,
                 extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        if self._api_key is None:
            self._api_key = _read_api_key()
        headers = {'Accept': 'application/json'}
        if self._api_key is not None:
            headers['X-API-KEY'] = self._api_key
        if extra:
            headers.update(extra)
        return headers

    def _request(self,
                 method: str,
                 path: str,
                 params: Optional[Dict[str, Any]] = None,
                 json_body: Optional[Dict[str, Any]] = None,
                 headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        url = f'{self._base_url}{_GPU_API_PREFIX}{path}'
        for attempt in range(_MAX_ATTEMPTS):
            response = requests.request(method,
                                        url,
                                        params=params,
                                        json=json_body,
                                        headers=self._headers(headers),
                                        timeout=_REQUEST_TIMEOUT_SECONDS)
            if (response.status_code in _RETRY_STATUS_CODES and
                    attempt < _MAX_ATTEMPTS - 1):
                time.sleep(2**attempt)
                continue
            break
        if response.status_code >= 400:
            code, message = 'unknown', response.text[:500]
            try:
                body = response.json()
                code = body.get('code', code)
                message = body.get('error', message)
            except ValueError:
                pass
            raise FluenceAPIError(response.status_code, code, message)
        return response.json()

    def _list_all(self, path: str, params: Dict[str,
                                                Any]) -> List[Dict[str, Any]]:
        """Reads every page of a paginated list endpoint."""
        items: List[Dict[str, Any]] = []
        page = 1
        while True:
            query = dict(params)
            query['page'] = page
            query['perPage'] = _PAGE_SIZE
            answer = self._request('GET', path, params=query)
            items.extend(answer['items'])
            if page >= answer['pagination']['totalPages']:
                return items
            page += 1

    def list_offers(self, **filters: Any) -> List[Dict[str, Any]]:
        """Lists offers; filters are the query parameters of /offers."""
        return self._list_all('/offers', filters)

    def list_instances(self, **filters: Any) -> List[Dict[str, Any]]:
        """Lists the caller's instances; `label` takes `key=value`."""
        return self._list_all('/instances', filters)

    def get_instance(self, instance_id: str) -> Dict[str, Any]:
        return self._request('GET', f'/instances/{instance_id}')

    def create_instance(self, body: Dict[str, Any],
                        idempotency_key: str) -> Dict[str, Any]:
        return self._request('POST',
                             '/instances',
                             json_body=body,
                             headers={'Idempotency-Key': idempotency_key})

    def delete_instance(self, instance_id: str) -> Dict[str, Any]:
        return self._request('DELETE', f'/instances/{instance_id}')

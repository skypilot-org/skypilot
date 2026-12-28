"""Hot Aisle API client."""

import json
import os
import typing
from typing import Any, Dict, List, Optional, Tuple
from urllib import parse

from sky.adaptors import common as adaptors_common
from sky.utils import annotations

if typing.TYPE_CHECKING:
    import requests
else:
    requests = adaptors_common.LazyImport('requests')

DEFAULT_ENDPOINT = 'https://admin.hotaisle.app/api'
HOTAISLE_CONFIG_PATH = '~/.hotaisle/config.json'
HOTAISLE_TOKEN_PATH = '~/.hotaisle/token'
HOTAISLE_API_TOKEN_ENV_VAR = 'HOTAISLE_API_TOKEN'
HOTAISLE_TEAM_ENV_VAR = 'HOTAISLE_TEAM'
HOTAISLE_ENDPOINT_ENV_VAR = 'HOTAISLE_ENDPOINT'


class HotAisleAPIError(Exception):
    """Error raised by the Hot Aisle API."""

    def __init__(self, message: str, code: int = 400):
        self.code = code
        super().__init__(message)


def _read_text(path: str) -> str:
    with open(os.path.expanduser(path), mode='r', encoding='utf-8') as f:
        return f.read().strip()


def _read_config() -> Dict[str, Any]:
    path = os.path.expanduser(HOTAISLE_CONFIG_PATH)
    if not os.path.exists(path):
        return {}
    with open(path, mode='r', encoding='utf-8') as f:
        config = json.load(f)
    if not isinstance(config, dict):
        raise ValueError(f'Expected a JSON object in {HOTAISLE_CONFIG_PATH}.')
    return config


def _credentials(
    config: Dict[str, Any],
    api_token: Optional[str] = None,
    endpoint: Optional[str] = None,
    team: Optional[str] = None,
) -> Tuple[str, str, Optional[str]]:
    token = api_token or config.get('api_token') or config.get('token')
    if not token and os.path.isfile(os.path.expanduser(HOTAISLE_TOKEN_PATH)):
        token = _read_text(HOTAISLE_TOKEN_PATH)
    endpoint = endpoint or config.get('endpoint') or DEFAULT_ENDPOINT
    team = team or config.get('team') or config.get('team_handle')
    return (str(token or '').strip(), str(endpoint).strip().rstrip('/') + '/',
            str(team or '').strip() or None)


def has_mountable_credentials(
        file_mounts: Optional[Dict[str, str]] = None) -> bool:
    """The head's skylet gets the mounted files, not the launch environment."""
    if (file_mounts is not None and HOTAISLE_CONFIG_PATH not in file_mounts and
            HOTAISLE_TOKEN_PATH not in file_mounts):
        return False
    try:
        config = _read_config()
        mounted = _credentials(config)
    except (OSError, ValueError):
        return False
    return bool(mounted[0]) and mounted == _credentials(
        config,
        os.environ.get(HOTAISLE_API_TOKEN_ENV_VAR) or mounted[0],
        os.environ.get(HOTAISLE_ENDPOINT_ENV_VAR),
        os.environ.get(HOTAISLE_TEAM_ENV_VAR))


def get_credential_file_mounts() -> Dict[str, str]:
    mounts = {}
    for path in (HOTAISLE_CONFIG_PATH, HOTAISLE_TOKEN_PATH):
        expanded = os.path.expanduser(path)
        if os.path.exists(expanded):
            mounts[path] = path
    return mounts


def raise_hotaisle_error(response: 'requests.Response') -> None:
    if response.ok:
        return
    status_code = response.status_code
    try:
        response_json = response.json()
        message = (response_json.get('error') or response_json.get('message') or
                   response.text)
    except (ValueError, AttributeError):
        message = response.text
    raise HotAisleAPIError(f'Hot Aisle API error ({status_code}): {message}',
                           code=status_code)


def _quote(value: str) -> str:
    return parse.quote(value, safe='')


def _normalize_authorized_key(key: str) -> List[str]:
    return key.strip().split()[:2]


class HotAisleClient:
    """Hot Aisle API client."""

    def __init__(self,
                 api_token: Optional[str] = None,
                 endpoint: Optional[str] = None,
                 team: Optional[str] = None) -> None:
        api_token = api_token or os.environ.get(HOTAISLE_API_TOKEN_ENV_VAR)
        endpoint = endpoint or os.environ.get(HOTAISLE_ENDPOINT_ENV_VAR)
        team = team or os.environ.get(HOTAISLE_TEAM_ENV_VAR)
        config = {} if api_token and endpoint and team else _read_config()
        self.api_token, self.endpoint, self._team = _credentials(
            config, api_token, endpoint, team)
        if not self.api_token:
            raise HotAisleAPIError(
                'No Hot Aisle API token. Set HOTAISLE_API_TOKEN, '
                f'write it to {HOTAISLE_TOKEN_PATH}, or create '
                f'{HOTAISLE_CONFIG_PATH} with {{"api_token": "..."}}.')
        parsed = parse.urlsplit(self.endpoint)
        if parsed.scheme != 'https' or not parsed.hostname:
            raise HotAisleAPIError('Hot Aisle API endpoint must use HTTPS.')

    @property
    def headers(self) -> Dict[str, str]:
        return {'Authorization': f'Token {self.api_token}'}

    def _request(self, method: str, path: str, **kwargs) -> 'requests.Response':
        response = requests.request(method,
                                    self.endpoint + path.lstrip('/'),
                                    headers=self.headers,
                                    timeout=60,
                                    **kwargs)
        raise_hotaisle_error(response)
        return response

    def get_user(self) -> Dict[str, Any]:
        return self._request('GET', 'user/').json()

    @annotations.lru_cache(scope='request')
    def get_team(self) -> str:
        if self._team is not None:
            return self._team
        handles = []
        for team in self.get_user().get('teams', []):
            if not isinstance(team, dict):
                continue
            handle = team.get('handle')
            if isinstance(handle, str) and handle:
                handles.append(handle)
        if len(handles) == 1:
            self._team = handles[0]
            return self._team
        if not handles:
            raise HotAisleAPIError(
                'No Hot Aisle team is available for this API token.')
        raise HotAisleAPIError(
            'Multiple Hot Aisle teams are available. Set HOTAISLE_TEAM or '
            f'add "team" to {HOTAISLE_CONFIG_PATH}. Available teams: '
            f'{", ".join(handles)}')

    def _team_path(self, suffix: str) -> str:
        return f'teams/{_quote(self.get_team())}/{suffix.lstrip("/")}'

    def list_available_virtual_machines(self) -> List[Dict[str, Any]]:
        return self._request(
            'GET', self._team_path('virtual_machines/available/')).json()

    def list_virtual_machines(self) -> List[Dict[str, Any]]:
        return self._request('GET', self._team_path('virtual_machines/')).json()

    def provision_virtual_machine(
            self,
            specs: Dict[str, Any],
            user_data_url: Optional[str] = None) -> Dict[str, Any]:
        body = dict(specs)
        if user_data_url is not None:
            body['user_data_url'] = user_data_url
        return self._request('POST',
                             self._team_path('virtual_machines/'),
                             json=body).json()

    def get_virtual_machine(self, name: str) -> Dict[str, Any]:
        return self._request(
            'GET', self._team_path(f'virtual_machines/{_quote(name)}/')).json()

    def update_virtual_machine(self, name: str, description: str) -> None:
        self._request('PATCH',
                      self._team_path(f'virtual_machines/{_quote(name)}/'),
                      json={'description': description})

    def delete_virtual_machine(self, name: str, force: bool = True) -> None:
        self._request('DELETE',
                      self._team_path(f'virtual_machines/{_quote(name)}/'),
                      params={'force': force})

    def get_virtual_machine_state(self, name: str) -> str:
        response = self._request(
            'GET',
            self._team_path(f'virtual_machines/{_quote(name)}/state/')).json()
        return response['state']

    def start_virtual_machine(self, name: str) -> None:
        self._request(
            'POST', self._team_path(f'virtual_machines/{_quote(name)}/start/'))

    def shutdown_virtual_machine(self, name: str) -> None:
        self._request(
            'POST',
            self._team_path(f'virtual_machines/{_quote(name)}/shutdown/'))

    def stop_virtual_machine(self, name: str) -> None:
        self._request('POST',
                      self._team_path(f'virtual_machines/{_quote(name)}/stop/'))

    def list_ssh_keys(self) -> List[Dict[str, Any]]:
        return self._request('GET', 'user/ssh_keys/').json()

    def get_or_add_ssh_key(self, authorized_key: str) -> Dict[str, Any]:
        normalized_key = _normalize_authorized_key(authorized_key)
        for key in self.list_ssh_keys():
            existing_key = key.get('authorized_key') or key.get('public_key')
            if (existing_key is not None and
                    _normalize_authorized_key(existing_key) == normalized_key):
                return key
        try:
            return self._request('POST',
                                 'user/ssh_keys/',
                                 json={
                                     'authorized_key': authorized_key
                                 }).json()
        except HotAisleAPIError as e:
            if e.code != 409:
                raise
            for key in self.list_ssh_keys():
                existing_key = key.get('authorized_key') or key.get(
                    'public_key')
                if (existing_key is not None and
                        _normalize_authorized_key(existing_key)
                        == normalized_key):
                    return key
            raise

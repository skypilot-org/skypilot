"""Run:ai REST API client, and the SSH ProxyCommand when run as a script.

Imports nothing from sky: ssh runs this file by path for every connection, and
importing sky would add about a second to each.
"""
import json
import os
import sys
import threading
import time
from typing import Any, Dict, List, Optional

import requests
import yaml

CONFIG_PATH = '~/.runai/sky.yaml'
_TOKEN_CACHE_PATH = '~/.runai/sky_token.json'
# Container port of the WebSocket-to-sshd bridge, exposed as a Connect URL.
SSH_WS_PORT = 8822

_CONNECT_RETRIES = 5


class RunaiError(Exception):
    pass


def load_config() -> Dict[str, Any]:
    with open(os.path.expanduser(CONFIG_PATH), 'r', encoding='utf-8') as f:
        config = yaml.safe_load(f) or {}
    missing = [
        k for k in ('base_url', 'client_id', 'client_secret') if k not in config
    ]
    if missing:
        raise RunaiError(f'{CONFIG_PATH} is missing: {", ".join(missing)}.')
    return config


def _send(method: str, url: str, **kwargs: Any) -> requests.Response:
    """Sends a request, retrying when the control plane drops the connection."""
    # A reset after a write may mean the workspace already exists. Only
    # replay reads, token issuance, or a known pre-send connect timeout.
    replayable = method == 'GET' or url.endswith('/api/v1/token')
    attempts = 12 if method == 'GET' else _CONNECT_RETRIES
    for attempt in range(attempts):
        try:
            return requests.request(method, url, timeout=(10, 60), **kwargs)
        except (requests.ConnectionError, requests.Timeout) as exc:
            if (attempt == attempts - 1 or
                    isinstance(exc, requests.exceptions.SSLError) or
                    not (replayable or
                         isinstance(exc, requests.ConnectTimeout))):
                raise
            time.sleep(min(2**attempt, 8))
    raise AssertionError('unreachable')


def _token(config: Dict[str, Any], refresh: bool = False) -> str:
    cache_path = os.path.expanduser(_TOKEN_CACHE_PATH)
    try:
        with open(cache_path, 'r', encoding='utf-8') as f:
            cached = json.load(f)
        if (not refresh and cached['client_id'] == config['client_id'] and
                cached['expires_at'] > time.time() + 60):
            return cached['token']
    except (OSError, ValueError, KeyError):
        pass
    resp = _send(
        'POST',
        f'{config["base_url"].rstrip("/")}/api/v1/token',
        json={
            'grantType': 'client_credentials',
            # The how-to guide spells it clientId, the API reference
            # clientID.
            'clientId': config['client_id'],
            'clientID': config['client_id'],
            'clientSecret': config['client_secret'],
        })
    if resp.status_code >= 400:
        raise RunaiError(f'Run:ai token request failed: {resp.status_code}')
    data = resp.json()
    fd = os.open(cache_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(
            {
                'client_id': config['client_id'],
                'token': data['accessToken'],
                'expires_at': time.time() + data.get('expiresIn', 0),
            }, f)
    return data['accessToken']


def request(method: str, path: str, **kwargs: Any) -> Any:
    config = load_config()
    for refresh in (False, True):
        token = _token(config, refresh=refresh)
        resp = _send(method,
                     config['base_url'].rstrip('/') + path,
                     headers={'Authorization': f'Bearer {token}'},
                     **kwargs)
        if resp.status_code != 401:
            break
    if resp.status_code >= 400:
        raise RunaiError(f'Run:ai {method} {path} failed: {resp.status_code}')
    return resp.json() if resp.content else None


def list_projects() -> List[Dict[str, Any]]:
    return request('GET', '/api/v1/org-unit/projects',
                   params={'limit': 500})['projects']


def list_workloads(name_prefix: str, project: str) -> List[Dict[str, Any]]:
    """Workloads in the project whose name starts with name_prefix."""
    workloads = request('GET',
                        '/api/v1/workloads',
                        params={
                            'filterBy': f'name=^{name_prefix}',
                            'limit': 500
                        })['workloads']
    return [w for w in workloads if w['projectName'] == project]


def create_workspace(body: Dict[str, Any]) -> None:
    request('POST', '/api/v1/workloads/workspaces', json=body)


def delete_workspace(workload_id: str) -> None:
    request('DELETE', f'/api/v1/workloads/workspaces/{workload_id}')


def pod_ip(workload_id: str) -> Optional[str]:
    pods = request('GET', f'/api/v1/workloads/{workload_id}/pods')['pods']
    ips = [p['ip'] for p in pods if p.get('ip')]
    return ips[-1] if ips else None


def ssh_url(workload: Dict[str, Any]) -> Optional[str]:
    """The workload's Connect URL for the SSH bridge, as a ws(s):// URL."""
    urls = [
        c.get('url')
        for c in workload.get('externalConnections') or []
        if c.get('containerPort') == SSH_WS_PORT
    ] or workload.get('urls') or []
    if not urls or not urls[0]:
        return None
    url = urls[0] if '://' in urls[0] else f'https://{urls[0]}'
    return 'ws' + url[len('http'):]


def main() -> None:
    """ProxyCommand: pipes stdin/stdout to sshd in the named workload."""
    # pylint: disable=import-outside-toplevel
    from websockets.sync.client import connect

    project, name = sys.argv[1], sys.argv[2]
    workloads = [w for w in list_workloads(name, project) if w['name'] == name]
    url = ssh_url(workloads[0]) if workloads else None
    if url is None:
        sys.exit(f'Run:ai workload {name!r} in project {project!r} has no '
                 'SSH connect URL.')
    # Retry the handshake only. Never replay an established SSH stream.
    for attempt in range(_CONNECT_RETRIES):
        try:
            ws = connect(url,
                         additional_headers={
                             'Authorization': f'Bearer {_token(load_config())}'
                         },
                         max_size=None,
                         open_timeout=15)
            break
        except (OSError, EOFError):
            if attempt == _CONNECT_RETRIES - 1:
                raise
            time.sleep(min(2**attempt, 8))
    with ws:

        def _stdin_to_ws() -> None:
            while True:
                data = os.read(0, 65536)
                if not data:
                    break
                ws.send(data)
            ws.close()

        threading.Thread(target=_stdin_to_ws, daemon=True).start()
        for message in ws:
            sys.stdout.buffer.write(message)
            sys.stdout.buffer.flush()


if __name__ == '__main__':
    main()

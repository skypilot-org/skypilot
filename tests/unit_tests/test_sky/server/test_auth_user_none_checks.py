"""Every `auth_user` / `current_user` None check in sky/ is accounted for.

A request without an identity is not always unscoped: on an external proxy
deployment it is held to the anonymous role (sky.server.auth.anonymous). A new
`if auth_user is None: <skip the check>` would let it through as admin, so each
such check must be listed below with why it is safe:

- helper: decides scope through `anonymous.principal` or the anonymous role;
- fail-closed: rejects a request without an identity;
- attribution: only establishes or records who the caller is.
"""
import ast
import pathlib
import re
from typing import Dict, Iterator, Tuple

import sky

_ROOT = pathlib.Path(sky.__file__).parent.parent
_EXCLUDED = ('sky/dashboard/', 'sky/schemas/generated/')

_NONE_CHECK = re.compile(
    r'\b(?:auth_user|current_user)\b\s+is\s+(?:not\s+)?None'
    # Truthiness: `if auth_user`, `if not auth_user`, `} if auth_user else`.
    r'|\bif\s+(?:not\s+)?(?:auth_user|current_user)\b(?!\s*[.(\[])'
    r'|getattr\(\s*[\w.]+\.state\s*,\s*[\'"]auth_user[\'"]\s*,\s*None\s*\)')

_LABELS = ('helper', 'fail-closed', 'attribution')

# (path, enclosing qualified name, stripped line) -> label: reason.
_ALLOWED: Dict[Tuple[str, str, str], str] = {
    ('sky/global_user_state.py', 'get_clusters', 'if current_user is not None else None)'): 'attribution: owner of rows recorded without one',
    ('sky/recipes/server.py', 'list_recipes', '} if auth_user else {}'): 'attribution: the body identity; the worker caps it',
    ('sky/server/auth/anonymous.py', 'principal', "auth_user = getattr(request.state, 'auth_user', None)"): 'helper',
    ('sky/server/auth/anonymous.py', 'principal', 'if auth_user is not None:'): 'helper',
    ('sky/server/auth/anonymous.py', 'role_for', "if (getattr(request.state, 'auth_user', None) is None and"): 'helper',
    ('sky/server/auth/oauth2_proxy.py', 'OAuth2ProxyMiddleware.authenticate', 'if request.state.auth_user is not None:'): 'attribution: already authenticated',
    ('sky/server/auth/oauth2_proxy.py', 'OAuth2ProxyMiddleware._authenticate', 'if not auth_user:'): 'attribution: sets the identity',
    ('sky/server/download_utils.py', 'owner_user_id', 'if request.state.auth_user is not None else user_hash)'): 'helper: an anonymous caller may not name an authenticated user',
    ('sky/server/metrics.py', '_get_user_label', "auth_user = getattr(request.state, 'auth_user', None)"): 'attribution: metric label',
    ('sky/server/metrics.py', '_get_user_label', 'if auth_user is not None and auth_user.name:'): 'attribution: metric label',
    ('sky/server/metrics.py', '_get_auth_source_label', "if getattr(request.state, 'auth_user', None) is not None:"): 'attribution: metric label',
    ('sky/server/metrics.py', '_record_caller_usage', "getattr(request.state, 'auth_user', None))"): 'attribution: usage metric',
    ('sky/server/requests/executor.py', 'stamp_request_body', 'if auth_user is not None:'): 'attribution: stamps the identity and the anonymous role',
    ('sky/server/server.py', 'RBACMiddleware.on_request', 'if auth_user is None:'): 'helper: AnonymousRoleMiddleware checks these requests',
    ('sky/server/server.py', 'BasicAuthMiddleware.on_request', 'if request.state.auth_user is not None:'): 'attribution: already authenticated',
    ('sky/server/server.py', 'BearerTokenMiddleware.on_request', 'if request.state.auth_user is not None:'): 'attribution: already authenticated',
    ('sky/server/server.py', 'TrustedProxyAuthMiddleware.on_request', 'if request.state.auth_user is not None:'): 'fail-closed: the rest is rejected without the proxy secret',
    ('sky/server/server.py', 'AuthProxyMiddleware.on_request', 'count_unusable=request.state.auth_user is None)'): 'attribution: metric',
    ('sky/server/server.py', 'AuthProxyMiddleware.on_request', 'if request.state.auth_user is not None:'): 'attribution: already authenticated',
    ('sky/server/server.py', 'AuthProxyMiddleware.on_request', 'if auth_user is not None:'): 'attribution: sets the identity',
    ('sky/server/server.py', 'enabled_clouds_batch', 'if auth_user is not None and workspace_list:'): 'helper',
    ('sky/server/server.py', '_require_visible_kubernetes_context', 'if auth_user is None or (k8s_context is None and not resolve_current):'): 'helper',
    ('sky/server/server.py', '_require_visible_slurm_cluster', 'if auth_user is None or cluster is None:'): 'helper',
    ('sky/server/server.py', '_scope_accelerator_listing', 'if auth_user is None or body.region_filter is None:'): 'helper',
    ('sky/server/server.py', '_reject_cluster_write_for_unauthorized', 'if auth_user is None or cluster_name is None:'): 'helper',
    ('sky/server/server.py', '_reject_cluster_read_for_unauthorized', 'if auth_user is None:'): 'helper',
    ('sky/server/server.py', 'provision_logs._not_found_unless_readable', 'if auth_user is None or workspace is None:'): 'helper',
    ('sky/server/server.py', '_check_ssh_proxy_ws_permission', 'if auth_user is None:'): 'helper',
    ('sky/server/server.py', '_completion_workspaces_filter', 'if auth_user is None:'): 'helper: callers pass anonymous.principal',
    ('sky/server/server.py', 'complete_storage_name._complete', 'if auth_user is not None:'): 'helper',
    ('sky/users/server.py', 'users', 'if auth_user is not None and not _is_admin('): 'helper',
    ('sky/users/server.py', 'get_current_user_role', 'if auth_user is None:'): 'helper: reports the anonymous role',
    ('sky/users/server.py', 'set_user_preferred_workspace', 'if auth_user is None:'): 'fail-closed',
    ('sky/users/server.py', 'get_user_workspace', 'if auth_user is None:'): 'fail-closed',
    ('sky/users/server.py', 'user_update', 'if current_user is not None:'): 'helper',
    ('sky/users/server.py', 'user_batch_update', 'if current_user is not None:'): 'helper',
    ('sky/users/server.py', 'user_delete', 'if current_user is not None:'): 'helper',
    ('sky/users/server.py', 'get_service_account_tokens', 'if auth_user is None:'): 'fail-closed',
    ('sky/users/server.py', 'create_service_account_token', 'if auth_user is None:'): 'fail-closed',
    ('sky/users/server.py', 'delete_service_account_token', 'if auth_user is None:'): 'fail-closed',
    ('sky/users/server.py', 'get_service_account_role', 'if auth_user is None:'): 'fail-closed',
    ('sky/users/server.py', 'update_service_account_role', 'if auth_user is None:'): 'fail-closed',
    ('sky/users/server.py', 'rotate_service_account_token', 'if auth_user is None:'): 'fail-closed',
    ('sky/volumes/server/server.py', '_check_hostpath_registrable', 'if (auth_user is not None and'): 'helper: callers pass anonymous.principal',
    ('sky/volumes/server/server.py', 'volume_delete', 'if auth_user is not None:'): 'helper',
    ('sky/workspaces/visibility.py', 'scope_for', 'if auth_user is None:'): 'helper: callers pass anonymous.principal',
}


def _qualified_names(tree: ast.AST) -> Dict[int, str]:
    """Line number -> dotted name of the innermost enclosing def/class."""
    names: Dict[int, str] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = prefix
            if isinstance(
                    child,
                (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f'{prefix}.{child.name}' if prefix else child.name
                for line in range(child.lineno, child.end_lineno + 1):
                    names[line] = name
            visit(child, name)

    visit(tree, '')
    return names


def _none_checks() -> Iterator[Tuple[str, str, str]]:
    for path in sorted((_ROOT / 'sky').rglob('*.py')):
        rel = path.relative_to(_ROOT).as_posix()
        if rel.startswith(_EXCLUDED):
            continue
        text = path.read_text(encoding='utf-8')
        if not _NONE_CHECK.search(text):
            continue
        names = _qualified_names(ast.parse(text))
        for lineno, line in enumerate(text.splitlines(), 1):
            code = line.split('#', 1)[0]
            if _NONE_CHECK.search(code):
                yield rel, names.get(lineno, '<module>'), line.strip()


def test_every_none_check_is_accounted_for():
    found = set(_none_checks())
    unlisted = sorted(found - set(_ALLOWED))
    assert not unlisted, (
        'auth_user/current_user None checks not in _ALLOWED; route the scope '
        'through sky.server.auth.anonymous.principal, or list them with a '
        f'label: {unlisted}')
    stale = sorted(set(_ALLOWED) - found)
    assert not stale, f'_ALLOWED entries that no longer match: {stale}'


def test_every_entry_is_labelled():
    for key, reason in _ALLOWED.items():
        assert reason.split(':', 1)[0] in _LABELS, key


def test_the_scan_sees_every_form():
    lines = [
        'if auth_user is None:',
        'if current_user is not None:',
        'if auth_user is None or x:',
        'if auth_user:',
        'if not current_user:',
        "} if auth_user else {}",
        "auth_user = getattr(request.state, 'auth_user', None)",
        "u = getattr(websocket.state, 'auth_user', None)",
    ]
    for line in lines:
        assert _NONE_CHECK.search(line), line
    assert not _NONE_CHECK.search('auth_user=request.state.auth_user,')
    assert not _NONE_CHECK.search('if auth_user.id == x:')

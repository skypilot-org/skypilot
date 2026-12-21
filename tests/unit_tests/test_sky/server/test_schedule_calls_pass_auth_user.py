"""Every request a route schedules runs as the authenticated caller.

Without `auth_user`, the executor takes the caller's identity from the
request body's `env_vars`, which the client writes.
"""
import ast
import pathlib

import sky

_SCHEDULERS = ('schedule_request_async', 'prepare_request_async')


def _unattributed_calls():
    sky_root = pathlib.Path(sky.__file__).parent
    for path in sorted(sky_root.rglob('*.py')):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(
                func, 'id', None)
            if name not in _SCHEDULERS:
                continue
            keywords = {kw.arg: kw.value for kw in node.keywords}
            if 'auth_user' in keywords:
                continue
            system = keywords.get('is_skypilot_system')
            if isinstance(system, ast.Constant) and system.value is True:
                continue
            yield f'{path.relative_to(sky_root.parent)}:{node.lineno}'


def test_scheduled_requests_pass_auth_user():
    unattributed = list(_unattributed_calls())
    assert not unattributed, unattributed

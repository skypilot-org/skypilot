"""Paths of the API reference and the links between its documents.

Every link the reference hands out is a relative reference, so that it still
resolves when a proxy serves the API server under a path prefix and strips the
prefix before forwarding (e.g. the Helm chart's ``ingress.path``).
"""

import posixpath

CATALOG_PATH = '/.well-known/api-catalog'
OPENAPI_PATH = '/api-reference/openapi.json'
GUIDE_PATH = '/api-reference/guide.md'
PAGE_PATH = '/api-reference/'


def relative_ref(target: str, base: str) -> str:
    """The relative reference to path ``target`` from a response for ``base``.

    E.g. ``relative_ref('/.well-known/api-catalog', '/api/health')`` is
    ``'../.well-known/api-catalog'``. A target ending in ``/`` keeps it.
    """
    ref = posixpath.relpath(target, posixpath.dirname(base) or '/')
    if target.endswith('/') and not ref.endswith('/'):
        ref += '/'
    return ref


def catalog_link(base: str) -> str:
    """The RFC 9727 ``Link`` header value to the catalog, for path ``base``."""
    return f'<{relative_ref(CATALOG_PATH, base)}>; rel="api-catalog"'

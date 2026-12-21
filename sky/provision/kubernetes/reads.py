"""Reads of Kubernetes objects, served from a cache or the API server.

Read-only code reads Kubernetes objects through core_api(), apps_api() and
the other read APIs here, which take the kubernetes client's arguments and
return its objects, or through list_objects() and get_object() for objects in
Kubernetes API JSON. A read with Cached(max_age) is served by the registered
ClusterStateSource when it can serve it within max_age, and by the API server
otherwise. A read with FRESH always goes to the API server.

Example:
    from sky.provision.kubernetes import reads

    core = reads.core_api(context, consistency=reads.CACHED)
    pods = core.list_namespaced_pod('default', label_selector='app=web')
    for pod in pods.items:
        ...
"""
from concurrent import futures
import copy
import dataclasses
import json
import os
import threading
import time
import typing
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from urllib import parse

import ijson

from sky import exceptions
from sky import sky_logging
from sky.adaptors import common as adaptors_common
from sky.adaptors import kubernetes
from sky.metrics import utils as metrics_utils
from sky.utils import plugin_extensions

if typing.TYPE_CHECKING:
    from sky.provision.kubernetes import utils as kubernetes_utils
else:
    # utils imports this module.
    kubernetes_utils = adaptors_common.LazyImport(
        'sky.provision.kubernetes.utils')

logger = sky_logging.init_logger(__name__)

SOURCE_CACHE = 'cache'
SOURCE_DIRECT = 'direct'

# Why a read went to the API server, besides the reasons in
# plugin_extensions.cluster_state_source.
REASON_FRESH = 'fresh'
REASON_NO_SOURCE = 'no_source'
# context=None, which the API client resolves in-cluster first; a source
# serves named contexts only.
REASON_UNNAMED_CONTEXT = 'unnamed_context'
# A subresource, e.g. a Deployment's status; a source serves objects only.
REASON_SUBRESOURCE = 'subresource'
# A later page of a list; a source serves whole lists only.
REASON_CONTINUE = 'continue'


@dataclasses.dataclass(frozen=True)
class Resource:
    """A Kubernetes resource type.

    Attributes:
        group: API group; '' for the core group.
        version: API version, e.g. 'v1'.
        plural: Plural resource name, e.g. 'pods'.
        namespaced: Whether objects of this type live in a namespace.
    """
    group: str
    version: str
    plural: str
    namespaced: bool

    @property
    def label(self) -> str:
        return f'{self.plural}.{self.group}' if self.group else self.plural

    def path(self, namespace: Optional[str], name: Optional[str]) -> str:
        if self.group:
            path = f'/apis/{self.group}/{self.version}'
        else:
            path = f'/api/{self.version}'
        if namespace is not None:
            path += f'/namespaces/{parse.quote(namespace, safe="")}'
        path += f'/{self.plural}'
        if name is not None:
            path += f'/{parse.quote(name, safe="")}'
        return path


NODES = Resource(group='', version='v1', plural='nodes', namespaced=False)
PODS = Resource(group='', version='v1', plural='pods', namespaced=True)
EVENTS = Resource(group='', version='v1', plural='events', namespaced=True)
CONFIG_MAPS = Resource(group='',
                       version='v1',
                       plural='configmaps',
                       namespaced=True)
SECRETS = Resource(group='', version='v1', plural='secrets', namespaced=True)
SERVICES = Resource(group='', version='v1', plural='services', namespaced=True)
SERVICE_ACCOUNTS = Resource(group='',
                            version='v1',
                            plural='serviceaccounts',
                            namespaced=True)
PERSISTENT_VOLUME_CLAIMS = Resource(group='',
                                    version='v1',
                                    plural='persistentvolumeclaims',
                                    namespaced=True)
PERSISTENT_VOLUMES = Resource(group='',
                              version='v1',
                              plural='persistentvolumes',
                              namespaced=False)
NAMESPACES = Resource(group='',
                      version='v1',
                      plural='namespaces',
                      namespaced=False)
DEPLOYMENTS = Resource(group='apps',
                       version='v1',
                       plural='deployments',
                       namespaced=True)
DAEMON_SETS = Resource(group='apps',
                       version='v1',
                       plural='daemonsets',
                       namespaced=True)
INGRESSES = Resource(group='networking.k8s.io',
                     version='v1',
                     plural='ingresses',
                     namespaced=True)
INGRESS_CLASSES = Resource(group='networking.k8s.io',
                           version='v1',
                           plural='ingressclasses',
                           namespaced=False)
STORAGE_CLASSES = Resource(group='storage.k8s.io',
                           version='v1',
                           plural='storageclasses',
                           namespaced=False)
RUNTIME_CLASSES = Resource(group='node.k8s.io',
                           version='v1',
                           plural='runtimeclasses',
                           namespaced=False)
ROLES = Resource(group='rbac.authorization.k8s.io',
                 version='v1',
                 plural='roles',
                 namespaced=True)
ROLE_BINDINGS = Resource(group='rbac.authorization.k8s.io',
                         version='v1',
                         plural='rolebindings',
                         namespaced=True)
CLUSTER_ROLES = Resource(group='rbac.authorization.k8s.io',
                         version='v1',
                         plural='clusterroles',
                         namespaced=False)
CLUSTER_ROLE_BINDINGS = Resource(group='rbac.authorization.k8s.io',
                                 version='v1',
                                 plural='clusterrolebindings',
                                 namespaced=False)
ENDPOINTS = Resource(group='',
                     version='v1',
                     plural='endpoints',
                     namespaced=True)
RESOURCE_QUOTAS = Resource(group='',
                           version='v1',
                           plural='resourcequotas',
                           namespaced=True)
STATEFUL_SETS = Resource(group='apps',
                         version='v1',
                         plural='statefulsets',
                         namespaced=True)
REPLICA_SETS = Resource(group='apps',
                        version='v1',
                        plural='replicasets',
                        namespaced=True)
JOBS = Resource(group='batch', version='v1', plural='jobs', namespaced=True)
NETWORK_POLICIES = Resource(group='networking.k8s.io',
                            version='v1',
                            plural='networkpolicies',
                            namespaced=True)
ENDPOINT_SLICES = Resource(group='discovery.k8s.io',
                           version='v1',
                           plural='endpointslices',
                           namespaced=True)
CUSTOM_RESOURCE_DEFINITIONS = Resource(group='apiextensions.k8s.io',
                                       version='v1',
                                       plural='customresourcedefinitions',
                                       namespaced=False)
PRIORITY_CLASSES = Resource(group='scheduling.k8s.io',
                            version='v1',
                            plural='priorityclasses',
                            namespaced=False)
LIMIT_RANGES = Resource(group='',
                        version='v1',
                        plural='limitranges',
                        namespaced=True)
CRON_JOBS = Resource(group='batch',
                     version='v1',
                     plural='cronjobs',
                     namespaced=True)
POD_DISRUPTION_BUDGETS = Resource(group='policy',
                                  version='v1',
                                  plural='poddisruptionbudgets',
                                  namespaced=True)
HORIZONTAL_POD_AUTOSCALERS = Resource(group='autoscaling',
                                      version='v1',
                                      plural='horizontalpodautoscalers',
                                      namespaced=True)

# A connect timeout and a read timeout, or one timeout for the whole request,
# in seconds.
Timeout = Union[float, Tuple[float, float]]
# For reads whose response may be large or slow: the read timeout bounds each
# socket read, not the whole response.
LONG_READ_TIMEOUT: Timeout = (5, 30)


@dataclasses.dataclass(frozen=True)
class Cached:
    """Accept cached objects.

    Attributes:
        max_age: Seconds the cache's watch of the resource may have been
            failing. While the watch is healthy the cache follows the API
            server, so 0 still accepts a cache.
    """
    max_age: float = 60


@dataclasses.dataclass(frozen=True)
class Fresh:
    """Read the API server."""


CACHED: Cached = Cached()
FRESH: Fresh = Fresh()

Consistency = Union[Cached, Fresh]

# Bytes of a LIST response parsed at a time.
_CHUNK_SIZE = 64 * 1024


@dataclasses.dataclass
class ReadResult:
    """Objects returned by a read.

    Attributes:
        items: The objects in Kubernetes API JSON, or what the read's convert
            made of each, in the API server's LIST order. They may be shared
            with other readers, so they must not be modified. Whether objects
            of built-in types carry apiVersion and kind depends on the source.
        resource_version: The resourceVersion of the list or of the object;
            '' if get_object() found no object.
        staleness_seconds: How long the cache's watch had been failing; 0
            for a direct read.
        reason: Why the read went to the API server; None when the cache
            served it.
        continue_token: The API server's token for the next page of a list
            read with a limit; '' when there is none, always for a cached
            list.
    """
    items: List[Any]
    resource_version: str
    staleness_seconds: float
    reason: Optional[str]
    continue_token: str = ''

    @property
    def source(self) -> str:
        return SOURCE_CACHE if self.reason is None else SOURCE_DIRECT


def list_objects(
    context: Optional[str],
    resource: Resource,
    *,
    namespace: Optional[str] = None,
    label_selector: Optional[str] = None,
    field_selector: Optional[str] = None,
    consistency: Consistency = CACHED,
    convert: Optional[Callable[[Dict[str, Any]], Any]] = None,
    attempts: Optional[int] = None,
    timeout: Optional[Timeout] = None,
    limit: Optional[int] = None,
) -> ReadResult:
    """List the objects of a resource type.

    Args:
        context: Kubernetes context. None reads the API server that the
            client picks by default (in-cluster config first, then the
            kubeconfig current context); only named contexts are served
            from a cache.
        resource: The resource type.
        namespace: Namespace to list; None for every namespace. Must be None
            for a cluster-scoped resource.
        label_selector: Label selector in Kubernetes syntax.
        field_selector: Field selector in Kubernetes syntax.
        consistency: Cached(max_age) or FRESH.
        convert: Applied to each object as it is read; items then holds what
            it returns, and a list read from the API server never holds all
            the objects as JSON at once.
        attempts: How many times to try the API server; None for the
            default retries.
        timeout: Timeout of each request to the API server; None for
            kubernetes.API_TIMEOUT.
        limit: Return at most this many objects.

    Raises:
        exceptions.KubeAPIUnreachableError: The API server was needed and is
            known to be unreachable, failed after retries, or answered 404 to
            a list of a core resource. http_status() tells what it answered.
        exceptions.KubernetesResourceNotServedError: The API server does not
            serve the resource, which is not in the core group.
    """
    return _read(context,
                 resource,
                 namespace,
                 None,
                 None,
                 label_selector,
                 field_selector,
                 consistency,
                 convert,
                 attempts,
                 timeout,
                 limit,
                 owned=False)


def get_object(
    context: Optional[str],
    resource: Resource,
    name: str,
    *,
    namespace: Optional[str] = None,
    consistency: Consistency = CACHED,
    convert: Optional[Callable[[Dict[str, Any]], Any]] = None,
    attempts: Optional[int] = None,
    timeout: Optional[Timeout] = None,
    subresource: Optional[str] = None,
) -> ReadResult:
    """Get one object; its items hold the object, or nothing if it is absent.

    Args:
        context: Kubernetes context. None reads the API server that the
            client picks by default (in-cluster config first, then the
            kubeconfig current context); only named contexts are served
            from a cache.
        resource: The resource type.
        name: Object name.
        namespace: The object's namespace. Required for a namespaced
            resource, and must be None for a cluster-scoped one.
        consistency: Cached(max_age) or FRESH.
        convert: Applied to the object; items then holds what it returns.
        attempts: How many times to try the API server; None for the
            default retries.
        timeout: Timeout of each request to the API server; None for
            kubernetes.API_TIMEOUT.
        subresource: Get this subresource of the object instead, e.g.
            'status', which RBAC authorizes on its own. It is always read
            from the API server.

    Raises:
        exceptions.KubeAPIUnreachableError: The API server was needed and is
            known to be unreachable, or failed after retries. http_status()
            tells what it answered.
    """
    if resource.namespaced and namespace is None:
        raise ValueError(f'Getting a {resource.label} needs a namespace.')
    return _read(context,
                 resource,
                 namespace,
                 name,
                 subresource,
                 None,
                 None,
                 consistency,
                 convert,
                 attempts,
                 timeout,
                 None,
                 owned=False)


def http_status(error: BaseException) -> Optional[int]:
    """The HTTP status the API server answered with, for a read's error.

    None when no answer arrived: the API server was unreachable, timed out,
    or is known to be unreachable.
    """
    seen = set()
    cause: Optional[BaseException] = error
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, kubernetes.api_exception()) and cause.status:
            return cause.status
        cause = cause.__cause__
    return None


def _read(context: Optional[str],
          resource: Resource,
          namespace: Optional[str],
          name: Optional[str],
          subresource: Optional[str],
          label_selector: Optional[str],
          field_selector: Optional[str],
          consistency: Consistency,
          convert: Optional[Callable[[Dict[str, Any]], Any]],
          attempts: Optional[int],
          timeout: Optional[Timeout],
          limit: Optional[int],
          *,
          owned: bool,
          continue_token: Optional[str] = None) -> ReadResult:
    """A read; with owned, the items are the caller's alone and a get of an
    absent object raises the API server's 404. continue_token reads the
    next page of a list from the API server."""
    if namespace is not None and not resource.namespaced:
        raise ValueError(f'{resource.label} is cluster-scoped; got namespace '
                         f'{namespace!r}.')
    served = None
    if (isinstance(consistency, Cached) and context is not None and
            subresource is None and continue_token is None):
        object_query = plugin_extensions.ObjectQuery(
            context=context,
            group=resource.group,
            version=resource.version,
            resource=resource.plural,
            namespace=namespace,
            name=name,
            label_selector=label_selector,
            field_selector=field_selector,
            max_staleness_seconds=consistency.max_age)
        served = _IN_FLIGHT.do(
            object_query,
            lambda: plugin_extensions.ClusterStateSource.get(object_query))
    if isinstance(served, plugin_extensions.CachedObjects):
        metrics_utils.count_kube_read(context or '', resource.label,
                                      SOURCE_CACHE, '')
        metrics_utils.observe_kube_read_staleness(resource.label,
                                                  served.staleness_seconds)
        if name is None:
            resource_version = served.resource_version
        else:
            resource_version = _object_version(served.items)
        items = served.items[:limit]
        if convert is not None:
            items = [convert(item) for item in items]
        elif owned:
            items = copy.deepcopy(items)
        return ReadResult(items=items,
                          resource_version=resource_version,
                          staleness_seconds=served.staleness_seconds,
                          reason=None)
    if isinstance(served, plugin_extensions.Refusal):
        reason = served.reason
        logger.debug(f'Reading {resource.label} of {context!r} from the '
                     f'API server: {served.reason} {served.message}')
    elif isinstance(consistency, Fresh):
        reason = REASON_FRESH
    elif subresource is not None:
        reason = REASON_SUBRESOURCE
    elif continue_token is not None:
        reason = REASON_CONTINUE
    elif context is None:
        reason = REASON_UNNAMED_CONTEXT
    else:
        reason = REASON_NO_SOURCE
    metrics_utils.count_kube_read(context or '', resource.label, SOURCE_DIRECT,
                                  reason)

    path = resource.path(namespace, name)
    if subresource is not None:
        path += f'/{parse.quote(subresource, safe="")}'
    query = tuple(
        (key, value)
        for key, value in (('labelSelector', label_selector), ('fieldSelector',
                                                               field_selector),
                           ('limit', None if limit is None else str(limit)),
                           ('continue', continue_token))
        if value)
    if timeout is None:
        timeout = kubernetes.API_TIMEOUT
    # Each request may carry its own KUBECONFIG.
    kubeconfig = os.environ.get('KUBECONFIG')
    got = _IN_FLIGHT.do(
        (context, kubeconfig, path, query, convert, attempts, timeout, owned),
        lambda: _get(attempts,
                     resource.plural[:-1],
                     context=context,
                     resource_label=resource.label,
                     path=path,
                     query=query,
                     convert=convert,
                     timeout=timeout,
                     is_list=name is None),
        copy_result=_copy_items if owned else None)
    if isinstance(got, kubernetes.api_exception()):
        if name is None and not resource.group:
            # Every API server serves the core group.
            raise exceptions.KubeAPIUnreachableError(
                f'Kubernetes context {context!r} answered 404 to a '
                f'{resource.label} list.') from got
        if name is None:
            raise exceptions.KubernetesResourceNotServedError(
                f'Kubernetes context {context!r} does not serve '
                f'{resource.label} ({resource.group}/{resource.version}).'
            ) from got
        if owned:
            raise got
        items, resource_version, next_token = [], '', ''
    else:
        items, resource_version, next_token = got
    return ReadResult(items=items,
                      resource_version=resource_version,
                      staleness_seconds=0,
                      reason=reason,
                      continue_token=next_token)


def _get(attempts: Optional[int], resource_type: str, **kwargs: Any) -> Any:
    """_get_once() under the Kubernetes API retries."""
    if attempts is None:
        attempts = kubernetes_utils.DEFAULT_MAX_RETRIES
    # pylint: disable-next=protected-access
    retry = kubernetes_utils._retry_on_error(max_retries=attempts,
                                             resource_type=resource_type)
    return retry(_get_once)(**kwargs)


def _get_once(*, context: Optional[str], resource_label: str, path: str,
              query: Tuple[Tuple[str, str],
                           ...], convert: Optional[Callable[[Dict[str, Any]],
                                                            Any]],
              timeout: Timeout, is_list: bool) -> Any:
    """One GET of path: (items, resourceVersion, continue token), or the 404
    the API server answered."""
    start = time.monotonic()
    outcome = 'error'
    try:
        response = _send_get(context, path, query, timeout)
        try:
            if is_list:
                got = _parse_list(response, convert)
            else:
                obj = json.loads(response.data)
                got = ([obj if convert is None else convert(obj)],
                       _object_version([obj]), '')
        except (kubernetes.urllib3.exceptions.HTTPError, ijson.JSONError,
                json.JSONDecodeError) as e:
            # A body cut off mid-read is retried like a request that failed.
            raise kubernetes.max_retry_error()(None, path, reason=e) from e
        finally:
            response.release_conn()
        outcome = 'ok'
        return got
    except kubernetes.api_exception() as e:
        if e.status != 404:
            raise
        outcome = 'ok'
        return e
    finally:
        metrics_utils.observe_kube_read_api_call(resource_label, outcome,
                                                 time.monotonic() - start)


def _send_get(context: Optional[str], path: str,
              query: Tuple[Tuple[str, str], ...], timeout: Timeout) -> Any:
    """Sends a GET of path; returns the urllib3 response, unread.

    Raises ApiException if the API server answered with an error status.
    """
    client = kubernetes.api_client(context)
    header_params = {'Accept': 'application/json'}
    if not hasattr(client, 'param_serialize'):
        # Clients before v37 send the request and raise on an error status.
        return client.call_api(path,
                               'GET',
                               query_params=list(query),
                               header_params=header_params,
                               auth_settings=['BearerToken'],
                               _return_http_data_only=True,
                               _preload_content=False,
                               _request_timeout=timeout)
    # From v37, call_api() takes the request param_serialize() builds, and
    # returns the response whatever its status.
    method, url, headers, _, _ = client.param_serialize(
        'GET',
        path,
        query_params=list(query),
        header_params=header_params,
        auth_settings=['BearerToken'])
    rest_response = client.call_api(method,
                                    url,
                                    header_params=headers,
                                    _request_timeout=timeout)
    if 200 <= rest_response.status <= 299:
        return rest_response.response
    try:
        body = rest_response.read()
    finally:
        rest_response.response.release_conn()
    raise kubernetes.api_exception()(
        http_resp=rest_response,
        body=body.decode('utf-8', 'replace') if body else None)


def _object_version(items: List[Dict[str, Any]]) -> str:
    """The resourceVersion of the one object a get returned, or ''."""
    if not items:
        return ''
    return items[0].get('metadata', {}).get('resourceVersion', '')


def _parse_list(
    response: Any, convert: Optional[Callable[[Dict[str, Any]], Any]]
) -> Tuple[List[Any], str, str]:
    """(items, resourceVersion, continue token) of a LIST response, converting
    as it streams."""
    items: List[Any] = []
    parsed = ijson.sendable_list()
    metas = ijson.sendable_list()
    items_parser = ijson.items_coro(parsed, 'items.item', use_float=True)
    # Dropped once it has the list metadata, which the API server writes
    # before the items.
    meta_parser: Any = ijson.items_coro(metas, 'metadata')

    def take_parsed() -> None:
        items.extend(parsed if convert is None else map(convert, parsed))
        del parsed[:]

    for chunk in iter(lambda: response.read(_CHUNK_SIZE), b''):
        items_parser.send(chunk)
        if meta_parser is not None:
            meta_parser.send(chunk)
            if metas:
                try:
                    meta_parser.close()
                except ijson.IncompleteJSONError:
                    pass  # It has not seen the rest of the response.
                meta_parser = None
        take_parsed()
    items_parser.close()
    if meta_parser is not None:
        meta_parser.close()
    take_parsed()
    meta = (metas[0] if metas else None) or {}
    return items, meta.get('resourceVersion', ''), meta.get('continue') or ''


def _copy_items(got: Any) -> Any:
    """A copy of a _get() result whose items another caller may modify."""
    if isinstance(got, tuple):
        items, resource_version, next_token = got
        return copy.deepcopy(items), resource_version, next_token
    return got


@dataclasses.dataclass
class _Call:
    result: futures.Future
    followers: int = 0


class _InFlight:
    """Shares one call among the threads that make the same call at once."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls: Dict[Any, _Call] = {}

    def do(self,
           key: Any,
           fn: Callable[[], Any],
           copy_result: Optional[Callable[[Any], Any]] = None) -> Any:
        """fn()'s result; with copy_result, each thread that joined the call
        gets its own copy, made before the caller that ran fn() returns."""
        with self._lock:
            existing = self._calls.get(key)
            leader = existing is None
            if existing is None:
                call = self._calls[key] = _Call(futures.Future())
            else:
                call = existing
                call.followers += 1
        if not leader:
            result = call.result.result()
            return result.pop() if copy_result is not None else result
        try:
            result = fn()
        except BaseException as e:
            with self._lock:
                del self._calls[key]
            call.result.set_exception(e)
            raise
        with self._lock:
            del self._calls[key]
            followers = call.followers
        if copy_result is None:
            call.result.set_result(result)
            return result
        try:
            copies = [copy_result(result) for _ in range(followers)]
        except BaseException as e:
            call.result.set_exception(e)
            raise
        call.result.set_result(copies)
        return result


_IN_FLIGHT = _InFlight()


@dataclasses.dataclass(frozen=True)
class _Kind:
    """A resource type a read API serves, and its kubernetes client model."""
    resource: Resource
    # Model of one object, e.g. 'V1Pod'; its list model adds 'List'.
    model: str


_LIST_ARGS = frozenset({
    'label_selector', 'field_selector', 'limit', '_continue', '_request_timeout'
})
_READ_ARGS = frozenset({'_request_timeout'})


def _check_args(method: str, kwargs: Dict[str, Any],
                allowed: frozenset) -> None:
    unsupported = set(kwargs) - allowed
    if unsupported:
        raise TypeError(f'{method}() does not take {sorted(unsupported)}.')


def _client_errors(read: Callable[[], ReadResult]) -> ReadResult:
    """read() raising what the kubernetes client raises for the same call."""
    try:
        return read()
    except (exceptions.KubeAPIUnreachableError,
            exceptions.KubernetesResourceNotServedError) as e:
        if e.__cause__ is None:
            raise
        raise e.__cause__ from None


def _not_found(resource: Resource, name: str) -> Exception:
    """The 404 an API server answers for an absent object."""
    error = kubernetes.api_exception()(status=404, reason='Not Found')
    error.body = json.dumps({
        'kind': 'Status',
        'apiVersion': 'v1',
        'metadata': {},
        'status': 'Failure',
        'message': f'{resource.label} "{name}" not found',
        'reason': 'NotFound',
        'details': {
            'name': name,
            'group': resource.group,
            'kind': resource.plural
        },
        'code': 404,
    })
    return error


class ReadApi:
    """The list_* and read_* methods of a kubernetes client API.

    Methods take the client's arguments (selectors, limit, _continue and
    _request_timeout) and return its objects, which belong to the caller.
    A list served from the cache is cut to the limit and has no continue
    token, so a caller that pages reads FRESH.
    They raise what the client raises: ApiException for what the API server
    answered, 404 for an absent object included, and the client's transport
    errors. KubeAPIUnreachableError means no request was sent because the
    context is known to be unreachable. Each call tries the API server once,
    with LONG_READ_TIMEOUT unless _request_timeout says otherwise.
    """

    def __init__(self, context: Optional[str], consistency: Consistency,
                 kinds: Dict[str, _Kind], client_api: str) -> None:
        self._context = context
        self._consistency = consistency
        self._kinds = kinds
        # The kubernetes client API class this mirrors, e.g. 'CoreV1Api'.
        self._client_api = client_api

    def __getattr__(self, method: str) -> Callable[..., Any]:
        if method.startswith('_'):
            raise AttributeError(method)
        verb, _, rest = method.partition('_')
        namespaced = rest.startswith('namespaced_')
        if namespaced:
            rest = rest[len('namespaced_'):]
        all_namespaces = verb == 'list' and rest.endswith('_for_all_namespaces')
        if all_namespaces:
            rest = rest[:-len('_for_all_namespaces')]
        subresource = None
        if verb == 'read' and rest.endswith('_status'):
            rest, subresource = rest[:-len('_status')], 'status'
        kind = self._kinds.get(rest)
        client_api = getattr(kubernetes.kubernetes.client, self._client_api)
        if (verb not in ('list', 'read') or kind is None or
            (namespaced and all_namespaces) or kind.resource.namespaced !=
            (namespaced or all_namespaces) or not hasattr(client_api, method)):
            raise AttributeError(f'{type(self).__name__} has no {method}().')
        resource = kind.resource
        convert = kubernetes_utils.k8s_object_converter(kind.model)
        list_model = f'{kind.model}List'

        def list_objects_(namespace: Optional[str], kwargs: Dict[str,
                                                                 Any]) -> Any:
            _check_args(method, kwargs, _LIST_ARGS)
            result = _client_errors(
                lambda: _read(self._context,
                              resource,
                              namespace,
                              None,
                              None,
                              kwargs.get('label_selector'),
                              kwargs.get('field_selector'),
                              self._consistency,
                              convert,
                              1,
                              kwargs.get('_request_timeout', LONG_READ_TIMEOUT),
                              kwargs.get('limit'),
                              owned=True,
                              continue_token=kwargs.get('_continue')))
            models = kubernetes.kubernetes.client.models
            return getattr(models, list_model)(
                items=result.items,
                metadata=models.V1ListMeta(
                    resource_version=result.resource_version,
                    _continue=result.continue_token or None))

        def read_object(name: str, namespace: Optional[str],
                        kwargs: Dict[str, Any]) -> Any:
            _check_args(method, kwargs, _READ_ARGS)
            result = _client_errors(
                lambda: _read(self._context,
                              resource,
                              namespace,
                              name,
                              subresource,
                              None,
                              None,
                              self._consistency,
                              convert,
                              1,
                              kwargs.get('_request_timeout', LONG_READ_TIMEOUT),
                              None,
                              owned=True))
            if not result.items:
                raise _not_found(resource, name)
            return result.items[0]

        if verb == 'list' and namespaced:
            return lambda namespace, **kwargs: list_objects_(namespace, kwargs)
        if verb == 'list':
            return lambda **kwargs: list_objects_(None, kwargs)
        if namespaced:
            return lambda name, namespace, **kwargs: read_object(
                name, namespace, kwargs)
        return lambda name, **kwargs: read_object(name, None, kwargs)


class CustomObjectsReadApi:
    """The list and get methods of the kubernetes client's CustomObjectsApi.

    They return the API server's JSON, which belongs to the caller, and raise
    what the client raises, as ReadApi's methods do.
    """

    def __init__(self, context: Optional[str],
                 consistency: Consistency) -> None:
        self._context = context
        self._consistency = consistency

    def list_namespaced_custom_object(self, group: str, version: str,
                                      namespace: str, plural: str,
                                      **kwargs: Any) -> Dict[str, Any]:
        return self._list(Resource(group, version, plural, True), namespace,
                          kwargs)

    def list_cluster_custom_object(self, group: str, version: str, plural: str,
                                   **kwargs: Any) -> Dict[str, Any]:
        """Objects of a cluster-scoped type, or of a namespaced type in every
        namespace."""
        return self._list(Resource(group, version, plural, False), None, kwargs)

    def get_namespaced_custom_object(self, group: str, version: str,
                                     namespace: str, plural: str, name: str,
                                     **kwargs: Any) -> Dict[str, Any]:
        return self._get(Resource(group, version, plural, True), namespace,
                         name, kwargs)

    def get_cluster_custom_object(self, group: str, version: str, plural: str,
                                  name: str, **kwargs: Any) -> Dict[str, Any]:
        return self._get(Resource(group, version, plural, False), None, name,
                         kwargs)

    def _list(self, resource: Resource, namespace: Optional[str],
              kwargs: Dict[str, Any]) -> Dict[str, Any]:
        _check_args(f'list {resource.label}', kwargs, _LIST_ARGS)
        result = _client_errors(
            lambda: _read(self._context,
                          resource,
                          namespace,
                          None,
                          None,
                          kwargs.get('label_selector'),
                          kwargs.get('field_selector'),
                          self._consistency,
                          None,
                          1,
                          kwargs.get('_request_timeout', LONG_READ_TIMEOUT),
                          kwargs.get('limit'),
                          owned=True,
                          continue_token=kwargs.get('_continue')))
        return {
            'apiVersion': f'{resource.group}/{resource.version}',
            'items': result.items,
            'metadata': {
                'resourceVersion': result.resource_version,
                **({
                    'continue': result.continue_token
                } if result.continue_token else {}),
            },
        }

    def _get(self, resource: Resource, namespace: Optional[str], name: str,
             kwargs: Dict[str, Any]) -> Dict[str, Any]:
        _check_args(f'get {resource.label}', kwargs, _READ_ARGS)
        timeout = kwargs.get('_request_timeout', LONG_READ_TIMEOUT)
        result = _client_errors(lambda: _read(self._context,
                                              resource,
                                              namespace,
                                              name,
                                              None,
                                              None,
                                              None,
                                              self._consistency,
                                              None,
                                              1,
                                              timeout,
                                              None,
                                              owned=True))
        if not result.items:
            raise _not_found(resource, name)
        return result.items[0]


def _kinds(*kinds: Tuple[str, Resource, str]) -> Dict[str, _Kind]:
    return {name: _Kind(resource, model) for name, resource, model in kinds}


_CORE_KINDS = _kinds(
    ('pod', PODS, 'V1Pod'),
    ('node', NODES, 'V1Node'),
    ('event', EVENTS, 'CoreV1Event'),
    ('config_map', CONFIG_MAPS, 'V1ConfigMap'),
    ('secret', SECRETS, 'V1Secret'),
    ('service', SERVICES, 'V1Service'),
    ('service_account', SERVICE_ACCOUNTS, 'V1ServiceAccount'),
    ('persistent_volume_claim', PERSISTENT_VOLUME_CLAIMS,
     'V1PersistentVolumeClaim'),
    ('persistent_volume', PERSISTENT_VOLUMES, 'V1PersistentVolume'),
    ('namespace', NAMESPACES, 'V1Namespace'),
    ('endpoints', ENDPOINTS, 'V1Endpoints'),
    ('resource_quota', RESOURCE_QUOTAS, 'V1ResourceQuota'),
    ('limit_range', LIMIT_RANGES, 'V1LimitRange'),
)
_APPS_KINDS = _kinds(
    ('deployment', DEPLOYMENTS, 'V1Deployment'),
    ('daemon_set', DAEMON_SETS, 'V1DaemonSet'),
    ('stateful_set', STATEFUL_SETS, 'V1StatefulSet'),
    ('replica_set', REPLICA_SETS, 'V1ReplicaSet'),
)
_BATCH_KINDS = _kinds(('job', JOBS, 'V1Job'),
                      ('cron_job', CRON_JOBS, 'V1CronJob'))
_POLICY_KINDS = _kinds(
    ('pod_disruption_budget', POD_DISRUPTION_BUDGETS, 'V1PodDisruptionBudget'))
_AUTOSCALING_KINDS = _kinds(
    ('horizontal_pod_autoscaler', HORIZONTAL_POD_AUTOSCALERS,
     'V1HorizontalPodAutoscaler'))
_NETWORKING_KINDS = _kinds(
    ('ingress', INGRESSES, 'V1Ingress'),
    ('ingress_class', INGRESS_CLASSES, 'V1IngressClass'),
    ('network_policy', NETWORK_POLICIES, 'V1NetworkPolicy'),
)
_STORAGE_KINDS = _kinds(('storage_class', STORAGE_CLASSES, 'V1StorageClass'))
_NODE_KINDS = _kinds(('runtime_class', RUNTIME_CLASSES, 'V1RuntimeClass'))
_AUTH_KINDS = _kinds(
    ('role', ROLES, 'V1Role'),
    ('role_binding', ROLE_BINDINGS, 'V1RoleBinding'),
    ('cluster_role', CLUSTER_ROLES, 'V1ClusterRole'),
    ('cluster_role_binding', CLUSTER_ROLE_BINDINGS, 'V1ClusterRoleBinding'),
)
_DISCOVERY_KINDS = _kinds(
    ('endpoint_slice', ENDPOINT_SLICES, 'V1EndpointSlice'))
_APIEXTENSIONS_KINDS = _kinds(
    ('custom_resource_definition', CUSTOM_RESOURCE_DEFINITIONS,
     'V1CustomResourceDefinition'))
_SCHEDULING_KINDS = _kinds(
    ('priority_class', PRIORITY_CLASSES, 'V1PriorityClass'))


def core_api(context: Optional[str] = None,
             *,
             consistency: Consistency) -> ReadApi:
    """Reads of kubernetes.core_api(context), e.g. list_namespaced_pod()."""
    return ReadApi(context, consistency, _CORE_KINDS, 'CoreV1Api')


def apps_api(context: Optional[str] = None,
             *,
             consistency: Consistency) -> ReadApi:
    """Reads of kubernetes.apps_api(context), e.g. read_namespaced_deployment().
    """
    return ReadApi(context, consistency, _APPS_KINDS, 'AppsV1Api')


def batch_api(context: Optional[str] = None,
              *,
              consistency: Consistency) -> ReadApi:
    """Reads of kubernetes.batch_api(context), e.g. list_namespaced_job()."""
    return ReadApi(context, consistency, _BATCH_KINDS, 'BatchV1Api')


def policy_api(context: Optional[str] = None,
               *,
               consistency: Consistency) -> ReadApi:
    """Reads of the client's PolicyV1Api, e.g.
    list_namespaced_pod_disruption_budget()."""
    return ReadApi(context, consistency, _POLICY_KINDS, 'PolicyV1Api')


def autoscaling_api(context: Optional[str] = None,
                    *,
                    consistency: Consistency) -> ReadApi:
    """Reads of the client's AutoscalingV1Api, e.g.
    list_namespaced_horizontal_pod_autoscaler()."""
    return ReadApi(context, consistency, _AUTOSCALING_KINDS, 'AutoscalingV1Api')


def networking_api(context: Optional[str] = None,
                   *,
                   consistency: Consistency) -> ReadApi:
    """Reads of kubernetes.networking_api(context), e.g. list_ingress_class().
    """
    return ReadApi(context, consistency, _NETWORKING_KINDS, 'NetworkingV1Api')


def storage_api(context: Optional[str] = None,
                *,
                consistency: Consistency) -> ReadApi:
    """Reads of kubernetes.storage_api(context), e.g. read_storage_class()."""
    return ReadApi(context, consistency, _STORAGE_KINDS, 'StorageV1Api')


def node_api(context: Optional[str] = None,
             *,
             consistency: Consistency) -> ReadApi:
    """Reads of kubernetes.node_api(context), e.g. list_runtime_class()."""
    return ReadApi(context, consistency, _NODE_KINDS, 'NodeV1Api')


def auth_api(context: Optional[str] = None,
             *,
             consistency: Consistency) -> ReadApi:
    """Reads of kubernetes.auth_api(context), e.g. list_namespaced_role()."""
    return ReadApi(context, consistency, _AUTH_KINDS, 'RbacAuthorizationV1Api')


def discovery_api(context: Optional[str] = None,
                  *,
                  consistency: Consistency) -> ReadApi:
    """Reads of the client's DiscoveryV1Api, e.g.
    list_namespaced_endpoint_slice()."""
    return ReadApi(context, consistency, _DISCOVERY_KINDS, 'DiscoveryV1Api')


def apiextensions_api(context: Optional[str] = None,
                      *,
                      consistency: Consistency) -> ReadApi:
    """Reads of the client's ApiextensionsV1Api, e.g.
    read_custom_resource_definition()."""
    return ReadApi(context, consistency, _APIEXTENSIONS_KINDS,
                   'ApiextensionsV1Api')


def scheduling_api(context: Optional[str] = None,
                   *,
                   consistency: Consistency) -> ReadApi:
    """Reads of the client's SchedulingV1Api, e.g. list_priority_class()."""
    return ReadApi(context, consistency, _SCHEDULING_KINDS, 'SchedulingV1Api')


def custom_objects_api(context: Optional[str] = None,
                       *,
                       consistency: Consistency) -> CustomObjectsReadApi:
    """Reads of kubernetes.custom_objects_api(context), e.g.
    list_namespaced_custom_object()."""
    return CustomObjectsReadApi(context, consistency)

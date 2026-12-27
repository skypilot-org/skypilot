"""Credential checks: check cloud credentials and enable clouds."""
import collections
import hashlib
import json
import os
import re
import threading
import traceback
from types import ModuleType
from typing import (Any, Callable, Dict, Iterable, List, Optional, Set, Tuple,
                    Union)

import cachetools
import click
import colorama

from sky import clouds as sky_clouds
from sky import exceptions
from sky import global_user_state
from sky import sky_logging
from sky import skypilot_config
from sky.adaptors import akave
from sky.adaptors import cloudflare
from sky.adaptors import coreweave
from sky.adaptors import huggingface
from sky.adaptors import vastdata
from sky.clouds import cloud as sky_cloud
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.skylet import constants
from sky.utils import annotations
from sky.utils import common_utils
from sky.utils import context as context_lib
from sky.utils import registry
from sky.utils import rich_utils
from sky.utils import subprocess_utils
from sky.utils import ux_utils

CHECK_MARK_EMOJI = '\U00002714'  # Heavy check mark unicode
PARTY_POPPER_EMOJI = '\U0001F389'  # Party popper unicode
STORAGE_ONLY_CLOUDS = (cloudflare.NAME, coreweave.NAME, vastdata.NAME,
                       akave.NAME, huggingface.NAME)

logger = sky_logging.init_logger(__name__)

_ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')
_KUBERNETES_REPR = repr(sky_clouds.Kubernetes())


def _is_storage_only(cloud_name: str) -> bool:
    """Storage-only providers are not in the cloud registry or the DB."""
    return any(cloud_name.startswith(s) for s in STORAGE_ONLY_CLOUDS)


def _strip_ansi(s: str) -> str:
    return _ANSI_RE.sub('', s) if isinstance(s, str) else ''


def _build_check_results(
    cloud2ctx2text: Dict[str, Dict[str, str]],
    check_results_dict: Dict[Any, List[Tuple]],
) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Construct the persistable {cloud: {ctx: {enabled, reason}}} dict.

    Combines two sources because cloud2ctx2text is only populated for
    per-context (k8s/SSH) checks; non-k8s clouds' string reasons live in
    check_results_dict.
    """
    out: Dict[str, Dict[str, Dict[str, Any]]] = {}

    # Per-context entries (k8s, SSH).
    for cloud_repr, ctx2text in cloud2ctx2text.items():
        out.setdefault(cloud_repr, {})
        for ctx, text in ctx2text.items():
            stripped = _strip_ansi(text)
            # Match a positive 'enabled.' prefix so that exception messages
            # (which start with neither 'enabled.' nor 'disabled.') are
            # correctly classified as not-enabled. The trailing period is
            # intentional: it matches 'enabled.' and 'enabled. Reason: ...'
            # but not hypothetical future variants like 'enabled but degraded'.
            out[cloud_repr][ctx] = {
                'enabled': stripped.lower().startswith('enabled.'),
                'reason': stripped,
            }

    # Non-k8s clouds: aggregate string reasons across capabilities. A cloud
    # isn't fully usable if ANY capability fails, so prefer a failure reason
    # when present; only show a success reason if every capability succeeded.
    for cloud_tuple, result_list in check_results_dict.items():
        cloud_repr = cloud_tuple[0]
        if cloud_repr in out:
            # k8s / SSH already populated above; don't overwrite.
            continue
        string_reasons = [(ok, reason)
                          for _, ok, reason in result_list
                          if not isinstance(reason, dict)]
        if not string_reasons:
            continue
        all_ok = all(ok for ok, _ in string_reasons)
        # Prefer the first failure reason if any; otherwise the first
        # success reason.
        failure_reasons = [r for ok, r in string_reasons if not ok]
        chosen_reason = (failure_reasons[0]
                         if failure_reasons else string_reasons[0][1])
        out.setdefault(cloud_repr, {})
        out[cloud_repr][''] = {
            'enabled': all_ok,
            'reason': _strip_ansi(chosen_reason or ''),
        }

    return out


def _check_kubernetes_contexts(
        contexts: Set[str],
        workspace: str) -> Tuple[bool, Optional[Union[str, Dict[str, str]]]]:
    """Checks the allowed Kubernetes contexts in `contexts`.

    Allowed contexts with no cached result in `workspace` are checked too.
    Kubernetes is usable if any checked context is, or any other allowed
    context is cached as enabled.
    """
    try:
        allowed = sky_clouds.Kubernetes.existing_allowed_contexts()
    except ImportError:
        allowed = []
    if not allowed:
        # The full check reports why no context can be checked.
        return sky_clouds.Kubernetes.check_contexts_compute_credentials(None)
    try:
        cached = global_user_state.get_cached_check_results(workspace).get(
            _KUBERNETES_REPR, {})
    except Exception as e:  # pylint: disable=broad-except
        # With no cached results, every allowed context is checked.
        logger.warning(f'Failed to read cached check results: {e}')
        cached = {}
    to_check = [c for c in allowed if c in contexts or c not in cached]
    ok, reason = sky_clouds.Kubernetes.check_contexts_compute_credentials(
        to_check)
    if not isinstance(reason, dict):
        return ok, reason
    return ok or any(cached[c].get('enabled')
                     for c in allowed
                     if c not in contexts and c in cached), reason


# Stored in place of the allowed_clouds a scoped run could not record. Not a
# cloud name, so it differs from every config, `[]` included.
_STALE_ALLOWED_CLOUDS = ['<stale>']


def _same_cloud_names(a: List[str], b: List[str]) -> bool:
    # A check stores canonical names ('AWS'); the config may spell them in any
    # case ('aws').
    return sorted(c.lower() for c in a) == sorted(c.lower() for c in b)


def _get_workspace_allowed_clouds(workspace: str) -> List[str]:
    # Use allowed_clouds from config if it exists, otherwise check all
    # clouds. Also validate names with get_cloud_tuple.
    config_allowed_cloud_names = skypilot_config.get_nested(
        ('allowed_clouds',),
        [repr(c) for c in registry.CLOUD_REGISTRY.values()] +
        list(STORAGE_ONLY_CLOUDS))
    # filter out the clouds that are disabled in the workspace config
    workspace_disabled_clouds = []
    for cloud in config_allowed_cloud_names:
        cloud_config = skypilot_config.get_workspace_cloud(cloud.lower(),
                                                           workspace=workspace)
        cloud_disabled = cloud_config.get('disabled', False)
        if cloud_disabled:
            workspace_disabled_clouds.append(cloud.lower())

    config_allowed_cloud_names = [
        c for c in config_allowed_cloud_names
        if c.lower() not in workspace_disabled_clouds
    ]
    return config_allowed_cloud_names


def _get_workspace_cloud_capabilities(
        workspace: str,
        cloud: str) -> Optional[List[sky_cloud.CloudCapability]]:
    """Get the capabilities for a cloud in a workspace.

    Returns:
        A list of capabilities for the cloud in the workspace.
        None if the capabilities are not explicitly specified
        in the workspace or global config.
        Returned value of None does not mean the cloud is disabled.
    """
    cloud_config = skypilot_config.get_workspace_cloud(cloud,
                                                       workspace=workspace)
    cloud_capabilities = cloud_config.get('capabilities', None)
    if not cloud_capabilities:
        # get the capabilities from the global config
        cloud_capabilities = skypilot_config.get_nested(
            (cloud.lower(), 'capabilities'), default_value=None)
    if cloud_capabilities:
        return [
            sky_cloud.CloudCapability(capability.lower())
            for capability in cloud_capabilities
        ]
    return None


def check_capabilities(
    quiet: bool = False,
    verbose: bool = False,
    clouds: Optional[Iterable[str]] = None,
    capabilities: Optional[List[sky_cloud.CloudCapability]] = None,
    workspace: Optional[str] = None,
    persist: bool = True,
    kubernetes_contexts: Optional[Iterable[str]] = None,
) -> Dict[str, Dict[str, List[sky_cloud.CloudCapability]]]:
    """Checks the clouds' credentials and caches the result per workspace.

    With `persist=False` the result is only returned: the workspace's cached
    rows are left alone, so `workspace` only needs to be readable by the
    caller rather than writable.

    With `kubernetes_contexts` (requires `clouds`), Kubernetes checks only the
    allowed contexts in it, plus allowed contexts with no cached result. The
    other allowed contexts keep their cached results and count toward whether
    Kubernetes is enabled.
    """
    # pylint: disable=import-outside-toplevel
    from sky.workspaces import core

    if kubernetes_contexts is not None and clouds is None:
        raise ValueError('kubernetes_contexts requires clouds.')
    contexts_to_check: Optional[Set[str]] = (None if kubernetes_contexts is None
                                             else set(kubernetes_contexts))
    echo = (lambda *_args, **_kwargs: None
           ) if quiet else lambda *args, **kwargs: click.echo(
               *args, **kwargs, color=True)
    all_workspaces_results: Dict[str,
                                 Dict[str,
                                      List[sky_cloud.CloudCapability]]] = {}
    readable_workspaces, writable_workspaces = core.get_workspace_access_sets()
    # The writable set: every workspace this loop visits gets its cached
    # enabled-clouds and check-results rows overwritten below, so this is the
    # gate on a mutation of per-workspace shared state, not just on what the
    # caller may see.
    available_workspaces = list(writable_workspaces)
    hide_workspace_str = (available_workspaces == [
        constants.SKYPILOT_DEFAULT_WORKSPACE
    ])
    initial_hint = 'Checking credentials to enable infra for SkyPilot.'
    if len(available_workspaces) > 1:
        workspace_names = ', '.join(
            skypilot_config.get_workspace_name(w) for w in available_workspaces)
        initial_hint = (f'Checking credentials to enable infra for SkyPilot '
                        f'(Workspaces: {workspace_names}).')
    echo(initial_hint)
    if capabilities is None:
        capabilities = sky_cloud.ALL_CAPABILITIES
    assert capabilities is not None

    def get_all_clouds() -> Tuple[str, ...]:
        return tuple([repr(c) for c in registry.CLOUD_REGISTRY.values()] +
                     list(STORAGE_ONLY_CLOUDS))

    def _execute_check_logic_for_workspace(
        current_workspace_name: str,
        hide_per_cloud_details: bool,
        hide_workspace_str: bool,
    ) -> Dict[str, List[sky_cloud.CloudCapability]]:
        nonlocal echo, verbose, clouds, quiet

        enabled_clouds: Dict[str, List[sky_cloud.CloudCapability]] = {}
        disabled_clouds: Dict[str, List[sky_cloud.CloudCapability]] = {}

        def check_one_cloud_one_capability(
            payload: Tuple[Tuple[str, Union[sky_clouds.Cloud, ModuleType]],
                           sky_cloud.CloudCapability, bool]
        ) -> Optional[Tuple[sky_cloud.CloudCapability, bool, Optional[Union[
                str, Dict[str, str]]]]]:
            cloud_tuple, capability, allowed = payload
            if not allowed:
                return (capability, False, f'{cloud_tuple[0]} is not included '
                        'in allowed_clouds in ~/.sky/config.yaml')
            with skypilot_config.local_active_workspace_ctx(
                    current_workspace_name):
                # Have to override again for specific thread, as the
                # local_active_workspace_ctx is thread-local.
                _, cloud = cloud_tuple
                try:
                    if (contexts_to_check is not None and
                            cloud_tuple[0] == _KUBERNETES_REPR and
                            capability == sky_cloud.CloudCapability.COMPUTE):
                        ok, reason = _check_kubernetes_contexts(
                            contexts_to_check, current_workspace_name)
                    else:
                        ok, reason = cloud.check_credentials(capability)
                except exceptions.NotSupportedError:
                    return None
                except Exception:  # pylint: disable=broad-except
                    ok, reason = False, traceback.format_exc()
                if not isinstance(reason, dict):
                    reason = reason.strip() if reason else None
                return (capability, ok, reason)

        def get_cloud_tuple(
                cloud_name: str
        ) -> Tuple[str, Union[sky_clouds.Cloud, ModuleType]]:
            # Validates cloud_name and returns a tuple of the cloud's name and
            # the cloud object. Includes special handling for storage-only
            # providers (Cloudflare, CoreWeave, VastData, Akave, HuggingFace).
            if cloud_name.lower().startswith('cloudflare'):
                return cloudflare.NAME, cloudflare
            elif cloud_name.lower().startswith('coreweave'):
                return coreweave.NAME, coreweave
            elif cloud_name.lower().startswith('vastdata'):
                return vastdata.NAME, vastdata
            elif cloud_name.lower().startswith('akave'):
                return akave.NAME, akave
            elif cloud_name.lower().startswith('huggingface'):
                return huggingface.NAME, huggingface
            else:
                try:
                    cloud_obj = registry.CLOUD_REGISTRY.from_str(cloud_name)
                except ValueError:
                    all_clouds = sorted(c.lower() for c in get_all_clouds())
                    with ux_utils.print_exception_no_traceback():
                        raise ValueError(f'Cloud {cloud_name!r} is not a valid '
                                         f'cloud among {all_clouds}') from None
                assert cloud_obj is not None, f'Cloud {cloud_name!r} not found'
                return repr(cloud_obj), cloud_obj

        if clouds is not None:
            cloud_list = clouds
            check_explicit = True
        else:
            cloud_list = get_all_clouds()
            check_explicit = False

        clouds_to_check = [get_cloud_tuple(c) for c in cloud_list]

        # Use allowed_clouds from config if it exists, otherwise check all
        # clouds. Also validate names with get_cloud_tuple.
        config_allowed_cloud_names = sorted([
            get_cloud_tuple(c)[0] for c in skypilot_config.get_nested((
                'allowed_clouds',), get_all_clouds())
        ])

        # filter out the clouds that are disabled in the workspace config
        workspace_disabled_clouds = []
        workspace_cloud_capabilities: Dict[
            str, List[sky_cloud.CloudCapability]] = {}
        for cloud in config_allowed_cloud_names:
            cloud_config = skypilot_config.get_workspace_cloud(
                cloud, workspace=current_workspace_name)
            cloud_disabled = cloud_config.get('disabled', False)
            if cloud_disabled:
                workspace_disabled_clouds.append(cloud)
            else:
                specified_capabilities = _get_workspace_cloud_capabilities(
                    current_workspace_name, cloud)
                if specified_capabilities:
                    # filter the capabilities to only the ones passed
                    # in as argument to this function
                    workspace_cloud_capabilities[cloud] = [
                        enabled_capability
                        for enabled_capability in specified_capabilities
                        if enabled_capability in capabilities
                    ]
                    # mark capabilities that are not enabled
                    # in the workspace config as disabled
                    for capability in capabilities:
                        if capability not in workspace_cloud_capabilities[
                                cloud]:
                            disabled_clouds.setdefault(cloud,
                                                       []).append(capability)

        config_allowed_cloud_names = [
            c for c in config_allowed_cloud_names
            if c not in workspace_disabled_clouds
        ]
        # Only a run over every cloud and capability may record the config it
        # saw: a narrower one would cancel the refresh a config change is due.
        records_allowed_clouds = (persist and clouds is None and
                                  set(capabilities) == set(
                                      sky_cloud.ALL_CAPABILITIES))
        if (persist and not records_allowed_clouds and not _same_cloud_names(
                global_user_state.get_allowed_clouds(current_workspace_name),
                config_allowed_cloud_names)):
            # A scoped run still prunes the cached clouds to this config, so
            # forget the old one: changing the config back must refresh too.
            global_user_state.set_allowed_clouds(_STALE_ALLOWED_CLOUDS,
                                                 current_workspace_name)

        # Use disallowed_cloud_names for logging the clouds that will be
        # disabled because they are not included in allowed_clouds in
        # config.yaml.
        disallowed_cloud_names = [
            c for c in get_all_clouds() if c not in config_allowed_cloud_names
        ]

        combinations = []
        for c in clouds_to_check:
            allowed = c[0] in config_allowed_cloud_names
            if allowed or check_explicit:
                for capability in workspace_cloud_capabilities.get(
                        c[0], capabilities):
                    combinations.append((c, capability, allowed))

        cloud2ctx2text: Dict[str, Dict[str, str]] = {}

        workspace_str = (
            ' for workspace: '
            f'{skypilot_config.get_workspace_name(current_workspace_name)!r}')
        if hide_workspace_str:
            workspace_str = ''
        with rich_utils.safe_status(
                ux_utils.spinner_message(
                    f'Checking infra choices{workspace_str}...')):
            check_results = subprocess_utils.run_in_parallel(
                check_one_cloud_one_capability, combinations)

        check_results_dict: Dict[
            Tuple[str, Union[sky_clouds.Cloud, ModuleType]],
            List[Tuple[sky_cloud.CloudCapability, bool,
                       Optional[Union[str, Dict[str, str]]]]]] = (
                           collections.defaultdict(list))
        for combination, check_result in zip(combinations, check_results):
            if check_result is None:
                continue
            capability, ok, ctx2text = check_result
            cloud_tuple, _, _ = combination
            cloud_repr = cloud_tuple[0]
            if isinstance(ctx2text, dict):
                cloud2ctx2text[cloud_repr] = ctx2text
            if ok:
                enabled_clouds.setdefault(cloud_repr, []).append(capability)
            else:
                disabled_clouds.setdefault(cloud_repr, []).append(capability)
            check_results_dict[cloud_tuple].append(check_result)

        if not hide_per_cloud_details:
            for cloud_tuple, check_result_list in sorted(
                    check_results_dict.items(), key=lambda item: item[0][0]):
                _print_checked_cloud(echo, verbose, cloud_tuple,
                                     check_result_list,
                                     cloud2ctx2text.get(cloud_tuple[0], {}))

        # Determine the set of enabled clouds: (previously enabled clouds +
        # newly enabled clouds - newly disabled clouds) intersected with
        # config_allowed_clouds, if specified in config.yaml.
        # This means that if a cloud is already enabled and is not included in
        # allowed_clouds in config.yaml, it will be disabled.
        all_enabled_clouds: Set[str] = set()
        for capability in capabilities:
            # Cloudflare, CoreWeave, VastData, Akave, and HuggingFace are not
            # real clouds in registry.CLOUD_REGISTRY, and should not be
            # inserted into the DB
            # (otherwise `sky launch` and other code would error out when it's
            # trying to look it up in the registry).
            enabled_clouds_set = {
                cloud for cloud, capabilities in enabled_clouds.items()
                if capability in capabilities and not _is_storage_only(cloud)
            }
            disabled_clouds_set = {
                cloud for cloud, capabilities in disabled_clouds.items()
                if capability in capabilities and not _is_storage_only(cloud)
            }
            config_allowed_clouds_set = {
                cloud for cloud in config_allowed_cloud_names
                if not _is_storage_only(cloud)
            }
            previously_enabled_clouds_set = {
                repr(cloud)
                for cloud in global_user_state.get_cached_enabled_clouds(
                    capability, current_workspace_name)
            }
            enabled_clouds_for_capability = (config_allowed_clouds_set & (
                (previously_enabled_clouds_set | enabled_clouds_set) -
                disabled_clouds_set))

            if persist:
                global_user_state.set_enabled_clouds(
                    list(enabled_clouds_for_capability), capability,
                    current_workspace_name)
            all_enabled_clouds = all_enabled_clouds.union(
                enabled_clouds_for_capability)

        # Record the config only after the cached clouds follow it, or a read
        # meanwhile (or after a failed check) skips the refresh it still needs.
        if records_allowed_clouds:
            global_user_state.set_allowed_clouds(
                list(config_allowed_cloud_names), current_workspace_name)

        # Persist the per-(cloud, context) status so downstream consumers
        # (dashboard endpoints, plugins, etc.) can read it without
        # re-running cloud probes. Full-workspace runs replace the row;
        # scoped runs (clouds is not None) merge at cloud granularity.
        # Wrapped in try/except: this row is a cache, and the
        # source-of-truth enabled_clouds_<workspace>_<cap>[_<user>] rows have
        # already been written above. A transient DB failure or
        # unsupported dialect must not fail the user-visible
        # `sky check` command.
        if persist:
            try:
                results_to_persist = _build_check_results(
                    cloud2ctx2text, check_results_dict)
                global_user_state.set_check_results(
                    results_to_persist,
                    current_workspace_name,
                    is_full_workspace_run=(clouds is None),
                )
            except Exception as e:  # pylint: disable=broad-except
                label = skypilot_config.workspace_label(current_workspace_name)
                logger.warning(f'Failed to persist check_results for '
                               f'workspace {label}: {e}')

        echo(
            _summary_message(enabled_clouds, cloud2ctx2text,
                             current_workspace_name, hide_workspace_str,
                             disallowed_cloud_names))

        return enabled_clouds

    # --- Main check_capabilities logic ---

    if workspace is not None:
        # Check only the specified workspace. Without persisting, reading it is
        # enough: nothing shared is written.
        if workspace not in available_workspaces and (
                persist or workspace not in readable_workspaces):
            with ux_utils.print_exception_no_traceback():
                raise ValueError(
                    _workspace_not_checkable_message(workspace,
                                                     readable_workspaces,
                                                     writable_workspaces))

        # Always show details for single specified check (if verbose)
        hide_per_cloud_details_flag = False
        with skypilot_config.local_active_workspace_ctx(workspace):
            enabled_ws_clouds = _execute_check_logic_for_workspace(
                workspace, hide_per_cloud_details_flag, hide_workspace_str)
            all_workspaces_results[workspace] = enabled_ws_clouds
    else:
        # Check all workspaces
        workspaces_to_check = available_workspaces

        hide_per_cloud_details_flag = (not verbose and clouds is None and
                                       len(workspaces_to_check) > 1)

        for ws_name in workspaces_to_check:
            if not hide_workspace_str:
                echo('\nChecking enabled infra for workspace: '
                     f'{skypilot_config.get_workspace_name(ws_name)!r}')
            with skypilot_config.local_active_workspace_ctx(ws_name):
                enabled_ws_clouds = _execute_check_logic_for_workspace(
                    ws_name, hide_per_cloud_details_flag, hide_workspace_str)
                all_workspaces_results[ws_name] = enabled_ws_clouds

    # Global "To enable a cloud..." message, printed once if relevant
    if not quiet:
        echo(
            click.style(
                '\nTo enable a cloud, follow the hints above and rerun: ',
                dim=True) + click.style('sky check', bold=True) + '\n' +
            click.style(
                'If any problems remain, refer to detailed docs at: '
                'https://docs.skypilot.co/en/latest/getting-started/installation.html',  # pylint: disable=line-too-long
                dim=True))

    return all_workspaces_results


def _workspace_label(workspace: str) -> str:
    """The workspace's name if the caller can read it, else its id."""
    # Import here to avoid circular import:
    # pylint: disable=import-outside-toplevel
    from sky.workspaces import core as workspaces_core
    return workspaces_core.workspace_label_for_caller(workspace)


def _workspace_not_checkable_message(workspace: str, readable: Set[str],
                                     writable: Set[str]) -> str:
    """Why the caller cannot check `workspace`, naming the caller.

    A workspace the caller cannot read is reported as "not found or not
    accessible", so the error does not reveal whether it exists.
    """
    user = common_utils.get_current_user()
    caller = f'user {user.name!r} ({user.id})'
    label = _workspace_label(workspace)
    if writable:
        names = ', '.join(
            sorted(skypilot_config.get_workspace_name(w) for w in writable))
        hint = f'Workspaces this user can write: {names}.'
    else:
        hint = 'This user cannot write to any workspace.'
    if workspace in readable:
        return (f'Workspace {label!r} is read-only for {caller}; checking '
                f'its infra needs write access. {hint}')
    return (f'Workspace {label!r} is not found or not accessible to '
            f'{caller}. {hint}')


def check_capability(
    capability: sky_cloud.CloudCapability,
    quiet: bool = False,
    verbose: bool = False,
    clouds: Optional[Iterable[str]] = None,
    workspace: Optional[str] = None,
    persist: bool = True,
) -> Dict[str, List[str]]:
    clouds_with_capability = collections.defaultdict(list)
    workspace_enabled_clouds = check_capabilities(quiet,
                                                  verbose,
                                                  clouds, [capability],
                                                  workspace,
                                                  persist=persist)
    for workspace, enabled_clouds in workspace_enabled_clouds.items():
        for cloud, capabilities in enabled_clouds.items():
            if capability in capabilities:
                clouds_with_capability[workspace].append(cloud)
    return clouds_with_capability


def check(
    quiet: bool = False,
    verbose: bool = False,
    clouds: Optional[Iterable[str]] = None,
    workspace: Optional[str] = None,
    workspace_ref: Optional[str] = None,
    kubernetes_contexts: Optional[Iterable[str]] = None,
) -> Dict[str, Dict[str, List[str]]]:
    if workspace is not None:
        # Import here to avoid circular import:
        # pylint: disable=import-outside-toplevel
        from sky.workspaces import core as workspaces_core
        workspaces_core.check_workspace_permission(
            common_utils.get_current_user(),
            workspace,
            workspace_ref=workspace_ref)
    capabilities_result = check_capabilities(
        quiet,
        verbose,
        clouds,
        sky_cloud.ALL_CAPABILITIES,
        workspace,
        kubernetes_contexts=kubernetes_contexts)
    # Convert CloudCapability enums to strings for JSON serialization.
    result: Dict[str, Dict[str, List[str]]] = {}
    for ws_name, clouds_with_caps in capabilities_result.items():
        result[ws_name] = {
            cloud: [cap.value for cap in caps
                   ] for cloud, caps in clouds_with_caps.items()
        }
    return result


def check_for_request(
    quiet: bool = False,
    verbose: bool = False,
    clouds: Optional[Iterable[str]] = None,
    workspace: Optional[str] = None,
) -> Dict[str, Dict[str, List[str]]]:
    """`POST /check`: `check`, with `workspace` as typed by the user.

    In-process callers hold workspace ids and call `check` directly.
    """
    workspace_ref = workspace
    if workspace is not None:
        workspace = skypilot_config.resolve_workspace_ref(workspace)
    return check(quiet=quiet,
                 verbose=verbose,
                 clouds=clouds,
                 workspace=workspace,
                 workspace_ref=workspace_ref)


def _caller_access_sets() -> Tuple[Set[str], Set[str]]:
    """The workspaces the caller can read, and those it can write."""
    # Import here to avoid circular import:
    # pylint: disable=import-outside-toplevel
    from sky.workspaces import core as workspaces_core
    return workspaces_core.get_workspace_access_sets()


def _caller_may_store(workspace: str) -> bool:
    """Whether a refresh by the caller may rewrite `workspace`'s cached rows.

    Only its writers may. A caller who can only read it (e.g. a non-member of a
    read-only workspace) gets fresh answers that are not stored.
    """
    _, writable = _caller_access_sets()
    return workspace in writable


def _clouds_from_names(names: Iterable[str]) -> List[sky_clouds.Cloud]:
    clouds_from_names = (registry.CLOUD_REGISTRY.from_str(name)
                         for name in names
                         if not _is_storage_only(name))
    return [cloud for cloud in clouds_from_names if cloud is not None]


def _config_fingerprint() -> str:
    """A digest of the current request's merged config."""
    config = skypilot_config.to_dict()
    try:
        text = json.dumps(config, sort_keys=True, default=str)
    except TypeError:
        # Keys of mixed types (e.g. a label keyed by a number) cannot be sorted.
        text = repr(config)
    return hashlib.sha256(text.encode()).hexdigest()


# Process-wide rather than per request: `/validate` runs in the API server
# process, which clears request caches at the start of every request. Locked
# because the server's request threads share it.
@cachetools.cached(cachetools.TTLCache(maxsize=64, ttl=60),
                   lock=threading.Lock())
def _unstored_enabled_cloud_names(workspace: str,
                                  capability: sky_cloud.CloudCapability,
                                  config_fingerprint: str) -> Tuple[str, ...]:
    """Probes `workspace`'s enabled clouds without storing them.

    Probed at most once a minute per config rather than on every call. The
    probe uses the server's credentials and the request's merged config (e.g.
    Kubernetes allowed contexts), not the caller, so requests that share a
    config share one probe. An answer may be up to a minute old, and only
    while the workspace has no stored rows. A hit skips `check_capabilities`'
    access check: callers must check that the caller can read `workspace`
    first.
    """
    del config_fingerprint
    logger.debug(f'Probing enabled clouds of workspace {workspace!r} without '
                 'storing them: the caller cannot write it.')
    try:
        return tuple(
            check_capability(capability,
                             quiet=True,
                             workspace=workspace,
                             persist=False).get(workspace, []))
    except SystemExit:
        # Same as the stored path: no cloud enabled.
        return ()


_ReaderRechecked = Dict[Tuple[str, sky_cloud.CloudCapability, str], Set[str]]
_READER_RECHECKED_VAR = 'check.reader_rechecked'


def _reader_rechecked() -> _ReaderRechecked:
    """Clouds that non-storing callers' re-checks found enabled in this request.

    Keyed by workspace, capability and config fingerprint. `recheck_clouds`
    adds to it, so later reads in the same request see what the re-check found
    without it being stored. Reads only look up, so they add no entries. This
    relies on the re-check and those reads running in one request in one
    process under one config, as they do within `Optimizer.optimize`.

    It holds state rather than a recomputable result, so nothing may expire,
    evict or clear an entry before the request ends: it lives in the request's
    context, which requests sharing the process do not share.
    """
    ctx = context_lib.get()
    if ctx is None:
        return _process_reader_rechecked()
    return ctx.vars.setdefault(_READER_RECHECKED_VAR, {})


# Without a context the process runs one request at a time, and clears this
# at each request start.
@annotations.lru_cache(scope='request', maxsize=1)
def _process_reader_rechecked() -> _ReaderRechecked:
    return {}


def get_cached_enabled_clouds_or_refresh(
        capability: sky_cloud.CloudCapability,
        raise_if_no_cloud_access: bool = False) -> List[sky_clouds.Cloud]:
    """Returns cached enabled clouds and if no cloud is enabled, refresh.

    This function will perform a refresh if no public cloud is enabled.

    Args:
        raise_if_no_cloud_access: if True, raise an exception if no public
            cloud is enabled.

    Raises:
        exceptions.NoCloudAccessError: if no public cloud is enabled and
            raise_if_no_cloud_access is set to True.
    """
    active_workspace = skypilot_config.get_active_workspace()
    allowed_clouds_changed = False
    cached_allowed_clouds = global_user_state.get_allowed_clouds(
        active_workspace)
    skypilot_config_allowed_clouds = _get_workspace_allowed_clouds(
        active_workspace)
    if not _same_cloud_names(cached_allowed_clouds,
                             skypilot_config_allowed_clouds):
        allowed_clouds_changed = True

    cached_enabled_clouds = global_user_state.get_cached_enabled_clouds(
        capability, active_workspace)
    may_store: Optional[bool] = None
    if not cached_enabled_clouds or allowed_clouds_changed:
        readable, writable = _caller_access_sets()
        may_store = active_workspace in writable
        if may_store:
            try:
                if allowed_clouds_changed:
                    # One allowed_clouds row covers every capability: refresh
                    # them all, or the others never see the config change.
                    check_capabilities(quiet=True, workspace=active_workspace)
                    global_user_state.set_allowed_clouds(
                        skypilot_config_allowed_clouds, active_workspace)
                else:
                    check_capability(capability,
                                     quiet=True,
                                     workspace=active_workspace)
            except SystemExit:
                # If no cloud is enabled, check() will raise SystemExit.
                # Here we catch it and raise the exception later only if
                # raise_if_no_cloud_access is set to True.
                pass
            cached_enabled_clouds = global_user_state.get_cached_enabled_clouds(
                capability, active_workspace)
        else:
            if active_workspace not in readable:
                with ux_utils.print_exception_no_traceback():
                    raise ValueError(
                        _workspace_not_checkable_message(
                            active_workspace, readable, writable))
            cached_enabled_clouds = _clouds_from_names(
                _unstored_enabled_cloud_names(active_workspace, capability,
                                              _config_fingerprint()))
    rechecked: Set[str] = set()
    reader_rechecked = _reader_rechecked()
    if reader_rechecked:  # Skips the fingerprint in the usual, empty case.
        rechecked = reader_rechecked.get(
            (active_workspace, capability, _config_fingerprint()), set())
    if rechecked:
        known = {repr(cloud) for cloud in cached_enabled_clouds}
        cached_enabled_clouds = cached_enabled_clouds + _clouds_from_names(
            sorted(rechecked - known))
    if raise_if_no_cloud_access and not cached_enabled_clouds:
        if may_store is None:
            may_store = _caller_may_store(active_workspace)
        if may_store:
            hint = 'Run: '
        else:
            # The caller's own `sky check` cannot refresh this workspace.
            hint = (f'Ask a member of workspace '
                    f'{_workspace_label(active_workspace)!r} or an admin to '
                    'run: ')
        with ux_utils.print_exception_no_traceback():
            raise exceptions.NoCloudAccessError(
                f'Cloud access is not set up. {hint}'
                f'{colorama.Style.BRIGHT}sky check{colorama.Style.RESET_ALL}')
    return cached_enabled_clouds


def recheck_clouds(capability: sky_cloud.CloudCapability,
                   clouds: Iterable[str]) -> Set[str]:
    """Re-checks `clouds` in the active workspace; returns the enabled ones.

    A writer stores the result. For a caller who cannot, it is kept for the
    rest of the request, so `get_cached_enabled_clouds_or_refresh` includes it.
    """
    workspace = skypilot_config.get_active_workspace()
    persist = _caller_may_store(workspace)
    enabled = set(
        check_capability(capability,
                         quiet=True,
                         clouds=clouds,
                         workspace=workspace,
                         persist=persist).get(workspace, []))
    if not persist:
        _reader_rechecked().setdefault(
            (workspace, capability, _config_fingerprint()),
            set()).update(enabled)
    return enabled


def get_cloud_credential_file_mounts(
        excluded_clouds: Optional[Iterable[sky_clouds.Cloud]]
) -> Dict[str, str]:
    """Returns the files necessary to access all clouds.

    Returns a dictionary that will be added to a task's file mounts
    and a list of patterns that will be excluded (used as rsync_exclude).
    """
    # Uploading credentials for all clouds instead of only sky check
    # enabled clouds because users may have partial credentials for some
    # clouds to access their specific resources (e.g. cloud storage) but
    # not have the complete credentials to pass sky check.
    clouds = registry.CLOUD_REGISTRY.values()
    file_mounts = {}
    for cloud in clouds:
        if (excluded_clouds is not None and
                sky_clouds.cloud_in_iterable(cloud, excluded_clouds)):
            continue
        cloud_file_mounts = cloud.get_credential_file_mounts()
        for remote_path, local_path in cloud_file_mounts.items():
            if os.path.exists(os.path.expanduser(local_path)):
                file_mounts[remote_path] = os.path.realpath(
                    os.path.expanduser(local_path))
    # Currently, get_cached_enabled_clouds_or_refresh() does not support
    # storage-only clouds as only clouds with computing instances are
    # marked as enabled by skypilot.
    # TODO (kyuds): recognize storage-only clouds as clouds.
    r2_is_enabled, _ = cloudflare.check_storage_credentials()
    if r2_is_enabled:
        r2_credential_mounts = cloudflare.get_credential_file_mounts()
        file_mounts.update(r2_credential_mounts)

    coreweave_is_enabled, _ = coreweave.check_storage_credentials()
    if coreweave_is_enabled:
        coreweave_credential_mounts = coreweave.get_credential_file_mounts()
        file_mounts.update(coreweave_credential_mounts)

    vastdata_is_enabled, _ = vastdata.check_storage_credentials()
    if vastdata_is_enabled:
        vastdata_credential_mounts = vastdata.get_credential_file_mounts()
        file_mounts.update(vastdata_credential_mounts)

    akave_is_enabled, _ = akave.check_storage_credentials()
    if akave_is_enabled:
        akave_credential_mounts = akave.get_credential_file_mounts()
        file_mounts.update(akave_credential_mounts)

    hf_is_enabled, _ = huggingface.check_storage_credentials()
    if hf_is_enabled:
        hf_credential_mounts = huggingface.get_credential_file_mounts()
        file_mounts.update(hf_credential_mounts)
    return file_mounts


def _print_checked_cloud(
    echo: Callable,
    verbose: bool,
    cloud_tuple: Tuple[str, Union[sky_clouds.Cloud, ModuleType]],
    cloud_capabilities: List[Tuple[sky_cloud.CloudCapability, bool,
                                   Optional[Union[str, Dict[str, str]]]]],
    ctx2text: Dict[str, str],
) -> None:
    """Prints whether a cloud is enabled, and the capabilities that are enabled.
    If any hints (for enabled capabilities) or
    reasons (for disabled capabilities) are provided, they will be printed.

    Args:
        echo: The function to use to print the message.
        verbose: Whether to print the verbose output.
        cloud_tuple: The cloud to print the capabilities for.
        cloud_capabilities: The capabilities for the cloud.
    """

    def _yellow_color(str_to_format: str) -> str:
        return (f'{colorama.Fore.LIGHTYELLOW_EX}'
                f'{str_to_format}'
                f'{colorama.Style.RESET_ALL}')

    cloud_repr, cloud = cloud_tuple
    # Print the capabilities for the cloud.
    # consider cloud enabled if any capability is enabled.
    enabled_capabilities: List[sky_cloud.CloudCapability] = []
    hints_to_capabilities: Dict[str, List[sky_cloud.CloudCapability]] = {}
    reasons_to_capabilities: Dict[str, List[sky_cloud.CloudCapability]] = {}
    for capability, ok, reason in cloud_capabilities:
        if ok:
            enabled_capabilities.append(capability)
        # `dict` reasons for K8s and SSH will be printed in detail in
        # _format_enabled_cloud. Skip here unless the cloud is disabled.
        if not isinstance(reason, str):
            if not ok and isinstance(
                    cloud_tuple[1],
                (sky_clouds.SSH, sky_clouds.Kubernetes, sky_clouds.Slurm)):
                if reason is not None:
                    reason_str = _format_context_details(cloud_tuple[1],
                                                         show_details=True,
                                                         ctx2text=reason)
                    reason_str = '\n'.join(
                        '    ' + line for line in reason_str.splitlines())
                    reasons_to_capabilities.setdefault(reason_str,
                                                       []).append(capability)
            continue
        if ok:
            if reason is not None:
                hints_to_capabilities.setdefault(reason, []).append(capability)
        elif reason is not None:
            reasons_to_capabilities.setdefault(reason, []).append(capability)
    style_str = f'{colorama.Style.DIM}'
    status_msg: str = 'disabled'
    capability_string: str = ''
    detail_string: str = ''
    activated_account: Optional[str] = None
    if enabled_capabilities:
        style_str = f'{colorama.Fore.GREEN}{colorama.Style.NORMAL}'
        status_msg = 'enabled'
        capability_string = f'[{", ".join(enabled_capabilities)}]'
        if verbose and isinstance(cloud, sky_cloud.Cloud):
            activated_account = cloud.get_active_user_identity_str()
        if isinstance(
                cloud_tuple[1],
            (sky_clouds.SSH, sky_clouds.Kubernetes, sky_clouds.Slurm)):
            detail_string = _format_context_details(cloud_tuple[1],
                                                    show_details=True,
                                                    ctx2text=ctx2text)
    echo(
        click.style(
            f'{style_str}  {cloud_repr}: {status_msg} {capability_string}'
            f'{colorama.Style.RESET_ALL}{detail_string}'))
    if activated_account is not None:
        echo(f'    Activated account: {activated_account}')
    for reason, capabilities in hints_to_capabilities.items():
        echo(f'    Hint [{", ".join(capabilities)}]: {_yellow_color(reason)}')
    for reason, capabilities in reasons_to_capabilities.items():
        echo(f'    Reason [{", ".join(capabilities)}]: {reason}')


def _green_color(str_to_format: str) -> str:
    return f'{colorama.Fore.GREEN}{str_to_format}{colorama.Style.RESET_ALL}'


def _shadowing_contexts_for_caller(contexts: Iterable[str]) -> List[str]:
    """The contexts whose names the caller is warned about, if they shadow.

    A warning that the display name of one of `contexts` is also the name of
    a context tells that this context exists. So the names compared are the
    contexts the caller can read: all of them for an admin and off the API
    server, otherwise those of the workspaces the caller can read. A display
    name shadowed by a context the caller cannot read gets no warning for
    this caller; an admin still gets it.
    """
    display_names = kubernetes_utils.get_context_display_names()
    if not any(context in display_names for context in contexts):
        # Nothing to warn about: skip listing the contexts.
        return []
    # Import here to avoid circular import:
    # pylint: disable=import-outside-toplevel
    from sky.workspaces import visibility
    readable = visibility.kubernetes_contexts_for_caller()
    all_contexts = kubernetes_utils.get_all_kube_context_names()
    if readable is None:
        return all_contexts
    return [context for context in all_contexts if context in readable]


def _format_context_details(cloud: Union[str, sky_clouds.Cloud],
                            show_details: bool,
                            ctx2text: Optional[Dict[str, str]] = None) -> str:
    if isinstance(cloud, str):
        cloud_type = registry.CLOUD_REGISTRY.from_str(cloud)
        assert cloud_type is not None
    else:
        cloud_type = cloud
    if isinstance(cloud_type, sky_clouds.SSH):
        # Pools set up or not, but only those this workspace allows, as for
        # Kubernetes contexts: others may belong to workspaces the caller
        # cannot see.
        contexts = sky_clouds.SSH.allowed_node_pool_contexts()
    elif isinstance(cloud_type, sky_clouds.Slurm):
        # Get the cluster names from SLURM config
        contexts = sky_clouds.Slurm.existing_allowed_clusters()
    else:
        assert isinstance(cloud_type, sky_clouds.Kubernetes)
        contexts = sky_clouds.Kubernetes.existing_allowed_contexts()
        if ctx2text is not None:
            # A check limited to some contexts lists only those.
            contexts = [c for c in contexts if c in ctx2text]

    filtered_contexts = []
    for context in contexts:
        if not show_details:
            # Skip
            if (ctx2text is None or context not in ctx2text or
                    'disabled' in ctx2text[context]):
                continue
        filtered_contexts.append(context)

    if not filtered_contexts:
        return ''

    def _red_color(str_to_format: str) -> str:
        return (f'{colorama.Fore.LIGHTRED_EX}'
                f'{str_to_format}'
                f'{colorama.Style.RESET_ALL}')

    def _dim_color(str_to_format: str) -> str:
        return (f'{colorama.Style.DIM}'
                f'{str_to_format}'
                f'{colorama.Style.RESET_ALL}')

    def _yellow_color(str_to_format: str) -> str:
        return (f'{colorama.Fore.LIGHTYELLOW_EX}'
                f'{str_to_format}'
                f'{colorama.Style.RESET_ALL}')

    is_kubernetes = not isinstance(cloud_type,
                                   (sky_clouds.SSH, sky_clouds.Slurm))
    shadowing_contexts = (_shadowing_contexts_for_caller(filtered_contexts)
                          if is_kubernetes else [])

    # Format the context info with consistent styling
    contexts_formatted = []
    for i, context in enumerate(filtered_contexts):
        if isinstance(cloud_type, sky_clouds.SSH):
            # TODO: This is a hack to remove the 'ssh-' prefix from the
            # context name. Once we have a separate kubeconfig for SSH,
            # this will not be required.
            cleaned_context = common_utils.removeprefix(context, 'ssh-')
        elif isinstance(cloud_type, sky_clouds.Slurm):
            cleaned_context = context
        else:
            cleaned_context = (
                kubernetes_utils.format_context_with_display_name(context))
        symbol = (ux_utils.INDENT_LAST_SYMBOL if i == len(filtered_contexts) -
                  1 else ux_utils.INDENT_SYMBOL)
        text_suffix = ''
        if show_details:
            if ctx2text is not None:
                if context in ctx2text:
                    text_suffix = f': {ctx2text[context]}'
                else:
                    # Default case - not set up
                    text_suffix = (': ' + _red_color('disabled. ') + _dim_color(
                        'Reason: Not set up. Use '
                        '`sky ssh up --infra '
                        f'{common_utils.removeprefix(context, "ssh-")}` '
                        'to set up.'))
        if is_kubernetes:
            shadowed = kubernetes_utils.get_shadowed_display_name(
                context, shadowing_contexts)
            if shadowed is not None:
                text_suffix += _yellow_color(
                    f' Warning: display name {shadowed!r} is also the name '
                    f'of a context, so `--infra k8s/{shadowed}` selects '
                    'that context. Use a different display name, or '
                    f'`--infra k8s/{context}`.')
        contexts_formatted.append(
            f'\n    {symbol}{cleaned_context}{text_suffix}')
    if isinstance(cloud_type, sky_clouds.SSH):
        identity_str = 'SSH Node Pools'
    elif isinstance(cloud_type, sky_clouds.Slurm):
        identity_str = 'Allowed clusters'
    else:
        identity_str = 'Allowed contexts'
    return f'\n    {identity_str}:{"".join(contexts_formatted)}'


def _format_enabled_cloud(cloud_name: str,
                          capabilities: List[sky_cloud.CloudCapability],
                          ctx2text: Optional[Dict[str, str]] = None) -> str:
    """Format the summary of enabled cloud and its enabled capabilities.

    Args:
        cloud_name: The name of the cloud.
        capabilities: The capabilities of the cloud.

    Returns:
        A string of the formatted cloud and capabilities.
    """
    cloud_and_capabilities = f'{cloud_name} [{", ".join(capabilities)}]'
    title = _green_color(cloud_and_capabilities)

    if cloud_name in [
            repr(sky_clouds.Kubernetes()),
            repr(sky_clouds.SSH()),
            repr(sky_clouds.Slurm())
    ]:
        return (f'{title}' + _format_context_details(
            cloud_name, show_details=False, ctx2text=ctx2text))
    return _green_color(cloud_and_capabilities)


def _summary_message(
    enabled_clouds: Dict[str, List[sky_cloud.CloudCapability]],
    cloud2ctx2text: Dict[str, Dict[str, str]],
    current_workspace_name: str,
    hide_workspace_str: bool,
    disallowed_cloud_names: List[str],
) -> str:
    if not enabled_clouds:
        enabled_clouds_str = '\n  No infra to check/enabled.'
    else:
        enabled_clouds_str = '\n  ' + '\n  '.join([
            _format_enabled_cloud(cloud, capabilities,
                                  cloud2ctx2text.get(cloud, None))
            for cloud, capabilities in sorted(enabled_clouds.items(),
                                              key=lambda item: item[0])
        ])

    workspace_str = (
        ' for workspace: '
        f'{skypilot_config.get_workspace_name(current_workspace_name)!r}')
    if hide_workspace_str:
        workspace_str = ''

    disallowed_clouds_hint = ''
    if disallowed_cloud_names:
        disable_for_workspace_hint = (
            ' or disabled for this workspace '
            f'{skypilot_config.get_workspace_name(current_workspace_name)!r}')
        if hide_workspace_str:
            disable_for_workspace_hint = ''
        disallowed_clouds_hint = (
            '\nNote: The following clouds were disabled because they were not '
            'included in allowed_clouds in ~/.sky/config.yaml'
            f'{disable_for_workspace_hint}: '
            f'{", ".join([c for c in disallowed_cloud_names])}')

    return (f'\n{colorama.Fore.GREEN}{PARTY_POPPER_EMOJI} '
            f'Enabled infra{workspace_str} '
            f'{PARTY_POPPER_EMOJI}'
            f'{colorama.Style.RESET_ALL}{enabled_clouds_str}'
            f'{disallowed_clouds_hint}')

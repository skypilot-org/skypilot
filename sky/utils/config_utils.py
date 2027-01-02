"""Utilities for nested config."""
import copy
import json
from typing import Any, Dict, List, Optional, Tuple

from sky import exceptions
from sky import sky_logging
from sky.utils import yaml_utils

logger = sky_logging.init_logger(__name__)

_MISSING = object()

_REGION_CONFIG_CLOUDS = ['nebius', 'oci']

# Kubernetes API use list to represent dictionary fields with patch strategy
# merge and each item is indexed by the patch merge key. The following map
# maps the field name to the patch merge key.
# - If the value is a string, items are merged by that key (e.g., 'name')
# - If the value is None, the list is replaced atomically (e.g., args, command)
# Ref: https://kubernetes.io/docs/reference/generated/kubernetes-api/v1.27/
#      #podspec-v1-core
_PATCH_MERGE_KEYS = {
    'containers': 'name',
    'initContainers': 'name',
    'ephemeralContainers': 'name',
    'volumes': 'name',
    'volumeMounts': 'mountPath',
    'resourceClaims': 'name',
    'env': 'name',
    'hostAliases': 'ip',
    'topologySpreadConstraints': 'topologyKey',
    'ports': 'containerPort',
    'volumeDevices': 'devicePath',
    # Container-level DRA resource claim refs (Container.resources.claims),
    # keyed by 'name' per the Kubernetes listMapKey.
    'claims': 'name',
    # Atomic list fields - replaced entirely, not merged item-by-item
    'args': None,
    'command': None,
    # Kubernetes patch-merges imagePullSecrets by 'name', but these items are
    # credentials: unioning an admin-provided secret with a task's own would
    # keep pulling with a credential the task meant to drop. Replace instead,
    # which also lets an empty list clear inherited secrets.
    'imagePullSecrets': None,
}


class Config(Dict[str, Any]):
    """SkyPilot config that supports setting/getting values with nested keys."""

    def get_nested(
        self,
        keys: Tuple[str, ...],
        default_value: Any,
        override_configs: Optional[Dict[str, Any]] = None,
        allowed_override_keys: Optional[List[Tuple[str, ...]]] = None,
        disallowed_override_keys: Optional[List[Tuple[str,
                                                      ...]]] = None) -> Any:
        """Gets a nested key.

        If any key is not found, or any intermediate key does not point to a
        dict value, returns 'default_value'.

        Args:
            keys: A tuple of strings representing the nested keys.
            default_value: The default value to return if the key is not found.
            override_configs: A dict of override configs with the same schema as
                the config file, but only containing the keys to override.
            allowed_override_keys: A list of keys that are allowed to be
                overridden.
            disallowed_override_keys: A list of keys that are disallowed to be
                overridden.

        Returns:
            The value of the nested key, or 'default_value' if not found.
        """
        if override_configs is None:
            # Nothing is merged, so only the result needs copying.
            value = _get_nested(self, keys, _MISSING)
            return default_value if value is _MISSING else copy.deepcopy(value)
        config = _copy_for_lookup(self, keys, override_configs)
        config = _recursive_update(config, override_configs,
                                   allowed_override_keys,
                                   disallowed_override_keys)
        return _get_nested(config, keys, default_value, pop=False)

    def set_nested(self, keys: Tuple[str, ...], value: Any) -> None:
        """In-place sets a nested key to value.

        Like get_nested(), if any key is not found, this will not raise an
        error.
        """
        override = {}
        for i, key in enumerate(reversed(keys)):
            if i == 0:
                override = {key: value}
            else:
                override = {key: override}
        _recursive_update(self, override)

    def pop_nested(self, keys: Tuple[str, ...], default_value: Any) -> Any:
        """Pops a nested key."""
        return _get_nested(self, keys, default_value, pop=True)

    @classmethod
    def from_dict(cls, config: Optional[Dict[str, Any]]) -> 'Config':
        if config is None:
            return cls()
        return cls(**config)


# What a redacted secret is replaced with. Matches
# provision.common.ProvisionConfig.get_redacted_config().
REDACTED_VALUE = '<redacted>'

# Config paths whose *value* is a credential, and so must never reach a log
# line or an error message. Only values are hidden -- the key stays, so a dump
# still shows that the field was set.
#
# A path component of '*' matches every key of a mapping and every element of a
# sequence. It is needed because `resources` accepts `any_of`/`ordered` lists,
# each element of which can carry its own docker login.
#
# Deliberately excluded: fields naming a credential rather than holding one --
# logs.{aws,gcp}.credentials_file and workspaces.*.nebius.credentials_file_path
# are filesystem paths, and hiding them costs debuggability while revealing
# nothing.
SENSITIVE_CONFIG_PATHS: List[Tuple[str, ...]] = [
    # A connection URI, so it embeds the database password.
    (
        'db',),
    # A bearer token for the API server: whoever reads it holds the roles of
    # the service account it was minted for.
    ('api_server', 'service_account_token'),
    # A plugin's full kubeconfig, held inline by convention under a key named
    # `kubeconfig` (e.g. a tunnel or hosting plugin pointed at the cluster it
    # operates on): it embeds a bearer token or client keys for that cluster.
    # A plugin naming a file instead (a `kubeconfig_path`-style key) is like
    # the credentials_file fields above and stays visible.
    ('plugins', '*', 'kubeconfig'),
]
for _controller in ('jobs', 'serve'):
    for _resources_path in (('resources',), ('resources', 'any_of', '*'),
                            ('resources', 'ordered', '*')):
        SENSITIVE_CONFIG_PATHS.append((_controller, 'controller') +
                                      _resources_path +
                                      ('_docker_login_config', 'password'))
del _controller, _resources_path


def register_sensitive_config_paths(paths: List[Tuple[str, ...]]) -> None:
    """Registers additional config paths whose values must not be logged.

    For config keys added outside this schema -- see
    schemas.register_plugin_property() and its siblings, and
    skypilot_config.register_task_overrideable_config_key(). A path registered
    here is redacted by redact_sensitive_values() like any built-in one, so a
    plugin that adds a credential-bearing key can keep it out of logs without
    editing this list. Mirrors provision.common.register_sensitive_fields().
    """
    SENSITIVE_CONFIG_PATHS.extend(paths)


def _redact_path(node: Any, path: Tuple[str, ...]) -> None:
    """Replaces `node`'s value at `path` with REDACTED_VALUE, in place.

    Missing intermediate keys are not an error: the paths describe every field
    that *could* hold a secret, and a given config sets few of them.
    """
    if not path:
        return
    key, rest = path[0], path[1:]
    if key == '*':
        children: Any
        if isinstance(node, dict):
            children = node.values()
        elif isinstance(node, (list, tuple)):
            children = node
        else:
            return
        for child in children:
            _redact_path(child, rest)
        return
    if not isinstance(node, dict) or key not in node:
        return
    if not rest:
        # Leave an unset field unset, so redaction cannot be mistaken for a
        # value that was actually configured.
        if node[key] is not None:
            node[key] = REDACTED_VALUE
        return
    _redact_path(node[key], rest)


def redact_sensitive_values(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Returns a copy of `config` safe to log, secret values replaced.

    Use this for every dump of a SkyPilot config into a log line or an error
    message. The input is not modified, so the live config keeps the values it
    needs.
    """
    if not config:
        return {}
    redacted = copy.deepcopy(dict(config))
    for path in SENSITIVE_CONFIG_PATHS:
        _redact_path(redacted, path)
    return redacted


def dump_redacted_yaml(config: Optional[Dict[str, Any]]) -> str:
    """Serializes a config for a log line or an error message.

    Never call yaml_utils.dump_yaml_str() on a config for that purpose: a
    config can carry credentials (see SENSITIVE_CONFIG_PATHS), and a debug dump
    is the one place they escape into somewhere durable and widely readable.
    Use this instead, wherever the destination is a log or a message rather
    than storage.
    """
    return yaml_utils.dump_yaml_str(redact_sensitive_values(config))


def _check_allowed_and_disallowed_override_keys(
    key: str,
    allowed_override_keys: Optional[List[Tuple[str, ...]]] = None,
    disallowed_override_keys: Optional[List[Tuple[str, ...]]] = None
) -> Tuple[Optional[List[Tuple[str, ...]]], Optional[List[Tuple[str, ...]]]]:
    allowed_keys_with_matched_prefix: Optional[List[Tuple[str, ...]]] = []
    disallowed_keys_with_matched_prefix: Optional[List[Tuple[str, ...]]] = []
    if allowed_override_keys is not None:
        for nested_key in allowed_override_keys:
            if key == nested_key[0]:
                if len(nested_key) == 1:
                    # Allowed key is fully matched, no need to check further.
                    allowed_keys_with_matched_prefix = None
                    break
                assert allowed_keys_with_matched_prefix is not None
                allowed_keys_with_matched_prefix.append(nested_key[1:])
        if (allowed_keys_with_matched_prefix is not None and
                not allowed_keys_with_matched_prefix):
            raise ValueError(f'Key {key} is not in allowed override keys: '
                             f'{allowed_override_keys}')
    else:
        allowed_keys_with_matched_prefix = None

    if disallowed_override_keys is not None:
        for nested_key in disallowed_override_keys:
            if key == nested_key[0]:
                if len(nested_key) == 1:
                    raise ValueError(
                        f'Key {key} is in disallowed override keys: '
                        f'{disallowed_override_keys}')
                assert disallowed_keys_with_matched_prefix is not None
                disallowed_keys_with_matched_prefix.append(nested_key[1:])
    else:
        disallowed_keys_with_matched_prefix = None
    return allowed_keys_with_matched_prefix, disallowed_keys_with_matched_prefix


def _recursive_update(
        base_config: Config,
        override_config: Dict[str, Any],
        allowed_override_keys: Optional[List[Tuple[str, ...]]] = None,
        disallowed_override_keys: Optional[List[Tuple[str,
                                                      ...]]] = None) -> Config:
    """Recursively updates base configuration with override configuration

    Writes only to keys the override names, or inside lists: get_nested's
    partial copy (_copy_for_lookup) relies on this.
    """

    def _update_k8s_config(
        base_config: Config,
        override_config: Dict[str, Any],
        allowed_override_keys: Optional[List[Tuple[str, ...]]] = None,
        disallowed_override_keys: Optional[List[Tuple[str,
                                                      ...]]] = None) -> Config:
        """Updates the top-level k8s config with the override config."""
        for key, value in override_config.items():
            (next_allowed_override_keys, next_disallowed_override_keys
            ) = _check_allowed_and_disallowed_override_keys(
                key, allowed_override_keys, disallowed_override_keys)
            if (key in ['custom_metadata', 'pod_config'] and
                    isinstance(value, dict) and key in base_config and
                    isinstance(base_config[key], dict)):
                merge_k8s_configs(base_config[key], value,
                                  next_allowed_override_keys,
                                  next_disallowed_override_keys)
            elif (isinstance(value, dict) and key in base_config and
                  isinstance(base_config[key], dict)):
                _recursive_update(base_config[key], value,
                                  next_allowed_override_keys,
                                  next_disallowed_override_keys)
            else:
                base_config[key] = value
        return base_config

    for key, value in override_config.items():
        (next_allowed_override_keys, next_disallowed_override_keys
        ) = _check_allowed_and_disallowed_override_keys(
            key, allowed_override_keys, disallowed_override_keys)
        if (key == 'kubernetes' and isinstance(value, dict) and
                key in base_config and isinstance(base_config[key], dict)):
            _update_k8s_config(base_config[key], value,
                               next_allowed_override_keys,
                               next_disallowed_override_keys)
        elif (isinstance(value, dict) and key in base_config and
              isinstance(base_config[key], dict)):
            _recursive_update(base_config[key], value,
                              next_allowed_override_keys,
                              next_disallowed_override_keys)
        else:
            base_config[key] = value
    return base_config


def _copy_for_lookup(config: Config, keys: Tuple[str, ...],
                     override: Any) -> Config:
    """Copies only what a get_nested lookup returns or an override mutates.

    Deep-copies the looked-up subtree and every off-path key the override
    names; the rest stays shared with `config`, since a full deepcopy made
    every lookup O(number of workspaces). Dicts on the path are shallow-copied.
    """
    if not keys:
        return copy.deepcopy(config)
    new = copy.copy(config)
    touched = set(override) if isinstance(override, dict) else set()
    touched.add(keys[0])
    for key in touched:
        if key not in config:
            continue
        if key == keys[0] and isinstance(config[key], dict):
            sub_override = (override.get(key)
                            if isinstance(override, dict) else None)
            new[key] = _copy_for_lookup(config[key], keys[1:], sub_override)
        else:
            new[key] = copy.deepcopy(config[key])
    return new


def _get_nested(configs: Optional[Dict[str, Any]],
                keys: Tuple[str, ...],
                default_value: Any,
                pop: bool = False) -> Any:
    if configs is None:
        return default_value
    curr = configs
    for i, key in enumerate(keys):
        if isinstance(curr, dict) and key in curr:
            value = curr[key]
            if i == len(keys) - 1:
                if pop:
                    curr.pop(key, default_value)
            curr = value
        else:
            return default_value
    return curr


def _validate_mergeable_types(key: Any, base_value: Any,
                              override_value: Any) -> None:
    """Rejects an override whose shape cannot be merged into the base value.

    Nested `pod_config` content is not type-checked by the config schema, so a
    dict/list/scalar mismatch is user input rather than a bug. Without this the
    merge below would raise a bare AssertionError or TypeError, or silently
    replace a whole dict/list with a scalar (which the post-merge pod
    validation does not reliably catch either).

    Only checked where the merge actually reads the base value: an override
    that replaces the base outright works whatever shape the base has.
    """
    if base_value is None or override_value is None:
        # An explicit null replaces the value, and a null base value is
        # equivalent to an absent key (Kubernetes reads a null field as absent),
        # so neither case merges into an existing base structure.
        return
    if isinstance(override_value, dict):
        # Always merged key by key, so the base has to be a dict to recurse
        # into. The atomic exemption below deliberately does not apply here:
        # _PATCH_MERGE_KEYS is only consulted for list overrides, so a dict
        # override recurses even for an atomic field.
        mergeable = isinstance(base_value, dict)
    elif isinstance(override_value, list):
        # Atomic list fields replace the base wholesale; the rest are merged by
        # patch merge key or appended, both of which read the base list.
        atomic = key in _PATCH_MERGE_KEYS and _PATCH_MERGE_KEYS[key] is None
        mergeable = atomic or isinstance(base_value, list)
    else:
        mergeable = not isinstance(base_value, (dict, list))
    if not mergeable:
        raise exceptions.InvalidSkyPilotConfigError(
            f'Cannot override config field {key!r} of type '
            f'{type(base_value).__name__} with a value of type '
            f'{type(override_value).__name__}: {override_value!r}.')


def merge_k8s_configs(
        base_config: Dict[Any, Any],
        override_config: Dict[Any, Any],
        allowed_override_keys: Optional[List[Tuple[str, ...]]] = None,
        disallowed_override_keys: Optional[List[Tuple[str,
                                                      ...]]] = None) -> None:
    """Merge two configs into the base_config.

    Updates nested dictionaries instead of replacing them.
    If a list is encountered, it will be appended to the base_config list.

    For fields with Kubernetes patch merge strategy (containers, volumes, env,
    etc.), items are merged by their patch merge key (e.g., 'name' for
    containers). If an item with the same key exists in base_config, it is
    merged; otherwise, the new item is appended.

    Special handling for 'containers': for backward compatibility, if a
    container in the override does not have a 'name' field, it is merged
    into the first container in the base config (legacy behavior). If the
    container has a 'name' field, patch merge by name is used.

    Special handling for 'nodeSelectorTerms': terms in Kubernetes
    requiredDuringSchedulingIgnoredDuringExecution are OR'd together, so
    merging base and override terms takes their cross-product to logically AND
    both sets of constraints.

    Writes only to keys the override names, or inside lists: get_nested's
    partial copy (_copy_for_lookup) relies on this.
    """
    for key, value in override_config.items():
        (next_allowed_override_keys, next_disallowed_override_keys
        ) = _check_allowed_and_disallowed_override_keys(
            key, allowed_override_keys, disallowed_override_keys)
        base_has_value = key in base_config and base_config[key] is not None
        if base_has_value:
            _validate_mergeable_types(key, base_config[key], value)
        if isinstance(value, dict) and base_has_value:
            merge_k8s_configs(base_config[key], value,
                              next_allowed_override_keys,
                              next_disallowed_override_keys)
        elif isinstance(value, list) and base_has_value:
            if key == 'nodeSelectorTerms':
                base_config[key] = _merge_node_selector_terms(
                    base_config[key], value)
            # For list fields with patch strategy "merge", we merge the list
            # by the patch merge key.
            elif key in _PATCH_MERGE_KEYS:
                patch_merge_key = _PATCH_MERGE_KEYS[key]
                if patch_merge_key is None:
                    # Atomic list field (e.g., args, command) - replace entirely
                    base_config[key] = copy.deepcopy(value)
                else:
                    for override_item in value:
                        override_item_name = override_item.get(patch_merge_key)
                        if override_item_name is not None:
                            # Item has a name - use patch merge by name
                            existing_base_item = next(
                                (v for v in base_config[key]
                                 if v.get(patch_merge_key) == override_item_name
                                ), None)
                            if existing_base_item is not None:
                                if key == 'env':
                                    _drop_replaced_env_source(
                                        existing_base_item, override_item)
                                merge_k8s_configs(existing_base_item,
                                                  override_item)
                            else:
                                base_config[key].append(
                                    copy.deepcopy(override_item))
                        elif key == 'containers' and base_config[key]:
                            # Backward compatibility for containers: if no name
                            # is specified, merge into the first container
                            merge_k8s_configs(base_config[key][0],
                                              override_item,
                                              next_allowed_override_keys,
                                              next_disallowed_override_keys)
                        else:
                            base_config[key].append(
                                copy.deepcopy(override_item))
            else:
                base_config[key].extend(copy.deepcopy(value))
        else:
            # Copies keep a later layer's merge (which may drop keys) from
            # changing the caller's override in place.
            base_config[key] = copy.deepcopy(value)


def _merge_node_selector_terms(
        base_terms: List[Any],
        override_terms: List[Any]) -> List[Dict[str, Any]]:
    """Logically ANDs two Kubernetes nodeSelectorTerms lists via cross-product.

    In Kubernetes, multiple entries in
    ``requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms`` are
    OR'd together, whereas ``matchExpressions`` and ``matchFields`` within a
    single term are AND'd. Extending the list would OR the override terms with
    the base terms (for example, an accelerator constraint OR a user affinity),
    allowing pods to schedule on nodes that satisfy only one side.

    The cross-product ``(B1 OR B2) AND (O1 OR O2)`` distributes to
    ``(B1 AND O1) OR (B1 AND O2) OR (B2 AND O1) OR (B2 AND O2)``.
    """
    if not override_terms:
        return base_terms
    if not base_terms:
        return copy.deepcopy(override_terms)

    for term in (*base_terms, *override_terms):
        if not isinstance(term, dict):
            raise exceptions.InvalidSkyPilotConfigError(
                'Each entry in \'nodeSelectorTerms\' must be a dict, '
                f'got {type(term).__name__}: {term!r}.')

    # In Kubernetes, an empty NodeSelectorTerm (no matchExpressions and no
    # matchFields) matches no nodes (logical FALSE). Drop empty terms before
    # taking the cross-product so an empty branch cannot turn a real constraint
    # on the other side into an unconstrained match; if either side has only
    # empty terms, the conjunction matches no nodes ([{}]).
    def _has_clauses(term: Dict[str, Any]) -> bool:
        return any(bool(v) for v in term.values())

    non_empty_base = [t for t in base_terms if _has_clauses(t)]
    non_empty_override = [t for t in override_terms if _has_clauses(t)]
    if not non_empty_base or not non_empty_override:
        return [{}]

    merged_terms: List[Dict[str, Any]] = []
    for base_term in non_empty_base:
        for override_term in non_empty_override:
            merged_term = copy.deepcopy(base_term)
            for field, override_val in override_term.items():
                if override_val is None:
                    continue
                if isinstance(override_val, list):
                    base_val = merged_term.get(field)
                    if base_val is None:
                        merged_term[field] = copy.deepcopy(override_val)
                    elif isinstance(base_val, list):
                        for item in override_val:
                            if item not in base_val:
                                base_val.append(copy.deepcopy(item))
                    else:
                        _validate_mergeable_types(field, base_val, override_val)
                elif field in merged_term and merged_term[field] is not None:
                    _validate_mergeable_types(field, merged_term[field],
                                              override_val)
                    if isinstance(override_val, dict):
                        merge_k8s_configs(merged_term[field], override_val)
                    else:
                        merged_term[field] = copy.deepcopy(override_val)
                else:
                    merged_term[field] = copy.deepcopy(override_val)
            merged_terms.append(merged_term)

    # Remove duplicate and logically absorbed superset terms so re-merging an
    # already-merged multi-term config (e.g. on cluster relaunch) is idempotent:
    # (A OR B) AND (A OR B) -> A OR (A AND B) OR (B AND A) OR B -> A OR B.
    # Pre-encode each term as a frozenset of canonical clause tokens so exact
    # deduplication is O(N) and subsumption checks use C-level set.issubset,
    # ordered by ascending clause count (only a smaller term can subsume a
    # larger one).
    def _term_clauses(term: Dict[str, Any]) -> frozenset:
        clauses = []
        for field, val in term.items():
            if val is None or (isinstance(val, list) and not val):
                continue
            if isinstance(val, list):
                for item in val:
                    clauses.append((field, 'list',
                                    json.dumps(item,
                                               sort_keys=True,
                                               default=repr)))
            else:
                clauses.append((field, 'scalar',
                                json.dumps(val, sort_keys=True, default=repr)))
        return frozenset(clauses)

    seen_sigs: set = set()
    unique_terms: List[Tuple[int, frozenset, Dict[str, Any]]] = []
    for idx, term in enumerate(merged_terms):
        sig = _term_clauses(term)
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        unique_terms.append((idx, sig, term))

    kept_by_size: List[Tuple[int, frozenset, Dict[str, Any]]] = []
    for entry in sorted(unique_terms, key=lambda e: (len(e[1]), e[0])):
        _, sig, _ = entry
        if any(kept_sig.issubset(sig) for _, kept_sig, _ in kept_by_size):
            continue
        kept_by_size.append(entry)

    kept_by_size.sort(key=lambda e: e[0])
    return [term for _, _, term in kept_by_size]


def _drop_replaced_env_source(base_item: Dict[str, Any],
                              override_item: Dict[str, Any]) -> None:
    """Drops the base env var's source when the override sets another one.

    An env var takes exactly one source, so merging a literal over a
    valueFrom (or a fieldRef over a configMapKeyRef) would yield one that
    Kubernetes rejects. A valueFrom of the same kind still deep-merges, e.g.
    adding `optional: true` to an existing secretKeyRef.
    """
    override_value = override_item.get('value')
    override_from = override_item.get('valueFrom')
    # Malformed or empty sources fall through to the plain merge, which
    # rejects a non-dict valueFrom and treats {} as a no-op, as before.
    sets_value = (override_value is not None and
                  not isinstance(override_value, (dict, list)))
    sets_from = isinstance(override_from, dict) and bool(override_from)
    if not (sets_value or sets_from):
        return
    base_item.pop('value', None)
    base_from = base_item.get('valueFrom')
    same_kind = (not sets_value and isinstance(base_from, dict) and
                 isinstance(override_from, dict) and
                 set(base_from) == set(override_from))
    if not same_kind:
        base_item.pop('valueFrom', None)


def get_cloud_config_value_from_dict(dict_config: Dict[str, Any],
                                     cloud: str,
                                     keys: Tuple[str, ...],
                                     region: Optional[str] = None,
                                     default_value: Optional[Any] = None,
                                     override_configs: Optional[Dict[
                                         str, Any]] = None,
                                     merge_dicts: bool = False) -> Any:
    """Returns the nested key value by reading from config
    Order to get the property_name value:
    1. if region is specified,
       try to get the value from <cloud>/<region_key>/<region>/keys
    2. if no region or no override,
       try to get it at the cloud level <cloud>/keys
    3. if not found at cloud level,
       return either default_value if specified or None

    If merge_dicts is True and both levels return dicts, the region-level
    dict is shallow-merged into the cloud-level dict (region keys override).
    """
    input_config = Config(dict_config)
    region_key = None
    if cloud in ('kubernetes', 'ssh'):
        region_key = 'context_configs'
    elif cloud == 'slurm':
        region_key = 'cluster_configs'
    elif cloud in _REGION_CONFIG_CLOUDS:
        region_key = 'region_configs'

    per_context_config = None
    if region is not None and region_key is not None:
        per_context_config = input_config.get_nested(
            keys=(cloud, region_key, region) + keys,
            default_value=None,
            override_configs=override_configs)
    # if no override found for specified region
    general_config = input_config.get_nested(keys=(cloud,) + keys,
                                             default_value=default_value,
                                             override_configs=override_configs)

    if (cloud == 'kubernetes' and isinstance(general_config, dict) and
            isinstance(per_context_config, dict)):
        merge_k8s_configs(general_config, per_context_config)
        return general_config
    elif (merge_dicts and isinstance(general_config, dict) and
          isinstance(per_context_config, dict)):
        return {**general_config, **per_context_config}
    else:
        return (general_config
                if per_context_config is None else per_context_config)

"""Storage and Store Classes for Sky Data."""
from abc import abstractmethod
import concurrent.futures
import dataclasses
import enum
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import typing
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Type, Union
import urllib.parse

import colorama

from sky import check as sky_check
from sky import clouds
from sky import exceptions
from sky import global_user_state
from sky import sky_logging
from sky import skypilot_config
from sky.adaptors import akave
from sky.adaptors import aws
from sky.adaptors import azure
from sky.adaptors import cloudflare
from sky.adaptors import coreweave
from sky.adaptors import gcp
from sky.adaptors import huggingface
from sky.adaptors import ibm
from sky.adaptors import nebius
from sky.adaptors import oci
from sky.adaptors import oci_s3
from sky.adaptors import vastdata
from sky.clouds import cloud as sky_cloud
from sky.data import data_transfer
from sky.data import data_utils
from sky.data import mounting_utils
from sky.data import storage_utils
from sky.skylet import constants
from sky.utils import common_utils
from sky.utils import rich_utils
from sky.utils import schemas
from sky.utils import status_lib
from sky.utils import ux_utils

if typing.TYPE_CHECKING:
    from google.cloud import storage  # type: ignore
    import mypy_boto3_s3

logger = sky_logging.init_logger(__name__)

# Storage created before storage belonged to workspaces was placed in the
# default workspace with no creator, so its owner may now be refused.
_PREDATES_WORKSPACES_HINT = (
    'It was created before storage belonged to workspaces; if it belongs to '
    'your workspace, ask an admin to move it there.')


def _predates_workspaces(record: Dict[str, Any]) -> bool:
    return (record['user_hash'] is None and
            record['workspace'] == constants.SKYPILOT_DEFAULT_WORKSPACE)


def _get_accessible_handle(
        storage_name: Optional[str],
        for_controller: bool = False) -> Optional['Storage.StorageMetadata']:
    """The handle of a sky-managed storage the caller may reuse by name.

    Reuse by name syncs into the bucket and, with ``persistent: false``,
    deletes it, so it needs write access to the storage's workspace, as
    deletion does. Outside a request the code runs on a controller, pinned
    to the workspace of its job or service (in consolidation mode too), and
    reaches that workspace's storage only. ``for_controller`` holds a
    request to that rule as well, for a storage the controller will tear
    down: accepting it here would leave its bucket behind.

    Raises:
        exceptions.StorageWorkspaceError: If the storage is in a workspace
            the caller cannot read, or the controller does not run for, or
            (``for_controller``) that is not the active one.
        exceptions.StorageReadOnlyError: If the storage is in a workspace
            the caller can only read.
    """
    if storage_name is None:
        return None
    record = global_user_state.get_storage_by_name(storage_name)
    if record is None:
        return None
    workspace = record['workspace']
    active = skypilot_config.get_active_workspace()
    hint = (f' {_PREDATES_WORKSPACES_HINT}'
            if _predates_workspaces(record) else '')
    if not common_utils.is_in_request_context():
        if workspace == active:
            return record['handle']
        with ux_utils.print_exception_no_traceback():
            raise exceptions.StorageWorkspaceError(
                f'Storage {storage_name!r} not found in workspace '
                f'{skypilot_config.get_workspace_name(active)!r}.{hint}')
    # Imported here because of a circular import: sky.server.common imports
    # sky.data (this module), and sky.workspaces.core reaches back to
    # sky.server.common through sky.backends.backend_utils -> sky.jobs ->
    # sky.client.common -> sky.schemas.api.responses.
    # pylint: disable=import-outside-toplevel
    from sky.workspaces import core as workspaces_core
    readable, writable = workspaces_core.get_workspace_access_sets()
    if workspace in writable:
        if for_controller and workspace != active:
            workspace_name = skypilot_config.get_workspace_name(workspace)
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageWorkspaceError(
                    f'Storage {storage_name!r} is in workspace '
                    f'{workspace_name!r}, not in the active workspace '
                    f'{skypilot_config.get_workspace_name(active)!r}. A job '
                    'or service tears its storage down from the workspace '
                    'it is launched in, so launch it in workspace '
                    f'{workspace_name!r} to use this storage.{hint}')
        return record['handle']
    if workspace in readable:
        with ux_utils.print_exception_no_traceback():
            raise exceptions.StorageReadOnlyError(
                f'Storage {storage_name!r} is in workspace '
                f'{skypilot_config.get_workspace_name(workspace)!r}, which '
                f'is read-only for you.{hint}')
    if (not for_controller and
            workspaces_core.get_readable_workspace_names() is None):
        # An admin, and the workspace was removed from the config: the
        # access sets cover configured workspaces only.
        return record['handle']
    with ux_utils.print_exception_no_traceback():
        raise exceptions.StorageWorkspaceError(
            f'Storage name {storage_name!r} is taken by a storage in a '
            'workspace you cannot access.' +
            (f'{hint} Otherwise, choose another name.'
             if hint else ' Choose another name.'))


StorageHandle = Any
StorageStatus = status_lib.StorageStatus
Path = str
SourceType = Union[Path, List[Path]]

# Clouds with object storage implemented in this module. Azure Blob
# Storage isn't supported yet (even though Azure is).
# TODO(Doyoung): need to add clouds.CLOUDFLARE() to support
# R2 to be an option as preferred store type
STORE_ENABLED_CLOUDS: List[str] = [
    str(clouds.AWS()),
    str(clouds.GCP()),
    str(clouds.Azure()),
    str(clouds.IBM()),
    str(clouds.OCI()),
    str(clouds.Nebius()),
    cloudflare.NAME,
    coreweave.NAME,
    vastdata.NAME,
    akave.NAME,
    huggingface.NAME,
]

# Maximum number of concurrent rsync upload processes
_MAX_CONCURRENT_UPLOADS = 32

_BUCKET_FAIL_TO_CONNECT_MESSAGE = (
    'Failed to access existing bucket {name!r}. '
    'This is likely because it is a private bucket you do not have access to.\n'
    'To fix: \n'
    '  1. If you are trying to create a new bucket: use a different name.\n'
    '  2. If you are trying to connect to an existing bucket: make sure '
    'your cloud credentials have access to it.')

_BUCKET_EXTERNALLY_DELETED_DEBUG_MESSAGE = (
    'Bucket {bucket_name!r} does not exist. '
    'It may have been deleted externally.')

_STORAGE_LOG_FILE_NAME = 'storage_sync.log'


def get_cached_enabled_storage_cloud_names_or_refresh(
        raise_if_no_cloud_access: bool = False) -> List[str]:
    # This is a temporary solution until https://github.com/skypilot-org/skypilot/issues/1943 # pylint: disable=line-too-long
    # is resolved by implementing separate 'enabled_storage_clouds'
    enabled_clouds = sky_check.get_cached_enabled_clouds_or_refresh(
        sky_cloud.CloudCapability.STORAGE)
    enabled_clouds = [str(cloud) for cloud in enabled_clouds]

    r2_is_enabled, _ = cloudflare.check_storage_credentials()
    if r2_is_enabled:
        enabled_clouds.append(cloudflare.NAME)

    # Similarly, handle CoreWeave storage credentials
    coreweave_is_enabled, _ = coreweave.check_storage_credentials()
    if coreweave_is_enabled:
        enabled_clouds.append(coreweave.NAME)

    vastdata_is_enabled, _ = vastdata.check_storage_credentials()
    if vastdata_is_enabled:
        enabled_clouds.append(vastdata.NAME)

    akave_is_enabled, _ = akave.check_storage_credentials()
    if akave_is_enabled:
        enabled_clouds.append(akave.NAME)

    hf_is_enabled, _ = huggingface.check_storage_credentials()
    if hf_is_enabled:
        enabled_clouds.append(huggingface.NAME)

    if raise_if_no_cloud_access and not enabled_clouds:
        raise exceptions.NoCloudAccessError(
            'No cloud access available for storage. '
            'Please check your cloud credentials.')
    return enabled_clouds


def _is_storage_cloud_enabled(cloud_name: str,
                              try_fix_with_sky_check: bool = True) -> bool:
    enabled_storage_cloud_names = (
        get_cached_enabled_storage_cloud_names_or_refresh())
    if cloud_name in enabled_storage_cloud_names:
        return True
    if try_fix_with_sky_check:
        sky_check.check_capability(
            sky_cloud.CloudCapability.STORAGE,
            quiet=True,
            clouds=[cloud_name],
            workspace=skypilot_config.get_active_workspace())
        return _is_storage_cloud_enabled(cloud_name,
                                         try_fix_with_sky_check=False)
    return False


class StoreType(enum.Enum):
    """Enum for the different types of stores."""
    S3 = 'S3'
    GCS = 'GCS'
    AZURE = 'AZURE'
    R2 = 'R2'
    IBM = 'IBM'
    OCI = 'OCI'
    NEBIUS = 'NEBIUS'
    COREWEAVE = 'COREWEAVE'
    VASTDATA = 'VASTDATA'
    AKAVE = 'AKAVE'
    HF = 'HF'
    VOLUME = 'VOLUME'

    @classmethod
    def _get_s3_compatible_store_by_cloud(cls,
                                          cloud_name: str) -> Optional[str]:
        """Get S3-compatible store type by cloud name."""
        for store_type, store_class in _S3_COMPATIBLE_STORES.items():
            config = store_class.get_config()
            if config.cloud_name.lower() == cloud_name:
                return store_type
        return None

    @classmethod
    def _get_s3_compatible_config(
            cls, store_type: str) -> Optional['S3CompatibleConfig']:
        """Get S3-compatible store configuration by store type."""
        store_class = _S3_COMPATIBLE_STORES.get(store_type)
        if store_class:
            return store_class.get_config()
        return None

    @classmethod
    def find_s3_compatible_config_by_prefix(
            cls, source: str) -> Optional['StoreType']:
        """Get S3-compatible store type by URL prefix."""
        for store_type, store_class in _S3_COMPATIBLE_STORES.items():
            config = store_class.get_config()
            if source.startswith(config.url_prefix):
                return StoreType(store_type)
        return None

    @classmethod
    def from_cloud(cls, cloud: str) -> 'StoreType':
        cloud_lower = cloud.lower()
        if cloud_lower == str(clouds.GCP()).lower():
            return StoreType.GCS
        elif cloud_lower == str(clouds.IBM()).lower():
            return StoreType.IBM
        elif cloud_lower == str(clouds.Azure()).lower():
            return StoreType.AZURE
        elif cloud_lower == str(clouds.OCI()).lower():
            return StoreType.OCI
        elif cloud_lower == huggingface.NAME.lower():
            return StoreType.HF
        elif cloud_lower == str(clouds.Lambda()).lower():
            with ux_utils.print_exception_no_traceback():
                raise ValueError('Lambda Cloud does not provide cloud storage.')
        elif cloud_lower == str(clouds.SCP()).lower():
            with ux_utils.print_exception_no_traceback():
                raise ValueError('SCP does not provide cloud storage.')
        else:
            s3_store_type = cls._get_s3_compatible_store_by_cloud(cloud_lower)
            if s3_store_type:
                return cls(s3_store_type)

        raise ValueError(f'Unsupported cloud for StoreType: {cloud}')

    def to_cloud(self) -> str:
        config = self._get_s3_compatible_config(self.value)
        if config:
            return config.cloud_name

        if self == StoreType.GCS:
            return str(clouds.GCP())
        elif self == StoreType.AZURE:
            return str(clouds.Azure())
        elif self == StoreType.IBM:
            return str(clouds.IBM())
        elif self == StoreType.OCI:
            return str(clouds.OCI())
        elif self == StoreType.HF:
            return huggingface.NAME
        else:
            raise ValueError(f'Unknown store type: {self}')

    @classmethod
    def from_store(cls, store: 'AbstractStore') -> 'StoreType':
        if isinstance(store, S3CompatibleStore):
            return cls(store.get_store_type())

        if isinstance(store, GcsStore):
            return StoreType.GCS
        elif isinstance(store, AzureBlobStore):
            return StoreType.AZURE
        elif isinstance(store, IBMCosStore):
            return StoreType.IBM
        elif isinstance(store, OciStore):
            return StoreType.OCI
        elif isinstance(store, HuggingFaceStore):
            return StoreType.HF
        else:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(f'Unknown store type: {store}')

    def store_prefix(self) -> str:
        config = self._get_s3_compatible_config(self.value)
        if config:
            return config.url_prefix

        if self == StoreType.GCS:
            return 'gs://'
        elif self == StoreType.AZURE:
            return 'https://'
        elif self == StoreType.IBM:
            return 'cos://'
        elif self == StoreType.OCI:
            return 'oci://'
        elif self == StoreType.HF:
            return huggingface.HF_BUCKETS_URL_PREFIX
        else:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(f'Unknown store type: {self}')

    @classmethod
    def get_endpoint_url(cls, store: 'AbstractStore', path: str) -> str:
        """Generates the endpoint URL for a given store and path.

        Args:
            store: Store object implementing AbstractStore.
            path: Path within the store.

        Returns:
            Endpoint URL of the bucket as a string.
        """
        store_type = cls.from_store(store)
        if store_type == StoreType.AZURE:
            assert isinstance(store, AzureBlobStore)
            storage_account_name = store.storage_account_name
            bucket_endpoint_url = data_utils.AZURE_CONTAINER_URL.format(
                storage_account_name=storage_account_name, container_name=path)
        else:
            bucket_endpoint_url = f'{store_type.store_prefix()}{path}'
        return bucket_endpoint_url

    @classmethod
    def get_fields_from_store_url(
        cls, store_url: str
    ) -> Tuple['StoreType', str, str, Optional[str], Optional[str]]:
        """Returns the store type, bucket name, and sub path from
        a store URL, and the storage account name and region if applicable.

        Args:
            store_url: str; The store URL.
        """
        # The full path from the user config of IBM COS contains the region,
        # and Azure Blob Storage contains the storage account name, we need to
        # pass these information to the store constructor.
        storage_account_name = None
        region = None
        for store_type in StoreType:
            if store_type == StoreType.VOLUME:
                continue
            if store_url.startswith(store_type.store_prefix()):
                if store_type == StoreType.AZURE:
                    storage_account_name, bucket_name, sub_path = \
                        data_utils.split_az_path(store_url)
                elif store_type == StoreType.IBM:
                    bucket_name, sub_path, region = data_utils.split_cos_path(
                        store_url)
                elif store_type == StoreType.GCS:
                    bucket_name, sub_path = data_utils.split_gcs_path(store_url)
                elif store_type == StoreType.HF:
                    bucket_name, sub_path = data_utils.split_hf_path(store_url)
                else:
                    # Check compatible stores
                    for compatible_store_type, store_class in \
                        _S3_COMPATIBLE_STORES.items():
                        if store_type.value == compatible_store_type:
                            config = store_class.get_config()
                            bucket_name, sub_path = config.split_path(store_url)
                            break
                    else:
                        # If we get here, it's an unknown S3-compatible store
                        raise ValueError(
                            f'Unknown S3-compatible store type: {store_type}')
                return store_type, bucket_name, \
                    sub_path, storage_account_name, region
        raise ValueError(f'Unknown store URL: {store_url}')


class StorageMode(enum.Enum):
    MOUNT = 'MOUNT'
    COPY = 'COPY'
    MOUNT_CACHED = 'MOUNT_CACHED'


MOUNTABLE_STORAGE_MODES = [
    StorageMode.MOUNT,
    StorageMode.MOUNT_CACHED,
]

DEFAULT_STORAGE_MODE = StorageMode.MOUNT


class FileMountType(enum.Enum):
    """Pre-defined parameter types for MOUNT_CACHED mode.

    Each type maps to a MountCachedConfig with tuned rclone parameters
    for a specific use-case. Users can override individual parameters
    via config.mount_cached on top of a type.
    """
    # Read-only access to model weights/checkpoints.
    # Optimized for large sequential reads with 16 parallel chunk streams
    # and 32MB chunk size (benchmarked sweet spot for model loading).
    MODEL_CHECKPOINT_RO = 'MODEL_CHECKPOINT_RO'
    # Read-write access to model weights/checkpoints.
    # Same read optimizations as MODEL_CHECKPOINT_RO, plus 8 parallel
    # transfers for writing sharded checkpoints (one per GPU rank).
    MODEL_CHECKPOINT_RW = 'MODEL_CHECKPOINT_RW'
    # Read-only access to datasets.
    # Optimized for smaller sequential reads with no parallel chunk streams
    # and 8MB chunk size.
    DATASET_RO = 'DATASET_RO'
    # Read-write access to datasets.
    # Same read optimizations as DATASET_RO, plus 16 parallel transfers
    # for writing.
    DATASET_RW = 'DATASET_RW'


# Mapping from FileMountType enum to base MountCachedConfig field values.
# These are the "defaults" that a type provides; any explicit
# config.mount_cached fields in the YAML override them.
_MOUNT_CACHED_PRESET_CONFIGS: Dict['FileMountType', Dict[str, Any]] = {
    FileMountType.MODEL_CHECKPOINT_RO: {
        'vfs_read_chunk_streams': 16,
        'vfs_read_chunk_size': '32M',
        'read_only': True,
    },
    FileMountType.MODEL_CHECKPOINT_RW: {
        'vfs_read_chunk_streams': 16,
        'vfs_read_chunk_size': '32M',
        'transfers': 8,
    },
    FileMountType.DATASET_RO: {
        'vfs_read_chunk_streams': 0,
        'vfs_read_chunk_size': '8M',
        'read_only': True,
    },
    FileMountType.DATASET_RW: {
        'vfs_read_chunk_streams': 0,
        'vfs_read_chunk_size': '8M',
        'transfers': 16,
    },
}


def merge_mount_cached_config(
    file_mount_type: 'FileMountType',
    overrides: Optional['MountCachedConfig'] = None,
) -> 'MountCachedConfig':
    """Resolve a FileMountType into a MountCachedConfig, with optional
    overrides.

    Args:
        file_mount_type: The file mount type to resolve.
        overrides: Optional MountCachedConfig whose non-None fields
            take precedence over the type defaults.

    Returns:
        A MountCachedConfig with type values, overridden by any
        non-None fields from overrides.
    """
    base = _MOUNT_CACHED_PRESET_CONFIGS[file_mount_type].copy()
    if overrides is not None:
        for field in dataclasses.fields(overrides):
            value = getattr(overrides, field.name)
            if value is not None:
                base[field.name] = value
    return MountCachedConfig(**base)


@dataclasses.dataclass
class MountCachedConfig:
    """Per-bucket configuration for MOUNT_CACHED mode (rclone flags).

    Each field maps to a specific rclone flag. None means "use the default
    from get_mount_cached_cmd" (i.e., the flag is not overridden).
    """
    # Number of file transfers to run in parallel.
    # rclone flag: --transfers
    transfers: Optional[int] = None
    # In-memory buffer size per transfer (e.g. "64M").
    # rclone flag: --buffer-size
    buffer_size: Optional[str] = None
    # Maximum total size of the VFS cache on disk (e.g. "20G").
    # rclone flag: --vfs-cache-max-size
    vfs_cache_max_size: Optional[str] = None
    # Maximum age of objects in the VFS cache (e.g. "1h").
    # rclone flag: --vfs-cache-max-age
    vfs_cache_max_age: Optional[str] = None
    # Read-ahead bytes beyond what was requested (e.g. "128M").
    # rclone flag: --vfs-read-ahead
    vfs_read_ahead: Optional[str] = None
    # Initial chunk size for each read (e.g. "32M").
    # rclone flag: --vfs-read-chunk-size
    vfs_read_chunk_size: Optional[str] = None
    # Number of parallel streams for chunked reading.
    # When set, disables the default exponential chunk-size growth.
    # rclone flag: --vfs-read-chunk-streams
    vfs_read_chunk_streams: Optional[int] = None
    # Delay before writing back to remote (e.g. "5s").
    # rclone flag: --vfs-write-back
    vfs_write_back: Optional[str] = None
    # Mount as read-only.
    # rclone flag: --read-only
    read_only: Optional[bool] = None

    def to_rclone_flags(self) -> str:
        """Convert non-None fields to rclone CLI flag string."""
        flags = []
        if self.transfers is not None:
            flags.append(f'--transfers {self.transfers}')
            # Automate checkers. It is recommend practice that checkers are
            # normally twice as many as transfers. However, research into
            # different examples reveal that at a very high transfer count
            # like 100, it is a bit pointless to have 200 checkers, so the
            # second part of the min provides a plateaued increase for
            # higher number of transfers.
            checkers = min(self.transfers * 2, 30 + self.transfers * 1.2)
            flags.append(f'--checkers {max(checkers, 4)}')
        if self.buffer_size is not None:
            flags.append(f'--buffer-size {self.buffer_size.upper()}')
        if self.vfs_cache_max_size is not None:
            flags.append(
                f'--vfs-cache-max-size {self.vfs_cache_max_size.upper()}')
        else:
            flags.append('--vfs-cache-max-size 10G')
        if self.vfs_cache_max_age is not None:
            flags.append(f'--vfs-cache-max-age {self.vfs_cache_max_age}')
        if self.vfs_read_ahead is not None:
            flags.append(f'--vfs-read-ahead {self.vfs_read_ahead.upper()}')
        if self.vfs_read_chunk_size is not None:
            flags.append(
                f'--vfs-read-chunk-size {self.vfs_read_chunk_size.upper()}')
        if self.vfs_read_chunk_streams is not None:
            flags.append(
                f'--vfs-read-chunk-streams {self.vfs_read_chunk_streams}')
        flags.append(f'--vfs-write-back {self.vfs_write_back or "1s"}')
        if self.read_only:
            flags.append('--read-only')
        return ' '.join(flags)

    def to_yaml_config(self) -> Dict[str, Any]:
        """Serialize non-None fields to a dict for YAML round-tripping."""
        result = {}
        for field in dataclasses.fields(self):
            value = getattr(self, field.name)
            if value is not None:
                result[field.name] = value
        return result

    @classmethod
    def from_yaml_config(cls, config: Dict[str, Any]) -> 'MountCachedConfig':
        """Create from a dict parsed from YAML."""
        return cls(**config)


@dataclasses.dataclass
class MountConfig:
    """Per-bucket configuration for MOUNT mode.

    Each field is threaded through to the mount command generating functions.
    None means "use the default" (i.e., the flag is not overridden).
    """
    # Mount as read-only.
    read_only: Optional[bool] = None
    # Extra CLI flags forwarded verbatim to ``hf-mount`` (Hugging Face stores
    # only; ignored by every other store). Each element is one shell token,
    # e.g. ``['--cache-dir', '/mnt/nvme/hf-cache', '--advanced-writes']``.
    hf_mount_args: Optional[List[str]] = None

    def to_yaml_config(self) -> Dict[str, Any]:
        """Serialize non-None fields to a dict for YAML round-tripping."""
        result = {}
        for field in dataclasses.fields(self):
            value = getattr(self, field.name)
            if value is not None:
                result[field.name] = value
        return result

    @classmethod
    def from_yaml_config(cls, config: Dict[str, Any]) -> 'MountConfig':
        """Create from a dict parsed from YAML."""
        return cls(**config)


class AbstractStore:
    """AbstractStore abstracts away the different storage types exposed by
    different clouds.

    Storage objects are backed by AbstractStores, each representing a store
    present in a cloud.
    """

    class StoreMetadata:
        """A pickle-able representation of Store

        Allows store objects to be written to and reconstructed from
        global_user_state.
        """

        def __init__(self,
                     *,
                     name: str,
                     source: Optional[SourceType],
                     region: Optional[str] = None,
                     is_sky_managed: Optional[bool] = None,
                     _bucket_sub_path: Optional[str] = None):
            self.name = name
            self.source = source
            self.region = region
            self.is_sky_managed = is_sky_managed
            self._bucket_sub_path = _bucket_sub_path

        def __repr__(self):
            return (f'StoreMetadata('
                    f'\n\tname={self.name},'
                    f'\n\tsource={self.source},'
                    f'\n\tregion={self.region},'
                    f'\n\tis_sky_managed={self.is_sky_managed},'
                    f'\n\t_bucket_sub_path={self._bucket_sub_path})')

    def __init__(self,
                 name: str,
                 source: Optional[SourceType],
                 region: Optional[str] = None,
                 is_sky_managed: Optional[bool] = None,
                 sync_on_reconstruction: Optional[bool] = True,
                 _bucket_sub_path: Optional[str] = None):  # pylint: disable=invalid-name
        """Initialize AbstractStore

        Args:
            name: Store name
            source: Data source for the store
            region: Region to place the bucket in
            is_sky_managed: Whether the store is managed by Sky. If None, it
              must be populated by the implementing class during initialization.
            sync_on_reconstruction: bool; Whether to sync data if the storage
              object is found in the global_user_state and reconstructed from
              there. This is set to false when the Storage object is created not
              for direct use, e.g. for 'sky storage delete', or the storage is
              being re-used, e.g., for `sky start` on a stopped cluster.
            _bucket_sub_path: str; The prefix of the bucket directory to be
              created in the store, e.g. if _bucket_sub_path=my-dir, the files
              will be uploaded to s3://<bucket>/my-dir/.
              This only works if source is a local directory.
              # TODO(zpoint): Add support for non-local source.
        Raises:
            StorageBucketCreateError: If bucket creation fails
            StorageBucketGetError: If fetching existing bucket fails
            StorageInitError: If general initialization fails
        """
        self.name = name
        self.source = source
        self.region = region
        self.is_sky_managed = is_sky_managed
        self.sync_on_reconstruction = sync_on_reconstruction

        # To avoid mypy error
        self._bucket_sub_path: Optional[str] = None
        # Trigger the setter to strip any leading/trailing slashes.
        self.bucket_sub_path = _bucket_sub_path
        # Whether sky is responsible for the lifecycle of the Store.
        self._validate()
        self.initialize()

    @property
    def bucket_sub_path(self) -> Optional[str]:
        """Get the bucket_sub_path."""
        return self._bucket_sub_path

    @bucket_sub_path.setter
    # pylint: disable=invalid-name
    def bucket_sub_path(self, bucket_sub_path: Optional[str]) -> None:
        """Set the bucket_sub_path, stripping any leading/trailing slashes."""
        if bucket_sub_path is not None:
            self._bucket_sub_path = bucket_sub_path.strip('/')
        else:
            self._bucket_sub_path = None

    @classmethod
    def from_metadata(cls, metadata: StoreMetadata, **override_args):
        """Create a Store from a StoreMetadata object.

        Used when reconstructing Storage and Store objects from
        global_user_state.
        """
        return cls(
            name=override_args.get('name', metadata.name),
            source=override_args.get('source', metadata.source),
            region=override_args.get('region', metadata.region),
            is_sky_managed=override_args.get('is_sky_managed',
                                             metadata.is_sky_managed),
            sync_on_reconstruction=override_args.get('sync_on_reconstruction',
                                                     True),
            # Backward compatibility
            # TODO: remove the hasattr check after v0.11.0
            _bucket_sub_path=override_args.get(
                '_bucket_sub_path',
                metadata._bucket_sub_path  # pylint: disable=protected-access
            ) if hasattr(metadata, '_bucket_sub_path') else None)

    def get_metadata(self) -> StoreMetadata:
        return self.StoreMetadata(name=self.name,
                                  source=self.source,
                                  region=self.region,
                                  is_sky_managed=self.is_sky_managed,
                                  _bucket_sub_path=self._bucket_sub_path)

    def initialize(self):
        """Initializes the Store object on the cloud.

        Initialization involves fetching bucket if exists, or creating it if
        it does not.

        Raises:
          StorageBucketCreateError: If bucket creation fails
          StorageBucketGetError: If fetching existing bucket fails
          StorageInitError: If general initialization fails.
        """
        pass

    def _validate(self) -> None:
        """Runs validation checks on class args"""
        pass

    def upload(self) -> None:
        """Uploads source to the store bucket

        Upload must be called by the Storage handler - it is not called on
        Store initialization.
        """
        raise NotImplementedError

    def delete(self) -> None:
        """Removes the Storage from the cloud."""
        raise NotImplementedError

    def _delete_sub_path(self) -> None:
        """Removes objects from the sub path in the bucket."""
        raise NotImplementedError

    def get_handle(self) -> StorageHandle:
        """Returns the storage handle for use by the execution backend to attach
        to VM/containers
        """
        raise NotImplementedError

    def download_remote_dir(self, local_path: str) -> None:
        """Downloads directory from remote bucket to the specified
        local_path

        Args:
          local_path: Local path on user's device
        """
        raise NotImplementedError

    def _download_file(self, remote_path: str, local_path: str) -> None:
        """Downloads file from remote to local on Store

        Args:
          remote_path: str; Remote file path on Store
          local_path: str; Local file path on user's device
        """
        raise NotImplementedError

    def mount_command(self, mount_path: str, read_only: bool = False) -> str:
        """Returns the command to mount the Store to the specified mount_path.

        This command is used for MOUNT mode. Includes the setup commands to
        install mounting tools.

        Args:
          mount_path: str; Mount path on remote server
          read_only: bool; Whether to mount as read-only
        """
        raise NotImplementedError

    def mount_cached_command(self,
                             mount_path: str,
                             config: Optional[MountCachedConfig] = None) -> str:
        """Returns the command to mount the Store to the specified mount_path.

        This command is used for MOUNT_CACHED mode. Includes the setup commands
        to install mounting tools.

        Args:
          mount_path: str; Mount path on remote server
        """
        raise exceptions.NotSupportedError(
            f'{StorageMode.MOUNT_CACHED.value} is '
            f'not supported for {self.name}.')

    def __deepcopy__(self, memo):
        # S3 Client and GCS Client cannot be deep copied, hence the
        # original Store object is returned
        return self

    def _validate_existing_bucket(self):
        """Validates the storage fields for existing buckets."""
        # Check if 'source' is None, this is only allowed when Storage is in
        # either MOUNT mode or COPY mode with sky-managed storage.
        # Note: In COPY mode, a 'source' being None with non-sky-managed
        # storage is already handled as an error in _validate_storage_spec.
        if self.source is None:
            # Retrieve a handle associated with the storage name.
            # This handle links to sky managed storage if it exists.
            handle = _get_accessible_handle(self.name)
            # If handle is None, it implies the bucket is created
            # externally and not managed by Skypilot. For mounting such
            # externally created buckets, users must provide the
            # bucket's URL as 'source'.
            if handle is None:
                source_endpoint = StoreType.get_endpoint_url(store=self,
                                                             path=self.name)
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageSpecError(
                        'Attempted to mount a non-sky managed bucket '
                        f'{self.name!r} without specifying the storage source.'
                        f' Bucket {self.name!r} already exists. \n'
                        '    • To create a new bucket, specify a unique name.\n'
                        '    • To mount an externally created bucket (e.g., '
                        'created through cloud console or cloud cli), '
                        'specify the bucket URL in the source field '
                        'instead of its name. I.e., replace '
                        f'`name: {self.name}` with '
                        f'`source: {source_endpoint}`.')


class Storage(object):
    """Storage objects handle persistent and large volume storage in the sky.

    Storage represents an abstract data store containing large data files
    required by the task. Compared to file_mounts, storage is faster and
    can persist across runs, requiring fewer uploads from your local machine.

    A storage object can be used in either MOUNT mode or COPY mode. In MOUNT
    mode (the default), the backing store is directly "mounted" to the remote
    VM, and files are fetched when accessed by the task and files written to the
    mount path are also written to the remote store. In COPY mode, the files are
    pre-fetched and cached on the local disk and writes are not replicated on
    the remote store.

    Behind the scenes, storage automatically uploads all data in the source
    to a backing object store in a particular cloud (S3/GCS/Azure Blob).

      Typical Usage: (See examples/playground/storage_playground.py)
        storage = Storage(name='imagenet-bucket', source='~/Documents/imagenet')

        # Move data to S3
        storage.add_store('S3')

        # Move data to Google Cloud Storage
        storage.add_store('GCS')

        # Delete Storage for both S3 and GCS
        storage.delete()
    """

    class StorageMetadata(object):
        """A pickle-able tuple of:

        - (required) Storage name.
        - (required) Source
        - (optional) Storage mode.
        - (optional) Set of stores managed by sky added to the Storage object
        """
        # If any fields changed, increment the version. For backwards
        # compatibility, modify the __setstate__ method to handle the old
        # version.
        _VERSION = 2

        def __init__(
            self,
            *,
            storage_name: Optional[str],
            source: Optional[SourceType],
            mode: Optional[StorageMode] = None,
            sky_stores: Optional[Dict[StoreType,
                                      AbstractStore.StoreMetadata]] = None,
            mount_cached_config: Optional[MountCachedConfig] = None,
            file_mount_type: Optional['FileMountType'] = None,
            mount_config: Optional[MountConfig] = None,
        ):
            self._version = self._VERSION

            assert storage_name is not None or source is not None
            self.storage_name = storage_name
            self.source = source
            self.mode = mode
            # Only stores managed by sky are stored here in the
            # global_user_state
            self.sky_stores = {} if sky_stores is None else sky_stores

            self.mount_cached_config = mount_cached_config
            self.file_mount_type = file_mount_type
            if self.file_mount_type or self.mount_cached_config:
                assert self.mode == StorageMode.MOUNT_CACHED

            self.mount_config = mount_config
            if self.mount_config:
                assert self.mode == StorageMode.MOUNT

        def __setstate__(self, state):
            self._version = self._VERSION

            version = state.pop('_version', None)
            # Handle old version(s) here.
            if version is None:
                version = -1
            if version < 0:
                self.mount_cached_config = None
            if version < 1:
                self.file_mount_type = None
            if version < 2:
                self.mount_config = None

            self.__dict__.update(state)

        def __repr__(self):
            return (f'StorageMetadata('
                    f'\n\tstorage_name={self.storage_name},'
                    f'\n\tsource={self.source},'
                    f'\n\tmode={self.mode},'
                    f'\n\tstores={self.sky_stores})')

        def add_store(self, store: AbstractStore) -> None:
            storetype = StoreType.from_store(store)
            self.sky_stores[storetype] = store.get_metadata()

        def remove_store(self, store: AbstractStore) -> None:
            storetype = StoreType.from_store(store)
            if storetype in self.sky_stores:
                del self.sky_stores[storetype]

    def __init__(
        self,
        name: Optional[str] = None,
        source: Optional[SourceType] = None,
        stores: Optional[List[StoreType]] = None,
        persistent: Optional[bool] = True,
        mode: StorageMode = DEFAULT_STORAGE_MODE,
        sync_on_reconstruction: bool = True,
        # pylint: disable=invalid-name
        _is_sky_managed: Optional[bool] = None,
        # pylint: disable=invalid-name
        _bucket_sub_path: Optional[str] = None,
        mount_cached_config: Optional[MountCachedConfig] = None,
        file_mount_type: Optional[FileMountType] = None,
        mount_config: Optional[MountConfig] = None,
    ) -> None:
        """Initializes a Storage object.

        Three fields are required: the name of the storage, the source
        path where the data is initially located, and the default mount
        path where the data will be mounted to on the cloud.

        Storage object validation depends on the name, source and mount mode.
        There are four combinations possible for name and source inputs:

        - name is None, source is None: Underspecified storage object.
        - name is not None, source is None: If MOUNT mode, provision an empty
            bucket with name <name>. If COPY mode, raise error since source is
            required.
        - name is None, source is not None: If source is local, raise error
            since name is required to create destination bucket. If source is
            a bucket URL, use the source bucket as the backing store (if
            permissions allow, else raise error).
        - name is not None, source is not None: If source is local, upload the
            contents of the source path to <name> bucket. Create new bucket if
            required. If source is bucket url - raise error. Name should not be
            specified if the source is a URL; name will be inferred from source.

        Args:
          name: str; Name of the storage object. Typically used as the
            bucket name in backing object stores.
          source: str, List[str]; File path where the data is initially stored.
            Can be a single local path, a list of local paths, or a cloud URI
            (s3://, gs://, etc.). Local paths do not need to be absolute.
          stores: Optional; Specify pre-initialized stores (S3Store, GcsStore).
          persistent: bool; Whether to persist across sky launches.
          mode: StorageMode; Specify how the storage object is manifested on
            the remote VM. Can be either MOUNT or COPY. Defaults to MOUNT.
          sync_on_reconstruction: bool; Whether to sync the data if the storage
            object is found in the global_user_state and reconstructed from
            there. This is set to false when the Storage object is created not
            for direct use, e.g. for 'sky storage delete', or the storage is
            being re-used, e.g., for `sky start` on a stopped cluster.
          _is_sky_managed: Optional[bool]; Indicates if the storage is managed
            by Sky. Without this argument, the controller's behavior differs
            from the local machine. For example, if a bucket does not exist:
            Local Machine (is_sky_managed=True) →
            Controller (is_sky_managed=False).
            With this argument, the controller aligns with the local machine,
            ensuring it retains the is_sky_managed information from the YAML.
            During teardown, if is_sky_managed is True, the controller should
            delete the bucket. Otherwise, it might mistakenly delete only the
            sub-path, assuming is_sky_managed is False.
          _bucket_sub_path: Optional[str]; The subdirectory to use for the
            storage object.
        """
        self.name = name
        self.source = source
        self.persistent = persistent
        self.mode = mode
        assert mode in StorageMode
        self.stores: Dict[StoreType, Optional[AbstractStore]] = {}
        if stores is not None:
            for store in stores:
                self.stores[store] = None
        self.sync_on_reconstruction = sync_on_reconstruction
        self._is_sky_managed = _is_sky_managed
        self._bucket_sub_path = _bucket_sub_path

        self._constructed = False
        # Whether the record under this name was loaded into this object, by
        # ``construct`` or ``from_handle``; until then the record is not its.
        self._record_loaded = False
        # Store types of the loaded record whose buckets were deleted outside
        # SkyPilot (not ones whose lookup failed for another reason).
        self._gone_store_types: Set[StoreType] = set()
        # TODO(romilb, zhwu): This is a workaround to support storage deletion
        # for managed jobs. Once sky storage supports forced management for
        # external buckets, this can be deprecated.
        self.force_delete = False

        self.mount_cached_config = mount_cached_config
        self.file_mount_type = file_mount_type
        self.mount_config = mount_config

        if (self.file_mount_type is not None and
                self.mode != StorageMode.MOUNT_CACHED):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageSpecError(
                    f'type can only be specified when '
                    f'mode is {StorageMode.MOUNT_CACHED.value}. '
                    f'Got mode={self.mode.value}.')
        if (self.mount_cached_config is not None and
                self.mode != StorageMode.MOUNT_CACHED):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageSpecError(
                    'config.mount_cached can only be specified when '
                    f'mode is {StorageMode.MOUNT_CACHED.value}. '
                    f'Got mode={self.mode.value}.')
        if (self.mount_config is not None and self.mode != StorageMode.MOUNT):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageSpecError(
                    'config.mount can only be specified when '
                    f'mode is {StorageMode.MOUNT.value}. '
                    f'Got mode={self.mode.value}.')
        # _bucket_sub_path comes from the task YAML and ends up in shell
        # commands that sync, mount and delete the bucket, so only allow a
        # plain relative path. Stores strip leading/trailing slashes.
        sub_path = (_bucket_sub_path.strip('/')
                    if _bucket_sub_path is not None else '')
        if sub_path and (not re.fullmatch(constants.SUB_PATH_PATTERN, sub_path)
                         or '..' in sub_path.split('/')):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageSpecError(
                    f'Invalid _bucket_sub_path: {_bucket_sub_path!r}. Must be '
                    'a relative path containing only alphanumeric characters, '
                    'dots, slashes, underscores and hyphens, and must not '
                    'contain directory traversal (..).')

    def resolve_mount_cached_config(self) -> Optional[MountCachedConfig]:
        """Resolve file_mount_type + overrides into a final MountCachedConfig.

        If a file_mount_type is set, merges type defaults with any explicit
        mount_cached_config overrides. If no file_mount_type, returns
        mount_cached_config as-is. Called at mount-command generation
        time, not at parse time, so the type name is preserved for
        YAML serialization.
        """
        if self.file_mount_type is not None:
            return merge_mount_cached_config(self.file_mount_type,
                                             self.mount_cached_config)
        return self.mount_cached_config

    def check_accessible(self) -> None:
        """Refuses a storage the caller may not reuse by name, before the
        task reaches a controller. A controller constructs outside any
        request what it tears down, the non-persistent mounts, and only in
        its own workspace, so those are held to the active workspace here;
        a persistent mount is constructed through a request as the owner.
        The name of a storage given by a bucket URL is the bucket's, as
        ``construct`` will set it. A name no storage has yet passes.
        """
        name = self.name
        if (name is None and isinstance(self.source, str) and
                data_utils.is_cloud_store_url(self.source)):
            name, _ = self._name_from_source(self.source)
        _get_accessible_handle(name, for_controller=not self.persistent)

    def construct(self):
        """Constructs the storage object.

        The Storage object is lazily initialized, so that when a user
        initializes a Storage object on client side, it does not trigger the
        actual storage creation on the client side.

        Instead, once the specification of the storage object is uploaded to the
        SkyPilot API server side, the server side should use this construct()
        method to actually create the storage object. The construct() method
        will:

        1. Set the stores field if not specified
        2. Create the bucket or check the existence of the bucket
        3. Sync the data from the source to the bucket if necessary
        """
        if self._constructed:
            return
        self._constructed = True

        # Validate and correct inputs if necessary
        self._validate_storage_spec(self.name)

        # Logic to rebuild Storage if it is in global user state
        handle = _get_accessible_handle(self.name)
        if handle is not None:
            self.handle = handle
            self._record_loaded = True
            # Reconstruct the Storage object from the global_user_state
            logger.debug('Detected existing storage object, '
                         f'loading Storage: {self.name}')
            self._add_store_from_metadata(self.handle.sky_stores)

            # When a storage object is reconstructed from global_user_state,
            # the user may have specified a new store type in the yaml file that
            # was not used with the storage object. We should error out in this
            # case, as we don't support having multiple stores for the same
            # storage object.
            if any(s is None for s in self.stores.values()):
                new_store_type = None
                previous_store_type = None
                for store_type, store in self.stores.items():
                    if store is not None:
                        previous_store_type = store_type
                    else:
                        new_store_type = store_type
                if previous_store_type is None or new_store_type is None:
                    # This should not happen if the condition above is true,
                    # but add check for type safety
                    raise exceptions.StorageBucketCreateError(
                        f'Bucket {self.name} has inconsistent store types.')
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageBucketCreateError(
                        f'Bucket {self.name} was previously created for '
                        f'{previous_store_type.value.lower()!r}, but a new '
                        f'store type {new_store_type.value.lower()!r} is '
                        'requested. This is not supported yet. Please specify '
                        'the same store type: '
                        f'{previous_store_type.value.lower()!r}.')

            # TODO(romilb): This logic should likely be in add_store to move
            # syncing to file_mount stage..
            if self.sync_on_reconstruction:
                msg = ''
                if (self.source and
                    (isinstance(self.source, list) or
                     not data_utils.is_cloud_store_url(self.source))):
                    msg = ' and uploading from source'
                logger.info(f'Verifying bucket{msg} for storage {self.name}')
                self.sync_all_stores()
            # Update MOUNT_CACHED configuration to the new one.
            self.handle.mount_cached_config = self.mount_cached_config
            self.handle.file_mount_type = self.file_mount_type
            # Update MOUNT configuration to the new one.
            self.handle.mount_config = self.mount_config
        else:
            # Storage does not exist in global_user_state, create new stores
            # Sky optimizer either adds a storage object instance or selects
            # from existing ones
            input_stores = self.stores
            self.stores = {}
            self.handle = self.StorageMetadata(
                storage_name=self.name,
                source=self.source,
                mode=self.mode,
                mount_cached_config=self.mount_cached_config,
                file_mount_type=self.file_mount_type,
                mount_config=self.mount_config)

            for store_type in input_stores:
                self.add_store(store_type)

            if self.source is not None:
                # If source is a pre-existing bucket, connect to the bucket
                # If the bucket does not exist, this will error out
                if isinstance(self.source, str):
                    if self.source.startswith('gs://'):
                        self.add_store(StoreType.GCS)
                    elif data_utils.is_az_container_endpoint(self.source):
                        self.add_store(StoreType.AZURE)
                    elif self.source.startswith('cos://'):
                        self.add_store(StoreType.IBM)
                    elif self.source.startswith('oci://'):
                        self.add_store(StoreType.OCI)
                    elif data_utils.is_hf_path(self.source):
                        self.add_store(StoreType.HF)

                    s3_compatible_store_type: Optional[StoreType] = (
                        StoreType.find_s3_compatible_config_by_prefix(
                            self.source))
                    if s3_compatible_store_type:
                        self.add_store(s3_compatible_store_type)

    def get_bucket_sub_path_prefix(self, blob_path: str) -> str:
        """Adds the bucket sub path prefix to the blob path."""
        if self._bucket_sub_path is not None:
            return f'{blob_path}/{self._bucket_sub_path}'
        return blob_path

    @staticmethod
    def _validate_source(
            source: SourceType, mode: StorageMode,
            sync_on_reconstruction: bool) -> Tuple[SourceType, bool]:
        """Validates the source path.

        Args:
          source: str; File path where the data is initially stored. Can be a
            local path or a cloud URI (s3://, gs://, r2:// etc.).
            Local paths do not need to be absolute.
          mode: StorageMode; StorageMode of the storage object

        Returns:
          Tuple[source, is_local_source]
          source: str; The source path.
          is_local_path: bool; Whether the source is a local path. False if URI.
        """

        def _check_basename_conflicts(source_list: List[str]) -> None:
            """Checks if two paths in source_list have the same basename."""
            basenames = [os.path.basename(s) for s in source_list]
            conflicts = {x for x in basenames if basenames.count(x) > 1}
            if conflicts:
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageSourceError(
                        'Cannot have multiple files or directories with the '
                        'same name in source. Conflicts found for: '
                        f'{", ".join(conflicts)}')

        def _validate_local_source(local_source):
            if local_source.endswith('/'):
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageSourceError(
                        'Storage source paths cannot end with a slash '
                        '(try "/mydir: /mydir" or "/myfile: /myfile"). '
                        f'Found source={local_source}')
            # Local path, check if it exists
            full_src = os.path.abspath(os.path.expanduser(local_source))
            # Only check if local source exists if it is synced to the bucket
            if not os.path.exists(full_src) and sync_on_reconstruction:
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageSourceError(
                        'Local source path does not'
                        f' exist: {local_source}')
            # Raise warning if user's path is a symlink
            elif os.path.islink(full_src):
                logger.warning(f'Source path {source} is a symlink. '
                               'Referenced contents are uploaded, matching '
                               'the default behavior for S3 and GCS syncing.')

        # Check if source is a list of paths
        if isinstance(source, list):
            # Check for conflicts in basenames
            _check_basename_conflicts(source)
            # Validate each path
            for local_source in source:
                _validate_local_source(local_source)
            is_local_source = True
        else:
            # Check if str source is a valid local/remote URL
            split_path = urllib.parse.urlsplit(source)
            if split_path.scheme == '':
                _validate_local_source(source)
                # Check if source is a file - throw error if it is
                full_src = os.path.abspath(os.path.expanduser(source))
                if os.path.isfile(full_src):
                    with ux_utils.print_exception_no_traceback():
                        raise exceptions.StorageSourceError(
                            'Storage source path cannot be a file - only'
                            ' directories are supported as a source. '
                            'To upload a single file, specify it in a list '
                            f'by writing source: [{source}]. Note '
                            'that the file will be uploaded to the root of the '
                            'bucket and will appear at <destination_path>/'
                            f'{os.path.basename(source)}. Alternatively, you '
                            'can directly upload the file to the VM without '
                            'using a bucket by writing <destination_path>: '
                            f'{source} in the file_mounts section of your YAML')
                is_local_source = True
            elif split_path.scheme in [
                    's3', 'gs', 'https', 'r2', 'cos', 'oci', 'nebius', 'cw',
                    'vastdata', 'akave', 'hf'
            ]:
                is_local_source = False
                # Storage mounting does not support mounting specific files from
                # cloud store - ensure path points to only a directory.
                # ``hf://`` is exempt because hf-mount supports mounting
                # sub-paths within a bucket or repo.
                if (mode in MOUNTABLE_STORAGE_MODES and
                        split_path.scheme != 'hf'):
                    if (split_path.scheme != 'https' and
                        ((split_path.scheme != 'cos' and
                          split_path.path.strip('/') != '') or
                         (split_path.scheme == 'cos' and
                          not re.match(r'^/[-\w]+(/\s*)?$', split_path.path)))):
                        # regex allows split_path.path to include /bucket
                        # or /bucket/optional_whitespaces while considering
                        # cos URI's regions (cos://region/bucket_name)
                        with ux_utils.print_exception_no_traceback():
                            raise exceptions.StorageModeError(
                                'MOUNT mode does not support'
                                ' mounting specific files from cloud'
                                ' storage. Please use COPY mode or'
                                ' specify only the bucket name as'
                                ' the source.')
            else:
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageSourceError(
                        f'Supported paths: local, s3://, gs://, https://, '
                        f'r2://, cos://, oci://, nebius://, cw://, '
                        f'vastdata://, akave://, hf://. Got: {source}')
        return source, is_local_source

    def _validate_storage_spec(self, name: Optional[str]) -> None:
        """Validates the storage spec and updates local fields if necessary."""

        def validate_name(name):
            """ Checks for validating the storage name.

            Checks if the name starts the s3, gcs or r2 prefix and raise error
            if it does. Store specific validation checks (e.g., S3 specific
            rules) happen in the corresponding store class.
            """
            prefix = name.split('://')[0]
            prefix = prefix.lower()
            if prefix in [
                    's3',
                    'gs',
                    'https',
                    'r2',
                    'cos',
                    'oci',
                    'nebius',
                    'cw',
                    'vastdata',
                    'akave',
                    'hf',
            ]:
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageNameError(
                        'Prefix detected: `name` cannot start with '
                        f'{prefix}://. If you are trying to use an existing '
                        'bucket created outside of SkyPilot, please specify it '
                        'using the `source` field (e.g. '
                        '`source: s3://mybucket/`). If you are trying to '
                        'create a new bucket, please use the `store` field to '
                        'specify the store type (e.g. `store: s3`).')

        if self.source is None:
            # If the mode is COPY, the source must be specified
            if self.mode == StorageMode.COPY:
                # Check if a Storage object already exists in global_user_state
                # (e.g. used as scratch previously). Such storage objects can be
                # mounted in copy mode even though they have no source in the
                # yaml spec (the name is the source).
                handle = _get_accessible_handle(name)
                if handle is None:
                    with ux_utils.print_exception_no_traceback():
                        raise exceptions.StorageSourceError(
                            'New storage object: source must be specified when '
                            'using COPY mode.')
            else:
                # If source is not specified in COPY mode, the intent is to
                # create a bucket and use it as scratch disk. Name must be
                # specified to create bucket.
                if not name:
                    with ux_utils.print_exception_no_traceback():
                        raise exceptions.StorageSpecError(
                            'Storage source or storage name must be specified.')
            assert name is not None, handle
            validate_name(name)
            self.name = name
            return
        elif self.source is not None:
            source, is_local_source = Storage._validate_source(
                self.source, self.mode, self.sync_on_reconstruction)
            if not name:
                if is_local_source:
                    with ux_utils.print_exception_no_traceback():
                        raise exceptions.StorageNameError(
                            'Storage name must be specified if the source is '
                            'local.')
                else:
                    assert isinstance(source, str)
                    # Set name to source bucket name and continue
                    name, sub_path = self._name_from_source(source)
                    if sub_path and self._bucket_sub_path is None:
                        self._bucket_sub_path = sub_path
                    assert name is not None, source
                    self.name = name
                    return
            else:
                if is_local_source:
                    # If name is specified and source is local, upload to bucket
                    assert name is not None, source
                    validate_name(name)
                    self.name = name
                    return
                else:
                    # Both name and source should not be specified if the source
                    # is a URI. Name will be inferred from the URI.
                    with ux_utils.print_exception_no_traceback():
                        raise exceptions.StorageSpecError(
                            'Storage name should not be specified if the '
                            'source is a remote URI.')
        raise exceptions.StorageSpecError(
            f'Validation failed for storage source {self.source}, name '
            f'{self.name} and mode {self.mode}. Please check the arguments.')

    @staticmethod
    def _name_from_source(source: str) -> Tuple[str, Optional[str]]:
        """The bucket (or repo) a cloud store URL names, and the sub path
        under it that an ``hf://`` URL may give."""
        sub_path = None
        if data_utils.is_hf_path(source):
            if data_utils.is_hf_bucket_path(source):
                name, sub_path = data_utils.split_hf_path(source)
            else:
                repo_type, repo_id, _, sub_path = (
                    data_utils.split_hf_repo_path(source))
                name = HuggingFaceStore.hf_id_from_repo_parts(
                    repo_type, repo_id)
        elif source.startswith('cos://'):
            # cos url requires custom parsing
            name = data_utils.split_cos_path(source)[0]
        elif data_utils.is_az_container_endpoint(source):
            _, name, _ = data_utils.split_az_path(source)
        else:
            name = urllib.parse.urlsplit(source).netloc
        return name, sub_path

    def _add_store_from_metadata(
            self, sky_stores: Dict[StoreType,
                                   AbstractStore.StoreMetadata]) -> None:
        """Reconstructs Storage.stores from sky_stores.

        Reconstruct AbstractStore objects from sky_store's metadata and
        adds them into Storage.stores
        """
        for s_type, s_metadata in sky_stores.items():
            # When initializing from global_user_state, we override the
            # source from the YAML
            try:
                if s_type.value in _S3_COMPATIBLE_STORES:
                    store_class = _S3_COMPATIBLE_STORES[s_type.value]
                    store = store_class.from_metadata(
                        s_metadata,
                        source=self.source,
                        sync_on_reconstruction=self.sync_on_reconstruction,
                        _bucket_sub_path=self._bucket_sub_path)
                elif s_type == StoreType.S3:
                    store = S3Store.from_metadata(
                        s_metadata,
                        source=self.source,
                        sync_on_reconstruction=self.sync_on_reconstruction,
                        _bucket_sub_path=self._bucket_sub_path)
                elif s_type == StoreType.R2:
                    store = R2Store.from_metadata(
                        s_metadata,
                        source=self.source,
                        sync_on_reconstruction=self.sync_on_reconstruction,
                        _bucket_sub_path=self._bucket_sub_path)
                elif s_type == StoreType.GCS:
                    store = GcsStore.from_metadata(
                        s_metadata,
                        source=self.source,
                        sync_on_reconstruction=self.sync_on_reconstruction,
                        _bucket_sub_path=self._bucket_sub_path)
                elif s_type == StoreType.AZURE:
                    assert isinstance(s_metadata,
                                      AzureBlobStore.AzureBlobStoreMetadata)
                    store = AzureBlobStore.from_metadata(
                        s_metadata,
                        source=self.source,
                        sync_on_reconstruction=self.sync_on_reconstruction,
                        _bucket_sub_path=self._bucket_sub_path)
                elif s_type == StoreType.IBM:
                    store = IBMCosStore.from_metadata(
                        s_metadata,
                        source=self.source,
                        sync_on_reconstruction=self.sync_on_reconstruction,
                        _bucket_sub_path=self._bucket_sub_path)
                elif s_type == StoreType.OCI:
                    oci_store_cls: Type[AbstractStore] = (
                        OciS3CompatibleStore
                        if oci_s3.use_s3_api() else OciStore)
                    store = oci_store_cls.from_metadata(
                        s_metadata,
                        source=self.source,
                        sync_on_reconstruction=self.sync_on_reconstruction,
                        _bucket_sub_path=self._bucket_sub_path)
                elif s_type == StoreType.HF:
                    store = HuggingFaceStore.from_metadata(
                        s_metadata,
                        source=self.source,
                        sync_on_reconstruction=self.sync_on_reconstruction,
                        _bucket_sub_path=self._bucket_sub_path)
                elif s_type == StoreType.NEBIUS:
                    store = NebiusStore.from_metadata(
                        s_metadata,
                        source=self.source,
                        sync_on_reconstruction=self.sync_on_reconstruction,
                        _bucket_sub_path=self._bucket_sub_path)
                elif s_type == StoreType.COREWEAVE:
                    store = CoreWeaveStore.from_metadata(
                        s_metadata,
                        source=self.source,
                        sync_on_reconstruction=self.sync_on_reconstruction,
                        _bucket_sub_path=self._bucket_sub_path)
                else:
                    with ux_utils.print_exception_no_traceback():
                        raise ValueError(f'Unknown store type: {s_type}')
            # Following error is caught when an externally removed storage
            # is attempted to be fetched.
            except exceptions.StorageExternalDeletionError as e:
                if isinstance(e, exceptions.NonExistentStorageAccountError):
                    assert isinstance(s_metadata,
                                      AzureBlobStore.AzureBlobStoreMetadata)
                    logger.debug(f'Storage object {self.name!r} was attempted '
                                 'to be reconstructed while the corresponding '
                                 'storage account '
                                 f'{s_metadata.storage_account_name!r} does '
                                 'not exist.')
                else:
                    logger.debug(f'Storage object {self.name!r} was attempted '
                                 'to be reconstructed while the corresponding '
                                 'bucket was externally deleted.')
                self._gone_store_types.add(s_type)
                continue
            self._add_store(store, is_reconstructed=True)

    @classmethod
    def from_metadata(cls, metadata: StorageMetadata,
                      **override_args) -> 'Storage':
        """Create Storage from StorageMetadata object.

        Used when reconstructing Storage object and AbstractStore objects from
        global_user_state.
        """
        # Name should not be specified if the source is a cloud store URL.
        source = override_args.get('source', metadata.source)
        name = override_args.get('name', metadata.storage_name)
        # If the source is a list, it consists of local paths
        if not isinstance(source,
                          list) and data_utils.is_cloud_store_url(source):
            name = None

        storage_obj = cls(name=name,
                          source=source,
                          sync_on_reconstruction=override_args.get(
                              'sync_on_reconstruction', True))

        if metadata.mode is not None:
            storage_obj.mode = override_args.get('mode', metadata.mode)

        if metadata.mount_cached_config is not None:
            storage_obj.mount_cached_config = metadata.mount_cached_config

        if metadata.file_mount_type is not None:
            storage_obj.file_mount_type = metadata.file_mount_type

        if metadata.mount_config is not None:
            storage_obj.mount_config = metadata.mount_config

        return storage_obj

    def add_store(self,
                  store_type: Union[str, StoreType],
                  region: Optional[str] = None) -> AbstractStore:
        """Initializes and adds a new store to the storage.

        Invoked by the optimizer after it has selected a store to
        add it to Storage.

        Args:
          store_type: StoreType; Type of the storage [S3, GCS, AZURE, R2, IBM]
          region: str; Region to place the bucket in. Caller must ensure that
            the region is valid for the chosen store_type.
        """
        assert self._constructed, self
        assert self.name is not None, self

        if isinstance(store_type, str):
            store_type = StoreType(store_type)

        if self.stores.get(store_type) is not None:
            if store_type == StoreType.AZURE:
                azure_store_obj = self.stores[store_type]
                assert isinstance(azure_store_obj, AzureBlobStore)
                storage_account_name = azure_store_obj.storage_account_name
                logger.info(f'Storage type {store_type} already exists under '
                            f'storage account {storage_account_name!r}.')
            else:
                logger.info(f'Storage type {store_type} already exists.')
            store = self.stores[store_type]
            assert store is not None, self
            return store

        store_cls: Type[AbstractStore]
        # First check if it's a registered S3-compatible store
        if store_type.value in _S3_COMPATIBLE_STORES:
            store_cls = _S3_COMPATIBLE_STORES[store_type.value]
        elif store_type == StoreType.GCS:
            store_cls = GcsStore
        elif store_type == StoreType.AZURE:
            store_cls = AzureBlobStore
        elif store_type == StoreType.IBM:
            store_cls = IBMCosStore
        elif store_type == StoreType.OCI:
            store_cls = (OciS3CompatibleStore
                         if oci_s3.use_s3_api() else OciStore)
        elif store_type == StoreType.HF:
            store_cls = HuggingFaceStore
        else:
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageSpecError(
                    f'{store_type} not supported as a Store.')
        try:
            store = store_cls(
                name=self.name,
                source=self.source,
                region=region,
                sync_on_reconstruction=self.sync_on_reconstruction,
                is_sky_managed=self._is_sky_managed,
                _bucket_sub_path=self._bucket_sub_path)
        except exceptions.StorageBucketCreateError:
            # Creation failed, so this must be sky managed store. Add failure
            # to state.
            logger.error(f'Could not create {store_type} store '
                         f'with name {self.name}.')
            try:
                global_user_state.set_storage_status(self.name,
                                                     StorageStatus.INIT_FAILED)
            except ValueError as e:
                logger.error(f'Error setting storage status: {e}')
            raise
        except exceptions.StorageBucketGetError:
            # Bucket get failed, so this is not sky managed. Do not update state
            logger.error(f'Could not get {store_type} store '
                         f'with name {self.name}.')
            raise
        except exceptions.StorageInitError:
            logger.error(f'Could not initialize {store_type} store with '
                         f'name {self.name}. General initialization error.')
            raise
        except exceptions.StorageSpecError:
            logger.error(f'Could not mount externally created {store_type} '
                         f'store with name {self.name!r}.')
            raise

        # Add store to storage
        self._add_store(store)

        # Upload source to store
        self._sync_store(store)

        return store

    def _add_store(self, store: AbstractStore, is_reconstructed: bool = False):
        # Adds a store object to the storage
        store_type = StoreType.from_store(store)
        self.stores[store_type] = store
        # If store initialized and is sky managed, add to state
        if store.is_sky_managed:
            self.handle.add_store(store)
            if not is_reconstructed:
                assert self.name is not None, self
                global_user_state.add_or_update_storage(self.name, self.handle,
                                                        StorageStatus.INIT)

    def delete(self, store_type: Optional[StoreType] = None) -> None:
        """Deletes data for all sky-managed storage objects.

        If a storage is not managed by sky, it is not deleted from the cloud.
        User must manually delete any object stores created outside of sky.

        Args:
            store_type: StoreType; Specific cloud store to remove from the list
              of backing stores.
        """
        unbuilt = [t for t, s in self.stores.items() if s is None]
        if any(t not in self._gone_store_types for t in unbuilt):
            # A store type booked but never built: construction was refused,
            # did not finish, or could not look the bucket up (e.g. a 403).
            # The bucket may still exist; leave it and its record.
            logger.warning('Could not look up or construct storage '
                           f'{self.name!r}; leaving its bucket and record.')
            return
        # The rest are in the loaded record but their buckets are gone
        # (deleted outside SkyPilot): nothing left to delete for them. Only
        # a rebuild without sync_on_reconstruction (`sky storage delete`)
        # gets here; a task's teardown re-creates the bucket first.
        for t in unbuilt:
            del self.stores[t]
        if not self.stores:
            if not self._record_loaded:
                # A record under this name, if any, belongs to a storage this
                # object was refused, or never reached. Leave it.
                logger.debug(f'Storage {self.name!r} has no stores of its '
                             'own; nothing to delete.')
                return
            logger.info('No backing stores found. Deleting storage.')
            assert self.name is not None
            global_user_state.remove_storage(self.name)
            return
        if store_type is not None:
            assert self.name is not None
            store = self.stores[store_type]
            assert store is not None, self
            is_sky_managed = store.is_sky_managed
            # We delete a store from the cloud if it's sky managed. Else just
            # remove handle and return
            if is_sky_managed:
                self.handle.remove_store(store)
                store.delete()
                # Check remaining stores - if none is sky managed, remove
                # the storage from global_user_state.
                delete = True
                for store in self.stores.values():
                    assert store is not None, self
                    if store.is_sky_managed:
                        delete = False
                        break
                if delete:
                    global_user_state.remove_storage(self.name)
                else:
                    global_user_state.set_storage_handle(self.name, self.handle)
            elif self.force_delete:
                store.delete()
            # Remove store from bookkeeping
            del self.stores[store_type]
        else:
            for _, store in self.stores.items():
                assert store is not None, self
                if store.is_sky_managed:
                    self.handle.remove_store(store)
                    store.delete()
                elif self.force_delete:
                    store.delete()
            self.stores = {}
            # Remove storage from global_user_state if present
            if self.name is not None:
                global_user_state.remove_storage(self.name)

    def sync_all_stores(self):
        """Syncs the source and destinations of all stores in the Storage"""
        for _, store in self.stores.items():
            assert store is not None, self
            self._sync_store(store)

    def _sync_store(self, store: AbstractStore):
        """Runs the upload routine for the store and handles failures"""
        assert self._constructed, self
        assert self.name is not None, self

        def warn_for_git_dir(source: str):
            if os.path.isdir(os.path.join(source, '.git')):
                logger.warning(f'\'.git\' directory under \'{self.source}\' '
                               'is excluded during sync.')

        try:
            if self.source is not None:
                if isinstance(self.source, str):
                    warn_for_git_dir(self.source)
                else:
                    for source in self.source:
                        warn_for_git_dir(source)
            store.upload()
        except exceptions.StorageUploadError:
            logger.error(f'Could not upload {self.source!r} to store '
                         f'name {store.name!r}.')
            if store.is_sky_managed:
                global_user_state.set_storage_status(
                    self.name, StorageStatus.UPLOAD_FAILED)
            raise

        # Upload succeeded - update state
        if store.is_sky_managed:
            global_user_state.set_storage_status(self.name, StorageStatus.READY)

    @classmethod
    def from_handle(cls, handle: StorageHandle) -> 'Storage':
        """Create Storage from StorageHandle object.
        """
        obj = cls(name=handle.storage_name,
                  source=handle.source,
                  sync_on_reconstruction=False)
        obj.handle = handle
        obj._record_loaded = True
        obj._add_store_from_metadata(handle.sky_stores)
        return obj

    @classmethod
    def from_yaml_config(cls, config: Dict[str, Any]) -> 'Storage':
        common_utils.validate_schema(config, schemas.get_storage_schema(),
                                     'Invalid storage YAML: ')
        name = config.pop('name', None)
        source = config.pop('source', None)
        store = config.pop('store', None)
        mode_str = config.pop('mode', None)
        type_str = config.pop('type', None)
        force_delete = config.pop('_force_delete', None)
        # pylint: disable=invalid-name
        _is_sky_managed = config.pop('_is_sky_managed', None)
        # pylint: disable=invalid-name
        _bucket_sub_path = config.pop('_bucket_sub_path', None)
        if force_delete is None:
            force_delete = False

        if isinstance(mode_str, str):
            # Make mode case insensitive, if specified
            mode = StorageMode(mode_str.upper())
        else:
            mode = DEFAULT_STORAGE_MODE
        persistent = config.pop('persistent', None)
        if persistent is None:
            persistent = True

        storage_config = config.pop('config', None)

        # Parse file mount type enum if present
        file_mount_type = None
        if isinstance(type_str, str):
            file_mount_type = FileMountType(type_str.upper())

        # Parse mount_cached config if present
        mount_cached_config = None
        if storage_config is not None:
            mount_cached_dict = storage_config.get('mount_cached')
            if mount_cached_dict is not None:
                mount_cached_config = MountCachedConfig.from_yaml_config(
                    mount_cached_dict)

        # Parse mount config if present
        mount_config = None
        if storage_config is not None:
            mount_dict = storage_config.get('mount')
            if mount_dict is not None:
                mount_config = MountConfig.from_yaml_config(mount_dict)

        assert not config, f'Invalid storage args: {config.keys()}'

        # Validation of the config object happens on instantiation.
        if store is not None:
            stores = [StoreType(store.upper())]
        else:
            stores = None
        storage_obj = cls(name=name,
                          source=source,
                          persistent=persistent,
                          mode=mode,
                          stores=stores,
                          _is_sky_managed=_is_sky_managed,
                          _bucket_sub_path=_bucket_sub_path,
                          mount_cached_config=mount_cached_config,
                          file_mount_type=file_mount_type,
                          mount_config=mount_config)

        # Add force deletion flag
        storage_obj.force_delete = force_delete
        return storage_obj

    def to_yaml_config(self) -> Dict[str, Any]:
        config = {}

        def add_if_not_none(key: str, value: Optional[Any]):
            if value is not None:
                config[key] = value

        name = None
        if (self.source is None or not isinstance(self.source, str) or
                not data_utils.is_cloud_store_url(self.source)):
            # Remove name if source is a cloud store URL
            name = self.name
        add_if_not_none('name', name)
        add_if_not_none('source', self.source)

        stores = None
        is_sky_managed = self._is_sky_managed
        if self.stores:
            stores = ','.join([store.value for store in self.stores])
            store = list(self.stores.values())[0]
            if store is not None:
                is_sky_managed = store.is_sky_managed
        add_if_not_none('store', stores)
        add_if_not_none('_is_sky_managed', is_sky_managed)
        add_if_not_none('persistent', self.persistent)
        add_if_not_none('mode', self.mode.value)
        if self.file_mount_type is not None:
            config['type'] = self.file_mount_type.value
        if self.force_delete:
            config['_force_delete'] = True
        if self._bucket_sub_path is not None:
            config['_bucket_sub_path'] = self._bucket_sub_path
        storage_config_dict: Dict[str, Any] = {}
        if self.mount_cached_config is not None:
            mount_cached_dict = self.mount_cached_config.to_yaml_config()
            if mount_cached_dict:
                storage_config_dict['mount_cached'] = mount_cached_dict
        if self.mount_config is not None:
            mount_dict = self.mount_config.to_yaml_config()
            if mount_dict:
                storage_config_dict['mount'] = mount_dict
        if storage_config_dict:
            config['config'] = storage_config_dict
        return config


# Registry for S3-compatible stores
_S3_COMPATIBLE_STORES = {}


def register_s3_compatible_store(store_class):
    """Decorator to automatically register S3-compatible stores."""
    store_type = store_class.get_store_type()
    _S3_COMPATIBLE_STORES[store_type] = store_class
    return store_class


@dataclasses.dataclass
class S3CompatibleConfig:
    """Configuration for S3-compatible storage providers."""
    # Provider identification
    store_type: str  # Store type identifier (e.g., "S3", "R2", "MINIO")
    url_prefix: str  # URL prefix (e.g., "s3://", "r2://", "minio://")

    # Client creation
    client_factory: Callable[[Optional[str]], Any]
    resource_factory: Callable[[str], StorageHandle]
    split_path: Callable[[str], Tuple[str, str]]
    verify_bucket: Callable[[str], bool]

    # CLI configuration
    aws_profile: Optional[str] = None
    get_endpoint_url: Optional[Callable[[], str]] = None
    credentials_file: Optional[str] = None
    config_file: Optional[str] = None
    extra_cli_args: Optional[List[str]] = None
    # Extra environment variables to prefix onto the AWS CLI upload commands.
    # Used by OCI to disable aws-chunked uploads (see OciS3CompatibleStore).
    extra_cli_env: Optional[Dict[str, str]] = None

    # Provider-specific settings
    cloud_name: str = ''
    default_region: Optional[str] = None
    access_denied_message: str = 'Access Denied'

    # Mounting
    mount_cmd_factory: Optional[Callable] = None
    mount_cached_cmd_factory: Optional[Callable] = None

    def __post_init__(self):
        if self.extra_cli_args is None:
            self.extra_cli_args = []
        if self.extra_cli_env is None:
            self.extra_cli_env = {}


class S3CompatibleStore(AbstractStore):
    """Base class for S3-compatible object storage providers.

    This class provides a unified interface for all S3-compatible storage
    providers (AWS S3, Cloudflare R2, Nebius, MinIO, CoreWeave, etc.) by
    leveraging a configuration-driven approach that eliminates code duplication

    ## Adding a New S3-Compatible Store

    To add a new S3-compatible storage provider (e.g., MinIO),
    follow these steps:

    ### 1. Add Store Type to Enum
    First, add your store type to the StoreType enum:
    ```python
    class StoreType(enum.Enum):
        # ... existing entries ...
        MINIO = 'MINIO'
    ```

    ### 2. Create Store Class
    Create a new store class that inherits from S3CompatibleStore:
    ```python
    @register_s3_compatible_store
    class MinIOStore(S3CompatibleStore):
        '''MinIOStore for MinIO object storage.'''

        @classmethod
        def get_config(cls) -> S3CompatibleConfig:
            '''Return the configuration for MinIO.'''
            return S3CompatibleConfig(
                store_type='MINIO',
                url_prefix='minio://',
                client_factory=lambda region:\
                    data_utils.create_minio_client(region),
                resource_factory=lambda name:\
                    minio.resource('s3').Bucket(name),
                split_path=data_utils.split_minio_path,
                aws_profile='minio',
                get_endpoint_url=lambda: minio.get_endpoint_url(),
                cloud_name='minio',
                default_region='us-east-1',
                mount_cmd_factory=mounting_utils.get_minio_mount_cmd,
            )
    ```

    ### 3. Implement Required Utilities
    Create the necessary utility functions:

    #### In `sky/data/data_utils.py`:
    ```python
    def create_minio_client(region: Optional[str] = None):
        '''Create MinIO S3 client.'''
        return boto3.client('s3',
                          endpoint_url=minio.get_endpoint_url(),
                          aws_access_key_id=minio.get_access_key(),
                          aws_secret_access_key=minio.get_secret_key(),
                          region_name=region or 'us-east-1')

    def split_minio_path(minio_path: str) -> Tuple[str, str]:
        '''Split minio://bucket/key into (bucket, key).'''
        path_parts = minio_path.replace('minio://', '').split('/', 1)
        bucket = path_parts[0]
        key = path_parts[1] if len(path_parts) > 1 else ''
        return bucket, key
    ```

    #### In `sky/utils/mounting_utils.py`:
    ```python
    def get_minio_mount_cmd(profile: str, bucket_name: str, endpoint_url: str,
                           mount_path: str,
                           bucket_sub_path: Optional[str]) -> str:
        '''Generate MinIO mount command using s3fs.'''
        # Implementation similar to other S3-compatible mount commands
        pass
    ```

    ### 4. Create Adapter Module (if needed)
    Create `sky/adaptors/minio.py` for MinIO-specific configuration:
    ```python
    '''MinIO adapter for SkyPilot.'''

    MINIO_PROFILE_NAME = 'minio'

    def get_endpoint_url() -> str:
        '''Get MinIO endpoint URL from configuration.'''
        # Read from ~/.minio/config or environment variables
        pass

    def resource(resource_name: str):
        '''Get MinIO resource.'''
        # Implementation for creating MinIO resources
        pass
    ```

    """

    _ACCESS_DENIED_MESSAGE = 'Access Denied'

    def __init__(self,
                 name: str,
                 source: str,
                 region: Optional[str] = None,
                 is_sky_managed: Optional[bool] = None,
                 sync_on_reconstruction: bool = True,
                 _bucket_sub_path: Optional[str] = None):
        # Initialize configuration first to get defaults
        self.config = self.__class__.get_config()

        # Use provider's default region if not specified
        if region is None:
            region = self.config.default_region

        # Initialize S3CompatibleStore specific attributes
        self.client: 'mypy_boto3_s3.Client'
        self.bucket: 'StorageHandle'

        # Call parent constructor
        super().__init__(name, source, region, is_sky_managed,
                         sync_on_reconstruction, _bucket_sub_path)

    @classmethod
    @abstractmethod
    def get_config(cls) -> S3CompatibleConfig:
        """Return the configuration for this S3-compatible provider."""
        pass

    @classmethod
    def get_store_type(cls) -> str:
        """Return the store type identifier from configuration."""
        return cls.get_config().store_type

    @property
    def provider_prefixes(self) -> set:
        """Dynamically get all provider prefixes from registered stores."""
        prefixes = set()

        # Get prefixes from all registered S3-compatible stores
        for store_class in _S3_COMPATIBLE_STORES.values():
            config = store_class.get_config()
            prefixes.add(config.url_prefix)

        # Add hardcoded prefixes for non-S3-compatible stores
        prefixes.update({
            'gs://',  # GCS
            'https://',  # Azure
            'cos://',  # IBM COS
            'oci://',  # OCI
        })

        return prefixes

    def _validate(self):
        if self.source is not None and isinstance(self.source, str):
            if self.source.startswith(self.config.url_prefix):
                bucket_name, _ = self.config.split_path(self.source)
                assert self.name == bucket_name, (
                    f'{self.config.store_type} Bucket is specified as path, '
                    f'the name should be the same as {self.config.store_type} '
                    f'bucket.')
                # Only verify if this is NOT the same store type as the source
                if self.__class__.get_store_type() != self.config.store_type:
                    assert self.config.verify_bucket(self.name), (
                        f'Source specified as {self.source},'
                        f'a {self.config.store_type} '
                        f'bucket. {self.config.store_type} Bucket should exist.'
                    )
            elif self.source.startswith('gs://'):
                assert self.name == data_utils.split_gcs_path(self.source)[0], (
                    'GCS Bucket is specified as path, the name should be '
                    'the same as GCS bucket.')
                if not isinstance(self, GcsStore):
                    assert data_utils.verify_gcs_bucket(self.name), (
                        f'Source specified as {self.source}, a GCS bucket. ',
                        'GCS Bucket should exist.')
            elif data_utils.is_az_container_endpoint(self.source):
                storage_account_name, container_name, _ = (
                    data_utils.split_az_path(self.source))
                assert self.name == container_name, (
                    'Azure bucket is specified as path, the name should be '
                    'the same as Azure bucket.')
                if not isinstance(self, AzureBlobStore):
                    assert data_utils.verify_az_bucket(
                        storage_account_name, self.name
                    ), (f'Source specified as {self.source}, an Azure bucket. '
                        'Azure bucket should exist.')
            elif self.source.startswith('cos://'):
                assert self.name == data_utils.split_cos_path(self.source)[0], (
                    'COS Bucket is specified as path, the name should be '
                    'the same as COS bucket.')
                if not isinstance(self, IBMCosStore):
                    assert data_utils.verify_ibm_cos_bucket(self.name), (
                        f'Source specified as {self.source}, a COS bucket. ',
                        'COS Bucket should exist.')
            elif self.source.startswith('oci://'):
                raise NotImplementedError(
                    f'Moving data from OCI to {self.source} is ',
                    'currently not supported.')

        # Validate name
        self.name = self.validate_name(self.name)

        # Check if the storage is enabled
        if not _is_storage_cloud_enabled(self.config.cloud_name):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.ResourcesUnavailableError(
                    f'Storage "store: {self.config.store_type.lower()}" '
                    f'specified, but '
                    f'{self.config.cloud_name} access is disabled. '
                    'To fix, enable '
                    f'{self.config.cloud_name} by running `sky check`.')

    @classmethod
    def validate_name(cls, name: str) -> str:
        """Validates the name of the S3 store.

        Source for rules: https://docs.aws.amazon.com/AmazonS3/latest/userguide/bucketnamingrules.html # pylint: disable=line-too-long
        """

        def _raise_no_traceback_name_error(err_str):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageNameError(err_str)

        if name is not None and isinstance(name, str):
            if not 3 <= len(name) <= 63:
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} must be between 3 (min) '
                    'and 63 (max) characters long.')

            # Check for valid characters and start/end with a letter or number
            pattern = r'^[a-z0-9][-a-z0-9.]*[a-z0-9]$'
            if not re.match(pattern, name):
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} can consist only of '
                    'lowercase letters, numbers, dots (.), and hyphens (-). '
                    'It must begin and end with a letter or number.')

            # Check for two adjacent periods
            if '..' in name:
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} must not contain '
                    'two adjacent periods.')

            # Check for IP address format
            ip_pattern = r'^(?:\d{1,3}\.){3}\d{1,3}$'
            if re.match(ip_pattern, name):
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} must not be formatted as '
                    'an IP address (for example, 192.168.5.4).')

            # Check for 'xn--' prefix
            if name.startswith('xn--'):
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} must not start with the '
                    'prefix "xn--".')

            # Check for '-s3alias' suffix
            if name.endswith('-s3alias'):
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} must not end with the '
                    'suffix "-s3alias".')

            # Check for '--ol-s3' suffix
            if name.endswith('--ol-s3'):
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} must not end with the '
                    'suffix "--ol-s3".')
        else:
            _raise_no_traceback_name_error('Store name must be specified.')
        return name

    def initialize(self):
        """Initializes the S3 store object on the cloud.

        Initialization involves fetching bucket if exists, or creating it if
        it does not.

        Raises:
          StorageBucketCreateError: If bucket creation fails
          StorageBucketGetError: If fetching existing bucket fails
          StorageInitError: If general initialization fails.
        """
        self.client = self.config.client_factory(self.region)
        self.bucket, is_new_bucket = self._get_bucket()
        if self.is_sky_managed is None:
            # If is_sky_managed is not specified, then this is a new storage
            # object (i.e., did not exist in global_user_state) and we should
            # set the is_sky_managed property.
            # If is_sky_managed is specified, then we take no action.
            self.is_sky_managed = is_new_bucket

    def upload(self):
        """Uploads source to store bucket.

        Upload must be called by the Storage handler - it is not called on
        Store initialization.

        Raises:
            StorageUploadError: if upload fails.
        """
        try:
            if isinstance(self.source, list):
                self.batch_aws_rsync(self.source, create_dirs=True)
            elif self.source is not None:
                if self._is_same_provider_source():
                    pass  # No transfer needed
                elif self._needs_cross_provider_transfer():
                    self._transfer_from_other_provider()
                else:
                    self.batch_aws_rsync([self.source])
        except exceptions.StorageUploadError:
            raise
        except Exception as e:
            raise exceptions.StorageUploadError(
                f'Upload failed for store {self.name}') from e

    def _is_same_provider_source(self) -> bool:
        """Check if source is from the same provider."""
        return isinstance(self.source, str) and self.source.startswith(
            self.config.url_prefix)

    def _needs_cross_provider_transfer(self) -> bool:
        """Check if source needs cross-provider transfer."""
        if not isinstance(self.source, str):
            return False
        return any(
            self.source.startswith(prefix) for prefix in self.provider_prefixes)

    def _detect_source_type(self) -> str:
        """Detect the source provider type from URL."""
        if not isinstance(self.source, str):
            return 'unknown'

        for provider in self.provider_prefixes:
            if self.source.startswith(provider):
                return provider[:-len('://')]
        return ''

    def _transfer_from_other_provider(self):
        """Transfer data from another cloud to this S3-compatible store."""
        source_type = self._detect_source_type()
        target_type = self.config.store_type.lower()

        if hasattr(data_transfer, f'{source_type}_to_{target_type}'):
            transfer_func = getattr(data_transfer,
                                    f'{source_type}_to_{target_type}')
            transfer_func(self.name, self.name)
        else:
            with ux_utils.print_exception_no_traceback():
                raise NotImplementedError(
                    f'Transfer from {source_type} to {target_type} '
                    'is not yet supported.')

    def delete(self) -> None:
        """Delete the bucket or sub-path."""
        if self._bucket_sub_path is not None and not self.is_sky_managed:
            return self._delete_sub_path()

        deleted_by_skypilot = self._delete_bucket(self.name)
        provider = self.config.store_type
        if deleted_by_skypilot:
            msg_str = f'Deleted {provider} bucket {self.name}.'
        else:
            msg_str = f'{provider} bucket {self.name} may have been deleted ' \
                      f'externally. Removing from local state.'
        logger.info(f'{colorama.Fore.GREEN}{msg_str}{colorama.Style.RESET_ALL}')

    def get_handle(self) -> StorageHandle:
        """Get storage handle using provider's resource factory."""
        return self.config.resource_factory(self.name)

    def _download_file(self, remote_path: str, local_path: str) -> None:
        """Download file using S3 API."""
        self.bucket.download_file(remote_path, local_path)

    def mount_command(self, mount_path: str, read_only: bool = False) -> str:
        """Get mount command using provider's mount factory."""
        if self.config.mount_cmd_factory is None:
            raise exceptions.NotSupportedError(
                f'Mounting not supported for {self.config.store_type}')

        install_cmd = mounting_utils.get_s3_mount_install_cmd()
        mount_cmd = self.config.mount_cmd_factory(self.bucket.name,
                                                  mount_path,
                                                  self._bucket_sub_path,
                                                  read_only=read_only)
        return mounting_utils.get_mounting_command(mount_path, install_cmd,
                                                   mount_cmd)

    def mount_cached_command(self,
                             mount_path: str,
                             config: Optional[MountCachedConfig] = None) -> str:
        """Get cached mount command. Can be overridden by subclasses."""
        if self.config.mount_cached_cmd_factory is None:
            raise exceptions.NotSupportedError(
                f'Cached mounting not supported for {self.config.store_type}')

        install_cmd = mounting_utils.get_rclone_install_cmd()
        mount_cmd = self.config.mount_cached_cmd_factory(
            self.bucket.name, mount_path, self._bucket_sub_path, config)
        return mounting_utils.get_mounting_command(mount_path, install_cmd,
                                                   mount_cmd)

    def batch_aws_rsync(self,
                        source_path_list: List[Path],
                        create_dirs: bool = False) -> None:
        """Generic S3-compatible rsync using AWS CLI."""
        sub_path = f'/{self._bucket_sub_path}' if self._bucket_sub_path else ''

        def get_file_sync_command(base_dir_path, file_names):
            includes = ' '.join([
                f'--include {shlex.quote(file_name)}'
                for file_name in file_names
            ])
            base_dir_path = shlex.quote(base_dir_path)

            # Build AWS CLI command with provider-specific configuration
            cmd_parts = ['aws s3 sync --no-follow-symlinks --exclude="*"']
            cmd_parts.append(f'{includes} {base_dir_path}')
            cmd_parts.append(shlex.quote(f's3://{self.name}{sub_path}'))

            # Add provider-specific arguments
            if self.config.get_endpoint_url:
                cmd_parts.append(
                    f'--endpoint-url {self.config.get_endpoint_url()}')
            if self.config.aws_profile:
                cmd_parts.append(f'--profile={self.config.aws_profile}')
            if self.config.extra_cli_args:
                cmd_parts.extend(self.config.extra_cli_args)

            # Handle credentials file via environment
            cmd = ' '.join(cmd_parts)
            if self.config.credentials_file:
                cmd = 'AWS_SHARED_CREDENTIALS_FILE=' + \
                f'{self.config.credentials_file} {cmd}'
            if self.config.config_file:
                cmd = 'AWS_CONFIG_FILE=' + \
                f'{self.config.config_file} {cmd}'
            for env_key, env_val in (self.config.extra_cli_env or {}).items():
                cmd = f'{env_key}={env_val} {cmd}'

            return cmd

        def get_dir_sync_command(src_dir_path, dest_dir_name):
            # we exclude .git directory from the sync
            excluded_list = storage_utils.get_excluded_files(src_dir_path)
            excluded_list.append('.git/*')

            # Process exclusion patterns to make them work correctly with aws
            # s3 sync - this logic is from S3Store2 to ensure compatibility
            processed_excludes = []
            for excluded_path in excluded_list:
                # Check if the path is a directory exclusion pattern
                # For AWS S3 sync, directory patterns need to end with "/*" to
                # exclude all contents
                if (excluded_path.endswith('/') or os.path.isdir(
                        os.path.join(src_dir_path, excluded_path.rstrip('/')))):
                    # Remove any trailing slash and add '/*' to exclude all
                    # contents
                    processed_excludes.append(f'{excluded_path.rstrip("/")}/*')
                else:
                    processed_excludes.append(excluded_path)

            excludes = ' '.join([
                f'--exclude {shlex.quote(file_name)}'
                for file_name in processed_excludes
            ])
            src_dir_path = shlex.quote(src_dir_path)

            cmd_parts = ['aws s3 sync --no-follow-symlinks']
            cmd_parts.append(f'{excludes} {src_dir_path}')
            cmd_parts.append(
                shlex.quote(f's3://{self.name}{sub_path}/{dest_dir_name}'))

            if self.config.get_endpoint_url:
                cmd_parts.append(
                    f'--endpoint-url {self.config.get_endpoint_url()}')
            if self.config.aws_profile:
                cmd_parts.append(f'--profile={self.config.aws_profile}')
            if self.config.extra_cli_args:
                cmd_parts.extend(self.config.extra_cli_args)

            cmd = ' '.join(cmd_parts)
            if self.config.credentials_file:
                cmd = 'AWS_SHARED_CREDENTIALS_FILE=' + \
                f'{self.config.credentials_file} {cmd}'
            if self.config.config_file:
                cmd = 'AWS_CONFIG_FILE=' + \
                f'{self.config.config_file} {cmd}'
            for env_key, env_val in (self.config.extra_cli_env or {}).items():
                cmd = f'{env_key}={env_val} {cmd}'

            return cmd

        # Generate message for upload
        if len(source_path_list) > 1:
            source_message = f'{len(source_path_list)} paths'
        else:
            source_message = source_path_list[0]

        provider_prefix = self.config.url_prefix
        log_path = sky_logging.generate_tmp_logging_file_path(
            _STORAGE_LOG_FILE_NAME)
        sync_path = (f'{source_message} -> '
                     f'{provider_prefix}{self.name}{sub_path}/')

        with rich_utils.safe_status(
                ux_utils.spinner_message(f'Syncing {sync_path}',
                                         log_path=log_path)):
            data_utils.parallel_upload(
                source_path_list,
                get_file_sync_command,
                get_dir_sync_command,
                log_path,
                self.name,
                self.config.access_denied_message,
                create_dirs=create_dirs,
                max_concurrent_uploads=_MAX_CONCURRENT_UPLOADS)

        logger.info(
            ux_utils.finishing_message(f'Storage synced: {sync_path}',
                                       log_path))

    def _get_bucket(self) -> Tuple[StorageHandle, bool]:
        """Get or create bucket using S3 API."""
        bucket = self.config.resource_factory(self.name)

        try:
            # Try Public bucket case.
            self.client.head_bucket(Bucket=self.name)
            self._validate_existing_bucket()
            return bucket, False
        except aws.botocore_exceptions().ClientError as e:
            error_code = e.response['Error']['Code']
            if error_code == '403':
                command = f'aws s3 ls s3://{self.name}'
                if self.config.aws_profile:
                    command += f' --profile={self.config.aws_profile}'
                if self.config.get_endpoint_url:
                    command += f' --endpoint-url '\
                        f'{self.config.get_endpoint_url()}'
                if self.config.credentials_file:
                    command = (f'AWS_SHARED_CREDENTIALS_FILE='
                               f'{self.config.credentials_file} {command}')
                if self.config.config_file:
                    command = 'AWS_CONFIG_FILE=' + \
                    f'{self.config.config_file} {command}'
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageBucketGetError(
                        _BUCKET_FAIL_TO_CONNECT_MESSAGE.format(name=self.name) +
                        f' To debug, consider running `{command}`.') from e

        if isinstance(self.source, str) and self.source.startswith(
                self.config.url_prefix):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageBucketGetError(
                    'Attempted to use a non-existent bucket as a source: '
                    f'{self.source}.')

        # If bucket cannot be found, create it if needed
        if self.sync_on_reconstruction:
            bucket = self._create_bucket(self.name)
            return bucket, True
        else:
            raise exceptions.StorageExternalDeletionError(
                'Attempted to fetch a non-existent bucket: '
                f'{self.name}')

    def _create_bucket(self, bucket_name: str) -> StorageHandle:
        """Create bucket using S3 API."""
        try:
            create_bucket_config: Dict[str, Any] = {'Bucket': bucket_name}
            if self.region is not None and self.region != 'us-east-1':
                create_bucket_config['CreateBucketConfiguration'] = {
                    'LocationConstraint': self.region
                }
            self.client.create_bucket(**create_bucket_config)
            logger.info(
                f'  {colorama.Style.DIM}Created S3 bucket {bucket_name!r} in '
                f'{self.region or "us-east-1"}{colorama.Style.RESET_ALL}')

            # Add AWS tags configured in config.yaml to the bucket.
            # This is useful for cost tracking and external cleanup.
            bucket_tags = skypilot_config.get_effective_region_config(
                cloud=self.config.cloud_name,
                region=None,
                keys=('labels',),
                default_value={})
            if bucket_tags:
                self.client.put_bucket_tagging(
                    Bucket=bucket_name,
                    Tagging={
                        'TagSet': [{
                            'Key': k,
                            'Value': v
                        } for k, v in bucket_tags.items()]
                    })
        except aws.botocore_exceptions().ClientError as e:
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageBucketCreateError(
                    f'Attempted to create S3 bucket {self.name} but failed.'
                ) from e
        return self.config.resource_factory(bucket_name)

    def _delete_bucket(self, bucket_name: str) -> bool:
        """Delete bucket using AWS CLI."""
        cmd_parts = [f'aws s3 rb s3://{bucket_name} --force']

        if self.config.aws_profile:
            cmd_parts.append(f'--profile={self.config.aws_profile}')
        if self.config.get_endpoint_url:
            cmd_parts.append(f'--endpoint-url {self.config.get_endpoint_url()}')

        remove_command = ' '.join(cmd_parts)

        if self.config.credentials_file:
            remove_command = (f'AWS_SHARED_CREDENTIALS_FILE='
                              f'{self.config.credentials_file} '
                              f'{remove_command}')
        if self.config.config_file:
            remove_command = 'AWS_CONFIG_FILE=' + \
            f'{self.config.config_file} {remove_command}'
        return self._execute_remove_command(
            remove_command, bucket_name,
            f'Deleting {self.config.store_type} bucket {bucket_name}',
            (f'Failed to delete {self.config.store_type} bucket '
             f'{bucket_name}.'))

    def _execute_remove_command(self, command: str, bucket_name: str,
                                hint_operating: str, hint_failed: str) -> bool:
        """Execute bucket removal command."""
        try:
            with rich_utils.safe_status(
                    ux_utils.spinner_message(hint_operating)):
                subprocess.check_output(command,
                                        stderr=subprocess.STDOUT,
                                        shell=True)
        except subprocess.CalledProcessError as e:
            if 'NoSuchBucket' in e.output.decode('utf-8'):
                logger.debug(
                    _BUCKET_EXTERNALLY_DELETED_DEBUG_MESSAGE.format(
                        bucket_name=bucket_name))
                return False
            else:
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageBucketDeleteError(
                        f'{hint_failed}'
                        f'Detailed error: {e.output}')
        return True

    def _delete_sub_path(self) -> None:
        """Remove objects from the sub path in the bucket."""
        assert self._bucket_sub_path is not None, 'bucket_sub_path is not set'
        deleted_by_skypilot = self._delete_bucket_sub_path(
            self.name, self._bucket_sub_path)
        provider = self.config.store_type
        if deleted_by_skypilot:
            msg_str = (f'Removed objects from {provider} bucket '
                       f'{self.name}/{self._bucket_sub_path}.')
        else:
            msg_str = (f'Failed to remove objects from {provider} bucket '
                       f'{self.name}/{self._bucket_sub_path}.')
        logger.info(f'{colorama.Fore.GREEN}{msg_str}{colorama.Style.RESET_ALL}')

    def _delete_bucket_sub_path(self, bucket_name: str, sub_path: str) -> bool:
        """Delete objects in the sub path from the bucket."""
        sub_path_url = shlex.quote(f's3://{bucket_name}/{sub_path}/')
        cmd_parts = [f'aws s3 rm {sub_path_url} --recursive']

        if self.config.aws_profile:
            cmd_parts.append(f'--profile={self.config.aws_profile}')
        if self.config.get_endpoint_url:
            cmd_parts.append(f'--endpoint-url {self.config.get_endpoint_url()}')

        remove_command = ' '.join(cmd_parts)

        if self.config.credentials_file:
            remove_command = (f'AWS_SHARED_CREDENTIALS_FILE='
                              f'{self.config.credentials_file} '
                              f'{remove_command}')
        if self.config.config_file:
            remove_command = 'AWS_CONFIG_FILE=' + \
            f'{self.config.config_file} {remove_command}'
        return self._execute_remove_command(
            remove_command, bucket_name,
            (f'Removing objects from {self.config.store_type} bucket '
             f'{bucket_name}/{sub_path}'),
            (f'Failed to remove objects from {self.config.store_type} '
             f'bucket {bucket_name}/{sub_path}.'))


class GcsStore(AbstractStore):
    """GcsStore inherits from Storage Object and represents the backend
    for GCS buckets.
    """

    _ACCESS_DENIED_MESSAGE = 'AccessDeniedException'

    def __init__(self,
                 name: str,
                 source: str,
                 region: Optional[str] = 'us-central1',
                 is_sky_managed: Optional[bool] = None,
                 sync_on_reconstruction: Optional[bool] = True,
                 _bucket_sub_path: Optional[str] = None):
        self.client: 'storage.Client'
        self.bucket: StorageHandle
        super().__init__(name, source, region, is_sky_managed,
                         sync_on_reconstruction, _bucket_sub_path)

    def _validate(self):
        if self.source is not None and isinstance(self.source, str):
            if self.source.startswith('s3://'):
                assert self.name == data_utils.split_s3_path(self.source)[0], (
                    'S3 Bucket is specified as path, the name should be the'
                    ' same as S3 bucket.')
                assert data_utils.verify_s3_bucket(self.name), (
                    f'Source specified as {self.source}, an S3 bucket. ',
                    'S3 Bucket should exist.')
            elif self.source.startswith('gs://'):
                assert self.name == data_utils.split_gcs_path(self.source)[0], (
                    'GCS Bucket is specified as path, the name should be '
                    'the same as GCS bucket.')
            elif data_utils.is_az_container_endpoint(self.source):
                storage_account_name, container_name, _ = (
                    data_utils.split_az_path(self.source))
                assert self.name == container_name, (
                    'Azure bucket is specified as path, the name should be '
                    'the same as Azure bucket.')
                assert data_utils.verify_az_bucket(
                    storage_account_name, self.name), (
                        f'Source specified as {self.source}, an Azure bucket. '
                        'Azure bucket should exist.')
            elif self.source.startswith('r2://'):
                assert self.name == data_utils.split_r2_path(self.source)[0], (
                    'R2 Bucket is specified as path, the name should be '
                    'the same as R2 bucket.')
                assert data_utils.verify_r2_bucket(self.name), (
                    f'Source specified as {self.source}, a R2 bucket. ',
                    'R2 Bucket should exist.')
            elif self.source.startswith('nebius://'):
                assert self.name == data_utils.split_nebius_path(
                    self.source)[0], (
                        'Nebius Object Storage is specified as path, the name '
                        'should be the same as R2 bucket.')
                assert data_utils.verify_nebius_bucket(self.name), (
                    f'Source specified as {self.source}, a Nebius Object '
                    f'Storage bucket. Nebius Object Storage Bucket should '
                    f'exist.')
            elif self.source.startswith('cos://'):
                assert self.name == data_utils.split_cos_path(self.source)[0], (
                    'COS Bucket is specified as path, the name should be '
                    'the same as COS bucket.')
                assert data_utils.verify_ibm_cos_bucket(self.name), (
                    f'Source specified as {self.source}, a COS bucket. ',
                    'COS Bucket should exist.')
            elif self.source.startswith('oci://'):
                raise NotImplementedError(
                    'Moving data from OCI to GCS is currently not supported.')
            elif self.source.startswith('cw://'):
                raise NotImplementedError(
                    'Moving data from CoreWeave Object Storage to GCS is'
                    ' currently not supported.')
        # Validate name
        self.name = self.validate_name(self.name)
        # Check if the storage is enabled
        if not _is_storage_cloud_enabled(str(clouds.GCP())):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.ResourcesUnavailableError(
                    'Storage \'store: gcs\' specified, but '
                    'GCP access is disabled. To fix, enable '
                    'GCP by running `sky check`. '
                    'More info: https://docs.skypilot.co/en/latest/getting-started/installation.html.')  # pylint: disable=line-too-long

    @classmethod
    def validate_name(cls, name: str) -> str:
        """Validates the name of the GCS store.

        Source for rules: https://cloud.google.com/storage/docs/buckets#naming
        """

        def _raise_no_traceback_name_error(err_str):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageNameError(err_str)

        if name is not None and isinstance(name, str):
            # Check for overall length
            if not 3 <= len(name) <= 222:
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} must contain 3-222 '
                    'characters.')

            # Check for valid characters and start/end with a number or letter
            pattern = r'^[a-z0-9][-a-z0-9._]*[a-z0-9]$'
            if not re.match(pattern, name):
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} can only contain '
                    'lowercase letters, numeric characters, dashes (-), '
                    'underscores (_), and dots (.). Spaces are not allowed. '
                    'Names must start and end with a number or letter.')

            # Check for 'goog' prefix and 'google' in the name
            if name.startswith('goog') or any(
                    s in name
                    for s in ['google', 'g00gle', 'go0gle', 'g0ogle']):
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} cannot begin with the '
                    '"goog" prefix or contain "google" in various forms.')

            # Check for dot-separated components length
            components = name.split('.')
            if any(len(component) > 63 for component in components):
                _raise_no_traceback_name_error(
                    'Invalid store name: Dot-separated components in name '
                    f'{name} can be no longer than 63 characters.')

            if '..' in name or '.-' in name or '-.' in name:
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} must not contain two '
                    'adjacent periods or a dot next to a hyphen.')

            # Check for IP address format
            ip_pattern = r'^(?:\d{1,3}\.){3}\d{1,3}$'
            if re.match(ip_pattern, name):
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} cannot be represented as '
                    'an IP address in dotted-decimal notation '
                    '(for example, 192.168.5.4).')
        else:
            _raise_no_traceback_name_error('Store name must be specified.')
        return name

    def initialize(self):
        """Initializes the GCS store object on the cloud.

        Initialization involves fetching bucket if exists, or creating it if
        it does not.

        Raises:
          StorageBucketCreateError: If bucket creation fails
          StorageBucketGetError: If fetching existing bucket fails
          StorageInitError: If general initialization fails.
        """
        self.client = gcp.storage_client()
        self.bucket, is_new_bucket = self._get_bucket()
        if self.is_sky_managed is None:
            # If is_sky_managed is not specified, then this is a new storage
            # object (i.e., did not exist in global_user_state) and we should
            # set the is_sky_managed property.
            # If is_sky_managed is specified, then we take no action.
            self.is_sky_managed = is_new_bucket

    def upload(self):
        """Uploads source to store bucket.

        Upload must be called by the Storage handler - it is not called on
        Store initialization.

        Raises:
            StorageUploadError: if upload fails.
        """
        try:
            if isinstance(self.source, list):
                self.batch_gsutil_rsync(self.source, create_dirs=True)
            elif self.source is not None:
                if self.source.startswith('gs://'):
                    pass
                elif self.source.startswith('s3://'):
                    self._transfer_to_gcs()
                elif self.source.startswith('r2://'):
                    self._transfer_to_gcs()
                elif self.source.startswith('oci://'):
                    self._transfer_to_gcs()
                else:
                    # If a single directory is specified in source, upload
                    # contents to root of bucket by suffixing /*.
                    self.batch_gsutil_rsync([self.source])
        except exceptions.StorageUploadError:
            raise
        except Exception as e:
            raise exceptions.StorageUploadError(
                f'Upload failed for store {self.name}') from e

    def delete(self) -> None:
        if self._bucket_sub_path is not None and not self.is_sky_managed:
            return self._delete_sub_path()

        deleted_by_skypilot = self._delete_gcs_bucket(self.name)
        if deleted_by_skypilot:
            msg_str = f'Deleted GCS bucket {self.name}.'
        else:
            msg_str = f'GCS bucket {self.name} may have been deleted ' \
                      f'externally. Removing from local state.'
        logger.info(f'{colorama.Fore.GREEN}{msg_str}'
                    f'{colorama.Style.RESET_ALL}')

    def _delete_sub_path(self) -> None:
        assert self._bucket_sub_path is not None, 'bucket_sub_path is not set'
        deleted_by_skypilot = self._delete_gcs_bucket(self.name,
                                                      self._bucket_sub_path)
        if deleted_by_skypilot:
            msg_str = f'Deleted objects in GCS bucket ' \
                      f'{self.name}/{self._bucket_sub_path}.'
        else:
            msg_str = f'GCS bucket {self.name} may have ' \
                      'been deleted externally.'
        logger.info(f'{colorama.Fore.GREEN}{msg_str}'
                    f'{colorama.Style.RESET_ALL}')

    def get_handle(self) -> StorageHandle:
        return self.client.get_bucket(self.name)

    def batch_gsutil_cp(self,
                        source_path_list: List[Path],
                        create_dirs: bool = False) -> None:
        """Invokes gsutil cp -n to batch upload a list of local paths

        -n flag to gsutil cp checks the existence of an object before uploading,
        making it similar to gsutil rsync. Since it allows specification of a
        list of files, it is faster than calling gsutil rsync on each file.
        However, unlike rsync, files are compared based on just their filename,
        and any updates to a file would not be copied to the bucket.
        """
        # Generate message for upload
        if len(source_path_list) > 1:
            source_message = f'{len(source_path_list)} paths'
        else:
            source_message = source_path_list[0]

        # If the source_path list contains a directory, then gsutil cp -n
        # copies the dir as is to the root of the bucket. To copy the
        # contents of directory to the root, add /* to the directory path
        # e.g., /mydir/*
        source_path_list = [
            str(path) + '/*' if
            (os.path.isdir(path) and not create_dirs) else str(path)
            for path in source_path_list
        ]
        copy_list = '\n'.join(
            os.path.abspath(os.path.expanduser(p)) for p in source_path_list)
        gsutil_alias, alias_gen = data_utils.get_gsutil_command()
        sub_path = (f'/{self._bucket_sub_path}'
                    if self._bucket_sub_path else '')
        dest_url = shlex.quote(f'gs://{self.name}{sub_path}')
        # copy_list holds client-controlled paths, so it is quoted as a single
        # shell argument (the quoting keeps the embedded newlines).
        sync_command = (f'{alias_gen}; echo {shlex.quote(copy_list)} | '
                        f'{gsutil_alias} cp -e -n -r -I {dest_url}')
        log_path = sky_logging.generate_tmp_logging_file_path(
            _STORAGE_LOG_FILE_NAME)
        sync_path = f'{source_message} -> gs://{self.name}{sub_path}/'
        with rich_utils.safe_status(
                ux_utils.spinner_message(f'Syncing {sync_path}',
                                         log_path=log_path)):
            data_utils.run_upload_cli(sync_command,
                                      self._ACCESS_DENIED_MESSAGE,
                                      bucket_name=self.name,
                                      log_path=log_path)
        logger.info(
            ux_utils.finishing_message(f'Storage synced: {sync_path}',
                                       log_path))

    def batch_gsutil_rsync(self,
                           source_path_list: List[Path],
                           create_dirs: bool = False) -> None:
        """Invokes gsutil rsync to batch upload a list of local paths

        Since gsutil rsync does not support include commands, We use negative
        look-ahead regex to exclude everything else than the path(s) we want to
        upload.

        Since gsutil rsync does not support batch operations, we construct
        multiple commands to be run in parallel.

        Args:
            source_path_list: List of paths to local files or directories
            create_dirs: If the local_path is a directory and this is set to
                False, the contents of the directory are directly uploaded to
                root of the bucket. If the local_path is a directory and this is
                set to True, the directory is created in the bucket root and
                contents are uploaded to it.
        """
        sub_path = (f'/{self._bucket_sub_path}'
                    if self._bucket_sub_path else '')

        def get_file_sync_command(base_dir_path, file_names):
            # file_names are client-controlled (they are the names of the
            # uploaded files), so the regex is built first and then quoted as a
            # single shell argument.
            sync_format = '|'.join(file_names)
            exclude_pattern = shlex.quote(f'^(?!{sync_format}$).*')
            gsutil_alias, alias_gen = data_utils.get_gsutil_command()
            base_dir_path = shlex.quote(base_dir_path)
            dest_url = shlex.quote(f'gs://{self.name}{sub_path}')
            sync_command = (f'{alias_gen}; {gsutil_alias} '
                            f'rsync -e -x {exclude_pattern} '
                            f'{base_dir_path} {dest_url}')
            return sync_command

        def get_dir_sync_command(src_dir_path, dest_dir_name):
            excluded_list = storage_utils.get_excluded_files(src_dir_path)
            # we exclude .git directory from the sync
            excluded_list.append(r'^\.git/.*$')
            # excluded_list is derived from client-controlled file names, so the
            # regex is built first and then quoted as a single shell argument.
            excludes = '|'.join(excluded_list)
            exclude_pattern = shlex.quote(f'({excludes})')
            gsutil_alias, alias_gen = data_utils.get_gsutil_command()
            src_dir_path = shlex.quote(src_dir_path)
            dest_url = shlex.quote(
                f'gs://{self.name}{sub_path}/{dest_dir_name}')
            sync_command = (f'{alias_gen}; {gsutil_alias} '
                            f'rsync -e -r -x {exclude_pattern} {src_dir_path} '
                            f'{dest_url}')
            return sync_command

        # Generate message for upload
        if len(source_path_list) > 1:
            source_message = f'{len(source_path_list)} paths'
        else:
            source_message = source_path_list[0]

        log_path = sky_logging.generate_tmp_logging_file_path(
            _STORAGE_LOG_FILE_NAME)
        sync_path = f'{source_message} -> gs://{self.name}{sub_path}/'
        with rich_utils.safe_status(
                ux_utils.spinner_message(f'Syncing {sync_path}',
                                         log_path=log_path)):
            data_utils.parallel_upload(
                source_path_list,
                get_file_sync_command,
                get_dir_sync_command,
                log_path,
                self.name,
                self._ACCESS_DENIED_MESSAGE,
                create_dirs=create_dirs,
                max_concurrent_uploads=_MAX_CONCURRENT_UPLOADS)
        logger.info(
            ux_utils.finishing_message(f'Storage synced: {sync_path}',
                                       log_path))

    def _transfer_to_gcs(self) -> None:
        if isinstance(self.source, str) and self.source.startswith('s3://'):
            data_transfer.s3_to_gcs(self.name, self.name)
        elif isinstance(self.source, str) and self.source.startswith('r2://'):
            data_transfer.r2_to_gcs(self.name, self.name)

    def _get_bucket(self) -> Tuple[StorageHandle, bool]:
        """Obtains the GCS bucket.
        If the bucket exists, this method will connect to the bucket.

        If the bucket does not exist, there are three cases:
          1) Raise an error if the bucket source starts with gs://
          2) Return None if bucket has been externally deleted and
             sync_on_reconstruction is False
          3) Create and return a new bucket otherwise

        Raises:
            StorageSpecError: If externally created bucket is attempted to be
                mounted without specifying storage source.
            StorageBucketCreateError: If creating the bucket fails
            StorageBucketGetError: If fetching a bucket fails
            StorageExternalDeletionError: If externally deleted storage is
                attempted to be fetched while reconstructing the storage for
                'sky storage delete' or 'sky start'
        """
        try:
            bucket = self.client.get_bucket(self.name)
            self._validate_existing_bucket()
            return bucket, False
        except gcp.not_found_exception() as e:
            if isinstance(self.source, str) and self.source.startswith('gs://'):
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageBucketGetError(
                        'Attempted to use a non-existent bucket as a source: '
                        f'{self.source}') from e
            else:
                # If bucket cannot be found (i.e., does not exist), it is to be
                # created by Sky. However, creation is skipped if Store object
                # is being reconstructed for deletion or re-mount with
                # sky start, and error is raised instead.
                if self.sync_on_reconstruction:
                    bucket = self._create_gcs_bucket(self.name, self.region)
                    return bucket, True
                else:
                    # This is raised when Storage object is reconstructed for
                    # sky storage delete or to re-mount Storages with sky start
                    # but the storage is already removed externally.
                    raise exceptions.StorageExternalDeletionError(
                        'Attempted to fetch a non-existent bucket: '
                        f'{self.name}') from e
        except gcp.forbidden_exception():
            # Try public bucket to see if bucket exists
            logger.info(
                'External Bucket detected; Connecting to external bucket...')
            try:
                a_client = gcp.anonymous_storage_client()
                bucket = a_client.bucket(self.name)
                # Check if bucket can be listed/read from
                next(bucket.list_blobs())
                return bucket, False
            except (gcp.not_found_exception(), ValueError) as e:
                command = f'gsutil ls gs://{self.name}'
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageBucketGetError(
                        _BUCKET_FAIL_TO_CONNECT_MESSAGE.format(name=self.name) +
                        f' To debug, consider running `{command}`.') from e

    def mount_command(self, mount_path: str, read_only: bool = False) -> str:
        """Returns the command to mount the bucket to the mount_path.

        Uses gcsfuse to mount the bucket.

        Args:
          mount_path: str; Path to mount the bucket to.
          read_only: bool; Whether to mount as read-only.
        """
        install_cmd = mounting_utils.get_gcs_mount_install_cmd()
        mount_cmd = mounting_utils.get_gcs_mount_cmd(self.bucket.name,
                                                     mount_path,
                                                     self._bucket_sub_path,
                                                     read_only=read_only)
        version_check_cmd = (
            f'gcsfuse --version | grep -q {mounting_utils.GCSFUSE_VERSION}')
        return mounting_utils.get_mounting_command(mount_path, install_cmd,
                                                   mount_cmd, version_check_cmd)

    def mount_cached_command(self,
                             mount_path: str,
                             config: Optional[MountCachedConfig] = None) -> str:
        install_cmd = mounting_utils.get_rclone_install_cmd()
        rclone_profile_name = (
            data_utils.Rclone.RcloneStores.GCS.get_profile_name(self.name))
        rclone_config = data_utils.Rclone.RcloneStores.GCS.get_config(
            rclone_profile_name=rclone_profile_name)
        mount_cached_cmd = mounting_utils.get_mount_cached_cmd(
            rclone_config, rclone_profile_name, self.bucket.name, mount_path,
            config)
        return mounting_utils.get_mounting_command(mount_path, install_cmd,
                                                   mount_cached_cmd)

    def _download_file(self, remote_path: str, local_path: str) -> None:
        """Downloads file from remote to local on GS bucket

        Args:
          remote_path: str; Remote path on GS bucket
          local_path: str; Local path on user's device
        """
        blob = self.bucket.blob(remote_path)
        blob.download_to_filename(local_path, timeout=None)

    def _create_gcs_bucket(self,
                           bucket_name: str,
                           region='us-central1') -> StorageHandle:
        """Creates GCS bucket with specific name in specific region

        Args:
          bucket_name: str; Name of bucket
          region: str; Region name, e.g. us-central1, us-west1
        """
        try:
            bucket = self.client.bucket(bucket_name)
            bucket.storage_class = 'STANDARD'
            new_bucket = self.client.create_bucket(bucket, location=region)
        except Exception as e:  # pylint: disable=broad-except
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageBucketCreateError(
                    f'Attempted to create GCS bucket {self.name} but failed.'
                ) from e
        logger.info(
            f'  {colorama.Style.DIM}Created GCS bucket {new_bucket.name!r} in '
            f'{new_bucket.location} with storage class '
            f'{new_bucket.storage_class}{colorama.Style.RESET_ALL}')
        return new_bucket

    def _delete_gcs_bucket(
        self,
        bucket_name: str,
        # pylint: disable=invalid-name
        _bucket_sub_path: Optional[str] = None
    ) -> bool:
        """Deletes objects in GCS bucket

        Args:
          bucket_name: str; Name of bucket
          _bucket_sub_path: str; Sub path in the bucket, if provided only
            objects in the sub path will be deleted, else the whole bucket will
            be deleted

        Returns:
         bool; True if bucket was deleted, False if it was deleted externally.

        Raises:
            StorageBucketDeleteError: If deleting the bucket fails.
            PermissionError: If the bucket is external and the user is not
                allowed to delete it.
        """
        if _bucket_sub_path is not None:
            command_suffix = f'/{_bucket_sub_path}'
            hint_text = 'objects in '
        else:
            command_suffix = ''
            hint_text = ''
        with rich_utils.safe_status(
                ux_utils.spinner_message(
                    f'Deleting {hint_text}GCS bucket '
                    f'[green]{bucket_name}{command_suffix}[/]')):
            try:
                self.client.get_bucket(bucket_name)
            except gcp.forbidden_exception() as e:
                # Try public bucket to see if bucket exists
                with ux_utils.print_exception_no_traceback():
                    raise PermissionError(
                        'External Bucket detected. User not allowed to delete '
                        'external bucket.') from e
            except gcp.not_found_exception():
                # If bucket does not exist, it may have been deleted externally.
                # Do a no-op in that case.
                logger.debug(
                    _BUCKET_EXTERNALLY_DELETED_DEBUG_MESSAGE.format(
                        bucket_name=bucket_name))
                return False
            try:
                gsutil_alias, alias_gen = data_utils.get_gsutil_command()
                remove_url = shlex.quote(f'gs://{bucket_name}{command_suffix}')
                remove_obj_command = (f'{alias_gen};{gsutil_alias} '
                                      f'rm -r {remove_url}')
                subprocess.check_output(remove_obj_command,
                                        stderr=subprocess.STDOUT,
                                        shell=True,
                                        executable='/bin/bash')
                return True
            except subprocess.CalledProcessError as e:
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageBucketDeleteError(
                        f'Failed to delete {hint_text}GCS bucket '
                        f'{bucket_name}{command_suffix}.'
                        f'Detailed error: {e.output}')


class AzureBlobStore(AbstractStore):
    """Represents the backend for Azure Blob Storage Container."""

    _ACCESS_DENIED_MESSAGE = 'Access Denied'
    DEFAULT_RESOURCE_GROUP_NAME = 'sky{user_hash}'
    # Unlike resource group names, which only need to be unique within the
    # subscription, storage account names must be globally unique across all of
    # Azure users. Hence, the storage account name includes the subscription
    # hash as well to ensure its uniqueness.
    DEFAULT_STORAGE_ACCOUNT_NAME = (
        'sky{region_hash}{user_hash}{subscription_hash}')
    _SUBSCRIPTION_HASH_LENGTH = 4
    _REGION_HASH_LENGTH = 4

    class AzureBlobStoreMetadata(AbstractStore.StoreMetadata):
        """A pickle-able representation of Azure Blob Store.

        Allows store objects to be written to and reconstructed from
        global_user_state.
        """

        def __init__(self,
                     *,
                     name: str,
                     storage_account_name: str,
                     source: Optional[SourceType],
                     region: Optional[str] = None,
                     is_sky_managed: Optional[bool] = None):
            self.storage_account_name = storage_account_name
            super().__init__(name=name,
                             source=source,
                             region=region,
                             is_sky_managed=is_sky_managed)

        def __repr__(self):
            return (f'AzureBlobStoreMetadata('
                    f'\n\tname={self.name},'
                    f'\n\tstorage_account_name={self.storage_account_name},'
                    f'\n\tsource={self.source},'
                    f'\n\tregion={self.region},'
                    f'\n\tis_sky_managed={self.is_sky_managed})')

    def __init__(self,
                 name: str,
                 source: str,
                 storage_account_name: str = '',
                 region: Optional[str] = 'eastus',
                 is_sky_managed: Optional[bool] = None,
                 sync_on_reconstruction: bool = True,
                 _bucket_sub_path: Optional[str] = None):
        self.storage_client: 'storage.Client'
        self.resource_client: 'storage.Client'
        self.container_name: str
        # storage_account_name is not None when initializing only
        # when it is being reconstructed from the handle(metadata).
        self.storage_account_name = storage_account_name
        self.storage_account_key: Optional[str] = None
        self.resource_group_name: Optional[str] = None
        if region is None:
            region = 'eastus'
        super().__init__(name, source, region, is_sky_managed,
                         sync_on_reconstruction, _bucket_sub_path)

    @classmethod
    def from_metadata(cls, metadata: AbstractStore.StoreMetadata,
                      **override_args) -> 'AzureBlobStore':
        """Creates AzureBlobStore from a AzureBlobStoreMetadata object.

        Used when reconstructing Storage and Store objects from
        global_user_state.

        Args:
            metadata: Metadata object containing AzureBlobStore information.

        Returns:
            An instance of AzureBlobStore.
        """
        assert isinstance(metadata, AzureBlobStore.AzureBlobStoreMetadata)
        # TODO: this needs to be kept in sync with the abstract
        # AbstractStore.from_metadata.
        return cls(
            name=override_args.get('name', metadata.name),
            storage_account_name=override_args.get(
                'storage_account', metadata.storage_account_name),
            # TODO(cooperc): fix the types for mypy 1.16
            # Azure store expects a string path; metadata.source may be a Path
            # or List[Path].
            source=override_args.get('source',
                                     metadata.source),  # type: ignore[arg-type]
            region=override_args.get('region', metadata.region),
            is_sky_managed=override_args.get('is_sky_managed',
                                             metadata.is_sky_managed),
            sync_on_reconstruction=override_args.get('sync_on_reconstruction',
                                                     True),
            # Backward compatibility
            # TODO: remove the hasattr check after v0.11.0
            _bucket_sub_path=override_args.get(
                '_bucket_sub_path',
                metadata._bucket_sub_path  # pylint: disable=protected-access
            ) if hasattr(metadata, '_bucket_sub_path') else None)

    def get_metadata(self) -> AzureBlobStoreMetadata:
        return self.AzureBlobStoreMetadata(
            name=self.name,
            storage_account_name=self.storage_account_name,
            source=self.source,
            region=self.region,
            is_sky_managed=self.is_sky_managed)

    def _validate(self):
        if self.source is not None and isinstance(self.source, str):
            if self.source.startswith('s3://'):
                assert self.name == data_utils.split_s3_path(self.source)[0], (
                    'S3 Bucket is specified as path, the name should be the'
                    ' same as S3 bucket.')
                assert data_utils.verify_s3_bucket(self.name), (
                    f'Source specified as {self.source}, a S3 bucket. ',
                    'S3 Bucket should exist.')
            elif self.source.startswith('gs://'):
                assert self.name == data_utils.split_gcs_path(self.source)[0], (
                    'GCS Bucket is specified as path, the name should be '
                    'the same as GCS bucket.')
                assert data_utils.verify_gcs_bucket(self.name), (
                    f'Source specified as {self.source}, a GCS bucket. ',
                    'GCS Bucket should exist.')
            elif data_utils.is_az_container_endpoint(self.source):
                _, container_name, _ = data_utils.split_az_path(self.source)
                assert self.name == container_name, (
                    'Azure bucket is specified as path, the name should be '
                    'the same as Azure bucket.')
            elif self.source.startswith('r2://'):
                assert self.name == data_utils.split_r2_path(self.source)[0], (
                    'R2 Bucket is specified as path, the name should be '
                    'the same as R2 bucket.')
                assert data_utils.verify_r2_bucket(self.name), (
                    f'Source specified as {self.source}, a R2 bucket. ',
                    'R2 Bucket should exist.')
            elif self.source.startswith('nebius://'):
                assert self.name == data_utils.split_nebius_path(
                    self.source)[0], (
                        'Nebius Object Storage is specified as path, the name '
                        'should be the same as Nebius Object Storage bucket.')
                assert data_utils.verify_nebius_bucket(self.name), (
                    f'Source specified as {self.source}, a Nebius Object '
                    f'Storage bucket. Nebius Object Storage Bucket should '
                    f'exist.')
            elif self.source.startswith('cos://'):
                assert self.name == data_utils.split_cos_path(self.source)[0], (
                    'COS Bucket is specified as path, the name should be '
                    'the same as COS bucket.')
                assert data_utils.verify_ibm_cos_bucket(self.name), (
                    f'Source specified as {self.source}, a COS bucket. ',
                    'COS Bucket should exist.')
            elif self.source.startswith('oci://'):
                raise NotImplementedError(
                    'Moving data from OCI to AZureBlob is not supported.')
            elif self.source.startswith('cw://'):
                raise NotImplementedError(
                    'Moving data from CoreWeave Object Storage to AzureBlob is'
                    ' currently not supported.')
        # Validate name
        self.name = self.validate_name(self.name)

        # Check if the storage is enabled
        if not _is_storage_cloud_enabled(str(clouds.Azure())):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.ResourcesUnavailableError(
                    'Storage "store: azure" specified, but '
                    'Azure access is disabled. To fix, enable '
                    'Azure by running `sky check`. More info: '
                    'https://docs.skypilot.co/en/latest/getting-started/installation.html.'  # pylint: disable=line-too-long
                )

    @classmethod
    def validate_name(cls, name: str) -> str:
        """Validates the name of the AZ Container.

        Source for rules: https://learn.microsoft.com/en-us/rest/api/storageservices/Naming-and-Referencing-Containers--Blobs--and-Metadata#container-names # pylint: disable=line-too-long

        Args:
            name: Name of the container

        Returns:
            Name of the container

        Raises:
            StorageNameError: if the given container name does not follow the
                naming convention
        """

        def _raise_no_traceback_name_error(err_str):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageNameError(err_str)

        if name is not None and isinstance(name, str):
            if not 3 <= len(name) <= 63:
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} must be between 3 (min) '
                    'and 63 (max) characters long.')

            # Check for valid characters and start/end with a letter or number
            pattern = r'^[a-z0-9][-a-z0-9]*[a-z0-9]$'
            if not re.match(pattern, name):
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} can consist only of '
                    'lowercase letters, numbers, and hyphens (-). '
                    'It must begin and end with a letter or number.')

            # Check for two adjacent hyphens
            if '--' in name:
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} must not contain '
                    'two adjacent hyphens.')

        else:
            _raise_no_traceback_name_error('Store name must be specified.')
        return name

    def initialize(self):
        """Initializes the AZ Container object on the cloud.

        Initialization involves fetching container if exists, or creating it if
        it does not. Also, it checks for the existence of the storage account
        if provided by the user and the resource group is inferred from it.
        If not provided, both are created with a default naming conventions.

        Raises:
            StorageBucketCreateError: If container creation fails or storage
                account attempted to be created already exists.
            StorageBucketGetError: If fetching existing container fails.
            StorageInitError: If general initialization fails.
            NonExistentStorageAccountError: When storage account provided
                either through config.yaml or local db does not exist under
                user's subscription ID.
        """
        self.storage_client = data_utils.create_az_client('storage')
        self.resource_client = data_utils.create_az_client('resource')
        self._update_storage_account_name_and_resource()

        self.container_name, is_new_bucket = self._get_bucket()
        if self.is_sky_managed is None:
            # If is_sky_managed is not specified, then this is a new storage
            # object (i.e., did not exist in global_user_state) and we should
            # set the is_sky_managed property.
            # If is_sky_managed is specified, then we take no action.
            self.is_sky_managed = is_new_bucket

    def _update_storage_account_name_and_resource(self):
        self.storage_account_name, self.resource_group_name = (
            self._get_storage_account_and_resource_group())

        # resource_group_name is set to None when using non-sky-managed
        # public container or private container without authorization.
        if self.resource_group_name is not None:
            self.storage_account_key = data_utils.get_az_storage_account_key(
                self.storage_account_name, self.resource_group_name,
                self.storage_client, self.resource_client)

    def update_storage_attributes(self, **kwargs: Dict[str, Any]):
        assert 'storage_account_name' in kwargs, (
            'only storage_account_name supported')
        assert isinstance(kwargs['storage_account_name'],
                          str), ('storage_account_name must be a string')
        self.storage_account_name = kwargs['storage_account_name']
        self._update_storage_account_name_and_resource()

    @staticmethod
    def get_default_storage_account_name(region: Optional[str]) -> str:
        """Generates a unique default storage account name.

        The subscription ID is included to avoid conflicts when user switches
        subscriptions. The length of region_hash, user_hash, and
        subscription_hash are adjusted to ensure the storage account name
        adheres to the 24-character limit, as some region names can be very
        long. Using a 4-character hash for the region helps keep the name
        concise and prevents potential conflicts.
        Reference: https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/resource-name-rules#microsoftstorage # pylint: disable=line-too-long

        Args:
            region: Name of the region to create the storage account/container.

        Returns:
            Name of the default storage account.
        """
        assert region is not None
        subscription_id = azure.get_subscription_id()
        subscription_hash_obj = hashlib.md5(subscription_id.encode('utf-8'),
                                            usedforsecurity=False)
        subscription_hash = subscription_hash_obj.hexdigest(
        )[:AzureBlobStore._SUBSCRIPTION_HASH_LENGTH]
        region_hash_obj = hashlib.md5(region.encode('utf-8'),
                                      usedforsecurity=False)
        region_hash = region_hash_obj.hexdigest()[:AzureBlobStore.
                                                  _REGION_HASH_LENGTH]

        storage_account_name = (
            AzureBlobStore.DEFAULT_STORAGE_ACCOUNT_NAME.format(
                region_hash=region_hash,
                user_hash=common_utils.get_user_hash(),
                subscription_hash=subscription_hash))

        return storage_account_name

    def _get_storage_account_and_resource_group(
            self) -> Tuple[str, Optional[str]]:
        """Get storage account and resource group to be used for AzureBlobStore

        Storage account name and resource group name of the container to be
        used for AzureBlobStore object is obtained from this function. These
        are determined by either through the metadata, source, config.yaml, or
        default name:

        1) If self.storage_account_name already has a set value, this means we
        are reconstructing the storage object using metadata from the local
        state.db to reuse sky managed storage.

        2) Users provide externally created non-sky managed storage endpoint
        as a source from task yaml. Then, storage account is read from it and
        the resource group is inferred from it.

        3) Users provide the storage account, which they want to create the
        sky managed storage, through config.yaml. Then, resource group is
        inferred from it.

        4) If none of the above are true, default naming conventions are used
        to create the resource group and storage account for the users.

        Returns:
            str: The storage account name.
            Optional[str]: The resource group name, or None if not found.

        Raises:
            StorageBucketCreateError: If storage account attempted to be
                created already exists.
            NonExistentStorageAccountError: When storage account provided
                either through config.yaml or local db does not exist under
                user's subscription ID.
        """
        # self.storage_account_name already has a value only when it is being
        # reconstructed with metadata from local db.
        if self.storage_account_name:
            resource_group_name = azure.get_az_resource_group(
                self.storage_account_name)
            if resource_group_name is None:
                # If the storage account does not exist, the containers under
                # the account does not exist as well.
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.NonExistentStorageAccountError(
                        f'The storage account {self.storage_account_name!r} '
                        'read from local db does not exist under your '
                        'subscription ID. The account may have been externally'
                        ' deleted.')
            storage_account_name = self.storage_account_name
        # Using externally created container
        elif (isinstance(self.source, str) and
              data_utils.is_az_container_endpoint(self.source)):
            storage_account_name, container_name, _ = data_utils.split_az_path(
                self.source)
            assert self.name == container_name
            resource_group_name = azure.get_az_resource_group(
                storage_account_name)
        # Creates new resource group and storage account or use the
        # storage_account provided by the user through config.yaml
        else:
            config_storage_account = (
                skypilot_config.get_effective_region_config(
                    cloud='azure',
                    region=None,
                    keys=('storage_account',),
                    default_value=None))
            if config_storage_account is not None:
                # using user provided storage account from config.yaml
                storage_account_name = config_storage_account
                resource_group_name = azure.get_az_resource_group(
                    storage_account_name)
                # when the provided storage account does not exist under user's
                # subscription id.
                if resource_group_name is None:
                    with ux_utils.print_exception_no_traceback():
                        raise exceptions.NonExistentStorageAccountError(
                            'The storage account '
                            f'{storage_account_name!r} specified in '
                            'config.yaml does not exist under the user\'s '
                            'subscription ID. Provide a storage account '
                            'through config.yaml only when creating a '
                            'container under an already existing storage '
                            'account within your subscription ID.')
            else:
                # If storage account name is not provided from config, then
                # use default resource group and storage account names.
                storage_account_name = self.get_default_storage_account_name(
                    self.region)
                resource_group_name = (self.DEFAULT_RESOURCE_GROUP_NAME.format(
                    user_hash=common_utils.get_user_hash()))
                try:
                    # obtains detailed information about resource group under
                    # the user's subscription. Used to check if the name
                    # already exists
                    self.resource_client.resource_groups.get(
                        resource_group_name)
                except azure.exceptions().ResourceNotFoundError:
                    with rich_utils.safe_status(
                            ux_utils.spinner_message(
                                f'Setting up resource group: '
                                f'{resource_group_name}')):
                        self.resource_client.resource_groups.create_or_update(
                            resource_group_name, {'location': self.region})
                    logger.info('  Created Azure resource group '
                                f'{resource_group_name!r}.')
                # check if the storage account name already exists under the
                # given resource group name.
                try:
                    self.storage_client.storage_accounts.get_properties(
                        resource_group_name, storage_account_name)
                except azure.exceptions().ResourceNotFoundError:
                    with rich_utils.safe_status(
                            ux_utils.spinner_message(
                                f'Setting up storage account: '
                                f'{storage_account_name}')):
                        self._create_storage_account(resource_group_name,
                                                     storage_account_name)
                        # wait until new resource creation propagates to Azure.
                        time.sleep(1)
                    logger.info('  Created Azure storage account '
                                f'{storage_account_name!r}.')

        return storage_account_name, resource_group_name

    def _create_storage_account(self, resource_group_name: str,
                                storage_account_name: str) -> None:
        """Creates new storage account and assign Storage Blob Data Owner role.

        Args:
            resource_group_name: Name of the resource group which the storage
                account will be created under.
            storage_account_name: Name of the storage account to be created.

        Raises:
            StorageBucketCreateError: If storage account attempted to be
                created already exists or fails to assign role to the create
                storage account.
        """
        try:
            creation_response = (
                self.storage_client.storage_accounts.begin_create(
                    resource_group_name, storage_account_name, {
                        'sku': {
                            'name': 'Standard_GRS'
                        },
                        'kind': 'StorageV2',
                        'location': self.region,
                        'encryption': {
                            'services': {
                                'blob': {
                                    'key_type': 'Account',
                                    'enabled': True
                                }
                            },
                            'key_source': 'Microsoft.Storage'
                        },
                    }).result())
        except azure.exceptions().ResourceExistsError as error:
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageBucketCreateError(
                    'Failed to create storage account '
                    f'{storage_account_name!r}. You may be '
                    'attempting to create a storage account '
                    'already being in use. Details: '
                    f'{common_utils.format_exception(error, use_bracket=True)}')

        # It may take some time for the created storage account to propagate
        # to Azure, we reattempt to assign the role for several times until
        # storage account creation fully propagates.
        role_assignment_start = time.time()
        retry = 0

        while (time.time() - role_assignment_start <
               constants.WAIT_FOR_STORAGE_ACCOUNT_CREATION):
            try:
                azure.assign_storage_account_iam_role(
                    storage_account_name=storage_account_name,
                    storage_account_id=creation_response.id)
                return
            except AttributeError as e:
                if 'signed_session' in str(e):
                    if retry % 5 == 0:
                        logger.info(
                            'Retrying role assignment due to propagation '
                            'delay of the newly created storage account. '
                            f'Retry count: {retry}.')
                    time.sleep(1)
                    retry += 1
                    continue
                with ux_utils.print_exception_no_traceback():
                    role_assignment_failure_error_msg = (
                        constants.ROLE_ASSIGNMENT_FAILURE_ERROR_MSG.format(
                            storage_account_name=storage_account_name))
                    raise exceptions.StorageBucketCreateError(
                        f'{role_assignment_failure_error_msg}'
                        'Details: '
                        f'{common_utils.format_exception(e, use_bracket=True)}')

    def upload(self):
        """Uploads source to store bucket.

        Upload must be called by the Storage handler - it is not called on
        Store initialization.

        Raises:
            StorageUploadError: if upload fails.
        """
        try:
            if isinstance(self.source, list):
                self.batch_az_blob_sync(self.source, create_dirs=True)
            elif self.source is not None:
                error_message = (
                    'Moving data directly from {cloud} to Azure is currently '
                    'not supported. Please specify a local source for the '
                    'storage object.')
                if data_utils.is_az_container_endpoint(self.source):
                    pass
                elif self.source.startswith('s3://'):
                    raise NotImplementedError(error_message.format('S3'))
                elif self.source.startswith('gs://'):
                    raise NotImplementedError(error_message.format('GCS'))
                elif self.source.startswith('r2://'):
                    raise NotImplementedError(error_message.format('R2'))
                elif self.source.startswith('cos://'):
                    raise NotImplementedError(error_message.format('IBM COS'))
                elif self.source.startswith('oci://'):
                    raise NotImplementedError(error_message.format('OCI'))
                elif self.source.startswith('nebius://'):
                    raise NotImplementedError(error_message.format('NEBIUS'))
                elif self.source.startswith('cw://'):
                    raise NotImplementedError(error_message.format('CoreWeave'))
                else:
                    self.batch_az_blob_sync([self.source])
        except exceptions.StorageUploadError:
            raise
        except Exception as e:
            raise exceptions.StorageUploadError(
                f'Upload failed for store {self.name}') from e

    def delete(self) -> None:
        """Deletes the storage."""
        if self._bucket_sub_path is not None and not self.is_sky_managed:
            return self._delete_sub_path()

        deleted_by_skypilot = self._delete_az_bucket(self.name)
        if deleted_by_skypilot:
            msg_str = (f'Deleted AZ Container {self.name!r} under storage '
                       f'account {self.storage_account_name!r}.')
        else:
            msg_str = (f'AZ Container {self.name} may have '
                       'been deleted externally. Removing from local state.')
        logger.info(f'{colorama.Fore.GREEN}{msg_str}'
                    f'{colorama.Style.RESET_ALL}')

    def _delete_sub_path(self) -> None:
        assert self._bucket_sub_path is not None, 'bucket_sub_path is not set'
        try:
            container_url = data_utils.AZURE_CONTAINER_URL.format(
                storage_account_name=self.storage_account_name,
                container_name=self.name)
            container_client = data_utils.create_az_client(
                client_type='container',
                container_url=container_url,
                storage_account_name=self.storage_account_name,
                resource_group_name=self.resource_group_name)
            # List and delete blobs in the specified directory
            blobs = container_client.list_blobs(
                name_starts_with=self._bucket_sub_path + '/')
            for blob in blobs:
                container_client.delete_blob(blob.name)
            logger.info(
                f'Deleted objects from sub path {self._bucket_sub_path} '
                f'in container {self.name}.')
        except Exception as e:  # pylint: disable=broad-except
            logger.error(
                f'Failed to delete objects from sub path '
                f'{self._bucket_sub_path} in container {self.name}. '
                f'Details: {common_utils.format_exception(e, use_bracket=True)}'
            )

    def get_handle(self) -> StorageHandle:
        """Returns the Storage Handle object."""
        return self.storage_client.blob_containers.get(
            self.resource_group_name, self.storage_account_name, self.name)

    def batch_az_blob_sync(self,
                           source_path_list: List[Path],
                           create_dirs: bool = False) -> None:
        """Invokes az storage blob sync to batch upload a list of local paths.

        Args:
            source_path_list: List of paths to local files or directories
            create_dirs: If the local_path is a directory and this is set to
                False, the contents of the directory are directly uploaded to
                root of the bucket. If the local_path is a directory and this is
                set to True, the directory is created in the bucket root and
                contents are uploaded to it.
        """
        container_path = (f'{self.container_name}/{self._bucket_sub_path}'
                          if self._bucket_sub_path else self.container_name)

        def get_file_sync_command(base_dir_path, file_names) -> str:
            # file_names are client-controlled, so the ';'-joined pattern is
            # built first and then quoted as a single shell argument. 'az
            # storage blob sync' still receives the literal pattern (including
            # any spaces) via '--include-pattern'.
            includes_list = ';'.join(file_names)
            includes = f'--include-pattern {shlex.quote(includes_list)}'
            base_dir_path = shlex.quote(base_dir_path)
            sync_command = (f'az storage blob sync '
                            f'--account-name {self.storage_account_name} '
                            f'--account-key {self.storage_account_key} '
                            f'{includes} '
                            '--delete-destination false '
                            f'--source {base_dir_path} '
                            f'--container {shlex.quote(container_path)}')
            return sync_command

        def get_dir_sync_command(src_dir_path, dest_dir_name) -> str:
            # we exclude .git directory from the sync
            excluded_list = storage_utils.get_excluded_files(src_dir_path)
            excluded_list.append('.git/')
            # excluded_list is derived from client-controlled file names, so the
            # ';'-joined pattern is built first and then quoted as a single
            # shell argument.
            excludes_list = ';'.join(
                [file_name.rstrip('*') for file_name in excluded_list])
            excludes = f'--exclude-path {shlex.quote(excludes_list)}'
            src_dir_path = shlex.quote(src_dir_path)
            if dest_dir_name:
                dest_dir_name = f'/{dest_dir_name}'
            else:
                dest_dir_name = ''
            dest_container = shlex.quote(f'{container_path}{dest_dir_name}')
            sync_command = (f'az storage blob sync '
                            f'--account-name {self.storage_account_name} '
                            f'--account-key {self.storage_account_key} '
                            f'{excludes} '
                            '--delete-destination false '
                            f'--source {src_dir_path} '
                            f'--container {dest_container}')
            return sync_command

        # Generate message for upload
        assert source_path_list
        if len(source_path_list) > 1:
            source_message = f'{len(source_path_list)} paths'
        else:
            source_message = source_path_list[0]
        container_endpoint = data_utils.AZURE_CONTAINER_URL.format(
            storage_account_name=self.storage_account_name,
            container_name=container_path)
        log_path = sky_logging.generate_tmp_logging_file_path(
            _STORAGE_LOG_FILE_NAME)
        sync_path = f'{source_message} -> {container_endpoint}/'
        with rich_utils.safe_status(
                ux_utils.spinner_message(f'Syncing {sync_path}',
                                         log_path=log_path)):
            data_utils.parallel_upload(
                source_path_list,
                get_file_sync_command,
                get_dir_sync_command,
                log_path,
                self.name,
                self._ACCESS_DENIED_MESSAGE,
                create_dirs=create_dirs,
                max_concurrent_uploads=_MAX_CONCURRENT_UPLOADS)
        logger.info(
            ux_utils.finishing_message(f'Storage synced: {sync_path}',
                                       log_path))

    def _get_bucket(self) -> Tuple[str, bool]:
        """Obtains the AZ Container.

        Buckets for Azure Blob Storage are referred as Containers.
        If the container exists, this method will return the container.
        If the container does not exist, there are three cases:
          1) Raise an error if the container source starts with https://
          2) Return None if container has been externally deleted and
             sync_on_reconstruction is False
          3) Create and return a new container otherwise

        Returns:
            str: name of the bucket(container)
            bool: represents either or not the bucket is managed by skypilot

        Raises:
            StorageBucketCreateError: If creating the container fails
            StorageBucketGetError: If fetching a container fails
            StorageExternalDeletionError: If externally deleted container is
                attempted to be fetched while reconstructing the Storage for
                'sky storage delete' or 'sky start'
        """
        try:
            container_url = data_utils.AZURE_CONTAINER_URL.format(
                storage_account_name=self.storage_account_name,
                container_name=self.name)
            try:
                container_client = data_utils.create_az_client(
                    client_type='container',
                    container_url=container_url,
                    storage_account_name=self.storage_account_name,
                    resource_group_name=self.resource_group_name)
            except azure.exceptions().ClientAuthenticationError as e:
                if 'ERROR: AADSTS50020' in str(e):
                    # Caught when failing to obtain container client due to
                    # lack of permission to passed given private container.
                    if self.resource_group_name is None:
                        with ux_utils.print_exception_no_traceback():
                            raise exceptions.StorageBucketGetError(
                                _BUCKET_FAIL_TO_CONNECT_MESSAGE.format(
                                    name=self.name))
                raise
            if container_client.exists():
                is_private = (True if
                              container_client.get_container_properties().get(
                                  'public_access', None) is None else False)
                # when user attempts to use private container without
                # access rights
                if self.resource_group_name is None and is_private:
                    with ux_utils.print_exception_no_traceback():
                        raise exceptions.StorageBucketGetError(
                            _BUCKET_FAIL_TO_CONNECT_MESSAGE.format(
                                name=self.name))
                self._validate_existing_bucket()
                return container_client.container_name, False
            # when the container name does not exist under the provided
            # storage account name and credentials, and user has the rights to
            # access the storage account.
            else:
                # when this if statement is not True, we let it to proceed
                # farther and create the container.
                if (isinstance(self.source, str) and
                        self.source.startswith('https://')):
                    with ux_utils.print_exception_no_traceback():
                        raise exceptions.StorageBucketGetError(
                            'Attempted to use a non-existent container as a '
                            f'source: {self.source}. Please check if the '
                            'container name is correct.')
        except azure.exceptions().ServiceRequestError as e:
            # raised when storage account name to be used does not exist.
            error_message = e.message
            if 'Name or service not known' in error_message:
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageBucketGetError(
                        'Attempted to fetch the container from non-existent '
                        'storage account '
                        f'name: {self.storage_account_name}. Please check '
                        'if the name is correct.')
            else:
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageBucketGetError(
                        'Failed to fetch the container from storage account '
                        f'{self.storage_account_name!r}.'
                        'Details: '
                        f'{common_utils.format_exception(e, use_bracket=True)}')

        # If the container cannot be found in both private and public settings,
        # the container is to be created by Sky. However, creation is skipped
        # if Store object is being reconstructed for deletion or re-mount with
        # sky start, and error is raised instead.
        if self.sync_on_reconstruction:
            container = self._create_az_bucket(self.name)
            return container.name, True

        # Raised when Storage object is reconstructed for sky storage
        # delete or to re-mount Storages with sky start but the storage
        # is already removed externally.
        with ux_utils.print_exception_no_traceback():
            raise exceptions.StorageExternalDeletionError(
                f'Attempted to fetch a non-existent container: {self.name}')

    def mount_command(self, mount_path: str, read_only: bool = False) -> str:
        """Returns the command to mount the container to the mount_path.

        Uses blobfuse2 to mount the container.

        Args:
            mount_path: Path to mount the container to
            read_only: Whether to mount as read-only

        Returns:
            str: a heredoc used to setup the AZ Container mount
        """
        install_cmd = mounting_utils.get_az_mount_install_cmd()
        mount_cmd = mounting_utils.get_az_mount_cmd(self.container_name,
                                                    self.storage_account_name,
                                                    mount_path,
                                                    self.storage_account_key,
                                                    self._bucket_sub_path,
                                                    read_only=read_only)
        return mounting_utils.get_mounting_command(mount_path, install_cmd,
                                                   mount_cmd)

    def mount_cached_command(self,
                             mount_path: str,
                             config: Optional[MountCachedConfig] = None) -> str:
        install_cmd = mounting_utils.get_rclone_install_cmd()
        rclone_profile_name = (
            data_utils.Rclone.RcloneStores.AZURE.get_profile_name(self.name))
        rclone_config = data_utils.Rclone.RcloneStores.AZURE.get_config(
            rclone_profile_name=rclone_profile_name,
            storage_account_name=self.storage_account_name,
            storage_account_key=self.storage_account_key)
        mount_cached_cmd = mounting_utils.get_mount_cached_cmd(
            rclone_config, rclone_profile_name, self.container_name, mount_path,
            config)
        return mounting_utils.get_mounting_command(mount_path, install_cmd,
                                                   mount_cached_cmd)

    def _create_az_bucket(self, container_name: str) -> StorageHandle:
        """Creates AZ Container.

        Args:
            container_name: Name of bucket(container)

        Returns:
            StorageHandle: Handle to interact with the container

        Raises:
            StorageBucketCreateError: If container creation fails.
        """
        try:
            # Container is created under the region which the storage account
            # belongs to.
            container = self.storage_client.blob_containers.create(
                self.resource_group_name,
                self.storage_account_name,
                container_name,
                blob_container={})
            logger.info(f'  {colorama.Style.DIM}Created AZ Container '
                        f'{container_name!r} in {self.region!r} under storage '
                        f'account {self.storage_account_name!r}.'
                        f'{colorama.Style.RESET_ALL}')
        except azure.exceptions().ResourceExistsError as e:
            if 'container is being deleted' in e.error.message:
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageBucketCreateError(
                        f'The container {self.name!r} is currently being '
                        'deleted. Please wait for the deletion to complete'
                        'before attempting to create a container with the '
                        'same name. This may take a few minutes.')
            else:
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageBucketCreateError(
                        f'Failed to create the container {self.name!r}. '
                        'Details: '
                        f'{common_utils.format_exception(e, use_bracket=True)}')
        return container

    def _delete_az_bucket(self, container_name: str) -> bool:
        """Deletes AZ Container, including all objects in Container.

        Args:
            container_name: Name of bucket(container).

        Returns:
            bool: True if container was deleted, False if it's deleted
                externally.

        Raises:
            StorageBucketDeleteError: If deletion fails for reasons other than
                the container not existing.
        """
        try:
            with rich_utils.safe_status(
                    ux_utils.spinner_message(
                        f'Deleting Azure container {container_name}')):
                # Check for the existence of the container before deletion.
                self.storage_client.blob_containers.get(
                    self.resource_group_name,
                    self.storage_account_name,
                    container_name,
                )
                self.storage_client.blob_containers.delete(
                    self.resource_group_name,
                    self.storage_account_name,
                    container_name,
                )
        except azure.exceptions().ResourceNotFoundError as e:
            if 'Code: ContainerNotFound' in str(e):
                logger.debug(
                    _BUCKET_EXTERNALLY_DELETED_DEBUG_MESSAGE.format(
                        bucket_name=container_name))
                return False
            else:
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageBucketDeleteError(
                        f'Failed to delete Azure container {container_name}. '
                        f'Detailed error: {e}')
        return True


class IBMCosStore(AbstractStore):
    """IBMCosStore inherits from Storage Object and represents the backend
    for COS buckets.
    """
    _ACCESS_DENIED_MESSAGE = 'Access Denied'

    def __init__(self,
                 name: str,
                 source: str,
                 region: Optional[str] = 'us-east',
                 is_sky_managed: Optional[bool] = None,
                 sync_on_reconstruction: bool = True,
                 _bucket_sub_path: Optional[str] = None):
        self.client: 'storage.Client'
        self.bucket: 'StorageHandle'
        self.rclone_profile_name = (
            data_utils.Rclone.RcloneStores.IBM.get_profile_name(self.name))
        super().__init__(name, source, region, is_sky_managed,
                         sync_on_reconstruction, _bucket_sub_path)

    def _validate(self):
        if self.source is not None and isinstance(self.source, str):
            if self.source.startswith('s3://'):
                assert self.name == data_utils.split_s3_path(self.source)[0], (
                    'S3 Bucket is specified as path, the name should be the'
                    ' same as S3 bucket.')
                assert data_utils.verify_s3_bucket(self.name), (
                    f'Source specified as {self.source}, a S3 bucket. ',
                    'S3 Bucket should exist.')
            elif self.source.startswith('gs://'):
                assert self.name == data_utils.split_gcs_path(self.source)[0], (
                    'GCS Bucket is specified as path, the name should be '
                    'the same as GCS bucket.')
                assert data_utils.verify_gcs_bucket(self.name), (
                    f'Source specified as {self.source}, a GCS bucket. ',
                    'GCS Bucket should exist.')
            elif data_utils.is_az_container_endpoint(self.source):
                storage_account_name, container_name, _ = (
                    data_utils.split_az_path(self.source))
                assert self.name == container_name, (
                    'Azure bucket is specified as path, the name should be '
                    'the same as Azure bucket.')
                assert data_utils.verify_az_bucket(
                    storage_account_name, self.name), (
                        f'Source specified as {self.source}, an Azure bucket. '
                        'Azure bucket should exist.')
            elif self.source.startswith('r2://'):
                assert self.name == data_utils.split_r2_path(self.source)[0], (
                    'R2 Bucket is specified as path, the name should be '
                    'the same as R2 bucket.')
                assert data_utils.verify_r2_bucket(self.name), (
                    f'Source specified as {self.source}, a R2 bucket. ',
                    'R2 Bucket should exist.')
            elif self.source.startswith('nebius://'):
                assert self.name == data_utils.split_nebius_path(
                    self.source)[0], (
                        'Nebius Object Storage is specified as path, the name '
                        'should be the same as Nebius Object Storage bucket.')
                assert data_utils.verify_nebius_bucket(self.name), (
                    f'Source specified as {self.source}, a Nebius Object '
                    f'Storage  bucket. Nebius Object Storage Bucket should '
                    f'exist.')
            elif self.source.startswith('cos://'):
                assert self.name == data_utils.split_cos_path(self.source)[0], (
                    'COS Bucket is specified as path, the name should be '
                    'the same as COS bucket.')
            elif self.source.startswith('cw://'):
                raise NotImplementedError(
                    'Moving data from CoreWeave Object Storage to COS is '
                    'currently not supported.')
        # Validate name
        self.name = IBMCosStore.validate_name(self.name)

    @classmethod
    def validate_name(cls, name: str) -> str:
        """Validates the name of a COS bucket.

        Rules source: https://ibm.github.io/ibm-cos-sdk-java/com/ibm/cloud/objectstorage/services/s3/model/Bucket.html  # pylint: disable=line-too-long
        """

        def _raise_no_traceback_name_error(err_str):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageNameError(err_str)

        if name is not None and isinstance(name, str):
            if not 3 <= len(name) <= 63:
                _raise_no_traceback_name_error(
                    f'Invalid store name: {name} must be between 3 (min) '
                    'and 63 (max) characters long.')

            # Check for valid characters and start/end with a letter or number
            pattern = r'^[a-z0-9][-a-z0-9.]*[a-z0-9]$'
            if not re.match(pattern, name):
                _raise_no_traceback_name_error(
                    f'Invalid store name: {name} can consist only of '
                    'lowercase letters, numbers, dots (.), and dashes (-). '
                    'It must begin and end with a letter or number.')

            # Check for two adjacent periods or dashes
            if any(substring in name for substring in ['..', '--']):
                _raise_no_traceback_name_error(
                    f'Invalid store name: {name} must not contain '
                    'two adjacent periods/dashes')

            # Check for IP address format
            ip_pattern = r'^(?:\d{1,3}\.){3}\d{1,3}$'
            if re.match(ip_pattern, name):
                _raise_no_traceback_name_error(
                    f'Invalid store name: {name} must not be formatted as '
                    'an IP address (for example, 192.168.5.4).')

            if any(substring in name for substring in ['.-', '-.']):
                _raise_no_traceback_name_error(
                    f'Invalid store name: {name} must '
                    'not allow substrings: ".-", "-." .')
        else:
            _raise_no_traceback_name_error('Store name must be specified.')
        return name

    def initialize(self):
        """Initializes the cos store object on the cloud.

        Initialization involves fetching bucket if exists, or creating it if
        it does not.

        Raises:
          StorageBucketCreateError: If bucket creation fails
          StorageBucketGetError: If fetching existing bucket fails
          StorageInitError: If general initialization fails.
        """
        if self.region is None:
            raise exceptions.StorageInitError(
                'Region must be specified for IBM COS store.')
        self.client = ibm.get_cos_client(self.region)
        self.s3_resource = ibm.get_cos_resource(self.region)
        self.bucket, is_new_bucket = self._get_bucket()
        if self.is_sky_managed is None:
            # If is_sky_managed is not specified, then this is a new storage
            # object (i.e., did not exist in global_user_state) and we should
            # set the is_sky_managed property.
            # If is_sky_managed is specified, then we take no action.
            self.is_sky_managed = is_new_bucket

    def upload(self):
        """Uploads files from local machine to bucket.

        Upload must be called by the Storage handler - it is not called on
        Store initialization.

        Raises:
            StorageUploadError: if upload fails.
        """
        try:
            if isinstance(self.source, list):
                self.batch_ibm_rsync(self.source, create_dirs=True)
            elif self.source is not None:
                if self.source.startswith('cos://'):
                    # cos bucket used as a dest, can't be used as source.
                    pass
                elif self.source.startswith('s3://'):
                    raise Exception('IBM COS currently not supporting'
                                    'data transfers between COS and S3')
                elif self.source.startswith('nebius://'):
                    raise Exception('IBM COS currently not supporting'
                                    'data transfers between COS and Nebius')
                elif self.source.startswith('gs://'):
                    raise Exception('IBM COS currently not supporting'
                                    'data transfers between COS and GS')
                elif self.source.startswith('r2://'):
                    raise Exception('IBM COS currently not supporting'
                                    'data transfers between COS and r2')
                elif self.source.startswith('cw://'):
                    raise Exception('IBM COS currently not supporting'
                                    'data transfers between COS and CoreWeave')
                else:
                    self.batch_ibm_rsync([self.source])

        except Exception as e:
            raise exceptions.StorageUploadError(
                f'Upload failed for store {self.name}') from e

    def delete(self) -> None:
        if self._bucket_sub_path is not None and not self.is_sky_managed:
            return self._delete_sub_path()

        self._delete_cos_bucket()
        logger.info(f'{colorama.Fore.GREEN}Deleted COS bucket {self.name}.'
                    f'{colorama.Style.RESET_ALL}')

    def _delete_sub_path(self) -> None:
        assert self._bucket_sub_path is not None, 'bucket_sub_path is not set'
        bucket = self.s3_resource.Bucket(self.name)
        try:
            self._delete_cos_bucket_objects(bucket, self._bucket_sub_path + '/')
        except ibm.ibm_botocore.exceptions.ClientError as e:
            if e.__class__.__name__ == 'NoSuchBucket':
                logger.debug('bucket already removed')

    def get_handle(self) -> StorageHandle:
        return self.s3_resource.Bucket(self.name)

    def batch_ibm_rsync(self,
                        source_path_list: List[Path],
                        create_dirs: bool = False) -> None:
        """Invokes rclone copy to batch upload a list of local paths to cos

        Since rclone does not support batch operations, we construct
        multiple commands to be run in parallel.

        Args:
            source_path_list: List of paths to local files or directories
            create_dirs: If the local_path is a directory and this is set to
                False, the contents of the directory are directly uploaded to
                root of the bucket. If the local_path is a directory and this is
                set to True, the directory is created in the bucket root and
                contents are uploaded to it.
        """
        sub_path = (f'/{self._bucket_sub_path}'
                    if self._bucket_sub_path else '')

        def get_dir_sync_command(src_dir_path, dest_dir_name) -> str:
            """returns an rclone command that copies a complete folder
              from 'src_dir_path' to bucket/'dest_dir_name'.

            `rclone copy` copies files from source path to target.
            files with identical names at won't be copied over, unless
            their modification date is more recent.
            works similarly to `aws sync` (without --delete).

            Args:
                src_dir_path (str): local source path from which to copy files.
                dest_dir_name (str): remote target path files are copied to.

            Returns:
                str: bash command using rclone to sync files. Executed remotely.
            """

            # .git directory is excluded from the sync
            # wrapping src_dir_path with "" to support path with spaces
            src_dir_path = shlex.quote(src_dir_path)
            dest_path = shlex.quote(f'{self.rclone_profile_name}:{self.name}'
                                    f'{sub_path}/{dest_dir_name}')
            sync_command = ('rclone copy --exclude ".git/*" '
                            f'{src_dir_path} {dest_path}')
            return sync_command

        def get_file_sync_command(base_dir_path, file_names) -> str:
            """returns an rclone command that copies files: 'file_names'
               from base directory: `base_dir_path` to bucket.

            `rclone copy` copies files from source path to target.
            files with identical names at won't be copied over, unless
            their modification date is more recent.
            works similarly to `aws sync` (without --delete).

            Args:
                base_dir_path (str): local path from which to copy files.
                file_names (List): specific file names to copy.

            Returns:
                str: bash command using rclone to sync files
            """

            # wrapping file_name with "" to support spaces
            includes = ' '.join([
                f'--include {shlex.quote(file_name)}'
                for file_name in file_names
            ])
            base_dir_path = shlex.quote(base_dir_path)
            dest_path = shlex.quote(
                f'{self.rclone_profile_name}:{self.name}{sub_path}')
            sync_command = ('rclone copy '
                            f'{includes} {base_dir_path} {dest_path}')
            return sync_command

        # Generate message for upload
        if len(source_path_list) > 1:
            source_message = f'{len(source_path_list)} paths'
        else:
            source_message = source_path_list[0]

        log_path = sky_logging.generate_tmp_logging_file_path(
            _STORAGE_LOG_FILE_NAME)
        sync_path = (
            f'{source_message} -> cos://{self.region}/{self.name}{sub_path}/')
        with rich_utils.safe_status(
                ux_utils.spinner_message(f'Syncing {sync_path}',
                                         log_path=log_path)):
            data_utils.parallel_upload(
                source_path_list,
                get_file_sync_command,
                get_dir_sync_command,
                log_path,
                self.name,
                self._ACCESS_DENIED_MESSAGE,
                create_dirs=create_dirs,
                max_concurrent_uploads=_MAX_CONCURRENT_UPLOADS)
        logger.info(
            ux_utils.finishing_message(f'Storage synced: {sync_path}',
                                       log_path))

    def _get_bucket(self) -> Tuple[StorageHandle, bool]:
        """returns IBM COS bucket object if exists, otherwise creates it.

        Returns:
          StorageHandle(str): bucket name
          bool: indicates whether a new bucket was created.

        Raises:
            StorageSpecError: If externally created bucket is attempted to be
                mounted without specifying storage source.
            StorageBucketCreateError: If bucket creation fails.
            StorageBucketGetError: If fetching a bucket fails
            StorageExternalDeletionError: If externally deleted storage is
                attempted to be fetched while reconstructing the storage for
                'sky storage delete' or 'sky start'
        """

        bucket_profile_name = (data_utils.Rclone.RcloneStores.IBM.value +
                               self.name)
        try:
            bucket_region = data_utils.get_ibm_cos_bucket_region(self.name)
        except exceptions.StorageBucketGetError as e:
            with ux_utils.print_exception_no_traceback():
                command = f'rclone lsd {bucket_profile_name}: '
                raise exceptions.StorageBucketGetError(
                    _BUCKET_FAIL_TO_CONNECT_MESSAGE.format(name=self.name) +
                    f' To debug, consider running `{command}`.') from e

        try:
            uri_region = data_utils.split_cos_path(
                self.source)[2]  # type: ignore
        except ValueError:
            # source isn't a cos uri
            uri_region = ''

        # bucket's region doesn't match specified region in URI
        if bucket_region and uri_region and uri_region != bucket_region\
              and self.sync_on_reconstruction:
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageBucketGetError(
                    f'Bucket {self.name} exists in '
                    f'region {bucket_region}, '
                    f'but URI specified region {uri_region}.')

        if not bucket_region and uri_region:
            # bucket doesn't exist but source is a bucket URI
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageBucketGetError(
                    'Attempted to use a non-existent bucket as a source: '
                    f'{self.name} by providing URI. Consider using '
                    '`rclone lsd <remote>` on relevant remotes returned '
                    'via `rclone listremotes` to debug.')

        data_utils.Rclone.store_rclone_config(
            self.name,
            data_utils.Rclone.RcloneStores.IBM,
            self.region,  # type: ignore
        )

        if not bucket_region and self.sync_on_reconstruction:
            # bucket doesn't exist
            return self._create_cos_bucket(self.name, self.region), True
        elif not bucket_region and not self.sync_on_reconstruction:
            # Raised when Storage object is reconstructed for sky storage
            # delete or to re-mount Storages with sky start but the storage
            # is already removed externally.
            raise exceptions.StorageExternalDeletionError(
                'Attempted to fetch a non-existent bucket: '
                f'{self.name}')
        else:
            # bucket exists
            bucket = self.s3_resource.Bucket(self.name)
            self._validate_existing_bucket()
            return bucket, False

    def _download_file(self, remote_path: str, local_path: str) -> None:
        """Downloads file from remote to local on s3 bucket
        using the boto3 API

        Args:
          remote_path: str; Remote path on S3 bucket
          local_path: str; Local path on user's device
        """
        self.client.download_file(self.name, local_path, remote_path)

    def mount_command(self, mount_path: str, read_only: bool = False) -> str:
        """Returns the command to mount the bucket to the mount_path.

        Uses rclone to mount the bucket.
        Source: https://github.com/rclone/rclone

        Args:
          mount_path: str; Path to mount the bucket to.
          read_only: bool; Whether to mount as read-only.
        """
        # install rclone if not installed.
        install_cmd = mounting_utils.get_rclone_install_cmd()
        rclone_config = data_utils.Rclone.RcloneStores.IBM.get_config(
            rclone_profile_name=self.rclone_profile_name,
            region=self.region)  # type: ignore
        mount_cmd = (
            mounting_utils.get_cos_mount_cmd(
                rclone_config,
                self.rclone_profile_name,
                self.bucket.name,
                mount_path,
                self._bucket_sub_path,  # type: ignore
                read_only=read_only,
            ))
        return mounting_utils.get_mounting_command(mount_path, install_cmd,
                                                   mount_cmd)

    def _create_cos_bucket(self,
                           bucket_name: str,
                           region='us-east') -> StorageHandle:
        """Creates IBM COS bucket with specific name in specific region

        Args:
          bucket_name: str; Name of bucket
          region: str; Region name, e.g. us-east, us-south
        Raises:
          StorageBucketCreateError: If bucket creation fails.
        """
        try:
            self.client.create_bucket(
                Bucket=bucket_name,
                CreateBucketConfiguration={
                    'LocationConstraint': f'{region}-smart'
                })
            logger.info(f'  {colorama.Style.DIM}Created IBM COS bucket '
                        f'{bucket_name!r} in {region} '
                        'with storage class smart tier'
                        f'{colorama.Style.RESET_ALL}')
            self.bucket = self.s3_resource.Bucket(bucket_name)

        except ibm.ibm_botocore.exceptions.ClientError as e:  # type: ignore[union-attr]  # pylint: disable=line-too-long
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageBucketCreateError(
                    f'Failed to create bucket: '
                    f'{bucket_name}') from e

        s3_bucket_exists_waiter = self.client.get_waiter('bucket_exists')
        s3_bucket_exists_waiter.wait(Bucket=bucket_name)

        return self.bucket

    def _delete_cos_bucket_objects(self,
                                   bucket: Any,
                                   prefix: Optional[str] = None) -> None:
        bucket_versioning = self.s3_resource.BucketVersioning(bucket.name)
        if bucket_versioning.status == 'Enabled':
            if prefix is not None:
                res = list(
                    bucket.object_versions.filter(Prefix=prefix).delete())
            else:
                res = list(bucket.object_versions.delete())
        else:
            if prefix is not None:
                res = list(bucket.objects.filter(Prefix=prefix).delete())
            else:
                res = list(bucket.objects.delete())
        logger.debug(f'Deleted bucket\'s content:\n{res}, prefix: {prefix}')

    def _delete_cos_bucket(self) -> None:
        bucket = self.s3_resource.Bucket(self.name)
        try:
            self._delete_cos_bucket_objects(bucket)
            bucket.delete()
            bucket.wait_until_not_exists()
        except ibm.ibm_botocore.exceptions.ClientError as e:
            if e.__class__.__name__ == 'NoSuchBucket':
                logger.debug('bucket already removed')
        data_utils.Rclone.delete_rclone_bucket_profile(
            self.name, data_utils.Rclone.RcloneStores.IBM)


class OciStore(AbstractStore):
    """OciStore inherits from Storage Object and represents the backend
    for OCI buckets.
    """

    _ACCESS_DENIED_MESSAGE = 'AccessDeniedException'

    def __init__(self,
                 name: str,
                 source: Optional[SourceType],
                 region: Optional[str] = None,
                 is_sky_managed: Optional[bool] = None,
                 sync_on_reconstruction: Optional[bool] = True,
                 _bucket_sub_path: Optional[str] = None):
        self.client: Any
        self.bucket: StorageHandle
        self.oci_config_file: str
        self.config_profile: str
        self.compartment: str
        self.namespace: str

        # Region is from the specified name in <bucket>@<region> format.
        # Another case is name can also be set by the source, for example:
        #   /datasets-storage:
        #       source: oci://RAGData@us-sanjose-1
        # The name in above mount will be set to RAGData@us-sanjose-1
        region_in_name = None
        if name is not None and '@' in name:
            self._validate_bucket_expr(name)
            name, region_in_name = name.split('@')

        # Region is from the specified source in oci://<bucket>@<region> format
        region_in_source = None
        if isinstance(source,
                      str) and source.startswith('oci://') and '@' in source:
            self._validate_bucket_expr(source)
            source, region_in_source = source.split('@')

        if region_in_name is not None and region_in_source is not None:
            # This should never happen because name and source will never be
            # the remote bucket at the same time.
            assert region_in_name == region_in_source, (
                f'Mismatch region specified. Region in name {region_in_name}, '
                f'but region in source is {region_in_source}')

        if region_in_name is not None:
            region = region_in_name
        elif region_in_source is not None:
            region = region_in_source

        # Default region set to what specified in oci config.
        if region is None:
            region = oci.get_oci_config()['region']

        # So far from now on, the name and source are canonical, means there
        # is no region (@<region> suffix) associated with them anymore.

        super().__init__(name, source, region, is_sky_managed,
                         sync_on_reconstruction, _bucket_sub_path)
        # TODO(zpoint): add _bucket_sub_path to the sync/mount/delete commands

    def _validate_bucket_expr(self, bucket_expr: str):
        pattern = r'^(\w+://)?[A-Za-z0-9-._]+(@\w{2}-\w+-\d{1})$'
        if not re.match(pattern, bucket_expr):
            raise ValueError(
                'The format for the bucket portion is <bucket>@<region> '
                'when specify a region with a bucket.')

    def _validate(self):
        if self.source is not None and isinstance(self.source, str):
            if self.source.startswith('oci://'):
                assert self.name == data_utils.split_oci_path(self.source)[0], (
                    'OCI Bucket is specified as path, the name should be '
                    'the same as OCI bucket.')
            elif not re.search(r'^\w+://', self.source):
                # Treat it as local path.
                pass
            else:
                raise NotImplementedError(
                    f'Moving data from {self.source} to OCI is not supported.')

        # Validate name
        self.name = self.validate_name(self.name)
        # Check if the storage is enabled
        if not _is_storage_cloud_enabled(str(clouds.OCI())):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.ResourcesUnavailableError(
                    'Storage \'store: oci\' specified, but ' \
                    'OCI access is disabled. To fix, enable '\
                    'OCI by running `sky check`. '\
                    'More info: https://docs.skypilot.co/en/latest/getting-started/installation.html.' # pylint: disable=line-too-long
                    )

    @classmethod
    def validate_name(cls, name) -> str:
        """Validates the name of the OCI store.

        Source for rules: https://docs.oracle.com/en-us/iaas/Content/Object/Tasks/managingbuckets.htm#Managing_Buckets # pylint: disable=line-too-long
        """

        def _raise_no_traceback_name_error(err_str):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageNameError(err_str)

        if name is not None and isinstance(name, str):
            # Check for overall length
            if not 1 <= len(name) <= 256:
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} must contain 1-256 '
                    'characters.')

            # Check for valid characters and start/end with a number or letter
            pattern = r'^[A-Za-z0-9-._]+$'
            if not re.match(pattern, name):
                _raise_no_traceback_name_error(
                    f'Invalid store name: name {name} can only contain '
                    'upper or lower case letters, numeric characters, hyphens '
                    '(-), underscores (_), and dots (.). Spaces are not '
                    'allowed. Names must start and end with a number or '
                    'letter.')
        else:
            _raise_no_traceback_name_error('Store name must be specified.')
        return name

    def initialize(self):
        """Initializes the OCI store object on the cloud.

        Initialization involves fetching bucket if exists, or creating it if
        it does not.

        Raises:
          StorageBucketCreateError: If bucket creation fails
          StorageBucketGetError: If fetching existing bucket fails
          StorageInitError: If general initialization fails.
        """
        # pylint: disable=import-outside-toplevel
        from sky.clouds.utils import oci_utils
        from sky.provision.oci.query_utils import query_helper

        self.oci_config_file = oci.get_config_file()
        self.config_profile = oci_utils.oci_config.get_profile()

        ## pylint: disable=line-too-long
        # What's compartment? See thttps://docs.oracle.com/en/cloud/foundation/cloud_architecture/governance/compartments.html
        self.compartment = query_helper.find_compartment(self.region)
        self.client = oci.get_object_storage_client(region=self.region,
                                                    profile=self.config_profile)
        self.namespace = self.client.get_namespace(
            compartment_id=oci.get_oci_config()['tenancy']).data

        self.bucket, is_new_bucket = self._get_bucket()
        if self.is_sky_managed is None:
            # If is_sky_managed is not specified, then this is a new storage
            # object (i.e., did not exist in global_user_state) and we should
            # set the is_sky_managed property.
            # If is_sky_managed is specified, then we take no action.
            self.is_sky_managed = is_new_bucket

    def upload(self):
        """Uploads source to store bucket.

        Upload must be called by the Storage handler - it is not called on
        Store initialization.

        Raises:
            StorageUploadError: if upload fails.
        """
        try:
            if isinstance(self.source, list):
                self.batch_oci_rsync(self.source, create_dirs=True)
            elif self.source is not None:
                if self.source.startswith('oci://'):
                    pass
                else:
                    self.batch_oci_rsync([self.source])
        except exceptions.StorageUploadError:
            raise
        except Exception as e:
            raise exceptions.StorageUploadError(
                f'Upload failed for store {self.name}') from e

    def delete(self) -> None:
        deleted_by_skypilot = self._delete_oci_bucket(self.name)
        if deleted_by_skypilot:
            msg_str = f'Deleted OCI bucket {self.name}.'
        else:
            msg_str = (f'OCI bucket {self.name} may have been deleted '
                       f'externally. Removing from local state.')
        logger.info(f'{colorama.Fore.GREEN}{msg_str}'
                    f'{colorama.Style.RESET_ALL}')

    def get_handle(self) -> StorageHandle:
        return self.client.get_bucket(namespace_name=self.namespace,
                                      bucket_name=self.name).data

    def batch_oci_rsync(self,
                        source_path_list: List[Path],
                        create_dirs: bool = False) -> None:
        """Invokes oci sync to batch upload a list of local paths to Bucket

        Use OCI bulk operation to batch process the file upload

        Args:
            source_path_list: List of paths to local files or directories
            create_dirs: If the local_path is a directory and this is set to
                False, the contents of the directory are directly uploaded to
                root of the bucket. If the local_path is a directory and this is
                set to True, the directory is created in the bucket root and
                contents are uploaded to it.
        """
        sub_path = (f'{self._bucket_sub_path}/'
                    if self._bucket_sub_path else '')

        @oci.with_oci_env
        def get_file_sync_command(base_dir_path, file_names):
            # file_names are client-controlled, so each is quoted as a single
            # shell argument.
            includes = ' '.join([
                f'--include {shlex.quote(file_name)}'
                for file_name in file_names
            ])
            prefix_arg = ''
            if sub_path:
                prefix_arg = ('--object-prefix '
                              f'{shlex.quote(sub_path.strip("/"))}')
            sync_command = (
                'oci os object bulk-upload --no-follow-symlinks --overwrite '
                f'--bucket-name {self.name} --namespace-name {self.namespace} '
                f'--region {self.region} '
                f'--src-dir {shlex.quote(base_dir_path)} '
                f'{prefix_arg} '
                f'{includes}')

            return sync_command

        @oci.with_oci_env
        def get_dir_sync_command(src_dir_path, dest_dir_name):
            if dest_dir_name and not str(dest_dir_name).endswith('/'):
                dest_dir_name = f'{dest_dir_name}/'

            excluded_list = storage_utils.get_excluded_files(src_dir_path)
            excluded_list.append('.git/*')
            excludes = ' '.join([
                f'--exclude {shlex.quote(file_name)}'
                for file_name in excluded_list
            ])

            object_prefix = shlex.quote(f'{sub_path}{dest_dir_name}')
            # we exclude .git directory from the sync
            sync_command = (
                'oci os object bulk-upload --no-follow-symlinks --overwrite '
                f'--bucket-name {self.name} --namespace-name {self.namespace} '
                f'--region {self.region} '
                f'--object-prefix {object_prefix} '
                f'--src-dir {shlex.quote(src_dir_path)} {excludes}')

            return sync_command

        # Generate message for upload
        if len(source_path_list) > 1:
            source_message = f'{len(source_path_list)} paths'
        else:
            source_message = source_path_list[0]

        log_path = sky_logging.generate_tmp_logging_file_path(
            _STORAGE_LOG_FILE_NAME)
        sync_path = f'{source_message} -> oci://{self.name}/{sub_path}'
        with rich_utils.safe_status(
                ux_utils.spinner_message(f'Syncing {sync_path}',
                                         log_path=log_path)):
            data_utils.parallel_upload(
                source_path_list=source_path_list,
                filesync_command_generator=get_file_sync_command,
                dirsync_command_generator=get_dir_sync_command,
                log_path=log_path,
                bucket_name=self.name,
                access_denied_message=self._ACCESS_DENIED_MESSAGE,
                create_dirs=create_dirs,
                max_concurrent_uploads=1)

            logger.info(
                ux_utils.finishing_message(f'Storage synced: {sync_path}',
                                           log_path))

    def _get_bucket(self) -> Tuple[StorageHandle, bool]:
        """Obtains the OCI bucket.
        If the bucket exists, this method will connect to the bucket.

        If the bucket does not exist, there are three cases:
          1) Raise an error if the bucket source starts with oci://
          2) Return None if bucket has been externally deleted and
             sync_on_reconstruction is False
          3) Create and return a new bucket otherwise

        Return tuple (Bucket, Boolean): The first item is the bucket
        json payload from the OCI API call, the second item indicates
        if this is a new created bucket(True) or an existing bucket(False).

        Raises:
            StorageBucketCreateError: If creating the bucket fails
            StorageBucketGetError: If fetching a bucket fails
        """
        try:
            get_bucket_response = self.client.get_bucket(
                namespace_name=self.namespace, bucket_name=self.name)
            bucket = get_bucket_response.data
            return bucket, False
        except oci.service_exception() as e:
            if e.status == 404:  # Not Found
                if isinstance(self.source,
                              str) and self.source.startswith('oci://'):
                    with ux_utils.print_exception_no_traceback():
                        raise exceptions.StorageBucketGetError(
                            'Attempted to connect to a non-existent bucket: '
                            f'{self.source}') from e
                else:
                    # If bucket cannot be found (i.e., does not exist), it is
                    # to be created by Sky. However, creation is skipped if
                    # Store object is being reconstructed for deletion.
                    if self.sync_on_reconstruction:
                        bucket = self._create_oci_bucket(self.name)
                        return bucket, True
                    else:
                        return None, False
            elif e.status == 401:  # Unauthorized
                # AccessDenied error for buckets that are private and not
                # owned by user.
                command = (
                    f'oci os object list --namespace-name {self.namespace} '
                    f'--bucket-name {self.name}')
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageBucketGetError(
                        _BUCKET_FAIL_TO_CONNECT_MESSAGE.format(name=self.name) +
                        f' To debug, consider running `{command}`.') from e
            else:
                # Unknown / unexpected error happened. This might happen when
                # Object storage service itself functions not normal (e.g.
                # maintainance event causes internal server error or request
                # timeout, etc).
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageBucketGetError(
                        f'Failed to connect to OCI bucket {self.name}') from e

    def mount_command(self, mount_path: str, read_only: bool = False) -> str:
        """Returns the command to mount the bucket to the mount_path.

        Uses Rclone to mount the bucket.

        Args:
          mount_path: str; Path to mount the bucket to.
          read_only: bool; Whether to mount as read-only.
        """
        install_cmd = mounting_utils.get_rclone_install_cmd()
        mount_cmd = mounting_utils.get_oci_mount_cmd(
            mount_path=mount_path,
            store_name=self.name,
            region=str(self.region),
            namespace=self.namespace,
            compartment=self.bucket.compartment_id,
            config_file=self.oci_config_file,
            config_profile=self.config_profile,
            read_only=read_only)
        version_check_cmd = mounting_utils.get_rclone_version_check_cmd()

        return mounting_utils.get_mounting_command(mount_path, install_cmd,
                                                   mount_cmd, version_check_cmd)

    def _download_file(self, remote_path: str, local_path: str) -> None:
        """Downloads file from remote to local on OCI bucket

        Args:
          remote_path: str; Remote path on OCI bucket
          local_path: str; Local path on user's device
        """
        if remote_path.startswith(f'/{self.name}'):
            # If the remote path is /bucket_name, we need to
            # remove the leading /
            remote_path = remote_path.lstrip('/')

        filename = os.path.basename(remote_path)
        if not local_path.endswith(filename):
            local_path = os.path.join(local_path, filename)

        @oci.with_oci_env
        def get_file_download_command(remote_path, local_path):
            download_command = (f'oci os object get --bucket-name {self.name} '
                                f'--namespace-name {self.namespace} '
                                f'--region {self.region} --name {remote_path} '
                                f'--file {local_path}')

            return download_command

        download_command = get_file_download_command(remote_path, local_path)

        try:
            with rich_utils.safe_status(
                    f'[bold cyan]Downloading: {remote_path} -> {local_path}[/]'
            ):
                subprocess.check_output(download_command,
                                        stderr=subprocess.STDOUT,
                                        shell=True)
        except subprocess.CalledProcessError as e:
            logger.error(f'Download failed: {remote_path} -> {local_path}.\n'
                         f'Detail errors: {e.output}')
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageBucketDeleteError(
                    f'Failed download file {self.name}:{remote_path}.') from e

    def _create_oci_bucket(self, bucket_name: str) -> StorageHandle:
        """Creates OCI bucket with specific name in specific region

        Args:
          bucket_name: str; Name of bucket
          region: str; Region name, e.g. us-central1, us-west1
        """
        logger.debug(f'_create_oci_bucket: {bucket_name}')
        try:
            create_bucket_response = self.client.create_bucket(
                namespace_name=self.namespace,
                create_bucket_details=oci.oci.object_storage.models.
                CreateBucketDetails(
                    name=bucket_name,
                    compartment_id=self.compartment,
                ))
            bucket = create_bucket_response.data
            return bucket
        except oci.service_exception() as e:
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageBucketCreateError(
                    f'Failed to create OCI bucket: {self.name}') from e

    def _delete_oci_bucket(self, bucket_name: str) -> bool:
        """Deletes OCI bucket, including all objects in bucket

        Args:
          bucket_name: str; Name of bucket

        Returns:
         bool; True if bucket was deleted, False if it was deleted externally.
        """
        logger.debug(f'_delete_oci_bucket: {bucket_name}')

        @oci.with_oci_env
        def get_bucket_delete_command(bucket_name):
            remove_command = (f'oci os bucket delete --bucket-name '
                              f'--region {self.region} '
                              f'{bucket_name} --empty --force')

            return remove_command

        remove_command = get_bucket_delete_command(bucket_name)

        try:
            with rich_utils.safe_status(
                    f'[bold cyan]Deleting OCI bucket {bucket_name}[/]'):
                subprocess.check_output(remove_command.split(' '),
                                        stderr=subprocess.STDOUT)
        except subprocess.CalledProcessError as e:
            if 'BucketNotFound' in e.output.decode('utf-8'):
                logger.debug(
                    _BUCKET_EXTERNALLY_DELETED_DEBUG_MESSAGE.format(
                        bucket_name=bucket_name))
                return False
            else:
                logger.error(e.output)
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageBucketDeleteError(
                        f'Failed to delete OCI bucket {bucket_name}.')
        return True


@register_s3_compatible_store
class S3Store(S3CompatibleStore):
    """S3Store inherits from S3CompatibleStore and represents the backend
    for S3 buckets.
    """

    _DEFAULT_REGION = 'us-east-1'
    _CUSTOM_ENDPOINT_REGIONS = [
        'ap-east-1', 'me-south-1', 'af-south-1', 'eu-south-1', 'eu-south-2',
        'ap-south-2', 'ap-southeast-3', 'ap-southeast-4', 'me-central-1',
        'il-central-1'
    ]

    def __init__(self,
                 name: str,
                 source: str,
                 region: Optional[str] = None,
                 is_sky_managed: Optional[bool] = None,
                 sync_on_reconstruction: bool = True,
                 _bucket_sub_path: Optional[str] = None):
        # TODO(romilb): This is purely a stopgap fix for
        #  https://github.com/skypilot-org/skypilot/issues/3405
        # We should eventually make all opt-in regions also work for S3 by
        # passing the right endpoint flags.
        if region in self._CUSTOM_ENDPOINT_REGIONS:
            logger.warning('AWS opt-in regions are not supported for S3. '
                           f'Falling back to default region '
                           f'{self._DEFAULT_REGION} for bucket {name!r}.')
            region = self._DEFAULT_REGION
        super().__init__(name, source, region, is_sky_managed,
                         sync_on_reconstruction, _bucket_sub_path)

    @classmethod
    def get_config(cls) -> S3CompatibleConfig:
        """Return the configuration for AWS S3."""
        return S3CompatibleConfig(
            store_type='S3',
            url_prefix='s3://',
            client_factory=data_utils.create_s3_client,
            resource_factory=lambda name: aws.resource('s3').Bucket(name),
            split_path=data_utils.split_s3_path,
            verify_bucket=data_utils.verify_s3_bucket,
            cloud_name=str(clouds.AWS()),
            default_region=cls._DEFAULT_REGION,
            mount_cmd_factory=mounting_utils.get_s3_mount_cmd,
        )

    def mount_cached_command(self,
                             mount_path: str,
                             config: Optional[MountCachedConfig] = None) -> str:
        install_cmd = mounting_utils.get_rclone_install_cmd()
        rclone_profile_name = (
            data_utils.Rclone.RcloneStores.S3.get_profile_name(self.name))
        rclone_config = data_utils.Rclone.RcloneStores.S3.get_config(
            rclone_profile_name=rclone_profile_name)
        mount_cached_cmd = mounting_utils.get_mount_cached_cmd(
            rclone_config, rclone_profile_name, self.bucket.name, mount_path,
            config)
        return mounting_utils.get_mounting_command(mount_path, install_cmd,
                                                   mount_cached_cmd)


@register_s3_compatible_store
class R2Store(S3CompatibleStore):
    """R2Store inherits from S3CompatibleStore and represents the backend
    for R2 buckets.
    """

    def __init__(self,
                 name: str,
                 source: str,
                 region: Optional[str] = 'auto',
                 is_sky_managed: Optional[bool] = None,
                 sync_on_reconstruction: bool = True,
                 _bucket_sub_path: Optional[str] = None):
        super().__init__(name, source, region, is_sky_managed,
                         sync_on_reconstruction, _bucket_sub_path)

    @classmethod
    def get_config(cls) -> S3CompatibleConfig:
        """Return the configuration for Cloudflare R2."""
        return S3CompatibleConfig(
            store_type='R2',
            url_prefix='r2://',
            client_factory=lambda region: data_utils.create_r2_client(region or
                                                                      'auto'),
            resource_factory=lambda name: cloudflare.resource('s3').Bucket(name
                                                                          ),
            split_path=data_utils.split_r2_path,
            verify_bucket=data_utils.verify_r2_bucket,
            credentials_file=cloudflare.R2_CREDENTIALS_PATH,
            aws_profile=cloudflare.R2_PROFILE_NAME,
            get_endpoint_url=lambda: cloudflare.create_endpoint(),  # pylint: disable=unnecessary-lambda
            extra_cli_args=['--checksum-algorithm', 'CRC32'],  # R2 specific
            cloud_name=cloudflare.NAME,
            default_region='auto',
            mount_cmd_factory=cls._get_r2_mount_cmd,
        )

    @classmethod
    def _get_r2_mount_cmd(cls,
                          bucket_name: str,
                          mount_path: str,
                          bucket_sub_path: Optional[str],
                          read_only: bool = False) -> str:
        """Factory method for R2 mount command."""
        endpoint_url = cloudflare.create_endpoint()
        return mounting_utils.get_r2_mount_cmd(cloudflare.R2_CREDENTIALS_PATH,
                                               cloudflare.R2_PROFILE_NAME,
                                               endpoint_url,
                                               bucket_name,
                                               mount_path,
                                               bucket_sub_path,
                                               read_only=read_only)

    def mount_cached_command(self,
                             mount_path: str,
                             config: Optional[MountCachedConfig] = None) -> str:
        """R2-specific cached mount implementation using rclone."""
        install_cmd = mounting_utils.get_rclone_install_cmd()
        rclone_profile_name = (
            data_utils.Rclone.RcloneStores.R2.get_profile_name(self.name))
        rclone_config = data_utils.Rclone.RcloneStores.R2.get_config(
            rclone_profile_name=rclone_profile_name)
        mount_cached_cmd = mounting_utils.get_mount_cached_cmd(
            rclone_config, rclone_profile_name, self.bucket.name, mount_path,
            config)
        return mounting_utils.get_mounting_command(mount_path, install_cmd,
                                                   mount_cached_cmd)


@register_s3_compatible_store
class NebiusStore(S3CompatibleStore):
    """NebiusStore inherits from S3CompatibleStore and represents the backend
    for Nebius Object Storage buckets.
    """

    @classmethod
    def get_config(cls) -> S3CompatibleConfig:
        """Return the configuration for Nebius Object Storage."""
        # None (the [nebius] profile in ~/.aws) leaves the aws CLI defaults.
        credentials_file, config_file = (nebius.storage_credential_files() or
                                         (None, None))
        return S3CompatibleConfig(
            store_type='NEBIUS',
            url_prefix='nebius://',
            client_factory=lambda region: data_utils.create_nebius_client(),
            resource_factory=lambda name: nebius.resource('s3').Bucket(name),
            split_path=data_utils.split_nebius_path,
            verify_bucket=data_utils.verify_nebius_bucket,
            aws_profile=nebius.NEBIUS_PROFILE_NAME,
            credentials_file=credentials_file,
            config_file=config_file,
            cloud_name=str(clouds.Nebius()),
            mount_cmd_factory=cls._get_nebius_mount_cmd,
        )

    @classmethod
    def _get_nebius_mount_cmd(cls,
                              bucket_name: str,
                              mount_path: str,
                              bucket_sub_path: Optional[str],
                              read_only: bool = False) -> str:
        """Factory method for Nebius mount command."""
        # We need to get the endpoint URL, but since this is a static method,
        # we'll need to create a client to get it
        client = data_utils.create_nebius_client()
        endpoint_url = client.meta.endpoint_url
        files = nebius.storage_credential_files()
        return mounting_utils.get_nebius_mount_cmd(
            nebius.NEBIUS_PROFILE_NAME,
            bucket_name,
            endpoint_url,
            mount_path,
            bucket_sub_path,
            read_only=read_only,
            credentials_path=files[0] if files else None)

    def mount_cached_command(self,
                             mount_path: str,
                             config: Optional[MountCachedConfig] = None) -> str:
        """Nebius-specific cached mount implementation using rclone."""
        install_cmd = mounting_utils.get_rclone_install_cmd()
        rclone_profile_name = (
            data_utils.Rclone.RcloneStores.NEBIUS.get_profile_name(self.name))
        rclone_config = data_utils.Rclone.RcloneStores.NEBIUS.get_config(
            rclone_profile_name=rclone_profile_name)
        mount_cached_cmd = mounting_utils.get_mount_cached_cmd(
            rclone_config, rclone_profile_name, self.bucket.name, mount_path,
            config)
        return mounting_utils.get_mounting_command(mount_path, install_cmd,
                                                   mount_cached_cmd)


@register_s3_compatible_store
class CoreWeaveStore(S3CompatibleStore):
    """CoreWeaveStore inherits from S3CompatibleStore and represents the backend
    for CoreWeave Object Storage buckets.
    """

    @classmethod
    def get_config(cls) -> S3CompatibleConfig:
        """Return the configuration for CoreWeave Object Storage."""
        return S3CompatibleConfig(
            store_type='COREWEAVE',
            url_prefix='cw://',
            client_factory=lambda region: data_utils.create_coreweave_client(),
            resource_factory=lambda name: coreweave.resource('s3').Bucket(name),
            split_path=data_utils.split_coreweave_path,
            verify_bucket=data_utils.verify_coreweave_bucket,
            aws_profile=coreweave.COREWEAVE_PROFILE_NAME,
            get_endpoint_url=coreweave.get_endpoint,
            credentials_file=coreweave.COREWEAVE_CREDENTIALS_PATH,
            config_file=coreweave.COREWEAVE_CONFIG_PATH,
            cloud_name=coreweave.NAME,
            default_region=coreweave.DEFAULT_REGION,
            mount_cmd_factory=cls._get_coreweave_mount_cmd,
        )

    def _get_bucket(self) -> Tuple[StorageHandle, bool]:
        """Get or create bucket using CoreWeave's S3 API"""
        bucket = self.config.resource_factory(self.name)

        # Use our custom bucket verification instead of head_bucket
        if data_utils.verify_coreweave_bucket(self.name):
            self._validate_existing_bucket()
            return bucket, False

        # TODO(hailong): Enable the bucket creation for CoreWeave
        # Disable this to avoid waiting too long until the following
        # issue is resolved:
        # https://github.com/skypilot-org/skypilot/issues/7736
        raise exceptions.StorageBucketGetError(
            f'Bucket {self.name!r} does not exist. CoreWeave buckets can take'
            ' a long time to become accessible after creation, so SkyPilot'
            ' does not create them automatically. Please create the bucket'
            ' manually in CoreWeave and wait for it to be accessible before'
            ' using it.')

        # # Check if this is a source with URL prefix (existing bucket case)
        # if isinstance(self.source, str) and self.source.startswith(
        #         self.config.url_prefix):
        #     with ux_utils.print_exception_no_traceback():
        #         raise exceptions.StorageBucketGetError(
        #             'Attempted to use a non-existent bucket as a source: '
        #             f'{self.source}.')

        # # If bucket cannot be found, create it if needed
        # if self.sync_on_reconstruction:
        #     bucket = self._create_bucket(self.name)
        #     return bucket, True
        # else:
        #     raise exceptions.StorageExternalDeletionError(
        #         'Attempted to fetch a non-existent bucket: '
        #         f'{self.name}')

    @classmethod
    def _get_coreweave_mount_cmd(cls,
                                 bucket_name: str,
                                 mount_path: str,
                                 bucket_sub_path: Optional[str],
                                 read_only: bool = False) -> str:
        """Factory method for CoreWeave mount command."""
        endpoint_url = coreweave.get_endpoint()
        return mounting_utils.get_coreweave_mount_cmd(
            coreweave.COREWEAVE_CREDENTIALS_PATH,
            coreweave.COREWEAVE_PROFILE_NAME,
            bucket_name,
            endpoint_url,
            mount_path,
            bucket_sub_path,
            read_only=read_only)

    def mount_cached_command(self,
                             mount_path: str,
                             config: Optional[MountCachedConfig] = None) -> str:
        """CoreWeave-specific cached mount implementation using rclone."""
        install_cmd = mounting_utils.get_rclone_install_cmd()
        rclone_profile_name = (
            data_utils.Rclone.RcloneStores.COREWEAVE.get_profile_name(
                self.name))
        rclone_config = data_utils.Rclone.RcloneStores.COREWEAVE.get_config(
            rclone_profile_name=rclone_profile_name)
        mount_cached_cmd = mounting_utils.get_mount_cached_cmd(
            rclone_config, rclone_profile_name, self.bucket.name, mount_path,
            config)
        return mounting_utils.get_mounting_command(mount_path, install_cmd,
                                                   mount_cached_cmd)

    def _create_bucket(self, bucket_name: str) -> StorageHandle:
        """Create bucket using S3 API with timing handling for CoreWeave."""
        result = super()._create_bucket(bucket_name)
        # Ensure bucket is created
        # The newly created bucket ever takes about 18min to be accessible,
        # here we just retry for 36 times (5s * 36 = 180s) to avoid waiting
        # too long
        # TODO(hailong): Update the logic here when the following
        # issue is resolved:
        # https://github.com/skypilot-org/skypilot/issues/7736
        data_utils.verify_coreweave_bucket(bucket_name, retry=36)

        return result


@register_s3_compatible_store
class VastDataStore(S3CompatibleStore):
    """VastDataStore inherits from S3CompatibleStore and represents the backend
    for VastData S3-compatible object storage buckets.

    VastData is a separate company from Vast.ai (compute). This store
    provides storage-only integration with VastData's S3-compatible API.
    """

    @classmethod
    def get_config(cls) -> S3CompatibleConfig:
        """Return the configuration for VastData Object Storage."""
        return S3CompatibleConfig(
            store_type='VASTDATA',
            url_prefix='vastdata://',
            client_factory=lambda region: data_utils.create_vastdata_client(),
            resource_factory=lambda name: vastdata.resource('s3').Bucket(name),
            split_path=data_utils.split_vastdata_path,
            verify_bucket=data_utils.verify_vastdata_bucket,
            aws_profile=vastdata.VASTDATA_PROFILE_NAME,
            get_endpoint_url=vastdata.get_endpoint,
            credentials_file=vastdata.VASTDATA_CREDENTIALS_PATH,
            config_file=vastdata.VASTDATA_CONFIG_PATH,
            cloud_name=vastdata.NAME,
            default_region=vastdata.DEFAULT_REGION,
            mount_cmd_factory=cls._get_vastdata_mount_cmd,
        )

    @classmethod
    def _get_vastdata_mount_cmd(cls,
                                bucket_name: str,
                                mount_path: str,
                                bucket_sub_path: Optional[str],
                                read_only: bool = False) -> str:
        """Factory method for VastData mount command."""
        endpoint_url = vastdata.get_endpoint()
        return mounting_utils.get_vastdata_mount_cmd(
            vastdata.VASTDATA_CREDENTIALS_PATH,
            vastdata.VASTDATA_PROFILE_NAME,
            bucket_name,
            endpoint_url,
            mount_path,
            bucket_sub_path,
            read_only=read_only)

    def mount_cached_command(self,
                             mount_path: str,
                             config: Optional[MountCachedConfig] = None) -> str:
        """VastData-specific cached mount implementation using rclone."""
        install_cmd = mounting_utils.get_rclone_install_cmd()
        rclone_profile_name = (
            data_utils.Rclone.RcloneStores.VASTDATA.get_profile_name(self.name))
        rclone_config = data_utils.Rclone.RcloneStores.VASTDATA.get_config(
            rclone_profile_name=rclone_profile_name)
        mount_cached_cmd = mounting_utils.get_mount_cached_cmd(
            rclone_config, rclone_profile_name, self.bucket.name, mount_path,
            config)
        return mounting_utils.get_mounting_command(mount_path, install_cmd,
                                                   mount_cached_cmd)


@register_s3_compatible_store
class AkaveStore(S3CompatibleStore):
    """AkaveStore inherits from S3CompatibleStore and represents the backend
    for Akave S3-compatible object storage buckets.

    Akave does not implement STS, so it uses its own credential files and
    profile instead of reusing the AWS cloud.
    """

    @classmethod
    def get_config(cls) -> S3CompatibleConfig:
        """Return the configuration for Akave Object Storage."""
        return S3CompatibleConfig(
            store_type='AKAVE',
            url_prefix='akave://',
            client_factory=lambda region: data_utils.create_akave_client(),
            resource_factory=lambda name: akave.resource('s3').Bucket(name),
            split_path=data_utils.split_akave_path,
            verify_bucket=data_utils.verify_akave_bucket,
            aws_profile=akave.AKAVE_PROFILE_NAME,
            get_endpoint_url=akave.get_endpoint,
            credentials_file=akave.AKAVE_CREDENTIALS_PATH,
            config_file=akave.AKAVE_CONFIG_PATH,
            # Akave rejects multipart parts sent with aws-chunked encoding
            # and a trailing checksum by some AWS SDKs (see
            # get_akave_mount_cmd). Send `aws s3 sync` uploads as plain
            # requests too, matching the mount.
            extra_cli_env={
                'AWS_REQUEST_CHECKSUM_CALCULATION': 'when_required',
                'AWS_RESPONSE_CHECKSUM_VALIDATION': 'when_required',
            },
            cloud_name=akave.NAME,
            default_region=akave.DEFAULT_REGION,
            mount_cmd_factory=cls._get_akave_mount_cmd,
        )

    @classmethod
    def _get_akave_mount_cmd(cls,
                             bucket_name: str,
                             mount_path: str,
                             bucket_sub_path: Optional[str],
                             read_only: bool = False) -> str:
        """Factory method for Akave mount command."""
        endpoint_url = akave.get_endpoint()
        return mounting_utils.get_akave_mount_cmd(akave.AKAVE_CREDENTIALS_PATH,
                                                  akave.AKAVE_PROFILE_NAME,
                                                  bucket_name,
                                                  endpoint_url,
                                                  mount_path,
                                                  bucket_sub_path,
                                                  read_only=read_only)

    def mount_cached_command(self,
                             mount_path: str,
                             config: Optional[MountCachedConfig] = None) -> str:
        """Akave-specific cached mount implementation using rclone."""
        install_cmd = mounting_utils.get_rclone_install_cmd()
        rclone_profile_name = (
            data_utils.Rclone.RcloneStores.AKAVE.get_profile_name(self.name))
        rclone_config = data_utils.Rclone.RcloneStores.AKAVE.get_config(
            rclone_profile_name=rclone_profile_name)
        mount_cached_cmd = mounting_utils.get_mount_cached_cmd(
            rclone_config, rclone_profile_name, self.bucket.name, mount_path,
            config)
        return mounting_utils.get_mounting_command(mount_path, install_cmd,
                                                   mount_cached_cmd)


class OciS3CompatibleStore(S3CompatibleStore):
    """OciS3CompatibleStore represents the backend for OCI buckets accessed
    via OCI Object Storage's Amazon S3 Compatibility API.

    https://docs.oracle.com/en-us/iaas/Content/Object/Tasks/s3compatibleapi.htm

    It shares StoreType.OCI and the oci:// prefix with the native OciStore;
    which class serves a request is decided at the StoreType.OCI dispatch
    sites based on oci_s3.use_s3_api(). It must therefore not be decorated
    with @register_s3_compatible_store: the registry is consulted before
    the StoreType.OCI dispatch branches, and registering under 'OCI' would
    take over all OCI dispatch unconditionally.
    """

    def __init__(self,
                 name: str,
                 source: str,
                 region: Optional[str] = None,
                 is_sky_managed: Optional[bool] = None,
                 sync_on_reconstruction: bool = True,
                 _bucket_sub_path: Optional[str] = None):
        # The native OciStore supports a <bucket>@<region> suffix. The
        # S3-compatible endpoint is pinned to a single region, so a region
        # suffix cannot be honored here. Only reject @ in source when it is
        # an oci:// URI; a local path containing @ is valid.
        for bucket_expr in (name, source):
            if not isinstance(bucket_expr, str):
                continue
            is_oci_uri = bucket_expr.startswith('oci://')
            if is_oci_uri:
                bucket_expr = data_utils.split_oci_path(bucket_expr)[0]
            if (bucket_expr == name or is_oci_uri) and '@' in bucket_expr:
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageNameError(
                        f'<bucket>@<region> ({bucket_expr!r}) is not '
                        'supported when accessing OCI via the S3-compatible '
                        'API; the region is determined by the endpoint in '
                        f'{oci_s3.OCI_S3_CONFIG_PATH}.')
        super().__init__(name, source, region, is_sky_managed,
                         sync_on_reconstruction, _bucket_sub_path)

    @classmethod
    def get_config(cls) -> S3CompatibleConfig:
        """Return the configuration for the OCI S3-compatible API."""
        return S3CompatibleConfig(
            store_type='OCI',
            url_prefix='oci://',
            client_factory=lambda region: data_utils.create_oci_s3_client(),
            resource_factory=lambda name: oci_s3.resource('s3').Bucket(name),
            split_path=data_utils.split_oci_path,
            verify_bucket=data_utils.verify_oci_s3_bucket,
            aws_profile=oci_s3.OCI_S3_PROFILE_NAME,
            get_endpoint_url=oci_s3.get_endpoint,
            credentials_file=oci_s3.OCI_S3_CREDENTIALS_PATH,
            config_file=oci_s3.OCI_S3_CONFIG_PATH,
            # OCI returns 501 for aws-chunked uploads, which the AWS CLI
            # enables by default to carry a trailing checksum. Disable it so
            # `aws s3 sync` uploads are sent as plain (non-chunked) requests.
            # Response validation is relaxed to match.
            extra_cli_env={
                'AWS_REQUEST_CHECKSUM_CALCULATION': 'when_required',
                'AWS_RESPONSE_CHECKSUM_VALIDATION': 'when_required',
            },
            cloud_name=str(clouds.OCI()),
            default_region=oci_s3.get_region(),
            mount_cmd_factory=cls._get_oci_s3_mount_cmd,
        )

    @classmethod
    def validate_name(cls, name: str) -> str:
        """Validates the store name using OCI bucket naming rules.

        OCI bucket names allow uppercase letters and underscores, which the
        generic S3 rules would reject; buckets created via the native API
        must remain accessible via the S3-compatible API.
        """
        return OciStore.validate_name(name)

    @classmethod
    def _get_oci_s3_mount_cmd(cls,
                              bucket_name: str,
                              mount_path: str,
                              bucket_sub_path: Optional[str],
                              read_only: bool = False) -> str:
        """Factory method for the OCI S3-compatible mount command."""
        endpoint_url = oci_s3.get_endpoint()
        return mounting_utils.get_oci_s3_mount_cmd(
            oci_s3.OCI_S3_CREDENTIALS_PATH,
            oci_s3.OCI_S3_PROFILE_NAME,
            bucket_name,
            endpoint_url,
            mount_path,
            region=oci_s3.get_region(),
            _bucket_sub_path=bucket_sub_path,
            read_only=read_only)

    def mount_cached_command(self,
                             mount_path: str,
                             config: Optional[MountCachedConfig] = None) -> str:
        """OCI S3-compatible cached mount implementation using rclone."""
        install_cmd = mounting_utils.get_rclone_install_cmd()
        rclone_profile_name = (
            data_utils.Rclone.RcloneStores.OCI.get_profile_name(self.name))
        rclone_config = data_utils.Rclone.RcloneStores.OCI.get_config(
            rclone_profile_name=rclone_profile_name)
        mount_cached_cmd = mounting_utils.get_mount_cached_cmd(
            rclone_config, rclone_profile_name, self.bucket.name, mount_path,
            config)
        return mounting_utils.get_mounting_command(mount_path, install_cmd,
                                                   mount_cached_cmd)


class HuggingFaceStore(AbstractStore):
    """HuggingFaceStore backs Storage objects with Hugging Face resources.

    Supports two kinds of sources:

    1. **Buckets** (read-write) -- Xet-backed S3-like object storage. Bucket
       ids are ``<namespace>/<bucket-name>`` (e.g. ``my-user/my-bucket``).

    2. **Repos** (read-only) -- models, datasets, and spaces. Source URLs:

       - ``hf://<ns>/<model>[@<rev>][/<sub-path>]``
       - ``hf://datasets/<ns>/<name>[@<rev>][/<sub-path>]``
       - ``hf://spaces/<ns>/<name>[@<rev>][/<sub-path>]``

       Repo mounts are always read-only; repo-typed stores are never
       ``is_sky_managed``.

    Bucket operations go through the ``huggingface_hub`` Python SDK; mounts
    are performed with the ``hf-mount`` NFS backend.
    """

    _NAME_PATTERN = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9._\-]{0,95}$')

    # HF repo type values recognized by ``hf-mount`` and ``huggingface_hub``,
    # mapped to the URL path segment that prefixes ``<ns>/<name>`` in an
    # ``hf://`` URL and in the ``hf-mount`` CLI argument. Models have no
    # prefix; datasets/spaces do.
    _REPO_TYPE_TO_URL_PREFIX: Dict[str, str] = {
        'model': '',
        'dataset': 'datasets/',
        'space': 'spaces/',
    }

    @classmethod
    def hf_id_from_repo_parts(cls, repo_type: str, repo_id: str) -> str:
        """Builds the ``hf-mount``-style id from a repo_type and repo_id.

        Examples:
            ``('model', 'openai/gpt2')`` -> ``'openai/gpt2'``
            ``('dataset', 'ns/ds')``     -> ``'datasets/ns/ds'``
            ``('space', 'ns/app')``      -> ``'spaces/ns/app'``
        """
        return f'{cls._REPO_TYPE_TO_URL_PREFIX.get(repo_type, "")}{repo_id}'

    @classmethod
    def strip_repo_type_prefix(cls, hf_id: str) -> str:
        """Returns the bare ``ns/name`` from a prefixed id.

        Inverse of :meth:`hf_id_from_repo_parts` for any recognized prefix;
        returns ``hf_id`` unchanged for model ids (which have no prefix).
        """
        for prefix in cls._REPO_TYPE_TO_URL_PREFIX.values():
            if prefix and hf_id.startswith(prefix):
                return hf_id[len(prefix):]
        return hf_id

    def __init__(self,
                 name: str,
                 source: Optional[SourceType],
                 region: Optional[str] = None,
                 is_sky_managed: Optional[bool] = None,
                 sync_on_reconstruction: Optional[bool] = True,
                 _bucket_sub_path: Optional[str] = None):
        # Classify bucket vs repo up front so we can dispatch in _validate /
        # validate_name / initialize. ``_repo_type`` is None for buckets and
        # one of the keys of ``_REPO_TYPE_TO_URL_PREFIX`` for repos.
        self._repo_type: Optional[str] = None
        self._revision: Optional[str] = None
        # ``_hf_id`` is the identifier passed to ``hf-mount`` (bucket id for
        # buckets; for repos it's e.g. ``datasets/ns/name`` — matching the
        # argument format ``hf-mount repo`` expects).
        self._hf_id: str = ''
        # HF Buckets/repos do not have user-selectable regions.
        super().__init__(name, source, region, is_sky_managed,
                         sync_on_reconstruction, _bucket_sub_path)

    @property
    def is_repo(self) -> bool:
        return self._repo_type is not None

    def _classify(self) -> None:
        """Populates ``_repo_type``/``_revision``/``_hf_id`` from source/name.

        For repo mode, ``self.name`` must either be unset or match the
        canonical HF identifier derived from the source URL — mismatches
        are refused so misconfigurations fail loud.
        """
        if isinstance(self.source, str) and self.source.startswith(
                huggingface.HF_URL_PREFIX) and not self.source.startswith(
                    huggingface.HF_BUCKETS_URL_PREFIX):
            repo_type, repo_id, revision, sub_path = (
                data_utils.split_hf_repo_path(self.source))
            if sub_path and getattr(self, '_bucket_sub_path', None) is None:
                self._bucket_sub_path = sub_path
            self._repo_type = repo_type
            self._revision = revision
            self._hf_id = self.hf_id_from_repo_parts(repo_type, repo_id)
            if not self.name:
                self.name = self._hf_id
            elif self.name != self._hf_id:
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageSpecError(
                        f'Hugging Face {self._repo_type} source '
                        f'{self.source!r} does not match storage name '
                        f'{self.name!r}. Expected name to be '
                        f'{self._hf_id!r} (or leave it unset).')
        else:
            # Bucket mode: ``self.name`` is the bucket id (ns/bucket).
            self._repo_type = None
            self._hf_id = self.name

    def _validate(self) -> None:
        self._classify()
        if self.source is not None and isinstance(self.source, str):
            if self.is_repo:
                # Repo mode: source must be an hf:// URL matching the id.
                if not data_utils.is_hf_path(self.source):
                    raise exceptions.StorageSpecError(
                        f'Hugging Face repo source {self.source!r} must start '
                        f'with "{huggingface.HF_URL_PREFIX}".')
                # Repo mounts are always read-only; COPY-mode upload isn't
                # meaningful for a repo source.
            elif data_utils.is_hf_bucket_path(self.source):
                source_bucket_id, sub_path = data_utils.split_hf_path(
                    self.source)
                if sub_path and getattr(self, '_bucket_sub_path', None) is None:
                    self._bucket_sub_path = sub_path
                if self.name != source_bucket_id:
                    with ux_utils.print_exception_no_traceback():
                        raise exceptions.StorageSpecError(
                            f'HF bucket is specified as path '
                            f'({self.source}); storage name '
                            f'({self.name!r}) must match the bucket id '
                            f'({source_bucket_id!r}).')
            elif re.search(r'^\w+://', self.source):
                # A non-HF cloud URI; we don't support cross-cloud upload into
                # HF Buckets in v1 (server-side Xet copy is HF<->HF only).
                raise NotImplementedError(
                    f'Moving data from {self.source} to a Hugging Face Bucket '
                    'is not supported yet. Please download the data locally '
                    'first, or use `hf buckets sync`.')
            # Otherwise treat the source as a local path (validated by
            # Storage._validate_source).

        # Validate name.
        self.name = self.validate_name(self.name, repo_type=self._repo_type)

        if self.is_repo:
            try:
                huggingface.huggingface_hub.load_module()
            except ImportError as e:
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.ResourcesUnavailableError(str(e)) from e
        elif not _is_storage_cloud_enabled(huggingface.NAME):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.ResourcesUnavailableError(
                    'Storage \'store: hf\' specified, but Hugging Face '
                    'credentials are not configured. Run `sky check` and set '
                    'HF_TOKEN or run `hf auth login` to authenticate.')

    @classmethod
    def validate_name(cls, name: str, repo_type: Optional[str] = None) -> str:
        """Validates a Hugging Face bucket or repo identifier.

        Bucket ids are ``<namespace>/<bucket-name>``. Repo ids may additionally
        be prefixed with ``datasets/`` or ``spaces/``.
        """

        def _raise(msg: str):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageNameError(msg)

        if not isinstance(name, str) or not name:
            _raise('Hugging Face name must be specified in the form '
                   '"<namespace>/<name>" (e.g. "my-user/my-bucket").')

        # Accept full handles for convenience.
        if name.startswith(huggingface.HF_BUCKETS_URL_PREFIX):
            name = name[len(huggingface.HF_BUCKETS_URL_PREFIX):]
        elif name.startswith(huggingface.HF_URL_PREFIX):
            name = name[len(huggingface.HF_URL_PREFIX):]

        # For repo mode, strip the type prefix matching the declared
        # ``repo_type`` before validating segments. Prefixes belonging to
        # *other* repo types (e.g. ``datasets/`` with ``repo_type='space'``)
        # are not stripped, so such mismatches fall through to the segment
        # count check and raise.
        core = name
        if repo_type:
            expected_prefix = cls._REPO_TYPE_TO_URL_PREFIX.get(repo_type, '')
            if expected_prefix and core.startswith(expected_prefix):
                core = core[len(expected_prefix):]

        parts = core.split('/')
        if len(parts) != 2 or not parts[0] or not parts[1]:
            kind = 'repo' if repo_type else 'bucket'
            _raise(
                f'Invalid Hugging Face {kind} name {name!r}. Expected format: '
                '"<namespace>/<name>".')

        for segment_kind, segment in (('namespace', parts[0]), ('name',
                                                                parts[1])):
            if not cls._NAME_PATTERN.match(segment):
                kind = 'repo' if repo_type else 'bucket'
                _raise(f'Invalid Hugging Face {kind} {segment_kind} '
                       f'{segment!r}: must match '
                       f'{cls._NAME_PATTERN.pattern} (letters, digits, '
                       '".", "_", "-"; must not start with "." or "-").')
        return name

    def initialize(self) -> None:
        """Initializes the HF bucket (creating if needed) or the repo handle.

        Raises:
            StorageBucketCreateError: If bucket creation fails.
            StorageBucketGetError: If fetching an existing bucket/repo fails.
            StorageInitError: If the HF SDK is not available or the user is
              not authenticated (for private repos / any bucket).
        """
        token = huggingface.get_token()
        # For public repos, authentication is optional.
        if not token and not self.is_repo:
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageInitError(
                    'Hugging Face token not found. Set HF_TOKEN or run '
                    '`hf auth login`.')
        self._token = token
        self._api = huggingface.api()
        if self.is_repo:
            # Repos are never sky-managed; we only fetch metadata to verify
            # the repo exists and is accessible.
            self.bucket = self._get_repo_info()
            if self.is_sky_managed is None:
                self.is_sky_managed = False
        else:
            self.bucket, is_new_bucket = self._get_bucket()
            if self.is_sky_managed is None:
                self.is_sky_managed = is_new_bucket

    def _get_repo_info(self) -> StorageHandle:
        """Fetches repo metadata; raises if the repo is missing/inaccessible."""
        errors = huggingface.hf_hub_errors()
        assert self._repo_type is not None
        try:
            # ``HfApi.repo_info`` takes the raw ``ns/name`` id plus a
            # ``repo_type`` kwarg ("model", "dataset", or "space").
            repo_id = self.strip_repo_type_prefix(self._hf_id)
            return self._api.repo_info(repo_id=repo_id,
                                       repo_type=self._repo_type,
                                       revision=self._revision,
                                       token=self._token)
        except Exception as e:  # pylint: disable=broad-except
            not_found_types = tuple(cls for cls in (
                getattr(errors, 'RepositoryNotFoundError', None),
                getattr(errors, 'GatedRepoError', None),
                getattr(errors, 'RevisionNotFoundError', None),
            ) if cls is not None)
            if isinstance(e, not_found_types):
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageBucketGetError(
                        f'Hugging Face {self._repo_type} '
                        f'{self._hf_id!r} not found or inaccessible: '
                        f'{e}') from e
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageBucketGetError(
                    f'Failed to connect to Hugging Face {self._repo_type} '
                    f'{self._hf_id!r}: {e}') from e

    def _get_bucket(self) -> Tuple[StorageHandle, bool]:
        """Gets the bucket, creating it if needed and allowed.

        Returns:
            (bucket_info, is_new_bucket)
        """
        errors = huggingface.hf_hub_errors()
        try:
            info = self._api.bucket_info(self.name, token=self._token)
        except Exception as e:  # pylint: disable=broad-except
            not_found_types = tuple(cls for cls in (
                getattr(errors, 'RepositoryNotFoundError', None),
                getattr(errors, 'EntryNotFoundError', None),
            ) if cls is not None)
            is_not_found = isinstance(e, not_found_types)
            # ``HfHubHTTPError`` exposes ``.response.status_code``; treat 404
            # and 403/401 separately.
            status_code = None
            response = getattr(e, 'response', None)
            if response is not None:
                status_code = getattr(response, 'status_code', None)
            if status_code == 404:
                is_not_found = True

            if is_not_found:
                if isinstance(self.source, str) and data_utils.is_hf_path(
                        self.source):
                    with ux_utils.print_exception_no_traceback():
                        raise exceptions.StorageBucketGetError(
                            'Attempted to connect to a non-existent HF '
                            f'bucket as a source: {self.source}') from e
                if self.sync_on_reconstruction:
                    info = self._create_hf_bucket(self.name)
                    return info, True
                raise exceptions.StorageExternalDeletionError(
                    'Attempted to fetch a non-existent HF bucket: '
                    f'{self.name}') from e
            if status_code in (401, 403):
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.StorageBucketGetError(
                        _BUCKET_FAIL_TO_CONNECT_MESSAGE.format(
                            name=self.name)) from e
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageBucketGetError(
                    f'Failed to connect to HF bucket {self.name!r}: '
                    f'{e}') from e
        # Validate after the connection succeeded so StorageSpecError (e.g.
        # mounting an externally-created bucket without ``source:``) keeps
        # its actionable message instead of being wrapped as a connection
        # failure by the broad ``except`` above.
        self._validate_existing_bucket()
        return info, False

    def _create_hf_bucket(self, bucket_id: str) -> StorageHandle:
        """Creates an HF bucket with ``exist_ok=True`` for idempotency."""
        try:
            self._api.create_bucket(bucket_id, exist_ok=True, token=self._token)
            info = self._api.bucket_info(bucket_id, token=self._token)
        except Exception as e:  # pylint: disable=broad-except
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageBucketCreateError(
                    f'Failed to create HF bucket {bucket_id!r}: {e}') from e
        logger.info(f'  {colorama.Style.DIM}Created HF bucket '
                    f'{bucket_id!r}{colorama.Style.RESET_ALL}')
        return info

    def upload(self) -> None:
        """Uploads source to the HF bucket.

        Supports:
            - A single local directory (syncs its contents into the bucket).
            - A list of local files/directories.
            - A pre-existing HF bucket URI (no-op).

        Repo-backed stores are read-only: ``upload()`` is a no-op iff the
        source is the corresponding ``hf://`` URL, and an error otherwise, so
        that misconfigurations (e.g. a local ``source`` paired with a repo
        URL) never silently discard data.
        """
        if self.is_repo:
            is_repo_source = (isinstance(self.source, str) and
                              data_utils.is_hf_path(self.source) and
                              not data_utils.is_hf_bucket_path(self.source))
            if self.source is None or is_repo_source:
                # No local data to upload; the source IS the HF repo.
                return
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageUploadError(
                    f'Cannot upload to Hugging Face {self._repo_type} '
                    f'{self._hf_id!r}: repos are read-only. Only Hugging Face '
                    'Buckets (hf://buckets/...) support uploads. Got '
                    f'source={self.source!r}.')
        try:
            if isinstance(self.source, list):
                self._sync_local_sources(self.source, create_dirs=True)
            elif self.source is not None:
                if data_utils.is_hf_bucket_path(self.source):
                    # Already an HF bucket; nothing to do.
                    return
                self._sync_local_sources([self.source])
        except exceptions.StorageUploadError:
            raise
        except Exception as e:  # pylint: disable=broad-except
            raise exceptions.StorageUploadError(
                f'Upload failed for store {self.name}') from e

    def _sync_local_sources(self,
                            source_path_list: List[Path],
                            create_dirs: bool = False) -> None:
        """Uploads local files/directories to the HF bucket.

        Uses ``sync_bucket`` for directories (it only transfers changed files)
        and ``batch_bucket_files`` for individual files.
        """
        sub_path = self._bucket_sub_path or ''

        log_path = sky_logging.generate_tmp_logging_file_path(
            _STORAGE_LOG_FILE_NAME)
        dest = f'{huggingface.HF_BUCKETS_URL_PREFIX}{self.name}'
        if sub_path:
            dest = f'{dest}/{sub_path}'

        if len(source_path_list) > 1:
            source_message = f'{len(source_path_list)} paths'
        else:
            source_message = str(source_path_list[0])
        sync_path = f'{source_message} -> {dest}'

        with rich_utils.safe_status(
                ux_utils.spinner_message(f'Syncing {sync_path}',
                                         log_path=log_path)):
            # Classify all sources up front so we fail loud on any missing
            # path before kicking off uploads.
            dir_uploads: List[Tuple[str, str]] = []
            files_to_add: List[Tuple[str, str]] = []
            for raw_path in source_path_list:
                path = os.path.abspath(os.path.expanduser(str(raw_path)))
                if os.path.isdir(path):
                    dir_dest = dest
                    if create_dirs:
                        dir_dest = f'{dest}/{os.path.basename(path)}'
                    dir_uploads.append((path, dir_dest))
                elif os.path.isfile(path):
                    remote_name = os.path.basename(path)
                    if sub_path:
                        remote_name = f'{sub_path}/{remote_name}'
                    files_to_add.append((path, remote_name))
                else:
                    with ux_utils.print_exception_no_traceback():
                        raise exceptions.StorageUploadError(
                            f'Local source path does not exist: {path}')
            # ``sync_bucket`` is already parallel internally (the HF SDK
            # uploads files within a folder concurrently). A small pool
            # here overlaps I/O between distinct source dirs.
            if dir_uploads:
                max_workers = min(len(dir_uploads), 4)
                with concurrent.futures.ThreadPoolExecutor(
                        max_workers=max_workers) as pool:
                    futures = [
                        pool.submit(self._api.sync_bucket,
                                    p,
                                    d,
                                    token=self._token,
                                    quiet=True) for p, d in dir_uploads
                    ]
                    for future in concurrent.futures.as_completed(futures):
                        future.result()
            if files_to_add:
                self._api.batch_bucket_files(self.name,
                                             add=files_to_add,
                                             token=self._token)
        logger.info(
            ux_utils.finishing_message(f'Storage synced: {sync_path}',
                                       log_path))

    def delete(self) -> None:
        if self.is_repo:
            # Repos are external resources; nothing to delete.
            return
        if self._bucket_sub_path is not None and not self.is_sky_managed:
            return self._delete_sub_path()
        try:
            self._api.delete_bucket(self.name,
                                    missing_ok=True,
                                    token=self._token)
        except Exception as e:  # pylint: disable=broad-except
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageBucketDeleteError(
                    f'Failed to delete HF bucket {self.name!r}: {e}') from e
        logger.info(f'{colorama.Fore.GREEN}Deleted HF bucket '
                    f'{self.name}.{colorama.Style.RESET_ALL}')

    def _delete_sub_path(self) -> None:
        assert self._bucket_sub_path is not None, 'bucket_sub_path is not set'
        assert not self.is_repo, 'sub-path delete is not supported for repos'
        sub_path = self._bucket_sub_path.rstrip('/')
        # Collect all files under the sub-path and delete them in one batch.
        try:
            entries = list(
                self._api.list_bucket_tree(self.name,
                                           prefix=sub_path,
                                           recursive=True,
                                           token=self._token))
            file_paths = [
                e.path for e in entries if getattr(e, 'type', 'file') == 'file'
            ]
            if file_paths:
                self._api.batch_bucket_files(self.name,
                                             delete=file_paths,
                                             token=self._token)
        except Exception as e:  # pylint: disable=broad-except
            with ux_utils.print_exception_no_traceback():
                raise exceptions.StorageBucketDeleteError(
                    f'Failed to delete objects under '
                    f'{self.name}/{sub_path}: {e}') from e
        logger.info(f'{colorama.Fore.GREEN}Deleted objects in HF bucket '
                    f'{self.name}/{sub_path}.{colorama.Style.RESET_ALL}')

    def get_handle(self) -> StorageHandle:
        return self.bucket

    def download_remote_dir(self, local_path: str) -> None:
        """Downloads the contents of the HF bucket/repo into ``local_path``.

        For buckets, uses ``sync_bucket``. For repos, uses
        ``snapshot_download``.
        """
        os.makedirs(os.path.expanduser(local_path), exist_ok=True)
        expanded = os.path.expanduser(local_path)
        if self.is_repo:
            # ``snapshot_download`` preserves repo-relative paths under
            # ``local_dir``. For a sub-path source we stage into a temp dir
            # and move only the sub-path contents so the caller receives
            # the contents (not a doubled ``<dest>/<sub_path>/...`` tree).
            repo_id = self.strip_repo_type_prefix(self._hf_id)
            if self._bucket_sub_path:
                sub_path = self._bucket_sub_path.rstrip('/')
                tmp_dir = tempfile.mkdtemp()
                try:
                    self._api.snapshot_download(
                        repo_id=repo_id,
                        repo_type=self._repo_type,
                        revision=self._revision,
                        local_dir=tmp_dir,
                        allow_patterns=[f'{sub_path}/*'],
                        token=self._token)
                    src_dir = os.path.join(tmp_dir, *sub_path.split('/'))
                    if os.path.isdir(src_dir):
                        for entry in os.listdir(src_dir):
                            shutil.move(os.path.join(src_dir, entry),
                                        os.path.join(expanded, entry))
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
            else:
                self._api.snapshot_download(repo_id=repo_id,
                                            repo_type=self._repo_type,
                                            revision=self._revision,
                                            local_dir=expanded,
                                            allow_patterns=None,
                                            token=self._token)
            return
        src = f'{huggingface.HF_BUCKETS_URL_PREFIX}{self.name}'
        if self._bucket_sub_path:
            src = f'{src}/{self._bucket_sub_path}'
        self._api.sync_bucket(src, expanded, token=self._token, quiet=True)

    def _download_file(self, remote_path: str, local_path: str) -> None:
        """Downloads a single file from the HF bucket/repo to ``local_path``."""
        if self.is_repo:
            self._api.hf_hub_download(
                repo_id=self.strip_repo_type_prefix(self._hf_id),
                repo_type=self._repo_type,
                revision=self._revision,
                filename=remote_path,
                local_dir=os.path.dirname(local_path) or '.',
                token=self._token)
            return
        # ``download_bucket_files`` accepts (remote_path, local_path) pairs.
        self._api.download_bucket_files(self.name,
                                        files=[(remote_path, local_path)],
                                        token=self._token)

    def _allow_patterns_for_sub_path(self) -> Optional[List[str]]:
        """Translates ``_bucket_sub_path`` into ``snapshot_download`` glob."""
        if not self._bucket_sub_path:
            return None
        return [f'{self._bucket_sub_path.rstrip("/")}/*']

    def mount_command(self,
                      mount_path: str,
                      read_only: bool = False,
                      hf_mount_args: Optional[List[str]] = None) -> str:
        """Returns a command to mount the HF bucket/repo at ``mount_path``.

        Uses the ``hf-mount`` NFS backend. The token file is expected to be
        available on the remote host (it is synced via
        ``huggingface.get_credential_file_mounts``).

        ``hf_mount_args`` are extra ``hf-mount`` flags (from
        ``config.mount.hf_mount_args``) forwarded verbatim to the daemon,
        e.g. ``--cache-dir`` / ``--cache-size`` / ``--advanced-writes``.
        """
        install_cmd = mounting_utils.get_hf_mount_install_cmd()
        mount_cmd = mounting_utils.get_hf_mount_cmd(
            hf_id=self._hf_id,
            mount_path=mount_path,
            _bucket_sub_path=self._bucket_sub_path,
            read_only=read_only,
            mode='repo' if self.is_repo else 'bucket',
            revision=self._revision,
            extra_args=hf_mount_args)
        version_check_cmd = mounting_utils.get_hf_mount_version_check_cmd()
        return mounting_utils.get_mounting_command(mount_path, install_cmd,
                                                   mount_cmd, version_check_cmd)

    def mount_cached_command(self,
                             mount_path: str,
                             config: Optional[MountCachedConfig] = None) -> str:
        """Returns a command to mount the HF bucket/repo with local caching.

        ``hf-mount`` already provides an on-disk chunk cache (configured via
        its own ``--cache-dir`` / ``--cache-size`` flags; not currently
        exposed), so this reuses :meth:`mount_command`. Of
        ``MountCachedConfig``'s fields, only ``read_only`` maps cleanly to
        ``hf-mount`` (as ``--read-only`` on bucket mounts; repo mounts are
        always read-only). The rclone-specific fields (``transfers``,
        ``buffer_size``, ``vfs_*``) have no ``hf-mount`` equivalent and are
        silently ignored.
        """
        read_only = bool(config.read_only) if config is not None else False
        return self.mount_command(mount_path, read_only=read_only)

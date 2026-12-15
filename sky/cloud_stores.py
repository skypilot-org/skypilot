"""Cloud object stores.

Currently, used for transferring data in bulk.  Thus, this module does not
offer file-level calls (e.g., open, reading, writing).

TODO:
* Better interface.
* Better implementation (e.g., fsspec, smart_open, using each cloud's SDK).
"""
import os
import shlex
import subprocess
import time
import urllib.parse

from sky import exceptions as sky_exceptions
from sky import sky_logging
from sky.adaptors import akave
from sky.adaptors import aws
from sky.adaptors import azure
from sky.adaptors import cloudflare
from sky.adaptors import coreweave
from sky.adaptors import huggingface
from sky.adaptors import ibm
from sky.adaptors import nebius
from sky.adaptors import oci
from sky.adaptors import oci_s3
from sky.adaptors import vastdata
from sky.clouds import gcp
from sky.data import data_utils
from sky.skylet import constants
from sky.utils import ux_utils

logger = sky_logging.init_logger(__name__)


class CloudStorage:
    """Interface for a cloud object store."""

    def is_directory(self, url: str) -> bool:
        """Returns whether 'url' is a directory.

        In cloud object stores, a "directory" refers to a regular object whose
        name is a prefix of other objects.
        """
        raise NotImplementedError

    def make_sync_dir_command(self, source: str, destination: str) -> str:
        """Makes a runnable bash command to sync a 'directory'."""
        raise NotImplementedError

    def make_sync_file_command(self, source: str, destination: str) -> str:
        """Makes a runnable bash command to sync a file."""
        raise NotImplementedError


class S3CloudStorage(CloudStorage):
    """AWS Cloud Storage."""

    # List of commands to install AWS CLI
    _GET_AWSCLI = [
        'awscli_path=$(which aws) || '
        f'{{ {constants.SKY_UV_PIP_CMD} install awscli && '
        f'awscli_path={constants.SKY_REMOTE_PYTHON_ENV}/bin/aws; }}',
    ]

    def is_directory(self, url: str) -> bool:
        """Returns whether S3 'url' is a directory.

        In cloud object stores, a "directory" refers to a regular object whose
        name is a prefix of other objects.
        """
        s3 = aws.resource('s3')
        bucket_name, path = data_utils.split_s3_path(url)
        bucket = s3.Bucket(bucket_name)

        num_objects = 0
        for obj in bucket.objects.filter(Prefix=path):
            num_objects += 1
            if obj.key == path:
                return False
            # If there are more than 1 object in filter, then it is a directory
            if num_objects == 3:
                return True

        # A directory with few or no items
        return True

    def make_sync_dir_command(self, source: str, destination: str) -> str:
        """Downloads using AWS CLI."""
        # AWS Sync by default uses 10 threads to upload files to the bucket.
        # To increase parallelism, modify max_concurrent_requests in your
        # aws config file (Default path: ~/.aws/config).
        download_via_awscli = (f'$awscli_path s3 sync --no-follow-symlinks '
                               f'{source} {destination}')

        all_commands = list(self._GET_AWSCLI)
        all_commands.append(download_via_awscli)
        return ' && '.join(all_commands)

    def make_sync_file_command(self, source: str, destination: str) -> str:
        """Downloads a file using AWS CLI."""
        download_via_awscli = (f'$awscli_path s3 cp {source} {destination}')

        all_commands = list(self._GET_AWSCLI)
        all_commands.append(download_via_awscli)
        return ' && '.join(all_commands)


class GcsCloudStorage(CloudStorage):
    """Google Cloud Storage."""

    # We use gsutil as a basic implementation.  One pro is that its -m
    # multi-threaded download is nice, which frees us from implementing
    # parellel workers on our end.
    # The gsutil command is part of the Google Cloud SDK, and we reuse
    # the installation logic here.
    _INSTALL_GSUTIL = gcp.GOOGLE_SDK_INSTALLATION_COMMAND

    @property
    def _gsutil_command(self):
        gsutil_alias, alias_gen = data_utils.get_gsutil_command()
        default_credential_path = (
            gcp.DEFAULT_GCP_APPLICATION_CREDENTIAL_PATH.replace(
                '~/', '$HOME/', 1))
        credential_type_command = ('python3 -c \'import json, sys; '
                                   'print(json.load(open(sys.argv[1], '
                                   'encoding="utf-8")).get("type", ""))\' '
                                   '"$credentials_file" 2> /dev/null || true')
        gsutil_with_auth = 'skypilot_gsutil_with_auth'
        return (
            f'{alias_gen}; '
            f'{gsutil_with_auth}() {{ '
            'local credentials_file='
            '"${GOOGLE_APPLICATION_CREDENTIALS:-'
            f'{default_credential_path}'
            '}"; '
            'local credential_type; '
            f'credential_type=$({credential_type_command}); '
            'if [[ "$credential_type" == "external_account" ]]; then '
            'export CLOUDSDK_CORE_PASS_CREDENTIALS_TO_GSUTIL=0; '
            f'{gsutil_alias} '
            '-o "Credentials:gs_external_account_file=$credentials_file" '
            '"$@"; '
            'else '
            # Explicitly activate service account. Unlike the gcp packages
            # and other GCP commands, gsutil does not automatically pick up
            # the default credential keys when it is a service account.
            'gcloud auth activate-service-account '
            '--key-file="$credentials_file" 2> /dev/null || true; '
            f'{gsutil_alias} "$@"; '
            'fi; '
            '}; '
            f'{gsutil_with_auth}')

    def is_directory(self, url: str) -> bool:
        """Returns whether 'url' is a directory.
        In cloud object stores, a "directory" refers to a regular object whose
        name is a prefix of other objects.
        """
        commands = [self._INSTALL_GSUTIL]
        commands.append(f'{self._gsutil_command} ls -d {shlex.quote(url)}')
        command = ' && '.join(commands)
        p = subprocess.run(command,
                           stdout=subprocess.PIPE,
                           shell=True,
                           check=True,
                           executable='/bin/bash')
        out = p.stdout.decode().strip()
        # Edge Case: Gcloud command is run for first time #437
        out = out.split('\n')[-1]
        # If <url> is a bucket root, then we only need `gsutil` to succeed
        # to make sure the bucket exists. It is already a directory.
        _, key = data_utils.split_gcs_path(url)
        if not key:
            return True
        # Otherwise, gsutil ls -d url will return:
        #   --> url.rstrip('/')          if url is not a directory
        #   --> url with an ending '/'   if url is a directory
        if not out.endswith('/'):
            assert out == url.rstrip('/'), (out, url)
            return False
        url = url if url.endswith('/') else (url + '/')
        assert out == url, (out, url)
        return True

    def make_sync_dir_command(self, source: str, destination: str) -> str:
        """Downloads a directory using gsutil."""
        download_via_gsutil = (f'{self._gsutil_command} '
                               f'rsync -e -r {source} {destination}')
        all_commands = [self._INSTALL_GSUTIL]
        all_commands.append(download_via_gsutil)
        return ' && '.join(all_commands)

    def make_sync_file_command(self, source: str, destination: str) -> str:
        """Downloads a file using gsutil."""
        download_via_gsutil = f'{self._gsutil_command} ' \
                              f'cp {source} {destination}'
        all_commands = [self._INSTALL_GSUTIL]
        all_commands.append(download_via_gsutil)
        return ' && '.join(all_commands)


class AzureBlobCloudStorage(CloudStorage):
    """Azure Blob Storage."""
    # AzCopy is utilized for downloading data from Azure Blob Storage
    # containers to remote systems due to its superior performance compared to
    # az-cli. While az-cli's `az storage blob sync` can synchronize data from
    # local to container, it lacks support to sync from container to remote
    # synchronization. Moreover, `az storage blob download-batch` in az-cli
    # does not leverage AzCopy's efficient multi-threaded capabilities, leading
    # to slower performance.
    #
    # AzCopy requires appending SAS tokens directly in commands, as it does not
    # support using STORAGE_ACCOUNT_KEY, unlike az-cli, which can generate
    # SAS tokens but lacks direct multi-threading support like AzCopy.
    # Hence, az-cli for SAS token generation is ran on the local machine and
    # AzCopy is installed at the remote machine for efficient data transfer
    # from containers to remote systems.
    # Note that on Azure instances, both az-cli and AzCopy are typically
    # pre-installed. And installing both would be used with AZ container is
    # used from non-Azure instances.

    _GET_AZCOPY = [
        'azcopy --version > /dev/null 2>&1 || '
        '(mkdir -p /usr/local/bin; '
        'ARCH=$(uname -m) && '
        'if [ "$ARCH" = "aarch64" ] || [ "$ARCH" = "arm64" ]; then '
        '  ARCH="arm64"; '
        'elif [ "$ARCH" = "x86_64" ]; then '
        '  ARCH="amd64"; '
        'fi && '
        'curl -fL https://github.com/Azure/azure-storage-azcopy/releases/download/v10.30.1/azcopy_linux_${ARCH}_10.30.1.tar.gz -o azcopy.tar.gz && '  # pylint: disable=line-too-long
        'sudo tar -xvzf azcopy.tar.gz --strip-components=1 -C /usr/local/bin --exclude=*.txt && '  # pylint: disable=line-too-long
        'sudo chmod +x /usr/local/bin/azcopy && '
        'rm azcopy.tar.gz)'
    ]

    def is_directory(self, url: str) -> bool:
        """Returns whether 'url' of the AZ Container is a directory.

        In cloud object stores, a "directory" refers to a regular object whose
        name is a prefix of other objects.

        Args:
            url: Endpoint url of the container/blob.

        Returns:
            True if the url is an endpoint of a directory and False if it
            is a blob(file).

        Raises:
            azure.core.exceptions.HttpResponseError: If the user's Azure
                Azure account does not have sufficient IAM role for the given
                storage account.
            StorageBucketGetError: Provided container name does not exist.
            TimeoutError: If unable to determine the container path status
                in time.
        """
        storage_account_name, container_name, path = data_utils.split_az_path(
            url)

        # If there are more, we need to check if it is a directory or a file.
        container_url = data_utils.AZURE_CONTAINER_URL.format(
            storage_account_name=storage_account_name,
            container_name=container_name)
        resource_group_name = azure.get_az_resource_group(storage_account_name)
        role_assignment_start = time.time()
        refresh_client = False
        role_assigned = False

        # 1. List blobs in the container_url to decide wether it is a directory
        # 2. If it fails due to permission issues, try to assign a permissive
        # role for the storage account to the current Azure account
        # 3. Wait for the role assignment to propagate and retry.
        while (time.time() - role_assignment_start <
               constants.WAIT_FOR_STORAGE_ACCOUNT_ROLE_ASSIGNMENT):
            container_client = data_utils.create_az_client(
                client_type='container',
                container_url=container_url,
                storage_account_name=storage_account_name,
                resource_group_name=resource_group_name,
                refresh_client=refresh_client)

            if not container_client.exists():
                with ux_utils.print_exception_no_traceback():
                    raise sky_exceptions.StorageBucketGetError(
                        f'The provided container {container_name!r} from the '
                        f'passed endpoint url {url!r} does not exist. Please '
                        'check if the name is correct.')

            # If there aren't more than just container name and storage account,
            # that's a directory.
            # Note: This must be ran after existence of the storage account is
            # checked while obtaining container client.
            if not path:
                return True

            num_objects = 0
            try:
                for blob in container_client.list_blobs(name_starts_with=path):
                    if blob.name == path:
                        return False
                    num_objects += 1
                    if num_objects > 1:
                        return True
                # A directory with few or no items
                return True
            except azure.exceptions().HttpResponseError as e:
                # Handle case where user lacks sufficient IAM role for
                # a private container in the same subscription. Attempt to
                # assign appropriate role to current user.
                if 'AuthorizationPermissionMismatch' in str(e):
                    if not role_assigned:
                        logger.info('Failed to list blobs in container '
                                    f'{container_url!r}. This implies '
                                    'insufficient IAM role for storage account'
                                    f' {storage_account_name!r}.')
                        azure.assign_storage_account_iam_role(
                            storage_account_name=storage_account_name,
                            resource_group_name=resource_group_name)
                        role_assigned = True
                        refresh_client = True
                    else:
                        logger.info(
                            'Waiting due to the propagation delay of IAM '
                            'role assignment to the storage account '
                            f'{storage_account_name!r}.')
                        time.sleep(
                            constants.RETRY_INTERVAL_AFTER_ROLE_ASSIGNMENT)
                    continue
                raise
        else:
            raise TimeoutError(
                'Failed to determine the container path status within '
                f'{constants.WAIT_FOR_STORAGE_ACCOUNT_ROLE_ASSIGNMENT}'
                'seconds.')

    def _get_azcopy_source(self, source: str, is_dir: bool) -> str:
        """Converts the source so it can be used as an argument for azcopy."""
        storage_account_name, container_name, blob_path = (
            data_utils.split_az_path(source))
        storage_account_key = data_utils.get_az_storage_account_key(
            storage_account_name)

        if storage_account_key is None:
            # public containers do not require SAS token for access
            sas_token = ''
        else:
            if is_dir:
                sas_token = azure.get_az_container_sas_token(
                    storage_account_name, storage_account_key, container_name)
            else:
                sas_token = azure.get_az_blob_sas_token(storage_account_name,
                                                        storage_account_key,
                                                        container_name,
                                                        blob_path)
        # "?" is a delimiter character used when SAS token is attached to the
        # container endpoint.
        # Reference: https://learn.microsoft.com/en-us/azure/ai-services/translator/document-translation/how-to-guides/create-sas-tokens?tabs=Containers # pylint: disable=line-too-long
        converted_source = f'{source}?{sas_token}' if sas_token else source

        return shlex.quote(converted_source)

    def make_sync_dir_command(self, source: str, destination: str) -> str:
        """Fetches a directory using AZCOPY from storage to remote instance."""
        source = self._get_azcopy_source(source, is_dir=True)
        # destination is guaranteed to not have '/' at the end of the string
        # by tasks.py::set_file_mounts(). It is necessary to add from this
        # method due to syntax of azcopy.
        destination = f'{destination}/'
        download_command = (f'azcopy sync {source} {destination} '
                            '--recursive --delete-destination=false')
        all_commands = list(self._GET_AZCOPY)
        all_commands.append(download_command)
        return ' && '.join(all_commands)

    def make_sync_file_command(self, source: str, destination: str) -> str:
        """Fetches a file using AZCOPY from storage to remote instance."""
        source = self._get_azcopy_source(source, is_dir=False)
        download_command = f'azcopy copy {source} {destination}'
        all_commands = list(self._GET_AZCOPY)
        all_commands.append(download_command)
        return ' && '.join(all_commands)


class R2CloudStorage(CloudStorage):
    """Cloudflare Cloud Storage."""

    # List of commands to install AWS CLI
    _GET_AWSCLI = [
        'aws --version >/dev/null 2>&1 || '
        f'{constants.SKY_UV_PIP_CMD} install awscli',
    ]

    def is_directory(self, url: str) -> bool:
        """Returns whether R2 'url' is a directory.

        In cloud object stores, a "directory" refers to a regular object whose
        name is a prefix of other objects.
        """
        r2 = cloudflare.resource('s3')
        bucket_name, path = data_utils.split_r2_path(url)
        bucket = r2.Bucket(bucket_name)

        num_objects = 0
        for obj in bucket.objects.filter(Prefix=path):
            num_objects += 1
            if obj.key == path:
                return False
            # If there are more than 1 object in filter, then it is a directory
            if num_objects == 3:
                return True

        # A directory with few or no items
        return True

    def make_sync_dir_command(self, source: str, destination: str) -> str:
        """Downloads using AWS CLI."""
        # AWS Sync by default uses 10 threads to upload files to the bucket.
        # To increase parallelism, modify max_concurrent_requests in your
        # aws config file (Default path: ~/.aws/config).
        endpoint_url = cloudflare.create_endpoint()
        if 'r2://' in source:
            source = source.replace('r2://', 's3://')
        download_via_awscli = ('AWS_SHARED_CREDENTIALS_FILE='
                               f'{cloudflare.R2_CREDENTIALS_PATH} '
                               f'{constants.SKY_REMOTE_PYTHON_ENV}/bin/aws s3 '
                               'sync --no-follow-symlinks '
                               f'{source} {destination} '
                               f'--endpoint {endpoint_url} '
                               f'--profile={cloudflare.R2_PROFILE_NAME}')

        all_commands = list(self._GET_AWSCLI)
        all_commands.append(download_via_awscli)
        return ' && '.join(all_commands)

    def make_sync_file_command(self, source: str, destination: str) -> str:
        """Downloads a file using AWS CLI."""
        endpoint_url = cloudflare.create_endpoint()
        if 'r2://' in source:
            source = source.replace('r2://', 's3://')
        download_via_awscli = ('AWS_SHARED_CREDENTIALS_FILE='
                               f'{cloudflare.R2_CREDENTIALS_PATH} '
                               f'{constants.SKY_REMOTE_PYTHON_ENV}/bin/aws s3 '
                               f'cp {source} {destination} '
                               f'--endpoint {endpoint_url} '
                               f'--profile={cloudflare.R2_PROFILE_NAME}')

        all_commands = list(self._GET_AWSCLI)
        all_commands.append(download_via_awscli)
        return ' && '.join(all_commands)


class IBMCosCloudStorage(CloudStorage):
    """IBM Cloud Storage."""
    # install rclone if package isn't already installed
    _GET_RCLONE = [
        'rclone version >/dev/null 2>&1 || '
        'curl https://rclone.org/install.sh | sudo bash',
    ]

    def is_directory(self, url: str) -> bool:
        """Returns whether IBM COS bucket's 'url' is a directory.

        In cloud object stores, a "directory" refers to a regular object whose
        name is a prefix of other objects.
        """

        bucket_name, path, region = data_utils.split_cos_path(url)
        s3 = ibm.get_cos_resource(region)
        bucket = s3.Bucket(bucket_name)

        num_objects = 0
        for obj in bucket.objects.filter(Prefix=path):
            num_objects += 1
            if obj.key == path:
                return False
            # If there are more than 1 object in filter, then it is a directory
            if num_objects == 3:
                return True

        # A directory with few or no items
        return True

    def _get_rclone_sync_command(self, source: str, destination: str):
        bucket_name, data_path, bucket_region = data_utils.split_cos_path(
            source)
        rclone_profile_name = (
            data_utils.Rclone.RcloneStores.IBM.get_profile_name(bucket_name))
        data_path_in_bucket = f'{bucket_name}{data_path}'
        rclone_config = data_utils.Rclone.RcloneStores.IBM.get_config(
            rclone_profile_name=rclone_profile_name, region=bucket_region)
        # configure_rclone stores bucket profile in remote cluster's rclone.conf
        configure_rclone = (
            f' mkdir -p {constants.RCLONE_CONFIG_DIR} &&'
            f' echo "{rclone_config}">> {constants.RCLONE_CONFIG_PATH}')
        download_via_rclone = (
            'rclone copy '
            f'{rclone_profile_name}:{data_path_in_bucket} {destination}')

        all_commands = list(self._GET_RCLONE)
        all_commands.append(configure_rclone)
        all_commands.append(download_via_rclone)
        return ' && '.join(all_commands)

    def make_sync_dir_command(self, source: str, destination: str) -> str:
        """Downloads a directory from 'source' bucket to remote vm
          at 'destination' using rclone."""
        return self._get_rclone_sync_command(source, destination)

    def make_sync_file_command(self, source: str, destination: str) -> str:
        """Downloads a file from 'source' bucket to remote vm
          at 'destination' using rclone."""

        # underlying rclone command is the same for dirs and files.
        return self.make_sync_dir_command(source, destination)


class OciCloudStorage(CloudStorage):
    """OCI Cloud Storage."""

    def is_directory(self, url: str) -> bool:
        """Returns whether OCI 'url' is a directory.
        In cloud object stores, a "directory" refers to a regular object whose
        name is a prefix of other objects.
        """
        bucket_name, path = data_utils.split_oci_path(url)

        client = oci.get_object_storage_client()
        namespace = client.get_namespace(
            compartment_id=oci.get_oci_config()['tenancy']).data

        objects = client.list_objects(namespace_name=namespace,
                                      bucket_name=bucket_name,
                                      prefix=path).data.objects

        if len(objects) == 0:
            # A directory with few or no items
            return True

        if len(objects) > 1:
            # A directory with more than 1 items
            return True

        object_name = objects[0].name
        if path.endswith(object_name):
            # An object path
            return False

        # A directory with only 1 item
        return True

    @oci.with_oci_env
    def make_sync_dir_command(self, source: str, destination: str) -> str:
        """Downloads using OCI CLI."""
        bucket_name, path = data_utils.split_oci_path(source)

        download_via_ocicli = (f'oci os object sync --no-follow-symlinks '
                               f'--bucket-name {bucket_name} '
                               f'--prefix "{path}" --dest-dir "{destination}"')

        return download_via_ocicli

    @oci.with_oci_env
    def make_sync_file_command(self, source: str, destination: str) -> str:
        """Downloads a file using OCI CLI."""
        bucket_name, path = data_utils.split_oci_path(source)
        filename = os.path.basename(path)
        destination = os.path.join(destination, filename)

        download_via_ocicli = (f'oci os object get --bucket-name {bucket_name} '
                               f'--name "{path}" --file "{destination}"')

        return download_via_ocicli


class OciS3CloudStorage(CloudStorage):
    """OCI Cloud Storage accessed via the S3-compatible API.

    Used in place of OciCloudStorage when the S3-compatible credential
    files are present (see sky.adaptors.oci_s3), so remote nodes only need
    the AWS CLI and the mounted credential files, not the OCI CLI or the
    native OCI credentials.
    """

    # List of commands to install AWS CLI
    _GET_AWSCLI = [
        'aws --version >/dev/null 2>&1 || '
        f'{constants.SKY_UV_PIP_CMD} install awscli',
    ]

    def is_directory(self, url: str) -> bool:
        """Returns whether OCI 'url' is a directory.

        In cloud object stores, a "directory" refers to a regular object
        whose name is a prefix of other objects.
        """
        oci_s3_resource = oci_s3.resource('s3')
        bucket_name, path = data_utils.split_oci_path(url)
        bucket = oci_s3_resource.Bucket(bucket_name)

        num_objects = 0
        for obj in bucket.objects.filter(Prefix=path):
            num_objects += 1
            if obj.key == path:
                return False
            # If there are more than 1 object in filter, then it is a directory
            if num_objects == 3:
                return True

        # A directory with few or no items
        return True

    def make_sync_dir_command(self, source: str, destination: str) -> str:
        """Downloads using AWS CLI."""
        # AWS Sync by default uses 10 threads to upload files to the bucket.
        # To increase parallelism, modify max_concurrent_requests in your
        # aws config file (Default path: ~/.oci/s3.config).
        assert 'oci://' in source, 'oci:// is not in source'
        source = source.replace('oci://', 's3://')
        download_via_awscli = (
            'AWS_SHARED_CREDENTIALS_FILE='
            f'{oci_s3.OCI_S3_CREDENTIALS_PATH} '
            f'AWS_CONFIG_FILE={oci_s3.OCI_S3_CONFIG_PATH} '
            # OCI rejects aws-chunked transfers; keep the
            # AWS CLI's checksum behavior off to match the
            # upload path and OCI's S3 SDK guidance.
            'AWS_REQUEST_CHECKSUM_CALCULATION=when_required '
            'AWS_RESPONSE_CHECKSUM_VALIDATION=when_required '
            f'{constants.SKY_REMOTE_PYTHON_ENV}/bin/aws s3 '
            'sync --no-follow-symlinks '
            f'{source} {destination} '
            f'--profile={oci_s3.OCI_S3_PROFILE_NAME}')

        all_commands = list(self._GET_AWSCLI)
        all_commands.append(download_via_awscli)
        return ' && '.join(all_commands)

    def make_sync_file_command(self, source: str, destination: str) -> str:
        """Downloads a file using AWS CLI."""
        assert 'oci://' in source, 'oci:// is not in source'
        source = source.replace('oci://', 's3://')
        download_via_awscli = (
            'AWS_SHARED_CREDENTIALS_FILE='
            f'{oci_s3.OCI_S3_CREDENTIALS_PATH} '
            f'AWS_CONFIG_FILE={oci_s3.OCI_S3_CONFIG_PATH} '
            # OCI rejects aws-chunked transfers; keep the
            # AWS CLI's checksum behavior off to match the
            # upload path and OCI's S3 SDK guidance.
            'AWS_REQUEST_CHECKSUM_CALCULATION=when_required '
            'AWS_RESPONSE_CHECKSUM_VALIDATION=when_required '
            f'{constants.SKY_REMOTE_PYTHON_ENV}/bin/aws s3 '
            f'cp {source} {destination} '
            f'--profile={oci_s3.OCI_S3_PROFILE_NAME}')

        all_commands = list(self._GET_AWSCLI)
        all_commands.append(download_via_awscli)
        return ' && '.join(all_commands)


class NebiusCloudStorage(CloudStorage):
    """Nebius Cloud Storage."""

    # List of commands to install AWS CLI
    _GET_AWSCLI = [
        'aws --version >/dev/null 2>&1 || '
        f'{constants.SKY_UV_PIP_CMD} install awscli',
    ]

    def is_directory(self, url: str) -> bool:
        """Returns whether nebius 'url' is a directory.

        In cloud object stores, a "directory" refers to a regular object whose
        name is a prefix of other objects.
        """
        nebius_s3 = nebius.resource('s3')
        bucket_name, path = data_utils.split_nebius_path(url)
        bucket = nebius_s3.Bucket(bucket_name)

        num_objects = 0
        for obj in bucket.objects.filter(Prefix=path):
            num_objects += 1
            if obj.key == path:
                return False
            # If there are more than 1 object in filter, then it is a directory
            if num_objects == 3:
                return True

        # A directory with few or no items
        return True

    def make_sync_dir_command(self, source: str, destination: str) -> str:
        """Downloads using AWS CLI."""
        # AWS Sync by default uses 10 threads to upload files to the bucket.
        # To increase parallelism, modify max_concurrent_requests in the
        # nebius profile (~/.nebius/s3.config, or else ~/.aws/config).
        assert 'nebius://' in source, 'nebius:// is not in source'
        source = source.replace('nebius://', 's3://')
        download_via_awscli = (f'{nebius.storage_credentials_env()}'
                               f'{constants.SKY_REMOTE_PYTHON_ENV}/bin/aws s3 '
                               'sync --no-follow-symlinks '
                               f'{source} {destination} '
                               f'--profile={nebius.NEBIUS_PROFILE_NAME}')

        all_commands = list(self._GET_AWSCLI)
        all_commands.append(download_via_awscli)
        return ' && '.join(all_commands)

    def make_sync_file_command(self, source: str, destination: str) -> str:
        """Downloads a file using AWS CLI."""
        assert 'nebius://' in source, 'nebius:// is not in source'
        source = source.replace('nebius://', 's3://')
        download_via_awscli = (f'{nebius.storage_credentials_env()}'
                               f'{constants.SKY_REMOTE_PYTHON_ENV}/bin/aws s3 '
                               f'cp {source} {destination} '
                               f'--profile={nebius.NEBIUS_PROFILE_NAME}')

        all_commands = list(self._GET_AWSCLI)
        all_commands.append(download_via_awscli)
        return ' && '.join(all_commands)


class CoreWeaveCloudStorage(CloudStorage):
    """CoreWeave Cloud Storage."""

    # List of commands to install AWS CLI
    _GET_AWSCLI = [
        'aws --version >/dev/null 2>&1 || '
        f'{constants.SKY_UV_PIP_CMD} install awscli',
    ]

    def is_directory(self, url: str) -> bool:
        """Checks if the coreweave object is a directory.

        In cloud object stores, a "directory" refers to a regular object whose
        name is a prefix of other objects.

        Args:
            url: coreweave object URL.
        """
        cw = coreweave.resource('s3')
        bucket_name, path = data_utils.split_coreweave_path(url)
        bucket = cw.Bucket(bucket_name)

        num_objects = 0
        for obj in bucket.objects.filter(Prefix=path):
            num_objects += 1
            if obj.key == path:
                return False
            # If there are more than 1 object in filter, then it is a directory
            if num_objects == 3:
                return True

        # A directory with few or no items
        return True

    def make_sync_dir_command(self, source: str, destination: str) -> str:
        """Downloads using AWS CLI."""
        # AWS Sync by default uses 10 threads to upload files to the bucket.
        # To increase parallelism, modify max_concurrent_requests in your
        # aws config file (Default path: ~/.coreweave/cw.config).
        assert 'cw://' in source, 'cw:// is not in source'
        source = source.replace('cw://', 's3://')
        download_via_awscli = (
            'AWS_SHARED_CREDENTIALS_FILE='
            f'{coreweave.COREWEAVE_CREDENTIALS_PATH} '
            f'AWS_CONFIG_FILE={coreweave.COREWEAVE_CONFIG_PATH} '
            f'{constants.SKY_REMOTE_PYTHON_ENV}/bin/aws s3 '
            'sync --no-follow-symlinks '
            f'{source} {destination} '
            f'--profile={coreweave.COREWEAVE_PROFILE_NAME}')

        all_commands = list(self._GET_AWSCLI)
        all_commands.append(download_via_awscli)
        return ' && '.join(all_commands)

    def make_sync_file_command(self, source: str, destination: str) -> str:
        """Downloads a file using AWS CLI."""
        assert 'cw://' in source, 'cw:// is not in source'
        source = source.replace('cw://', 's3://')
        download_via_awscli = (
            'AWS_SHARED_CREDENTIALS_FILE='
            f'{coreweave.COREWEAVE_CREDENTIALS_PATH} '
            f'AWS_CONFIG_FILE={coreweave.COREWEAVE_CONFIG_PATH} '
            f'{constants.SKY_REMOTE_PYTHON_ENV}/bin/aws s3 '
            f'cp {source} {destination} '
            f'--profile={coreweave.COREWEAVE_PROFILE_NAME}')

        all_commands = list(self._GET_AWSCLI)
        all_commands.append(download_via_awscli)
        return ' && '.join(all_commands)


class VastDataCloudStorage(CloudStorage):
    """VastData Cloud Storage (S3-compatible).

    Note: VastData (object storage) is a separate company from Vast.ai
    (GPU compute).
    """

    _GET_AWSCLI = [
        'aws --version >/dev/null 2>&1 || '
        f'{constants.SKY_UV_PIP_CMD} install awscli',
    ]

    def is_directory(self, url: str) -> bool:
        """Returns whether VastData 'url' is a directory."""
        vd_s3 = vastdata.resource('s3')
        bucket_name, path = data_utils.split_vastdata_path(url)
        bucket = vd_s3.Bucket(bucket_name)

        num_objects = 0
        for obj in bucket.objects.filter(Prefix=path):
            num_objects += 1
            if obj.key == path:
                return False
            if num_objects == 3:
                return True

        return True

    def make_sync_dir_command(self, source: str, destination: str) -> str:
        """Downloads using AWS CLI."""
        assert 'vastdata://' in source, 'vastdata:// is not in source'
        source = source.replace('vastdata://', 's3://')
        endpoint_url = vastdata.get_endpoint()
        download_via_awscli = (
            'AWS_SHARED_CREDENTIALS_FILE='
            f'{vastdata.VASTDATA_CREDENTIALS_PATH} '
            f'AWS_CONFIG_FILE={vastdata.VASTDATA_CONFIG_PATH} '
            f'{constants.SKY_REMOTE_PYTHON_ENV}/bin/aws s3 '
            'sync --no-follow-symlinks '
            f'{source} {destination} '
            f'--endpoint {endpoint_url} '
            f'--profile={vastdata.VASTDATA_PROFILE_NAME}')

        all_commands = list(self._GET_AWSCLI)
        all_commands.append(download_via_awscli)
        return ' && '.join(all_commands)

    def make_sync_file_command(self, source: str, destination: str) -> str:
        """Downloads a file using AWS CLI."""
        assert 'vastdata://' in source, 'vastdata:// is not in source'
        source = source.replace('vastdata://', 's3://')
        endpoint_url = vastdata.get_endpoint()
        download_via_awscli = (
            'AWS_SHARED_CREDENTIALS_FILE='
            f'{vastdata.VASTDATA_CREDENTIALS_PATH} '
            f'AWS_CONFIG_FILE={vastdata.VASTDATA_CONFIG_PATH} '
            f'{constants.SKY_REMOTE_PYTHON_ENV}/bin/aws s3 '
            f'cp {source} {destination} '
            f'--endpoint {endpoint_url} '
            f'--profile={vastdata.VASTDATA_PROFILE_NAME}')

        all_commands = list(self._GET_AWSCLI)
        all_commands.append(download_via_awscli)
        return ' && '.join(all_commands)


class AkaveCloudStorage(CloudStorage):
    """Akave Cloud Storage (S3-compatible)."""

    _GET_AWSCLI = [
        'aws --version >/dev/null 2>&1 || '
        f'{constants.SKY_UV_PIP_CMD} install awscli',
    ]

    def is_directory(self, url: str) -> bool:
        """Returns whether Akave 'url' is a directory."""
        akave_s3 = akave.resource('s3')
        bucket_name, path = data_utils.split_akave_path(url)
        bucket = akave_s3.Bucket(bucket_name)

        num_objects = 0
        for obj in bucket.objects.filter(Prefix=path):
            num_objects += 1
            if obj.key == path:
                return False
            if num_objects == 3:
                return True

        return True

    def make_sync_dir_command(self, source: str, destination: str) -> str:
        """Downloads using AWS CLI."""
        assert 'akave://' in source, 'akave:// is not in source'
        source = source.replace('akave://', 's3://')
        endpoint_url = akave.get_endpoint()
        download_via_awscli = ('AWS_SHARED_CREDENTIALS_FILE='
                               f'{akave.AKAVE_CREDENTIALS_PATH} '
                               f'AWS_CONFIG_FILE={akave.AKAVE_CONFIG_PATH} '
                               f'{constants.SKY_REMOTE_PYTHON_ENV}/bin/aws s3 '
                               'sync --no-follow-symlinks '
                               f'{source} {destination} '
                               f'--endpoint {endpoint_url} '
                               f'--profile={akave.AKAVE_PROFILE_NAME}')

        all_commands = list(self._GET_AWSCLI)
        all_commands.append(download_via_awscli)
        return ' && '.join(all_commands)

    def make_sync_file_command(self, source: str, destination: str) -> str:
        """Downloads a file using AWS CLI."""
        assert 'akave://' in source, 'akave:// is not in source'
        source = source.replace('akave://', 's3://')
        endpoint_url = akave.get_endpoint()
        download_via_awscli = ('AWS_SHARED_CREDENTIALS_FILE='
                               f'{akave.AKAVE_CREDENTIALS_PATH} '
                               f'AWS_CONFIG_FILE={akave.AKAVE_CONFIG_PATH} '
                               f'{constants.SKY_REMOTE_PYTHON_ENV}/bin/aws s3 '
                               f'cp {source} {destination} '
                               f'--endpoint {endpoint_url} '
                               f'--profile={akave.AKAVE_PROFILE_NAME}')

        all_commands = list(self._GET_AWSCLI)
        all_commands.append(download_via_awscli)
        return ' && '.join(all_commands)


class HFCloudStorage(CloudStorage):
    """Hugging Face Buckets and Hub repos."""

    # huggingface_hub>=1.5 needs click>=8.4, but the runtime's pinned
    # ray==2.9.3 crashes its CLI under click>=8.3 (ray-project/ray#56747), so
    # `ray status` fails and the cluster gets stuck in INIT. We use only the
    # huggingface_hub SDK (its `hf` CLI is the sole click user), so older click
    # is fine -- cap it with a uv override. Not the simpler forms because:
    #   - `install "huggingface_hub>=1.5" "click<8.3.0"` makes click a co-req
    #     conflicting with click>=8.4, so uv downgrades huggingface_hub instead.
    #   - installing huggingface_hub then a separate `install "click<8.3.0"`
    #     leaves click at 8.4.x between the commands, racing `ray status`.
    # An override caps click in one resolution (never installed at >=8.3) and
    # keeps huggingface_hub latest. uv's --overrides takes a file only.
    _HF_UV_OVERRIDE_FILE = '~/.sky/hf_uv_override.txt'
    _GET_HF_HUB = [
        'mkdir -p ~/.sky',
        # Write atomically + only if absent so parallel COPY syncs don't race.
        f'[ -f {_HF_UV_OVERRIDE_FILE} ] || '
        f'(tmpfile=$(mktemp {_HF_UV_OVERRIDE_FILE}.XXXXXX) && '
        f'printf "click<8.3.0\\n" > "$tmpfile" && '
        f'mv -f "$tmpfile" {_HF_UV_OVERRIDE_FILE})',
        f'{constants.SKY_UV_PIP_CMD} install '
        f'--overrides {_HF_UV_OVERRIDE_FILE} "huggingface_hub>=1.5"',
    ]
    _TOKEN_HELPER = """
token = os.environ.get('HF_TOKEN') or os.environ.get('HUGGING_FACE_HUB_TOKEN')
if not token:
    for candidate in ('~/.cache/huggingface/token', '~/.huggingface/token'):
        path = os.path.expanduser(candidate)
        if os.path.exists(path):
            with open(path, encoding='utf-8') as f:
                token = f.read().strip() or None
            if token:
                break
"""

    def is_directory(self, url: str) -> bool:
        if data_utils.is_hf_bucket_path(url):
            bucket_id, path = data_utils.split_hf_path(url)
            path = path.rstrip('/')
            if not path:
                return True
            entries = list(huggingface.api().list_bucket_tree(
                bucket_id,
                prefix=path,
                recursive=False,
                token=huggingface.get_token()))
            prefix = f'{path}/'
            for entry in entries:
                entry_path = getattr(entry, 'path', '').rstrip('/')
                if entry_path == path and getattr(entry, 'type',
                                                  'file') == 'file':
                    return False
                if entry_path.startswith(prefix):
                    return True
            return True

        repo_type, repo_id, revision, path = data_utils.split_hf_repo_path(url)
        path = path.rstrip('/')
        if not path:
            # Repo root is always a directory.
            return True
        # ``list_repo_tree(path_in_repo=path)`` lists the immediate children
        # of ``path`` when it is a directory and raises
        # ``EntryNotFoundError`` / HTTP 404 when it is a file (or doesn't
        # exist). This is much cheaper than ``repo_info(...).siblings`` for
        # large repos, which eagerly fetches metadata for every file.
        try:
            list(huggingface.api().list_repo_tree(
                repo_id=repo_id,
                repo_type=repo_type,
                revision=revision,
                path_in_repo=path,
                recursive=False,
                token=huggingface.get_token()))
            return True
        except Exception as e:  # pylint: disable=broad-except
            errors = huggingface.hf_hub_errors()
            not_found_types = tuple(cls for cls in (
                getattr(errors, 'EntryNotFoundError', None),
                getattr(errors, 'RepositoryNotFoundError', None),
            ) if cls is not None)
            status_code = getattr(getattr(e, 'response', None), 'status_code',
                                  None)
            if isinstance(e, not_found_types) or status_code == 404:
                return False
            raise

    @classmethod
    def _python_command(cls, code: str) -> str:
        python = f'{constants.SKY_REMOTE_PYTHON_ENV}/bin/python'
        return ' && '.join(cls._GET_HF_HUB +
                           [f'{python} -c {shlex.quote(code)}'])

    def make_sync_dir_command(self, source: str, destination: str) -> str:
        if data_utils.is_hf_bucket_path(source):
            code = '\n'.join([
                'import os',
                'from huggingface_hub import HfApi',
                self._TOKEN_HELPER,
                # SkyPilot hands us a wrapped destination like
                # ``~/.sky/file_mounts/...``. We invoke huggingface_hub
                # directly (no shell), so ``~`` must be expanded in Python.
                f'dest = os.path.expanduser({destination!r})',
                (f'HfApi().sync_bucket({source!r}, dest, '
                 'token=token, quiet=True)'),
            ])
            return self._python_command(code)

        repo_type, repo_id, revision, sub_path = data_utils.split_hf_repo_path(
            source)
        if sub_path:
            # ``snapshot_download`` preserves repo-relative paths under
            # ``local_dir``. Staging into a temp dir and moving only the
            # sub-path contents avoids producing ``<destination>/<sub_path>``
            # (which doubles when the destination is named after sub_path).
            sub_path_norm = sub_path.rstrip('/')
            allow_pattern = f'{sub_path_norm}/*'
            code = '\n'.join([
                'import os',
                'import shutil',
                'import tempfile',
                'from huggingface_hub import snapshot_download',
                self._TOKEN_HELPER,
                f'dest = os.path.expanduser({destination!r})',
                'os.makedirs(dest, exist_ok=True)',
                'tmp_dir = tempfile.mkdtemp()',
                'try:',
                (f'    snapshot_download(repo_id={repo_id!r}, '
                 f'repo_type={repo_type!r}, revision={revision!r}, '
                 f'local_dir=tmp_dir, allow_patterns=[{allow_pattern!r}], '
                 f'token=token)'),
                (f'    src = os.path.join(tmp_dir, *{sub_path_norm!r}'
                 f'.split("/"))'),
                '    if os.path.isdir(src):',
                '        for entry in os.listdir(src):',
                ('            shutil.move(os.path.join(src, entry), '
                 'os.path.join(dest, entry))'),
                'finally:',
                '    shutil.rmtree(tmp_dir, ignore_errors=True)',
            ])
        else:
            code = '\n'.join([
                'import os',
                'from huggingface_hub import snapshot_download',
                self._TOKEN_HELPER,
                f'dest = os.path.expanduser({destination!r})',
                (f'snapshot_download(repo_id={repo_id!r}, '
                 f'repo_type={repo_type!r}, revision={revision!r}, '
                 f'local_dir=dest, allow_patterns=None, '
                 f'token=token)'),
            ])
        return self._python_command(code)

    def make_sync_file_command(self, source: str, destination: str) -> str:
        if data_utils.is_hf_bucket_path(source):
            bucket_id, path = data_utils.split_hf_path(source)
            code = '\n'.join([
                'import os',
                'from huggingface_hub import HfApi',
                self._TOKEN_HELPER,
                f'dest = os.path.expanduser({destination!r})',
                (f'HfApi().download_bucket_files({bucket_id!r}, '
                 f'files=[({path!r}, dest)], raise_on_missing_files=True, '
                 f'token=token)'),
            ])
            return self._python_command(code)

        repo_type, repo_id, revision, path = data_utils.split_hf_repo_path(
            source)
        code = '\n'.join([
            'import os',
            'import shutil',
            'import tempfile',
            'from huggingface_hub import hf_hub_download',
            self._TOKEN_HELPER,
            f'dest = os.path.expanduser({destination!r})',
            'tmp_dir = tempfile.mkdtemp()',
            'try:',
            (f'    downloaded = hf_hub_download(repo_id={repo_id!r}, '
             f'repo_type={repo_type!r}, revision={revision!r}, '
             f'filename={path!r}, local_dir=tmp_dir, token=token)'),
            '    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)',
            '    shutil.copy2(downloaded, dest)',
            'finally:',
            '    shutil.rmtree(tmp_dir, ignore_errors=True)',
        ])
        return self._python_command(code)


def get_storage_from_path(url: str) -> CloudStorage:
    """Returns a CloudStorage by identifying the scheme:// in a URL."""
    result = urllib.parse.urlsplit(url)
    if result.scheme not in _REGISTRY:
        assert False, (f'Scheme {result.scheme} not found in'
                       f' supported storage ({_REGISTRY.keys()}); path {url}')
    if result.scheme == 'oci' and oci_s3.use_s3_api():
        return _OCI_S3_CLOUD_STORAGE
    return _REGISTRY[result.scheme]


# Serves oci:// instead of _REGISTRY['oci'] when the S3-compatible
# credential files are present (see get_storage_from_path).
_OCI_S3_CLOUD_STORAGE = OciS3CloudStorage()

# Maps bucket's URIs prefix(scheme) to its corresponding storage class
_REGISTRY = {
    'gs': GcsCloudStorage(),
    's3': S3CloudStorage(),
    'r2': R2CloudStorage(),
    'cos': IBMCosCloudStorage(),
    'oci': OciCloudStorage(),
    'nebius': NebiusCloudStorage(),
    'cw': CoreWeaveCloudStorage(),
    'vastdata': VastDataCloudStorage(),
    'akave': AkaveCloudStorage(),
    'hf': HFCloudStorage(),
    # TODO: This is a hack, as Azure URL starts with https://, we should
    # refactor the registry to be able to take regex, so that Azure blob can
    # be identified with `https://(.*?)\.blob\.core\.windows\.net`
    'https': AzureBlobCloudStorage()
}

.. _config-yaml:

Advanced Configuration
======================

You can pass **optional configuration** to SkyPilot in the ``~/.sky/config.yaml`` file (for :ref:`local API server <sky-api-server-local>`) or on your SkyPilot API server dashboard (for :ref:`remote API server <sky-api-server-remote>`) at ``http://<api-server-url>/dashboard/config``.

Configuration sources and overrides
-----------------------------------

SkyPilot allows you to set configuration globally in ``~/.sky/config.yaml`` (for :ref:`local API server <sky-api-server-local>`) or on the API server dashboard (for :ref:`remote API server <sky-api-server-remote>`) at ``http://<api-server-url>/dashboard/config``, in your project, or for specific jobs, providing flexibility in how you manage your configurations.

For example, you can have a :ref:`user configuration<config-client-user-config>` to apply globally to all projects, a :ref:`project configuration<config-client-project-config>` storing default values for all jobs in a project, and :ref:`Task YAML overrides<config-client-cli-flag>` for specific jobs.

Refer to :ref:`config-sources-and-overrides` for more details.

.. _config-yaml-syntax:

Syntax
------

For details about SkyServe controller and its customization, see :ref:`customizing-sky-serve-controller-resources`.

Below is the configuration syntax and some example values. See detailed explanations under each field.

.. parsed-literal::

  :ref:`api_server <config-yaml-api-server>`:
    :ref:`endpoint <config-yaml-api-server-endpoint>`: \http://xx.xx.xx.xx:8000
    :ref:`service_account_token <config-yaml-api-server-service-account-token>`: sky_xxx
    :ref:`requests_retention_hours <config-yaml-api-server-requests-gc-retention-hours>`: 24
    :ref:`logs_retention_hours <config-yaml-api-server-logs-retention-hours>`: 720
    :ref:`cluster_event_retention_hours <config-yaml-api-server-cluster-event-retention-hours>`: 720
    :ref:`cluster_debug_event_retention_hours <config-yaml-api-server-cluster-debug-event-retention-hours>`: 720
    :ref:`daemon_log_max_bytes <config-yaml-api-server-daemon-log-max-bytes>`: 134217728

  :ref:`allowed_clouds <config-yaml-allowed-clouds>`:
    - aws
    - gcp
    - kubernetes

  :ref:`jobs <config-yaml-jobs>`:
    :ref:`bucket <config-yaml-jobs-bucket>`: s3://my-bucket/
    :ref:`force_disable_cloud_bucket <config-yaml-jobs-force-disable-cloud-bucket>`: false
    :ref:`status_check <config-yaml-jobs-status-check>`:
      min_elapsed_seconds: 60
      min_retries: 5
      :ref:`network_check <config-yaml-jobs-status-check-network-check>`: true
    :ref:`max_launching_jobs_per_user <config-yaml-jobs-max-launching-jobs-per-user>`: 200
    :ref:`allow_event_callback <config-yaml-jobs-allow-event-callback>`: false
    controller:
      :ref:`resources <config-yaml-jobs-controller-resources>`:  # same spec as 'resources' in a task YAML
        infra: gcp/us-central1
        cpus: 4+  # number of vCPUs, max concurrent spot jobs = 2 * cpus
        disk_size: 100
      :ref:`autostop <config-yaml-jobs-controller-autostop>`:
        idle_minutes: 10
        down: false  # use with caution!
      :ref:`controller_logs_gc_retention_hours <config-yaml-jobs-controller-controller-logs-gc-retention-hours>`: 24 * 7
      :ref:`task_logs_gc_retention_hours <config-yaml-jobs-controller-task-logs-gc-retention-hours>`: 24 * 7
      :ref:`stream_task_logs_to_controller_log <config-yaml-jobs-controller-stream-task-logs-to-controller-log>`: true

  :ref:`docker <config-yaml-docker>`:
    :ref:`run_options <config-yaml-docker-run-options>`:
      - -v /var/run/docker.sock:/var/run/docker.sock
      - --shm-size=2g

  :ref:`nvidia_gpus <config-yaml-nvidia-gpus>`:
    :ref:`disable_ecc <config-yaml-nvidia-gpus-disable-ecc>`: false

  :ref:`admin_policy <config-yaml-admin-policy>`: my_package.SkyPilotPolicyV1

  :ref:`provision <config-yaml-provision>`:
    :ref:`ssh_timeout <config-yaml-provision-ssh-timeout>`: 10
    :ref:`install_conda <config-yaml-provision-install-conda>`: false
    :ref:`setup_command_timeout <config-yaml-provision-setup-command-timeout>`: 1800
    :ref:`file_mount_timeout <config-yaml-provision-file-mount-timeout>`: 600
    :ref:`health_check_timeout <config-yaml-provision-health-check-timeout>`: 5

  :ref:`kubernetes <config-yaml-kubernetes>`:
    :ref:`ports <config-yaml-kubernetes-ports>`: loadbalancer
    :ref:`remote_identity <config-yaml-kubernetes-remote-identity>`: my-k8s-service-account
    :ref:`allowed_contexts <config-yaml-kubernetes-allowed-contexts>`:
      - context1
      - context2
    :ref:`namespace <config-yaml-kubernetes-namespace>`: my-namespace
    :ref:`allowed_nodes <config-yaml-kubernetes-allowed-nodes>`:
      names:
        - gpu-node-01
    :ref:`custom_metadata <config-yaml-kubernetes-custom-metadata>`:
      labels:
        mylabel: myvalue
      annotations:
        myannotation: myvalue
    :ref:`provision_timeout <config-yaml-kubernetes-provision-timeout>`: 10
    :ref:`max_inline_command_length <config-yaml-kubernetes-max-inline-command-length>`: 32768
    :ref:`autoscaler <config-yaml-kubernetes-autoscaler>`: gke
    :ref:`pod_config <config-yaml-kubernetes-pod-config>`:
      metadata:
        labels:
          my-label: my-value
      spec:
        runtimeClassName: nvidia
    :ref:`enable_docker <config-yaml-kubernetes-enable-docker>`: true  # or ALL / BUILD
    :ref:`kueue <config-yaml-kubernetes-kueue>`:
      :ref:`local_queue_name <config-yaml-kubernetes-kueue-local-queue-name>`: skypilot-local-queue
    :ref:`kai <config-yaml-kubernetes-kai>`:
      :ref:`queue <config-yaml-kubernetes-kai-queue>`: team-queue
      :ref:`preemptibility <config-yaml-kubernetes-kai-preemptibility>`: preemptible
      :ref:`topology <config-yaml-kubernetes-kai-topology>`: fabric
      :ref:`preferred_topology_level <config-yaml-kubernetes-kai-preferred-topology-level>`: leaf
    :ref:`dws <config-yaml-kubernetes-dws>`:
      enabled: true
      max_run_duration: 10m
    :ref:`post_provision_runcmd <config-yaml-kubernetes-post-provision-runcmd>`:
      - echo "hello world!"
    :ref:`pricing <config-yaml-kubernetes-pricing>`:
      cpu: 0.05        # $/vCPU/hr
      memory: 0.01     # $/GB/hr
      accelerators:
        A100: 3.50     # $/accelerator/hr
    :ref:`apt_mirrors <config-yaml-kubernetes-apt-mirrors>`:
      - mirror.math.princeton.edu
      - mirrors.kernel.org
    :ref:`rdma <config-yaml-kubernetes-rdma>`:
      mode: sriov
      resource: nvidia.com/rdma-vf
      networks: default/rdma-vf
    :ref:`context_configs <config-yaml-kubernetes-context-configs>`:
      context1:
        pod_config:
          metadata:
            labels:
              my-label: my-value
        pricing:
          cpu: 0.08
      context2:
        remote_identity: my-k8s-service-account
      my-accel-cluster:
        :ref:`custom_gpu_resource_key <config-yaml-kubernetes-custom-gpu-resource-key>`: example.com/accel

  :ref:`ssh <config-yaml-ssh>`:
    # See :ref:`kubernetes.pod_config <config-yaml-kubernetes-pod-config>` for more details.
    pod_config: ...
    # See :ref:`kubernetes.provision_timeout <config-yaml-kubernetes-provision-timeout>` for more details.
    provision_timeout: ...
    # Specifying above fields but for a specific context.
    context_configs:
      node-pool-1:
        pod_config:
          metadata:
            labels:
              my-label: my-value
      node-pool-2:
        provision_timeout: 3600
    :ref:`allowed_node_pools <config-yaml-ssh-allowed-node-pools>`:
      - node-pool-1
      - node-pool-2

  :ref:`slurm <config-yaml-slurm>`:
    :ref:`allowed_clusters <config-yaml-slurm-allowed-clusters>`:
      - mycluster1
      - mycluster2
    :ref:`submit_as_user <config-yaml-slurm-submit-as-user>`: false
    :ref:`provision_timeout <config-yaml-slurm-provision-timeout>`: 120
    :ref:`poll_interval <config-yaml-slurm-poll-interval>`: 5
    :ref:`max_poll_interval <config-yaml-slurm-poll-interval>`: 60
    :ref:`pricing <config-yaml-slurm-pricing>`:
      cpu: 0.04        # $/vCPU/hr
      memory: 0.01     # $/GB/hr
      accelerators:
        V100: 2.50     # $/accelerator/hr
    :ref:`gpu_partition_map <config-yaml-slurm-gpu-partition-map>`:
      H100: h100-partition
    :ref:`cpu_partition <config-yaml-slurm-cpu-partition>`: cpu-batch
    :ref:`container_mounts <config-yaml-slurm-container-mounts>`:
      /datasets: /shared/datasets
    :ref:`quota <config-yaml-slurm-quota>`:
      queue: normal          # sbatch --qos
      account: pre-training  # sbatch --account
    :ref:`cluster_configs <config-yaml-slurm-cluster-configs>`:
      mycluster1:
        submit_as_user: true
        max_poll_interval: 300
        workdir: /mnt/lustre/$USER
        tmpdir: /local_scratch/sky
        pricing:
          cpu: 0.06
        gpu_partition_map:
          H100: h100-custom
        cpu_partition: cpu-only
        prometheus:
          url: http://prometheus.internal:9090
          filter:
            cluster: mycluster1-fleet

  :ref:`pbs <config-yaml-pbs>`:
    :ref:`allowed_clusters <config-yaml-pbs-allowed-clusters>`:
      - mycluster
    :ref:`provision_timeout <config-yaml-pbs-provision-timeout>`: 120
    :ref:`qsub_options <config-yaml-pbs-qsub-options>`:
      walltime: "8:00:00"
      A: my-account   # qsub -A
    :ref:`select_resources <config-yaml-pbs-select-resources>`:
      tmp_size: 400gb
    :ref:`place <config-yaml-pbs-place>`: scatter
    :ref:`gpu_resource <config-yaml-pbs-gpu-resource>`: ngpus
    :ref:`gpu_type_resource <config-yaml-pbs-gpu-resource>`: gpu_type
    :ref:`pricing <config-yaml-pbs-pricing>`:
      accelerators:
        A100: 3.50
    :ref:`cluster_configs <config-yaml-pbs-cluster-configs>`:
      mycluster:
        workdir: /scratch/$USER
        tmpdir: /local/$USER
        qsub_options:
          walltime: "24:00:00"
        queue_configs:
          gpuq:
            qsub_options:
              P: gpu-project
  :ref:`aws <config-yaml-aws>`:
    :ref:`labels <config-yaml-aws-labels>`:
      map-migrated: my-value
      Owner: user-unique-name
    :ref:`vpc_names <config-yaml-aws-vpc-names>`:
      - skypilot-vpc-1
      - skypilot-vpc-2
    :ref:`subnet_names <config-yaml-aws-subnet-names>`:
      - skypilot-subnet-1
      - skypilot-subnet-2
    :ref:`use_internal_ips <config-yaml-aws-use-internal-ips>`: true
    :ref:`use_ssm <config-yaml-aws-use-ssm>`: true
    :ref:`ssh_proxy_command <config-yaml-aws-ssh-proxy-command>`: ssh -W %h:%p user@host
    :ref:`security_group_name <config-yaml-aws-security-group-name>`: my-security-group
    :ref:`disk_encrypted <config-yaml-aws-disk-encrypted>`: false
    :ref:`ssh_user <config-yaml-aws-ssh-user>`: ubuntu
    :ref:`prioritize_reservations <config-yaml-aws-prioritize-reservations>`: false
    :ref:`specific_reservations <config-yaml-aws-specific-reservations>`:
      - cr-a1234567
    :ref:`remote_identity <config-yaml-aws-remote-identity>`: LOCAL_CREDENTIALS
    :ref:`post_provision_runcmd <config-yaml-aws-post-provision-runcmd>`:
      - echo "hello world!"
    :ref:`capabilities <config-yaml-aws-capabilities>`:
      - storage

  :ref:`gcp <config-yaml-gcp>`:
    :ref:`labels <config-yaml-gcp-labels>`:
      Owner: user-unique-name
      my-label: my-value
    :ref:`vpc_name <config-yaml-gcp-vpc-name>`: skypilot-vpc
    :ref:`subnet_names <config-yaml-gcp-subnet-names>`:
      - skypilot-subnet
    :ref:`use_internal_ips <config-yaml-gcp-use-internal-ips>`: true
    :ref:`force_enable_external_ips <config-yaml-gcp-force-enable-external-ips>`: true
    :ref:`ssh_proxy_command <config-yaml-gcp-ssh-proxy-command>`: ssh -W %h:%p user@host
    :ref:`prioritize_reservations <config-yaml-gcp-prioritize-reservations>`: false
    :ref:`specific_reservations <config-yaml-gcp-specific-reservations>`:
      - projects/my-project/reservations/my-reservation1
    :ref:`managed_instance_group <config-yaml-gcp-managed-instance-group>`:
      run_duration: 3600
      provision_timeout: 900
    :ref:`remote_identity <config-yaml-gcp-remote-identity>`: LOCAL_CREDENTIALS
    :ref:`enable_gvnic <config-yaml-gcp-enable-gvnic>`: false
    :ref:`enable_gpu_direct <config-yaml-gcp-enable-gpu-direct>`: false
    :ref:`placement_policy <config-yaml-gcp-placement-policy>`: compact
    :ref:`capabilities <config-yaml-gcp-capabilities>`:
      - storage

  :ref:`azure <config-yaml-azure>`:
    :ref:`resource_group_vm <config-yaml-azure-resource-group-vm>`: user-resource-group-name
    :ref:`storage_account <config-yaml-azure-storage-account>`: user-storage-account-name
    :ref:`remote_identity <config-yaml-azure-remote-identity>`: LOCAL_CREDENTIALS
    :ref:`vpc_name <config-yaml-azure-vpc-name>`: my-vnet
    :ref:`subnet_id <config-yaml-azure-subnet-id>`: /subscriptions/<sub-id>/resourceGroups/<rg>/providers/Microsoft.Network/virtualNetworks/my-vnet/subnets/my-subnet
    :ref:`use_internal_ips <config-yaml-azure-use-internal-ips>`: true
    :ref:`ssh_proxy_command <config-yaml-azure-ssh-proxy-command>`: ssh -W %h:%p user@host

  :ref:`oci <config-yaml-oci>`:
    region_configs:
      :ref:`default <config-yaml-oci>`:
        oci_config_profile: SKY_PROVISION_PROFILE
        compartment_ocid: ocid1.compartment.oc1..aaaaaaaahr7aicqtodxmcfor6pbqn3hvsngpftozyxzqw36gj4kh3w3kkj4q
        image_tag_general: skypilot:cpu-oraclelinux8
        image_tag_gpu: skypilot:gpu-oraclelinux8
      :ref:`ap-seoul-1 <config-yaml-oci>`:
        vcn_ocid: ocid1.vcn.oc1.ap-seoul-1.amaaaaaaak7gbriarkfs2ssus5mh347ktmi3xa72tadajep6asio3ubqgarq
        vcn_subnet: ocid1.subnet.oc1.ap-seoul-1.aaaaaaaa5c6wndifsij6yfyfehmi3tazn6mvhhiewqmajzcrlryurnl7nuja
      :ref:`us-ashburn-1 <config-yaml-oci>`:
        vcn_ocid: ocid1.vcn.oc1.ap-seoul-1.amaaaaaaak7gbriarkfs2ssus5mh347ktmi3xa72tadajep6asio3ubqgarq
        vcn_subnet: ocid1.subnet.oc1.iad.aaaaaaaafbj7i3aqc4ofjaapa5edakde6g4ea2yaslcsay32cthp7qo55pxa

  :ref:`nebius <config-yaml-nebius>`:
    region_configs:
      :ref:`eu-north1 <config-yaml-nebius>`:
        project_id: project-e00xxxxxxxxxxx
        subnet_id: vpcsubnet-e00xxxxxxxxxxx
        fabric: fabric-3
        filesystems:
        - filesystem_id: computefilesystem-e00xwrry01ysvykbhf
          mount_path: /mnt/fsnew
          attach_mode: READ_WRITE
      :ref:`eu-west1 <config-yaml-nebius>`:
        project_id: project-e01xxxxxxxxxxx
        fabric: fabric-5
    :ref:`use_internal_ips <config-yaml-nebius-use-internal-ips>`: true
    :ref:`use_static_ip_address <config-yaml-nebius-use-static-ip-address>`: true
    :ref:`disk_encrypted <config-yaml-nebius-disk-encrypted>`: true
    :ref:`ssh_proxy_command <config-yaml-nebius-ssh-proxy-command>`: ssh -W %h:%p user@host
    :ref:`tenant_id <config-yaml-nebius-tenant-id>`: tenant-1234567890
    :ref:`domain <config-yaml-nebius-domain>`: api.nebius.cloud:443
    :ref:`security_group_name <config-yaml-nebius-security-group-name>`: my-sg

  :ref:`vast <config-yaml-vast>`:
    :ref:`datacenter_only <config-yaml-vast-datacenter-only>`: true
    :ref:`create_instance_kwargs <config-yaml-vast-create-instance-kwargs>`:
      template_hash: f0e124f0e98bfbc2ecb05dc713009ee7
      env: "-e YOUR_CUSTOM=YOUR_VAL"

  :ref:`rbac <config-yaml-rbac>`:
    :ref:`default_role <config-yaml-rbac-default-role>`: user
    :ref:`allow_impersonation <config-yaml-rbac-allow-impersonation>`: false

  :ref:`db <config-yaml-db>`: postgresql://postgres@localhost/skypilot

  :ref:`logs <config-yaml-logs>`:
    :ref:`store <config-yaml-logs-store>`: gcp
    gcp:
      project_id: my-project-id

  :ref:`daemons <config-yaml-daemons>`:
    skypilot-status-refresh-daemon:
      log_level: DEBUG

  :ref:`dashboard <config-yaml-dashboard>`:
    :ref:`external_links <config-yaml-dashboard-external-links>`:
      - label: "Ray Dashboard"
        url: 'https://ray.internal.example.com/dashboard/${cluster_name}'
        scope: [cluster]

Fields
----------


.. _config-yaml-api-server:

``api_server``
~~~~~~~~~~~~~~~~~~~

Configure the SkyPilot API server.

.. _config-yaml-api-server-endpoint:

``api_server.endpoint``
~~~~~~~~~~~~~~~~~~~~~~~

Endpoint of the SkyPilot API server (optional).

This is used to connect to the SkyPilot API server.

Default: ``null`` (use the local endpoint, which will be started by SkyPilot automatically).

Example:

.. code-block:: yaml

  api_server:
    endpoint: http://xx.xx.xx.xx:8000

.. _config-yaml-api-server-service-account-token:

``api_server.service_account_token``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Service account token for the SkyPilot API server (optional). For more details, see :ref:`service-accounts`.

.. _config-yaml-api-server-requests-gc-retention-hours:

``api_server.requests_retention_hours``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Retention period for finished requests in hours (optional). Set to a negative value to disable requests GC.

Requests GC will remove request entries in `sky api status`, i.e., the logs and status of the requests. All the launched resources (clusters/jobs) will still be correctly running.

Default: ``24.0`` (1 day).

Example:

.. code-block:: yaml

  api_server:
    requests_retention_hours: -1 # Disable requests GC

.. _config-yaml-api-server-logs-retention-hours:

``api_server.logs_retention_hours``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Retention period in hours for the per-operation provision log directories under ``~/sky_logs/sky-*`` on the API server (optional). Set to a negative value to disable this GC.

Each launch/exec/provision creates a ``~/sky_logs/sky-<timestamp>`` directory holding server-side copies of ``provision.log``, ``setup-*.log``, ``run.log``, etc. (and each upload a ``~/sky_logs/file_uploads/*.log`` file). The GC daemon removes entries older than this period, except directories holding the provision log of an existing cluster, which are kept for as long as the cluster exists. The launched resources (clusters/jobs) are unaffected.

Default: ``720`` (30 days).

Example:

.. code-block:: yaml

  api_server:
    logs_retention_hours: -1 # Disable sky_logs provision dir GC

.. _config-yaml-api-server-cluster-event-retention-hours:

``api_server.cluster_event_retention_hours``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Retention period for cluster events in hours (optional). Set to a negative value to disable cluster event GC.

Cluster event GC will remove cluster event entries in `sky status -v`, i.e., the logs and status of the cluster events.

Default: ``720.0`` (30 days).

Example:

.. code-block:: yaml

  api_server:
    cluster_event_retention_hours: -1 # Disable all cluster event GC

.. _config-yaml-api-server-cluster-debug-event-retention-hours:

``api_server.cluster_debug_event_retention_hours``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Retention period for cluster events in hours (optional). Set to a negative value to disable cluster event GC.

Cluster event GC will remove debug cluster event entries in `sky status -v`, i.e., the logs and status of the cluster events.

Default: ``720.0`` (30 days).

Example:

.. code-block:: yaml

  api_server:
    cluster_debug_event_retention_hours: -1 # Disable all cluster event GC

.. _config-yaml-api-server-daemon-log-max-bytes:

``api_server.daemon_log_max_bytes``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Maximum size (in bytes) of a daemon log file before it is rotated (optional).

Daemon request logs (e.g., for the status refresh daemon) grow unbounded because daemon requests never finish and are not subject to request GC. When a daemon log exceeds this threshold, it is backed up to ``.log.1`` and then truncated. One backup is kept per daemon.

Set to ``0`` to disable truncation.

Default: ``134217728`` (128 MB).

Example:

.. code-block:: yaml

  api_server:
    daemon_log_max_bytes: 268435456 # 256 MB

.. _config-yaml-jobs:

``jobs``
~~~~~~~~

Custom managed jobs controller resources (optional).

These take effects only when a managed jobs controller does not already exist.

.. note::
  For :ref:`remote API servers <sky-api-server-remote>`, :ref:`consolidation mode <jobs-consolidation-mode>` is enabled by default, which means the API server manages jobs directly. In this mode, ``controller.resources`` and ``controller.autostop`` settings are ignored.

For more information about managed jobs, see :ref:`managed-jobs`.


.. _config-yaml-jobs-bucket:

``jobs.bucket``
~~~~~~~~~~~~~~~

Bucket to store managed jobs mount files and tmp files. Bucket must already exist.

Optional. If not set, SkyPilot will create a new bucket for each managed job launch.

Supported bucket types:

.. code-block:: yaml

  jobs:
    bucket: s3://my-bucket/
    # bucket: gs://my-bucket/
    # bucket: https://<azure_storage_account>.blob.core.windows.net/<container>
    # bucket: r2://my-bucket/
    # bucket: vastdata://my-bucket/
    # bucket: cos://<region>/<bucket>

.. _config-yaml-jobs-force-disable-cloud-bucket:

``jobs.force_disable_cloud_bucket``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Force-disable using a cloud bucket for storing intermediate job files (optional).

If set to ``true``, SkyPilot will not use cloud object storage as an intermediate storage for files for managed jobs, even if cloud storage is available.

Files will be uploaded directly to the jobs controller and downloaded on to the job nodes from there (two-hop trasnfer). Useful in environments where use of cloud buckets must be avoided.

Default: ``false``.

Example:

.. code-block:: yaml

  jobs:
    force_disable_cloud_bucket: true

.. _config-yaml-jobs-status-check:

``jobs.status_check``
~~~~~~~~~~~~~~~~~~~~~

Tune how long the managed jobs controller tolerates consecutive failures of its job-status check before treating the job as unhealthy and recovering it (which cancels the job and relaunches it).

A status check can fail for reasons that say nothing about whether the job is alive -- for example a transport error on the way to the cluster, or a provider API error while refreshing cluster status. The controller retries such failures, and recovers the job only once **both** of these budgets are exhausted:

- ``min_elapsed_seconds``: seconds elapsed since the first failure in the run.
- ``min_retries``: retries made since the first failure in the run.

Requiring both matters, because either alone is unreliable. A single status-check round can itself take longer than the time budget, since the cluster-status refresh performed before recovery does its own retried probes of the cluster; an elapsed-time-only budget can therefore be spent within the round that opened it, and the job is recovered without ever being retried. Conversely, a burst of failures that each return immediately can exhaust a retry-count-only budget within a couple of seconds, before a transient condition has had a chance to clear.

Raise either value if the controller reaches its clusters over a link that is known to be slow or intermittent, and you would rather wait than have a long-running job relaunched.

A successful status check ends the run and resets both budgets.

Defaults: ``min_elapsed_seconds: 60``, ``min_retries: 5``.

Example:

.. code-block:: yaml

  jobs:
    status_check:
      min_elapsed_seconds: 600
      min_retries: 10

.. _config-yaml-jobs-status-check-network-check:

``jobs.status_check.network_check``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Whether the managed jobs controller checks its own network connection before each status check of a job (optional).

The check sends an HTTPS ``HEAD`` request to ``https://8.8.8.8``, and to ``https://1.1.1.1`` if that fails. It does not use an HTTP proxy. If neither address answers, the controller assumes its own network is down, skips that status check and tries again about 15 seconds later, so that a network outage on the controller is not mistaken for a failed job. One successful check is shared by all jobs in a controller process for one status-check interval.

On a network that blocks outbound traffic to these addresses, the check always fails and the controller never checks its jobs: they show ``RUNNING`` after they finish, and preemptions and failures are not recovered. ``sky jobs pool status`` runs the same check and fails with ``Failed to refresh pools status due to network error``. Set this to ``false`` on such networks. The controller then checks job status directly, and ``sky jobs pool status`` skips the check. ``sky serve status`` still runs it.

With the check off, a status check that fails on a network error is handled like any other failed status check: the controller then asks the cloud provider for the cluster's status and checks that it can reach the cluster.

- If the provider cannot be reached either, as in an outage of the controller's own network, the controller retries within the ``min_elapsed_seconds`` and ``min_retries`` budgets above, and recovers the job once both are used up. If such outages are expected, raise the budgets as well.
- If the provider reports the cluster's nodes as running but the controller cannot reach the cluster, the controller treats the cluster as unhealthy and recovers the job right away. It does the same with the check on whenever the check succeeds.

Set this in the API server's config. It cannot be set from a client's config. The setting applies to jobs submitted after it is set. Jobs that are already running keep checking. To apply it to a job that is already running, cancel the job and submit it again.

Default: ``true``.

Example:

.. code-block:: yaml

  jobs:
    status_check:
      network_check: false

.. _config-yaml-jobs-max-launching-jobs-per-user:

``jobs.max_launching_jobs_per_user``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The most managed jobs a single user can have started but not yet running (optional).

The jobs controller only works on a limited number of jobs at a time (see :ref:`jobs-controller-sizing`), and it starts waiting jobs in priority order, then in submission order. A job keeps its place on the controller while it waits for resources, for example while its cluster's pods wait for quota or capacity. Without this limit, one user who submits many jobs that cannot run yet can fill every place, and everyone else's jobs wait even when there is capacity for them.

With this limit set, once a user has this many jobs that are starting, waiting for resources or recovering, the controller starts other users' jobs first. That user's next job starts as soon as one of theirs begins running, finishes or is cancelled. Submitting is not limited: further jobs stay ``PENDING``. Jobs in a :ref:`pool <pool>` are neither counted nor held back.

Several controller processes can start jobs at the same moment, so a user can briefly exceed the limit by up to the number of controller processes.

Default: unset (no limit). Changes require an API server restart to take effect.

Example:

.. code-block:: yaml

  jobs:
    max_launching_jobs_per_user: 200

.. _config-yaml-jobs-allow-event-callback:

``jobs.allow_event_callback``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Allow managed jobs to set the deprecated ``event_callback`` field (optional).

``event_callback`` is a shell script that the jobs controller runs whenever a managed job changes status. It is deprecated and will be removed in a future release. It is disabled by default: ``sky jobs launch`` rejects a job that sets it. When the jobs controller runs in the API server (:ref:`consolidation mode <jobs-consolidation-mode>`), jobs that were submitted before it was disabled skip their callbacks.

Set this to ``true`` in the API server's config to keep using ``event_callback``. It cannot be set from a client's config.

Unless locked down with an :ref:`admin policy <advanced-policy-config>`, this can allow users to run code on the API server pod.

Default: ``false``. Changes require an API server restart to take effect.

Example:

.. code-block:: yaml

  jobs:
    allow_event_callback: true

.. _config-yaml-jobs-controller:
.. _config-yaml-jobs-controller-consolidation-mode:

``jobs.controller.consolidation_mode``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Enable :ref:`consolidation mode <jobs-consolidation-mode>`, which will run the jobs controller within the API server, rather than on a :ref:`remote controller cluster <jobs-controller-remote>`. Don't enable unless you are using a remotely-deployed API server.

Default: when unset, automatically enabled for :ref:`remote API servers <sky-api-server-remote>`. Otherwise disabled. Changes require an API server restart to take effect.

Example:

.. code-block:: yaml

  jobs:
    controller:
      consolidation_mode: true
      # any specified resources will be ignored

.. _config-yaml-jobs-controller-resources:

``jobs.controller.resources``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Configure resources for the remote managed jobs controller. Ignored when :ref:`consolidation mode <jobs-consolidation-mode>` is active (the default for remote API servers); in that case, tune the API server's resources instead (see :ref:`sky-api-server-resources-tuning`).

For more details about tuning the jobs controller resources, see :ref:`jobs-controller-sizing`.

Example:

.. code-block:: yaml

  jobs:
    controller:
      resources:  # same spec as 'resources' in a task YAML
        # optionally set specific cloud/region
        infra: gcp/us-central1
        # default resources:
        cpus: 4+
        memory: 8x
        disk_size: 50

.. _config-yaml-jobs-controller-autostop:

``jobs.controller.autostop``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Configure :ref:`autostop <auto-stop>` for the remote managed jobs controller. Not applicable when :ref:`consolidation mode <jobs-consolidation-mode>` is active (the default for remote API servers), since the controller lifecycle is tied to the API server.

By default, the jobs controller is autostopped after 10 minutes, except on Kubernetes and RunPod, where it is not supported. The controller will be automatically restarted when a new job is launched.

If you want the controller to automatically terminate instead of autostopping, set ``down: true``. Use this with caution: ``down: true`` can leak clusters if SkyPilot crashes and all job logs will be lost when the controller is terminated.

Example:

.. code-block:: yaml

  jobs:
    controller:
      # Disable autostop.
      autostop: false

.. code-block:: yaml

  jobs:
    controller:
      # Enable autostop with custom config.
      autostop:
        # Default values:
        idle_minutes: 10  # Set time to idle autostop/autodown.
        down: false  # Terminate instead of stopping. Caution: setting this to true will cause logs to be lost and could lead to resource leaks if SkyPilot crashes.


.. _config-yaml-jobs-controller-controller-logs-gc-retention-hours:

``jobs.controller.controller_logs_gc_retention_hours``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Retention period for controller logs in hours (optional). Set to a negative
value to disable controller logs garbage collection.

Controller logs GC will automatically delete old controller logs from the
job controller to reclaim disk space.

Default: ``168`` (7 days).

Example:

.. code-block:: yaml

  jobs:
    controller:
      # Keep controller logs for 24 hours (1 day)
      controller_logs_gc_retention_hours: 24

.. code-block:: yaml

  jobs:
    controller:
      # Disable controller logs GC (keep all logs indefinitely)
      controller_logs_gc_retention_hours: -1


.. _config-yaml-jobs-controller-task-logs-gc-retention-hours:

``jobs.controller.task_logs_gc_retention_hours``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Retention period for task logs in hours (optional). Set to a negative value
to disable task logs garbage collection.

Task logs GC will automatically delete old task logs from the job controller
to reclaim disk space.

Default: ``168`` (7 days).

Example:

.. code-block:: yaml

  jobs:
    controller:
      # Keep task logs for 48 hours (2 days)
      task_logs_gc_retention_hours: 48

.. code-block:: yaml

  jobs:
    controller:
      # Disable task logs GC (keep all logs indefinitely)
      task_logs_gc_retention_hours: -1


.. _config-yaml-jobs-controller-stream-task-logs-to-controller-log:

``jobs.controller.stream_task_logs_to_controller_log``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Whether the jobs controller copies a finished task's log into the controller
log (optional).

When a task finishes, the controller downloads the task log from the job
cluster and, by default, also prints it into the controller log. Set to
``false`` to skip that copy: ``sky jobs logs <job_id>`` and the dashboard
still serve the downloaded task log, while ``sky jobs logs --controller``
shows only controller events. This avoids storing each task log twice when
logs are retained long-term.

Default: ``true``.

Example:

.. code-block:: yaml

  jobs:
    controller:
      stream_task_logs_to_controller_log: false


.. _config-yaml-allowed-clouds:

``allowed_clouds``
~~~~~~~~~~~~~~~~~~

Allow list for clouds to be used in ``sky check``.

This field is used to restrict the clouds that SkyPilot will check and use
when running ``sky check``. Any cloud already enabled but not specified here
will be disabled on the next ``sky check`` run.
If this field is not set, SkyPilot will check and use all supported clouds.

Default: ``null`` (use all supported clouds).

.. _config-yaml-docker:

``docker``
~~~~~~~~~~~~~~~~~~~~

Additional Docker run options (optional).

When ``image_id: docker:<docker_image>`` is used in a task YAML, additional
run options for starting the Docker container can be specified here.
These options will be passed directly as command line args to ``docker run``,
see: https://docs.docker.com/reference/cli/docker/container/run/

The following run options are applied by default and cannot be overridden:

- ``--net=host``
- ``--cap-add=SYS_ADMIN``
- ``--device=/dev/fuse``
- ``--security-opt=apparmor:unconfined``
- ``--runtime=nvidia # Applied if nvidia GPUs are detected on the host``

.. _config-yaml-docker-run-options:

``docker.run_options``
~~~~~~~~~~~~~~~~~~~~~~

This field can be useful for mounting volumes and other advanced Docker
configuration. You can specify a list of arguments or a string, where the
former will be combined into a single string with spaces. The following is
an example option for mounting the Docker socket and increasing the size of ``/dev/shm``:

Example:

.. code-block:: yaml

  docker:
    run_options:
      - -v /var/run/docker.sock:/var/run/docker.sock
      - --shm-size=2g

.. _config-yaml-nvidia-gpus:

``nvidia_gpus``
~~~~~~~~~~~~~~~~

.. _config-yaml-nvidia-gpus-disable-ecc:

``nvidia_gpus.disable_ecc``
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Disable ECC for NVIDIA GPUs (optional).

Set to true to disable ECC for NVIDIA GPUs during provisioning. This is
useful to improve the GPU performance in some cases (up to 30%
improvement). This will only be applied if a cluster is requested with
NVIDIA GPUs. This is best-effort -- not guaranteed to work on all clouds
e.g., RunPod and Kubernetes does not allow rebooting the node, though
RunPod has ECC disabled by default.

Note: this setting will cause a reboot during the first provisioning of
the cluster, which may take a few minutes.

Reference: `portal.nutanix.com/page/documents/kbs/details?targetId=kA00e000000LKjOCAW <https://portal.nutanix.com/page/documents/kbs/details?targetId=kA00e000000LKjOCAW>`_

Default: ``false``.

.. _config-yaml-admin-policy:

``admin_policy``
~~~~~~~~~~~~~~~~

Admin policy to be applied to all tasks (optional).

The policy class to be applied to all tasks, which can be used to validate
and mutate user requests.

This is useful for enforcing certain policies on all tasks, such as:

- Adding custom labels.
- Enforcing resource limits.
- Restricting cloud providers.
- Requiring spot instances.
- Setting autostop timeouts.

See :ref:`advanced-policy-config` for details.

Example:

.. code-block:: yaml

  admin_policy: my_package.SkyPilotPolicyV1

.. _config-yaml-provision:

``provision``
~~~~~~~~~~~~~

.. _config-yaml-provision-ssh-timeout:

``provision.ssh_timeout``
~~~~~~~~~~~~~~~~~~~~~~~~~

Timeout in seconds for SSH connection probing during provisioning (optional).

Cluster SSH connection is probed during provisioning to check if a cluster is up. This timeout
determines how long to wait for the connection to be established.

Default: ``10``.

.. _config-yaml-provision-install-conda:

``provision.install_conda``
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Whether to install conda on the remote cluster (optional).

When set to ``true``, SkyPilot installs conda on the cluster (if not already
present) and makes its ``base`` environment the default Python environment for
task commands. When ``false`` (the default), SkyPilot does not install conda;
task commands use the image's own Python. The SkyPilot runtime itself does not
depend on conda — it runs in a separate ``uv``-managed environment either way.

Default: ``false``.

Example:

.. code-block:: yaml

  provision:
    install_conda: true

.. note::

  The default SkyPilot Kubernetes images no longer bundle conda. If your tasks
  rely on a conda environment, either set ``install_conda: true`` or use a
  custom image that ships conda.

.. _config-yaml-provision-setup-command-timeout:

``provision.setup_command_timeout``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Timeout in seconds for each remote command SkyPilot runs while setting up its
runtime on a new cluster: setup commands, starting Ray, starting the skylet and
setting up logging (optional).

A command that exceeds the timeout is treated as failed, and the step is
retried. This keeps a stalled connection from hanging the launch forever. The
timeout bounds elapsed time, not progress, so set it well above how long
runtime setup legitimately takes on your nodes. Stopping a timed-out command
only stops SkyPilot's local client; the remote command may keep running while
the retry starts.

Set it to ``0`` or a negative value to disable the timeout.

Default: ``1800``.

.. _config-yaml-provision-file-mount-timeout:

``provision.file_mount_timeout``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Timeout in seconds for each remote operation of SkyPilot's internal file
mounts during runtime setup (optional).

The directory creation and the file sync are bounded separately, so one mount
can take up to twice this value. As with ``setup_command_timeout``, an operation
that exceeds it is treated as failed and retried.

Set it to ``0`` or a negative value to disable the timeout.

Default: ``600``.

Example:

.. code-block:: yaml

  provision:
    setup_command_timeout: 3600
    file_mount_timeout: 1200

.. _config-yaml-provision-health-check-timeout:

``provision.health_check_timeout``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

How long, in seconds, SkyPilot keeps retrying the health probe of a cluster's
head node after its first failure when refreshing the cluster's status
(optional). Retries run every second. If the probe still fails, the cluster is
marked ``INIT``, which a :ref:`managed job <managed-jobs>` treats as a
preemption. ``0`` disables retries.

Raise it if the head node is reached over a flaky link, e.g. SSH through
:ref:`aws.use_ssm <config-yaml-aws-use-ssm>`. If the retries take longer than
about 20 seconds, concurrent status refreshes of the cluster return its cached
status.

Default: ``5``.

Example:

.. code-block:: yaml

  provision:
    health_check_timeout: 30

.. _config-yaml-aws:

``aws``
~~~~~~~

Advanced AWS configuration (optional).

Apply to all new instances but not existing ones.

.. _config-yaml-aws-labels:

``aws.labels``
~~~~~~~~~~~~~~~

Tags to assign to all instances and buckets created by SkyPilot (optional).

Example use case: cost tracking by user/team/project.

Users should guarantee that these key-values are valid AWS tags, otherwise
errors from the cloud provider will be surfaced.

Example:

.. code-block:: yaml

  aws:
    labels:
      # (Example) AWS Migration Acceleration Program (MAP). This tag enables the
      # program's discounts.
      # Ref: https://docs.aws.amazon.com/mgn/latest/ug/map-program-tagging.html
      map-migrated: my-value
      # (Example) Useful for keeping track of who launched what.  An IAM role
      # can be restricted to operate on instances owned by a certain name.
      # Ref: https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_examples_ec2_tag-owner.html
      #
      # NOTE: SkyPilot by default assigns a "skypilot-user: <username>" tag to
      # all AWS/GCP/Azure instances launched by SkyPilot.
      Owner: user-unique-name
      # Other examples:
      my-tag: my-value



.. _config-yaml-aws-enforce-tags:

``aws.enforce_tags``
~~~~~~~~~~~~~~~~~~~~

Resource types whose tagging must not be given up (optional).

SkyPilot tags the EC2 instances it launches and the EBS volumes attached to
them. If the credentials in use are not allowed to tag volumes, the volume tags
are skipped with a warning and the cluster still comes up -- see
:ref:`cloud-permissions-aws`.

That is the right default for most deployments, but not for one that has to
*guarantee* tag coverage: a warning in a log is not an enforcement mechanism,
and a cluster that launches with untagged volumes may be out of compliance.
Listing ``volume`` here makes such a refusal fail the launch instead, naming
the missing permission.

Supported values are ``instance`` and ``volume``, lowercase. Instance tagging
is already required -- SkyPilot finds, stops and terminates a cluster by its
instance tags -- so listing ``instance`` only records that expectation.

Default: ``[]`` (tag volumes when permitted, warn when not).

Example:

.. code-block:: yaml

  aws:
    enforce_tags:
      - volume

.. _config-yaml-aws-vpc-names:

``aws.vpc_names``
~~~~~~~~~~~~~~~~~

VPCs to use in each region (optional).

If this is set, SkyPilot will attempt each VPC for failover in regions
that contain the attempted VPCs (provisioner automatically looks for such
regions). Regions without any matching VPCs will not be used to launch nodes.

It is possible to set either a ``string`` (one VPC), or a ``list`` (multiple
target VPCs).

Default: ``null`` (use the default VPC in each region).

.. _config-yaml-aws-subnet-names:

``aws.subnet_names``
~~~~~~~~~~~~~~~~~~~~

Subnet(s) to use in each region (optional).

If set, SkyPilot will only use the specified subnets when launching instances.
Subnets are matched by their ``Name`` tag. Multiple subnets can be specified
for failover across availability zones. The subnets must all belong to the
same VPC.

If ``vpc_names`` is also set, the specified subnets must belong to the
specified VPC. If ``vpc_names`` is not set, the VPC is automatically inferred
from the specified subnets.

It is possible to set either a ``string`` (one subnet name) or a ``list``
(multiple subnet names).

Default: ``null`` (automatically select subnets from the VPC).

Example:

.. code-block:: yaml

  aws:
    subnet_names:
      - skypilot-subnet-1
      - skypilot-subnet-2

.. _config-yaml-aws-use-internal-ips:

``aws.use_internal_ips``
~~~~~~~~~~~~~~~~~~~~~~~~

Should instances be assigned private IPs only? (optional).

Set to true to use private IPs to communicate between the local client and
any SkyPilot nodes. This requires the networking stack be properly set up.

When set to ``true``, SkyPilot will only use private subnets to launch nodes.
Private subnets are defined as those satisfying both of these properties:

  1. Subnets whose route tables have no routes to an internet gateway (IGW);

  2. Subnets that are configured to not assign public IPs by default
     (the ``map_public_ip_on_launch`` attribute is ``false``).

This flag is typically set together with ``vpc_names`` above and
``ssh_proxy_command`` or ``use_ssm`` below.

Default: ``false``.

.. _config-yaml-aws-use-ssm:

``aws.use_ssm``
~~~~~~~~~~~~~~~~

Use SSM to communicate with SkyPilot nodes. This flag is typically set together with ``vpc_names`` and
``use_internal_ips`` above. This is useful for launching clusters in private VPCs without public IPs, refer to :ref:`aws-ssm` for more details.

Default: ``false``.

.. _config-yaml-aws-ssh-proxy-command:

``aws.ssh_proxy_command``
~~~~~~~~~~~~~~~~~~~~~~~~~

SSH proxy command (optional).

Useful for using a jump server to communicate with SkyPilot nodes hosted
in private VPC/subnets without public IPs. Typically set together with
``vpc_names`` and ``use_internal_ips`` above.

If set, this is passed as the ``-o ProxyCommand`` option for any SSH
connections (including rsync) used to communicate between the local client
and any SkyPilot nodes. (This option is not used between SkyPilot nodes,
since they are behind the proxy / may not have such a proxy set up.)

Default: ``null``. This is an API server setting and cannot be overridden by
client, project, or task configuration.

Format 1:
  A string; the same proxy command is used for all regions.
Format 2:
  A dict mapping region names to region-specific proxy commands.
  NOTE: This restricts SkyPilot's search space for this cloud to only use
  the specified regions and not any other regions in this cloud.

Example:

.. code-block:: yaml

  aws:
    # Format 1
    ssh_proxy_command: ssh -W %h:%p -i ~/.ssh/sky-key -o StrictHostKeyChecking=no ec2-user@<jump server public ip>

    # Format 2
    ssh_proxy_command:
      us-east-1: ssh -W %h:%p -p 1234 -o StrictHostKeyChecking=no myself@my.us-east-1.proxy
      us-east-2: ssh -W %h:%p -i ~/.ssh/sky-key -o StrictHostKeyChecking=no ec2-user@<jump server public ip>

.. _config-yaml-aws-security-group-name:

``aws.security_group_name``
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Security group (optional).

Security group name to use for AWS instances. If not specified,
SkyPilot will use the default name for the security group: ``sky-sg-<hash>``

Note: please ensure the security group name specified exists in the
regions the instances are going to be launched or the AWS account has the
permission to create a security group.

Some example use cases are shown below. All fields are optional.

- ``<string>``: Apply the service account with the specified name to all instances.

- ``<list of single-element dict>``: A list of single-element dictionaries mapping
  from the cluster name (pattern) to the security group name to use. The matching
  of the cluster name is done in the same order as the list.

  NOTE: If none of the wildcard expressions in the dictionary match the cluster
  name, SkyPilot will use the default security group name as mentioned above:
  ``sky-sg-<hash>``. To specify your default, use ``*`` as the wildcard expression.

Example:

.. code-block:: yaml

  aws:
    # Format 1
    security_group_name: my-security-group

    # Format 2
    security_group_name:
      - my-cluster-name: my-security-group-1
      - sky-serve-controller-*: my-security-group-2
      - "*": my-default-security-group

.. _config-yaml-aws-disk-encrypted:

``aws.disk_encrypted``
~~~~~~~~~~~~~~~~~~~~~~

Encrypted boot disk (optional).

Set to ``true`` to encrypt the boot disk of all AWS instances launched by
SkyPilot. This is useful for compliance with data protection regulations.

Default: ``false``.

.. _config-yaml-aws-ssh-user:

``aws.ssh_user``
~~~~~~~~~~~~~~~~

SSH user (optional) for the SkyPilot nodes.

Default: ``ubuntu``.

.. _config-yaml-aws-prioritize-reservations:

``aws.prioritize_reservations``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Reserved capacity (optional).

Whether to prioritize capacity reservations (considered as 0 cost) in the
optimizer.

If you have capacity reservations in your AWS project:
Setting this to ``true`` guarantees the optimizer will pick any matching
reservation within all regions and AWS will auto consume your reservations
with instance match criteria to "open", and setting to ``false`` means
optimizer uses regular, non-zero pricing in optimization (if by chance any
matching reservation exists, AWS will still consume the reservation).

Note: this setting is default to ``false`` for performance reasons, as it can
take half a minute to retrieve the reservations from AWS when set to ``true``.

Default: ``false``.

.. _config-yaml-aws-specific-reservations:

``aws.specific_reservations``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The targeted capacity reservations (``CapacityReservationId``) to be
considered when provisioning clusters on AWS. SkyPilot will automatically
prioritize this reserved capacity (considered as zero cost) if the
requested resources matches the reservation.

Ref: https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-reservations-launch.html

Example:

.. code-block:: yaml

  aws:
    specific_reservations:
      - cr-a1234567
      - cr-b2345678

.. _config-yaml-aws-remote-identity:

``aws.remote_identity``
~~~~~~~~~~~~~~~~~~~~~~~

Identity to use for AWS instances (optional).

Supported values:

1. **LOCAL_CREDENTIALS**:
   The user's local credential files will be uploaded to AWS instances created by SkyPilot.
   These credentials are used for:

   - Accessing cloud resources (e.g., private buckets).
   - Launching new instances (e.g., for jobs/serve controllers).

2. **SERVICE_ACCOUNT**:
   Local credential files are **not** uploaded to AWS instances. Instead:
   - SkyPilot will auto-create and reuse a service account (IAM role) for AWS instances.

3. **NO_UPLOAD**:
   No credentials will be uploaded to instances.
   This is useful to avoid overriding any existing credentials that may already be automounted on the cluster.

4. **Customized service account (IAM role)**:
   Specify this as either a ``<string>`` or a ``<list of single-element dict>``:

   - **<string>**: Apply the service account with the specified name to all instances.
   - **<list of single-element dict>**: A list of single-element dictionaries mapping cluster names (patterns) to service account names.

     * Matching of cluster names is done in the same order as the list.
     * If no wildcard expression matches the cluster name, ``LOCAL_CREDENTIALS`` will be used.
     * To specify a default, use ``*`` as the wildcard expression.

---

**Caveats for SERVICE_ACCOUNT with multicloud users**

1. This setting only affects AWS instances.
   Local AWS credentials will still be uploaded to **non-AWS instances** (since those may need access to AWS resources).
   To fully disable credential uploads, set ``remote_identity: NO_UPLOAD``.

2. If the SkyPilot jobs/serve controller is on AWS:
   - Non-AWS managed jobs or non-AWS service replicas will fail to access AWS resources.
   - This occurs because the controllers won't have AWS credential files to assign to these non-AWS instances.

---

**With a remote API server**

The credential files uploaded are the API server's own, shared by all of its
users, so which ones reach clusters is the admin's choice:

- A user who is not an admin cannot upload a cloud's credential files that the
  API server's config does not (see the exceptions below), for example with
  ``LOCAL_CREDENTIALS`` where the server sets ``SERVICE_ACCOUNT``, or by
  overriding the server's ``NO_UPLOAD``. Such a value in their client config,
  task or admin policy output is refused, for clusters, managed jobs and
  services alike; set it in the API server's config instead. Users can still
  upload less, such as with ``NO_UPLOAD``.
- The same applies to ``remote_identity`` of GCP, Azure, Kubernetes and the
  other clouds that have it.
- ``NO_UPLOAD`` keeps a cloud's credentials off clusters on other clouds only
  as a plain value, not inside a list.

---

**Example configuration**

.. code-block:: yaml

  aws:
    # Format 1
    remote_identity: my-service-account-name

    # Format 2
    remote_identity:
      - my-cluster-name: my-service-account-1
      - sky-serve-controller-*: my-service-account-2
      - "*": my-default-service-account

.. _config-yaml-aws-post-provision-runcmd:

``aws.post_provision_runcmd``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Run commands during the instance initialization phase (optional).

This is executed through cloud-init's ``runcmd``, which is useful for doing any setup that must happen right after the instance starts, such as:

- Configuring system settings
- Installing certificates
- Installing packages

Each item can be either a string or a list.

Example:

.. code-block:: yaml

  aws:
    post_provision_runcmd:
      - echo "hello world!"
      - [ls, -l, /]

.. _config-yaml-aws-capabilities:

``aws.capabilities``
~~~~~~~~~~~~~~~~~~~~

Capabilities to enable for AWS. Used to enable specific features of AWS
(e.g. only use AWS for S3 but not for launching VMs)

Default: ``['compute', 'storage']``.

Example:

.. code-block:: yaml

  aws:
    capabilities:
      - storage

.. _config-yaml-gcp:

``gcp``
~~~~~~~

Advanced GCP configuration (optional).

Apply to all new instances but not existing ones.

.. _config-yaml-gcp-labels:

``gcp.labels``
~~~~~~~~~~~~~~~~

Labels to assign to all instances launched by SkyPilot (optional).

Example use case: cost tracking by user/team/project.

Users should guarantee that these key-values are valid GCP labels, otherwise
errors from the cloud provider will be surfaced.

Example:

.. code-block:: yaml

  gcp:
    labels:
      Owner: user-unique-name
      my-label: my-value

.. _config-yaml-gcp-vpc-name:

``gcp.vpc_name``
~~~~~~~~~~~~~~~~

VPC to use (optional).

Default: ``null``, which implies the following behavior: All existing
VPCs in the project are checked against the minimal recommended firewall
rules for SkyPilot to function. If any VPC satisfies these rules, it is
used. Otherwise, a new VPC named ``skypilot-vpc`` is automatically created
with the minimal recommended firewall rules and will be used.

If this field is set, SkyPilot will use the VPC with this name. The VPC must
have the :ref:`necessary firewall rules <gcp-minimum-firewall-rules>`. Useful
for when users want to manually set up a VPC and precisely control its
firewall rules. If no region restrictions are given, SkyPilot only
provisions in regions for which a subnet of this VPC exists. Errors are
thrown if VPC with this name is not found. The VPC does not get modified
in any way, except when opening ports (e.g., via ``resources.ports``) in
which case new firewall rules permitting public traffic to those ports
will be added.

By default, only VPCs from the current project are used.

.. code-block:: yaml

  gcp:
    vpc_name: my-vpc

To use a shared VPC from another GCP project, specify the name as ``<project ID>/<vpc name>``. For example:

.. code-block:: yaml

  gcp:
    vpc_name: my-project-123456/default

.. _config-yaml-gcp-subnet-names:

``gcp.subnet_names``
~~~~~~~~~~~~~~~~~~~~

Subnet(s) to use within the selected GCP VPC (optional).

If set, SkyPilot will only consider subnets whose names match the provided
string or list of strings. This can be used together with ``vpc_name`` to pick
one specific subnet inside a custom VPC. If ``vpc_name`` is not set, SkyPilot
will infer the VPC from the matching subnet. The matched subnets must belong to
the same VPC.

For shared VPCs, ``vpc_name`` must be set to ``<project ID>/<vpc name>`` when
using ``subnet_names``. The subnet-only inference path only searches the
current project and will not find subnets in a shared VPC host project.

When ``subnet_names`` is set, SkyPilot uses the selected VPC/subnet as-is.
Make sure the chosen VPC already has the
:ref:`necessary firewall rules <gcp-minimum-firewall-rules>`.

Because each GCP VM interface uses a single subnet, SkyPilot uses the first
matching subnet in the order provided.

Default: ``null`` (automatically select a subnet from the VPC).

Example:

.. code-block:: yaml

  gcp:
    vpc_name: my-vpc
    subnet_names:
      - train-subnet-a

.. _config-yaml-gcp-use-internal-ips:

``gcp.use_internal_ips``
~~~~~~~~~~~~~~~~~~~~~~~~

Should instances be assigned private IPs only? (optional).

Set to ``true`` to use private IPs to communicate between the local client and
any SkyPilot nodes. This requires the networking stack be properly set up.

This flag is typically set together with ``vpc_name`` above and
``ssh_proxy_command`` below.

Default: ``false``.

.. _config-yaml-gcp-force-enable-external-ips:

``gcp.force_enable_external_ips``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Should instances in a vpc where communicated with via internal IPs still
have an external IP? (optional).

Set to ``true`` to force VMs to be assigned an external IP even when
``vpc_name`` and ``use_internal_ips`` are set.

Default: ``false``.

.. _config-yaml-gcp-ssh-proxy-command:

``gcp.ssh_proxy_command``
~~~~~~~~~~~~~~~~~~~~~~~~~

SSH proxy command (optional).

Please refer to the :ref:`aws.ssh_proxy_command <config-yaml-aws-ssh-proxy-command>` section above for more details.

This is an API server setting and cannot be overridden by
client, project, or task configuration.

Format 1:
  A string; the same proxy command is used for all regions.
Format 2:
  A dict mapping region names to region-specific proxy commands.
  NOTE: This restricts SkyPilot's search space for this cloud to only use
  the specified regions and not any other regions in this cloud.

Example:

.. code-block:: yaml

  gcp:
    # Format 1
    ssh_proxy_command: ssh -W %h:%p -i ~/.ssh/sky-key -o StrictHostKeyChecking=no gcpuser@<jump server public ip>

    # Format 2
    ssh_proxy_command:
      us-central1: ssh -W %h:%p -p 1234 -o StrictHostKeyChecking=no myself@my.us-central1.proxy
      us-west1: ssh -W %h:%p -i ~/.ssh/sky-key -o StrictHostKeyChecking=no gcpuser@<jump server public ip>

.. _config-yaml-gcp-prioritize-reservations:

``gcp.prioritize_reservations``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Reserved capacity (optional).

Whether to prioritize reserved instance types/locations (considered as 0
cost) in the optimizer.

If you have "automatically consumed" reservations in your GCP project:
  - Setting this to ``true`` guarantees the optimizer will pick any matching
    reservation and GCP will auto consume your reservation, and setting to
    ``false`` means optimizer uses regular, non-zero pricing in optimization (if
    by chance any matching reservation exists, GCP still auto consumes the
    reservation).

If you have "specifically targeted" reservations (set by the ``specific_reservations`` field below):
  - This field will automatically be set to ``true``.

Note: this setting is default to ``false`` for performance reasons, as it can
take half a minute to retrieve the reservations from GCP when set to ``true``.

Default: ``false``.

.. _config-yaml-gcp-specific-reservations:

``gcp.specific_reservations``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The "specifically targeted" reservations to be considered when provisioning
clusters on GCP. SkyPilot will automatically prioritize this reserved
capacity (considered as zero cost) if the requested resources matches the
reservation.

Ref: https://cloud.google.com/compute/docs/instances/reservations-overview#consumption-type

Example:

.. code-block:: yaml

  gcp:
    specific_reservations:
      - projects/my-project/reservations/my-reservation1
      - projects/my-project/reservations/my-reservation2

.. _config-yaml-gcp-managed-instance-group:

``gcp.managed_instance_group``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Managed instance group / DWS (optional).

SkyPilot supports launching instances in a managed instance group (MIG)
which schedules the GPU instance creation through DWS, offering a better
availability. This feature is only applied when a resource request
contains GPU instances.

``run_duration``: Duration for a created instance to be kept alive (in seconds, required).
This is required for the DWS to work properly. After the specified duration,
the instance will be terminated.

``provision_timeout``: Timeout for provisioning an instance by DWS (in seconds, optional).
This timeout determines how long SkyPilot will wait for a managed instance
group to create the requested resources before giving up, deleting the MIG
and failing over to other locations. Larger timeouts may increase the chance
for getting a resource, but will block failover to go to other zones/regions/clouds.

Default: ``900``.

Example:

.. code-block:: yaml

  gcp:
    managed_instance_group:
      run_duration: 3600
      provision_timeout: 900

.. _config-yaml-gcp-remote-identity:

``gcp.remote_identity``
~~~~~~~~~~~~~~~~~~~~~~~

Identity to use for GCP instances (optional).

Please refer to the aws.remote_identity section above for more details.

Default: ``LOCAL_CREDENTIALS``.

.. _config-yaml-gcp-enable-gvnic:

``gcp.enable_gvnic``
~~~~~~~~~~~~~~~~~~~~

Enable gVNIC network interface (optional).

Set to true to enable gVNIC network interface for all GCP instances
launched by SkyPilot. This is useful for improving network performance.

Default: ``false``.

.. _config-yaml-gcp-enable-gpu-direct:

``gcp.enable_gpu_direct``
~~~~~~~~~~~~~~~~~~~~~~~~~

Enable GPUDirect-TCPX, a high-performance networking technology that establishes direct communication between GPUs and network interfaces for `a3-highgpu-8g` or `a3-edgegpu-8g` instances launched by SkyPilot. When enabled, this configuration automatically activates the gVNIC network interface for optimal performance.

Default: ``false``.

.. _config-yaml-gcp-placement-policy:

``gcp.placement_policy``
~~~~~~~~~~~~~~~~~~~~~~~~

Placement policy for GCP instances. This setting controls how instances are physically placed within a data center to optimize performance and resource utilization.

When `gcp.enable_gpu_direct` is enabled, the placement policy is automatically set to `compact` to ensure optimal communication performance. If `gcp.enable_gpu_direct` is disabled, no default placement policy is applied.

Refer to the `GCP documentation <https://cloud.google.com/compute/docs/instances/placement-policies-overview>`_ for more information on placement policies.

.. _config-yaml-gcp-capabilities:

``gcp.capabilities``
~~~~~~~~~~~~~~~~~~~~

Capabilities to enable for the GCP.

Used to enable specific features of GCP
(e.g. only use GCP for GCS but not for launching VMs)

Default: ``['compute', 'storage']``.

Example:

.. code-block:: yaml

  gcp:
    capabilities:
      - storage

.. _config-yaml-azure:

``azure``
~~~~~~~~~~~

Advanced Azure configuration (optional).

.. _config-yaml-azure-resource-group-vm:

``azure.resource_group_vm``
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Resource group for VM resources (optional).

Name of the resource group to use for VM resources. If not specified,
SkyPilot will create a new resource group with a default name.

.. _config-yaml-azure-storage-account:

``azure.storage_account``
~~~~~~~~~~~~~~~~~~~~~~~~~

Storage account name (optional).

Name of the storage account to use. If not specified, SkyPilot will
create a new storage account with a default name.

Example:

.. code-block:: yaml

  azure:
    resource_group_vm: user-resource-group-name
    storage_account: user-storage-account-name

.. _config-yaml-azure-remote-identity:

``azure.remote_identity``
~~~~~~~~~~~~~~~~~~~~~~~~~

Identity to use for Azure instances (optional).

Supported values:

1. **LOCAL_CREDENTIALS**:
   The user's local Azure credential files will be uploaded to instances created by SkyPilot.

2. **SERVICE_ACCOUNT**:
   SkyPilot will use the auto-created User-Assigned Managed Identity (MSI) on the VM.
   Local Azure credentials will not be uploaded. Requires
   ``Microsoft.Authorization/roleAssignments/write`` permission to create the MSI and
   its role assignment.

3. **NO_UPLOAD**:
   Do not upload any Azure credentials. The VM will still have the auto-created MSI attached.
   Requires ``Microsoft.Authorization/roleAssignments/write`` permission (same as
   SERVICE_ACCOUNT).

.. note::

   ``SERVICE_ACCOUNT`` prevents uploading local Azure credentials to Azure instances only.
   If you are using other clouds, local Azure credentials may still be uploaded to non-Azure
   instances (e.g., a GCP instance that needs to access Azure resources).
   ``NO_UPLOAD`` prevents uploading Azure credentials to any instance, regardless of the cloud.

4. **Custom managed identity name or resource ID**:
   Specify the name of an existing User-Assigned Managed Identity to use instead of the
   auto-created one. If a simple name is provided, SkyPilot will look for the identity in
   the same resource group and subscription. A full Azure resource ID can also be specified.
   This option does **not** require ``Microsoft.Authorization/roleAssignments/write``
   permission, since SkyPilot skips MSI and role assignment creation in the ARM template.

   Like AWS, you can use cluster-name pattern matching:

   .. code-block:: yaml

     azure:
       remote_identity:
         - my-cluster-*: my-managed-identity-1
         - sky-serve-controller-*: controller-identity
         - "*": default-identity

Default: ``LOCAL_CREDENTIALS``.

.. code-block:: yaml

  azure:
    # Format 1: Use auto-created MSI
    remote_identity: SERVICE_ACCOUNT

    # Format 2: Specify a custom managed identity by name
    remote_identity: my-managed-identity

    # Format 3: Specify a full resource ID
    remote_identity: /subscriptions/<sub-id>/resourceGroups/<rg>/providers/Microsoft.ManagedIdentity/userAssignedIdentities/<name>

.. _config-yaml-azure-labels:

``azure.labels``
~~~~~~~~~~~~~~~~

Custom labels to apply as tags to Azure VM instances (optional). Labels are key-value
pairs of strings. These are merged with SkyPilot's internal tags on each VM.

Users should guarantee that these key-values are valid Azure tags, otherwise
errors from the cloud provider will be surfaced.

.. code-block:: yaml

  azure:
    labels:
      team: ml-infra
      environment: production

.. _config-yaml-azure-vpc-name:

``azure.vpc_name``
~~~~~~~~~~~~~~~~~~

Name of an existing Azure Virtual Network (VNet) to use for the cluster (optional).

When specified, SkyPilot will use the existing VNet instead of creating new
networking resources. By default, it uses the first subnet returned by Azure;
set :ref:`subnet_id <config-yaml-azure-subnet-id>` to select a specific subnet.
If the subnet has an associated Network Security Group (NSG), it will be used;
otherwise, SkyPilot will create its own NSG.

This is useful for organizations that require instances to be launched in a pre-configured
VNet with specific network policies.

.. code-block:: yaml

  azure:
    vpc_name: my-existing-vnet

.. _config-yaml-azure-subnet-id:

``azure.subnet_id``
~~~~~~~~~~~~~~~~~~~

Full resource ID of an existing Azure subnet to use for the cluster (optional).
Requires ``azure.vpc_name``. The ID must match exactly one subnet in the resolved
VNet, ignoring case. If it does not match, provisioning fails rather than falling
back to another subnet. The selected subnet's NSG is used when present; otherwise,
SkyPilot creates an NSG.

This setting can also be overridden in a task's ``config.azure`` section.
When overriding ``vpc_name``, also set ``subnet_id`` if the global configuration
pins a subnet in a different VNet.

If omitted, SkyPilot uses the first subnet returned by Azure for a custom VNet,
or creates networking resources when no custom VNet is configured.

.. code-block:: yaml

  azure:
    vpc_name: my-existing-vnet
    subnet_id: /subscriptions/<sub-id>/resourceGroups/<rg>/providers/Microsoft.Network/virtualNetworks/my-existing-vnet/subnets/my-subnet

.. _config-yaml-azure-use-internal-ips:

``azure.use_internal_ips``
~~~~~~~~~~~~~~~~~~~~~~~~~~

If true, SkyPilot will not create public IP addresses for Azure instances and only use
private IPs (optional). Requires a network setup that allows SSH access to private IPs
(e.g., a VPN or ``ssh_proxy_command``).

This flag is typically set together with ``vpc_name`` above and
``ssh_proxy_command`` below.

Default: ``false``.

.. code-block:: yaml

  azure:
    use_internal_ips: true
    ssh_proxy_command: ssh -W %h:%p bastion-host

.. _config-yaml-azure-ssh-proxy-command:

``azure.ssh_proxy_command``
~~~~~~~~~~~~~~~~~~~~~~~~~~~

SSH proxy command (optional).

Please refer to the :ref:`aws.ssh_proxy_command <config-yaml-aws-ssh-proxy-command>` section above for more details.

This is an API server setting and cannot be overridden by
client, project, or task configuration.

Format 1:
  A string; the same proxy command is used for all regions.

Format 2:
  A dict mapping region name to a string proxy command per region.

.. code-block:: yaml

  azure:
    # Format 1
    ssh_proxy_command: ssh -W %h:%p -i ~/.ssh/sky-key -o StrictHostKeyChecking=no azureuser@<jump server public ip>

    # Format 2
    ssh_proxy_command:
      eastus: ssh -W %h:%p -p 1234 -o StrictHostKeyChecking=no myself@my.eastus.proxy
      westus2: ssh -W %h:%p -i ~/.ssh/sky-key -o StrictHostKeyChecking=no azureuser@<jump server public ip>

.. _config-yaml-kubernetes:

``kubernetes``
~~~~~~~~~~~~~~~

Advanced Kubernetes configuration (optional).

.. _config-yaml-kubernetes-ports:

``kubernetes.ports``
~~~~~~~~~~~~~~~~~~~~

Port configuration mode (optional).

Can be one of:

- ``loadbalancer``: Use LoadBalancer service to expose ports.
- ``nodeport``: Use NodePort service to expose ports.
- ``podip``: Use Pod IPs to expose ports. Cannot be accessed from outside the cluster.

Default: ``loadbalancer``.

.. _config-yaml-kubernetes-remote-identity:

``kubernetes.remote_identity``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Identity for the pods SkyPilot launches (optional).

One of:

- ``SERVICE_ACCOUNT`` (default): pods run as ``skypilot-service-account``,
  which SkyPilot creates and grants permissions.
- The name of your own service account: pods run as that account. SkyPilot
  creates nothing for it, and you own its permissions.
- ``LOCAL_CREDENTIALS``: like ``SERVICE_ACCOUNT``, and your local kubeconfig is
  also uploaded to the pods.
- ``NO_UPLOAD``: like ``SERVICE_ACCOUNT``, and your local kubeconfig is not
  uploaded. The pods still have the service account's token.
- ``NONE`` (case-insensitive, so ``none`` too): the pods get no Kubernetes
  identity: no token is mounted and no roles are granted. Autodown is not
  available. See :ref:`kubernetes-remote-identity-none`.

With a remote API server, a user who is not an admin cannot make the API
server's kubeconfig reach clusters that the server's own config does not send
it to, such as with ``LOCAL_CREDENTIALS`` or by overriding the server's
``NO_UPLOAD``. Such a value in their client config, task or admin policy
output is refused; set it in the API server's config instead. See
:ref:`aws.remote_identity <config-yaml-aws-remote-identity>` for the other
clouds.

.. _config-yaml-kubernetes-allowed-contexts:

``kubernetes.allowed_contexts``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

List of allowed Kubernetes contexts (optional).

List of context names that SkyPilot is allowed to use.

If you want all available contexts to be allowed, set it to 'all' like this:

.. code-block:: yaml

  kubernetes:
    allowed_contexts: all


You can also set ``SKYPILOT_ALLOW_ALL_KUBERNETES_CONTEXTS`` environment variable to ``"true"``
for the same effect. Configuration option overrides the environment variable if set.
With a remote API server, both ``kubernetes.allowed_contexts`` and this environment variable
are read from the server only; a client's config or environment value is ignored.

.. _config-yaml-kubernetes-namespace:

``kubernetes.namespace``
~~~~~~~~~~~~~~~~~~~~~~~~

Kubernetes namespace SkyPilot pods are launched into (optional).

If unset, SkyPilot uses the namespace from the active kubeconfig context (or
``default``), preserving the historical behavior. Setting this value lets you
target a specific namespace without modifying your kubeconfig.

.. code-block:: yaml

  kubernetes:
    namespace: my-namespace

You can also set this per-context using ``context_configs``:

.. code-block:: yaml

  kubernetes:
    context_configs:
      prod-cluster:
        namespace: prod-workloads
      dev-cluster:
        namespace: dev-workloads

When set, the namespace is used for both pod creation and resource discovery
(e.g., listing pods to count used resources), so quotas and visibility line up
with the chosen namespace.

A remote API server uses only the namespace in its own config, and ignores this
field, including the per-context form, in a client's local config.

For per-workspace overrides — e.g. sharing a single cluster context across
teams, with each team scoped to its own namespace — see
:ref:`Workspaces <workspaces>`.

.. _config-yaml-kubernetes-allowed-nodes:

``kubernetes.allowed_nodes``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Restrict which Kubernetes nodes SkyPilot can use within a cluster (optional).

This filters nodes from both resource discovery (e.g., ``sky gpus list``) and pod
scheduling. It is the node-level equivalent of ``allowed_contexts``.

All criteria are OR'd: a node is allowed if it matches **any** label key-value pair,
**any** name, or **any** IP address. If ``allowed_nodes`` is not set, all nodes in
the cluster are available.

.. code-block:: yaml

  kubernetes:
    allowed_nodes:
      # Label selectors: each key-value pair is OR'd.
      # A node matching pool=gpu OR team=research is allowed.
      label_selector:
        pool: gpu
        team: research
      # Explicit node names:
      names:
        - gpu-node-01
        - gpu-node-02
      # Explicit IPs (internal or external):
      ips:
        - 10.0.1.5
        - 10.0.1.6

You can also set this per-context using ``context_configs``:

.. code-block:: yaml

  kubernetes:
    context_configs:
      prod-cluster:
        allowed_nodes:
          label_selector:
            pool: production-gpu

.. note::

  When using only ``label_selector`` (no ``names`` or ``ips``), new nodes that
  match the labels are automatically eligible (autoscaler-friendly). When
  ``names`` or ``ips`` are configured, the allowed node set is resolved at
  pod creation time.

.. _config-yaml-kubernetes-custom-metadata:

``kubernetes.custom_metadata``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Custom metadata for Kubernetes resources (optional).

Custom labels and annotations to apply to all Kubernetes resources.

.. _config-yaml-kubernetes-max-inline-command-length:

``kubernetes.max_inline_command_length``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Largest command to inline into a ``kubectl exec``, in bytes of request URL
(optional).

``kubectl exec`` passes the command as query parameters, so a command SkyPilot
inlines travels in the request URL. Proxies in front of the Kubernetes API
(e.g. Cloudflare, nginx-ingress) cap request size well below the operating
system's command line limit and reject anything larger, sometimes without a
usable error. Above this many bytes SkyPilot writes the script to a file and
uploads it instead.

Lower this if your API server sits behind a proxy stricter than the default
assumes; the only cost of a lower value is an extra file upload per job
submission. The same key is available for SSH Node Pools under ``ssh``, keyed
by pool name without the ``ssh-`` prefix.

Default: ``32768`` (32 KB), about half of what Cloudflare-fronted endpoints and
nginx-ingress accept by default, leaving room for the path, the remaining query
parameters and the headers.

.. code-block:: yaml

    kubernetes:
      max_inline_command_length: 16384
      context_configs:
        my-strict-proxy-context:
          max_inline_command_length: 8192

.. _config-yaml-kubernetes-provision-timeout:

``kubernetes.provision_timeout``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Timeout for resource provisioning (optional).

Timeout in seconds to wait for pods to be scheduled (bound to a node) before
giving up and failing over. Set to ``-1`` to wait indefinitely.

Time spent waiting for queue admission does not count against this timeout:
while pods are held by a scheduling gate (e.g. Kueue admission when
:ref:`kubernetes.kueue.local_queue_name <config-yaml-kubernetes-kueue-local-queue-name>`
is set), the timeout clock only starts once the pods are admitted. The
admission wait itself is bounded by
:ref:`kubernetes.kueue.admission_timeout <config-yaml-kubernetes-kueue-admission-timeout>`
(default 24 hours).

If unset, the default is chosen based on the launch: ``10`` seconds for a
single node, scaled up by ``0.2`` seconds per additional node (capped at
``60`` seconds); ``1200`` seconds (capped at ``2400``) when GCP DWS flex
start is used; ``180`` seconds (capped at ``240``) when a ``ReadWriteMany``
PVC must be provisioned; and 24 hours when a Kueue local queue or a KAI
queue is configured.

Default: ``10``–``60`` seconds (see above).

.. _config-yaml-kubernetes-autoscaler:

``kubernetes.autoscaler``
~~~~~~~~~~~~~~~~~~~~~~~~~

Autoscaler type (optional).

Type of autoscaler used by the underlying Kubernetes cluster. Used to configure the GPU labels used by the pods submitted by SkyPilot.

Can be one of:

- ``gke``: Google Kubernetes Engine
- ``karpenter``: Karpenter
- ``coreweave``: `CoreWeave autoscaler <https://docs.coreweave.com/docs/products/cks/nodes/autoscaling>`_
- ``nebius``: `Nebius autoscaler <https://docs.nebius.com/kubernetes/node-groups/autoscaling>`_
- ``generic``: Generic autoscaler, assumes nodes are labelled with ``skypilot.co/accelerator``.

If you want to use the autoscaler, set :ref:`provision_timeout <config-yaml-kubernetes-provision-timeout>` to at least 600.

.. _config-yaml-kubernetes-pod-config:

``kubernetes.pod_config``
~~~~~~~~~~~~~~~~~~~~~~~~~

Pod configuration settings (optional).

Additional pod configuration settings to apply to all pods.

Example:

.. code-block:: yaml

  kubernetes:
    networking: portforward
    ports: loadbalancer
    remote_identity: my-k8s-service-account
    allowed_contexts:
      - context1
      - context2
    custom_metadata:
      labels:
        mylabel: myvalue
      annotations:
        myannotation: myvalue
    provision_timeout: 10
    autoscaler: gke
    set_pod_resource_limits: true  # or a multiplier like 1.5
    pod_config:
      metadata:
        labels:
          my-label: my-value
      spec:
        runtimeClassName: nvidia
        imagePullSecrets:
          - name: my-secret
        containers:
          - env:
              - name: HTTP_PROXY
                value: http://proxy-host:3128
            volumeMounts:
              - mountPath: /foo
                name: example-volume
                readOnly: true
        volumes:
          - name: example-volume
            hostPath:
                path: /tmp
                type: Directory
          - name: dshm
            emptyDir:
                medium: Memory
                sizeLimit: 3Gi

By default, SkyPilot automatically creates a single container named ``ray-node`` in the Pod. While you typically don't need to explicitly set the container name, if you do specify ``pod_config.spec.containers[0].name``, it must be set to ``ray-node``:

.. code-block:: yaml

  kubernetes:
    pod_config:
      spec:
        containers:
          - name: ray-node
            ...

.. _config-yaml-kubernetes-enable-docker:

``kubernetes.enable_docker``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Enable Docker inside SkyPilot pods (optional, default: disabled).

Set this to make the ``docker`` CLI available inside the pod. SkyPilot
automatically injects a sidecar container with the appropriate runtime and
installs the ``docker`` CLI and ``docker buildx`` plugin.

Accepted values:

- ``true`` or ``ALL`` — Full Docker access (build, push, and ``docker run``).
  Requires ``privileged: true`` permission on the cluster. On a SkyPilot API
  server this can only be enabled by an admin, in the server's own config; a
  task or client config cannot turn it on.
- ``BUILD`` — Build and push images only (via ``docker buildx build``). Does
  not require privileged permissions, so it stays settable per task.
- ``false`` (default) — Docker is not injected.

Simple form:

.. code-block:: yaml

   kubernetes:
     enable_docker: true   # or ALL / BUILD

Detailed form with a persistent cache volume:

.. code-block:: yaml

   kubernetes:
     enable_docker:
       mode: ALL            # or BUILD
       cache_volume: my-builder-cache  # SkyPilot volume name

This can also be set per-task in the task YAML's ``config`` field — ``BUILD``
anywhere, and ``true``/``ALL`` only where the server's own config already
enables it:

.. code-block:: yaml

   config:
     kubernetes:
       enable_docker: true

See :ref:`use-docker-in-pod` for a full guide.

.. _config-yaml-kubernetes-allow-task-escalations:

``kubernetes.allow_task_escalations``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Admin opt-in (optional, default: all off) that permits *specific*
privilege-escalating fields in a task's
:ref:`pod_config <config-yaml-kubernetes-pod-config>`. Without it, those
fields are rejected in task-supplied ``pod_config`` and may only be set in
the admin-managed server-global ``pod_config``.

This key is read from the API server's own config only — a task override or
a client config cannot set it. Every shape defaults to off, and every field
outside the named shapes (``nodeName``, host namespaces,
``serviceAccountName``, ``automountServiceAccountToken``, ...) stays
rejected.

.. code-block:: yaml

   kubernetes:
     allow_task_escalations:
       # runAsUser: 0, at the pod level or on any container.
       run_as_user_zero: true
       # privileged: true on any container. Also permits
       # allowPrivilegeEscalation, which Kubernetes treats as always true
       # for a privileged container.
       privileged: false
       # hostPath volumes whose path falls under one of these absolute
       # path prefixes (matching is on path boundaries: /etc/nccl covers
       # /etc/nccl/topo.xml but not /etc/nccl2). Such a volume must be
       # mounted readOnly — see writable_host_path_prefixes.
       host_path_prefixes:
         - /etc/nccl
       # Prefixes whose hostPath volumes may also be mounted read-write.
       # A writable prefix is equivalent to root on the node: a task with a
       # writable mount under an allowed prefix can plant a symlink there
       # for the next task (the PodSecurityPolicy allowedHostPaths
       # caveat), so read-write access is a separate, deliberate opt-in.
       writable_host_path_prefixes:
         - /mnt/data
       # Capabilities a task may add beyond the Pod Security Standards
       # baseline allow-list (names are case-insensitive).
       capabilities:
         - SYS_PTRACE
       # Audiences of projected serviceAccountToken volumes a task may
       # request — outbound identities such as GCP workload identity
       # federation. A projection with no audience targets the Kubernetes
       # API and is never permitted.
       service_account_token_audiences:
         - iam.googleapis.com/projects/.../providers/...

It can also be scoped to a single context via ``context_configs``. Per the
established Kubernetes config semantics, list values from a context are
appended to the global ones, while a boolean set in a context replaces the
global one.

Two boundaries worth knowing. Prefix matching is by spelling: the API
server cannot resolve symlinks on the target node (kubelet follows them at
mount time), so opting a prefix in is the admin vouching for that subtree —
the same trust the server-global ``pod_config`` hostPath already requires.
And the key is read from the server's *current* config, so a job whose
submit-time config predates the opt-in still picks it up on its next
retry; a jobs controller running on its own cluster cannot read the main
server's config, so jobs there need a resubmit after the opt-in.

.. _config-yaml-kubernetes-kueue:

``kubernetes.kueue``
~~~~~~~~~~~~~~~~~~~~~

Kueue configuration (optional).

.. _config-yaml-kubernetes-kueue-local-queue-name:

``kubernetes.kueue.local_queue_name``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Name of the `local queue <https://kueue.sigs.k8s.io/docs/concepts/local_queue/>`_ to use for SkyPilot jobs.

.. _config-yaml-kubernetes-kueue-admission-timeout:

``kubernetes.kueue.admission_timeout``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Timeout in seconds for queue admission (optional).

How long a launch may wait for pods held by a scheduling gate (e.g. Kueue
admission) to be admitted before failing. Time spent waiting for admission
does not count against
:ref:`kubernetes.provision_timeout <config-yaml-kubernetes-provision-timeout>`,
which starts once the pods are admitted. Set to ``-1`` to wait
indefinitely.

Default: ``86400`` (24 hours).

SkyServe replicas and pool workers are standing requests for capacity, so
when this field is not set they wait for admission indefinitely instead of
failing after 24 hours and re-entering the queue at the back. So do managed
jobs that set
:ref:`job.wait_for_scheduling_timeout <yaml-spec-job-wait-for-scheduling-timeout>`,
which bounds their wait instead. Set the field explicitly to bound their wait
as well.

.. _config-yaml-kubernetes-kai:

``kubernetes.kai``
~~~~~~~~~~~~~~~~~~

`KAI Scheduler <https://github.com/kai-scheduler/KAI-Scheduler>`_ configuration
(optional). See :ref:`kubernetes-example-kai`. Cannot be combined with
:ref:`kubernetes.kueue <config-yaml-kubernetes-kueue>`.

The time KAI keeps a cluster queued counts toward
:ref:`kubernetes.provision_timeout <config-yaml-kubernetes-provision-timeout>`.

.. _config-yaml-kubernetes-kai-queue:

``kubernetes.kai.queue``
~~~~~~~~~~~~~~~~~~~~~~~~

Name of the KAI ``Queue`` to submit clusters to. A queue set for a context in
a workspace always wins over a task's ``config.kubernetes.kai.queue``;
elsewhere, which one wins depends on where this one is set. See
:ref:`kubernetes-example-kai`.

.. _config-yaml-kubernetes-kai-preemptibility:

``kubernetes.kai.preemptibility``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``preemptible`` or ``non-preemptible`` (optional). If not set, KAI derives it
from the cluster's priority: below 100 is preemptible.

.. _config-yaml-kubernetes-kai-topology:

``kubernetes.kai.topology``
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Name of the KAI ``Topology`` to place the cluster's pods in (optional). Set it
with :ref:`required_topology_level <config-yaml-kubernetes-kai-required-topology-level>`,
:ref:`preferred_topology_level <config-yaml-kubernetes-kai-preferred-topology-level>`,
or both. See :ref:`kubernetes-example-kai`.

.. _config-yaml-kubernetes-kai-required-topology-level:

``kubernetes.kai.required_topology_level``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A level of the ``Topology``, by node label or alias (optional). All of the
cluster's pods must land in one domain at this level, and the cluster stays
queued until one has room, including when no domain at this level is large
enough.

.. _config-yaml-kubernetes-kai-preferred-topology-level:

``kubernetes.kai.preferred_topology_level``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A level of the ``Topology``, by node label or alias, at or below the required
level (optional). KAI places the pods in one domain at this level if it can,
and otherwise in one at the lowest broader level that has room.

.. _config-yaml-kubernetes-dws:

``kubernetes.dws``
~~~~~~~~~~~~~~~~~~

GKE DWS configuration (optional).

Refer to :ref:`Using DWS on GKE <dws-on-gke>` for more details.

``kubernetes.dws.enabled``
~~~~~~~~~~~~~~~~~~~~~~~~~~

Whether to enable DWS (optional).

When ``enabled: true``, SkyPilot will automatically use DWS with flex-start mode. If ``kubernetes.kueue.local_queue_name`` is set, it will use flex-start with queued provisioning mode.

Default: ``false``.

``kubernetes.dws.max_run_duration``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Maximum runtime of a node (optional), only used in ``flex-start-queued-provisioning`` mode.

Default: ``null``.

Example:

.. code-block:: yaml

  kubernetes:
    dws:
      enabled: true
      max_run_duration: 10m

.. _config-yaml-kubernetes-post-provision-runcmd:

``kubernetes.post_provision_runcmd``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Run commands during the instance initialization phase (optional).

This is executed before any of the SkyPilot runtime setup commands, which is useful for doing any setup that must happen right after the instance starts, such as:

- Configuring system settings
- Installing certificates

Each item is a string.

Example:

.. code-block:: yaml

  kubernetes:
    post_provision_runcmd:
      - echo "hello world!"

.. _config-yaml-kubernetes-set-pod-resource-limits:

``kubernetes.set_pod_resource_limits``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Set pod CPU/memory limits relative to requests (optional).

This is useful for Kubernetes clusters that require resource limits to be set
(e.g., for LimitRange enforcement, resource quotas, or cluster policies).

Can be one of:

- ``false`` (default): Do not set CPU/memory limits (only requests are set).
- ``true``: Set limits equal to requests (multiplier of 1).
- A positive number: Set limits to requests multiplied by this value (e.g., ``1.5`` for 50% headroom).

Default: ``false``.

Example:

.. code-block:: yaml

  kubernetes:
    # Set limits equal to requests
    set_pod_resource_limits: true

.. code-block:: yaml

  kubernetes:
    # Set limits to 1.5x requests (50% headroom)
    set_pod_resource_limits: 1.5

This can also be configured per-context using ``context_configs``:

.. code-block:: yaml

  kubernetes:
    context_configs:
      prod-cluster:
        set_pod_resource_limits: 2.0

.. _config-yaml-kubernetes-custom-gpu-resource-key:

``kubernetes.custom_gpu_resource_key``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The extended resource a cluster's accelerators are advertised under, when it is
not one SkyPilot detects (``nvidia.com/gpu``, ``amd.com/gpu``) (optional).

Use it for accelerators whose device plugin advertises its own resource, e.g.
``example.com/accel: 2`` in a node's capacity. SkyPilot then counts, requests
and tolerates that resource instead of the detected GPU key, and names each
node's accelerator by its ``skypilot.co/accelerator`` label (a node labeled
``skypilot.co/accelerator: accel`` serves ``--gpus accel:1``).

Set it per context with ``context_configs``, so other contexts on the same API
server keep detecting their GPUs. Set it in the API server's config, not per
workspace: the key describes the cluster, not who uses it.

If it is set at the top level, a GPU cluster can set ``nvidia.com/gpu`` or
``amd.com/gpu`` for its own context to keep its GPUs. ``google.com/tpu``,
``aws.amazon.com/neuron`` and NVIDIA MIG profiles (``nvidia.com/mig-*``) are
not allowed.

Default: none (the ``CUSTOM_GPU_RESOURCE_KEY`` environment variable of the API
server, if set, applies to every context).

Example:

.. code-block:: yaml

  kubernetes:
    context_configs:
      my-accel-cluster:
        custom_gpu_resource_key: example.com/accel

.. _config-yaml-kubernetes-pricing:

``kubernetes.pricing``
~~~~~~~~~~~~~~~~~~~~~~

Hourly pricing rates for Kubernetes virtual instance types (optional).

By default, Kubernetes instance types report a cost of ``$0.00`` because
SkyPilot has no way to know the true cost of on-prem or self-managed clusters.
Use this field to supply hourly rates so that ``sky launch``, ``sky status``,
and ``sky gpus list`` display meaningful cost estimates.

Pricing uses two mutually exclusive tiers:

- **CPU-only instances** (no accelerator): cost is
  ``cpus * cpu_rate + memory * mem_rate``.
- **Accelerator instances**: cost is ``accel_count * accel_rate``.
  The ``cpu`` and ``memory`` rates are ignored because accelerator pricing is
  all-in per device.  If the accelerator is not listed in the config, the cost
  is ``$0.00``.

Fields:

``cpu``
    Cost per vCPU per hour (e.g., ``0.05``).  Only used for CPU-only instances.

``memory``
    Cost per GB of memory per hour (e.g., ``0.01``).  Only used for CPU-only
    instances.

``accelerators``
    A mapping of accelerator name to **all-in** cost per accelerator per hour
    (e.g., ``A100: 3.50``).  CPU and memory costs are included in this rate.

All fields are optional; unset fields contribute ``$0.00`` to the total.

Default: not set (all costs report as $0.00).

Example:

.. code-block:: yaml

  kubernetes:
    pricing:
      cpu: 0.05
      memory: 0.01
      accelerators:
        A100: 3.50
        H100: 5.00

Pricing can also be set per-context using :ref:`context_configs <config-yaml-kubernetes-context-configs>`.
Context-level pricing is deep-merged with the cloud-level default: only the
keys you specify are overridden, and unmentioned accelerators are inherited.

.. code-block:: yaml

  kubernetes:
    pricing:
      cpu: 0.05
      memory: 0.01
      accelerators:
        A100: 3.50
        H100: 5.00
    context_configs:
      on-prem-cluster:
        pricing:
          # Overrides only the cpu rate; memory and accelerators are
          # inherited from the cloud-level pricing above.
          cpu: 0.08

.. _config-yaml-kubernetes-apt-mirrors:

``kubernetes.apt_mirrors``
~~~~~~~~~~~~~~~~~~~~~~~~~~

Override the APT mirrors tried when installing packages on a pod (optional).
Hostnames only (no scheme/path); tried in order. Set to ``[]`` to disable
fallback mirrors entirely. When unset, SkyPilot uses a built-in fallback list
(``mirrors.wikimedia.org``, ``mirror.umd.edu``). The image's own sources are
tried first. A mirror replaces only the image's Ubuntu sources
(``*.ubuntu.com/ubuntu``), so it must serve Ubuntu packages over HTTP at
``/ubuntu``.

Example:

.. code-block:: yaml

  kubernetes:
    apt_mirrors:
      - mirror.math.princeton.edu
      - mirrors.kernel.org

Can also be set per-context via ``context_configs``.

.. _config-yaml-kubernetes-rdma:

``kubernetes.rdma``
~~~~~~~~~~~~~~~~~~~

How RDMA NICs are delivered to pods on an RDMA-capable cluster (optional).

.. note::

    This setting currently applies **only to Oracle OKE RoCE clusters** — those
    that SkyPilot detects as OCI RoCE when a task requests
    :ref:`network_tier: best <yaml-spec-resources-network-tier>`.

Oracle documents two ways for a pod to reach the RDMA fabric on OKE, and a
cluster is set up for one of them:

- **Host networking** (default). The pod shares the node's network namespace
  and reaches the RDMA devices through a ``/dev/infiniband`` hostPath, which
  requires a privileged container. This is what SkyPilot has always done on an
  OKE RoCE cluster, so leave ``rdma`` unset for it.
- **SR-IOV**. The pod keeps its own network namespace; the RDMA NICs arrive as
  SR-IOV virtual functions, requested as an extended resource and attached by
  Multus. Select it with ``mode: sriov``.

Fields:

- ``mode``: ``sriov`` to use the SR-IOV model. Unset means host networking.
- ``resource``: the extended resource advertised by the RDMA device plugin,
  e.g. ``nvidia.com/rdma-vf``. Required when ``mode: sriov``.
- ``networks``: the ``NetworkAttachmentDefinition`` to attach, named the way
  Multus expects — either ``<name>`` (looked up in the pod's namespace) or
  ``<namespace>/<name>``, e.g. ``default/rdma-vf``. Required when
  ``mode: sriov``.

``resource`` and ``networks`` both name objects that whoever installed the
device plugin chose, so SkyPilot cannot infer them and fails with an actionable
error if ``mode: sriov`` is set without them. The number of NICs is not
configurable: SkyPilot reads the VF-to-GPU ratio off a node that is running and
can host the request, then scales it to the GPUs requested. A context whose
RDMA node pool is scaled to zero therefore has no node to read, and launches
fail naming the resource rather than waiting for the autoscaler.

SkyPilot also sets ``NCCL_IB_HCA`` to the ``mlx5`` family prefix under
``mode: sriov``, rather than the exact device list it uses for host networking —
a pod holding virtual functions never sees the host's physical function names.
Narrow it through task ``envs:`` if your ``SriovNetworkNodePolicy`` also exposes
NICs that are not part of the compute fabric.

Example:

.. code-block:: yaml

  kubernetes:
    context_configs:
      my-oke-cluster:
        rdma:
          mode: sriov
          resource: nvidia.com/rdma-vf
          networks: default/rdma-vf

With ``mode: sriov``, SkyPilot does not enable host networking and does not
mount ``/dev/infiniband`` or run the container privileged — an SR-IOV device
plugin configured with ``isRdma`` injects the RDMA character devices itself.

.. note::

    This is a deliberate deviation from Oracle's SR-IOV example manifest, which
    keeps both. There are two ways a container can receive RDMA character
    devices, and it needs one: a ``/dev/infiniband`` hostPath, which grants no
    device-cgroup access and so requires ``privileged: true``; or a device
    plugin running with ``isRdma``, which grants both and hands the pod only
    its own virtual functions. Doing both means the hostPath shadows the
    injected devices with every device on the node, which puts ``privileged``
    back — the thing the SR-IOV model exists to avoid.

    If your device plugin does *not* set ``isRdma``, nothing injects the
    devices and the pod has no RDMA. Add them back through
    :ref:`pod_config <config-yaml-kubernetes-pod-config>`.

Two cluster-side prerequisites are outside SkyPilot's control. Multus must be
installed, since the attachment is delivered through its annotation. And if the
context uses :ref:`Kueue <config-yaml-kubernetes-kueue>`, the ClusterQueue must
list the VF resource in ``coveredResources`` *and* give it a quota in a
ResourceFlavor — a ClusterQueue that does not cover a requested extended
resource never admits the workload, so jobs sit pending with no error.

.. _config-yaml-kubernetes-context-configs:

``kubernetes.context_configs``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Context-specific configuration for Kubernetes resources (optional).

When using multiple Kubernetes contexts, you can specify context-specific configuration for Kubernetes resources.

Example:

.. code-block:: yaml

  kubernetes:
    context_configs:
      context1:
        pod_config:
          metadata:
            labels:
              my-label: my-value
      context2:
        remote_identity: my-k8s-service-account

When a config field is specified for both the ``kubernetes`` and specific context ``kubernetes.context_configs.context-name``,
the context-specific config overrides the general config according to the :ref:`config-overrides` rules.

.. _config-yaml-kubernetes-context-configs-display-name:

``kubernetes.context_configs.<context>.display_name``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A human-readable name for a Kubernetes context (optional).

The context name stays the identifier of the cluster. The display name is shown next to it in
``sky check``, ``sky gpus list``, ``sky status`` and the dashboard, and can be used in place of
the context name in ``--infra k8s/<display_name>``. It can be changed at any time without
affecting running clusters and jobs. See :ref:`multi-kubernetes-display-name`.

It can only be set per context. It must start with a letter or a digit, contain only letters,
digits, ``.``, ``_`` and ``-``, and be at most 63 characters long.

The display name is set in the API server's config, so that every user and the dashboard see the
same name. With a remote API server, a ``display_name`` in a user's own config (``~/.sky/config.yaml``,
a project config or ``--config``) is ignored with a warning.

Example:

.. code-block:: yaml

  kubernetes:
    context_configs:
      cluster-a1b2c3d4:
        display_name: training-prod

.. _config-yaml-ssh:

``ssh``
~~~~~~~

Advanced SSH node pool configuration (optional).

.. _config-yaml-ssh-allowed-node-pools:

``ssh.allowed_node_pools``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

List of allowed SSH node pools (optional).

List of names that SkyPilot is allowed to use.

With a remote API server, this is read from the server config only; a value set in a client's config is ignored.

.. _config-yaml-slurm:

``slurm``
~~~~~~~~~

Advanced Slurm configuration (optional).

.. _config-yaml-slurm-allowed-clusters:

``slurm.allowed_clusters``
~~~~~~~~~~~~~~~~~~~~~~~~~~

List of allowed Slurm clusters (optional).

List of cluster names that SkyPilot is allowed to use.

If you want all available clusters to be allowed, set it to ``all`` like this:

.. code-block:: yaml

  slurm:
    allowed_clusters: all

With a remote API server, this is read from the server config only; a value set in a client's config is ignored.

.. _config-yaml-slurm-submit-as-user:

``slurm.submit_as_user``
~~~~~~~~~~~~~~~~~~~~~~~~

Run Slurm operations as the Unix account matching the authenticated SkyPilot
user (optional).

SkyPilot maps the username to the portion before ``@``. For example,
``alice@example.com`` maps to ``alice``. The resulting username must start with
a lowercase letter or ``_`` and contain only lowercase letters, digits, ``_``,
``.``, or ``-``. The account must already exist on the Slurm cluster.

When enabled, the ``User`` in ``~/.slurm/config`` must be ``root`` (using
``runuser``) or have passwordless ``sudo`` permission for individual Slurm
executables and the required file operations as the mapped Unix users.
SkyPilot runs shell orchestration as the SSH user and invokes commands such as
``sudo -n -H -u alice -- sbatch ...``. Workload scripts execute inside Slurm
allocations through ``srun``. A missing account or insufficient privilege causes
the operation to fail without falling back to the SSH user.

See :ref:`Submitting as authenticated users <slurm-submit-as-user>` for the
executable list, directory scopes, environment configuration, and an example
sudoers policy. Restrict run-as identities to workload accounts without
administrative privileges.

Cluster-wide inventory commands run as the SSH user so monitoring and capacity
views do not depend on the user requesting them. The SSH user must have
permission to view the required Slurm node, partition, and job information.

Default: ``false``. This is an API server setting and cannot be overridden by
client, project, or task configuration.

Example:

.. code-block:: yaml

  slurm:
    submit_as_user: true

``submit_as_user`` can also be set per cluster using
:ref:`cluster_configs <config-yaml-slurm-cluster-configs>`. The per-cluster
value overrides the global value.

.. _config-yaml-slurm-service-account-user-mapping:

``slurm.username_map``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Map full SkyPilot usernames or service-account names to Unix users when
``slurm.submit_as_user`` is enabled. Use the name shown in the dashboard.

.. code-block:: yaml

  slurm:
    submit_as_user: true
    username_map:
      jane.doe@example.com: jdoe
      inference-prod: inference-svc
    cluster_configs:
      training:
        username_map:
          inference-prod: inference-training

A cluster-specific mapping overrides the tenant mapping for the same name.
A service account without an entry uses its creator's Unix identity: the
creator's cluster mapping, then tenant mapping, then email local part. If the
creator is another service account, the same resolution applies to that account.
Human users without an entry use their email local part. If the creator cannot
be found, configure an explicit mapping for the service account.

This changes the Unix submit identity only; it does not grant SkyPilot roles
or workspace access.
All mapped accounts need the same login-node impersonation permissions as
human submit users. Account existence and impersonation are checked before
allocation creation, with a 15-second timeout.

These are API-server settings and cannot be overridden by clients or tasks.
They only apply when ``submit_as_user`` is enabled. SkyPilot ownership remains
the authenticated service account; Slurm ownership uses the mapped Unix user.
Existing allocation lifecycle operations use the stored submit identity.

.. _config-yaml-slurm-provision-timeout:

``slurm.provision_timeout``
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Timeout for Slurm job allocation (optional).

Timeout in seconds for waiting on Slurm to allocate nodes for a launched job.
If the timeout is reached, SkyPilot will fail over to other Slurm
partitions or clusters.

.. note::

  If your Slurm cluster has long queueing delays, consider increasing
  ``slurm.provision_timeout``. This helps avoid premature failover while Slurm
  is still working to allocate resources.

Default:

- ``120`` seconds (2 minutes) when a partition is not specified
- ``86400`` seconds (24 hours) when a specific partition is specified

Set to a negative value (e.g., ``-1``) to wait indefinitely.

Example:

.. code-block:: yaml

  slurm:
    provision_timeout: 1200

.. _config-yaml-slurm-poll-interval:

``slurm.poll_interval`` and ``slurm.max_poll_interval``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

How often SkyPilot queries the Slurm scheduler while a launched job waits for
its allocation, in seconds (optional).

Each query runs several ``squeue`` commands on the login node. The interval
starts at ``poll_interval``, doubles after each query up to
``max_poll_interval``, and resets when the job's state changes. Raise them on
shared clusters where jobs queue for hours, to keep the load on ``slurmctld``
low; set both to the same value for a fixed interval. Both can be set per
cluster under :ref:`cluster_configs <config-yaml-slurm-cluster-configs>`.

Default: ``poll_interval: 5``, ``max_poll_interval: 60``. If only one is set,
the other adapts to it (e.g., ``poll_interval: 120`` alone polls every 120
seconds); if ``max_poll_interval`` is below ``poll_interval``, it wins.

Example:

.. code-block:: yaml

  slurm:
    poll_interval: 10
    max_poll_interval: 300

.. _config-yaml-slurm-pricing:

``slurm.pricing``
~~~~~~~~~~~~~~~~~

Hourly pricing rates for Slurm virtual instance types (optional).

By default, Slurm instance types report a cost of ``$0.00``. Use this field to
supply hourly rates so that ``sky launch``, ``sky status``, and ``sky gpus list``
display meaningful cost estimates.

Pricing uses two mutually exclusive tiers:

- **CPU-only instances** (no accelerator): cost is
  ``cpus * cpu_rate + memory * mem_rate``.
- **Accelerator instances**: cost is ``accel_count * accel_rate``.
  The ``cpu`` and ``memory`` rates are ignored because accelerator pricing is
  all-in per device.  If the accelerator is not listed in the config, the cost
  is ``$0.00``.

Fields:

``cpu``
    Cost per vCPU per hour (e.g., ``0.04``).  Only used for CPU-only instances.

``memory``
    Cost per GB of memory per hour (e.g., ``0.01``).  Only used for CPU-only
    instances.

``accelerators``
    A mapping of accelerator name to **all-in** cost per accelerator per hour
    (e.g., ``V100: 2.50``).  CPU and memory costs are included in this rate.

All fields are optional; unset fields contribute ``$0.00`` to the total.

Default: not set (all costs report as $0.00).

Example:

.. code-block:: yaml

  slurm:
    pricing:
      cpu: 0.04
      memory: 0.01
      accelerators:
        V100: 2.50
        A100: 3.50

Pricing can also be set per-cluster and per-partition using
:ref:`cluster_configs <config-yaml-slurm-cluster-configs>`.

.. _config-yaml-slurm-gpu-partition-map:

``slurm.gpu_partition_map``
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Mapping of GPU types to Slurm partition names (optional).

Some Slurm clusters configure
`GRES <https://slurm.schedmd.com/gres.html>`_ without a GPU type
(e.g., ``--gres=gpu:8`` instead of ``--gres=gpu:h100:8``), and rely on
partitions to select the correct node type. By default, SkyPilot generates
typed GRES directives (``--gres=gpu:<type>:<count>``), which will fail on
these clusters.

``gpu_partition_map`` tells SkyPilot which partitions correspond to which GPU
types. When a GPU type is found in the map, SkyPilot will:

1. Narrow the list of candidate partitions to those in the map.
2. Generate GRES **without** a GPU type (``--gres=gpu:<count>``).

Each key is a GPU type (case-insensitive) and each value is either a single
partition name or a list of partition names.

Default: not set.

Example:

.. code-block:: yaml

  slurm:
    gpu_partition_map:
      H100: h100-partition
      A100:
        - a100-train
        - a100-dev

``gpu_partition_map`` can also be set per-cluster using
:ref:`cluster_configs <config-yaml-slurm-cluster-configs>`. Per-cluster
values override global values for the same GPU type.

.. _config-yaml-slurm-cpu-partition:

``slurm.cpu_partition``
~~~~~~~~~~~~~~~~~~~~~~~~

The Slurm partition to use for CPU-only tasks (optional).

When ``--gpus`` is not provided (i.e., no accelerators are requested),
SkyPilot will use this partition instead of the cluster's default partition.
This is useful when your Slurm cluster has separate partitions for CPU-only
and GPU workloads.

Default: not set (uses the cluster's default partition).

Example:

.. code-block:: yaml

  slurm:
    cpu_partition: cpu-batch

``cpu_partition`` can also be set per-cluster using
:ref:`cluster_configs <config-yaml-slurm-cluster-configs>`, or per-task
using the ``config:`` block in a task YAML. Per-cluster values override
global values.

.. _config-yaml-slurm-container-mounts:

``slurm.container_mounts``
~~~~~~~~~~~~~~~~~~~~~~~~~~

Host path bind mounts applied to every containerized (Pyxis/Enroot) Slurm job
(optional).

Each entry maps a container path to either a host path string, mounted
read-only, or a mapping with ``host_path`` and an optional ``mode``
(``ro``, the default, or ``rw``).

Jobs without a container image ignore these mounts. If a task YAML
:ref:`volume <yaml-spec-new-volumes>` binds the same container path, the task
YAML entry wins.

Example:

.. code-block:: yaml

  slurm:
    container_mounts:
      /datasets: /shared/datasets
      /scratch:
        host_path: /nvme/$SLURM_JOB_ID
        mode: rw

``container_mounts`` can also be set per-cluster using
:ref:`cluster_configs <config-yaml-slurm-cluster-configs>`. Entries are merged
per container path, with per-cluster values overriding global values.

.. _config-yaml-slurm-quota:

``slurm.quota``
~~~~~~~~~~~~~~~

The queue and account a Slurm job is submitted with (optional).

- ``queue``: The QOS the job requests, submitted as ``sbatch --qos``.
- ``account``: The account the job is charged to, submitted as
  ``sbatch --account``. Set it when the QOS is only allowed on some
  accounts' associations, or when the submitting user belongs to several
  accounts and the job must be charged to a specific one.

Both can be set at the cloud level, per cluster and per partition under
:ref:`cluster_configs <config-yaml-slurm-cluster-configs>`, per workspace,
and per task in the task YAML's ``config`` block. The most specific scope
wins: a workspace value outranks any global value, and within a workspace or
the global config, partition outranks cluster, which outranks cloud. A task
``config`` value applies at the scope it is written at; to override a
per-partition server value, write it under the same
``cluster_configs.<cluster>.partition_configs.<partition>`` path.

When set at any scope, ``quota.queue`` and ``quota.account`` take precedence
over ``sbatch_options.qos`` and ``sbatch_options.account``.

Example:

.. code-block:: yaml

  slurm:
    quota:
      queue: normal
    cluster_configs:
      mycluster:
        partition_configs:
          h100:
            quota:
              queue: high
              account: pre-training

  workspaces:
    pre-training:
      slurm:
        quota:
          queue: high
          account: pre-training

.. _config-yaml-slurm-cluster-configs:

``slurm.cluster_configs``
~~~~~~~~~~~~~~~~~~~~~~~~~

Per-cluster and per-partition configuration for Slurm (optional).

Supported fields:

- ``submit_as_user``:
  :ref:`Submit as user <config-yaml-slurm-submit-as-user>` override for the
  cluster.

- ``workdir``: Base directory on a **shared filesystem** for SkyPilot
  cluster files (provision scripts, cluster home directories, sbatch logs, etc).
  Defaults to ``$HOME``. Shell variables like ``$USER`` are expanded on the
  login node. Use this when ``$HOME`` is not on a shared filesystem.

- ``tmpdir``: Per-node temporary storage for the SkyPilot runtime.
  Defaults to ``/tmp``.

- ``poll_interval`` and ``max_poll_interval``:
  :ref:`Scheduler polling <config-yaml-slurm-poll-interval>` overrides for the
  cluster.

- ``pricing``: :ref:`Pricing <config-yaml-slurm-pricing>` overrides at both
  the cluster and partition level. Pricing at each level is deep-merged with the
  parent level: only the keys you specify are overridden, and unmentioned
  accelerators are inherited. The merge order is::

      cloud-level  <  cluster-level  <  partition-level

- ``gpu_partition_map``:
  :ref:`GPU partition map <config-yaml-slurm-gpu-partition-map>` overrides at
  the cluster level. Per-cluster values override global values for the same
  GPU type.

- ``cpu_partition``:
  :ref:`CPU partition <config-yaml-slurm-cpu-partition>` override at the
  cluster level. Per-cluster values override the global value.

- ``container_mounts``:
  :ref:`Container mounts <config-yaml-slurm-container-mounts>` overrides at
  the cluster level. Entries are merged per container path, with per-cluster
  values overriding global values.

- ``quota``: :ref:`Queue and account <config-yaml-slurm-quota>` overrides at
  both the cluster and partition level. The most specific level wins.

- ``prometheus``: Opts the cluster into GPU metrics federation, surfacing its
  DCGM and node-exporter metrics in the SkyPilot dashboard. Sub-fields:

  - ``url``: URL of a Prometheus that scrapes the cluster's DCGM and
    node exporters, reachable from a login node (the cluster's own, or the
    ``via`` cluster's). SkyPilot runs ``GET /federate`` against it from the
    login node, so the API server never needs direct network access to it.
  - ``filter``: Label matchers (label name to exact value) scoping this
    cluster's slice of ``url``, for a central Prometheus that aggregates
    metrics from several clusters. Without a filter, all series returned by
    ``url`` are attributed to this cluster. Clusters sharing a ``url``
    automatically exclude each other's filtered slices, so a fleet is never
    counted twice. URLs are compared as text: give Prometheus servers that
    run on different login nodes distinct URLs (for example the node's
    hostname rather than ``localhost``).
  - ``via``: Name of another Slurm cluster whose login node runs the
    ``/federate`` request instead of this cluster's own, for a central
    Prometheus reachable from only some login nodes. The fetched series are
    still attributed to this cluster.

  The flat ``prometheus_url`` field is a deprecated spelling of
  ``prometheus.url`` and is still honored; ``prometheus.url`` wins when both
  are set.

  ``url`` and ``via`` can also be set once at the cloud level under
  ``slurm.prometheus`` as shared defaults, inherited by any cluster that does
  not override them. This suits the common case of one central Prometheus,
  reachable through a single fleet's login node, serving every cluster: set
  ``url`` (and ``via``) once and give each cluster only its own ``filter``.

  .. code-block:: yaml

    slurm:
      # Shared defaults: one central Prometheus, reachable only through
      # hub's login node, serving every cluster.
      prometheus:
        url: http://prometheus.internal:9090
        via: hub
      cluster_configs:
        hub:
          prometheus:
            filter:
              cluster: hub-fleet
        edge:
          prometheus:
            filter:
              cluster: edge-fleet

Example:

.. code-block:: yaml

  slurm:
    # Cloud-level defaults
    pricing:
      cpu: 0.04
      memory: 0.01
      accelerators:
        V100: 2.50
        A100: 3.50

    cluster_configs:
      mycluster1:
        # Use a shared Lustre mount instead of $HOME.
        workdir: /mnt/lustre/$USER
        # Use a fast local scratch disk for runtime files.
        tmpdir: /local_scratch/sky
        # Override cpu rate for this cluster; memory and accelerators
        # are inherited from the cloud-level pricing above.
        pricing:
          cpu: 0.06
          accelerators:
            A100: 4.00   # Override A100; V100 inherited
        # Surface this cluster's GPU metrics in the SkyPilot dashboard,
        # federated from a Prometheus reachable from the login node.
        prometheus:
          url: http://prometheus.internal:9090
          # Only needed when the Prometheus aggregates several clusters:
          # collect only the series carrying these labels.
          filter:
            cluster: mycluster1-fleet

      mycluster2:
        workdir: /home/$USER
        pricing:
          cpu: 0.03
        # Map GPU types to partitions for clusters with GRES
        # without a GPU type.
        gpu_partition_map:
          H100: h100-partition
          A100:
            - a100-train
            - a100-dev
        partition_configs:
          gpu-partition:
            # Override accelerator rate for this partition; other values
            # are inherited from parent levels.
            pricing:
              accelerators:
                H100: 5.00
        # GPU metrics federation from a central Prometheus that aggregates
        # both clusters but is reachable only from mycluster1's login node.
        prometheus:
          url: http://prometheus.internal:9090
          # Run the /federate request on mycluster1's login node.
          via: mycluster1
          # Collect only this cluster's slice of the shared Prometheus.
          filter:
            cluster: mycluster2-fleet

.. _config-yaml-pbs:

``pbs``
~~~~~~~

Advanced PBS Pro / OpenPBS configuration (optional). See :ref:`pbs-overview`.

.. _config-yaml-pbs-allowed-clusters:

``pbs.allowed_clusters``
~~~~~~~~~~~~~~~~~~~~~~~~

List of PBS clusters (``Host`` entries of ``~/.pbs/config``) that SkyPilot may
use (optional). Set to ``all`` or leave unset to allow every configured
cluster. Can also be set per workspace.

.. _config-yaml-pbs-provision-timeout:

``pbs.provision_timeout``
~~~~~~~~~~~~~~~~~~~~~~~~~

Seconds to wait for PBS to allocate the nodes of a launched job before failing
over to other queues, clusters or infra (optional).

Default: ``120`` when no queue is specified; ``86400`` (24 hours) when a queue
is specified. A negative value waits indefinitely.

.. _config-yaml-pbs-qsub-options:

``pbs.qsub_options``
~~~~~~~~~~~~~~~~~~~~

Extra ``qsub`` options, written as ``#PBS`` directives into the job script
(optional).

Keys are ``qsub`` flags without the dash. A string or number gives
``#PBS -<flag> <value>``, ``true`` gives a bare ``#PBS -<flag>``, a list gives
one directive per element, and ``null``/``false`` give nothing. ``walltime`` is a
shorthand for ``-l walltime=...``; quote it, as YAML reads ``8:00:00`` as a
base-60 number. The flags SkyPilot manages (``N``, ``q``, ``o``, ``e``, ``j``,
``r``, ``select``, ``place``, ...) are ignored with a warning.

If no walltime is set, SkyPilot requests the queue's ``resources_max.walltime``
when there is one, and otherwise lets the queue default apply.

Example:

.. code-block:: yaml

  pbs:
    qsub_options:
      walltime: "8:00:00"
      W: group_list=mylab
      l:
        - storage=gdata/ab12
      m: n

Can be set globally, per cluster and per queue under
:ref:`cluster_configs <config-yaml-pbs-cluster-configs>`, per workspace, and
per task in the task YAML's ``config`` block; values are merged key by key, the
most specific scope winning.

.. _config-yaml-pbs-select-resources:

``pbs.select_resources``
~~~~~~~~~~~~~~~~~~~~~~~~

Extra per-node resources appended to the ``select`` chunk SkyPilot generates
(optional), e.g. ``tmp_size: 400gb`` for node-local scratch. Merged like
``qsub_options``.

.. _config-yaml-pbs-place:

``pbs.place``
~~~~~~~~~~~~~

The ``-l place=`` value of the job (optional). Default: ``scatter`` (one node
per chunk). Use ``scatter:excl`` to reserve whole nodes. The most specific scope
wins; also settable per task.

.. _config-yaml-pbs-gpu-resource:

``pbs.gpu_resource`` and ``pbs.gpu_type_resource``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The PBS resources SkyPilot reads and requests GPUs with (optional).

- ``gpu_resource``: the resource counting GPUs on a node and in the ``select``
  chunk. Default: ``ngpus``.
- ``gpu_type_resource``: the node resource naming the GPU model (e.g.
  ``gpu_type``). By default SkyPilot looks for ``gpu_type``, ``gputype``,
  ``gpu_model``, ``accelerator_model`` and ``accelerator_type``, in that order.
  When a model resource exists, ``--gpus A100:1`` becomes
  ``select=1:...:ngpus=1:gpu_type=<the cluster's spelling of A100>``.

Can be set per cluster under :ref:`cluster_configs <config-yaml-pbs-cluster-configs>`.

.. _config-yaml-pbs-pricing:

``pbs.pricing``
~~~~~~~~~~~~~~~

Hourly rates for PBS virtual instance types (optional), with the same fields
and semantics as :ref:`slurm.pricing <config-yaml-slurm-pricing>`: ``cpu``,
``memory`` and ``accelerators``. Can be set per cluster and per queue.

.. _config-yaml-pbs-cluster-configs:

``pbs.cluster_configs``
~~~~~~~~~~~~~~~~~~~~~~~

Per-cluster and per-queue configuration (optional). Supported fields:

- ``workdir``: Base directory on a **shared filesystem** for SkyPilot cluster
  state (the job script, logs and each cluster's home directory). Defaults to
  ``$HOME``. Shell variables such as ``$USER`` are expanded on the login node.
  Use this when ``$HOME`` is not shared with the compute nodes or is too small.
- ``tmpdir``: Node-local base directory for the SkyPilot runtime (its Python
  environment and job database), expanded on each node. Defaults to the job's
  ``$TMPDIR`` when PBS sets one, else ``/tmp``.
- ``qsub_options``, ``select_resources``, ``place``, ``pricing``,
  ``gpu_resource``, ``gpu_type_resource``: overrides of the fields above at
  the cluster level.
- ``queue_configs``: per-queue overrides of ``qsub_options``,
  ``select_resources``, ``place`` and ``pricing``.

Example:

.. code-block:: yaml

  pbs:
    cluster_configs:
      mycluster:
        workdir: /scratch/$USER
        tmpdir: /local/$USER
        gpu_type_resource: gpu_type
        qsub_options:
          walltime: "8:00:00"
        queue_configs:
          gpuq:
            qsub_options:
              P: gpu-project
            place: scatter:excl

.. _config-yaml-oci:

``oci``
~~~~~~~

Advanced OCI configuration (optional).

``oci_config_profile``
    The profile name in ``~/.oci/config`` to use for launching instances.
    A region-specific section can name a different profile for that region; ``sky check`` probes every profile named this way, and the key and token files of all of them are copied to clusters.
    Default: ``DEFAULT``

``compartment_ocid``
    The OCID of the compartment to use for launching instances. If not set, the root compartment will be used (optional).

``image_tag_general``
    The default image tag to use for launching general instances (CPU) if the ``image_id`` parameter is not specified.
    Default: ``skypilot:cpu-ubuntu-2204``

``image_tag_gpu``
    The default image tag to use for launching GPU instances if the ``image_id`` parameter is not specified.
    Default: ``skypilot:gpu-ubuntu-2204``

The configuration can be specified either in the ``default`` section (applying to all regions unless overridden) or in region-specific sections.

Example:

.. code-block:: yaml

    oci:
        # Region-specific configuration
        region_configs:
          ap-seoul-1:
            # The OCID of the VCN to use for instances (optional).
            vcn_ocid: ocid1.vcn.oc1.ap-seoul-1.amaaaaaaak7gbriarkfs2ssus5mh347ktmi3xa72tadajep6asio3ubqgarq
            # The OCID of the subnet to use for instances (optional).
            vcn_subnet: ocid1.subnet.oc1.ap-seoul-1.aaaaaaaa5c6wndifsij6yfyfehmi3tazn6mvhhiewqmajzcrlryurnl7nuja

          us-ashburn-1:
            vcn_ocid: ocid1.vcn.oc1.ap-seoul-1.amaaaaaaak7gbriarkfs2ssus5mh347ktmi3xa72tadajep6asio3ubqgarq
            vcn_subnet: ocid1.subnet.oc1.iad.aaaaaaaafbj7i3aqc4ofjaapa5edakde6g4ea2yaslcsay32cthp7qo55pxa

.. _config-yaml-nebius:

``nebius``
~~~~~~~~~~

Advanced Nebius configuration (optional).

``project_id``
    Identifier for the Nebius project (optional)
    Default: Uses first available project if not specified

``subnet_id``
    Identifier for the Nebius subnet (optional)
    Default: Uses first available subnet if not specified

``fabric``
    GPU cluster configuration identifier (optional)
    Optional: GPU cluster disabled if not specified

``filesystems``
    List of filesystems to mount on the nodes (optional).
    Each filesystem is a dict with the following keys:

    - ``filesystem_id``: ID of the filesystem to mount. Required for each filesystem.
    - ``filesystem_attach_mode``: Attach mode for the filesystem.

      Allowed values: ``READ_WRITE``, ``READ_ONLY``. Defaults to ``READ_WRITE``.
    - ``filesystem_mount_path``: Path to mount the filesystem on the nodes.

      Defaults to ``/mnt/filesystem-skypilot-<index>``.

The configuration must be specified in the per-region config section: ``region_configs``.

Example:

.. code-block:: yaml

    nebius:
        use_internal_ips: true
        use_static_ip_address: true
        ssh_proxy_command:
          eu-north1: ssh -W %h:%p -p 1234 -o StrictHostKeyChecking=no myself@my.us-central1.proxy
          eu-west1: ssh -W %h:%p -i ~/.ssh/sky-key -o StrictHostKeyChecking=no nebiususer@<jump server public ip>
        tenant_id: tenant-1234567890
        # Region-specific configuration
        region_configs:
            eu-north1:
                # Project identifier for this region
                # Optional: Uses first available project if not specified
                project_id: project-e00......
                # Subnet identifier for this region
                # Optional: Uses first available subnet if not specified
                subnet_id: vpcsubnet-e00......
                # GPU cluster fabric identifier
                # Optional: GPU cluster disabled if not specified
                fabric: fabric-3
            eu-west1:
                project_id: project-e01...
                fabric: fabric-5
                filesystems:
                  - filesystem_id: computefilesystem-e00aaaaa01bbbbbbbb
                    mount_path: /mnt/fsnew
                    attach_mode: READ_WRITE
                  - filesystem_id: computefilesystem-e00ccccc02dddddddd
                    mount_path: /mnt/fsnew2
                    attach_mode: READ_ONLY


.. _config-yaml-nebius-use-internal-ips:

``nebius.use_internal_ips``
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Should instances be assigned private IPs only? (optional).

Set to ``true`` to use private IPs to communicate between the local client and
any SkyPilot nodes. This requires the networking stack be properly set up.

This flag is typically set together with ``ssh_proxy_command`` below.

Default: ``false``.

.. _config-yaml-nebius-use-static-ip-address:

``nebius.use_static_ip_address``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Should instances be assigned static IPs? (optional).

Set to ``true`` to use static IPs.

Default: ``false``.

.. _config-yaml-nebius-use-personal-pricing:

``nebius.use_personal_pricing``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Should cost estimates consider different contract prices if available? (optional).

Set to ``false`` to use only publicly available pricing information.

**Note:** This feature only takes into account a different per-unit price of compute instances to give a more accurate estimate.
Pricing tiers and free quotas are ignored in this estimate, and the final cost could be lower or higher.

Default: ``true``.

.. _config-yaml-nebius-spot-pricing:

``nebius.spot_pricing``
~~~~~~~~~~~~~~~~~~~~~~~

For Nebius spot launches, map each region and compute platform to an existing
`Nebius pricing policy <https://docs.nebius.com/signup-billing/manage-pricing-policy>`_
ID, ``price_taker`` to accept the market price, or ``skip`` to exclude its spot
offers. A policy caps the price per GPU-hour across all presets of the platform,
including multi-GPU presets. A platform entry always overrides the fallback
in its region.

.. code-block:: yaml

    nebius:
      spot_pricing:
        policies:
          eu-north1:
            gpu-h100-sxm: pricingpolicy-<id>
            gpu-l40s-a: price_taker
        fallback: skip

For an unmapped offer, ``price_taker`` (the default) accepts the current market
price. With ``skip``, SkyPilot excludes unmapped offers from selection.
If the task requires Nebius spot VMs and every matching offer is excluded,
SkyPilot reports that it cannot find matching resources.
Nebius currently offers spot VMs only on GPU platforms, regardless of the
fallback setting.
For an offer mapped to a policy ID, Nebius enforces the policy even
if its cap is below the market price. Even when the spot price is at or below the
cap, the launch can still fail if Nebius has no capacity for the requested VM.
Policy changes apply to new VMs. Restarted VMs retain their Nebius pricing model.
For example, if you add workers with a capped policy to a price-taker cluster,
Nebius can preempt those workers when the spot price exceeds the cap while the
head keeps running.

If the spot price exceeds the cap, SkyPilot can try the selected instance type
in another region allowed by the task. For a GPU request such as ``H100:1``,
SkyPilot can exhaust the regions for its chosen instance type without trying
another matching type. Managed jobs retry an above-cap offer during both
initial launch and recovery. When price is the only reason to retry,
``sky jobs queue -v`` shows that the job is waiting for the spot price to drop.
An invalid policy ID fails the job once no retryable offers remain.
For a cluster launch, use ``--retry-until-up`` to keep waiting for an
affordable offer.

In task YAML, place the same block under ``config.nebius``. The task can
override individual region and platform mappings or the fallback.

.. _config-yaml-nebius-disk-encrypted:

``nebius.disk_encrypted``
~~~~~~~~~~~~~~~~~~~~~~~~~~

Encrypted boot disk (optional).

Set to ``true`` to enable Nebius-managed encryption for Network SSD
Non-replicated and Network SSD IO M3 boot disks launched by SkyPilot. Network
SSD boot disks are encrypted by default.

Default: ``false``.

.. _config-yaml-nebius-ssh-proxy-command:

``nebius.ssh_proxy_command``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

SSH proxy command (optional).

Please refer to the :ref:`aws.ssh_proxy_command <config-yaml-aws-ssh-proxy-command>` section above for more details.

This is an API server setting and cannot be overridden by
client, project, or task configuration.

Format 1:
  A string; the same proxy command is used for all regions.
Format 2:
  A dict mapping region names to region-specific proxy commands.
  NOTE: This restricts SkyPilot's search space for this cloud to only use
  the specified regions and not any other regions in this cloud.

Example:

.. code-block:: yaml

  nebius:
    # Format 1
    ssh_proxy_command: ssh -W %h:%p -i ~/.ssh/sky-key -o StrictHostKeyChecking=no nebiususer@<jump server public ip>

    # Format 2
    ssh_proxy_command:
      eu-north1: ssh -W %h:%p -p 1234 -o StrictHostKeyChecking=no myself@my.us-central1.proxy
      eu-west1: ssh -W %h:%p -i ~/.ssh/sky-key -o StrictHostKeyChecking=no nebiususer@<jump server public ip>

.. _config-yaml-nebius-tenant-id:

``nebius.tenant_id``
~~~~~~~~~~~~~~~~~~~~

Nebius tenant ID (optional).

Example:

.. code-block:: yaml

  nebius:
    tenant_id: tenant-1234567890

.. _config-yaml-nebius-domain:

``nebius.domain``
~~~~~~~~~~~~~~~~~~~~

Nebius API domain (optional).

Example:

.. code-block:: yaml

  nebius:
    domain: api.nebius.cloud:443

.. _config-yaml-nebius-security-group-name:

``nebius.security_group_name``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Security group (optional).

Name of an existing Nebius security group to attach to launched VMs. If not
specified, SkyPilot creates and manages a per-cluster security group named
``sky-sg-<cluster-name-on-cloud>``.

Note: the user-supplied security group must already exist in the **same Nebius
network** as the subnet SkyPilot uses for the cluster. SkyPilot will not create
the security group on your behalf when this option is set. You can check a
security group's network in the Nebius console under VPC > Security Groups.

The security group must already have at least one rule before launch. SkyPilot
deliberately does not modify a user-managed security group — silently adding
default rules (e.g., SSH from anywhere) would conflict with the "you own the
rules" intent of BYO. Pre-configure at minimum:

- An ingress rule allowing your operator CIDR to reach SSH on ports 22 and 10022
- A self-referencing ingress rule for intra-cluster traffic (head/worker Ray
  on 6379, 8265, 52365, the worker port range, etc.)
- Any application ports your task declares via ``ports:``

When ``security_group_name`` is set and the task declares ``ports:``, SkyPilot
will warn at launch and skip ``open_ports`` — adding the matching ingress rules
is the user's responsibility.

Some example use cases are shown below.

- ``<string>``: Use the named security group for all clusters.

- ``<list of single-element dict>``: A list of single-element dictionaries
  mapping from the cluster name (pattern) to the security group name to use.
  The matching is done in the same order as the list.

  NOTE: If none of the wildcard expressions match the cluster name, SkyPilot
  will fall back to creating its own security group named
  ``sky-sg-<cluster-name-on-cloud>``. To specify a default, use ``*`` as the
  wildcard expression.

Example:

.. code-block:: yaml

  nebius:
    # Format 1 — single SG for all clusters
    security_group_name: my-sg

    # Format 2 — per-cluster pattern matching
    security_group_name:
      - my-training-*: my-training-sg
      - sky-serve-controller-*: my-serving-sg
      - "*": my-default-sg

.. _config-yaml-vast:

``vast``
~~~~~~~~

Advanced Vast configuration (optional).

.. _config-yaml-vast-datacenter-only:

``vast.datacenter_only``
~~~~~~~~~~~~~~~~~~~~~~~~

Configure SkyPilot to only consider offers on Vast verified datacenters (optional).
Internally, this will query Vast with the ``datacenter=true`` and ``hosting_type>=1``
parameters to filter for professional datacenter-hosted machines. Note some GPUs
may only be available on non-datacenter offers. This config filters both the catalog
(during resource planning) and the launch query (during provisioning). This config
can be overridden per task via :ref:`config flag <config-client-cli-flag>`.

Default: ``false``

.. _config-yaml-vast-create-instance-kwargs:

``vast.create_instance_kwargs``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Additional parameters to pass to the Vast API when creating instances (optional).

This allows full access to Vast's instance creation options. User-provided
parameters are passed through to the Vast API.

.. dropdown:: Supported parameters

    ``image``
        Docker image to use for the instance. If not specified, SkyPilot uses the image from the task
        configuration. When using a template, this is not required. (e.g vastai/base-image:@vastai-automatic-tag)

    ``env``
        Environment variables and port mappings (e.g., ``"-e KEY=value -p 8080:8080"``).

    ``price`` / ``bid_price``
        Bid price for the instance. For preemptible instances, if not specified,
        SkyPilot uses the minimum bid price from the offer.

    ``disk``
        Disk size in GB. If not specified, SkyPilot uses the disk size from the
        task configuration.

    ``label``
        Instance label. If not specified, SkyPilot uses the cluster name
        (e.g., ``cluster-name-head`` or ``cluster-name-worker``).

    ``extra``
        Extra docker run arguments to pass to the container.

    ``onstart_cmd``
        Command to run on instance start. SkyPilot prepends its own initialization
        commands to this.

    ``onstart``
        Path to a local script file to run on instance start. The file contents
        are read and appended to ``onstart_cmd``.

    ``login``
        Docker registry login credentials (e.g., ``"-u user -p pass registry"``).
        Required when using private Docker registries.

    ``image_login``
        Docker registry credentials if needed.
        Required when using private Docker registries.

    ``python_utf8``
        Enable Python UTF-8 mode (boolean true | false).

    ``lang_utf8``
        Enable system UTF-8 locale (boolean true | false).

    ``jupyter_lab``
        Use JupyterLab instead of Jupyter Notebook (boolean true | false).

    ``jupyter_dir``
        Jupyter notebook directory path.

    ``force``
        Force instance creation even if warnings are present (boolean true | false).

    ``cancel_unavail``
        Cancel the request if the instance becomes unavailable (boolean true | false).

    ``template_hash`` / ``template_hash_id``
        Use a Vast template by its hash ID. When specified, ``image`` and ``disk``
        are not required as they come from the template.

    ``args``
        Custom docker command arguments as a list of strings.

    ``user``
        Run the container as a specific user.

    ``vm``
        Whether this is a VM instance. (boolean true | false)

Example:

.. code-block:: yaml

  vast:
    datacenter_only: true
    create_instance_kwargs:
      python_utf8: true
      lang_utf8: true
      extra: "--shm-size=16g"
      onstart_cmd: "echo 'Instance started'"

Example using a Vast template:

.. code-block:: yaml

  vast:
    create_instance_kwargs:
      template_hash_id: "abc123def456"
      price: 0.50

.. _config-yaml-rbac:

``rbac``
~~~~~~~~

RBAC configuration (optional).

.. _config-yaml-rbac-default-role:

``rbac.default_role``
~~~~~~~~~~~~~~~~~~~~~

Default role for new users (optional).  One of ``admin``, ``user``, or
``viewer`` (read-only, see :ref:`SkyPilot RBAC <skypilot-rbac>`).

If not specified:

- Users the API server authenticates (through SSO, an auth proxy or the API
  server's own basic auth) and service accounts created without a role get
  ``user``.
- Requests that reach the API server without authentication, such as those to
  an API server that only uses basic auth on its ingress, run as ``admin``.

If specified, new users get this role instead. Existing users keep their roles.

When it is unset and no user or service account that can still log in holds
``admin``, the first new user who logs in through an auth proxy or OAuth2 proxy
gets ``admin``, so a deployment without a usable administrator is not locked
out. Admins that can no longer log in do not count: basic-auth users once
the API server's basic auth is turned off, and service accounts whose tokens
have all expired.
This applies again if every admin is later removed.

.. TODO(aylei): Refine this after unified authentication.

Note: RBAC is only functional when :ref:`OAuth <api-server-oauth>` is configured.

.. _config-yaml-rbac-allow-impersonation:

``rbac.allow_impersonation``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Whether admin service accounts may act on behalf of other users (optional).
Default: ``false``.

When ``true``, a request authenticated with the token of a service account
whose role is ``admin`` can set the ``X-SkyPilot-Impersonate-User`` header
(``sky.impersonate()`` in the Python SDK, ``SKYPILOT_IMPERSONATE_USER`` for
the CLI) to run as an existing user. The user owns what the request creates,
and the API server logs the service account behind each such request.
Impersonated requests cannot change users or service account tokens.

.. code-block:: yaml

  rbac:
    allow_impersonation: true

.. _config-yaml-db:

``db``
~~~~~~

API Server database configuration (optional).

Specify the database connection string to use for SkyPilot. If not specified,
SkyPilot will use a SQLite database initialized in the ``~/.sky`` directory.

If a PostgreSQL database URL is specified, SkyPilot will use the database to
persist API server state.

Currently, managed job controller state is not persisted in remote databases
even if ``db`` is specified.

.. note::

  (available on nightly version 20250626 and later)

  ``db`` configuration can also be set using the ``SKYPILOT_DB_CONNECTION_URI`` environment variable.

  This is optional. For larger deployments (for example, many nodes/clusters
  and many pending jobs), consider configuring a PostgreSQL backend via
  ``db`` or ``SKYPILOT_DB_CONNECTION_URI``.

.. note::

  If ``db`` is specified in the config, no other configuration parameter can be specified in the SkyPilot config file.

  Other configuration parameters can be set in the "Workspaces" tab of the web dashboard.

Example:

.. code-block:: yaml

  db: postgresql://postgres@localhost/skypilot

.. toctree::
   :hidden:

   Configuration Sources <config-sources>

.. _config-yaml-logs:

``logs``
~~~~~~~~

External logging storage configuration (optional). Not applicable to client side config: set it in the API server's config. See :ref:`External Logging Storage <external-logging-storage>`.

.. code-block:: yaml

  logs:
    store: gcp
    gcp:
      project_id: my-project-id

.. _config-yaml-logs-store:

``logs.store``
~~~~~~~~~~~~~~

The type of external logging storage to use. Each logging storage might have its own configuration options under ``logs.<store>`` structure. Refer to the :ref:`External Logging Storage <external-logging-storage>` for more details.

.. code-block:: yaml

  logs:
    store: gcp

.. _config-yaml-daemons:

``daemons``
~~~~~~~~~~~

Daemon configuration (optional).

Configuration for API server daemons. Not applicable to client side config.

Valid daemon names are:

- ``skypilot-status-refresh-daemon``
- ``skypilot-volume-status-refresh-daemon``
- ``managed-job-status-refresh-daemon``

``log_level``
    Log level to set for the daemon. Valid values are ``DEBUG``, ``INFO`` and ``WARNING``.

``interval_seconds``
    Seconds between runs, for daemons that support it. For ``skypilot-status-refresh-daemon`` (default ``60``), each run queries every cluster's cloud; raise it to cut load on shared schedulers such as Slurm.

.. code-block:: yaml

  daemons:
    skypilot-status-refresh-daemon:
      log_level: DEBUG
      interval_seconds: 600
    skypilot-volume-status-refresh-daemon:
      log_level: INFO
    managed-job-status-refresh-daemon:
      log_level: WARNING

.. _config-yaml-metrics:

``metrics``
~~~~~~~~~~~

GPU metrics federation configuration (optional). Not applicable to client side config.

.. _config-yaml-metrics-prometheus:

``metrics.prometheus``
~~~~~~~~~~~~~~~~~~~~~~

The Prometheus deployment that ``/gpu-metrics`` federates from in each Kubernetes context (optional).

By default, SkyPilot federates from the Prometheus deployed by the SkyPilot Helm chart: service ``skypilot-prometheus-server`` in namespace ``skypilot``, port ``80``. Set these fields if your Prometheus lives in a different namespace or under a different service name.

``namespace``
    Namespace the Prometheus service is deployed in. Default: ``skypilot``.

``service``
    Name of the Prometheus service. Default: ``skypilot-prometheus-server``.

``port``
    Port of the Prometheus service. Default: ``80``.

.. code-block:: yaml

  metrics:
    prometheus:
      namespace: monitoring
      service: prometheus-server
      port: 80

.. note::

    When a kubeconfig context points back at the cluster the API server itself runs in, SkyPilot auto-detects this (by comparing the UID of the ``kube-system`` namespace as seen through the context's credentials with the UID seen through the in-cluster credentials) and skips that context during federation: the central Prometheus (the one deployed next to the API server, e.g. by the SkyPilot Helm chart) already scrapes the local cluster's exporters directly, so federating it again would only duplicate the series. The dashboard queries the local cluster's series by their missing ``cluster`` label instead of a context name. If detection fails (e.g. the context's credentials cannot ``get`` the ``kube-system`` namespace), the context is treated as remote and federated over port-forward — the previous behavior for every context.

.. _config-yaml-dashboard:

``dashboard``
~~~~~~~~~~~~~

Dashboard configuration (optional). Not applicable to client side config.

.. _config-yaml-dashboard-external-links:

``dashboard.external_links``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Admin-configured links rendered in the "External Links" section of the dashboard's cluster and job detail pages (optional). See :ref:`External Links <external-links>` for a full guide.

Each entry takes a ``label`` (the text shown to users) plus exactly one of:

``regex``
    A Python-style regex matched against URLs printed in streamed log output. The first matching URL is rendered as a clickable link.

``url``
    A URL template. ``${variable}`` placeholders (``cluster_name``, ``job_id``, ``job_name``, ``user``, ``workspace``) are substituted with URI-encoded values from the page being viewed. The link is only rendered on pages where all of its variables resolve.

and optionally:

``scope``
    The pages the link may appear on: ``cluster`` (the cluster detail page) and/or ``jobs`` (job detail pages, both managed jobs and cluster jobs). If omitted, the link appears on every page where it can be produced. See :ref:`external-links-scope`.

.. code-block:: yaml

  dashboard:
    external_links:
      # Log-scanned link, shown wherever a matching URL appears in logs.
      - label: "Grafana"
        regex: 'https://grafana\.internal\.example\.com/d/[a-z0-9]+.*'
      # Templated link, restricted to the cluster detail page.
      - label: "Ray Dashboard"
        url: 'https://ray.internal.example.com/dashboard/${cluster_name}'
        scope: [cluster]
      # Templated link, restricted to job detail pages.
      - label: "Experiment Platform"
        url: 'https://exp.internal.example.com/jobs/${job_id}'
        scope: [jobs]

Malformed entries (invalid regexes, unknown template variables, or unknown scope values) are rejected at config load time.

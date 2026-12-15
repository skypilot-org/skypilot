.. _workspaces:

Workspaces: Isolating Teams
=======================================

**Workspaces** in SkyPilot allow you to isolate resources and configurations for
different teams or projects.

Example use cases:

- **Team Isolation**: Have different teams use different infra providers.
- **Project Separation**: Set different SkyPilot configurations for different projects.
- **Resource Tracking**: Track resource usage by team or project.


Defining workspaces
-------------------

Defining workspaces in configuration file
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Workspaces are defined in the :ref:`SkyPilot config file <config-yaml>` of API server, i.e., ``~/.sky/config.yaml`` on the API server host.

For example, assume:

- Your organization has two teams, team-a and team-b.
- SkyPilot API server is configured to use AWS and GCP.
- You want team-a to use both infra, and team-b to use GCP only with a different project ID.

The above is achieved by configuring the following section in the config file:

.. code-block:: yaml

   workspaces:
     team-a:
       # Use both AWS and GCP.
       gcp:
         project_id: project-id-for-team-a
       aws:
         profile: team-a-profile

     team-b:
       # Use GCP only with a different project ID.
       gcp:
         project_id: project-id-for-team-b
         capabilities:
           - storage
       aws:
         disabled: true

      team-c:
         private: true
         allowed_users:
         - alice@example.com
         - bob@example.com


.. dropdown:: Schema of the ``workspaces`` field:

   .. code-block:: yaml

      workspaces:
        # Workspace 'default' is created by SkyPilot and is used if no
        # workspaces are defined. Admins can optionally override settings for
        # this workspace.
        default: {}

        <workspace name>:
           <infra name>:  # aws, gcp, ...; ssh; kubernetes
             disabled: false  # Disable an infra for this workspace (default: false).

           # Certain infra providers support additional fields:
           ssh:
             disabled: false
             allowed_node_pools:
               - node-pool-1

           kubernetes:
             disabled: false
             allowed_contexts:
               - node-pool-1
               - node-pool-2
             # Workspace-level default namespace (optional). Applies to every
             # context in `allowed_contexts` that does not set its own
             # `context_configs.<ctx>.namespace` below.
             namespace: team-a-namespace
             # Service account the pods run as (optional). A plain string sets
             # the same service account for every context; a mapping selects
             # one per context. See "Per-workspace cloud identity" below.
             remote_identity: team-a-service-account
             # Per-workspace per-context overrides (optional). Lets a single
             # shared context target a different namespace per workspace and
             # takes precedence over the workspace-level `namespace` above.
             context_configs:
               node-pool-1:
                 namespace: team-a-node-pool-1-namespace

           gcp:
             disabled: false
             project_id: GCP project ID
             capabilities:
               - compute
               - storage
             # Credential mode only (enum): LOCAL_CREDENTIALS, SERVICE_ACCOUNT,
             # or NO_UPLOAD. Unlike AWS/Kubernetes, a specific service account
             # email cannot be pinned per workspace.
             remote_identity: SERVICE_ACCOUNT

           aws:
             disabled: false
             profile: aws-profile-name
             capabilities:
               - compute
               - storage
             # IAM role (service account) attached to launched EC2 instances
             # (optional). A plain string applies to all clusters; a list of
             # {cluster-name-glob: role} mappings selects per cluster name.
             remote_identity: skypilot-team-a-v1

           azure:
             disabled: false
             # Run this workspace as its own Azure identity in its own
             # subscription, through workload identity federation (optional).
             # See "Azure: per-workspace subscription and identity" below.
             subscription_id: Azure subscription ID
             tenant_id: Microsoft Entra tenant ID
             client_id: Client ID of a user-assigned managed identity
             # Existing resource group to launch into (optional). SkyPilot
             # never creates or deletes it.
             resource_group_vm: resource-group-name
             # Same values as the global `azure.remote_identity`.
             remote_identity: SERVICE_ACCOUNT
             # Federated token for this workspace's identity (optional).
             # Defaults to the file in AZURE_FEDERATED_TOKEN_FILE.
             federated_token_file: /var/run/secrets/team-a/azure-token

           nebius:
             disabled: false
             tenant_id: Nebius tenant ID (tenant-xxxxxxxx)
             credentials_file_path: ~/.nebius/credentials-file-name.json
             domain: api.nebius.cloud:443

To apply the configuration, follow the following steps:

.. tab-set::

   .. tab-item:: Helm Deployment

      If you used :ref:`Helm Deployment <sky-api-server-helm-deploy-command>` to
      deploy a remote API server, write workspace configuration in a local
      SkyPilot config file, and run:

      .. code-block:: bash

         # RELEASE_NAME and NAMESPACE are the same as the ones used in the Helm
         # deployment.
         helm upgrade --install $RELEASE_NAME skypilot/skypilot-nightly --devel \
            --namespace $NAMESPACE \
            --reuse-values \
            --set-file apiService.config=/your/path/to/config.yaml

      To change workspace configuration, update the config file and run the same command again. The API server will reload the new configuration automatically with no downtime. For more details, refer to :ref:`Setting the SkyPilot config in Helm Deployment <sky-api-server-config>`.

   .. tab-item:: VM Deployment or Local API Server

      If you used a :ref:`VM Deployment <sky-api-server-cloud-deploy>` for your
      API server or testing workspaces locally, edit the workspace configuration
      in the :ref:`SkyPilot config file <config-yaml>`, ``~/.sky/config.yaml``.
      The API server will automatically reload the configuration to apply the
      changes.

Defining workspaces in UI
~~~~~~~~~~~~~~~~~~~~~~~~~

Equivalently, you can also define workspaces in the UI.

The SkyPilot UI (``sky dashboard``) has a **Workspaces** page that shows all configured workspaces.

.. image:: ../images/workspaces/overview.png
   :alt: SkyPilot dashboard workspaces tab

This page shows all workspaces, and for each workspace its current clusters/jobs usage information and enabled infra choices.

To create a new workspace, click on the **Create New Workspace** button. Users can edit the workspace's definition in the UI.

To view or edit a workspace's definition, click on a workspace's **Edit** button.

.. image:: ../images/workspaces/edit.png
   :alt: SkyPilot dashboard workspaces edit



.. _workspaces-remote-identity:

Per-workspace cloud identity
----------------------------

Each workspace can run its compute under its own cloud identity by setting
``remote_identity`` in the workspace's cloud block. This is the per-workspace
equivalent of the global :ref:`remote_identity <config-yaml-aws-remote-identity>`
and is typically used to give each team an IAM role / service account scoped to
only that team's resources (e.g., per-team S3 buckets).

.. code-block:: yaml

   workspaces:
     team-a:
       aws:
         # IAM role (service account) attached to launched EC2 instances.
         remote_identity: skypilot-team-a-v1
       kubernetes:
         # Service account the pods run as (IRSA on EKS, Workload Identity on
         # GKE). A plain string applies to all contexts.
         remote_identity: team-a-service-account
     team-b:
       aws:
         remote_identity: skypilot-team-b-v1

What ``remote_identity`` controls per cloud:

* **AWS** — the IAM role (service account) attached to launched EC2 instances.
  Accepts a plain string, or a list of ``{cluster-name-glob: role}`` mappings.
* **Kubernetes** — the ``serviceAccountName`` set on the pod. Accepts a plain
  string (applied to every context) or a ``{context: service-account}`` mapping.
* **GCP** — credential *mode* only: one of ``LOCAL_CREDENTIALS``,
  ``SERVICE_ACCOUNT``, or ``NO_UPLOAD``. Unlike AWS and Kubernetes, GCP cannot
  pin a specific service account email per workspace; the VM uses the default
  SkyPilot service account.
* **Azure** — the managed identity attached to launched VMs. Takes the same
  values as the global :ref:`azure.remote_identity <config-yaml-azure-remote-identity>`;
  with a user-assigned identity name or resource ID, SkyPilot creates no managed
  identity and no role assignment.

Azure: per-workspace subscription and identity
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

By default, every Azure call is made as the API server's ``az`` CLI login, in its
default subscription. A workspace can instead launch into its own subscription as
its own Microsoft Entra identity, with no long-lived Azure secret on the API
server, through workload identity federation:

.. code-block:: yaml

   workspaces:
     team-a:
       azure:
         subscription_id: <subscription-id>
         tenant_id: <tenant-id>
         client_id: <client-id-of-a-user-assigned-managed-identity>
         resource_group_vm: <existing-resource-group>
         remote_identity: /subscriptions/<subscription-id>/resourceGroups/<resource-group>/providers/Microsoft.ManagedIdentity/userAssignedIdentities/<node-identity>

* The identity named by ``client_id`` needs a federated identity credential that
  trusts the API server's Kubernetes service account token (issuer: the
  cluster's OIDC issuer URL; subject:
  ``system:serviceaccount:<namespace>:<service-account>``; audience:
  ``api://AzureADTokenExchange``).
* The API server pod needs that token projected and ``AZURE_FEDERATED_TOKEN_FILE``
  set. AKS workload identity does both; on other clusters (e.g. EKS), mount a
  projected service account token with that audience.
* Azure clients are cached per (tenant, client, subscription, token file), so
  workspaces never share a client.
* ``federated_token_file`` (optional) names the token file this workspace's
  identity reads instead of ``AZURE_FEDERATED_TOKEN_FILE``. With one file per
  workspace, each workspace presents its own federated subject (for example, a
  token minted for its own Kubernetes service account with the
  ``TokenRequest`` API), so one team's identity can trust only that team's
  subject rather than the API server's own service account. The file is re-read
  as the token is refreshed; whoever writes it must keep it current.
* With ``resource_group_vm`` set, SkyPilot launches into that existing resource
  group and never creates or deletes it; ``sky down`` deletes only the cluster's
  own resources.
* Workspaces without ``tenant_id`` and ``client_id`` keep using the ``az`` CLI login.

.. _workspaces-remote-identity-precedence:

Resolution order
~~~~~~~~~~~~~~~~~

``remote_identity`` is resolved workspace-first: the workspace block is fully
consulted before any global config. From highest to lowest priority:

#. Workspace, per-context/region — **only for clouds that support it**
   (Kubernetes/SSH via ``context_configs.<ctx>``; Nebius/OCI via
   ``region_configs.<region>``):
   ``workspaces.<ws>.<cloud>.context_configs.<ctx>.remote_identity``
#. Workspace, cloud-level: ``workspaces.<ws>.<cloud>.remote_identity``
#. Global, per-context/region (same clouds as step 1):
   ``<cloud>.context_configs.<ctx>.remote_identity``
#. Global, cloud-level: ``<cloud>.remote_identity``
#. Default: ``LOCAL_CREDENTIALS`` (AWS/GCP) or ``SERVICE_ACCOUNT`` (Kubernetes)

AWS and GCP are neither context- nor region-keyed, so steps 1 and 3 do not
apply to them — only the cloud-level value (steps 2 and 4) and the default are
consulted.

.. note::

   Scope outranks specificity. For a cloud that *does* have a per-context tier
   (e.g. Kubernetes), a cloud-level workspace value (step 2) shadows a *more
   specific* global per-context value (step 3): a plain
   ``workspaces.team-a.kubernetes.remote_identity`` overrides a global
   ``kubernetes.context_configs.<ctx>.remote_identity`` for that workspace. If
   you need a context-specific identity to survive inside a workspace, set it
   under that workspace's own ``context_configs``.

Setting the active workspace
----------------------------

Whenever a SkyPilot CLI or API is called, the workspace to use is picked up from the client side's ``active_workspace`` configuration.

For example, if your organization has a monorepo with multiple teams/projects:

.. code-block:: console

   /monorepo
   └── team-a
       └── .sky.yaml
       └── training.sky.yaml
   └── team-b
       └── .sky.yaml
       └── batch-infer.sky.yaml
   └── team-c
       └── # No .sky.yaml file; use the 'default' workspace.
       └── serve.sky.yaml
   └── ...

Then, ``/monorepo/team-a/.sky.yaml`` may set:

.. code-block:: yaml

   active_workspace: team-a

All SkyPilot CLI or API calls with ``/monorepo/team-a`` as the PWD will use the workspace ``team-a``.

.. code-block:: console

   $ cd /monorepo/team-a
   $ sky launch -c training training.sky.yaml

Similarly, ``/monorepo/team-b/.sky.yaml`` may set:

.. code-block:: yaml

   active_workspace: team-b

All SkyPilot CLI or API calls with ``/monorepo/team-b`` as the PWD will use the workspace ``team-b``.

For team-c, since it has no workspace set, all CLI or API calls there will use the ``default`` workspace.


.. tip::

   You can also set the workspace in the CLI using ``--config active_workspace=<workspace>``:

   .. code-block:: bash

      sky launch --config active_workspace=team-a ...

   See also :ref:`config-sources-and-overrides` for various ways to set configuration.

.. note::

   A :ref:`server-side admin policy <server-side-admin-policy>` can route a request to another workspace by setting ``active_workspace`` in the config it returns. The request then runs in that workspace, and the user sees ``Using workspace '<name>' (source: admin policy)``. A policy cannot grant access: the request is rejected if the user cannot write to the workspace the policy picked.

   A policy cannot move what already exists. A request on an existing cluster, an update of an existing service or pool, and a job attached to a job group, follow the policy only to the workspace the cluster, service, pool or group is in; launches that the jobs or serve controllers issue never move. Otherwise SkyPilot logs a warning and the request stays in its own workspace. A policy that names a workspace that does not exist, or a name that several workspaces share, rejects a request it would move.

   The server picks the user's own workspace before the policy runs. A user who belongs to several workspaces, has not chosen one, and cannot use ``default`` still gets the ambiguous-workspace error on requests that change something, even if the policy would route them. Such a user still needs ``-w`` (or ``--config active_workspace=...``) or ``sky workspace use``.


Workspaces in UI
----------------

Workspaces are shown in the **Workspaces** page in ``sky dashboard``.

In the **Clusters** and **Jobs** pages, all compute resources are tagged with the
workspace they belong to. Users can filter the view by workspace. Example:

.. image:: ../images/workspaces/resources.png
   :alt: SkyPilot dashboard workspaces resources


Private workspaces
------------------


Private workspaces are workspaces that are only accessible to a specific set of users.

To create a private workspace, set the ``private`` field to ``true`` in the workspace configuration.

.. code-block:: yaml

   workspaces:
     private-ws:
       private: true
       allowed_users:
         - alice@example.com
         - bob@example.com


Private workspaces can only be accessed by admins or the users in the ``allowed_users`` list. For
users who cannot access the workspace, they cannot see/access/operate on the workspace or the resources in the workspace.

The same applies to infrastructure: a non-admin user can only read GPU and node
information (for example, ``sky gpus list`` and the dashboard's Infra page) for the
Kubernetes contexts, SSH Node Pools and Slurm clusters allowed by the workspaces
they can see (``allowed_contexts``, ``allowed_node_pools`` and ``allowed_clusters``).
Any other context or cluster is reported as not found.

.. note::

   The ``allowed_users`` field can be a list of user names or IDs. Note, if you
   have multiple users with the same name, you need to specify the user IDs instead.

Read-only visibility for non-members
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

By default a private workspace is readable only by its ``allowed_users`` (its
members) and admins, and is hidden from everyone else. To instead let *anyone*
see a private workspace (read-only), set ``read_access: all``:

.. code-block:: yaml

   workspaces:
     private-ws:
       private: true
       read_access: all
       allowed_users:
         - alice@example.com

With ``read_access: all``, non-members can see the workspace and list the
clusters and managed jobs running in it (including viewing their logs), but
cannot launch into it or modify/cancel its **clusters and managed jobs**.
Members (the ``allowed_users``) and admins retain full access.

``read_access`` accepts:

- ``allowed_users`` (default): only the workspace's ``allowed_users`` (its
  members) and admins can see it; it is hidden from everyone else.
- ``all``: anyone can view the workspace and its workloads, but writes stay
  members-only, so non-members get read-only access.

It only applies to private workspaces; an open (non-private) workspace is usable
by everyone regardless.

To open up read access org-wide by default for private workspaces (each
workspace can still override with its own ``read_access``), set
``workspace_config.read_access``:

.. code-block:: yaml

   workspace_config:
     read_access: all                     # org-wide default

   workspaces:
     locked-ws:
       private: true
       read_access: allowed_users         # opt this one back to members-only
       allowed_users:
         - alice@example.com

Service accounts in private workspaces
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

:ref:`Service accounts <service-accounts>` can be added to ``allowed_users`` to
let automation (CI, scripts, etc.) launch into a private workspace. List the
service account by its token name, just like a human user:

.. code-block:: yaml

   workspaces:
     private-ws:
       private: true
       allowed_users:
         - alice@example.com
         - my-service-account        # service account token name

.. important::

   A newly created service account gets the role picked when creating it. If
   no role is picked, it gets the **default role**, which is ``user`` unless
   you set :ref:`rbac.default_role <config-yaml-rbac-default-role>`. **Admins
   can access every workspace**, so adding an admin service account to
   ``allowed_users`` has no scoping effect.

   To restrict an admin service account to specific workspaces, first assign
   it the ``user`` or ``viewer`` role (in the dashboard's **Users** page under
   the service accounts tab, or via the ``/service-account-tokens/update-role``
   API), then add it to the ``allowed_users`` of the workspaces it should
   reach.

Who appears in the user list
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Admins see every user. Everyone else sees themselves and the members of every
workspace they can read: the workspaces whose clusters and jobs they can see.
A public workspace counts as having everyone as a member, so a user who can
read one sees every user. A private workspace with ``read_access: all`` adds
only its ``allowed_users``.

To keep the list scoped, make every workspace private, including ``default``,
and add each user only to the workspaces they need. A user whose request does
not name a workspace then lands in their preferred workspace, or their only
workspace. A user in several workspaces must pick one with
``sky workspace use <name>``, or each request that changes something, such
as a launch, fails as ambiguous. Read requests, such as ``sky status`` and the
dashboard pages, use the first of those workspaces by name until then.
A user who is in no workspace and can read none is refused everything. To let
them still run read requests such as ``sky status``, but not launch, also set
``read_access: all`` on ``default``.

User management
----------------

Currently, all users in an organization are allowed to use any configured
workspace. Users can flexibly switch to a different workspace as shown above.

SkyPilot supports using Okta, Google Workspace, or other SSO providers to
authenticate users. See :ref:`here <api-server-oauth>`.

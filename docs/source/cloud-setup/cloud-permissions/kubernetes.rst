.. _cloud-permissions-kubernetes:

Kubernetes
==========

When running outside your Kubernetes cluster, SkyPilot uses your local ``~/.kube/config`` file
for authentication and creating resources on your Kubernetes cluster.

When running inside your Kubernetes cluster (e.g., as a remote API server, Job controller or Serve controller),
SkyPilot can operate using either of the following three authentication methods:

1. **Automatically create a service account**: SkyPilot can automatically create the service
   account and roles for itself to manage resources in the Kubernetes cluster.
   This is the default method when running inside the cluster, and no
   additional configuration is required.

   For details on the permissions that are granted to the service account,
   refer to the `Minimum Permissions Required for SkyPilot`_ section below.

2. **Using a custom service account**: If you have a custom service account
   with the `necessary permissions <k8s-permissions_>`__, you can configure
   SkyPilot to use it by adding this to your :ref:`~/.sky/config.yaml <config-yaml>` file:

   .. code-block:: yaml

       kubernetes:
         remote_identity: your-service-account-name

3. **Using your local kubeconfig file**: In this case, SkyPilot will
   copy your local ``~/.kube/config`` file to the controller pod and use it for
   authentication. To use this method, set ``remote_identity: LOCAL_CREDENTIALS`` to your
   Kubernetes configuration in the :ref:`~/.sky/config.yaml <config-yaml>` file:

   .. code-block:: yaml

       kubernetes:
         remote_identity: LOCAL_CREDENTIALS

   .. note::

       If your cluster uses exec based authentication in your ``~/.kube/config`` file
       (e.g., GKE uses exec auth by default), SkyPilot may not be able to authenticate using this method. In this case,
       consider using the service account methods below.

.. note::

    Service account based authentication applies only when the remote SkyPilot
    cluster (including spot and serve controller) is launched inside the
    Kubernetes cluster. When running outside the cluster (e.g., on AWS),
    SkyPilot will use the local ``~/.kube/config`` file for authentication.

Below are the permissions required by SkyPilot and an example service account YAML that you can use to create a service account with the necessary permissions.

.. _k8s-permissions:

Minimum permissions required for SkyPilot
-----------------------------------------

SkyPilot requires permissions equivalent to the following roles to be able to manage the resources in the Kubernetes cluster:

.. code-block:: yaml

    # Namespaced role for the service account
    # Required for creating pods, services and other necessary resources in the namespace.
    # Note these permissions only apply in the namespace where SkyPilot is deployed, and the namespace can be changed below.
    kind: Role
    apiVersion: rbac.authorization.k8s.io/v1
    metadata:
      name: sky-sa-role  # Can be changed if needed
      namespace: default  # Change to your namespace if using a different one.
    rules:
      # Required for managing pods and their lifecycle
      - apiGroups: [ "" ]
        resources: [ "pods", "pods/status", "pods/exec", "pods/portforward" ]
        verbs: [ "*" ]
      # Required for managing services for SkyPilot Pods
      - apiGroups: [ "" ]
        resources: [ "services" ]
        verbs: [ "*" ]
      # Required for managing SSH keys
      - apiGroups: [ "" ]
        resources: [ "secrets" ]
        verbs: [ "*" ]
      # Required for retrieving reason when Pod scheduling fails.
      - apiGroups: [ "" ]
        resources: [ "events" ]
        verbs: [ "get", "list", "watch" ]
    ---
    # ClusterRole for accessing cluster-wide resources. Details for each resource below:
    kind: ClusterRole
    apiVersion: rbac.authorization.k8s.io/v1
    metadata:
      name: sky-sa-cluster-role  # Can be changed if needed
      namespace: default  # Change to your namespace if using a different one.
      labels:
        parent: skypilot
    rules:
      # Required for getting node resources.
      - apiGroups: [""]
        resources: ["nodes"]
        verbs: ["get", "list", "watch"]
      # Required for autodetecting the runtime class of the nodes.
      - apiGroups: ["node.k8s.io"]
        resources: ["runtimeclasses"]
        verbs: ["get", "list", "watch"]
      # Required for accessing storage classes.
      - apiGroups: ["storage.k8s.io"]
        resources: ["storageclasses"]
        verbs: ["get", "list", "watch"]


.. tip::

    If you are using a different namespace than ``default``, make sure to change the namespace in the above manifests.

These roles must apply to both the user account configured in the kubeconfig file and the service account used by SkyPilot (if configured).

If you need to view real-time GPU availability with ``sky gpus list``, your tasks use object store mounting or your tasks require access to ingress resources, you will need to grant additional permissions as described below.

Permissions for ``sky gpus list``
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

``sky gpus list`` needs to list all pods across all namespaces to calculate GPU availability. To do this, SkyPilot needs the ``get`` and ``list`` permissions for pods in a ``ClusterRole``:

.. code-block:: yaml

    apiVersion: rbac.authorization.k8s.io/v1
    kind: ClusterRole
    metadata:
        name: sky-sa-cluster-role-pod-reader
    rules:
      - apiGroups: [""]
        resources: ["pods"]
        verbs: ["get", "list"]


.. tip::

    If this role is not granted to the service account, ``sky gpus list`` will still work but it will only show the total GPUs on the nodes, not the number of free GPUs.


Permissions for GPU metrics
^^^^^^^^^^^^^^^^^^^^^^^^^^^

If the API server federates :ref:`GPU metrics <api-server-gpu-metrics-setup>` from this cluster, the credentials used in the kubeconfig context should also be able to ``get`` the ``kube-system`` namespace. Service accounts created with ``generate_kubeconfig.sh`` and API servers deployed with the Helm chart already include this permission; if you manage permissions manually, add:

.. code-block:: yaml

    # Required only if the API server federates GPU metrics from this cluster.
    apiVersion: rbac.authorization.k8s.io/v1
    kind: ClusterRole
    metadata:
        name: sky-sa-cluster-role-namespace-reader
    rules:
      - apiGroups: [""]
        resources: ["namespaces"]
        resourceNames: ["kube-system"]
        verbs: ["get"]

SkyPilot uses this to detect whether a kubeconfig context points back at the cluster the API server itself runs in (by reading the UID of the ``kube-system`` namespace, the de-facto cluster identity, and comparing it with the UID seen through the in-cluster credentials), which is required to avoid a metrics self-federation loop.

.. tip::

    If this permission is not granted, GPU metrics for remote clusters still work; only a context that points back at the API server's own cluster would be misdetected as remote. The local cluster can always be referenced via the ``in-cluster`` context instead, which does not need this permission.


Permissions for object store mounting
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

If your tasks use object store mounting (e.g., S3, GCS, etc.), SkyPilot will need to run a DaemonSet to expose the FUSE device as a Kubernetes resource to SkyPilot pods.

To allow this, you will need to also create a ``skypilot-system`` namespace which will run the DaemonSet and grant the necessary permissions to the service account in that namespace.


.. code-block:: yaml

    # Required only if using object store mounting
    # Create namespace for SkyPilot system
    apiVersion: v1
    kind: Namespace
    metadata:
      name: skypilot-system  # Do not change this
      labels:
        parent: skypilot
    ---
    # Role for the skypilot-system namespace to create fusermount-server and
    # any other system components required by SkyPilot.
    # This role must be bound in the skypilot-system namespace to the service account used for SkyPilot.
    kind: Role
    apiVersion: rbac.authorization.k8s.io/v1
    metadata:
      name: skypilot-system-service-account-role  # Can be changed if needed
      namespace: skypilot-system  # Do not change this namespace
      labels:
        parent: skypilot
    rules:
      - apiGroups: [ "*" ]
        resources: [ "apps" ]
        verbs: [ "daemonsets" ]


Permissions for using Ingress
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

If your tasks use :ref:`Ingress <kubernetes-ingress>` for exposing ports, you will need to grant the necessary permissions to the service account in the ``ingress-nginx`` namespace.

.. code-block:: yaml

    # Required only if using ingresses
    # Role for accessing ingress service IP
    apiVersion: rbac.authorization.k8s.io/v1
    kind: Role
    metadata:
      namespace: ingress-nginx  # Do not change this
      name: sky-sa-role-ingress-nginx  # Can be changed if needed
    rules:
      - apiGroups: [""]
        resources: ["services"]
        verbs: ["list", "get"]


.. _k8s-workload-sa-permissions:

Minimum permissions for the workload service account
----------------------------------------------------

When SkyPilot launches a pod on Kubernetes, it creates a service account
(``skypilot-service-account``) that is mounted inside the head pod. This
**workload service account** is used by the skylet process running inside the
pod for operations such as autodown (automatically tearing down idle clusters).

By default, SkyPilot binds this service account to the Role
``skypilot-workload-role`` (RoleBinding
``skypilot-service-account-workload-role-binding``), which grants only what
autodown needs: the rules shown below. Code in a pod cannot use this account's
token to read Secrets, create pods, exec into pods or change RBAC (see the
limits below).

To manage these permissions yourself, create a custom service account with the
following role and configure SkyPilot to use it via
:code:`remote_identity` in :ref:`~/.sky/config.yaml <config-yaml>`.

.. note::

    These permissions are separate from the `Minimum Permissions Required for SkyPilot`_
    described above, which apply to the service account used to *launch* clusters
    (e.g., the API server SA or the user's kubeconfig). The workload SA permissions
    below apply to the service account *inside* the head pod.

.. code-block:: yaml

    # Namespace role for the workload service account
    # Only namespace-scoped permissions are needed (no ClusterRole required).
    kind: Role
    apiVersion: rbac.authorization.k8s.io/v1
    metadata:
      name: sky-workload-sa-role  # Can be changed if needed
      namespace: default  # Change to your namespace if using a different one.
    rules:
      # Required for listing and deleting pods during autodown
      - apiGroups: [""]
        resources: ["pods"]
        verbs: ["get", "list", "delete"]
      # Required for listing and deleting services during autodown.
      # "deletecollection" is needed for bulk service cleanup.
      - apiGroups: [""]
        resources: ["services"]
        verbs: ["get", "list", "delete", "deletecollection"]
      # Required for checking if the cluster uses a HA deployment
      - apiGroups: ["apps"]
        resources: ["deployments"]
        verbs: ["get", "list"]
      # Required for emitting a breadcrumb event when the cluster autodowns
      # itself, which the API server reads back to record the autostop.
      - apiGroups: [""]
        resources: ["events"]
        verbs: ["create"]
      # Required only with the KAI scheduler: lowers the gang size before
      # a multi-node cluster tears itself down.
      - apiGroups: ["scheduling.run.ai"]
        resources: ["podgroups"]
        verbs: ["patch"]

To use a custom workload service account, create the service account and role
above, then set the following in :ref:`~/.sky/config.yaml <config-yaml>`:

.. code-block:: yaml

    # ~/.sky/config.yaml
    kubernetes:
      remote_identity: sky-workload-sa  # Your custom service account name

.. note::

    If your workload pods need to perform additional operations beyond autodown
    (e.g., running ``kubectl`` inside the pod, or launching new SkyPilot
    clusters from within a pod against the same Kubernetes cluster), set
    ``remote_identity`` to a service account you create with the permissions
    they need. Earlier releases bound ``skypilot-service-account`` to every
    resource in the namespace, so such pods worked without it.

The narrower role does not change what a user who can launch clusters can
request through ``kubernetes.pod_config``: those pods are created by the
SkyPilot API server with its own permissions. The workload service account can
also still delete any pod or service in its namespace.

Removing the old bindings
^^^^^^^^^^^^^^^^^^^^^^^^^

Earlier releases bound ``skypilot-service-account`` to broad roles through four
bindings: ``skypilot-service-account-role-binding`` in the namespace,
``skypilot-system-service-account-role-binding-<namespace>`` in
``skypilot-system``, ``skypilot-service-account-ingress-role-binding`` in
``ingress-nginx``, and the ClusterRoleBinding
``skypilot-service-account-cluster-role-binding``. A launch into a namespace
that uses ``skypilot-service-account`` or the controller account removes them.
The roles themselves are left in place. A binding is kept when:

- it was modified after SkyPilot created it (its role or subjects changed);
- a jobs or serve controller in the namespace still runs as
  ``skypilot-service-account``: one started before v0.14.3, or one whose
  ``remote_identity`` named ``skypilot-service-account`` before v1.0.0.
  All four stay until that controller is torn down; recreated, it gets the
  controller account;
- it is ``skypilot-service-account-role-binding`` and the namespace does not
  have both ``skypilot-service-account-workload-role-binding`` and the Role
  ``skypilot-workload-role`` yet, i.e. until the first cluster launch there (a
  controller launch creates neither);
- the launch could not create ``skypilot-workload-role`` or its binding and
  fell back to ``skypilot-service-account-role-binding`` (see below). That
  launch removes none of the four;
- SkyPilot cannot check that the API server itself does not authenticate as
  ``skypilot-service-account``, or it does. This applies to all four: on
  Kubernetes older than 1.28 (no SelfSubjectReview API) or with a
  ``kubernetes`` Python client older than 28.1, none is removed automatically;
- the API server lacks permission to delete it, in ``skypilot-system``,
  ``ingress-nginx`` or at cluster scope.

Launches with ``remote_identity: NONE`` or a service account of your own never
remove bindings. A controller still running an older release re-creates
``skypilot-service-account-role-binding`` on each launch it makes; the next
launch from the upgraded API server removes it again.

If the API server cannot create the Role ``skypilot-workload-role`` or the
RoleBinding ``skypilot-service-account-workload-role-binding`` (e.g. it may not
create Roles, or may not grant the rules above), and
``skypilot-service-account-role-binding`` exists in the namespace unchanged
since SkyPilot created it, the launch continues with a warning and pods keep the permissions of the old binding. To
move them to the narrower role, have an administrator create both in that
namespace, with the rules shown above.

The ClusterRoleBinding has the same name, role and subject as the one
``generate_kubeconfig.sh`` creates when run with
``SKYPILOT_SA_NAME=skypilot-service-account``. If such a kubeconfig is used by
someone other than this API server, the cleanup removes its cluster-scoped
access (reading nodes and runtime classes); give that kubeconfig a service
account of a different name.

For a namespace that will not see another launch, remove the bindings by hand.
Check first that no controller in it runs as ``skypilot-service-account``, and
keep ``skypilot-service-account-role-binding`` while clusters launched before
the upgrade still run there: they autodown through it.

.. code-block:: bash

    NAMESPACE=default
    kubectl get pods,deployments -n $NAMESPACE -l skypilot-cluster-name \
      -o custom-columns=NAME:.metadata.name,SA:.spec.serviceAccountName,DEPLOYMENT_SA:.spec.template.spec.serviceAccountName
    # Only once the new Role and binding exist; until then, running clusters
    # autodown through the old one.
    kubectl get role skypilot-workload-role -n $NAMESPACE \
      && kubectl get rolebinding skypilot-service-account-workload-role-binding -n $NAMESPACE \
      && kubectl delete rolebinding skypilot-service-account-role-binding -n $NAMESPACE
    kubectl delete rolebinding skypilot-system-service-account-role-binding-$NAMESPACE -n skypilot-system
    # These two have fixed names shared by all namespaces: delete them only if
    # they bind skypilot-service-account of $NAMESPACE.
    kubectl get rolebinding skypilot-service-account-ingress-role-binding -n ingress-nginx \
      -o jsonpath='{.subjects[0].namespace}' | grep -qx "$NAMESPACE" \
      && kubectl delete rolebinding skypilot-service-account-ingress-role-binding -n ingress-nginx
    # Also only if nothing you run authenticates as that account (e.g. a
    # kubeconfig made by generate_kubeconfig.sh):
    kubectl get clusterrolebinding skypilot-service-account-cluster-role-binding \
      -o jsonpath='{.subjects[0].namespace}' | grep -qx "$NAMESPACE" \
      && kubectl delete clusterrolebinding skypilot-service-account-cluster-role-binding

.. _kubernetes-remote-identity-none:

Running workload pods with no Kubernetes identity
-------------------------------------------------

To give the pods SkyPilot launches no access to the Kubernetes API, set
``remote_identity: NONE``:

.. code-block:: yaml

    # ~/.sky/config.yaml
    kubernetes:
      remote_identity: NONE

With ``NONE``, SkyPilot mounts no service account token in the pods and grants
their service account no roles. The pods keep the account name
``skypilot-service-account``, so ``imagePullSecrets`` set on that account keep
working.

Under ``NONE``, these do not work:

- Autodown (``sky launch --down``, ``sky autostop --down``). A cluster tears
  itself down through the Kubernetes API, so SkyPilot refuses autodown at
  launch. Use ``sky down`` instead. Managed jobs still run: the jobs controller
  tears their clusters down, and skips the idle autodown it would otherwise set
  on them as a safeguard.
- ``kubectl`` or ``sky`` run inside a pod against the cluster's own Kubernetes
  API. Removing that access is the purpose of ``NONE``.

SkyPilot also refuses a ``pod_config`` that would give the pods a token back:
``spec.serviceAccountName``, ``spec.serviceAccount``,
``spec.automountServiceAccountToken: true``, or a projected
``serviceAccountToken`` volume.

Jobs and serve controllers keep their identity, because they launch clusters.
The clusters they launch for your jobs and services still get ``NONE``.

Clusters launched before ``NONE`` was set keep their pod spec, and so their
token. That includes a pod recreated in place when such a cluster is
relaunched, because the spec comes from the cluster's stored config. To run one
with no identity, take it down and launch it again.

When the API server's config sets ``NONE`` (globally, in a workspace, or in
``context_configs``), users cannot loosen it: a request whose client config or
task sets another ``remote_identity`` is refused. Users can still choose
``NONE`` for their own tasks when the server does not set it. Set ``NONE`` in
the API server's config for this guarantee: a ``NONE`` that an admin policy
writes into a request's config can still be loosened by the task's own
``config``.

.. note::

    ``NONE`` covers the token Kubernetes mounts for the pod's service account.
    It does not detect a ``pod_config`` that mounts a service account token
    Secret as an ordinary ``secret`` volume, and it does not cover pods that
    other tools create in the namespace. For those, use an admission policy,
    such as a ValidatingAdmissionPolicy that rejects pods that do not set
    ``automountServiceAccountToken: false`` or that mount token Secrets.


Controller clusters use a separate service account
--------------------------------------------------

A jobs or serve controller running as its own cluster provisions the clusters it
launches, so its pod needs cluster-scoped permissions no pod running user code
should hold. SkyPilot gives those clusters a separate account,
``skypilot-controller-service-account``, and leaves
``skypilot-service-account`` to workload pods. Under
:ref:`consolidation mode <jobs-consolidation-mode>` the controllers
run inside the API server and no pod holds these permissions at all.

If you set ``remote_identity`` to a service account of your own, SkyPilot
creates and reconciles nothing — you own that account's permissions for
controllers and workloads alike.
Setting ``remote_identity`` to ``skypilot-service-account`` or
``skypilot-controller-service-account`` is the same as ``SERVICE_ACCOUNT``:
each kind of cluster still gets its own account.

.. _k8s-sa-example:

Example using custom service account
------------------------------------

To create a service account that has all necessary permissions for SkyPilot (including for accessing object stores), you can use the following YAML.

.. tip::

    In this example, the service account is named ``sky-sa`` and is created in the ``default`` namespace.
    Change the namespace and service account name as needed.


.. code-block:: yaml
   :linenos:

    # create-sky-sa.yaml
    kind: ServiceAccount
    apiVersion: v1
    metadata:
      name: sky-sa  # Change to your service account name
      namespace: default  # Change to your namespace if using a different one.
      labels:
        parent: skypilot
    ---
    # Role for the service account
    kind: Role
    apiVersion: rbac.authorization.k8s.io/v1
    metadata:
      name: sky-sa-role  # Can be changed if needed
      namespace: default  # Change to your namespace if using a different one.
      labels:
        parent: skypilot
    rules:
      # Required for managing pods and their lifecycle
      - apiGroups: [ "" ]
        resources: [ "pods", "pods/status", "pods/exec", "pods/portforward" ]
        verbs: [ "*" ]
      # Required for managing services for SkyPilot Pods
      - apiGroups: [ "" ]
        resources: [ "services" ]
        verbs: [ "*" ]
      # Required for managing SSH keys
      - apiGroups: [ "" ]
        resources: [ "secrets" ]
        verbs: [ "*" ]
      # Required for retrieving reason when Pod scheduling fails.
      - apiGroups: [ "" ]
        resources: [ "events" ]
        verbs: [ "get", "list", "watch" ]
    ---
    # RoleBinding for the service account
    kind: RoleBinding
    apiVersion: rbac.authorization.k8s.io/v1
    metadata:
      name: sky-sa-rb  # Can be changed if needed
      namespace: default  # Change to your namespace if using a different one.
      labels:
        parent: skypilot
    subjects:
      - kind: ServiceAccount
        name: sky-sa  # Change to your service account name
    roleRef:
      kind: Role
      name: sky-sa-role  # Use the same name as the role at line 14
      apiGroup: rbac.authorization.k8s.io
    ---
    # ClusterRole for the service account
    kind: ClusterRole
    apiVersion: rbac.authorization.k8s.io/v1
    metadata:
      name: sky-sa-cluster-role  # Can be changed if needed
      labels:
        parent: skypilot
    rules:
      - apiGroups: [""]
        resources: ["nodes"]  # Required for getting node resources.
        verbs: ["get", "list", "watch"]
      - apiGroups: ["node.k8s.io"]
        resources: ["runtimeclasses"]   # Required for autodetecting the runtime class of the nodes.
        verbs: ["get", "list", "watch"]
      - apiGroups: ["networking.k8s.io"]   # Required for exposing services through ingresses
        resources: ["ingressclasses"]
        verbs: ["get", "list", "watch"]
      - apiGroups: [""]                 # Required for `sky gpus list` command
        resources: ["pods"]
        verbs: ["get", "list"]
      - apiGroups: ["storage.k8s.io"]   # Required for using volumes
        resources: ["storageclasses"]
        verbs: ["get", "list", "watch"]
    ---
    # ClusterRoleBinding for the service account
    apiVersion: rbac.authorization.k8s.io/v1
    kind: ClusterRoleBinding
    metadata:
      name: sky-sa-cluster-role-binding  # Can be changed if needed
      labels:
        parent: skypilot
    subjects:
      - kind: ServiceAccount
        name: sky-sa  # Change to your service account name
        namespace: default  # Change to your namespace if using a different one.
    roleRef:
      kind: ClusterRole
      name: sky-sa-cluster-role  # Use the same name as the cluster role at line 56
      apiGroup: rbac.authorization.k8s.io
    ---
    # Optional: If using object store mounting, create the skypilot-system namespace
    apiVersion: v1
    kind: Namespace
    metadata:
      name: skypilot-system  # Do not change this
      labels:
        parent: skypilot
    ---
    # Optional: If using object store mounting, create role in the skypilot-system
    # namespace to create fusermount-server.
    kind: Role
    apiVersion: rbac.authorization.k8s.io/v1
    metadata:
      name: skypilot-system-service-account-role  # Can be changed if needed
      namespace: skypilot-system  # Do not change this namespace
      labels:
        parent: skypilot
    rules:
      - apiGroups: [ "apps" ]
        resources: [ "daemonsets" ]
        verbs: [ "*" ]
    ---
    # Optional: If using object store mounting, create rolebinding in the skypilot-system
    # namespace to create fusermount-server.
    apiVersion: rbac.authorization.k8s.io/v1
    kind: RoleBinding
    metadata:
      name: sky-sa-skypilot-system-role-binding
      namespace: skypilot-system  # Do not change this namespace
      labels:
        parent: skypilot
    subjects:
      - kind: ServiceAccount
        name: sky-sa  # Change to your service account name
        namespace: default  # Change this to the namespace where the service account is created
    roleRef:
      kind: Role
      name: skypilot-system-service-account-role  # Use the same name as the role above
      apiGroup: rbac.authorization.k8s.io
    ---
    # Optional: Role for accessing ingress resources
    apiVersion: rbac.authorization.k8s.io/v1
    kind: Role
    metadata:
      name: sky-sa-role-ingress-nginx  # Can be changed if needed
      namespace: ingress-nginx  # Do not change this namespace
      labels:
        parent: skypilot
    rules:
      - apiGroups: [""]
        resources: ["services"]
        verbs: ["list", "get", "watch"]
    ---
    # Optional: RoleBinding for accessing ingress resources
    apiVersion: rbac.authorization.k8s.io/v1
    kind: RoleBinding
    metadata:
      name: sky-sa-rolebinding-ingress-nginx  # Can be changed if needed
      namespace: ingress-nginx  # Do not change this namespace
      labels:
        parent: skypilot
    subjects:
      - kind: ServiceAccount
        name: sky-sa  # Change to your service account name
        namespace: default  # Change this to the namespace where the service account is created
    roleRef:
      kind: Role
      name: sky-sa-role-ingress-nginx  # Use the same name as the role above
      apiGroup: rbac.authorization.k8s.io

Create the service account using the following command:

.. code-block:: bash

    $ kubectl apply -f create-sky-sa.yaml

After creating the service account, the cluster admin may distribute kubeconfigs with the ``sky-sa`` service account to users who need to access the cluster.

Users should also configure SkyPilot to use the ``sky-sa`` service account through ``~/.sky/config.yaml``:

.. code-block:: yaml

    # ~/.sky/config.yaml
    kubernetes:
      remote_identity: sky-sa   # Or your service account name

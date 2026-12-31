.. _kubernetes-example-workload-aware-scheduling:

Using SkyPilot with Workload-Aware Scheduling
=============================================

`Workload-aware scheduling <https://kubernetes.io/docs/concepts/workloads/workload-api/>`_
is gang scheduling built into the default Kubernetes scheduler. SkyPilot can
give each cluster a ``Workload`` and a ``PodGroup``, so all of its pods are
scheduled together or not at all, with nothing else to install.

Unlike :ref:`Kueue <kubernetes-example-kueue>` and
:ref:`KAI Scheduler <kubernetes-example-kai>`, it has no queues or quotas.

Prerequisites
-------------

* Kubernetes 1.37 or later, with these enabled. Both are off by default in 1.37:

  * The ``GenericWorkload`` feature gate, on the API server, the controller
    manager and the scheduler.
  * The ``scheduling.k8s.io/v1beta1`` API, with
    ``--runtime-config=scheduling.k8s.io/v1beta1=true`` on the API server.

* Permission to get, create, patch and delete ``workloads`` and ``podgroups`` in
  ``scheduling.k8s.io``, in the namespace SkyPilot launches into. The SkyPilot
  Helm chart grants it by default for the cluster it is installed in, except in
  the case below.

.. note::

   ``helm upgrade --reuse-values`` keeps the ``rbac.namespaceRules`` of the
   previous release, so a release first installed with an older chart does not
   get the new permission. The same applies if you set ``rbac.namespaceRules``
   yourself. Before enabling workload-aware scheduling, add this rule to the
   list. Helm replaces lists instead of merging them, so pass the complete list,
   which ``helm get values <release> --all`` shows:

   .. code-block:: yaml

       rbac:
         namespaceRules:
           # ... the existing rules ...
           - apiGroups: ["scheduling.k8s.io"]
             resources: ["workloads", "podgroups"]
             verbs: ["get", "create", "patch", "delete"]

To try it on a local `kind <https://kind.sigs.k8s.io/>`_ cluster:

.. code-block:: yaml

    kind: Cluster
    apiVersion: kind.x-k8s.io/v1alpha4
    featureGates:
      GenericWorkload: true
    runtimeConfig:
      scheduling.k8s.io/v1beta1: "true"
    nodes:
    - role: control-plane
      image: kindest/node:v1.37.0
    - role: worker
      image: kindest/node:v1.37.0

Enabling it
-----------

Set it in the API server's ``~/.sky/config.yaml``, for one context or for all
contexts:

.. code-block:: yaml

    kubernetes:
      context_configs:
        my-context:
          workload_aware_scheduling:
            enabled: true

A task can also set it under ``config.kubernetes.workload_aware_scheduling``.

A launch into a context that does not serve the APIs fails over to the next
allowed context, if any.

Keeping pods close together
~~~~~~~~~~~~~~~~~~~~~~~~~~~

To place all of a cluster's pods in one topology domain, such as a rack, name
the node label that identifies the domain:

.. code-block:: yaml

    kubernetes:
      context_configs:
        my-context:
          workload_aware_scheduling:
            enabled: true
            topology_key: topology.kubernetes.io/rack

This also needs the ``TopologyAwareWorkloadScheduling`` feature gate, which is
alpha in 1.37, on the API server and the scheduler. SkyPilot refuses the launch
if the API server does not have it. The constraint is required: the cluster is
not scheduled if no domain has room for all of its pods.

How a launch works
------------------

1. SkyPilot creates a ``Workload`` and a ``PodGroup`` before the cluster's pods.
   Both are named like the cluster's pods, without the ``-head`` suffix, and
   have the same labels as the pods. ``minCount`` is the number of nodes.
2. SkyPilot creates the pods with ``spec.schedulingGroup`` set to the
   ``PodGroup``. The scheduler binds them once it has room for all of them.
3. If that does not happen within
   :ref:`provision_timeout <config-yaml-kubernetes-provision-timeout>`, the
   launch fails over to the next allowed context, if any. The default is 24
   hours, as with Kueue and KAI. Lower it to fail over sooner when a context is
   full.
4. ``sky down`` deletes the pods, the ``PodGroup`` and the ``Workload``.

When a launch recreates a lost pod of a running cluster, the pod joins the
cluster's existing ``PodGroup``. Relaunching onto a running cluster cannot
change its priority class or topology key. Run ``sky down`` first. A running
cluster that was launched without a ``PodGroup`` keeps running without one.

Jobs and serve controllers do not get a ``PodGroup``.

Priority and preemption
-----------------------

SkyPilot sets the ``PriorityClass`` of the pods, the ``PodGroup`` and the
``Workload`` from ``resources.priority_class``, so the ``PriorityClass`` must
exist.

The ``PodGroup`` has the ``all`` disruption mode: to make room for a more
important workload, the scheduler preempts all of a cluster's pods or none of
them. A :ref:`managed job <managed-jobs>` then recovers onto a new cluster.

Troubleshooting
---------------

``kubectl describe podgroups.scheduling.k8s.io <name>`` shows why the scheduler
has not placed the cluster, in the ``PodGroupInitiallyScheduled`` condition.
Use the full resource name: other schedulers also define a ``PodGroup``.

Limitations
-----------

* It cannot be combined with Kueue or KAI for the same cluster.
* It does not apply to SSH node pools, which ignore the setting.
* Do not set a different ``schedulerName`` in ``pod_config``, unless that
  scheduler supports ``PodGroup`` objects from ``scheduling.k8s.io``.

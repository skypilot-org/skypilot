"""Modules preloaded into the multiprocessing ``forkserver``.

When the executor uses the ``forkserver`` start method, this module is imported
*once* in the long-lived fork server process (see
``multiprocessing.set_forkserver_preload``). Every executor worker is then
forked from that server, so it inherits the already-imported ``sky`` package
and plugin modules copy-on-write instead of re-importing them on each start.
This turns worker startup from several CPU-seconds into a near-free fork and
lets many workers share the imported pages in memory.

IMPORTANT — this module must not open a socket or start a thread of its own.
The fork server is forked into every worker, so such state would be inherited
by all workers and corrupt their state. Two consequences:
- Importing ``sky`` in the API server reads the server config from the
  database when one is configured, and a pooled engine keeps that connection.
  ``sky.utils.db.db_utils`` gives every forked child fresh pools, so workers
  never share it.
- We only *import* plugin modules here; we do NOT call ``load_plugins`` (which
  also instantiates and installs plugins, and may start daemon threads / grab
  locks). Installation still happens per worker in ``executor_initializer``.
"""
import gc

# sky imports networkx lazily, on the first DAG a worker builds.
import networkx  # noqa: F401  pylint: disable=unused-import

# Heavy import shared by every executor worker. This is the dominant cost we
# want the fork server to pay once on behalf of all workers.
import sky  # noqa: F401  pylint: disable=unused-import

try:
    # Import (but do not install) the configured plugin modules, so a worker's
    # initializer (executor_initializer -> plugins.load_plugins) reuses the
    # already-imported modules instead of importing them afresh. Best-effort.
    from sky.server import plugins
    plugins.preload_plugin_modules()
except Exception:  # pylint: disable=broad-except
    pass

# Move everything imported above into a permanent GC generation so that
# reference-count churn on these long-lived objects does not dirty the shared
# copy-on-write pages after a fork, preserving the memory savings.
gc.freeze()

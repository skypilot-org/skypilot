import React, { useEffect, useState } from 'react';
import Link from 'next/link';
import PropTypes from 'prop-types';
import { getUserRole } from '@/data/connectors/client';
import {
  anyAccessCheckAllows,
  usePluginAccessChecks,
} from '@/plugins/PluginProvider';

// Links to a workspace's page for users who can open it from the workspaces
// list (admins, or anyone an access check allows), and to the list for others.
export function WorkspaceLink({ workspace, children }) {
  const checks = usePluginAccessChecks('workspaces.detail.open');
  const [canOpen, setCanOpen] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setCanOpen(false);
    (async () => {
      const { role } = await getUserRole();
      const allowed =
        role === 'admin' ||
        (await anyAccessCheckAllows(checks, { workspaceName: workspace }));
      if (!cancelled) setCanOpen(allowed);
    })();
    return () => {
      cancelled = true;
    };
  }, [workspace, checks]);

  return (
    <Link
      href={
        canOpen ? `/workspaces/${encodeURIComponent(workspace)}` : '/workspaces'
      }
    >
      {children}
    </Link>
  );
}

WorkspaceLink.propTypes = {
  workspace: PropTypes.string.isRequired,
  children: PropTypes.node,
};

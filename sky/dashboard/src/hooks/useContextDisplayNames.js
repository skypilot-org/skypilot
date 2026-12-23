import { useState, useEffect } from 'react';
import { getDashboardConfig } from '@/data/connectors/dashboard_config';

// Display names configured for Kubernetes contexts on the API server
// (kubernetes.context_configs.<context>.display_name), keyed by context name.
// Empty until the dashboard config (cached per session) has loaded.
export function useContextDisplayNames() {
  const [displayNames, setDisplayNames] = useState({});
  useEffect(() => {
    let cancelled = false;
    getDashboardConfig()
      .then((config) => {
        const names = config?.contextDisplayNames;
        if (!cancelled && names && Object.keys(names).length > 0) {
          setDisplayNames(names);
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, []);
  return displayNames;
}

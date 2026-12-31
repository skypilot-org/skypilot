// A Kubernetes context with a display name configured on the API server
// (kubernetes.context_configs.<context>.display_name) is shown by that name
// in the clusters table. Only the cell changes: the Infra filter keeps
// matching the context name.
jest.mock('next/router', () => ({
  __esModule: true,
  useRouter: () => ({ isReady: true, query: {}, asPath: '/clusters' }),
}));
jest.mock('@/lib/cache', () => ({
  __esModule: true,
  default: {
    get: jest.fn(),
    getCached: jest.fn(() => null),
    invalidate: jest.fn(),
    invalidateFunction: jest.fn(),
    setPreloader: jest.fn(),
  },
}));
jest.mock('@/plugins/PluginSlot', () => ({
  __esModule: true,
  PluginSlot: ({ fallback = null }) => fallback,
}));
jest.mock('@/plugins/PluginProvider', () => ({
  __esModule: true,
  usePluginComponents: () => [],
  useMergedTableColumns: (table, base, context) =>
    base.filter((col) => !col.conditional || context.shouldShowColumn(col.id)),
  usePluginRoute: () => null,
}));
jest.mock('@/data/connectors/dashboard_config', () => ({
  __esModule: true,
  getDashboardConfig: jest.fn(async () => ({
    externalLinks: [],
    localContexts: [],
    contextDisplayNames: {
      'cluster-a1b2c3d4': 'training-prod',
      'cluster-shared-1': 'shared',
      'cluster-shared-2': 'shared',
    },
  })),
}));

import { render, screen, waitFor, within } from '@testing-library/react';
import dashboardCache from '@/lib/cache';
import { getDashboardConfig } from '@/data/connectors/dashboard_config';
import { Clusters } from '@/components/clusters';

const cluster = (name, cloud, region) => ({
  cluster: name,
  name,
  status: 'UP',
  user: 'alice',
  user_hash: 'hash-alice',
  workspace: 'default',
  cloud,
  region,
  infra: `${cloud} (${region})`,
  full_infra: `${cloud} (${region})`,
  resources_str: '1x[CPU:2]',
  launched_at: 1700000000,
  autostop: -1,
  to_down: false,
});

const CLUSTERS = [
  cluster('named', 'Kubernetes', 'cluster-a1b2c3d4'),
  cluster('shared', 'Kubernetes', 'cluster-shared-1'),
  cluster('plain', 'Kubernetes', 'cluster-plain'),
  cluster('cloud', 'AWS', 'us-east-1'),
];

const openAt = async (search) => {
  window.history.replaceState({}, '', `/clusters${search}`);
  dashboardCache.get.mockImplementation(async (fn) => {
    const name = fn?.name || '';
    if (name.includes('Workspaces')) return {};
    return CLUSTERS;
  });
  render(<Clusters />);
  await waitFor(() => expect(getDashboardConfig).toHaveBeenCalled());
};

const rowOf = (name) =>
  within(screen.getByRole('table')).getByText(name).closest('tr');

describe('clusters table context display names', () => {
  beforeEach(() => {
    jest.clearAllMocks();
  });
  afterEach(() => {
    window.history.replaceState({}, '', '/clusters');
  });

  it('shows the display name in the Infra column', async () => {
    await openAt('?owner=all');
    await waitFor(() =>
      expect(rowOf('named').textContent).toContain('Kubernetes (training-prod)')
    );
    expect(rowOf('named').textContent).not.toContain('cluster-a1b2c3d4');
    // The link still goes to the infra page.
    expect(
      within(rowOf('named')).getByText('Kubernetes').getAttribute('href')
    ).toBe('/infra');
    // A shared display name is shown with the context name.
    expect(rowOf('shared').textContent).toContain(
      'Kubernetes (shared, cluster-shared-1)'
    );
    // No display name: as before.
    expect(rowOf('plain').textContent).toContain('Kubernetes (cluster-plain)');
    expect(rowOf('cloud').textContent).toContain('AWS (us-east-1)');
  });

  it('keeps filtering by the context name', async () => {
    await openAt('?owner=all&infra=cluster-a1b2c3d4');
    await waitFor(() =>
      expect(rowOf('named').textContent).toContain('Kubernetes (training-prod)')
    );
    const table = within(screen.getByRole('table'));
    expect(table.queryByText('plain')).toBeNull();
    expect(table.queryByText('cloud')).toBeNull();
  });
});

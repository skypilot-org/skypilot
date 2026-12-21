// A Kubernetes context with a display name configured on the API server
// (kubernetes.context_configs.<context>.display_name) is shown by that name
// in the managed jobs table. Only the cell changes: the Infra filter and its
// options keep the context name, which is what the server matches.
jest.mock('next/router', () => ({
  __esModule: true,
  useRouter: () => ({
    isReady: true,
    query: {},
    asPath: '/jobs',
    push: jest.fn(),
  }),
}));
jest.mock('@/lib/cache', () => ({
  __esModule: true,
  default: {
    get: jest.fn(async () => []),
    getCached: jest.fn(() => null),
    invalidate: jest.fn(),
    invalidateFunction: jest.fn(),
    setPreloader: jest.fn(),
  },
}));
jest.mock('@/lib/cache-preloader', () => ({
  __esModule: true,
  default: {
    preloadForPage: jest.fn(() => Promise.resolve()),
    backgroundPreload: jest.fn(),
  },
}));
jest.mock('@/data/connectors/client', () => ({
  ...jest.requireActual('@/data/connectors/client'),
  getCurrentUserInfo: jest.fn(async () => ({ id: 'local', name: 'local' })),
}));
jest.mock('@/plugins/PluginSlot', () => ({
  __esModule: true,
  PluginSlot: ({ fallback = null }) => fallback,
}));
jest.mock('@/plugins/PluginProvider', () => ({
  __esModule: true,
  usePluginComponents: () => [],
  useTableColumns: () => [],
  useMergedTableColumns: (page, baseColumns, context = {}) =>
    baseColumns.filter((col) =>
      col.conditional ? !!context.shouldShowColumn?.(col.id) : true
    ),
  usePluginTableFilters: (() => {
    const empty = [];
    return () => empty;
  })(),
  usePluginRoute: () => null,
  getDataEnhancements: () => [],
}));
jest.mock('@/data/connectors/jobs', () => ({
  __esModule: true,
  getManagedJobs: jest.fn(async () => ({ jobs: [], controllerStopped: false })),
  getPoolStatus: jest.fn(async () => []),
  streamManagedJobLogs: jest.fn(),
  handleJobAction: jest.fn(),
  statusGroups: {
    active: ['PENDING', 'RUNNING', 'RECOVERING', 'SUBMITTED', 'STARTING'],
    finished: ['SUCCEEDED', 'FAILED', 'CANCELLED'],
  },
}));
jest.mock('@/data/connectors/dashboard_config', () => ({
  __esModule: true,
  getDashboardConfig: jest.fn(async () => ({
    externalLinks: [],
    localContexts: [],
    contextDisplayNames: {
      'cluster-a1b2c3d4': 'training-prod',
      'ctx-1': 'shared',
      'ctx-2': 'shared',
    },
  })),
}));

const getPaginatedJobs = jest.fn();
jest.mock('@/lib/jobs-cache-manager', () => ({
  __esModule: true,
  default: {
    getPaginatedJobs: (...args) => getPaginatedJobs(...args),
    prefetchNextPage: jest.fn(async () => {}),
    invalidateCache: jest.fn(),
  },
}));

import { render, screen, waitFor, within } from '@testing-library/react';
import { ManagedJobsTable } from '@/components/jobs';

const job = (id, name, cloud, region) => ({
  id,
  task_job_id: id,
  name,
  task: name,
  user: 'lb',
  user_hash: 'lb',
  status: 'RUNNING',
  workspace: 'default',
  cloud,
  region,
  infra: `${cloud} (${region})`,
  full_infra: `${cloud} (${region}) (1xH100)`,
  accelerators: {},
  labels: {},
  submitted_at: new Date(),
  events: [],
  links: {},
  recoveries: 0,
});

const JOBS = [
  job(1, 'named-job', 'Kubernetes', 'cluster-a1b2c3d4'),
  job(2, 'shared-job', 'Kubernetes', 'ctx-2'),
  job(3, 'plain-job', 'Kubernetes', 'cluster-plain'),
  job(4, 'slurm-job', 'Slurm', 'prod-gpu'),
];

const renderTable = (setValueList) =>
  render(
    <ManagedJobsTable
      filters={[]}
      view={{ owner: 'all' }}
      setView={jest.fn()}
      setLoading={jest.fn()}
      onRefresh={jest.fn()}
      poolsData={[]}
      setValueList={setValueList}
    />
  );

const rowOf = (name) =>
  within(screen.getByRole('table')).getByText(name).closest('tr');

describe('managed jobs table context display names', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    getPaginatedJobs.mockResolvedValue({
      jobs: JOBS,
      total: JOBS.length,
      totalNoFilter: JOBS.length,
      statusCounts: { RUNNING: JOBS.length },
      controllerStopped: false,
      hasNext: false,
    });
  });

  it('shows the display name in the Infra column', async () => {
    renderTable(jest.fn());
    await waitFor(() =>
      expect(rowOf('named-job').textContent).toContain(
        'Kubernetes (training-prod)'
      )
    );
    expect(rowOf('named-job').textContent).not.toContain('cluster-a1b2c3d4');
    // The link still goes to the infra page.
    expect(
      within(rowOf('named-job')).getByText('Kubernetes').getAttribute('href')
    ).toBe('/infra');
    // A shared display name is shown with the context name.
    expect(rowOf('shared-job').textContent).toContain(
      'Kubernetes (shared, ctx-2)'
    );
    // No display name: as before.
    expect(rowOf('plain-job').textContent).toContain(
      'Kubernetes (cluster-plain)'
    );
    expect(rowOf('slurm-job').textContent).toContain('Slurm (prod-gpu)');
  });

  it('keeps the context name in the Infra filter options', async () => {
    const setValueList = jest.fn();
    renderTable(setValueList);
    await waitFor(() =>
      expect(rowOf('named-job').textContent).toContain(
        'Kubernetes (training-prod)'
      )
    );
    const published = setValueList.mock.calls
      .map(([v]) => (typeof v === 'function' ? null : v))
      .filter((v) => v && v.infra && v.infra.length)
      .pop();
    expect(published.infra).toEqual([
      'kubernetes/cluster-a1b2c3d4',
      'kubernetes/cluster-plain',
      'kubernetes/ctx-2',
      'slurm/prod-gpu',
    ]);
  });
});

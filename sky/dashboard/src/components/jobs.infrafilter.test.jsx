// The Infra filter on the managed jobs page is a server-side match: the queue
// endpoint is paginated by the jobs controller, so anything the page filtered
// itself would only ever narrow the current page. These drive the rendered
// page to pin that down -- the filter reaches the server, the page shows back
// exactly what the server returned, and a controller too old to apply the
// filter is reported rather than papered over with an unfiltered table.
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
    // The Refresh button chains off this, so it has to be thenable.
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
  // Honour `fallback` so the built-in rendering a slot wraps (e.g. the
  // Infra cell) stays under test when no plugin is registered.
  PluginSlot: ({ fallback = null }) => fallback,
}));
jest.mock('@/plugins/PluginProvider', () => ({
  __esModule: true,
  usePluginComponents: () => [],
  useTableColumns: () => [],
  // These assert on the rows themselves, so the page's own columns have to
  // render. With no plugin columns to merge, the real hook reduces to dropping
  // the conditional ones the page turned off.
  useMergedTableColumns: (page, baseColumns, context = {}) =>
    baseColumns.filter((col) =>
      col.conditional ? !!context.shouldShowColumn?.(col.id) : true
    ),
  // Stable identity, like the real (memoized) hook: a fresh array per render
  // would churn the fetch effect's dependencies into a loop.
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
    active: [
      'PENDING',
      'RUNNING',
      'RECOVERING',
      'SUBMITTED',
      'STARTING',
      'CANCELLING',
    ],
    finished: [
      'SUCCEEDED',
      'FAILED',
      'CANCELLED',
      'FAILED_SETUP',
      'FAILED_PRECHECKS',
      'FAILED_NO_RESOURCE',
      'FAILED_CONTROLLER',
    ],
  },
}));

const getPaginatedJobs = jest.fn();
jest.mock('@/lib/jobs-cache-manager', () => ({
  __esModule: true,
  isServerSorted: jest.requireActual('@/lib/jobs-cache-manager').isServerSorted,
  default: {
    getPaginatedJobs: (...args) => getPaginatedJobs(...args),
    prefetchNextPage: jest.fn(async () => {}),
    invalidateCache: jest.fn(),
  },
}));

import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react';
import { getCurrentUserInfo } from '@/data/connectors/client';
import cachePreloader from '@/lib/cache-preloader';
import {
  ManagedJobs,
  ManagedJobsTable,
  JOB_FILTER_SCHEMA,
  jobInfraSpec,
} from '@/components/jobs';

const job = (id, name, cloud, region, accelerators) => ({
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
  full_infra: `${cloud} (${region}) (${accelerators})`,
  accelerators: {},
  labels: {},
  submitted_at: new Date(),
  events: [],
  links: {},
  recoveries: 0,
});

const PAGE = [
  job(1, 'ocmask-lm80', 'Slurm', 'prod-gpu', '8xB300'),
  job(2, 'train-llama', 'Kubernetes', 'cluster-2', '1xH100'),
];

const respondWith = (jobs, infraOptions) =>
  getPaginatedJobs.mockResolvedValue({
    jobs,
    total: jobs.length,
    totalNoFilter: 223,
    statusCounts: { RUNNING: jobs.length },
    controllerStopped: false,
    hasNext: false,
    ...(infraOptions === undefined ? {} : { infraOptions }),
  });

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

const publishedInfra = (setValueList) => () =>
  setValueList.mock.calls
    .map(([v]) => (typeof v === 'function' ? null : v))
    .filter((v) => v && v.infra && v.infra.length)
    .pop();

const openAt = async (query) => {
  window.history.replaceState({}, '', `/jobs${query}`);
  render(<ManagedJobs />);
  await waitFor(() =>
    expect(screen.getByPlaceholderText('Filter jobs')).toBeTruthy()
  );
};

const lastParams = () =>
  getPaginatedJobs.mock.calls[getPaginatedJobs.mock.calls.length - 1][0];

describe('managed jobs Infra filter', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    getCurrentUserInfo.mockResolvedValue({ id: 'local', name: 'local' });
    cachePreloader.preloadForPage.mockResolvedValue(undefined);
    respondWith(PAGE);
    window.history.replaceState({}, '', '/jobs');
  });

  it('offers Infra as a filter property', () => {
    expect(JOB_FILTER_SCHEMA.map((f) => f.key)).toContain('infra');
  });

  it('shows loading from the first paint through identity, Mine, and count lookup', async () => {
    const deferred = () => {
      let resolve;
      const promise = new Promise((done) => {
        resolve = done;
      });
      return { promise, resolve };
    };
    const identity = deferred();
    const mine = deferred();
    const everyone = deferred();
    getCurrentUserInfo.mockReturnValue(identity.promise);
    getPaginatedJobs.mockImplementation((params) =>
      params.userMatch ? mine.promise : everyone.promise
    );
    const expectLoading = () => {
      expect(screen.queryByText('No active jobs')).toBeNull();
      expect(
        screen.queryByText("You haven't submitted any managed jobs yet.")
      ).toBeNull();
      expect(screen.getAllByText('Loading...').length).toBeGreaterThan(0);
    };
    render(<ManagedJobs />);
    // The initial paint must not mistake an unresolved identity for no jobs.
    expectLoading();
    expect(getPaginatedJobs).not.toHaveBeenCalled();
    await act(async () =>
      identity.resolve({ id: 'alice', name: 'alice@example.com' })
    );
    await waitFor(() => expect(getPaginatedJobs).toHaveBeenCalled());
    expectLoading();
    const empty = {
      jobs: [],
      total: 0,
      totalNoFilter: 0,
      statusCounts: {},
      controllerStopped: false,
      hasNext: false,
    };
    await act(async () => mine.resolve(empty));
    await waitFor(() => expect(lastParams().limit).toBe(1));
    expectLoading();
    await act(async () =>
      everyone.resolve({ ...empty, total: 1, totalNoFilter: 1 })
    );
    expect(
      await screen.findByText("You haven't submitted any managed jobs yet.")
    ).toBeTruthy();
    expect(screen.queryByText('No active jobs')).toBeNull();
    expect(screen.queryAllByText('Loading...')).toHaveLength(0);
  });

  it('says the filters match nothing, not that you have no jobs', async () => {
    getCurrentUserInfo.mockResolvedValue({
      id: 'alice',
      name: 'alice@example.com',
    });
    const empty = {
      jobs: [],
      total: 0,
      totalNoFilter: 0,
      statusCounts: {},
      controllerStopped: false,
      hasNext: false,
    };
    // Alice has jobs, and so does everyone else: only the filter empties it.
    getPaginatedJobs.mockImplementation((params) =>
      Promise.resolve(
        params.nameMatch
          ? empty
          : { ...empty, total: 5, totalNoFilter: 5, jobs: PAGE }
      )
    );
    await openAt('?name=zz-no-match');
    expect(await screen.findByText('No jobs match your filters')).toBeTruthy();
    expect(
      screen.queryByText("You haven't submitted any managed jobs yet.")
    ).toBeNull();
    expect(screen.queryByRole('button', { name: 'View all jobs' })).toBeNull();

    // The empty state's own button, not the chips row's.
    const emptyState = screen
      .getByText('No jobs match your filters')
      .closest('td');
    fireEvent.click(
      within(emptyState).getByRole('button', { name: 'Clear filters' })
    );
    await waitFor(() =>
      expect(new URLSearchParams(window.location.search).get('name')).toBe(null)
    );
    expect(await screen.findByText('ocmask-lm80')).toBeTruthy();
    expect(screen.queryByText('No jobs match your filters')).toBeNull();
  });

  it('treats a status pill as a filter and clears it with the chips', async () => {
    const empty = {
      jobs: [],
      total: 0,
      totalNoFilter: 0,
      statusCounts: {},
      controllerStopped: false,
      hasNext: false,
    };
    // Status pills live in `view.status`, not in the filter chips.
    getPaginatedJobs.mockImplementation((params) =>
      Promise.resolve(
        params.statuses || params.nameMatch
          ? empty
          : { ...empty, total: 5, totalNoFilter: 5, jobs: PAGE }
      )
    );
    await openAt('?owner=all&status=SUCCEEDED&name=zz-no-match');
    expect(await screen.findByText('No jobs match your filters')).toBeTruthy();
    expect(screen.queryByText('No active jobs')).toBeNull();

    const emptyState = screen
      .getByText('No jobs match your filters')
      .closest('td');
    fireEvent.click(
      within(emptyState).getByRole('button', { name: 'Clear filters' })
    );
    await waitFor(() => {
      const params = new URLSearchParams(window.location.search);
      expect(params.get('name')).toBe(null);
      expect(params.get('status')).toBe(null);
    });
    expect(await screen.findByText('ocmask-lm80')).toBeTruthy();
  });

  it('keeps the Active toggle when Clear filters removes the chips', async () => {
    getPaginatedJobs.mockImplementation((params) =>
      Promise.resolve({
        jobs: params.nameMatch ? [] : PAGE,
        total: params.nameMatch ? 0 : 2,
        totalNoFilter: 2,
        statusCounts: {},
        controllerStopped: false,
        hasNext: false,
      })
    );
    await openAt('?owner=all&status=active&name=zz-no-match');
    const emptyState = (
      await screen.findByText('No jobs match your filters')
    ).closest('td');
    fireEvent.click(
      within(emptyState).getByRole('button', { name: 'Clear filters' })
    );
    await waitFor(() =>
      expect(new URLSearchParams(window.location.search).get('name')).toBe(null)
    );
    expect(new URLSearchParams(window.location.search).get('status')).toBe(
      'active'
    );
  });

  it('says no jobs match when only a status pill empties the table', async () => {
    getPaginatedJobs.mockImplementation((params) =>
      Promise.resolve({
        jobs: params.statuses ? [] : PAGE,
        total: params.statuses ? 0 : 2,
        totalNoFilter: 2,
        statusCounts: {},
        controllerStopped: false,
        hasNext: false,
      })
    );
    await openAt('?owner=all&status=SUCCEEDED');
    expect(await screen.findByText('No jobs match your filters')).toBeTruthy();
    expect(screen.queryByText('No active jobs')).toBeNull();
  });

  it('shows loading immediately on a direct All Jobs page refresh', async () => {
    let resolveIdentity;
    let resolveJobs;
    getCurrentUserInfo.mockReturnValue(
      new Promise((resolve) => {
        resolveIdentity = resolve;
      })
    );
    getPaginatedJobs.mockReturnValue(
      new Promise((resolve) => {
        resolveJobs = resolve;
      })
    );
    window.history.replaceState({}, '', '/jobs?owner=all');
    render(<ManagedJobs />);
    expect(screen.queryByText('No active jobs')).toBeNull();
    expect(screen.getAllByText('Loading...').length).toBeGreaterThan(0);
    expect(getPaginatedJobs).not.toHaveBeenCalled();
    await act(async () =>
      resolveIdentity({ id: 'alice', name: 'alice@example.com' })
    );
    await waitFor(() => expect(getPaginatedJobs).toHaveBeenCalled());
    expect(lastParams().userMatch).toBeFalsy();
    expect(screen.queryByText('No active jobs')).toBeNull();
    expect(screen.getAllByText('Loading...').length).toBeGreaterThan(0);
    await act(async () =>
      resolveJobs({
        jobs: PAGE,
        total: PAGE.length,
        totalNoFilter: PAGE.length,
        statusCounts: { RUNNING: PAGE.length },
        controllerStopped: false,
        hasNext: false,
      })
    );
    expect(await screen.findByText('ocmask-lm80')).toBeTruthy();
    expect(screen.queryByText('No active jobs')).toBeNull();
    expect(screen.queryAllByText('Loading...')).toHaveLength(0);
  });

  it('fetches All Jobs immediately even while unrelated preloads are pending', async () => {
    getCurrentUserInfo.mockResolvedValue({
      id: 'alice',
      name: 'alice@example.com',
    });
    cachePreloader.preloadForPage.mockReturnValue(new Promise(() => {}));
    let resolveEveryone;
    const everyone = new Promise((resolve) => {
      resolveEveryone = resolve;
    });
    const empty = {
      jobs: [],
      total: 0,
      totalNoFilter: 0,
      statusCounts: {},
      controllerStopped: false,
      hasNext: false,
    };
    getPaginatedJobs.mockImplementation((params) => {
      if (params.userMatch) return Promise.resolve(empty);
      if (params.limit === 1)
        return Promise.resolve({ ...empty, total: 1, totalNoFilter: 1 });
      return everyone;
    });
    await openAt('');
    fireEvent.click(
      await screen.findByRole('button', { name: 'View all jobs' })
    );
    await waitFor(() =>
      expect(
        getPaginatedJobs.mock.calls.some(
          ([params]) => !params.userMatch && params.limit === 10
        )
      ).toBe(true)
    );
    expect(screen.queryByText('No active jobs')).toBeNull();
    expect(screen.getAllByText('Loading...').length).toBeGreaterThan(0);
    // Clicking the already-selected scope must not orphan its pending request.
    fireEvent.click(screen.getByRole('tab', { name: 'All Jobs' }));
    await act(async () =>
      resolveEveryone({
        ...empty,
        jobs: [
          job(123, 'scope-switch-job', 'Kubernetes', 'cluster-2', '1xH100'),
        ],
        total: 1,
        totalNoFilter: 1,
      })
    );
    expect(await screen.findByText('scope-switch-job')).toBeTruthy();
    expect(screen.queryByText('No active jobs')).toBeNull();
    expect(screen.queryAllByText('Loading...')).toHaveLength(0);
  });

  it('sends the spec to the server rather than matching it here', async () => {
    await openAt('?owner=all&infra=k8s/cluster-2');
    await waitFor(() =>
      expect(lastParams()).toEqual(
        expect.objectContaining({ infraMatch: 'k8s/cluster-2' })
      )
    );
  });

  it('sends nothing when no infra is named', async () => {
    await openAt('?owner=all');
    await waitFor(() =>
      expect(lastParams()).toEqual(
        expect.objectContaining({ infraMatch: undefined })
      )
    );
  });

  // The server has already filtered and paginated. Re-filtering here would
  // narrow the page a second time and drop rows the server meant to show.
  it('renders every row the server returned, filter or not', async () => {
    await openAt('?owner=all&infra=slurm');
    await waitFor(() => expect(screen.queryByText('ocmask-lm80')).toBeTruthy());
    expect(screen.queryByText('train-llama')).toBeTruthy();
  });

  it('reports a controller too old to filter, instead of an empty table', async () => {
    const err = new Error(
      'The jobs controller does not support filtering managed jobs by ' +
        'infra. Launching your next managed job updates the controller ' +
        'automatically; try this filter again after that.'
    );
    err.infraFilterUnsupported = true;
    getPaginatedJobs.mockRejectedValue(err);

    await openAt('?owner=all&infra=slurm');
    await waitFor(() =>
      expect(
        screen.getAllByText(/updates the controller automatically/).length
      ).toBeGreaterThan(0)
    );
    expect(screen.getByText(/Cannot filter these jobs by infra/)).toBeTruthy();
    expect(screen.queryByText('No active jobs')).toBeNull();
  });

  // Devin review, comment 2: the report is cleared only on the reachable
  // branch, so a controller that stops after refusing the filter renders both
  // messages at once -- one of them describing a filter attempt that is no
  // longer why the table is empty.
  it('clears that report when the controller goes away too', async () => {
    const err = new Error('The jobs controller is too old to filter by infra.');
    err.infraFilterUnsupported = true;
    getPaginatedJobs.mockRejectedValue(err);

    await openAt('?owner=all&infra=slurm');
    await waitFor(() =>
      expect(
        screen.getAllByText(/too old to filter by infra/).length
      ).toBeGreaterThan(0)
    );

    // The controller stops while the report is on screen.
    respondWith([]);
    getPaginatedJobs.mockResolvedValue({
      jobs: [],
      total: 0,
      totalNoFilter: 0,
      statusCounts: {},
      controllerStopped: true,
      hasNext: false,
    });
    fireEvent.click(screen.getByRole('button', { name: /refresh/i }));

    await waitFor(() =>
      expect(screen.queryAllByText(/too old to filter by infra/)).toHaveLength(
        0
      )
    );
  });

  it('clears that report once a filter succeeds again', async () => {
    const err = new Error('too old');
    err.infraFilterUnsupported = true;
    getPaginatedJobs.mockRejectedValueOnce(err);
    respondWith(PAGE);

    await openAt('?owner=all&infra=slurm');
    await screen.findByText(/Cannot filter these jobs by infra/);
    fireEvent.click(screen.getByRole('button', { name: /refresh/i }));
    await waitFor(() => expect(screen.queryByText('ocmask-lm80')).toBeTruthy());
    expect(screen.queryByText(/Cannot filter these jobs by infra/)).toBeNull();
  });
});

// The values the Infra box offers have to be in the same syntax the box is
// matched in. They are not the rendered Infra cell: the server parses the box
// with `InfraInfo.from_str`, so picking `AWS (us-east-1)` off the list would
// send a cloud named `aws (us-east-1)` and empty the table.
describe('jobInfraSpec', () => {
  it('renders a cloud and region as an --infra spec', () => {
    expect(jobInfraSpec(job(1, 'a', 'AWS', 'us-east-1'))).toBe('aws/us-east-1');
  });

  it('never offers the rendered Infra cell', () => {
    const row = job(1, 'a', 'AWS', 'us-east-1');
    expect(jobInfraSpec(row)).not.toBe(row.infra);
  });

  it('keeps a Kubernetes context verbatim, underscores and all', () => {
    expect(
      jobInfraSpec(job(1, 'a', 'Kubernetes', 'gke_sky-dev_us-central1-c_alpha'))
    ).toBe('kubernetes/gke_sky-dev_us-central1-c_alpha');
  });

  it('drops the ssh- prefix that from_str puts back', () => {
    expect(jobInfraSpec(job(1, 'a', 'SSH', 'ssh-my-pool'))).toBe('ssh/my-pool');
  });

  it('names the cloud alone when the job has no region', () => {
    expect(jobInfraSpec(job(1, 'a', 'Slurm', ''))).toBe('slurm');
    expect(jobInfraSpec(job(1, 'a', 'Slurm', '-'))).toBe('slurm');
  });

  it('offers nothing for a job that never got placed', () => {
    expect(jobInfraSpec(job(1, 'a', '', ''))).toBeNull();
  });
});

describe('the Infra suggestions the table publishes', () => {
  it('are specs, so picking one filters instead of emptying the table', async () => {
    respondWith([
      job(1, 'ocmask-lm80', 'Slurm', 'prod-gpu', '8xB300'),
      job(2, 'train-llama', 'Kubernetes', 'cluster-2', '1xH100'),
      job(3, 'nccl-test', 'SSH', 'ssh-my-pool', '8xA100'),
    ]);
    const setValueList = jest.fn();
    renderTable(setValueList);
    const published = publishedInfra(setValueList);

    await waitFor(() => expect(published()).toBeTruthy());
    expect(published().infra).toEqual([
      'kubernetes/cluster-2',
      'slurm/prod-gpu',
      'ssh/my-pool',
    ]);
  });

  // The page can only ever see its own page of a paginated queue, so the
  // authoritative list is the one the server computed over the whole filtered
  // set. It wins whenever it is there.
  it('prefers the list the server computed over the whole queue', async () => {
    respondWith(
      [job(1, 'ocmask-lm80', 'Slurm', 'prod-gpu', '8xB300')],
      ['aws/us-east-1', 'kubernetes/coreweave-dev', 'slurm/prod-gpu']
    );
    const setValueList = jest.fn();
    renderTable(setValueList);
    const published = publishedInfra(setValueList);

    await waitFor(() => expect(published()).toBeTruthy());
    // Not just `slurm/prod-gpu`, which is all this page of rows could show.
    expect(published().infra).toEqual([
      'aws/us-east-1',
      'kubernetes/coreweave-dev',
      'slurm/prod-gpu',
    ]);
  });

  it('falls back to its rows when the server sends no list', async () => {
    respondWith([job(1, 'ocmask-lm80', 'Slurm', 'prod-gpu', '8xB300')]);
    const setValueList = jest.fn();
    renderTable(setValueList);
    const published = publishedInfra(setValueList);

    await waitFor(() => expect(published()).toBeTruthy());
    expect(published().infra).toEqual(['slurm/prod-gpu']);
  });
});

describe('managed jobs Resources sort', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    getCurrentUserInfo.mockResolvedValue({ id: 'local', name: 'local' });
  });

  it('asks the server, largest first, and keeps the order it returns', async () => {
    const task = (id, index, requested_resources, extra = {}) => ({
      ...job(id, `job-${id}`, 'Kubernetes', 'cluster-2', ''),
      task_job_id: `${id}-${index}`,
      requested_resources,
      ...extra,
    });
    // As the server orders them. Job 2 ranks by the job it launched.
    respondWith([
      task(2, 0, '1x[CPU:4]'),
      task(2, 1, '16x[H100:8]'),
      task(3, 0, '64x[B200:8]', { root_job_id: 2, dynamic_task_index: 2 }),
      task(1, 0, '8x[B200:8]'),
      task(4, 0, '1x[tpu-v4-16:1]'),
      task(5, 0, '1x[CPU:0.25+]'),
      task(5, 1, '1x[CPU:.5+]'),
    ]);
    renderTable();
    fireEvent.click(await screen.findByText(/^Resources/));
    await waitFor(() =>
      expect(lastParams()).toMatchObject({
        sortBy: 'resources',
        sortOrder: 'desc',
      })
    );
    const shown = () =>
      screen.getAllByText(/^\d+x\[/).map((cell) => cell.textContent);
    const order = [
      '64x[B200:8] (+2 more)',
      '8x[B200:8]',
      '1x[tpu-v4-16:1]',
      '1x[CPU:.5+] (+1 more)',
    ];
    await waitFor(() => expect(shown()).toEqual(order));

    fireEvent.click(screen.getByText('Resources ↓'));
    await waitFor(() => expect(lastParams().sortOrder).toBe('asc'));
    expect(shown()).toEqual(order);
  });
});

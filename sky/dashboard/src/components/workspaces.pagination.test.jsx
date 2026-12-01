// The Workspaces list renders before the enabled-clouds batch returns, and
// pages on the client over the full, searched and sorted list.
jest.mock('next/router', () => ({
  __esModule: true,
  useRouter: () => ({
    isReady: true,
    query: {},
    asPath: '/workspaces',
    push: jest.fn(),
  }),
}));

const mockGetWorkspaces = jest.fn();
const mockGetEnabledCloudsBatch = jest.fn();
const mockDeleteWorkspace = jest.fn();
jest.mock('@/data/connectors/workspaces', () => ({
  __esModule: true,
  getWorkspaces: (...args) => mockGetWorkspaces(...args),
  getEnabledCloudsBatch: (...args) => mockGetEnabledCloudsBatch(...args),
  deleteWorkspace: (...args) => mockDeleteWorkspace(...args),
  updateWorkspace: jest.fn(),
}));
jest.mock('@/data/connectors/clusters', () => ({
  __esModule: true,
  getClusters: jest.fn(async () => []),
}));
jest.mock('@/data/connectors/jobs', () => ({
  __esModule: true,
  getManagedJobs: jest.fn(async () => ({ jobs: [] })),
}));
jest.mock('@/lib/cache', () => {
  const cache = {
    get: (fn, args = []) => fn(...args),
    invalidate: jest.fn(),
    invalidateFunction: jest.fn(),
  };
  return { __esModule: true, default: cache, dashboardCache: cache };
});
jest.mock('@/lib/cache-preloader', () => ({
  __esModule: true,
  default: { preloadForPage: jest.fn(async () => {}) },
}));
jest.mock('@/data/connectors/client', () => ({
  __esModule: true,
  apiClient: {
    get: jest.fn(async () => ({
      ok: true,
      json: async () => ({ role: 'admin', name: 'Admin' }),
    })),
  },
}));
jest.mock('@/plugins/PluginProvider', () => ({
  __esModule: true,
  anyAccessCheckAllows: jest.fn(async () => false),
  usePluginAccessChecks: () => [],
  usePluginComponents: () => [],
}));
jest.mock('@/plugins/PluginSlot', () => ({
  __esModule: true,
  PluginSlot: ({ fallback = null }) => fallback,
}));

import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { Workspaces } from '@/components/workspaces';
import cachePreloader from '@/lib/cache-preloader';

const names = (n) =>
  Array.from({ length: n }, (_, i) => `ws-${String(i).padStart(2, '0')}`);

function workspacesConfig(n) {
  return Object.fromEntries(names(n).map((name) => [name, { private: false }]));
}

// Workspace rows on the current page, by their name buttons.
const rowNames = () =>
  screen
    .getAllByRole('button')
    .map((b) => b.textContent)
    .filter((t) => /^ws-\d\d$/.test(t));

// The pager's next button has only an arrow icon.
const nextPage = () =>
  document.querySelector('path[d="M9 18l6-6-6-6"]').closest('button');

beforeEach(() => {
  window.localStorage.clear();
  mockGetWorkspaces.mockResolvedValue(workspacesConfig(65));
  mockGetEnabledCloudsBatch.mockResolvedValue({});
  mockDeleteWorkspace.mockReset();
});

const sorted = (a) => [...a].sort();

test('rows render while the enabled-clouds batch is still pending', async () => {
  mockGetEnabledCloudsBatch.mockReturnValue(new Promise(() => {}));
  render(<Workspaces />);
  await screen.findByText('1 – 30 of 65');
  const row = screen.getByRole('button', { name: rowNames()[0] }).closest('tr');
  expect(within(row).getAllByRole('progressbar').length).toBeGreaterThan(0);
  // Same args as the cache preloader, so its cached result is reused.
  expect(mockGetEnabledCloudsBatch).toHaveBeenCalledWith(names(65), false);
});

test('rows render without waiting for the page preload', async () => {
  cachePreloader.preloadForPage.mockReturnValueOnce(new Promise(() => {}));
  render(<Workspaces />);
  expect(await screen.findByText('1 – 30 of 65')).toBeTruthy();
});

test('a workspace named constructor renders while the batch is pending', async () => {
  mockGetWorkspaces.mockResolvedValue({ constructor: { private: false } });
  mockGetEnabledCloudsBatch.mockReturnValue(new Promise(() => {}));
  render(<Workspaces />);
  expect(await screen.findByText('1 – 1 of 1')).toBeTruthy();
  expect(screen.getByRole('button', { name: 'constructor' })).toBeTruthy();
});

test('the Infra column fills in when the batch returns', async () => {
  mockGetEnabledCloudsBatch.mockResolvedValue(
    Object.fromEntries(names(65).map((n) => [n, ['AWS']]))
  );
  render(<Workspaces />);
  await screen.findByText('1 – 30 of 65');
  const row = screen.getByRole('button', { name: rowNames()[0] }).closest('tr');
  expect(await within(row).findByText('AWS')).toBeTruthy();
});

test('pages through the full list, 30 rows by default', async () => {
  render(<Workspaces />);
  await screen.findByText('1 – 30 of 65');
  const seen = [rowNames()];
  for (const range of ['31 – 60 of 65', '61 – 65 of 65']) {
    await act(async () => {
      fireEvent.click(nextPage());
    });
    expect(screen.getByText(range)).toBeTruthy();
    seen.push(rowNames());
  }
  expect(seen.map((rows) => rows.length)).toEqual([30, 30, 5]);
  expect(sorted(seen.flat())).toEqual(names(65));
});

test('the table opens sorted by name, A to Z', async () => {
  render(<Workspaces />);
  await screen.findByText('1 – 30 of 65');
  expect(rowNames()).toEqual(names(30));
});

test('a search matches every page and returns to page 1', async () => {
  render(<Workspaces />);
  await screen.findByText('1 – 30 of 65');
  await act(async () => {
    fireEvent.click(nextPage());
    fireEvent.click(nextPage());
  });
  expect(screen.getByText('61 – 65 of 65')).toBeTruthy();
  await act(async () => {
    fireEvent.change(screen.getByPlaceholderText('Filter workspaces'), {
      target: { value: 'ws-0' },
    });
  });
  expect(sorted(rowNames())).toEqual(names(10));
  expect(screen.getByText('1 – 10 of 10')).toBeTruthy();
});

test('the page size is remembered', async () => {
  const { unmount } = render(<Workspaces />);
  await screen.findByText('1 – 30 of 65');
  await act(async () => {
    fireEvent.change(screen.getByRole('combobox'), {
      target: { value: '100' },
    });
  });
  expect(rowNames()).toHaveLength(65);
  unmount();

  render(<Workspaces />);
  await screen.findByText('1 – 65 of 65');
  expect(rowNames()).toHaveLength(65);
});

test('deleting the only row on the last page moves to the page before', async () => {
  // 61 workspaces: the last page holds one row.
  mockGetWorkspaces.mockResolvedValue(workspacesConfig(61));
  render(<Workspaces />);
  await screen.findByText('1 – 30 of 61');
  await act(async () => {
    fireEvent.click(nextPage());
    fireEvent.click(nextPage());
  });
  expect(screen.getByText('61 – 61 of 61')).toBeTruthy();
  const [last] = rowNames();

  const remaining = workspacesConfig(61);
  delete remaining[last];
  mockGetWorkspaces.mockResolvedValue(remaining);
  const row = screen.getByRole('button', { name: last }).closest('tr');
  await act(async () => {
    fireEvent.click(within(row).getByTitle('Delete workspace'));
  });
  const dialog = await screen.findByRole('dialog');
  await act(async () => {
    fireEvent.click(within(dialog).getByRole('button', { name: /^Delete/ }));
  });
  expect(mockDeleteWorkspace).toHaveBeenCalledWith(last);
  expect(await screen.findByText('31 – 60 of 60')).toBeTruthy();
  expect(rowNames()).toHaveLength(30);
});

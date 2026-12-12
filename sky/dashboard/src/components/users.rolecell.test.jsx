// A plugin rendering the Users table's Role cell saves through
// `setBaseRole`. It must get the same confirmation the built-in editor shows
// when service accounts the user created outrank the new role.
jest.mock('next/router', () => ({
  __esModule: true,
  useRouter: () => ({
    isReady: true,
    query: {},
    asPath: '/users',
    push: jest.fn(),
  }),
}));
jest.mock('@/lib/cache', () => ({
  __esModule: true,
  default: {
    get: jest.fn(async (fn) =>
      fn.name === 'getUsers'
        ? [{ userId: 'u-alice', username: 'alice', role: 'admin' }]
        : []
    ),
    getCached: jest.fn(() => null),
    invalidate: jest.fn(),
    invalidateFunction: jest.fn(),
    setPreloader: jest.fn(),
  },
}));
jest.mock('@/lib/cache-preloader', () => ({
  __esModule: true,
  default: { preloadForPage: jest.fn(), backgroundPreload: jest.fn() },
}));
jest.mock('@/components/elements/sidebar', () => ({
  __esModule: true,
  useSidebar: () => ({ isCollapsed: false, state: 'expanded', open: true }),
}));
jest.mock('@/plugins/PluginSlot', () => ({
  __esModule: true,
  PluginSlot: ({ fallback = null }) => fallback,
}));
jest.mock('@/plugins/PluginProvider', () => ({
  __esModule: true,
  usePluginComponents: () => [],
  useTableColumns: () => [],
  useMergedTableColumns: () => [],
  usePluginRoute: () => null,
  getDataEnhancements: () => [],
}));
// Stand in for a plugin in the Role cell: keep the context it is given.
const mockRoleCells = {};
jest.mock('@/plugins/PluginWrapperSlot', () => ({
  __esModule: true,
  PluginWrapperSlot: ({ name, context, children }) => {
    if (name === 'users.role.cell')
      mockRoleCells[context.user.userId] = context;
    return children;
  },
}));
jest.mock('@/data/connectors/client', () => ({
  __esModule: true,
  apiClient: {
    get: jest.fn(async () => ({ ok: true, json: async () => ({}) })),
    post: jest.fn(async () => ({ ok: true, json: async () => ({}) })),
  },
  getUserRole: jest.fn(async () => ({ role: 'admin' })),
  invalidateCurrentUserRole: jest.fn(),
}));
jest.mock('@/data/connectors/users', () => ({
  __esModule: true,
  ...jest.requireActual('@/data/connectors/users'),
  getServiceAccountTokens: jest.fn(),
}));

import {
  act,
  render,
  screen,
  waitFor,
  fireEvent,
} from '@testing-library/react';
import { Users } from '@/components/users';
import { apiClient } from '@/data/connectors/client';
import { getServiceAccountTokens } from '@/data/connectors/users';

const ADMIN_SA = {
  token_name: 'alice-ci',
  service_account_user_id: 'sa-alice-ci',
  creator_user_hash: 'u-alice',
  service_account_roles: ['admin'],
};

const roleUpdates = () =>
  apiClient.post.mock.calls.filter(([path]) => path === '/users/update');

const openRoleCell = async () => {
  render(<Users />);
  await waitFor(() => expect(mockRoleCells['u-alice']).toBeTruthy());
  return mockRoleCells['u-alice'];
};

describe('plugin Role cell setBaseRole', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    Object.keys(mockRoleCells).forEach((k) => delete mockRoleCells[k]);
    // The Role column is only shown with deduplication off.
    window.history.replaceState({}, '', '/users?deduplicate=false');
  });

  it('asks first when a service account outranks the new role', async () => {
    getServiceAccountTokens.mockResolvedValue([ADMIN_SA]);
    const cell = await openRoleCell();
    let done;
    act(() => {
      done = cell.setBaseRole('user');
    });
    await screen.findByText(/higher role than "user"/);
    expect(screen.getByText(/alice-ci/)).toBeTruthy();
    expect(roleUpdates()).toHaveLength(0);

    fireEvent.click(screen.getByRole('button', { name: 'Change role' }));
    await act(() => done);
    expect(roleUpdates()).toEqual([
      ['/users/update', { user_id: 'u-alice', role: 'user' }],
    ]);
  });

  it('saves nothing when the confirmation is cancelled', async () => {
    getServiceAccountTokens.mockResolvedValue([ADMIN_SA]);
    const cell = await openRoleCell();
    let done;
    act(() => {
      done = cell.setBaseRole('user');
    });
    await screen.findByText(/higher role than "user"/);

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await act(() => done);
    expect(roleUpdates()).toHaveLength(0);
  });

  it('saves without asking when no service account outranks the role', async () => {
    getServiceAccountTokens.mockResolvedValue([
      { ...ADMIN_SA, service_account_roles: ['user'] },
    ]);
    const cell = await openRoleCell();
    await act(() => cell.setBaseRole('user'));
    expect(screen.queryByText(/higher role than/)).toBeNull();
    expect(roleUpdates()).toEqual([
      ['/users/update', { user_id: 'u-alice', role: 'user' }],
    ]);
  });
});

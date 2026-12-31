// The Service Accounts tab shows the edit pencil to whoever may manage the
// token, and clicking it must open the dialog for those same users: the
// server lets a non-admin creator update their own account's role.
jest.mock('next/router', () => ({
  __esModule: true,
  useRouter: () => ({
    isReady: true,
    query: { tab: 'service-accounts' },
    asPath: '/users?tab=service-accounts',
    push: jest.fn(),
  }),
}));
const mockTokens = [];
jest.mock('@/lib/cache', () => ({
  __esModule: true,
  default: {
    get: jest.fn(async (fn) =>
      fn.name === 'getServiceAccountTokens' ? mockTokens : []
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
jest.mock('@/plugins/PluginWrapperSlot', () => ({
  __esModule: true,
  PluginWrapperSlot: ({ children }) => children,
}));
jest.mock('@/plugins/PluginProvider', () => ({
  __esModule: true,
  usePluginComponents: () => [],
  useTableColumns: () => [],
  useMergedTableColumns: () => [],
  usePluginRoute: () => null,
  getDataEnhancements: () => [],
}));
const mockRole = { current: null };
jest.mock('@/data/connectors/client', () => ({
  __esModule: true,
  apiClient: {
    get: jest.fn(async (path) => ({
      ok: true,
      json: async () =>
        path === '/api/health' ? { service_account_token_enabled: true } : {},
    })),
    post: jest.fn(async () => ({ ok: true, json: async () => ({}) })),
  },
  getUserRole: jest.fn(async () => mockRole.current),
  invalidateCurrentUserRole: jest.fn(),
}));

import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { Users } from '@/components/users';

const token = (name, creator) => ({
  token_id: `id-${name}`,
  token_name: name,
  service_account_user_id: `sa-${name}`,
  creator_user_hash: creator,
  creator_name: creator,
  service_account_roles: ['user'],
});

const renderAs = async (role) => {
  mockRole.current = { role, name: 'alice', id: 'u-alice' };
  mockTokens.splice(0, mockTokens.length, token('alice-ci', 'u-alice'));
  render(<Users />);
  await waitFor(() => expect(screen.getByText('alice-ci')).toBeTruthy());
  // The "Other" badge goes once the caller's role (and id) has loaded.
  await waitFor(() => expect(screen.queryByText('Other')).toBeNull());
};

describe('Service account edit pencil', () => {
  it('opens the dialog for a non-admin creator', async () => {
    await renderAs('user');
    fireEvent.click(screen.getByTitle('Edit service account'));
    await waitFor(() =>
      expect(document.getElementById('edit-sa-role-select')).toBeTruthy()
    );
    expect(screen.queryByText('Permission Denied')).toBeNull();
  });

  it('is hidden from a viewer, even on their own token', async () => {
    await renderAs('viewer');
    expect(screen.queryByTitle('Edit service account')).toBeNull();
  });
});

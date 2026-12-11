// The Users table's Role cell goes through the 'users.role.cell' wrapper
// slot: without a plugin it renders its default content; a plugin registered
// there receives that content as children plus the row's context.
jest.mock('next/router', () => ({
  __esModule: true,
  useRouter: () => ({ isReady: true, query: {}, push: jest.fn() }),
}));
jest.mock('@/data/connectors/client', () => ({
  __esModule: true,
  apiClient: {
    get: jest.fn(async () => ({
      ok: true,
      json: async () => ({ plugins: [] }),
    })),
  },
}));

import React from 'react';
import { act, render, screen } from '@testing-library/react';
import { PluginProvider } from '@/plugins/PluginProvider';
import { PluginWrapperSlot } from '@/plugins/PluginWrapperSlot';

function RoleCell({ context }) {
  return (
    <PluginWrapperSlot name="users.role.cell" context={context}>
      <span>default role</span>
    </PluginWrapperSlot>
  );
}

test('renders the default content when no plugin wraps it', () => {
  render(
    <PluginProvider>
      <RoleCell context={{ user: { userId: 'u1' } }} />
    </PluginProvider>
  );
  expect(screen.getByText('default role')).toBeTruthy();
});

test('a registered wrapper gets the row context and the default content', async () => {
  const setBaseRole = jest.fn();
  const seen = [];
  render(
    <PluginProvider>
      <RoleCell
        context={{
          user: { userId: 'u1', role: 'user' },
          canEdit: true,
          setBaseRole,
        }}
      />
    </PluginProvider>
  );
  await act(async () => {
    window.SkyDashboardPluginAPI.registerComponent({
      id: 'roles',
      slot: 'users.role.cell',
      component: (props) => {
        seen.push(props);
        return <div>plugin cell for {props.user.userId}</div>;
      },
    });
  });
  expect(screen.getByText('plugin cell for u1')).toBeTruthy();
  expect(screen.queryByText('default role')).toBeNull();
  const props = seen[seen.length - 1];
  expect(props.canEdit).toBe(true);
  expect(props.setBaseRole).toBe(setBaseRole);
  render(<>{props.children}</>);
  expect(screen.getByText('default role')).toBeTruthy();
});

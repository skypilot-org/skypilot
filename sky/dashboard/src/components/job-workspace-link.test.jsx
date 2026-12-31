import React from 'react';
import { act, render, screen, waitFor } from '@testing-library/react';
import JobDetails from '@/pages/jobs/[job]';
import TaskDetails from '@/pages/jobs/[job]/[task]';
import { useSingleManagedJob } from '@/data/connectors/jobs';

let mockQuery = {};
let mockRole = 'admin';
let mockChecks = [];
jest.mock('@/data/connectors/client', () => ({
  ...jest.requireActual('@/data/connectors/client'),
  getUserRole: jest.fn(async () => ({ id: 'u', name: 'u', role: mockRole })),
}));
jest.mock('@/plugins/PluginProvider', () => ({
  ...jest.requireActual('@/plugins/PluginProvider'),
  usePluginAccessChecks: () => mockChecks,
}));
jest.mock('next/router', () => ({
  useRouter: () => ({
    isReady: true,
    query: mockQuery,
    pathname: '/jobs/[job]',
    asPath: '/jobs/1',
    push: jest.fn(),
    replace: jest.fn(),
    events: { on: jest.fn(), off: jest.fn() },
  }),
}));

jest.mock('@/data/connectors/jobs', () => ({
  ...jest.requireActual('@/data/connectors/jobs'),
  useSingleManagedJob: jest.fn(),
  getPoolStatus: jest.fn(async () => ({ pools: [] })),
  streamManagedJobLogs: jest.fn(async () => {}),
}));

jest.mock('@/utils/grafana', () => ({
  ...jest.requireActual('@/utils/grafana'),
  checkGrafanaAvailability: jest.fn(async () => false),
}));

const mockJob = (workspace) =>
  useSingleManagedJob.mockReturnValue({
    jobData: {
      jobs: [
        {
          id: 1,
          task_job_id: 1,
          task: 'train',
          name: 'train',
          status: 'PENDING',
          user: 'alice',
          ...workspace,
        },
      ],
    },
    loading: false,
    members: [],
    membersLoaded: true,
  });

describe.each([
  ['job page', JobDetails, { job: '1' }],
  ['task page', TaskDetails, { job: '1', task: '0' }],
])('workspace link on the %s', (_, Page, query) => {
  beforeEach(() => {
    mockQuery = query;
    mockRole = 'admin';
    mockChecks = [];
  });

  test('an admin opens the workspace by id and shows its display name', async () => {
    mockJob({ workspace: 'team-a', workspace_name: 'Research' });
    render(<Page />);
    const link = await screen.findByRole('link', { name: 'Research' });
    await waitFor(() =>
      expect(link.getAttribute('href')).toBe('/workspaces/team-a')
    );
  });

  test('falls back to the default workspace', async () => {
    mockJob({});
    render(<Page />);
    const link = await screen.findByRole('link', { name: 'default' });
    await waitFor(() =>
      expect(link.getAttribute('href')).toBe('/workspaces/default')
    );
  });

  test('a user an access check allows opens the workspace', async () => {
    mockRole = 'user';
    const check = jest.fn(async () => true);
    mockChecks = [{ id: 'p', check }];
    mockJob({ workspace: 'team-a', workspace_name: 'Research' });
    render(<Page />);
    const link = await screen.findByRole('link', { name: 'Research' });
    await waitFor(() =>
      expect(link.getAttribute('href')).toBe('/workspaces/team-a')
    );
    expect(check).toHaveBeenCalledWith({ workspaceName: 'team-a' });
  });

  test('other users go to the workspaces list', async () => {
    mockRole = 'user';
    const check = jest.fn(async () => false);
    mockChecks = [{ id: 'p', check }];
    mockJob({ workspace: 'team-a', workspace_name: 'Research' });
    render(<Page />);
    const link = await screen.findByRole('link', { name: 'Research' });
    await waitFor(() => expect(check).toHaveBeenCalled());
    await act(async () => {});
    expect(link.getAttribute('href')).toBe('/workspaces');
  });
});

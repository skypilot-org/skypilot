import React from 'react';
import { render, screen } from '@testing-library/react';
import JobDetails from '@/pages/jobs/[job]';
import TaskDetails from '@/pages/jobs/[job]/[task]';
import { useSingleManagedJob } from '@/data/connectors/jobs';

let mockQuery = {};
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
  });

  test('opens the workspace by id and shows its display name', async () => {
    mockJob({ workspace: 'team-a', workspace_name: 'Research' });
    render(<Page />);
    const link = await screen.findByRole('link', { name: 'Research' });
    expect(link.getAttribute('href')).toBe('/workspaces/team-a');
  });

  test('falls back to the default workspace', async () => {
    mockJob({});
    render(<Page />);
    const link = await screen.findByRole('link', { name: 'default' });
    expect(link.getAttribute('href')).toBe('/workspaces/default');
  });
});

import React from 'react';
/* global describe, expect, jest, test */
import { act, render } from '@testing-library/react';
import { apiClient } from '@/data/connectors/client';
import { resetDashboardConfigCache } from '@/data/connectors/dashboard_config';
import { useMobile } from '@/hooks/useMobile';
import { SidebarProvider, TopBar } from './sidebar';

jest.mock('next/router', () => ({
  useRouter: () => ({ pathname: '/jobs', asPath: '/jobs' }),
}));
jest.mock('@/data/connectors/client', () => ({
  apiClient: { get: jest.fn() },
  getUserRole: async () => ({ role: 'admin' }),
}));
jest.mock('@/hooks/useMobile', () => ({ useMobile: jest.fn() }));
jest.mock('@/hooks/useTheme', () => ({ useTheme: () => ({}) }));
jest.mock('@/components/utils', () => ({
  CustomTooltip: ({ children }) => children,
}));
jest.mock('@/components/elements/version-display', () => ({
  UpgradeHint: () => null,
}));
jest.mock('@/components/elements/ThemeToggle', () => ({
  ThemeMenu: () => null,
}));
jest.mock('@/plugins/PluginProvider', () => ({
  usePluginRoutes: () => [],
  useGroupedNavLinks: () => ({
    groups: {},
    ungrouped: [
      {
        id: 'help',
        label: 'Help',
        href: 'https://help.example.org',
        external: true,
      },
    ],
  }),
}));

describe.each([false, true])('navigation (mobile=%s)', (mobile) => {
  test.each([undefined, false, true])('hide_default_links=%s', async (hide) => {
    resetDashboardConfigCache();
    useMobile.mockReturnValue(mobile);
    fetch.mockResolvedValue({ json: async () => ({}) });
    apiClient.get.mockResolvedValue({
      ok: true,
      json: async () => ({ hide_default_links: hide }),
    });
    let container;
    await act(async () => {
      ({ container } = render(
        <SidebarProvider>
          <TopBar />
        </SidebarProvider>
      ));
    });
    const links = Array.from(container.querySelectorAll('a'), (a) =>
      a.getAttribute('href')
    );
    expect(links).toContain('https://help.example.org');
    expect(links).toContain('/jobs');
    const github = 'https://github.com/skypilot-org/skypilot';
    for (const url of [
      'https://docs.skypilot.co/en/latest/',
      github,
      'https://slack.skypilot.co/',
    ]) {
      expect(links.includes(url)).toBe(!hide);
    }
    expect(links.includes(github + '/issues/new')).toBe(!mobile && !hide);
  });
});

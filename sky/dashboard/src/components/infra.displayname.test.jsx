// Kubernetes contexts with a display name configured on the API server
// (kubernetes.context_configs.<context>.display_name) show it together with
// the context name, while the row identity stays the context name.
jest.mock('@/plugins/PluginSlot', () => ({
  __esModule: true,
  PluginSlot: ({ name, context }) => (
    <span
      data-slot={name}
      data-row-id={context?.id}
      data-row-kind={context?.kind}
    />
  ),
}));

jest.mock('@/data/connectors/dashboard_config', () => ({
  __esModule: true,
  getDashboardConfig: jest.fn(async () => ({
    externalLinks: [],
    localContexts: ['in-cluster'],
    contextDisplayNames: { 'cluster-a1b2c3d4': 'training-prod' },
  })),
}));

import { render, waitFor } from '@testing-library/react';
import { InfrastructureSection, formatContextLabel } from '@/components/infra';

const renderSection = (props) =>
  render(
    <InfrastructureSection
      isLoading={false}
      isDataLoaded={true}
      handleContextClick={() => {}}
      isInitialLoad={false}
      gpus={[]}
      groupedPerContextGPUs={{}}
      groupedPerNodeGPUs={{}}
      loadedContexts={new Set(props.contexts || [])}
      {...props}
    />
  );

const tableText = (container) =>
  container.querySelector('table').textContent.replace(/\s+/g, ' ');

describe('formatContextLabel', () => {
  it('shows the display name together with the context name', () => {
    expect(formatContextLabel('ctx', { ctx: 'name' })).toBe('name (ctx)');
  });

  it('falls back to the context name', () => {
    expect(formatContextLabel('ctx', {})).toBe('ctx');
    expect(formatContextLabel('ctx', undefined)).toBe('ctx');
  });
});

describe('InfrastructureSection context display names', () => {
  const contexts = ['cluster-a1b2c3d4', 'cluster-plain'];

  it('labels a Kubernetes context and keeps its row id', async () => {
    const { container } = renderSection({ title: 'Kubernetes', contexts });
    await waitFor(() =>
      expect(tableText(container)).toContain('training-prod (cluster-a1b2c3d4)')
    );
    expect(tableText(container)).toContain('cluster-plain');
    const rowIds = Array.from(
      container.querySelectorAll('table [data-slot="infra.row.namePrefix"]')
    ).map((el) => el.getAttribute('data-row-id'));
    expect(rowIds).toEqual(contexts);
  });

  it('does not label SSH node pools', async () => {
    const { container } = renderSection({
      title: 'SSH Node Pool',
      isSSH: true,
      contexts: ['ssh-cluster-a1b2c3d4'],
    });
    // Let the display-name fetch settle before asserting it had no effect.
    await waitFor(() =>
      expect(tableText(container)).toContain('cluster-a1b2c3d4')
    );
    await Promise.resolve();
    expect(tableText(container)).not.toContain('training-prod');
  });
});

// Expose each plugin slot's name and row context as data attributes so the
// row-identity contract can be asserted. Renders no text, so the cell-content
// assertions below are unaffected.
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

import { fireEvent, render, screen, within } from '@testing-library/react';
import {
  InfrastructureSection,
  slurmRequestableCounts,
  countUpSlurmNodes,
  sortContextsByLoadState,
} from '@/components/infra';

// The infrastructure table renders one sub-row per GPU type. A Slurm cluster
// can additionally be expanded into its partitions, which is where the
// overlap lives: a node in several partitions is counted in each, so the
// partition rows do not add up to the collapsed cluster totals.
const normalize = (el) => el.textContent.replace(/\s+/g, ' ').trim();

const renderSection = (props) =>
  render(
    <InfrastructureSection
      title="Slurm"
      isLoading={false}
      isDataLoaded={true}
      handleContextClick={() => {}}
      isInitialLoad={false}
      groupedPerContextGPUs={{}}
      groupedPerNodeGPUs={{}}
      // Progressive per-context loading: a row renders its data only once
      // its context has settled, so default every listed context to loaded.
      loadedContexts={new Set(props.contexts || [])}
      {...props}
    />
  );

// Desktop table and mobile cards render the same data, so scope queries to the
// table.
const tableRows = (container) =>
  Array.from(container.querySelectorAll('table tbody tr'));

const cellTexts = (row) =>
  Array.from(row.querySelectorAll('td')).map(normalize);

const expandPartitions = () =>
  fireEvent.click(screen.getAllByTitle('Show partitions')[0]);

describe('InfrastructureSection Slurm partition rows', () => {
  const slurmNode = (nodeName, partition, gpuName, total, free) => ({
    node_name: nodeName,
    partition,
    gpu_name: gpuName,
    gpu_total: total,
    gpu_free: free,
    cluster: 'nebius-slinky',
  });

  // 'real*' is the default partition (sinfo marks it with a trailing '*');
  // n3/n4 sit in both fabric-a and mock, and mock also holds an A100 node so
  // one partition spans two GPU types.
  const nodes = [
    slurmNode('n1', 'real*', 'H100', 8, 0),
    slurmNode('n2', 'real*', 'H100', 8, 4),
    slurmNode('n3', 'fabric-a,mock', 'H100', 8, 8),
    slurmNode('n4', 'fabric-a,mock', 'H100', 8, 0),
    slurmNode('n5', 'mock', 'A100', 4, 4),
  ];

  const renderSlurm = () =>
    renderSection({
      isSlurm: true,
      contexts: ['nebius-slinky'],
      gpus: [{ gpu_name: 'H100', gpu_total: 32, gpu_free: 12 }],
      groupedPerContextGPUs: {
        'nebius-slinky': [
          {
            gpu_name: 'H100',
            gpu_total: 32,
            gpu_free: 12,
            cluster: 'nebius-slinky',
          },
        ],
      },
      groupedPerNodeGPUs: { 'nebius-slinky': nodes },
    });

  it('collapses to the cluster totals, counting what expanding reveals', () => {
    const { container } = renderSlurm();
    const rows = tableRows(container);
    // One row for the cluster's single GPU type, not one per partition.
    expect(rows).toHaveLength(1);
    expect(cellTexts(rows[0])).toContain('3 partitions');
    expect(cellTexts(rows[0])).toEqual(
      expect.arrayContaining(['H100', '12 of 32 free'])
    );
    expect(normalize(rows[0])).toMatch(/nebius-slinky\s*5/);
    expect(container.querySelector('table').textContent).not.toContain(
      'fabric-a'
    );
  });

  it('appends the partition rows under the cluster totals when expanded', () => {
    const { container } = renderSlurm();
    expandPartitions();
    const rows = tableRows(container);
    // The cluster's own row stays on top, keeping the aggregate on screen.
    expect(rows).toHaveLength(5);
    expect(cellTexts(rows[0])).toEqual(
      expect.arrayContaining(['3 partitions', 'H100', '12 of 32 free'])
    );
    expect(cellTexts(rows[1])).toContain('fabric-a');
    expect(cellTexts(rows[2])).toContain('mock');
    // The cluster's node count stays deduplicated: 5 nodes, not one per
    // partition membership.
    expect(normalize(rows[0])).toMatch(/nebius-slinky\s*5/);
  });

  it('counts a single-partition cluster the same way', () => {
    renderSection({
      isSlurm: true,
      contexts: ['crusoe-slurm-use1'],
      gpus: [{ gpu_name: 'A100', gpu_total: 8, gpu_free: 8 }],
      groupedPerContextGPUs: {
        'crusoe-slurm-use1': [{ gpu_name: 'A100', gpu_total: 8, gpu_free: 8 }],
      },
      groupedPerNodeGPUs: {
        'crusoe-slurm-use1': [
          {
            node_name: 'c1',
            partition: 'all*',
            gpu_name: 'A100',
            gpu_total: 8,
            gpu_free: 8,
          },
        ],
      },
    });
    expect(screen.getAllByText(/1 partition$/)[0]).toBeTruthy();
    expandPartitions();
    expect(screen.getAllByText('all')[0]).toBeTruthy();
  });

  it('sums GPU capacity per partition from its member nodes', () => {
    const { container } = renderSlurm();
    expandPartitions();
    const rows = tableRows(container);
    // fabric-a and mock both count n3 + n4's 16 H100s: shared capacity is
    // reachable from either partition, so it is not split between them.
    expect(cellTexts(rows[1])).toEqual(
      expect.arrayContaining(['H100', '8 of 16 free'])
    );
    expect(cellTexts(rows[2])).toEqual(
      expect.arrayContaining(['H100', '8 of 16 free'])
    );
    expect(cellTexts(rows[3])).toEqual(
      expect.arrayContaining(['A100', '4 of 4 free'])
    );
    expect(cellTexts(rows[4])).toEqual(
      expect.arrayContaining(['H100', '4 of 16 free'])
    );
  });

  it('shows unavailable GPUs as not ready in each partition', () => {
    const node = {
      ...slurmNode('n1', 'p1,p2', 'H100', 8, 0),
      node_state: 'idle*',
      gpu_not_ready: 8,
    };
    const { container } = renderSection({
      isSlurm: true,
      contexts: [node.cluster],
      gpus: [node],
      groupedPerContextGPUs: { [node.cluster]: [node] },
      groupedPerNodeGPUs: { [node.cluster]: [node] },
    });
    expandPartitions();
    const rows = tableRows(container);
    expect(rows).toHaveLength(3);
    for (const row of rows) {
      expect(row.querySelector('.bg-amber-solid')?.style.width).toBe('100%');
      expect(row.querySelector('.bg-green-solid')).toBeNull();
    }
  });

  it('marks the default partition and spans multi-GPU-type partitions', () => {
    const { container } = renderSlurm();
    expandPartitions();
    const rows = tableRows(container);
    // The gap before the tag is a margin, not whitespace in the text.
    expect(cellTexts(rows[4])).toContain('real(default)');
    // 'mock' has H100 and A100 rows, so its cell spans both; the second row
    // carries only the GPU cells.
    const mockCell = Array.from(rows[2].querySelectorAll('td')).find((td) =>
      td.textContent.includes('mock')
    );
    expect(mockCell.getAttribute('rowspan')).toBe('2');
    expect(rows[3].querySelectorAll('td')).toHaveLength(3);
  });

  it('gives the cluster cells a rowSpan covering totals and partitions', () => {
    const { container } = renderSlurm();
    expandPartitions();
    const nameCell = Array.from(
      container.querySelectorAll('table tbody td')
    ).find((td) => td.textContent.includes('nebius-slinky'));
    expect(nameCell.getAttribute('rowspan')).toBe('5');
    // The partition count spans only the cluster's own rows.
    const summaryCell = Array.from(
      container.querySelectorAll('table tbody td')
    ).find((td) => td.textContent.includes('3 partitions'));
    expect(summaryCell.getAttribute('rowspan')).toBe('1');
  });
});

// A cluster configured in ~/.slurm/config is listed whether or not it answers
// a query, so an unreachable login node leaves the section with a cluster name
// and nothing else to show for it.
describe('InfrastructureSection unreachable Slurm cluster', () => {
  it('renders one row with empty node, partition and GPU cells', () => {
    const { container } = renderSection({
      isSlurm: true,
      contexts: ['offline-cluster'],
      gpus: [],
      groupedPerContextGPUs: {},
      groupedPerNodeGPUs: {},
    });
    const rows = tableRows(container);
    expect(rows).toHaveLength(1);
    expect(normalize(rows[0])).toMatch(/offline-cluster\s*0/);
    // Partition cell plus the three GPU cells, all with nothing to report.
    expect(cellTexts(rows[0]).filter((text) => text === '-')).toHaveLength(4);
    expect(container.textContent).toContain('1 cluster');
    expect(container.textContent).not.toContain('not configured');
  });

  // The row's identity is what a plugin keys its status off, so it has to be
  // the same for an unreachable cluster as for a healthy one.
  it('keeps the namePrefix slot on the row, keyed slurm/<cluster name>', () => {
    const { container } = renderSection({
      isSlurm: true,
      contexts: ['offline-cluster'],
      gpus: [],
      groupedPerContextGPUs: {},
      groupedPerNodeGPUs: {},
    });
    const slot = container.querySelector(
      'table tbody [data-slot="infra.row.namePrefix"]'
    );
    expect(slot).not.toBeNull();
    expect(slot.getAttribute('data-row-kind')).toBe('slurm');
    expect(slot.getAttribute('data-row-id')).toBe('offline-cluster');
  });
});

// Mirrors slurm_catalog.list_accelerators_realtime, which feeds the
// "Requestable: N / node" tooltip. If the backend rule changes, this is the
// copy that has to move with it.
describe('slurmRequestableCounts', () => {
  it('returns powers of two up to a power-of-two node size', () => {
    expect(slurmRequestableCounts(8)).toEqual([1, 2, 4, 8]);
  });

  it('appends the node size when it is not a power of two', () => {
    expect(slurmRequestableCounts(6)).toEqual([1, 2, 4, 6]);
  });

  it('returns nothing for a CPU-only node', () => {
    expect(slurmRequestableCounts(0)).toEqual([]);
  });
});

describe('countUpSlurmNodes', () => {
  const n = (state) => ({ node_name: 'x', node_state: state });

  it('excludes powered-down (~) nodes from the up count', () => {
    const nodes = [n('alloc'), n('idle'), n('idle~'), n('idle~'), n('mix')];
    expect(countUpSlurmNodes(nodes)).toEqual({ up: 3, poweredDown: 2 });
  });

  it('treats every node as up when none are powered down', () => {
    expect(countUpSlurmNodes([n('alloc'), n('idle')])).toEqual({
      up: 2,
      poweredDown: 0,
    });
  });

  it('tolerates missing/blank state and empty input', () => {
    expect(countUpSlurmNodes([{ node_name: 'x' }, n('')])).toEqual({
      up: 2,
      poweredDown: 0,
    });
    expect(countUpSlurmNodes([])).toEqual({ up: 0, poweredDown: 0 });
    expect(countUpSlurmNodes(undefined)).toEqual({ up: 0, poweredDown: 0 });
  });
});

describe('InfrastructureSection Slurm node count', () => {
  const nodeWithState = (nodeName, state) => ({
    node_name: nodeName,
    partition: 'all*',
    gpu_name: 'H100',
    gpu_total: 8,
    gpu_free: 0,
    cluster: 'prod-gpu',
    node_state: state,
  });

  it('shows the up-node count, folding out powered-down cloud nodes', () => {
    const { container } = renderSection({
      isSlurm: true,
      contexts: ['prod-gpu'],
      gpus: [{ gpu_name: 'H100', gpu_total: 24, gpu_free: 0 }],
      groupedPerContextGPUs: {
        'prod-gpu': [{ gpu_name: 'H100', gpu_total: 24, gpu_free: 0 }],
      },
      groupedPerNodeGPUs: {
        'prod-gpu': [
          nodeWithState('n1', 'alloc'),
          nodeWithState('n2', 'mix'),
          nodeWithState('n3', 'idle~'),
          nodeWithState('n4', 'idle~'),
          nodeWithState('n5', 'idle~'),
        ],
      },
    });
    const rows = tableRows(container);
    // 2 up + 3 power-saved: the Nodes cell shows 2, never the raw 5.
    expect(normalize(rows[0])).toMatch(/prod-gpu\s*2/);
    // The power-saved hint is informational, not a warning.
    expect(rows[0].querySelector('svg.lucide-info')).not.toBeNull();
  });
});

describe('InfrastructureSection Kubernetes GPU-type rows', () => {
  it('still renders one row per GPU type with no partition column', () => {
    const { container } = renderSection({
      title: 'Kubernetes',
      contexts: ['usw9b'],
      gpus: [
        { gpu_name: 'H100', gpu_total: 256, gpu_free: 67 },
        { gpu_name: 'B200', gpu_total: 256, gpu_free: 88 },
      ],
      groupedPerContextGPUs: {
        usw9b: [
          { gpu_name: 'H100', gpu_total: 256, gpu_free: 67, context: 'usw9b' },
          { gpu_name: 'B200', gpu_total: 256, gpu_free: 88, context: 'usw9b' },
        ],
      },
      groupedPerNodeGPUs: { usw9b: [] },
      loadedContexts: new Set(['usw9b']),
    });
    const rows = tableRows(container);
    expect(rows).toHaveLength(2);
    expect(cellTexts(rows[0])).toEqual(
      expect.arrayContaining(['H100', '67 of 256 free'])
    );
    expect(cellTexts(rows[1])).toEqual(
      expect.arrayContaining(['B200', '88 of 256 free'])
    );
    expect(container.querySelector('table').textContent).not.toContain(
      'Partition'
    );
  });
});

describe('InfrastructureSection context workspaces', () => {
  const renderWithWorkspaces = (workspaces) =>
    renderSection({
      title: 'Kubernetes',
      contexts: ['ctx'],
      groupedPerNodeGPUs: { ctx: [] },
      contextWorkspaceMap: { ctx: workspaces },
    });

  // The name cell of the desktop table (the mobile card repeats it).
  const nameCell = (container) =>
    container.querySelector('table tbody tr').querySelectorAll('td')[1];

  // jsdom has no layout, so fake the text being taller than its box.
  const fakeOverflow = () => {
    jest
      .spyOn(HTMLElement.prototype, 'scrollHeight', 'get')
      .mockReturnValue(500);
    jest
      .spyOn(HTMLElement.prototype, 'clientHeight', 'get')
      .mockReturnValue(100);
  };
  afterEach(() => jest.restoreAllMocks());

  it('lists the workspaces with no button when they fit', () => {
    const { container } = renderWithWorkspaces(['a', 'b']);
    expect(normalize(nameCell(container))).toContain('(workspaces: a, b)');
    expect(within(nameCell(container)).queryByRole('button')).toBeNull();
  });

  it('expands and collapses a list that does not fit', () => {
    fakeOverflow();
    const workspaces = Array.from({ length: 40 }, (_, i) => `ws-${i}`);
    const { container } = renderWithWorkspaces(workspaces);
    const cell = nameCell(container);
    expect(normalize(cell)).toContain(`(workspaces: ${workspaces.join(', ')})`);

    const button = within(cell).getByRole('button', { name: 'Show more' });
    expect(button).toHaveAttribute('aria-expanded', 'false');
    expect(cell.querySelector('.line-clamp-2')).not.toBeNull();

    fireEvent.click(button);
    const less = within(cell).getByRole('button', { name: 'Show less' });
    expect(less).toHaveAttribute('aria-expanded', 'true');
    expect(cell.querySelector('.line-clamp-2')).toBeNull();

    fireEvent.click(less);
    expect(
      within(cell).getByRole('button', { name: 'Show more' })
    ).toBeInTheDocument();
  });
});

describe('InfrastructureSection inactive (not-enabled) context rows', () => {
  const K8S_PROPS = {
    title: 'Kubernetes',
    contexts: ['usw9b'],
    gpus: [{ gpu_name: 'H100', gpu_total: 8, gpu_free: 8 }],
    groupedPerContextGPUs: {
      usw9b: [
        { gpu_name: 'H100', gpu_total: 8, gpu_free: 8, context: 'usw9b' },
      ],
    },
    groupedPerNodeGPUs: { usw9b: [] },
    loadedContexts: new Set(['usw9b']),
    inactiveContexts: [
      { name: 'parked-ctx', note: 'Excluded by kubernetes.allowed_contexts' },
    ],
  };

  it('appends a name-only row with dashes in every capacity cell', () => {
    const { container } = renderSection(K8S_PROPS);
    const rows = tableRows(container);
    // One active GPU-type row, then the inactive row.
    expect(rows).toHaveLength(2);
    const cells = cellTexts(rows[1]);
    expect(cells).toContain('parked-ctxNot enabled');
    // Nodes, CPU, Memory, GPU Type, GPUs, Utilization — no data, no skeleton.
    expect(cells.filter((c) => c === '-')).toHaveLength(6);
  });

  it('navigates to the context detail page on name click', () => {
    // The detail page is where a plugin explains the not-enabled state and
    // offers remediation, so the name must navigate like any other row.
    const handleContextClick = jest.fn();
    const { container } = renderSection({ ...K8S_PROPS, handleContextClick });
    const inactiveRow = tableRows(container)[1];
    fireEvent.click(inactiveRow.querySelector('.cursor-pointer'));
    expect(handleContextClick).toHaveBeenCalledWith('parked-ctx');
  });

  it('keeps the namePrefix and actions slots live, keyed k8s/<name>', () => {
    const { container } = renderSection(K8S_PROPS);
    const inactiveRow = tableRows(container)[1];
    const slots = Array.from(inactiveRow.querySelectorAll('[data-slot]')).map(
      (el) => [
        el.getAttribute('data-slot'),
        el.getAttribute('data-row-id'),
        el.getAttribute('data-row-kind'),
      ]
    );
    expect(slots).toEqual([
      ['infra.row.namePrefix', 'parked-ctx', 'k8s'],
      ['infra.row.actions', 'parked-ctx', 'k8s'],
    ]);
  });

  it('counts inactive rows in their own badge, not the context count', () => {
    const { container } = renderSection(K8S_PROPS);
    const header = normalize(container.querySelector('.p-5 > div'));
    expect(header).toContain('1 context');
    expect(header).toContain('1 not enabled');
  });

  it('renders the section when only inactive contexts exist', () => {
    const { container } = renderSection({
      ...K8S_PROPS,
      contexts: [],
      gpus: [],
      groupedPerContextGPUs: {},
      loadedContexts: new Set(),
    });
    expect(container.textContent).not.toContain('No Kubernetes found');
    expect(tableRows(container)).toHaveLength(1);
    expect(cellTexts(tableRows(container)[0])).toContain(
      'parked-ctxNot enabled'
    );
  });

  it('renders nothing extra when there are none', () => {
    const { container } = renderSection({
      ...K8S_PROPS,
      inactiveContexts: [],
    });
    expect(tableRows(container)).toHaveLength(1);
    expect(container.textContent).not.toContain('not enabled');
  });
});

describe('sortContextsByLoadState', () => {
  const contexts = ['a-loading', 'b-ok', 'c-dead', 'd-ok', 'e-loading'];
  const loadedContexts = new Set(['b-ok', 'c-dead', 'd-ok']);
  const contextErrors = { 'c-dead': 'Timed out' };

  it('orders loaded, then failed, then loading, keeping input order', () => {
    expect(
      sortContextsByLoadState(contexts, { contextErrors, loadedContexts })
    ).toEqual(['b-ok', 'd-ok', 'c-dead', 'a-loading', 'e-loading']);
  });

  it('ranks a failed context below loaded ones even if not marked loaded', () => {
    expect(
      sortContextsByLoadState(['x', 'y'], {
        contextErrors: { x: 'boom' },
        loadedContexts: new Set(['y']),
      })
    ).toEqual(['y', 'x']);
  });

  it('uses isContextLoading when given', () => {
    expect(
      sortContextsByLoadState(['p', 'q'], {
        contextErrors: { p: 'boom' },
        isContextLoading: () => false,
      })
    ).toEqual(['q', 'p']);
  });

  it('does not mutate its input', () => {
    const input = [...contexts];
    sortContextsByLoadState(input, { contextErrors, loadedContexts });
    expect(input).toEqual(contexts);
  });
});

describe('InfrastructureSection context row order', () => {
  const gpuRow = (context) => [
    { gpu_name: 'H100', gpu_total: 8, gpu_free: 8, context },
  ];

  it('puts healthy rows first, then failed, then loading', () => {
    const { container } = renderSection({
      title: 'Kubernetes',
      contexts: ['ctx-dead', 'ctx-a', 'ctx-loading', 'ctx-b'],
      gpus: [{ gpu_name: 'H100', gpu_total: 16, gpu_free: 16 }],
      groupedPerContextGPUs: {
        'ctx-a': gpuRow('ctx-a'),
        'ctx-b': gpuRow('ctx-b'),
      },
      groupedPerNodeGPUs: {},
      loadedContexts: new Set(['ctx-dead', 'ctx-a', 'ctx-b']),
      contextErrors: { 'ctx-dead': 'Timed out' },
    });
    const order = tableRows(container)
      .map((row) => row.querySelector('.cursor-pointer'))
      .filter(Boolean)
      .map((el) => normalize(el));
    expect(order.map((t) => t.split(' ')[0])).toEqual([
      'ctx-a',
      'ctx-b',
      'ctx-dead',
      'ctx-loading',
    ]);
  });
});

describe('InfrastructureSection refreshing overlay', () => {
  const PROPS = {
    title: 'Kubernetes',
    contexts: ['fast', 'slow'],
    gpus: [],
    groupedPerContextGPUs: {},
    groupedPerNodeGPUs: {},
  };
  const overlay = (container) =>
    container.querySelector('.infra-table-refreshing');

  it('does not dim the table while a single context is still loading', () => {
    const { container } = renderSection({
      ...PROPS,
      loadedContexts: new Set(['fast']),
    });
    expect(overlay(container)).toBeNull();
  });

  it('does not dim the table while the whole section reloads', () => {
    // Refresh / Cmd+R: rows show their own placeholders instead.
    const { container } = renderSection({ ...PROPS, isLoading: true });
    expect(overlay(container)).toBeNull();
  });
});

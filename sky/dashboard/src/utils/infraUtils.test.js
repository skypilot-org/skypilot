import { getInfraWithContextDisplayName } from '@/utils/infraUtils';

const NAMES = {
  'cluster-a1b2c3d4': 'training-prod',
  'cluster-shared-1': 'shared',
  'cluster-shared-2': 'shared',
};

const row = (cloud, region, extra = {}) => ({
  cloud,
  region,
  infra: `${cloud} (${region})`,
  ...extra,
});

describe('getInfraWithContextDisplayName', () => {
  it('shows the display name, and the context with it in the full form', () => {
    expect(
      getInfraWithContextDisplayName(
        row('Kubernetes', 'cluster-a1b2c3d4'),
        NAMES
      )
    ).toEqual({
      infra: 'Kubernetes (training-prod)',
      fullInfra: 'Kubernetes (training-prod, cluster-a1b2c3d4)',
    });
  });

  it('tells contexts that share a display name apart', () => {
    expect(
      getInfraWithContextDisplayName(
        row('Kubernetes', 'cluster-shared-2'),
        NAMES
      )
    ).toEqual({
      infra: 'Kubernetes (shared, cluster-shared-2)',
      fullInfra: 'Kubernetes (shared, cluster-shared-2)',
    });
  });

  it('keeps what follows the region in the full form', () => {
    const item = row('Kubernetes', 'cluster-a1b2c3d4', {
      full_infra: 'Kubernetes (cluster-a1b2c3d4) (1xH100)',
    });
    expect(getInfraWithContextDisplayName(item, NAMES).fullInfra).toBe(
      'Kubernetes (training-prod, cluster-a1b2c3d4) (1xH100)'
    );
  });

  it('names a context whose row shows a truncated region', () => {
    const context = 'gke_my-project_us-central1-a_training-cluster';
    const item = {
      cloud: 'Kubernetes',
      region: context,
      infra: 'Kubernetes (gke_my-proj...ing-cluster)',
      full_infra: `Kubernetes (${context})`,
    };
    expect(
      getInfraWithContextDisplayName(item, { [context]: 'training-prod' })
    ).toEqual({
      infra: 'Kubernetes (training-prod)',
      fullInfra: `Kubernetes (training-prod, ${context})`,
    });
  });

  it('truncates a long label on request', () => {
    const { infra, fullInfra } = getInfraWithContextDisplayName(
      row('Kubernetes', 'ctx'),
      { ctx: 'x'.repeat(30) },
      { maxLength: 25 }
    );
    expect(infra).toBe(`Kubernetes (${'x'.repeat(11)}...${'x'.repeat(11)})`);
    expect(fullInfra).toBe(`Kubernetes (${'x'.repeat(30)}, ctx)`);
  });

  it('leaves rows without a display name as they are', () => {
    const unchanged = (item, names = NAMES) =>
      expect(getInfraWithContextDisplayName(item, names)).toEqual({
        infra: item.infra,
        fullInfra: item.full_infra || item.infra,
      });
    unchanged(row('Kubernetes', 'cluster-plain'));
    // Display names are for Kubernetes contexts only.
    unchanged(row('AWS', 'cluster-a1b2c3d4'));
    unchanged(row('SSH', 'cluster-a1b2c3d4'));
    unchanged(row('Kubernetes', 'cluster-a1b2c3d4'), {});
    unchanged(row('Kubernetes', 'cluster-a1b2c3d4'), null);
    unchanged(row('Kubernetes', 'toString'));
    unchanged({ cloud: 'Kubernetes', region: '', infra: 'Kubernetes' });
    unchanged({ infra: '-' });
  });

  it('does not change the row', () => {
    const item = row('Kubernetes', 'cluster-a1b2c3d4', {
      full_infra: 'Kubernetes (cluster-a1b2c3d4)',
    });
    const before = { ...item };
    getInfraWithContextDisplayName(item, NAMES);
    expect(item).toEqual(before);
  });
});

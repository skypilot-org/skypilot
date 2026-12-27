import { apiClient } from '@/data/connectors/client';

import { getEnabledCloudsBatch } from './workspaces';

jest.mock('@/data/connectors/client', () => ({
  apiClient: { get: jest.fn() },
}));

describe('getEnabledCloudsBatch', () => {
  beforeEach(() => {
    apiClient.get.mockReset();
    apiClient.get
      .mockResolvedValueOnce({
        ok: true,
        headers: { get: () => 'req-1' },
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          status: 'SUCCEEDED',
          return_value: JSON.stringify({ default: ['kubernetes'] }),
        }),
      });
  });

  // The server picks the caller's visible workspaces; sending them made the
  // URL grow with the number of workspaces.
  it('does not put workspaces in the URL', async () => {
    const result = await getEnabledCloudsBatch(true);

    expect(apiClient.get.mock.calls[0][0]).toBe(
      '/enabled_clouds/batch?expand=true'
    );
    expect(result).toEqual({ default: ['kubernetes'] });
  });
});

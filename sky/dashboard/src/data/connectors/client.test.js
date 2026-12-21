import { apiClient } from '@/data/connectors/client';

function jsonResponse(data, { status = 200, headers = {} } = {}) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (name) => headers[name] ?? null },
    json: async () => data,
  };
}

describe('apiClient.fetch', () => {
  beforeEach(() => {
    global.fetch.mockReset();
  });

  test('reads the result from /api/get by the request ID', async () => {
    global.fetch.mockImplementation(async (url) => {
      if (url.endsWith('/internal/dashboard/users/role')) {
        return jsonResponse({ id: 'user-1', name: 'alice' });
      }
      if (url.includes('/api/get?request_id=req-1')) {
        return jsonResponse({ return_value: JSON.stringify({ count: 3 }) });
      }
      return jsonResponse(null, {
        headers: { 'X-Skypilot-Request-ID': 'req-1' },
      });
    });

    await expect(apiClient.fetch('/status', {})).resolves.toEqual({
      count: 3,
    });
    const urls = global.fetch.mock.calls.map(([url]) => url);
    expect(urls.some((url) => url.endsWith('/status'))).toBe(true);
    expect(urls.some((url) => url.includes('/api/get?request_id=req-1'))).toBe(
      true
    );
  });
});

describe('getCurrentUserInfo', () => {
  test('normalizes the payload, keeping the role', async () => {
    global.fetch.mockReset();
    global.fetch.mockResolvedValue(
      jsonResponse({ id: 'user-1', name: 'alice', role: 'user' })
    );
    // A fresh module, so the cache holds this response.
    let client;
    jest.isolateModules(() => {
      client = require('@/data/connectors/client');
    });

    await expect(client.getCurrentUserInfo()).resolves.toEqual({
      id: 'user-1',
      name: 'alice',
      role: 'user',
    });
  });

  test('serves a stale identity without waiting, refreshing in the background', async () => {
    // A user's id/name never change, so request dispatch (fetchImmediate)
    // must not block on the TTL refresh; the fresh value lands for later
    // callers. Role gates use getUserRole(), which does wait.
    global.fetch.mockReset();
    global.fetch.mockResolvedValue(
      jsonResponse({ id: 'user-1', name: 'alice', role: 'user' })
    );
    let client;
    jest.isolateModules(() => {
      client = require('@/data/connectors/client');
    });

    const now = Date.now();
    const dateNow = jest.spyOn(Date, 'now');
    dateNow.mockReturnValue(now);
    try {
      await expect(client.getCurrentUserInfo()).resolves.toMatchObject({
        id: 'user-1',
      });
      expect(global.fetch).toHaveBeenCalledTimes(1);

      // Past the TTL: the identity resolves immediately from the stale
      // entry (no fresh round-trip awaited)...
      let resolveRefresh;
      global.fetch.mockImplementation(
        () =>
          new Promise((resolve) => {
            resolveRefresh = resolve;
          })
      );
      dateNow.mockReturnValue(now + 6 * 60 * 1000);
      await expect(client.getCurrentUserInfo()).resolves.toMatchObject({
        id: 'user-1',
        role: 'user',
      });

      // ...while the background refresh is in flight; once it lands, the
      // refreshed value (a promotion, say) is what later callers get.
      resolveRefresh(
        jsonResponse({ id: 'user-1', name: 'alice', role: 'admin' })
      );
      // Let the background refresh settle before reading again.
      await client.getUserRole();
      await expect(client.getCurrentUserInfo()).resolves.toMatchObject({
        role: 'admin',
      });
      expect(global.fetch).toHaveBeenCalledTimes(2);
    } finally {
      dateNow.mockRestore();
    }
  });
});

describe('getUserRole', () => {
  test('one /users/role request is shared by concurrent callers', async () => {
    global.fetch.mockReset();
    let resolveFetch;
    global.fetch.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveFetch = resolve;
        })
    );
    let client;
    jest.isolateModules(() => {
      client = require('@/data/connectors/client');
    });

    // Three callers race while the request is in flight; they must all
    // resolve from the same round trip instead of firing their own.
    const pending = [
      client.getUserRole(),
      client.getUserRole(),
      client.getUserRole(),
    ];
    resolveFetch(jsonResponse({ id: 'user-1', name: 'alice', role: 'admin' }));
    await expect(Promise.all(pending)).resolves.toEqual([
      { id: 'user-1', name: 'alice', role: 'admin' },
      { id: 'user-1', name: 'alice', role: 'admin' },
      { id: 'user-1', name: 'alice', role: 'admin' },
    ]);
    expect(global.fetch).toHaveBeenCalledTimes(1);

    // Subsequent callers reuse the cached payload without a new request.
    await expect(client.getUserRole()).resolves.toEqual({
      id: 'user-1',
      name: 'alice',
      role: 'admin',
    });
    expect(global.fetch).toHaveBeenCalledTimes(1);
  });

  test('invalidateCurrentUserRole drops the cache and refetches', async () => {
    global.fetch.mockReset();
    global.fetch.mockResolvedValueOnce(
      jsonResponse({ id: 'user-1', name: 'alice', role: 'user' })
    );
    global.fetch.mockResolvedValueOnce(
      jsonResponse({ id: 'user-1', name: 'alice', role: 'admin' })
    );
    let client;
    jest.isolateModules(() => {
      client = require('@/data/connectors/client');
    });

    await expect(client.getUserRole()).resolves.toMatchObject({ role: 'user' });
    client.invalidateCurrentUserRole();
    await expect(client.getUserRole()).resolves.toMatchObject({
      role: 'admin',
    });
    expect(global.fetch).toHaveBeenCalledTimes(2);
  });

  test('a failed lookup resolves the anonymous sentinel without caching it', async () => {
    global.fetch.mockReset();
    global.fetch
      .mockRejectedValueOnce(new Error('network down'))
      .mockResolvedValueOnce(
        jsonResponse({ id: 'user-1', name: 'alice', role: 'user' })
      );
    let client;
    jest.isolateModules(() => {
      client = require('@/data/connectors/client');
    });

    await expect(client.getUserRole()).resolves.toEqual({
      id: 'local',
      name: 'local',
      role: '',
    });
    // The failure was not cached: the next caller retries and succeeds.
    await expect(client.getUserRole()).resolves.toMatchObject({
      id: 'user-1',
    });
    expect(global.fetch).toHaveBeenCalledTimes(2);
  });

  test('a server error resolves the sentinel without caching it', async () => {
    global.fetch.mockReset();
    global.fetch
      .mockResolvedValueOnce(jsonResponse({ detail: 'boom' }, { status: 503 }))
      .mockResolvedValueOnce(
        jsonResponse({ id: 'user-1', name: 'alice', role: 'user' })
      );
    let client;
    jest.isolateModules(() => {
      client = require('@/data/connectors/client');
    });

    await expect(client.getUserRole()).resolves.toEqual({
      id: 'local',
      name: 'local',
      role: '',
    });
    await expect(client.getUserRole()).resolves.toMatchObject({
      id: 'user-1',
    });
    expect(global.fetch).toHaveBeenCalledTimes(2);
  });

  test('a not-signed-in answer caches the sentinel', async () => {
    global.fetch.mockReset();
    global.fetch.mockResolvedValue(
      jsonResponse({ detail: 'not authenticated' }, { status: 401 })
    );
    let client;
    jest.isolateModules(() => {
      client = require('@/data/connectors/client');
    });

    await expect(client.getUserRole()).resolves.toEqual({
      id: 'local',
      name: 'local',
      role: '',
    });
    await expect(client.getUserRole()).resolves.toEqual({
      id: 'local',
      name: 'local',
      role: '',
    });
    expect(global.fetch).toHaveBeenCalledTimes(1);
  });

  test('builds the URL from ENDPOINT, so a path prefix is honored', async () => {
    global.fetch.mockReset();
    global.fetch.mockResolvedValue(
      jsonResponse({ id: 'user-1', name: 'alice', role: 'user' })
    );
    // Serve the dashboard under a path prefix, as an ingress would.
    const originalLocation = window.location;
    delete window.location;
    window.location = new URL(
      'http://localhost/first-server/dashboard/clusters'
    );
    let client;
    let endpoint;
    try {
      jest.isolateModules(() => {
        endpoint = require('@/data/connectors/constants').ENDPOINT;
        client = require('@/data/connectors/client');
      });
      await client.getUserRole();
      expect(global.fetch.mock.calls[0][0]).toBe(
        `http://localhost${endpoint}/users/role`
      );
      expect(endpoint).toBe('/first-server/internal/dashboard');
    } finally {
      window.location = originalLocation;
    }
  });

  test('a request in flight across an invalidation cannot repopulate the cache', async () => {
    global.fetch.mockReset();
    let resolveFetch;
    global.fetch.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveFetch = resolve;
        })
    );
    let client;
    jest.isolateModules(() => {
      client = require('@/data/connectors/client');
    });

    const pending = client.getUserRole();
    // The role changes server-side while the first request is in flight.
    client.invalidateCurrentUserRole();
    resolveFetch(jsonResponse({ id: 'user-1', name: 'alice', role: 'user' }));
    await expect(pending).resolves.toMatchObject({ role: 'user' });

    // The stale completion must not have repopulated the cache: the next
    // caller fetches again and sees the new role.
    global.fetch.mockResolvedValueOnce(
      jsonResponse({ id: 'user-1', name: 'alice', role: 'admin' })
    );
    await expect(client.getUserRole()).resolves.toMatchObject({
      role: 'admin',
    });
    expect(global.fetch).toHaveBeenCalledTimes(2);
  });

  test('the cached role expires after the TTL and is refetched', async () => {
    global.fetch.mockReset();
    global.fetch.mockResolvedValue(
      jsonResponse({ id: 'user-1', name: 'alice', role: 'user' })
    );
    let client;
    jest.isolateModules(() => {
      client = require('@/data/connectors/client');
    });

    const now = Date.now();
    const dateNow = jest.spyOn(Date, 'now');
    dateNow.mockReturnValue(now);
    try {
      await expect(client.getUserRole()).resolves.toMatchObject({
        role: 'user',
      });
      expect(global.fetch).toHaveBeenCalledTimes(1);

      // Fresh within the TTL: served from the cache.
      dateNow.mockReturnValue(now + 4 * 60 * 1000);
      await expect(client.getUserRole()).resolves.toMatchObject({
        role: 'user',
      });
      expect(global.fetch).toHaveBeenCalledTimes(1);

      // A role changed server-side: past the TTL the next lookup refetches.
      global.fetch.mockResolvedValueOnce(
        jsonResponse({ id: 'user-1', name: 'alice', role: 'admin' })
      );
      dateNow.mockReturnValue(now + 6 * 60 * 1000);
      await expect(client.getUserRole()).resolves.toMatchObject({
        role: 'admin',
      });
      expect(global.fetch).toHaveBeenCalledTimes(2);
    } finally {
      dateNow.mockRestore();
    }
  });
});

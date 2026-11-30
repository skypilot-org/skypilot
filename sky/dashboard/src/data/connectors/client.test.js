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
  test('keeps the role, which the volumes page gates delete on', async () => {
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
});

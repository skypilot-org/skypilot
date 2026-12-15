'use client';

import { getErrorMessageFromResponse } from '@/data/utils';
import {
  API_VERSION_HEADER,
  CLIENT_API_VERSION,
  CLIENT_VERSION,
  ENDPOINT,
  VERSION_HEADER,
} from './constants';
import { waitForPlugins } from './pluginsReady';
import { isSyncAnswer, sendRequest } from './syncCalls';

// The server's APIVersionMiddleware uses these headers to (a) negotiate
// protocol compatibility and (b) populate the `_remote_api_version`
// ContextVar that `prepare_request_async` reads to tag worker-side
// request bodies with the client's API version. Both headers MUST be
// sent together — `_check_version_compatibility` returns None and skips
// the ContextVar write if either is missing, which would silently
// degrade the dashboard back to old-client behavior on every queued
// request.
function withVersionHeader(headers) {
  return {
    [API_VERSION_HEADER]: CLIENT_API_VERSION,
    [VERSION_HEADER]: CLIENT_VERSION,
    ...(headers || {}),
  };
}

// The raw {id, name, role} payload of GET /users/role, shared by every
// dashboard component and (through SkyDashboardPluginAPI.getContext()) by
// every plugin bundle. Components used to fetch this endpoint on their own,
// which sent the same request 6-9 times per page load; the promise below
// deduplicates concurrent callers and caches the resolved payload, so a
// full page load pays exactly one round trip.
//
// Freshness: the payload is cached for USER_ROLE_TTL_MS (matching the
// per-page caches this replaces), so a role changed server-side — e.g.
// another admin promoting the viewer — is picked up on the next lookup
// after the TTL, without extra requests while it is fresh. A transport
// failure or 5xx is never cached, so the next caller retries.
// invalidateCurrentUserRole() drops the caches immediately (e.g. after the
// viewer's own role changed server-side through this dashboard).
const USER_ROLE_TTL_MS = 5 * 60 * 1000;
const ANONYMOUS_USER_ROLE = { id: 'local', name: 'local', role: '' };
let cachedUserRole = null; // { data, fetchedAt }
let userRolePromise = null;
// Bumped by invalidateCurrentUserRole(); a request started before an
// invalidation must not repopulate the cache with its (now stale) result.
let userRoleGeneration = 0;

export function invalidateCurrentUserRole() {
  userRoleGeneration += 1;
  cachedUserRole = null;
  userRolePromise = null;
}

// Fetch the current user's {id, name, role}. Never rejects: a failed lookup
// resolves to the anonymous 'local' sentinel so callers can treat it as a
// value. Concurrent callers share one in-flight request.
export function getUserRole() {
  if (
    cachedUserRole &&
    Date.now() - cachedUserRole.fetchedAt < USER_ROLE_TTL_MS
  ) {
    return Promise.resolve(cachedUserRole.data);
  }
  if (userRolePromise) {
    return userRolePromise;
  }
  const generation = userRoleGeneration;
  const request = (async () => {
    let data;
    try {
      const baseUrl = window.location.origin;
      // ENDPOINT is derived from the dashboard's URL path, so a
      // path-prefixed deployment (e.g. behind an ingress that serves the
      // dashboard under /first-server/dashboard) reaches the API server the
      // same way apiClient.get does.
      const response = await fetch(`${baseUrl}${ENDPOINT}/users/role`, {
        headers: withVersionHeader({}),
      });
      if (response.ok) {
        data = await response.json();
      } else if (response.status === 401 || response.status === 403) {
        // Not authenticated. A definitive not-signed-in answer is cached
        // like a success, so an unauthenticated session does not re-ask on
        // every component mount.
        data = ANONYMOUS_USER_ROLE;
      } else {
        // Server error: resolve the sentinel but leave the cache empty so
        // the next caller retries the lookup.
        if (userRolePromise === request) {
          userRolePromise = null;
        }
        return ANONYMOUS_USER_ROLE;
      }
    } catch (error) {
      // Transport failure: resolve the sentinel but leave the cache empty
      // so the next caller retries the lookup.
      console.error('Failed to get user info:', error);
      if (userRolePromise === request) {
        userRolePromise = null;
      }
      return ANONYMOUS_USER_ROLE;
    }
    // The in-flight slot is only needed for deduplication while the request
    // runs; later callers take the cache path (and refetch past the TTL).
    if (userRolePromise === request) {
      userRolePromise = null;
    }
    // Only a request from the current generation may repopulate the cache:
    // one that was in flight across an invalidateCurrentUserRole() would
    // otherwise undo the invalidation with its stale result.
    if (generation === userRoleGeneration) {
      cachedUserRole = { data, fetchedAt: Date.now() };
    }
    return data;
  })();
  userRolePromise = request;
  return userRolePromise;
}

// The identity apiClient.fetchImmediate stamps onto request bodies
// (SKYPILOT_USER_ID / SKYPILOT_USER). A signed-in user's id and name do not
// change, so once the shared cache holds a value it is returned immediately
// — even past the TTL — while the refresh runs in the background: request
// dispatch never waits on a role round-trip after the first lookup.
// Consumers that gate on the ROLE must call getUserRole() instead, which
// waits for the refresh past the TTL.
export function getCurrentUserInfo() {
  const cached = cachedUserRole;
  if (cached) {
    if (Date.now() - cached.fetchedAt >= USER_ROLE_TTL_MS) {
      // Serve the stale identity now; refresh for later callers.
      getUserRole().catch(() => {});
    }
    return Promise.resolve({
      id: cached.data.id || 'local',
      name: cached.data.name || cached.data.id || 'local',
      role: cached.data.role,
    });
  }
  return getUserRole().then((data) => ({
    id: data.id || 'local',
    name: data.name || data.id || 'local',
    role: data.role,
  }));
}

// Returns the result carried by an /api/get response.
async function readRequestResult(path, fetchedData) {
  if (!fetchedData.ok) {
    const errorMessage = await getErrorMessageFromResponse(fetchedData);
    const msg = `API request to get ${path} result failed with status ${fetchedData.status}, error: ${errorMessage}`;
    throw new Error(msg);
  }
  const data = await fetchedData.json();
  return data.return_value ? JSON.parse(data.return_value) : [];
}

// Returns the result of the request that `response` scheduled, read from
// /api/get by the request ID in the response headers.
async function getRequestResult(path, response) {
  if (!response.ok) {
    const msg = `Initial API request ${path} failed with status ${response.status}`;
    throw new Error(msg);
  }
  const id = response.headers.get('X-Skypilot-Request-ID');
  if (!id) {
    const msg = `No request ID received from server for ${path}`;
    throw new Error(msg);
  }
  const baseUrl = window.location.origin;
  const fetchedData = await fetch(
    `${baseUrl}${ENDPOINT}/api/get?request_id=${id}`,
    { headers: withVersionHeader({}) }
  );
  return readRequestResult(path, fetchedData);
}

export const apiClient = {
  fetchImmediate: async (path, body, method = 'POST', options = {}) => {
    // Wait for plugins to be ready before making API calls
    await waitForPlugins();

    // Call a skypilot API and get the result
    const headers =
      method === 'POST'
        ? withVersionHeader({
            'Content-Type': 'application/json',
            ...(options.headers || {}),
          })
        : withVersionHeader(options.headers || {});

    const baseUrl = window.location.origin;
    const fullUrl = `${baseUrl}${ENDPOINT}${path}`;

    if (body !== undefined) {
      // Get user info (cached after first call)
      const userInfo = await getCurrentUserInfo();
      body.env_vars = {
        ...(body.env_vars || {}),
        SKYPILOT_IS_FROM_DASHBOARD: 'true',
        SKYPILOT_USER_ID: userInfo.id,
        SKYPILOT_USER: userInfo.name,
      };
    }

    return await fetch(fullUrl, {
      method,
      headers,
      body: method === 'POST' ? JSON.stringify(body) : undefined,
      signal: options.signal,
    });
  },
  // Calls the server API and returns the result of the request. The request
  // is sent as a sync call (see syncCalls.js) unless options.sync is false; a
  // body with a `limit` is answered as one only within the server's maximum.
  fetch: async (path, body, method = 'POST', options = {}) => {
    try {
      await waitForPlugins();
      const limit =
        body && typeof body === 'object' && 'limit' in body
          ? body.limit
          : undefined;
      const response = await sendRequest(
        (headers) => apiClient.fetchImmediate(path, body, method, { headers }),
        { sync: options.sync ?? true, limit }
      );
      return isSyncAnswer(response)
        ? await readRequestResult(path, response)
        : await getRequestResult(path, response);
    } catch (error) {
      const msg = `Error in apiClient.fetch for ${path}: ${error}`;
      console.error(msg);
      throw new Error(msg);
    }
  },

  // Helper method for POST requests
  post: async (path, body, options = {}) => {
    const headers = withVersionHeader({
      'Content-Type': 'application/json',
      ...(options.headers || {}),
    });

    const baseUrl = window.location.origin;
    const fullUrl = `${baseUrl}${ENDPOINT}${path}`;

    return await fetch(fullUrl, {
      method: 'POST',
      headers,
      body: JSON.stringify(body),
      signal: options.signal,
    });
  },

  // Helper method for streaming responses
  stream: async (path, body, onData, options = {}) => {
    const response = await apiClient.post(path, body, options);
    if (!response.ok) {
      const msg = `API request ${path} failed with status ${response.status}`;
      console.error(msg);
      throw new Error(msg);
    }
    const reader = response.body.getReader();

    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        const chunk = new TextDecoder().decode(value);
        onData(chunk);
      }
    } catch (error) {
      console.error('Error in stream:', error);
      throw error;
    }
  },

  get: async (path, options = {}) => {
    const baseUrl = window.location.origin;
    const fullUrl = `${baseUrl}${ENDPOINT}${path}`;
    return await fetch(fullUrl, {
      headers: withVersionHeader(options.headers || {}),
      signal: options.signal,
    });
  },
};

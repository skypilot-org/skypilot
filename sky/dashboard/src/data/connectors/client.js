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

// Cache for current user info
let cachedUserInfo = null;
let userInfoPromise = null;

// The raw {id, name, role} payload of GET /users/role, shared by every
// dashboard component and (through SkyDashboardPluginAPI.getContext()) by
// every plugin bundle. Components used to fetch this endpoint on their own,
// which sent the same request 6-9 times per page load; the promise below
// deduplicates concurrent callers and caches the resolved payload for the
// page session, so a full page load pays exactly one round trip.
// SPA navigations reuse the cached value; invalidateCurrentUserRole() drops
// it (e.g. after the viewer's role changed server-side).
let cachedUserRole = null;
let userRolePromise = null;

export function invalidateCurrentUserRole() {
  cachedUserRole = null;
  userRolePromise = null;
  // getCurrentUserInfo() derives from the same lookup — drop its cache too
  // so the next caller re-reads the (possibly changed) role.
  cachedUserInfo = null;
  userInfoPromise = null;
}

// Fetch the current user's {id, name, role}. Never rejects: a failed lookup
// resolves to the anonymous 'local' sentinel so callers can treat it as a
// value. Concurrent callers share one in-flight request.
export function getUserRole() {
  if (cachedUserRole) {
    return Promise.resolve(cachedUserRole);
  }
  if (userRolePromise) {
    return userRolePromise;
  }
  userRolePromise = (async () => {
    try {
      const baseUrl = window.location.origin;
      const response = await fetch(`${baseUrl}/internal/dashboard/users/role`, {
        headers: withVersionHeader({}),
      });
      if (response.ok) {
        cachedUserRole = await response.json();
      } else if (response.status === 401 || response.status === 403) {
        // Not authenticated - use 'local' as fallback. A definitive
        // not-signed-in answer is cached like a success, so an
        // unauthenticated session does not re-ask on every component mount.
        cachedUserRole = { id: 'local', name: 'local', role: '' };
      } else {
        // Server error: resolve the sentinel but leave the cache empty so
        // the next caller retries the lookup.
        userRolePromise = null;
        return { id: 'local', name: 'local', role: '' };
      }
    } catch (error) {
      // Transport failure: resolve the sentinel but leave the cache empty
      // so the next caller retries the lookup.
      console.error('Failed to get user info:', error);
      userRolePromise = null;
      return { id: 'local', name: 'local', role: '' };
    }
    return cachedUserRole;
  })();
  return userRolePromise;
}

// Fetch and cache the current user info
export async function getCurrentUserInfo() {
  if (cachedUserInfo) {
    return cachedUserInfo;
  }

  if (userInfoPromise) {
    return userInfoPromise;
  }

  userInfoPromise = (async () => {
    const data = await getUserRole();
    cachedUserInfo = {
      id: data.id || 'local',
      name: data.name || data.id || 'local',
      role: data.role,
    };
    return cachedUserInfo;
  })();

  return userInfoPromise;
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

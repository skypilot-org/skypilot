import { apiClient } from '@/data/connectors/client';

/**
 * Whether a server-side pagination plugin is available for SA tokens.
 * The pagination plugin sets this on window when its bundle is loaded.
 */
export function isServiceAccountTokensPaginationAvailable() {
  return (
    typeof window !== 'undefined' &&
    typeof window.__skyServiceAccountTokensPaginationFetch === 'function'
  );
}

/**
 * Server-paginated SA tokens fetch. Returns { items, total, page, limit,
 * total_pages, has_next, has_prev }. Throws if the pagination plugin is
 * not installed — callers should gate on
 * isServiceAccountTokensPaginationAvailable().
 */
export async function getServiceAccountTokensPaginated({
  page = 1,
  limit = 50,
  search = '',
  sortBy = 'created_at',
  sortOrder = 'desc',
} = {}) {
  const fetcher =
    typeof window !== 'undefined' &&
    window.__skyServiceAccountTokensPaginationFetch;
  if (typeof fetcher !== 'function') {
    throw new Error('Service account tokens pagination plugin not available');
  }
  return fetcher({ page, limit, search, sortBy, sortOrder });
}

export async function getServiceAccountTokens() {
  try {
    const response = await apiClient.get('/users/service-account-tokens');
    if (!response.ok) {
      throw new Error(
        `Failed to fetch service account tokens with status ${response.status}`
      );
    }
    const data = await response.json();
    return data || [];
  } catch (error) {
    console.error('Failed to fetch service account tokens:', error);
    throw error;
  }
}

export async function deleteServiceAccountToken(tokenId) {
  const response = await apiClient.post(
    '/users/service-account-tokens/delete',
    { token_id: tokenId }
  );
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(data?.detail || `Status ${response.status}`);
  }
}

const ROLE_RANK = { admin: 0, user: 1, viewer: 2 };

/** Whether `role` is more privileged than `other` (unknown: viewer). */
export function roleOutranks(role, other) {
  return (ROLE_RANK[role] ?? 2) < (ROLE_RANK[other] ?? 2);
}

/** The role RBAC applies to an account holding `roles`. */
export function effectiveRole(roles = []) {
  // The least privileged known role, except that admin wins over viewer.
  let known = roles.filter((r) => r in ROLE_RANK);
  if (known.includes('admin')) known = known.filter((r) => r !== 'viewer');
  if (known.length === 0) return 'viewer';
  return known.reduce((a, b) => (ROLE_RANK[a] > ROLE_RANK[b] ? a : b));
}

// A service account's own token rows; a managed job's token acts as its
// creator and is not one.
function serviceAccountRows(tokens) {
  return (tokens || []).filter(
    (t) =>
      (t.service_account_user_id || '').toLowerCase().startsWith('sa-') &&
      t.service_account_user_id !== t.creator_user_hash
  );
}

/** Service account tokens created directly by any of `userIds`. */
export function serviceAccountsCreatedBy(tokens, userIds) {
  const ids = new Set(userIds);
  return serviceAccountRows(tokens).filter((t) => ids.has(t.creator_user_hash));
}

/**
 * Service account tokens under `userIds` (including those their service
 * accounts created) whose role is higher than `role`: tokens a user with
 * `role` may still hold copies of.
 */
export function serviceAccountsAboveRole(tokens, userIds, role) {
  const rows = serviceAccountRows(tokens);
  const seen = new Set(userIds);
  const found = [];
  let frontier = new Set(userIds);
  while (frontier.size > 0) {
    const next = new Set();
    for (const t of rows) {
      if (
        frontier.has(t.creator_user_hash) &&
        !seen.has(t.service_account_user_id)
      ) {
        seen.add(t.service_account_user_id);
        found.push(t);
        next.add(t.service_account_user_id);
      }
    }
    frontier = next;
  }
  return found.filter((t) =>
    roleOutranks(effectiveRole(t.service_account_roles), role)
  );
}

export async function batchUpdateUserRoles(userIds, role) {
  const response = await apiClient.post('/users/batch_update', {
    user_ids: userIds,
    role,
  });
  if (!response.ok) {
    let detail = '';
    try {
      const data = await response.json();
      detail = data?.detail || JSON.stringify(data);
    } catch (e) {
      detail = await response.text().catch(() => '');
    }
    throw new Error(
      detail || `Batch update user roles failed with status ${response.status}`
    );
  }
  return response.json();
}

/** The caller's own role (`admin`, `user` or `viewer`) and name. */
export async function getUserRole() {
  const response = await apiClient.get(`/users/role`);
  if (!response.ok) {
    throw new Error(`Failed to fetch user role with status ${response.status}`);
  }
  return response.json();
}

export async function getUsers() {
  try {
    const response = await apiClient.get(`/users`);
    if (!response.ok) {
      throw new Error(`Failed to fetch users with status ${response.status}`);
    }
    const data = await response.json();
    // Data from API is: [{ id: 'user_hash', name: 'username' }, ...]
    // Transform to: [{ userId: 'user_hash', username: 'username' }, ...]
    // Filter out the dashboard users
    return (data || [])
      .filter(
        (user) =>
          !(
            ['dashboard', 'local'].includes(user.name) &&
            user.user_type === 'legacy'
          )
      )
      .map((user) => ({
        userId: user.id,
        username: user.name,
        role: user.role,
        created_at: user.created_at,
        userType: user.user_type,
      }));
  } catch (error) {
    console.error('Failed to fetch users:', error);
    throw error;
  }
}

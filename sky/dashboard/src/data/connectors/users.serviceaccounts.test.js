import {
  effectiveRole,
  serviceAccountsAboveRole,
  serviceAccountsCreatedBy,
} from './users';

jest.mock('@/data/connectors/client', () => ({ apiClient: {} }));

const row = (id, creator, roles) => ({
  token_id: `tok-${id}`,
  service_account_user_id: id,
  creator_user_hash: creator,
  service_account_roles: roles,
});

// alice created sa-ci (admin) and sa-viewer; sa-ci created sa-deploy
// (admin). sa-other belongs to bob. The last row is a managed job's token
// of sa-ci, which acts as sa-ci.
const tokens = [
  row('sa-ci', 'alice', ['admin']),
  row('sa-viewer', 'alice', ['viewer']),
  row('sa-deploy', 'sa-ci', ['admin']),
  row('sa-other', 'bob', ['admin']),
  row('sa-ci', 'sa-ci', ['admin']),
];

const ids = (rows) => rows.map((t) => t.service_account_user_id).sort();

test('effectiveRole matches RBAC', () => {
  expect(effectiveRole(['admin', 'viewer'])).toBe('admin');
  expect(effectiveRole(['admin', 'user'])).toBe('admin');
  expect(effectiveRole(['bogus'])).toBe('viewer');
});

test('serviceAccountsCreatedBy lists only direct service accounts', () => {
  expect(ids(serviceAccountsCreatedBy(tokens, ['alice']))).toEqual([
    'sa-ci',
    'sa-viewer',
  ]);
});

test('a service account user lists what it created, not its job tokens', () => {
  expect(ids(serviceAccountsCreatedBy(tokens, ['sa-ci']))).toEqual([
    'sa-deploy',
  ]);
});

test('serviceAccountsAboveRole walks the subtree', () => {
  expect(ids(serviceAccountsAboveRole(tokens, ['alice'], 'user'))).toEqual([
    'sa-ci',
    'sa-deploy',
  ]);
  expect(serviceAccountsAboveRole(tokens, ['alice'], 'admin')).toEqual([]);
  expect(ids(serviceAccountsAboveRole(tokens, ['bob'], 'viewer'))).toEqual([
    'sa-other',
  ]);
});

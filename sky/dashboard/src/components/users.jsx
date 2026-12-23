'use client';

import React, {
  useState,
  useEffect,
  useCallback,
  useMemo,
  useRef,
} from 'react';
import PropTypes from 'prop-types';
import { MANAGED_JOBS_SUMMARY_ARGS } from '@/data/connectors/constants';
import { CircularProgress } from '@mui/material';
import Link from 'next/link';
import { useRouter } from 'next/router';
import { Button } from '@/components/ui/button';
import {
  Table,
  TableHeader,
  TableRow,
  TableHead,
  TableBody,
  TableCell,
} from '@/components/ui/table';
import {
  getUsers,
  getServiceAccountTokens,
  getServiceAccountTokensPaginated,
  isServiceAccountTokensPaginationAvailable,
  deleteServiceAccountToken,
  effectiveRole,
  roleOutranks,
  serviceAccountsCreatedBy,
  serviceAccountsAboveRole,
} from '@/data/connectors/users';
import { getClusters } from '@/data/connectors/clusters';
import { getManagedJobs } from '@/data/connectors/jobs';
import dashboardCache from '@/lib/cache';
import cachePreloader from '@/lib/cache-preloader';
import { REFRESH_INTERVALS } from '@/lib/config';
import { sortData } from '@/data/utils';
import {
  CustomTooltip,
  TimestampWithTooltip,
  CustomTooltip as Tooltip,
  LastUpdatedTimestamp,
} from '@/components/utils';
import {
  RotateCwIcon,
  PenIcon,
  CheckIcon,
  XIcon,
  KeyRoundIcon,
  Trash2Icon,
  EyeIcon,
  EyeOffIcon,
  UploadIcon,
  DownloadIcon,
  PlusIcon,
  MinusIcon,
  CopyIcon,
  Users as UsersIcon,
} from 'lucide-react';
import { EmptyState } from '@/components/elements/EmptyState';
import { isForceEmpty } from '@/lib/utils';
import { Layout } from '@/components/elements/layout';
import { useMobile } from '@/hooks/useMobile';
import { useSidebar } from '@/components/elements/sidebar';
import { Card } from '@/components/ui/card';
import {
  apiClient,
  getUserRole as fetchUserRole,
  invalidateCurrentUserRole,
} from '@/data/connectors/client';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
} from '@/components/ui/dialog';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { ErrorDisplay } from '@/components/elements/ErrorDisplay';
import {
  BatchRoleDialog,
  BatchAddToWorkspacesDialog,
  BatchRemoveFromWorkspacesDialog,
  ServiceAccountsAboveRoleNotice,
} from '@/components/users-batch-dialogs';
import { PluginSlot } from '@/plugins/PluginSlot';
import { PluginWrapperSlot } from '@/plugins/PluginWrapperSlot';
import { usePluginComponents, useTableColumns } from '@/plugins/PluginProvider';
import { statusGroups } from '@/components/jobs';
import {
  FilterDropdown,
  Filters,
  filterData,
} from '@/components/shared/FilterSystem';
import { useUrlFilterState } from '@/hooks/useUrlFilterState';
import { hrefWithQueryKey } from '@/components/shared/filterSchema';
import { trackUserAction, trackFilterUsed } from '@/lib/analytics';

const ACTIVE_JOB_STATUSES = new Set(statusGroups.active);

// Statuses for which a managed job's GPUs count toward a user's GPU usage. A
// job's accelerators come from its current or most recent cluster, not from
// what it holds right now, so only these are counted:
// - RUNNING: the job holds its cluster's GPUs.
// - CANCELLING: the cluster still holds its GPUs until teardown completes,
//   and then the job becomes CANCELLED. A job cancelled while STARTING or
//   RECOVERING counts its last GPUs until then.
// Not counted:
// - STARTING: the cluster is still provisioning (e.g. a k8s pod sitting
//   Pending), so the GPUs are not allocated yet.
// - RECOVERING: the job lost its cluster to preemption or failure and waits
//   for new capacity; on a shared cluster another job may now hold its GPUs.
//   A recovering job that still holds its GPUs for a short time shows 0.
// - PENDING/SUBMITTED: no cluster handle, so no accelerators are reported.
// Counting STARTING or RECOVERING would push per-user totals above physical
// cluster capacity.
const GPU_CONSUMING_JOB_STATUSES = new Set(['RUNNING', 'CANCELLING']);

// The filterable properties, declared once. `key` is the URL parameter and the
// `valueList` key for the typeahead; `label` is what lands on a chip, which
// `evaluateCondition` lowercases to look up the field on each row.
// `legacyKeys` are the spellings the old triple-array URLs carried, which the
// dropdown chose to match a suggestion-list key rather than to read well.
//
// GPU and Infra are multi-valued: the table's counting path already reads
// several values on either as alternatives (see `getFilteredCounts`), so they
// join with a comma. The rest are single-valued -- a user has one name, one id,
// one role -- and a second value could only ever empty the table.
export const USER_FILTER_SCHEMA = [
  { key: 'name', label: 'Name', kind: 'text' },
  {
    key: 'gpu',
    label: 'GPU',
    kind: 'enum',
    multi: true,
    legacyKeys: ['gpu type'],
  },
  { key: 'userId', label: 'User ID', kind: 'text', legacyKeys: ['user id'] },
  { key: 'role', label: 'Role', kind: 'text' },
];

// Non-filter state that also belongs in a shared link. Deduplication defaults
// to on, so only the off state needs to travel.
const USER_VIEW_SCHEMA = [{ key: 'deduplicate', default: 'true' }];

const SERVICE_ACCOUNT_SEARCH_PLACEHOLDER =
  'Search by service account name, or created by';

const PROPERTY_OPTIONS = USER_FILTER_SCHEMA.map(({ key, label, multi }) => ({
  label,
  value: key,
  multi: multi ?? false,
}));

const MULTI_VALUE_LABELS = new Set(
  USER_FILTER_SCHEMA.filter((e) => e.multi).map((e) => e.label)
);

// A multi-valued property stacks -- two GPU chips mean "either" -- and ignores
// an exact duplicate. Everything else replaces, so the chip bar can never show
// a filter the URL is unable to carry.
const addFilter = (prevFilters, property, value) => {
  const base = MULTI_VALUE_LABELS.has(property)
    ? prevFilters.filter((f) => !(f.property === property && f.value === value))
    : prevFilters.filter((f) => f.property !== property);
  return [...base, { property, operator: ':', value }];
};

// Helper function to get GPU count with validation
const getGPUCount = (accelerators, source) => {
  if (!accelerators) return 0;

  let parsed = accelerators;

  // Handle string format (from clusters): "{'V100': 4}"
  if (typeof accelerators === 'string') {
    try {
      const jsonStr = accelerators.replace(/'/g, '"').replace(/None/g, 'null');
      parsed = JSON.parse(jsonStr);
    } catch (e) {
      console.error('Failed to parse accelerators string:', accelerators, e);
      return 0;
    }
  }

  // Validate and extract GPU count
  if (typeof parsed === 'object' && parsed !== null) {
    const entries = Object.entries(parsed);

    if (entries.length === 0) {
      return 0;
    }

    if (entries.length > 1) {
      console.warn(
        `${source} has ${entries.length} accelerator entries:`,
        parsed
      );
    }

    // Return the first (and ideally only) GPU count
    return Number(entries[0][1]) || 0;
  }

  return 0;
};

// Extract num_nodes from a cluster_resources_full string (e.g. "3x(...)").
// Defaults to 1 when the count cannot be determined.
const extractNumNodes = (clusterResourcesFull) => {
  if (!clusterResourcesFull || typeof clusterResourcesFull !== 'string') {
    return 1;
  }
  const match = clusterResourcesFull.match(/^(\d+)x/);
  return match ? parseInt(match[1], 10) : 1;
};

// Total GPUs a managed job currently occupies, across all of its nodes.
// Returns 0 for jobs that have not actually been allocated GPUs yet (see
// GPU_CONSUMING_JOB_STATUSES) so per-user GPU totals never exceed the physical
// cluster capacity.
export const getJobGpuCount = (job) => {
  if (!job || !GPU_CONSUMING_JOB_STATUSES.has(job.status)) {
    return 0;
  }
  const gpuCountPerNode = getGPUCount(
    job.accelerators,
    `Job ${job.job_name || job.job_id}`
  );
  const numNodes = extractNumNodes(job.resources_str_full);
  return gpuCountPerNode * numNodes;
};

// Helper function to fetch clusters and managed jobs data with independent error handling
// Uses Promise.allSettled so one failure doesn't affect the other
const fetchClustersAndJobs = async () => {
  const [clustersResult, jobsResult] = await Promise.allSettled([
    dashboardCache.get(getClusters),
    // Shared cache key — must match the preloader's args exactly
    dashboardCache.get(getManagedJobs, [MANAGED_JOBS_SUMMARY_ARGS]),
  ]);

  const clustersData =
    (clustersResult.status === 'fulfilled' && clustersResult.value) || [];
  const jobsResponse = (jobsResult.status === 'fulfilled' &&
    jobsResult.value) || { jobs: [] };

  if (clustersResult.status === 'rejected') {
    console.error('Error fetching clusters:', clustersResult.reason);
  }
  if (jobsResult.status === 'rejected') {
    console.error('Error fetching managed jobs:', jobsResult.reason);
  }

  return { clustersData, jobsResponse };
};

// Helper functions for username parsing
const parseUsername = (username, userId) => {
  if (username && username.includes('@')) {
    return username.split('@')[0];
  }
  // If no email, show username only
  return username || 'N/A';
};

const getFullEmailID = (username, userId) => {
  if (username && username.includes('@')) {
    return username;
  }
  return userId || '-';
};

const REFRESH_INTERVAL = REFRESH_INTERVALS.REFRESH_INTERVAL;

async function checkIsAdmin() {
  try {
    const data = await fetchUserRole();
    return data.role === 'admin';
  } catch {
    return false;
  }
}

// Success display component
const SuccessDisplay = ({ message, onDismiss }) => {
  if (!message) return null;

  return (
    <div className="bg-green-tint border border-green-line rounded p-4 mb-6">
      <div className="flex items-center justify-between">
        <div className="flex items-center">
          <div className="flex-shrink-0">
            <svg
              className="h-5 w-5 text-green-fg-faint"
              viewBox="0 0 20 20"
              fill="currentColor"
            >
              <path
                fillRule="evenodd"
                d="M10 18a8 8 0 100-16 8 8 0 000 16zm3.707-9.293a1 1 0 00-1.414-1.414L9 10.586 7.707 9.293a1 1 0 00-1.414 1.414l2 2a1 1 0 001.414 0l4-4z"
                clipRule="evenodd"
              />
            </svg>
          </div>
          <div className="ml-3">
            <p className="text-sm font-medium text-green-fg-stronger">
              {message}
            </p>
          </div>
        </div>
        {onDismiss && (
          <div className="ml-auto pl-3">
            <div className="-mx-1.5 -my-1.5">
              <button
                type="button"
                onClick={onDismiss}
                className="inline-flex rounded-md bg-green-tint p-1.5 text-green-fg-soft hover:bg-green-tint-strong focus:outline-none focus:ring-2 focus:ring-green-solid focus:ring-offset-2 focus:ring-offset-green-tint"
              >
                <span className="sr-only">Dismiss</span>
                <svg
                  className="h-5 w-5"
                  viewBox="0 0 20 20"
                  fill="currentColor"
                >
                  <path
                    fillRule="evenodd"
                    d="M4.293 4.293a1 1 0 011.414 0L10 8.586l4.293-4.293a1 1 0 111.414 1.414L11.414 10l4.293 4.293a1 1 0 01-1.414 1.414L10 11.414l-4.293 4.293a1 1 0 01-1.414-1.414L8.586 10 4.293 5.707a1 1 0 010-1.414z"
                    clipRule="evenodd"
                  />
                </svg>
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
};

// Mirrors check_service_account_token_permission on the server: admins can
// manage any token, other users only their own that do not outrank them, and
// viewers none.
export function canManageServiceAccountToken(roleData, token) {
  if (!roleData || !token) return false;
  if (roleData.role === 'admin') return true;
  return (
    roleData.role !== 'viewer' &&
    token.creator_user_hash === roleData.id &&
    !roleOutranks(effectiveRole(token.service_account_roles), roleData.role)
  );
}

// A token that acts as its creator (a managed job's, for one) has the
// creator's own role. The server refuses to update it (update-role answers 400).
export function tokenActsAsCreator(token) {
  return (
    Boolean(token?.service_account_user_id) &&
    token.service_account_user_id === token.creator_user_hash
  );
}

const SERVICE_ACCOUNT_ABOVE_YOU =
  "This service account's role is higher than yours. Ask an admin.";

// The server lets any non-viewer create a service account, but only admins
// can grant the admin role (see _check_role_grantable).
export function canCreateServiceAccountToken(roleData) {
  return Boolean(roleData) && roleData.role !== 'viewer';
}

export function grantableServiceAccountRoles(role) {
  return role === 'admin' ? ['admin', 'user', 'viewer'] : ['user', 'viewer'];
}

const SERVICE_ACCOUNT_ROLE_LABELS = {
  admin: 'Admin',
  user: 'User',
  viewer: 'Viewer',
};

export function Users() {
  const router = useRouter();
  const { userEmail } = useSidebar();
  const [loading, setLoading] = useState(false);
  const refreshDataRef = useRef(null);
  const isMobile = useMobile();
  const [showCreateUser, setShowCreateUser] = useState(false);
  const [newUser, setNewUser] = useState({
    username: '',
    password: '',
    role: 'user',
  });
  const [creating, setCreating] = useState(false);
  const [permissionDenialState, setPermissionDenialState] = useState({
    open: false,
    message: '',
    userName: '',
  });
  const [userRoleCache, setUserRoleCache] = useState(null);
  const [roleLoading, setRoleLoading] = useState(false);
  const [showPassword, setShowPassword] = useState(false);
  const [showImportExportDialog, setShowImportExportDialog] = useState(false);
  const [csvFile, setCsvFile] = useState(null);
  const [importing, setImporting] = useState(false);
  const [importResults, setImportResults] = useState(null);
  const [activeTab, setActiveTab] = useState('import');
  const [showResetPasswordDialog, setShowResetPasswordDialog] = useState(false);
  const [resetPasswordUser, setResetPasswordUser] = useState(null);
  const [resetPassword, setResetPassword] = useState('');
  const [resetLoading, setResetLoading] = useState(false);
  const [resetError, setResetError] = useState(null);
  const [showDeleteConfirmDialog, setShowDeleteConfirmDialog] = useState(false);
  const [userToDelete, setUserToDelete] = useState(null);
  const [deleteError, setDeleteError] = useState(null);
  const [deleteLoading, setDeleteLoading] = useState(false);
  // Service accounts the user to delete created (null while loading), and
  // the token ids checked for deletion with them.
  const [deleteServiceAccounts, setDeleteServiceAccounts] = useState([]);
  const [checkedServiceAccounts, setCheckedServiceAccounts] = useState(
    new Set()
  );
  const deletingSelf =
    Boolean(userToDelete) && userToDelete.userId === userRoleCache?.id;
  const [createSuccess, setCreateSuccess] = useState(null);
  const [createError, setCreateError] = useState(null);
  const [basicAuthEnabled, setBasicAuthEnabled] = useState(undefined);
  const [serviceAccountTokenEnabled, setServiceAccountTokenEnabled] =
    useState(undefined);
  const [ingressBasicAuthEnabled, setIngressBasicAuthEnabled] =
    useState(undefined);
  const [externalProxyAuthEnabled, setExternalProxyAuthEnabled] =
    useState(undefined);
  const [healthCheckLoading, setHealthCheckLoading] = useState(true);
  const [activeMainTab, setActiveMainTab] = useState('users');
  const [showCreateDialog, setShowCreateDialog] = useState(false);
  const [showRotateDialog, setShowRotateDialog] = useState(false);
  const [tokenToRotate, setTokenToRotate] = useState(null);
  const [rotating, setRotating] = useState(false);
  const [userSearchQuery, setUserSearchQuery] = useState('');
  const [serviceAccountSearchQuery, setServiceAccountSearchQuery] =
    useState('');
  // Filters and the shareable view state both live in the URL, keyed by name.
  const { filters, setFilters, view, setView, initialQuery } =
    useUrlFilterState(USER_FILTER_SCHEMA, USER_VIEW_SCHEMA);
  const [valueList, setValueList] = useState({
    name: [],
    userId: [],
    role: [],
    gpu: [],
    infra: [],
  });
  const [lastFetchedTime, setLastFetchedTime] = useState(null);

  // Deduplication is view state: on by default, so only the off state has to
  // travel in the link.
  const deduplicateUsers = view.deduplicate !== 'false';
  const setDeduplicateUsers = useCallback(
    (next) => setView('deduplicate', next ? 'true' : 'false'),
    [setView]
  );

  // An SSO deployment is more useful undeduplicated, since one person can hold
  // several identities. Applied once, and only when the link did not say
  // otherwise, so a shared URL always wins over the deployment default.
  const ssoDefaultApplied = useRef(false);
  useEffect(() => {
    if (ssoDefaultApplied.current || !userEmail) {
      return;
    }
    ssoDefaultApplied.current = true;
    if (initialQuery.deduplicate === undefined) {
      setView('deduplicate', 'false');
    }
  }, [userEmail, initialQuery, setView]);

  // Handle URL parameters for tab selection
  useEffect(() => {
    if (router.isReady) {
      const tab = router.query.tab;
      if (tab === 'service-accounts' && serviceAccountTokenEnabled) {
        setActiveMainTab('service-accounts');
      } else if (tab && tab !== 'users') {
        setActiveMainTab(tab); // plugin-managed tab
      } else {
        setActiveMainTab('users');
      }
    }
  }, [router.isReady, router.query.tab, serviceAccountTokenEnabled]);

  useEffect(() => {
    async function fetchHealth() {
      setHealthCheckLoading(true);
      try {
        const resp = await apiClient.get('/api/health');
        if (resp.ok) {
          const data = await resp.json();
          setBasicAuthEnabled(!!data.basic_auth_enabled);
          setServiceAccountTokenEnabled(!!data.service_account_token_enabled);
          setIngressBasicAuthEnabled(!!data.ingress_basic_auth_enabled);
          setExternalProxyAuthEnabled(!!data.external_proxy_auth_enabled);
        } else {
          setBasicAuthEnabled(false);
          setServiceAccountTokenEnabled(false);
          setIngressBasicAuthEnabled(false);
          setExternalProxyAuthEnabled(false);
        }
      } catch {
        setBasicAuthEnabled(false);
        setServiceAccountTokenEnabled(false);
        setIngressBasicAuthEnabled(false);
        setExternalProxyAuthEnabled(false);
      } finally {
        setHealthCheckLoading(false);
      }
    }
    fetchHealth();
  }, []);

  const getUserRole = useCallback(async () => {
    setRoleLoading(true);
    // The network lookup, its TTL and its retry behavior live in the shared
    // cache in client.js (fetchUserRole); this wrapper only mirrors the
    // result into page state for rendering. fetchUserRole never rejects: a
    // failed lookup resolves the anonymous sentinel (empty role).
    const data = await fetchUserRole();
    const roleData = {
      role: data.role,
      name: data.name,
      id: data.id,
      timestamp: Date.now(),
    };
    setUserRoleCache(roleData);
    setRoleLoading(false);
    return roleData;
  }, []);

  useEffect(() => {
    getUserRole();
  }, [getUserRole]);

  const checkPermissionAndAct = async (
    action,
    actionCallback,
    isAllowed = (roleData) => roleData.role === 'admin'
  ) => {
    try {
      const roleData = await getUserRole();

      if (!isAllowed(roleData)) {
        setPermissionDenialState({
          open: true,
          message: action,
          userName: roleData.name.toLowerCase(),
        });
        return false;
      }

      actionCallback();
      return true;
    } catch (error) {
      console.error('Failed to check user role:', error);
      setPermissionDenialState({
        open: true,
        message: `Error: ${error.message}`,
        userName: '',
      });
      return false;
    }
  };

  const handleRefresh = () => {
    trackUserAction('refresh');
    dashboardCache.invalidate(getUsers);
    dashboardCache.invalidate(getClusters);
    dashboardCache.invalidate(getManagedJobs, [MANAGED_JOBS_SUMMARY_ARGS]);

    if (refreshDataRef.current) {
      refreshDataRef.current();
    }
  };

  // Effect for keyboard shortcut (Cmd+R / Ctrl+R) to trigger in-page refresh
  useEffect(() => {
    const handleKeyDown = (event) => {
      // Check for Cmd+R (Mac) or Ctrl+R (Windows/Linux)
      if ((event.metaKey || event.ctrlKey) && event.key === 'r') {
        event.preventDefault(); // Prevent browser refresh
        event.stopPropagation(); // Stop event from bubbling
        handleRefresh(); // Trigger our in-page refresh
      }
    };

    // Use capture: true to intercept the event before browser handles it
    document.addEventListener('keydown', handleKeyDown, true);

    return () => {
      document.removeEventListener('keydown', handleKeyDown, true);
    };
  }, []);

  const handleCreateUser = async () => {
    if (!newUser.username || !newUser.password) {
      setCreateError(new Error('Username and password are required.'));
      setShowCreateUser(false);
      return;
    }
    trackUserAction('create');
    setCreating(true);
    setCreateError(null);
    setCreateSuccess(null);
    try {
      const response = await apiClient.post('/users/create', newUser);
      if (!response.ok) {
        const errorData = await response.json();
        throw new Error(errorData.detail || 'Failed to create user');
      }
      setCreateSuccess(`User "${newUser.username}" created successfully!`);
      setShowCreateUser(false);
      setNewUser({ username: '', password: '', role: 'user' });
      handleRefresh();
    } catch (error) {
      setCreateError(error);
      setShowCreateUser(false);
      setNewUser({ username: '', password: '', role: 'user' });
    } finally {
      setCreating(false);
    }
  };

  const handleFileUpload = async (event) => {
    const file = event.target.files[0];
    if (!file) return;

    setCsvFile(file);
    setImportResults(null);
  };

  const handleImportUsers = async () => {
    if (!csvFile) {
      alert('Please select a CSV file first.');
      return;
    }

    setImporting(true);
    try {
      const reader = new FileReader();
      reader.onload = async (e) => {
        try {
          const csvContent = e.target.result;
          const response = await apiClient.post('/users/import', {
            csv_content: csvContent,
          });

          if (!response.ok) {
            const errorData = await response.json();
            throw new Error(errorData.detail || 'Failed to import users');
          }

          const results = await response.json();

          // Create user-friendly message
          let message = `Import completed. ${results.success_count} users created successfully.`;
          if (results.error_count > 0) {
            message += `\n${results.error_count} failed.`;
            if (results.creation_errors.length > 0) {
              message += `\nErrors: ${results.creation_errors.slice(0, 3).join(', ')}`;
              if (results.creation_errors.length > 3) {
                message += ` and ${results.creation_errors.length - 3} more...`;
              }
            }
          }

          setImportResults({ message });
          if (results.success_count > 0) {
            handleRefresh();
          }
        } catch (error) {
          alert(`Error importing users: ${error.message}`);
        } finally {
          setImporting(false);
        }
      };
      reader.readAsText(csvFile);
    } catch (error) {
      alert(`Error reading file: ${error.message}`);
      setImporting(false);
    }
  };

  const handleResetPasswordClick = async (user) => {
    setResetPasswordUser(user);
    setResetPassword('');
    setShowResetPasswordDialog(true);
  };

  const handleResetPasswordSubmit = async () => {
    if (!resetPassword) {
      setCreateError(new Error('Please enter a new password.'));
      return;
    }
    setResetLoading(true);
    setResetError(null);
    try {
      const response = await apiClient.post('/users/update', {
        user_id: resetPasswordUser.userId,
        password: resetPassword,
      });
      if (!response.ok) {
        const errorData = await response.json();
        throw new Error(errorData.detail || 'Failed to reset password');
      }
      setCreateSuccess(
        `Password reset successfully for user "${resetPasswordUser.usernameDisplay}"!`
      );
      setShowResetPasswordDialog(false);
      setResetPasswordUser(null);
      setResetPassword('');
    } catch (error) {
      // Show error at top level for better visibility
      setShowResetPasswordDialog(false);
      setResetPasswordUser(null);
      setResetPassword('');
      setResetError(null);
      setCreateError(error);
    } finally {
      setResetLoading(false);
    }
  };

  const handleDeleteUserClick = (user) => {
    trackUserAction('delete');
    checkPermissionAndAct('cannot delete users', () => {
      setUserToDelete(user);
      setCheckedServiceAccounts(new Set());
      setShowDeleteConfirmDialog(true);
      if (!serviceAccountTokenEnabled) {
        setDeleteServiceAccounts([]);
        return;
      }
      setDeleteServiceAccounts(null);
      getServiceAccountTokens()
        .then((tokens) =>
          setDeleteServiceAccounts(
            serviceAccountsCreatedBy(tokens, [user.userId])
          )
        )
        .catch(() => setDeleteServiceAccounts([]));
    });
  };

  const handleDeleteUserConfirm = async () => {
    if (!userToDelete) return;
    setDeleteLoading(true);
    setDeleteError(null);
    try {
      const response = await apiClient.post('/users/delete', {
        user_id: userToDelete.userId,
      });
      if (!response.ok) {
        const errorData = await response.json();
        throw new Error(errorData.detail || 'Failed to delete user');
      }
      // The user is gone either way; a service account that cannot be
      // deleted (e.g. it owns active resources) is reported on its own.
      const notDeleted = [];
      for (const sa of deleteServiceAccounts || []) {
        if (!checkedServiceAccounts.has(sa.token_id)) continue;
        try {
          await deleteServiceAccountToken(sa.token_id);
        } catch (e) {
          notDeleted.push(`${sa.service_account_name}: ${e.message}`);
        }
      }
      setCreateSuccess(
        `User "${userToDelete.usernameDisplay}" deleted successfully!`
      );
      if (notDeleted.length > 0) {
        setCreateError(
          new Error(
            `These service accounts of "${userToDelete.usernameDisplay}" ` +
              `were not deleted:\n${notDeleted.join('\n')}`
          )
        );
      }
      setShowDeleteConfirmDialog(false);
      setUserToDelete(null);
      handleRefresh();
    } catch (error) {
      // Show error at top level for better visibility
      setShowDeleteConfirmDialog(false);
      setUserToDelete(null);
      setDeleteError(null);
      setCreateError(error);
    } finally {
      setDeleteLoading(false);
    }
  };

  const handleCancelDelete = () => {
    setShowDeleteConfirmDialog(false);
    setUserToDelete(null);
  };

  const handleCancelResetPassword = () => {
    setShowResetPasswordDialog(false);
    setResetPasswordUser(null);
    setResetPassword('');
  };

  // Show loading while fetching health check
  const handleTabChange = useCallback(
    (tab) => {
      trackUserAction('tab_change', { tab });
      setActiveMainTab(tab);
      // Keep whatever else the address bar carries: the filter params are
      // written straight to history, so rebuilding the query from scratch here
      // would drop them and leave the chip bar describing an unshareable URL.
      router.push(
        hrefWithQueryKey(
          '/users',
          window.location.search,
          'tab',
          tab === 'users' ? undefined : tab
        ),
        undefined,
        { shallow: true }
      );
    },
    [router]
  );

  if (healthCheckLoading) {
    return (
      <div className="flex justify-center items-center h-64">
        <CircularProgress />
        <span className="ml-2 text-content-tertiary">Loading...</span>
      </div>
    );
  }

  // Default filter input and active-filter chips.
  const trackNewFilter = (property, value) =>
    trackFilterUsed('user', { property, value });
  const filterInput = (
    <FilterDropdown
      propertyList={PROPERTY_OPTIONS}
      valueList={valueList}
      setFilters={setFilters}
      addFilter={addFilter}
      onFilterAdd={trackNewFilter}
      placeholder="Filter users"
    />
  );
  const filterChips = <Filters filters={filters} setFilters={setFilters} />;
  const serviceAccountSearchInput = (
    <div className="relative flex-1 max-w-md">
      <input
        type="text"
        placeholder={SERVICE_ACCOUNT_SEARCH_PLACEHOLDER}
        value={serviceAccountSearchQuery}
        onChange={(e) => {
          setServiceAccountSearchQuery(e.target.value);
        }}
        className="h-8 w-full px-3 pr-8 text-sm border border-line-strong rounded-md focus:ring-1 focus:ring-sky-solid-soft focus:border-sky-solid-soft outline-none"
      />
      {serviceAccountSearchQuery && (
        <button
          onClick={() => {
            setServiceAccountSearchQuery('');
          }}
          className="absolute right-2 top-1/2 transform -translate-y-1/2 text-content-faint hover:text-content-secondary"
          title="Clear search"
        >
          <svg
            className="h-4 w-4"
            fill="none"
            stroke="currentColor"
            viewBox="0 0 24 24"
          >
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeWidth={2}
              d="M6 18L18 6M6 6l12 12"
            />
          </svg>
        </button>
      )}
    </div>
  );

  return (
    <>
      {/* Main Tabs with Controls */}
      <div className="flex items-center justify-between mb-2">
        <div className="text-base flex items-center">
          <button
            className={`leading-none mr-6 pb-2 px-2 border-b-2 ${
              activeMainTab === 'users'
                ? 'text-brand border-sky-solid-soft'
                : 'text-content-tertiary hover:text-content border-transparent'
            }`}
            onClick={() => handleTabChange('users')}
          >
            Users
          </button>
          {serviceAccountTokenEnabled && (
            <button
              className={`leading-none mr-6 pb-2 px-2 border-b-2 ${
                activeMainTab === 'service-accounts'
                  ? 'text-brand border-sky-solid-soft'
                  : 'text-content-tertiary hover:text-content border-transparent'
              }`}
              onClick={() => handleTabChange('service-accounts')}
            >
              Service Accounts
            </button>
          )}
          <PluginSlot
            name="users.tabs"
            context={{ activeTab: activeMainTab, onTabChange: handleTabChange }}
            wrapperClassName="contents"
          />
        </div>

        <div className="flex items-center">
          {loading && (
            <div className="flex items-center mr-2">
              <CircularProgress size={15} className="mt-0" />
              <span className="ml-2 text-content-tertiary">Loading...</span>
            </div>
          )}
          {activeMainTab === 'users' &&
            basicAuthEnabled &&
            userRoleCache?.role === 'admin' && (
              <button
                onClick={async () => {
                  await checkPermissionAndAct('cannot create users', () => {
                    setShowCreateUser(true);
                  });
                }}
                className="text-brand hover:text-brand-bright flex items-center rounded px-2 py-1 mr-2"
                title="Create New User"
              >
                + New User
              </button>
            )}
          {activeMainTab === 'users' &&
            basicAuthEnabled &&
            userRoleCache?.role === 'admin' && (
              <button
                onClick={async () => {
                  await checkPermissionAndAct('cannot import users', () => {
                    setShowImportExportDialog(true);
                  });
                }}
                className="text-brand hover:text-brand-bright flex items-center rounded px-2 py-1 mr-2"
                title="Import/Export Users"
              >
                <UploadIcon className="h-4 w-4 mr-1" />
                Import/Export
              </button>
            )}

          {!loading && lastFetchedTime && (
            <LastUpdatedTimestamp
              timestamp={lastFetchedTime}
              className="mr-2"
            />
          )}
          <button
            onClick={handleRefresh}
            disabled={loading}
            className="text-brand hover:text-brand-bright flex items-center"
          >
            <RotateCwIcon className="h-4 w-4 mr-1.5" />
            {!isMobile && <span>Refresh</span>}
          </button>
        </div>
      </div>

      {/* Filter/Search and Create Service Account Row */}
      <div className="flex items-center justify-between mb-4">
        {activeMainTab === 'users' ? (
          <div className="w-full sm:w-auto max-w-xl">
            <PluginSlot
              name="users.filters.input"
              context={{
                filters,
                setFilters,
                addFilter,
                propertyList: PROPERTY_OPTIONS,
                valueList,
                placeholder: 'Filter users',
                onFilterAdd: trackNewFilter,
                defaultContent: filterInput,
              }}
              fallback={filterInput}
            />
          </div>
        ) : activeMainTab === 'service-accounts' ? (
          <PluginSlot
            name="users.service-accounts.filters.input"
            context={{
              searchQuery: serviceAccountSearchQuery,
              setSearchQuery: setServiceAccountSearchQuery,
              placeholder: SERVICE_ACCOUNT_SEARCH_PLACEHOLDER,
              defaultContent: serviceAccountSearchInput,
            }}
            wrapperClassName="w-full sm:w-auto max-w-xl"
            fallback={serviceAccountSearchInput}
          />
        ) : (
          <PluginSlot
            name="users.tab-filter"
            context={{ activeTab: activeMainTab }}
            wrapperClassName="contents"
          />
        )}

        {/* Deduplicate Users Toggle - only show on users tab when NOT using SSO/OAuth2 */}
        {activeMainTab === 'users' && !userEmail && (
          <label className="flex items-center cursor-pointer ml-4">
            <input
              type="checkbox"
              checked={deduplicateUsers}
              onChange={(e) => {
                const newValue = e.target.checked;
                setDeduplicateUsers(newValue);
              }}
              className="sr-only"
            />
            <div
              className={`relative inline-flex h-5 w-9 items-center rounded-full transition-colors ${
                deduplicateUsers ? 'bg-sky-solid' : 'bg-surface-stronger'
              }`}
            >
              <span
                className={`inline-block h-3 w-3 transform rounded-full bg-surface transition-transform ${
                  deduplicateUsers ? 'translate-x-5' : 'translate-x-1'
                }`}
              />
            </div>
            <span className="ml-2 text-sm text-content">Deduplicate users</span>
          </label>
        )}

        {/* Plugin actions slot for users tab */}
        {activeMainTab === 'users' && <PluginSlot name="users.actions" />}

        {/* Create Service Account Button for Service Accounts Tab */}
        {activeMainTab === 'service-accounts' && serviceAccountTokenEnabled && (
          <button
            onClick={() => {
              checkPermissionAndAct(
                'cannot create service account tokens',
                () => {
                  setShowCreateDialog(true);
                },
                canCreateServiceAccountToken
              );
            }}
            className="ml-4 bg-sky-solid hover:bg-sky-solid-hover text-white flex items-center rounded-md px-3 py-1 text-sm font-medium transition-colors duration-200"
            title="Create Service Account"
          >
            <PlusIcon className="h-4 w-4 mr-2" />
            Create Service Account
          </button>
        )}
      </div>

      {/* Display Active Filters - only for users tab */}
      {activeMainTab === 'users' && (
        <PluginSlot
          name="users.filters.active"
          context={{ filters, setFilters, defaultContent: filterChips }}
          fallback={filterChips}
        />
      )}

      {/* Error/Success messages positioned at top right, below navigation bar */}
      <div className="fixed top-20 right-4 z-[9999] max-w-md">
        <SuccessDisplay
          message={createSuccess}
          onDismiss={() => setCreateSuccess(null)}
        />
        <ErrorDisplay
          error={createError}
          title="Error"
          onDismiss={() => setCreateError(null)}
        />
      </div>

      {activeMainTab === 'users' ? (
        <UsersTable
          refreshInterval={REFRESH_INTERVAL}
          setLoading={setLoading}
          refreshDataRef={refreshDataRef}
          checkPermissionAndAct={checkPermissionAndAct}
          roleLoading={roleLoading}
          onResetPassword={handleResetPasswordClick}
          onDeleteUser={handleDeleteUserClick}
          basicAuthEnabled={basicAuthEnabled}
          ingressBasicAuthEnabled={ingressBasicAuthEnabled}
          externalProxyAuthEnabled={externalProxyAuthEnabled}
          currentUserRole={userRoleCache?.role}
          currentUserId={userRoleCache?.id}
          filters={filters}
          setValueList={setValueList}
          deduplicateUsers={deduplicateUsers}
          setLastFetchedTime={setLastFetchedTime}
          setCreateError={setCreateError}
        />
      ) : activeMainTab === 'service-accounts' ? (
        serviceAccountTokenEnabled && (
          <ServiceAccountTokensView
            checkPermissionAndAct={checkPermissionAndAct}
            userRoleCache={userRoleCache}
            setCreateSuccess={setCreateSuccess}
            setCreateError={setCreateError}
            showCreateDialog={showCreateDialog}
            setShowCreateDialog={setShowCreateDialog}
            showRotateDialog={showRotateDialog}
            setShowRotateDialog={setShowRotateDialog}
            tokenToRotate={tokenToRotate}
            setTokenToRotate={setTokenToRotate}
            rotating={rotating}
            setRotating={setRotating}
            searchQuery={serviceAccountSearchQuery}
            setSearchQuery={setServiceAccountSearchQuery}
          />
        )
      ) : (
        <PluginSlot
          name="users.tab-content"
          context={{ activeTab: activeMainTab }}
        />
      )}

      {/* Create User Dialog */}
      <Dialog
        open={showCreateUser}
        onOpenChange={(open) => {
          setShowCreateUser(open);
          if (!open) {
            setCreateError(null);
          }
        }}
      >
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>Create User</DialogTitle>
          </DialogHeader>
          <div className="flex flex-col gap-4 py-4">
            <div className="grid gap-2">
              <label className="text-sm font-medium text-content">
                Username
              </label>
              <input
                className="border rounded px-3 py-2 w-full"
                placeholder="Username"
                value={newUser.username}
                onChange={(e) =>
                  setNewUser({ ...newUser, username: e.target.value })
                }
              />
            </div>
            <div className="grid gap-2">
              <label className="text-sm font-medium text-content">
                Password
              </label>
              <div className="relative">
                <input
                  className="border rounded px-3 py-2 w-full pr-10"
                  placeholder="Password"
                  type={showPassword ? 'text' : 'password'}
                  value={newUser.password}
                  onChange={(e) =>
                    setNewUser({ ...newUser, password: e.target.value })
                  }
                />
                <button
                  type="button"
                  className="absolute inset-y-0 right-0 pr-3 flex items-center text-content-faint hover:text-content-secondary"
                  onClick={() => setShowPassword(!showPassword)}
                >
                  {showPassword ? (
                    <EyeOffIcon className="h-4 w-4" />
                  ) : (
                    <EyeIcon className="h-4 w-4" />
                  )}
                </button>
              </div>
            </div>
            <div className="grid gap-2">
              <label className="text-sm font-medium text-content">Role</label>
              <select
                className="border rounded px-3 py-2 w-full"
                value={newUser.role}
                onChange={(e) =>
                  setNewUser({ ...newUser, role: e.target.value })
                }
              >
                <option value="user">User</option>
                <option value="admin">Admin</option>
                <option value="viewer">Viewer</option>
              </select>
            </div>
          </div>
          <DialogFooter>
            <button
              className="inline-flex items-center justify-center rounded-md text-sm font-medium ring-offset-background transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 border border-input bg-background hover:bg-accent hover:text-accent-foreground h-10 px-4 py-2"
              onClick={() => setShowCreateUser(false)}
              disabled={creating}
            >
              Cancel
            </button>
            <button
              className="inline-flex items-center justify-center rounded-md text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 bg-sky-solid text-white hover:bg-sky-solid-hover h-10 px-4 py-2"
              onClick={handleCreateUser}
              disabled={creating}
            >
              {creating ? 'Creating...' : 'Create'}
            </button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={permissionDenialState.open}
        onOpenChange={(open) => {
          setPermissionDenialState((prev) => ({ ...prev, open }));
          if (!open) {
            setCreateError(null);
          }
        }}
      >
        <DialogContent className="sm:max-w-md transition-all duration-200 ease-in-out">
          <DialogHeader>
            <DialogTitle>Permission Denied</DialogTitle>
            <DialogDescription>
              {roleLoading ? (
                <div className="flex items-center py-2">
                  <CircularProgress size={16} className="mr-2" />
                  <span>Checking permissions...</span>
                </div>
              ) : (
                <>
                  {permissionDenialState.userName ? (
                    <>
                      {permissionDenialState.userName} is logged in as non-admin
                      and {permissionDenialState.message}.
                    </>
                  ) : (
                    permissionDenialState.message
                  )}
                </>
              )}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() =>
                setPermissionDenialState((prev) => ({ ...prev, open: false }))
              }
              disabled={roleLoading}
            >
              OK
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Import/Export Users Dialog */}
      <Dialog
        open={showImportExportDialog}
        onOpenChange={(open) => {
          setShowImportExportDialog(open);
          if (!open) {
            setCreateError(null);
          }
        }}
      >
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>Import/Export Users</DialogTitle>
          </DialogHeader>

          {/* Tabs */}
          <div className="flex border-b border-line mb-4">
            <button
              className={`px-4 py-2 text-sm font-medium ${
                activeTab === 'import'
                  ? 'border-b-2 border-sky-solid-soft text-sky-fg'
                  : 'text-content-tertiary hover:text-content'
              }`}
              onClick={() => setActiveTab('import')}
            >
              Import
            </button>
            <button
              className={`px-4 py-2 text-sm font-medium ${
                activeTab === 'export'
                  ? 'border-b-2 border-sky-solid-soft text-sky-fg'
                  : 'text-content-tertiary hover:text-content'
              }`}
              onClick={() => setActiveTab('export')}
            >
              Export
            </button>
          </div>

          <div className="flex flex-col gap-4 py-4">
            {activeTab === 'import' ? (
              <>
                <div className="grid gap-2">
                  <label className="text-sm font-medium text-content">
                    CSV File
                  </label>
                  <input
                    type="file"
                    accept=".csv"
                    onChange={handleFileUpload}
                    className="border rounded px-3 py-2 w-full"
                  />
                  <p className="text-xs text-content-tertiary">
                    CSV should have columns: username, password, role
                    <br />
                    Supports both plain text passwords and exported password
                    hashes.
                  </p>
                </div>

                {importResults && (
                  <div className="p-3 bg-green-tint border border-green-line rounded text-green-fg-strong text-sm">
                    {importResults.message}
                  </div>
                )}
              </>
            ) : (
              <>
                <div className="grid gap-2">
                  <label className="text-sm font-medium text-content">
                    Export Users to CSV
                  </label>
                  <p className="text-xs text-content-tertiary">
                    Download all users as a CSV file with password hashes.
                  </p>
                  <div className="p-3 bg-amber-tint border border-amber-line rounded">
                    <p className="text-sm text-amber-fg-strong">
                      ⚠️ This will export all users with columns: username,
                      password (hashed), role
                    </p>
                    <p className="text-xs text-amber-fg mt-1">
                      Password hashes can be imported directly for system
                      backups.
                    </p>
                  </div>
                </div>
              </>
            )}
          </div>

          <DialogFooter>
            <button
              className="inline-flex items-center justify-center rounded-md text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 border border-input bg-background hover:bg-accent hover:text-accent-foreground h-10 px-4 py-2"
              onClick={() => setShowImportExportDialog(false)}
              disabled={importing}
            >
              Cancel
            </button>
            {activeTab === 'import' ? (
              <button
                className="inline-flex items-center justify-center rounded-md text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 bg-sky-solid text-white hover:bg-sky-solid-hover h-10 px-4 py-2"
                onClick={handleImportUsers}
                disabled={importing || !csvFile}
              >
                {importing ? 'Importing...' : 'Import'}
              </button>
            ) : (
              <button
                className="inline-flex items-center justify-center rounded-md text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 bg-sky-solid text-white hover:bg-sky-solid-hover h-10 px-4 py-2"
                onClick={async () => {
                  try {
                    const response = await apiClient.get('/users/export');
                    if (!response.ok) {
                      const errorData = await response.json();
                      throw new Error(
                        errorData.detail || 'Failed to export users'
                      );
                    }

                    const data = await response.json();
                    const csvContent = data.csv_content;

                    // Download the CSV file
                    const blob = new Blob([csvContent], {
                      type: 'text/csv;charset=utf-8;',
                    });
                    const url = URL.createObjectURL(blob);
                    const link = document.createElement('a');
                    link.href = url;
                    const now = new Date();
                    const pad = (n) => String(n).padStart(2, '0');
                    const y = now.getFullYear();
                    const m = pad(now.getMonth() + 1);
                    const d = pad(now.getDate());
                    const h = pad(now.getHours());
                    const min = pad(now.getMinutes());
                    const s = pad(now.getSeconds());
                    link.download = `users_export_${y}-${m}-${d}-${h}-${min}-${s}.csv`;
                    link.click();
                    URL.revokeObjectURL(url);
                    trackUserAction('export_csv', {
                      user_count: data.user_count,
                      filename: link.download,
                    });

                    // Show success message
                    alert(
                      `Successfully exported ${data.user_count} users to CSV file.`
                    );
                  } catch (error) {
                    alert(`Error exporting users: ${error.message}`);
                  }
                }}
              >
                <DownloadIcon className="h-4 w-4 mr-1" />
                Export
              </button>
            )}
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Reset Password Dialog */}
      <Dialog
        open={showResetPasswordDialog}
        onOpenChange={(open) => {
          if (open) return;
          handleCancelResetPassword();
          setCreateError(null);
        }}
      >
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>Reset Password</DialogTitle>
            <DialogDescription>
              Enter a new password for{' '}
              {resetPasswordUser?.usernameDisplay || 'this user'}.
            </DialogDescription>
          </DialogHeader>

          <div className="flex flex-col gap-4 py-4">
            <div className="grid gap-2">
              <label className="text-sm font-medium text-content">
                New Password
              </label>
              <input
                type="password"
                className="border rounded px-3 py-2 w-full"
                placeholder="Enter new password"
                value={resetPassword}
                onChange={(e) => setResetPassword(e.target.value)}
                autoFocus
              />
            </div>
          </div>

          <DialogFooter>
            <Button
              variant="outline"
              onClick={handleCancelResetPassword}
              disabled={resetLoading}
            >
              Cancel
            </Button>
            <Button
              variant="default"
              onClick={handleResetPasswordSubmit}
              disabled={resetLoading || !resetPassword}
              className="bg-sky-solid text-white hover:bg-sky-solid-hover"
            >
              {resetLoading ? 'Resetting...' : 'Reset Password'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Delete User Confirmation Dialog */}
      <Dialog
        open={showDeleteConfirmDialog}
        onOpenChange={(open) => {
          if (open) return;
          handleCancelDelete();
          setCreateError(null);
        }}
      >
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>Delete User</DialogTitle>
            <DialogDescription>
              Are you sure you want to delete user &quot;
              {userToDelete?.usernameDisplay || 'this user'}&quot;? This action
              cannot be undone.
            </DialogDescription>
          </DialogHeader>

          {deleteServiceAccounts?.length !== 0 && (
            <div className="flex flex-col gap-4 py-4">
              {deleteServiceAccounts === null && (
                <div className="text-sm text-content-tertiary">
                  Loading service accounts...
                </div>
              )}
              {deleteServiceAccounts?.length > 0 && (
                <div
                  className="border border-amber-line rounded-md text-sm"
                  data-testid="delete-user-service-accounts"
                >
                  <div className="px-3 py-2 text-amber-fg-stronger border-b border-amber-line bg-amber-tint">
                    Service accounts this user created keep working after the
                    user is deleted.{' '}
                    {deletingSelf
                      ? 'You cannot delete them here, since you are deleting ' +
                        'yourself: delete them under Service Accounts first, or ' +
                        'ask another admin.'
                      : 'Check the ones to delete too.'}
                  </div>
                  <div className="max-h-40 overflow-y-auto divide-y divide-line-subtle">
                    {deleteServiceAccounts.map((sa) => (
                      <label
                        key={sa.token_id}
                        className="flex items-center gap-2 px-3 py-1.5 cursor-pointer"
                      >
                        <input
                          type="checkbox"
                          checked={checkedServiceAccounts.has(sa.token_id)}
                          // Deleting yourself ends your login before these run.
                          disabled={deleteLoading || deletingSelf}
                          onChange={(e) => {
                            const next = new Set(checkedServiceAccounts);
                            if (e.target.checked) next.add(sa.token_id);
                            else next.delete(sa.token_id);
                            setCheckedServiceAccounts(next);
                          }}
                        />
                        <span className="truncate">
                          {sa.service_account_name}
                          <span className="text-content-faint">
                            {' '}
                            ({effectiveRole(sa.service_account_roles)})
                          </span>
                        </span>
                      </label>
                    ))}
                  </div>
                </div>
              )}
            </div>
          )}

          <DialogFooter>
            <Button
              variant="outline"
              onClick={handleCancelDelete}
              disabled={deleteLoading}
            >
              Cancel
            </Button>
            <Button
              variant="destructive"
              onClick={handleDeleteUserConfirm}
              disabled={deleteLoading || deleteServiceAccounts === null}
            >
              {deleteLoading ? 'Deleting...' : 'Delete'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}

function UsersTable({
  refreshInterval,
  setLoading,
  refreshDataRef,
  checkPermissionAndAct,
  roleLoading,
  onResetPassword,
  onDeleteUser,
  basicAuthEnabled,
  ingressBasicAuthEnabled,
  externalProxyAuthEnabled,
  currentUserRole,
  currentUserId,
  filters,
  setValueList,
  deduplicateUsers,
  setLastFetchedTime,
  setCreateError,
}) {
  const [usersWithCounts, setUsersWithCounts] = useState([]);
  const [isLoading, setIsLoading] = useState(true);
  const [hasInitiallyLoaded, setHasInitiallyLoaded] = useState(false);
  const [sortConfig, setSortConfig] = useState({
    key: 'default',
    direction: 'descending',
  });
  const [editingUserId, setEditingUserId] = useState(null);
  const [currentEditingRole, setCurrentEditingRole] = useState('');
  // A role change waiting for confirmation: { userId, role, accounts, resolve }.
  const [roleChangeConfirm, setRoleChangeConfirm] = useState(null);

  // Multi-select state for batch operations on users.
  // Only enabled when the current user is an admin (the checkbox column is
  // hidden otherwise). System users cannot be selected.
  const [selectedUserIds, setSelectedUserIds] = useState(new Set());
  const [bulkDialog, setBulkDialog] = useState(null); // 'role' | 'add' | 'remove'

  // Lookup dictionary for GPU type and infra filtering
  // Structure: infra -> gpuType -> userId -> { clusterCount, jobCount, gpuCount }
  const [combinedLookup, setCombinedLookup] = useState({});
  const [lookupsReady, setLookupsReady] = useState(false);

  const fetchDataAndProcess = useCallback(
    async (showLoading = false) => {
      if (setLoading && showLoading) setLoading(true);
      if (showLoading) setIsLoading(true);
      setLookupsReady(false); // Reset lookups state when starting to fetch
      try {
        // Step 1: Load users first and show them immediately
        const usersData = await dashboardCache.get(getUsers);

        // Show users immediately with placeholder counts
        const initialProcessedUsers = (usersData || []).map((user) => ({
          ...user,
          usernameDisplay: parseUsername(user.username, user.userId),
          fullEmailID: getFullEmailID(user.username, user.userId),
          clusterCount: -1, // Use -1 as loading indicator
          jobCount: -1, // Use -1 as loading indicator
          gpuCount: -1, // Use -1 as loading indicator
        }));

        setUsersWithCounts(initialProcessedUsers);
        setHasInitiallyLoaded(true);

        // Clear loading indicators now that we have users
        if (setLoading && showLoading) setLoading(false);
        if (showLoading) setIsLoading(false);

        // Step 2: Load clusters and jobs in background and update counts
        const { clustersData, jobsResponse } = await fetchClustersAndJobs();

        const jobsData = jobsResponse.jobs || [];

        // Build combined lookup dictionary for GPU type and infra filtering
        // Structure: userId -> infra -> gpuType -> { clusterCount, jobCount, gpuCount }
        //            userId -> infra -> "Total" -> { clusterCount, jobCount, gpuCount }
        //            userId -> "Total" -> gpuType -> { clusterCount, jobCount, gpuCount }
        const newCombinedLookup = {};

        // Helper to extract GPU type from accelerators
        const extractGPUType = (accelerators) => {
          if (!accelerators) return null;

          let parsed = accelerators;
          if (typeof accelerators === 'string') {
            try {
              const jsonStr = accelerators
                .replace(/'/g, '"')
                .replace(/None/g, 'null');
              parsed = JSON.parse(jsonStr);
            } catch (e) {
              return null;
            }
          }

          if (typeof parsed === 'object' && parsed !== null) {
            const entries = Object.entries(parsed);
            if (entries.length > 0) {
              return entries[0][0]; // Return GPU type (the key)
            }
          }
          return null;
        };

        // Helper to update combined lookup
        const updateCombinedLookup = (
          userId,
          infra,
          gpuType,
          clusterDelta,
          jobDelta,
          gpuDelta
        ) => {
          if (!userId || !infra) return;

          // Initialize user structure
          if (!newCombinedLookup[userId]) {
            newCombinedLookup[userId] = {};
          }

          // Initialize infra structure
          if (!newCombinedLookup[userId][infra]) {
            newCombinedLookup[userId][infra] = {};
          }

          // Initialize cross-infra "Total" structure
          if (!newCombinedLookup[userId]['Total']) {
            newCombinedLookup[userId]['Total'] = {};
          }

          // Update infra -> "Total" (all resources in this infra)
          if (!newCombinedLookup[userId][infra]['Total']) {
            newCombinedLookup[userId][infra]['Total'] = {
              clusterCount: 0,
              jobCount: 0,
              gpuCount: 0,
            };
          }
          newCombinedLookup[userId][infra]['Total'].clusterCount +=
            clusterDelta;
          newCombinedLookup[userId][infra]['Total'].jobCount += jobDelta;
          newCombinedLookup[userId][infra]['Total'].gpuCount += gpuDelta;

          // Update infra -> gpuType (specific GPU type in this infra) if gpuType exists
          if (gpuType) {
            if (!newCombinedLookup[userId][infra][gpuType]) {
              newCombinedLookup[userId][infra][gpuType] = {
                clusterCount: 0,
                jobCount: 0,
                gpuCount: 0,
              };
            }
            newCombinedLookup[userId][infra][gpuType].clusterCount +=
              clusterDelta;
            newCombinedLookup[userId][infra][gpuType].jobCount += jobDelta;
            newCombinedLookup[userId][infra][gpuType].gpuCount += gpuDelta;

            // Update "Total" -> gpuType (cross-infra aggregates for this GPU type)
            if (!newCombinedLookup[userId]['Total'][gpuType]) {
              newCombinedLookup[userId]['Total'][gpuType] = {
                clusterCount: 0,
                jobCount: 0,
                gpuCount: 0,
              };
            }
            newCombinedLookup[userId]['Total'][gpuType].clusterCount +=
              clusterDelta;
            newCombinedLookup[userId]['Total'][gpuType].jobCount += jobDelta;
            newCombinedLookup[userId]['Total'][gpuType].gpuCount += gpuDelta;
          }
        };

        // Process clusters to build lookup
        for (const cluster of clustersData || []) {
          const userId = cluster.user_hash;
          if (!userId) continue;

          const gpuType = extractGPUType(cluster.gpus);
          const infra = cluster.infra;

          // Count GPUs (only from active clusters)
          let gpuCount = 0;
          if (cluster.status !== 'STOPPED' && cluster.status !== 'TERMINATED') {
            const gpuCountPerNode = getGPUCount(
              cluster.gpus,
              `Cluster ${cluster.cluster}`
            );
            // Multiply by number of nodes to get total GPU count
            const numNodes = cluster.num_nodes || 1;
            gpuCount = gpuCountPerNode * numNodes;
          }

          updateCombinedLookup(userId, infra, gpuType, 1, 0, gpuCount);
        }

        // Process jobs to build lookup
        for (const job of jobsData || []) {
          if (!ACTIVE_JOB_STATUSES.has(job.status)) continue;

          const userId = job.user_hash;
          if (!userId) continue;

          const gpuType = extractGPUType(job.accelerators);
          const infra = job.infra;
          // The job is always counted toward the (active) job count, but only
          // contributes GPUs if it has actually been allocated them.
          const gpuCount = getJobGpuCount(job);

          updateCombinedLookup(userId, infra, gpuType, 0, 1, gpuCount);
        }

        // Store the lookup dictionary
        setCombinedLookup(newCombinedLookup);
        setLookupsReady(true); // Mark lookups as ready

        // Update users with actual counts (without filter applied)
        const finalProcessedUsers = (usersData || []).map((user) => {
          let clusterCount = 0;
          let clusterGPUCount = 0;
          let jobCount = 0;
          let jobGPUCount = 0;

          // Count clusters and sum GPUs in one pass (exclude STOPPED and TERMINATED clusters from GPU count)
          for (const cluster of clustersData || []) {
            if (cluster.user_hash === user.userId) {
              clusterCount++;
              // Only count GPUs from active clusters (exclude STOPPED and TERMINATED)
              if (
                cluster.status !== 'STOPPED' &&
                cluster.status !== 'TERMINATED'
              ) {
                const gpuCountPerNode = getGPUCount(
                  cluster.gpus,
                  `Cluster ${cluster.cluster}`
                );
                // Multiply by number of nodes to get total GPU count
                const numNodes = cluster.num_nodes || 1;
                clusterGPUCount += gpuCountPerNode * numNodes;
              }
            }
          }

          // Count active jobs and sum GPUs in one pass
          for (const job of jobsData || []) {
            if (
              job.user_hash === user.userId &&
              ACTIVE_JOB_STATUSES.has(job.status)
            ) {
              jobCount++;
              jobGPUCount += getJobGpuCount(job);
            }
          }

          return {
            ...user,
            usernameDisplay: parseUsername(user.username, user.userId),
            fullEmailID: getFullEmailID(user.username, user.userId),
            clusterCount,
            jobCount,
            gpuCount: clusterGPUCount + jobGPUCount,
          };
        });

        // Collect unique GPU types and infra values for filter dropdowns
        const infras = new Set();
        const gpuTypes = new Set();

        for (const userLookup of Object.values(newCombinedLookup)) {
          // Collect infras (skip "Total" key)
          for (const infra of Object.keys(userLookup)) {
            if (infra !== 'Total') {
              infras.add(infra);
            }
          }
          // Collect GPU types from cross-infra "Total"
          if (userLookup['Total']) {
            for (const gpuType of Object.keys(userLookup['Total'])) {
              gpuTypes.add(gpuType);
            }
          }
        }

        // Update valueList for filter autocomplete
        const names = new Set();
        const userIds = new Set();
        const roles = new Set();

        finalProcessedUsers.forEach((user) => {
          if (user.usernameDisplay) names.add(user.usernameDisplay);
          if (user.userId) userIds.add(user.userId);
          if (user.role) roles.add(user.role);
        });

        setValueList({
          name: Array.from(names).sort(),
          userId: Array.from(userIds).sort(),
          role: Array.from(roles).sort(),
          gpu: Array.from(gpuTypes).sort(),
          infra: Array.from(infras).sort(),
        });

        setUsersWithCounts(finalProcessedUsers);
      } catch (error) {
        console.error('Failed to fetch or process user data:', error);
        setUsersWithCounts([]);
        setHasInitiallyLoaded(true);
        if (setLoading && showLoading) setLoading(false);
        if (showLoading) setIsLoading(false);
      } finally {
        if (setLastFetchedTime) setLastFetchedTime(new Date());
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [setLoading, setLastFetchedTime]
  );

  useEffect(() => {
    if (refreshDataRef) {
      refreshDataRef.current = () => fetchDataAndProcess(true); // Show loading on manual refresh
    }
  }, [refreshDataRef, fetchDataAndProcess]);

  useEffect(() => {
    const initializeData = async () => {
      // Reset loading state when component mounts
      setHasInitiallyLoaded(false);
      setIsLoading(true);

      // Trigger cache preloading for users page and background preload other pages
      await cachePreloader.preloadForPage('users');

      fetchDataAndProcess(true); // Show loading on initial load
    };

    initializeData();

    const interval = setInterval(() => {
      if (window.document.visibilityState === 'visible') {
        fetchDataAndProcess(false); // Don't show loading on background refresh
      }
    }, refreshInterval);
    return () => clearInterval(interval);
  }, [fetchDataAndProcess, refreshInterval]);

  const filteredAndSortedUsers = useMemo(() => {
    let filtered = usersWithCounts;

    // Separate GPU type and infra filters from standard filters
    // Note: filter.property contains the label (e.g., "GPU", "Infra"), not the value
    const standardFilters = filters.filter(
      (f) => f.property !== 'GPU' && f.property !== 'Infra'
    );
    const gpuTypeFilters = filters.filter((f) => f.property === 'GPU');
    const infraFilters = filters.filter((f) => f.property === 'Infra');

    // Apply standard filters using the shared filter system
    if (standardFilters.length > 0) {
      filtered = filterData(
        usersWithCounts.map((user) => ({
          ...user,
          name: user.usernameDisplay,
          // `evaluateCondition` looks the field up by the chip's label
          // lowercased, so the User ID chip needs a matching field name. The
          // URL key is `userId`; only this in-memory alias keeps the space.
          'user id': user.userId,
        })),
        standardFilters
      );
    }

    // Helper to get counts from lookup for a user given filter criteria
    // gpuTypeFilters and infraFilters are arrays - we OR within same type, AND across types
    const getFilteredCounts = (
      userId,
      gpuTypeFilterValues,
      infraFilterValues
    ) => {
      let clusterCount = 0;
      let jobCount = 0;
      let gpuCount = 0;

      const userLookup = combinedLookup[userId];
      if (!userLookup) {
        return { clusterCount: 0, jobCount: 0, gpuCount: 0 };
      }

      // Normalize filter values to lowercase
      const normalizedGpuTypes = gpuTypeFilterValues.map((v) =>
        v.toLowerCase()
      );
      const normalizedInfras = infraFilterValues.map((v) => v.toLowerCase());

      const hasGpuTypeFilters = normalizedGpuTypes.length > 0;
      const hasInfraFilters = normalizedInfras.length > 0;

      // Case 1: Both GPU and Infra filters (AND between types, OR within types)
      if (hasGpuTypeFilters && hasInfraFilters) {
        for (const infraFilter of normalizedInfras) {
          for (const [infra, gpuTypeMap] of Object.entries(userLookup)) {
            if (infra === 'Total') continue;
            if (infra.toLowerCase() !== infraFilter) continue;

            for (const gpuTypeFilter of normalizedGpuTypes) {
              for (const [gpuType, counts] of Object.entries(gpuTypeMap)) {
                if (gpuType === 'Total') continue;
                if (gpuType.toLowerCase() === gpuTypeFilter) {
                  clusterCount += counts.clusterCount;
                  jobCount += counts.jobCount;
                  gpuCount += counts.gpuCount;
                }
              }
            }
          }
        }
      }
      // Case 2: Infra only
      else if (hasInfraFilters) {
        for (const infraFilter of normalizedInfras) {
          for (const [infra, gpuTypeMap] of Object.entries(userLookup)) {
            if (infra === 'Total') continue;
            if (infra.toLowerCase() === infraFilter && gpuTypeMap['Total']) {
              const counts = gpuTypeMap['Total'];
              clusterCount += counts.clusterCount;
              jobCount += counts.jobCount;
              gpuCount += counts.gpuCount;
            }
          }
        }
      }
      // Case 3: GPU type only
      else if (hasGpuTypeFilters) {
        if (userLookup['Total']) {
          for (const gpuTypeFilter of normalizedGpuTypes) {
            for (const [gpuType, counts] of Object.entries(
              userLookup['Total']
            )) {
              if (gpuType.toLowerCase() === gpuTypeFilter) {
                clusterCount += counts.clusterCount;
                jobCount += counts.jobCount;
                gpuCount += counts.gpuCount;
              }
            }
          }
        }
      }

      return { clusterCount, jobCount, gpuCount };
    };

    // Apply GPU type and infra filters
    const hasGpuTypeFilter = gpuTypeFilters.length > 0;
    const hasInfraFilter = infraFilters.length > 0;

    if (hasGpuTypeFilter || hasInfraFilter) {
      // Extract filter values - support multiple filters of same type (OR logic)
      const gpuTypeFilterValues = gpuTypeFilters
        .map((f) => f.value)
        .filter(Boolean);
      const infraFilterValues = infraFilters
        .map((f) => f.value)
        .filter(Boolean);

      // Normalize to lowercase for matching
      const normalizedGpuTypes = gpuTypeFilterValues.map((v) =>
        v.toLowerCase()
      );
      const normalizedInfras = infraFilterValues.map((v) => v.toLowerCase());

      // Filter users: check if they have ANY resources matching the filters
      filtered = filtered.filter((user) => {
        const userLookup = combinedLookup[user.userId];
        if (!userLookup) return false;

        // Case 1: Both GPU and Infra filters
        if (hasGpuTypeFilter && hasInfraFilter) {
          for (const infraFilter of normalizedInfras) {
            for (const [infra, gpuTypeMap] of Object.entries(userLookup)) {
              if (infra === 'Total') continue;
              if (infra.toLowerCase() !== infraFilter) continue;

              for (const gpuTypeFilter of normalizedGpuTypes) {
                for (const gpuType of Object.keys(gpuTypeMap)) {
                  if (gpuType === 'Total') continue;
                  if (gpuType.toLowerCase() === gpuTypeFilter) {
                    return true;
                  }
                }
              }
            }
          }
        }
        // Case 2: Infra only
        else if (hasInfraFilter) {
          for (const infraFilter of normalizedInfras) {
            for (const infra of Object.keys(userLookup)) {
              if (infra === 'Total') continue;
              if (infra.toLowerCase() === infraFilter) {
                return true;
              }
            }
          }
        }
        // Case 3: GPU type only
        else if (hasGpuTypeFilter) {
          if (userLookup['Total']) {
            for (const gpuTypeFilter of normalizedGpuTypes) {
              for (const gpuType of Object.keys(userLookup['Total'])) {
                if (gpuType.toLowerCase() === gpuTypeFilter) {
                  return true;
                }
              }
            }
          }
        }

        return false;
      });

      // Update counts for filtered users
      filtered = filtered.map((user) => {
        const filteredCounts = getFilteredCounts(
          user.userId,
          gpuTypeFilterValues,
          infraFilterValues
        );

        return {
          ...user,
          clusterCount: filteredCounts.clusterCount,
          jobCount: filteredCounts.jobCount,
          gpuCount: filteredCounts.gpuCount,
        };
      });
    }

    // Deduplicate by username if toggle is enabled
    if (deduplicateUsers) {
      const deduped = {};
      filtered.forEach((user) => {
        const name = user.usernameDisplay;
        if (!deduped[name]) {
          // Initialize with first user
          deduped[name] = {
            ...user,
            // Track all userIds for this username
            userIds: [user.userId],
            // Track counts that will be summed
            clusterCount: user.clusterCount,
            jobCount: user.jobCount,
            gpuCount: user.gpuCount,
            // Track the oldest created_at
            created_at: user.created_at,
          };
        } else {
          // Merge with existing entry
          deduped[name].userIds.push(user.userId);

          // Sum cluster counts (handle loading state smartly)
          if (user.clusterCount !== -1) {
            // If current user has a valid count
            if (deduped[name].clusterCount === -1) {
              // Replace loading state with actual count
              deduped[name].clusterCount = user.clusterCount;
            } else {
              // Add to existing valid count
              deduped[name].clusterCount += user.clusterCount;
            }
          }
          // If user.clusterCount === -1 and deduped already has valid count, keep existing

          // Sum job counts (same logic)
          if (user.jobCount !== -1) {
            if (deduped[name].jobCount === -1) {
              deduped[name].jobCount = user.jobCount;
            } else {
              deduped[name].jobCount += user.jobCount;
            }
          }

          // Sum GPU counts (same logic)
          if (user.gpuCount !== -1) {
            if (deduped[name].gpuCount === -1) {
              deduped[name].gpuCount = user.gpuCount;
            } else {
              deduped[name].gpuCount += user.gpuCount;
            }
          }

          // Keep the oldest created_at
          if (
            user.created_at &&
            (!deduped[name].created_at ||
              user.created_at < deduped[name].created_at)
          ) {
            deduped[name].created_at = user.created_at;
          }
        }
      });
      filtered = Object.values(deduped);
    }

    if (sortConfig.key === 'default') {
      // Default sort: GPUs desc, then Clusters desc, then Jobs desc, then
      // Joined (most recent first), then Name asc.
      const cmpStr = (a, b) => {
        const sa = (a ?? '').toString().toLowerCase();
        const sb = (b ?? '').toString().toLowerCase();
        if (sa < sb) return -1;
        if (sa > sb) return 1;
        return 0;
      };
      const cmpNum = (a, b) => (a ?? 0) - (b ?? 0);
      return [...filtered].sort((a, b) => {
        const byGpu = cmpNum(b.gpuCount, a.gpuCount);
        if (byGpu !== 0) return byGpu;
        const byClusters = cmpNum(b.clusterCount, a.clusterCount);
        if (byClusters !== 0) return byClusters;
        const byJobs = cmpNum(b.jobCount, a.jobCount);
        if (byJobs !== 0) return byJobs;
        const byJoined = cmpNum(b.created_at, a.created_at);
        if (byJoined !== 0) return byJoined;
        return cmpStr(a.usernameDisplay, b.usernameDisplay);
      });
    }
    return sortData(filtered, sortConfig.key, sortConfig.direction);
  }, [usersWithCounts, sortConfig, filters, deduplicateUsers, combinedLookup]);

  const requestSort = (key) => {
    let direction = 'ascending';
    if (sortConfig.key === key && sortConfig.direction === 'ascending') {
      direction = 'descending';
    }
    setSortConfig({ key, direction });
  };

  const getSortDirection = (key) => {
    if (sortConfig.key === key) {
      return sortConfig.direction === 'ascending' ? ' ↑' : ' ↓';
    }
    return '';
  };

  // Columns contributed via useTableColumns() are rendered after the built-in
  // Jobs column and sorted among themselves by header.order. Brings the Users
  // table to parity with the clusters/jobs/volumes tables, which already render
  // these dynamically-registered columns.
  const extraColumns = useTableColumns('users', { deduplicateUsers });
  const roleCellPlugins = usePluginComponents('users.role.cell');
  const sortedExtraColumns = [...extraColumns].sort(
    (a, b) => (a.header?.order ?? 100) - (b.header?.order ?? 100)
  );

  const handleEditClick = async (userId, currentRole) => {
    await checkPermissionAndAct('cannot edit user role', () => {
      setEditingUserId(userId);
      setCurrentEditingRole(currentRole);
    });
  };

  const handleCancelEdit = () => {
    setEditingUserId(null);
    setCurrentEditingRole('');
  };

  // Sets a user's base role and reloads the table; throws on failure. Also
  // passed to plugins that render the Role cell (slot 'users.role.cell').
  const updateUserRole = async (userId, role) => {
    const response = await apiClient.post(`/users/update`, {
      user_id: userId,
      role,
    });
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || 'Failed to update role');
    }
    dashboardCache.invalidate(getUsers);
    // A role update can target the viewer's own account — drop the shared
    // role cache so subsequent lookups re-read it from the server.
    invalidateCurrentUserRole();
    await fetchDataAndProcess(true);
  };

  const handleSaveEdit = async (userId) => {
    if (!userId || !currentEditingRole) {
      console.error('User ID or role is missing.');
      setCreateError(new Error('User ID or role is missing.'));
      return;
    }
    if (await confirmRoleChange(userId, currentEditingRole)) {
      await saveRole(userId, currentEditingRole);
    } else {
      handleCancelEdit();
    }
  };

  // Service accounts above the new role keep it: let the admin review them.
  // Resolves true to go ahead, false if cancelled. Plugin role cells go
  // through this too.
  const confirmRoleChange = async (userId, role) => {
    const tokens = await getServiceAccountTokens().catch(() => []);
    const accounts = serviceAccountsAboveRole(tokens, [userId], role);
    if (accounts.length === 0) return true;
    return new Promise((resolve) =>
      setRoleChangeConfirm({ userId, role, accounts, resolve })
    );
  };

  const closeRoleChangeConfirm = (confirmed) => {
    roleChangeConfirm?.resolve(confirmed);
    setRoleChangeConfirm(null);
  };

  const saveRole = async (userId, role) => {
    setIsLoading(true); // Or use parent setLoading
    try {
      await updateUserRole(userId, role);
      handleCancelEdit(); // Exit edit mode
    } catch (error) {
      console.error('Failed to update user role:', error);
      handleCancelEdit();
      setCreateError(error);
    } finally {
      setIsLoading(false); // Or use parent setLoading
    }
  };

  // Users that are eligible to be selected for batch operations.
  // System users (e.g., dashboard, system API user) are excluded.
  const selectableUsers = useMemo(
    () => (filteredAndSortedUsers || []).filter((u) => u.userType !== 'system'),
    [filteredAndSortedUsers]
  );

  const allOnPageSelected =
    selectableUsers.length > 0 &&
    selectableUsers.every((u) => selectedUserIds.has(u.userId));
  const someOnPageSelected =
    !allOnPageSelected &&
    selectableUsers.some((u) => selectedUserIds.has(u.userId));

  const showBulkColumn =
    currentUserRole === 'admin' &&
    !deduplicateUsers &&
    !ingressBasicAuthEnabled;

  const toggleSelectAllOnPage = () => {
    const next = new Set(selectedUserIds);
    if (allOnPageSelected) {
      selectableUsers.forEach((u) => next.delete(u.userId));
    } else {
      selectableUsers.forEach((u) => next.add(u.userId));
    }
    setSelectedUserIds(next);
  };

  const toggleSelectOne = (userId) => {
    const next = new Set(selectedUserIds);
    if (next.has(userId)) {
      next.delete(userId);
    } else {
      next.add(userId);
    }
    setSelectedUserIds(next);
  };

  const clearSelection = () => setSelectedUserIds(new Set());

  // "Workspaces" dropdown on the floating bar.
  const [wsDropdownOpen, setWsDropdownOpen] = useState(false);
  const wsDropdownRef = useRef(null);

  // Esc clears the current selection (and dismisses the floating bar).
  useEffect(() => {
    if (selectedUserIds.size === 0) return undefined;
    const handler = (e) => {
      if (e.key === 'Escape') {
        // If the workspaces dropdown is open, Esc closes the dropdown
        // first; pressing Esc again clears the selection.
        if (wsDropdownOpen) {
          setWsDropdownOpen(false);
        } else {
          clearSelection();
        }
      }
    };
    window.addEventListener('keydown', handler);
    return () => window.removeEventListener('keydown', handler);
  }, [selectedUserIds.size, wsDropdownOpen]);

  // Close the workspaces dropdown on outside click.
  useEffect(() => {
    if (!wsDropdownOpen) return undefined;
    const handler = (e) => {
      if (wsDropdownRef.current && !wsDropdownRef.current.contains(e.target)) {
        setWsDropdownOpen(false);
      }
    };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, [wsDropdownOpen]);

  const handleBulkDialogClose = async (fullySucceeded) => {
    setBulkDialog(null);
    if (fullySucceeded) {
      clearSelection();
      dashboardCache.invalidate(getUsers);
      await fetchDataAndProcess(true);
    } else {
      // Refresh even on partial failure so the table reflects the rows that
      // did succeed; keep the selection so the admin can retry failures.
      dashboardCache.invalidate(getUsers);
      await fetchDataAndProcess(false);
    }
  };

  const openBulkDialog = async (kind) => {
    await checkPermissionAndAct(`cannot perform bulk ${kind} on users`, () =>
      setBulkDialog(kind)
    );
  };

  const selectedUserObjects = useMemo(
    () => (usersWithCounts || []).filter((u) => selectedUserIds.has(u.userId)),
    [usersWithCounts, selectedUserIds]
  );

  if (isLoading && usersWithCounts.length === 0 && !hasInitiallyLoaded) {
    return (
      <div className="flex justify-center items-center h-64">
        <CircularProgress />
      </div>
    );
  }

  if (!hasInitiallyLoaded) {
    return (
      <div className="flex justify-center items-center h-64">
        <CircularProgress />
        <span className="ml-2 text-content-tertiary">Loading users...</span>
      </div>
    );
  }

  // Check if we're still loading lookups for GPU/Infra filters
  const hasGpuOrInfraFilters = filters.some(
    (f) => f.property === 'GPU' || f.property === 'Infra'
  );
  if (hasGpuOrInfraFilters && !lookupsReady) {
    return (
      <div className="flex justify-center items-center h-64">
        <CircularProgress />
        <span className="ml-2 text-content-tertiary">
          Loading filtered data...
        </span>
      </div>
    );
  }

  if (
    !filteredAndSortedUsers ||
    filteredAndSortedUsers.length === 0 ||
    isForceEmpty()
  ) {
    return (
      <Card>
        <EmptyState
          icon={<UsersIcon size={20} strokeWidth={1.75} />}
          title={
            filters.length > 0
              ? 'No users match your filters'
              : 'No users found'
          }
          description={
            filters.length > 0
              ? 'Try adjusting your filters'
              : 'Add a user to grant them access'
          }
        />
      </Card>
    );
  }

  return (
    <>
      {filteredAndSortedUsers.length > 0 && (
        <div className="text-sm text-content-tertiary mb-2">
          {filteredAndSortedUsers.length}{' '}
          {filteredAndSortedUsers.length === 1 ? 'user' : 'users'}
        </div>
      )}
      {showBulkColumn && (
        // Floating bottom-center action bar. Always mounted (so the
        // slide animation works in both directions), but
        // pointer-events-none + translate-y-full + opacity-0 when no
        // selection so it occupies no visual space and can't be
        // interacted with. No layout shift on the table itself.
        <div
          className={`fixed bottom-6 left-1/2 -translate-x-1/2 z-30 transition-all duration-200 ease-out ${
            selectedUserIds.size > 0
              ? 'opacity-100 translate-y-0'
              : 'opacity-0 translate-y-[200%] pointer-events-none'
          }`}
          role="region"
          aria-label="Batch user actions"
          aria-hidden={selectedUserIds.size === 0}
        >
          <div className="flex items-center gap-3 px-4 py-2 bg-surface border border-line shadow-lg rounded-full">
            <div className="text-sm text-content whitespace-nowrap">
              <span className="font-medium text-brand">
                {selectedUserIds.size}
              </span>{' '}
              selected
            </div>
            <button
              type="button"
              onClick={clearSelection}
              className="text-sm text-brand hover:text-brand-bright underline whitespace-nowrap"
            >
              Clear
            </button>
            <div className="h-5 w-px bg-surface-strong" aria-hidden="true" />
            <button
              type="button"
              onClick={() => openBulkDialog('role')}
              disabled={roleLoading}
              className="bg-sky-solid hover:bg-sky-solid-hover text-white flex items-center rounded-md px-3 py-1 text-sm font-medium transition-colors duration-200 disabled:opacity-50 disabled:cursor-not-allowed whitespace-nowrap"
            >
              Role
            </button>
            <div className="relative" ref={wsDropdownRef}>
              <button
                type="button"
                onClick={() => setWsDropdownOpen((v) => !v)}
                disabled={roleLoading}
                aria-haspopup="menu"
                aria-expanded={wsDropdownOpen}
                className="bg-sky-solid hover:bg-sky-solid-hover text-white inline-flex items-center gap-1 rounded-md px-3 py-1 text-sm font-medium transition-colors duration-200 disabled:opacity-50 disabled:cursor-not-allowed whitespace-nowrap"
              >
                <span>Workspaces</span>
                <svg
                  className={`w-3.5 h-3.5 transition-transform ${
                    wsDropdownOpen ? 'rotate-180' : ''
                  }`}
                  fill="currentColor"
                  viewBox="0 0 20 20"
                  aria-hidden="true"
                >
                  <path
                    fillRule="evenodd"
                    d="M5.293 7.293a1 1 0 011.414 0L10 10.586l3.293-3.293a1 1 0 111.414 1.414l-4 4a1 1 0 01-1.414 0l-4-4a1 1 0 010-1.414z"
                    clipRule="evenodd"
                  />
                </svg>
              </button>
              {wsDropdownOpen && (
                <div
                  role="menu"
                  className="absolute bottom-full right-0 mb-2 bg-surface rounded-lg shadow-xl border border-line z-40 py-1.5 px-1"
                >
                  <button
                    type="button"
                    role="menuitem"
                    onClick={() => {
                      setWsDropdownOpen(false);
                      openBulkDialog('add');
                    }}
                    className="flex items-center gap-2.5 w-full text-left px-3 py-1.5 text-sm text-content hover:bg-surface-hover rounded transition-colors whitespace-nowrap"
                  >
                    <PlusIcon className="h-4 w-4 text-content-tertiary flex-shrink-0" />
                    <span>Add to workspaces</span>
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    onClick={() => {
                      setWsDropdownOpen(false);
                      openBulkDialog('remove');
                    }}
                    className="flex items-center gap-2.5 w-full text-left px-3 py-1.5 text-sm text-content hover:bg-surface-hover rounded transition-colors whitespace-nowrap"
                  >
                    <MinusIcon className="h-4 w-4 text-content-tertiary flex-shrink-0" />
                    <span>Remove from workspaces</span>
                  </button>
                </div>
              )}
            </div>
          </div>
        </div>
      )}
      <Card>
        <div className="overflow-x-auto rounded-lg">
          <Table className="min-w-full">
            <TableHeader>
              <TableRow>
                {showBulkColumn && (
                  <TableHead className="w-8 whitespace-nowrap">
                    {/* Header "select all" stays visible as a discoverable
                        cue that the table supports selection; row checkboxes
                        remain hover-only to reduce clutter. */}
                    <input
                      type="checkbox"
                      aria-label="Select all users on this page"
                      checked={allOnPageSelected}
                      ref={(el) => {
                        if (el) el.indeterminate = someOnPageSelected;
                      }}
                      onChange={toggleSelectAllOnPage}
                    />
                  </TableHead>
                )}
                <TableHead
                  onClick={() => requestSort('usernameDisplay')}
                  className="sortable whitespace-nowrap cursor-pointer hover:bg-surface-hover w-1/6"
                >
                  Name{getSortDirection('usernameDisplay')}
                </TableHead>
                {!deduplicateUsers && (
                  <TableHead
                    onClick={() => requestSort('fullEmailID')}
                    className="sortable whitespace-nowrap cursor-pointer hover:bg-surface-hover w-1/6"
                  >
                    User ID{getSortDirection('fullEmailID')}
                  </TableHead>
                )}
                {!deduplicateUsers && !ingressBasicAuthEnabled && (
                  <TableHead
                    onClick={() => requestSort('role')}
                    className="sortable whitespace-nowrap cursor-pointer hover:bg-surface-hover w-1/6"
                  >
                    Role{getSortDirection('role')}
                  </TableHead>
                )}
                {!deduplicateUsers &&
                  !ingressBasicAuthEnabled &&
                  !externalProxyAuthEnabled && (
                    <TableHead
                      onClick={() => requestSort('userType')}
                      className="sortable whitespace-nowrap cursor-pointer hover:bg-surface-hover w-1/6"
                    >
                      Type{getSortDirection('userType')}
                    </TableHead>
                  )}
                <TableHead
                  onClick={() => requestSort('created_at')}
                  className="sortable whitespace-nowrap cursor-pointer hover:bg-surface-hover w-1/6"
                >
                  Joined{getSortDirection('created_at')}
                </TableHead>
                <TableHead
                  onClick={() => requestSort('gpuCount')}
                  className="sortable whitespace-nowrap cursor-pointer hover:bg-surface-hover w-1/6"
                >
                  GPUs{getSortDirection('gpuCount')}
                </TableHead>
                <TableHead
                  onClick={() => requestSort('clusterCount')}
                  className="sortable whitespace-nowrap cursor-pointer hover:bg-surface-hover w-1/6"
                >
                  Clusters{getSortDirection('clusterCount')}
                </TableHead>
                <TableHead
                  onClick={() => requestSort('jobCount')}
                  className="sortable whitespace-nowrap cursor-pointer hover:bg-surface-hover w-1/6"
                >
                  Jobs{getSortDirection('jobCount')}
                </TableHead>
                {sortedExtraColumns.map((col) => {
                  const sortKey = col.header?.sortKey;
                  return (
                    <TableHead
                      key={col.id}
                      onClick={sortKey ? () => requestSort(sortKey) : undefined}
                      className={`whitespace-nowrap w-1/6${
                        sortKey
                          ? ' sortable cursor-pointer hover:bg-surface-hover'
                          : ''
                      }${col.header?.className ? ' ' + col.header.className : ''}`}
                    >
                      {col.header?.label}
                      {sortKey ? getSortDirection(sortKey) : ''}
                    </TableHead>
                  );
                })}
                {/* Show Actions column if basicAuthEnabled and not deduplicating */}
                {!deduplicateUsers &&
                  (basicAuthEnabled || currentUserRole === 'admin') && (
                    <TableHead className="whitespace-nowrap w-1/7">
                      Actions
                    </TableHead>
                  )}
              </TableRow>
            </TableHeader>
            <TableBody>
              {filteredAndSortedUsers.map((user) => {
                const isSystemUser = user.userType === 'system';
                const isBasicUser = user.userType === 'basic';
                const canResetPassword =
                  isBasicUser &&
                  (currentUserRole === 'admin' ||
                    user.userId === currentUserId);
                return (
                  <TableRow key={user.userId} className="group">
                    {showBulkColumn && (
                      <TableCell className="w-8 whitespace-nowrap">
                        {!isSystemUser && (
                          <div
                            className={`transition-opacity duration-150 ${
                              selectedUserIds.size > 0
                                ? 'opacity-100'
                                : 'opacity-0 group-hover:opacity-100 focus-within:opacity-100'
                            }`}
                          >
                            <input
                              type="checkbox"
                              aria-label={`Select user ${user.usernameDisplay || user.userId}`}
                              checked={selectedUserIds.has(user.userId)}
                              onChange={() => toggleSelectOne(user.userId)}
                            />
                          </div>
                        )}
                      </TableCell>
                    )}
                    <TableCell className="truncate" title={user.username}>
                      {user.usernameDisplay}
                    </TableCell>
                    {!deduplicateUsers && (
                      <TableCell className="truncate" title={user.fullEmailID}>
                        {user.fullEmailID}
                      </TableCell>
                    )}
                    {!deduplicateUsers && !ingressBasicAuthEnabled && (
                      <TableCell
                        className="truncate"
                        title={
                          roleCellPlugins.length === 0 ? user.role : undefined
                        }
                      >
                        {/* A plugin may render this cell instead, for example
                            to show and edit roles it adds on top of the base
                            role. It receives the default content as children. */}
                        <PluginWrapperSlot
                          name="users.role.cell"
                          context={{
                            user,
                            canEdit:
                              currentUserRole === 'admin' && !isSystemUser,
                            setBaseRole: async (role) => {
                              if (await confirmRoleChange(user.userId, role)) {
                                await updateUserRole(user.userId, role);
                              }
                            },
                          }}
                        >
                          <div className="flex items-center gap-2">
                            {editingUserId === user.userId ? (
                              <>
                                <select
                                  value={currentEditingRole}
                                  onChange={(e) =>
                                    setCurrentEditingRole(e.target.value)
                                  }
                                  aria-label="Select user role"
                                  className="block w-auto p-1 border border-line-strong rounded-md shadow-sm focus:outline-none focus:ring-brand focus:border-brand sm:text-sm"
                                >
                                  <option value="admin">Admin</option>
                                  <option value="user">User</option>
                                  <option value="viewer">Viewer</option>
                                </select>
                                <button
                                  onClick={() => handleSaveEdit(user.userId)}
                                  className="text-green-fg hover:text-green-fg-stronger p-1"
                                  title="Save"
                                >
                                  <CheckIcon className="h-4 w-4" />
                                </button>
                                <button
                                  onClick={handleCancelEdit}
                                  className="text-content-tertiary hover:text-content p-1"
                                  title="Cancel"
                                >
                                  <XIcon className="h-4 w-4" />
                                </button>
                              </>
                            ) : (
                              <>
                                <span className="capitalize">{user.role}</span>
                                {/* Only show edit role button if admin and not a system user */}
                                {currentUserRole === 'admin' && (
                                  <button
                                    onClick={
                                      !isSystemUser
                                        ? () =>
                                            handleEditClick(
                                              user.userId,
                                              user.role
                                            )
                                        : undefined
                                    }
                                    className={
                                      !isSystemUser
                                        ? 'text-blue-fg hover:text-blue-fg-strong p-1'
                                        : 'text-content-faintest cursor-not-allowed p-1'
                                    }
                                    title={
                                      !isSystemUser
                                        ? 'Edit role'
                                        : 'Cannot edit role for system users'
                                    }
                                    disabled={isSystemUser}
                                  >
                                    <PenIcon className="h-3 w-3" />
                                  </button>
                                )}
                              </>
                            )}
                          </div>
                        </PluginWrapperSlot>
                      </TableCell>
                    )}
                    {!deduplicateUsers &&
                      !ingressBasicAuthEnabled &&
                      !externalProxyAuthEnabled && (
                        <TableCell className="truncate" title={user.userType}>
                          <span className="capitalize">
                            {user.userType === 'sso' ? 'SSO' : user.userType}
                          </span>
                        </TableCell>
                      )}
                    <TableCell className="truncate">
                      {user.created_at ? (
                        <TimestampWithTooltip
                          date={new Date(user.created_at * 1000)}
                        />
                      ) : (
                        '-'
                      )}
                    </TableCell>
                    <TableCell>
                      {user.gpuCount === -1 ? (
                        <span className="px-2 py-0.5 bg-surface-muted text-content-secondary rounded text-xs font-medium">
                          <CircularProgress size={12} />
                        </span>
                      ) : (
                        <span
                          className={`px-2 py-0.5 rounded text-xs font-medium ${
                            user.gpuCount > 0
                              ? 'bg-purple-tint-strong text-purple-fg'
                              : 'bg-surface-muted text-content-secondary'
                          }`}
                          title={`Total GPUs: ${user.gpuCount}`}
                        >
                          {user.gpuCount}
                        </span>
                      )}
                    </TableCell>
                    <TableCell>
                      {user.clusterCount === -1 ? (
                        <span className="px-2 py-0.5 bg-surface-muted text-content-secondary rounded text-xs font-medium">
                          <CircularProgress size={12} />
                        </span>
                      ) : (
                        <Link
                          href={`/clusters?property=user&operator=%3A&value=${encodeURIComponent(user.username)}`}
                          className={`px-2 py-0.5 rounded text-xs font-medium transition-colors duration-200 cursor-pointer inline-block ${
                            user.clusterCount > 0
                              ? 'bg-blue-tint-strong text-blue-fg hover:bg-blue-line hover:text-blue-fg-strong'
                              : 'bg-surface-muted text-content-secondary hover:bg-surface-strong hover:text-content'
                          }`}
                          title={`View ${user.clusterCount} cluster${user.clusterCount !== 1 ? 's' : ''} for ${user.usernameDisplay}`}
                        >
                          {user.clusterCount}
                        </Link>
                      )}
                    </TableCell>
                    <TableCell>
                      {user.jobCount === -1 ? (
                        <span className="px-2 py-0.5 bg-surface-muted text-content-secondary rounded text-xs font-medium">
                          <CircularProgress size={12} />
                        </span>
                      ) : (
                        <Link
                          href={`/jobs?property=user&operator=%3A&value=${encodeURIComponent(user.username)}`}
                          className={`px-2 py-0.5 rounded text-xs font-medium transition-colors duration-200 cursor-pointer inline-block ${
                            user.jobCount > 0
                              ? 'bg-green-tint-strong text-green-fg hover:bg-green-line hover:text-green-fg-strong'
                              : 'bg-surface-muted text-content-secondary hover:bg-surface-strong hover:text-content'
                          }`}
                          title={`View ${user.jobCount} active job${user.jobCount !== 1 ? 's' : ''} for ${user.usernameDisplay}`}
                        >
                          {user.jobCount}
                        </Link>
                      )}
                    </TableCell>
                    {sortedExtraColumns.map((col) => (
                      <TableCell
                        key={col.id}
                        className={col.cell?.className || ''}
                      >
                        {col.cell?.render?.(user, { item: user })}
                      </TableCell>
                    ))}
                    {/* Actions cell logic - hide when deduplicating */}
                    {!deduplicateUsers &&
                      (basicAuthEnabled || currentUserRole === 'admin') && (
                        <TableCell className="relative">
                          <div className="flex items-center gap-2">
                            {/* Reset password icon: admin can reset any basic user, user can only reset self (basic auth only) */}
                            {basicAuthEnabled && (
                              <button
                                onClick={
                                  canResetPassword
                                    ? async () => {
                                        onResetPassword(user);
                                      }
                                    : undefined
                                }
                                className={
                                  canResetPassword
                                    ? 'text-blue-fg hover:text-blue-fg-strong p-1'
                                    : 'text-content-faintest cursor-not-allowed p-1'
                                }
                                title={
                                  !isBasicUser
                                    ? 'Password reset only available for basic auth users'
                                    : canResetPassword
                                      ? 'Reset Password'
                                      : 'You can only reset your own password'
                                }
                                disabled={!canResetPassword}
                              >
                                <KeyRoundIcon className="h-4 w-4" />
                              </button>
                            )}
                            {/* Delete button - only show for admin, disabled for system users */}
                            {currentUserRole === 'admin' && (
                              <button
                                onClick={
                                  !isSystemUser
                                    ? () => onDeleteUser(user)
                                    : undefined
                                }
                                className={
                                  !isSystemUser
                                    ? 'text-red-fg hover:text-red-fg-strong p-1'
                                    : 'text-content-faintest cursor-not-allowed p-1'
                                }
                                title={
                                  !isSystemUser
                                    ? 'Delete User'
                                    : 'Cannot delete system users'
                                }
                                disabled={isSystemUser}
                              >
                                <Trash2Icon className="h-4 w-4" />
                              </button>
                            )}
                          </div>
                        </TableCell>
                      )}
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </div>
      </Card>
      <Dialog
        open={roleChangeConfirm !== null}
        onOpenChange={(open) => {
          if (!open) closeRoleChangeConfirm(false);
        }}
      >
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>Change role</DialogTitle>
            <DialogDescription>
              Change this user&apos;s role to &quot;{roleChangeConfirm?.role}
              &quot;?
            </DialogDescription>
          </DialogHeader>
          {roleChangeConfirm?.accounts?.length > 0 && (
            <div className="flex flex-col gap-4 py-4">
              <ServiceAccountsAboveRoleNotice
                accounts={roleChangeConfirm.accounts}
                role={roleChangeConfirm.role || ''}
              />
            </div>
          )}
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => closeRoleChangeConfirm(false)}
            >
              Cancel
            </Button>
            <Button
              onClick={() => closeRoleChangeConfirm(true)}
              className="bg-sky-solid text-white hover:bg-sky-solid-hover"
            >
              Change role
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      {bulkDialog === 'role' && (
        <BatchRoleDialog
          open={bulkDialog === 'role'}
          onClose={handleBulkDialogClose}
          selectedUsers={selectedUserObjects}
        />
      )}
      {bulkDialog === 'add' && (
        <BatchAddToWorkspacesDialog
          open={bulkDialog === 'add'}
          onClose={handleBulkDialogClose}
          selectedUsers={selectedUserObjects}
        />
      )}
      {bulkDialog === 'remove' && (
        <BatchRemoveFromWorkspacesDialog
          open={bulkDialog === 'remove'}
          onClose={handleBulkDialogClose}
          selectedUsers={selectedUserObjects}
        />
      )}
    </>
  );
}

UsersTable.propTypes = {
  refreshInterval: PropTypes.number.isRequired,
  setLoading: PropTypes.func.isRequired,
  refreshDataRef: PropTypes.shape({
    current: PropTypes.func,
  }).isRequired,
  checkPermissionAndAct: PropTypes.func.isRequired,
  roleLoading: PropTypes.bool.isRequired,
  onResetPassword: PropTypes.func.isRequired,
  onDeleteUser: PropTypes.func.isRequired,
  basicAuthEnabled: PropTypes.bool,
  ingressBasicAuthEnabled: PropTypes.bool,
  externalProxyAuthEnabled: PropTypes.bool,
  currentUserRole: PropTypes.string,
  currentUserId: PropTypes.string,
  setLastFetchedTime: PropTypes.func,
  setCreateError: PropTypes.func.isRequired,
};

// Service Account Tokens Management Component
function ServiceAccountTokensView({
  checkPermissionAndAct,
  userRoleCache,
  setCreateSuccess,
  setCreateError,
  showCreateDialog,
  setShowCreateDialog,
  showRotateDialog,
  setShowRotateDialog,
  tokenToRotate,
  setTokenToRotate,
  rotating,
  setRotating,
  searchQuery,
  setSearchQuery,
}) {
  const [tokens, setTokens] = useState([]);
  const [loading, setLoading] = useState(true);
  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [tokenToDelete, setTokenToDelete] = useState(null);
  const [deleteError, setDeleteError] = useState(null);
  const [newToken, setNewToken] = useState({
    token_name: '',
    expires_in_days: 30,
    role: '',
  });
  const [rotateExpiration, setRotateExpiration] = useState('');
  const [creating, setCreating] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [copySuccess, setCopySuccess] = useState('');

  // Add new state for tokens displayed within dialogs
  const [createdTokenInDialog, setCreatedTokenInDialog] = useState(null);
  const [rotatedTokenInDialog, setRotatedTokenInDialog] = useState(null);

  // Role editing state
  // The service account open in the edit dialog, and its draft role.
  const [editingToken, setEditingToken] = useState(null);
  const [draftRole, setDraftRole] = useState('');
  const [savingAccess, setSavingAccess] = useState(false);
  const [accessError, setAccessError] = useState(null);
  // Sections plugins add to the edit dialog: {id: {dirty, valid}}, and their
  // save callbacks.
  const [accessSections, setAccessSections] = useState({});
  const accessSectionSaves = useRef({});

  // Enhanced tokens with cluster/job counts
  const [tokensWithCounts, setTokensWithCounts] = useState([]);

  // Server-side pagination state (used only when the pagination plugin
  // exposes window.__skyServiceAccountTokensPaginationFetch). Defer the
  // window check to a mount effect so that the statically-exported
  // initial render and the post-hydration render agree.
  const [serverPaginated, setServerPaginated] = useState(false);
  useEffect(() => {
    setServerPaginated(isServiceAccountTokensPaginationAvailable());
  }, []);
  const [page, setPage] = useState(1);
  const [limit, setLimit] = useState(20);
  const [total, setTotal] = useState(0);
  const [totalPages, setTotalPages] = useState(1);
  const [hasNext, setHasNext] = useState(false);
  const [hasPrev, setHasPrev] = useState(false);
  // Debounce search input to avoid hammering the server on every keystroke.
  const [debouncedSearch, setDebouncedSearch] = useState(searchQuery || '');
  useEffect(() => {
    if (!serverPaginated) return undefined;
    const t = setTimeout(() => setDebouncedSearch(searchQuery || ''), 250);
    return () => clearTimeout(t);
  }, [searchQuery, serverPaginated]);
  // Reset to first page whenever the active search changes.
  useEffect(() => {
    if (!serverPaginated) return;
    setPage(1);
  }, [debouncedSearch, serverPaginated]);

  // Start the Role field on the server's `rbac.default_role`, unless a role
  // was already picked.
  useEffect(() => {
    if (!showCreateDialog) return undefined;
    let cancelled = false;
    const fetchDefaultRole = async () => {
      try {
        const response = await apiClient.get('/users/default-role');
        if (!response.ok) {
          const errorData = await response.json();
          throw new Error(errorData.detail || 'Failed to get default role');
        }
        const data = await response.json();
        if (!cancelled) {
          // `rbac.default_role` may be admin, which a non-admin cannot
          // grant, so start them on user instead.
          const grantable = grantableServiceAccountRoles(userRoleCache?.role);
          const role = grantable.includes(data.role) ? data.role : 'user';
          setNewToken((prev) => (prev.role ? prev : { ...prev, role }));
        }
      } catch (error) {
        console.error('Failed to get default role:', error);
      }
    };
    fetchDefaultRole();
    return () => {
      cancelled = true;
    };
  }, [showCreateDialog, userRoleCache?.role]);

  // Viewers manage no tokens, so they get no action buttons at all.
  const showServiceAccountActions =
    Boolean(userRoleCache) && userRoleCache.role !== 'viewer';

  // Fetch tokens and related data
  const fetchTokensAndCounts = useCallback(
    async (forceRefresh = false) => {
      try {
        setLoading(true);

        if (serverPaginated) {
          // Server-paginated path: skip client-side cluster/job count
          // fan-out. Counts are deliberately omitted here because
          // computing them requires loading all clusters + jobs across
          // all SAs, which is the bottleneck this pagination flow
          // exists to avoid. Counts will be surfaced per-row via
          // dedicated drill-ins later.
          if (forceRefresh) {
            dashboardCache.invalidateFunction(getServiceAccountTokensPaginated);
          }
          const resp = await dashboardCache.get(
            getServiceAccountTokensPaginated,
            [
              {
                page,
                limit,
                search: debouncedSearch,
                sortBy: 'created_at',
                sortOrder: 'desc',
              },
            ]
          );
          const items = resp.items || [];
          setTokens(items);
          setTotal(resp.total ?? items.length);
          setTotalPages(resp.total_pages ?? resp.totalPages ?? 1);
          setHasNext(resp.has_next ?? resp.hasNext ?? false);
          setHasPrev(resp.has_prev ?? resp.hasPrev ?? false);
          const enhanced = items.map((token) => ({
            ...token,
            clusterCount: undefined,
            jobCount: undefined,
            gpuCount: undefined,
            primaryRole:
              token.service_account_roles &&
              token.service_account_roles.length > 0
                ? token.service_account_roles[0]
                : 'user',
          }));
          setTokensWithCounts(enhanced);
          return;
        }

        // Invalidate cache if force refresh requested (after mutations)
        if (forceRefresh) {
          dashboardCache.invalidate(getServiceAccountTokens);
        }

        // Step 1: Fetch service account tokens (using cache)
        const tokensData = await dashboardCache.get(getServiceAccountTokens);
        setTokens(tokensData || []);

        // Step 2: Fetch clusters and jobs data in parallel
        const { clustersData, jobsResponse } = await fetchClustersAndJobs();
        const jobsData = jobsResponse?.jobs || [];

        // Step 3: Calculate counts for each service account
        const enhancedTokens = (tokensData || []).map((token) => {
          const serviceAccountId = token.service_account_user_id;
          let clusterCount = 0;
          let clusterGPUCount = 0;
          let jobCount = 0;
          let jobGPUCount = 0;

          // Count clusters and sum GPUs in one pass (exclude STOPPED and TERMINATED clusters from GPU count)
          for (const cluster of clustersData) {
            if (cluster.user_hash === serviceAccountId) {
              clusterCount++;
              // Only count GPUs from active clusters (exclude STOPPED and TERMINATED)
              if (
                cluster.status !== 'STOPPED' &&
                cluster.status !== 'TERMINATED'
              ) {
                clusterGPUCount += getGPUCount(
                  cluster.gpus,
                  `Cluster ${cluster.cluster}`
                );
              }
            }
          }

          // Count active jobs and sum GPUs in one pass
          for (const job of jobsData) {
            if (
              job.user_hash === serviceAccountId &&
              ACTIVE_JOB_STATUSES.has(job.status)
            ) {
              jobCount++;
              jobGPUCount += getJobGpuCount(job);
            }
          }

          return {
            ...token,
            clusterCount,
            jobCount,
            gpuCount: clusterGPUCount + jobGPUCount,
            // Extract primary role
            primaryRole:
              token.service_account_roles &&
              token.service_account_roles.length > 0
                ? token.service_account_roles[0]
                : 'user',
          };
        });

        setTokensWithCounts(enhancedTokens);
      } catch (error) {
        console.error('Error fetching tokens and counts:', error);
        setTokens([]);
        setTokensWithCounts([]);
      } finally {
        setLoading(false);
      }
    },
    [page, limit, debouncedSearch, serverPaginated]
  );

  useEffect(() => {
    fetchTokensAndCounts();
  }, [fetchTokensAndCounts]);

  // Edit dialog: the role, plus whatever sections plugins add.
  const openAccessDialog = async (token) => {
    await checkPermissionAndAct(
      'cannot edit service account role',
      () => {
        setEditingToken(token);
        setDraftRole(token.primaryRole);
        setAccessError(null);
      },
      (roleData) => canManageServiceAccountToken(roleData, token)
    );
  };

  const closeAccessDialog = () => {
    setEditingToken(null);
    setDraftRole('');
    setAccessError(null);
  };

  // Passed to plugin sections: each registers whether it has changes, whether
  // they are valid, and how to save them. Returns the unregister function.
  const registerAccessSection = useCallback((id, section) => {
    accessSectionSaves.current[id] = section.save;
    setAccessSections((prev) => {
      const current = prev[id];
      if (
        current &&
        current.dirty === section.dirty &&
        current.valid === section.valid
      ) {
        return prev;
      }
      return { ...prev, [id]: { dirty: section.dirty, valid: section.valid } };
    });
    return () => {
      delete accessSectionSaves.current[id];
      setAccessSections((prev) => {
        const next = { ...prev };
        delete next[id];
        return next;
      });
    };
  }, []);

  const roleChanged =
    Boolean(editingToken) && draftRole !== editingToken.primaryRole;
  const sectionsDirty = Object.values(accessSections).some((s) => s.dirty);
  const sectionsValid = Object.values(accessSections).every((s) => s.valid);

  const handleSaveAccess = async () => {
    if (!editingToken) return;
    setSavingAccess(true);
    setAccessError(null);
    let roleSaved = false;
    try {
      if (roleChanged) {
        const response = await apiClient.post(
          '/users/service-account-tokens/update-role',
          {
            token_id: editingToken.token_id,
            role: draftRole,
          }
        );
        if (!response.ok) {
          const errorData = await response.json();
          throw new Error(errorData.detail || 'Failed to update role');
        }
        roleSaved = true;
        // If a section fails below, Save retries only the sections.
        setEditingToken(
          (token) => token && { ...token, primaryRole: draftRole }
        );
      }
      for (const [id, section] of Object.entries(accessSections)) {
        if (section.dirty) await accessSectionSaves.current[id]?.();
      }
      setCreateSuccess('Service account updated successfully!');
      await fetchTokensAndCounts(true); // Refresh data (force refresh after mutation)
      closeAccessDialog();
    } catch (error) {
      console.error('Failed to update service account:', error);
      const message = error.message || String(error);
      setAccessError(roleSaved ? `The role is saved. ${message}` : message);
      if (roleSaved) await fetchTokensAndCounts(true);
    } finally {
      setSavingAccess(false);
    }
  };

  // The roles the editor may pick from, keeping the current one even when the
  // editor could not grant it.
  const editableRoles = editingToken
    ? ['admin', 'user', 'viewer'].filter(
        (role) =>
          grantableServiceAccountRoles(userRoleCache?.role).includes(role) ||
          role === editingToken.primaryRole
      )
    : [];

  // Copy to clipboard
  const copyToClipboard = async (text) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopySuccess('Copied!');
      setTimeout(() => setCopySuccess(''), 2000);
    } catch (err) {
      console.error('Failed to copy:', err);
    }
  };

  // Handle create token
  const handleCreateToken = async () => {
    if (!newToken.token_name.trim()) {
      setCreateError(new Error('Token name is required'));
      return;
    }

    setCreating(true);
    try {
      const payload = {
        token_name: newToken.token_name.trim(),
        expires_in_days:
          newToken.expires_in_days === '' ? null : newToken.expires_in_days,
        role: newToken.role,
      };

      const response = await apiClient.post(
        '/users/service-account-tokens',
        payload
      );

      if (response.ok) {
        const data = await response.json();
        setCreatedTokenInDialog(data.token);
        setNewToken({ token_name: '', expires_in_days: 30, role: '' });
        await fetchTokensAndCounts(true); // Force refresh after creation
      } else {
        const errorData = await response.json();
        throw new Error(errorData.detail || 'Failed to create token');
      }
    } catch (error) {
      setCreateError(error);
    } finally {
      setCreating(false);
    }
  };

  // Handle delete token
  const handleDeleteToken = async () => {
    if (!tokenToDelete) return;

    setDeleting(true);
    setDeleteError(null);
    try {
      const response = await apiClient.post(
        '/users/service-account-tokens/delete',
        {
          token_id: tokenToDelete.token_id,
        }
      );

      if (response.ok) {
        setCreateSuccess(
          `Service account "${tokenToDelete.token_name}" deleted successfully!`
        );
        setShowDeleteDialog(false);
        setTokenToDelete(null);
        setDeleteError(null);
        await fetchTokensAndCounts(true); // Force refresh after deletion
      } else {
        const errorData = await response.json();
        throw new Error(errorData.detail || 'Failed to delete service account');
      }
    } catch (error) {
      // Show error at top level for better visibility
      setShowDeleteDialog(false);
      setTokenToDelete(null);
      setDeleteError(null);
      setCreateError(error);
    } finally {
      setDeleting(false);
    }
  };

  // Handle rotate token
  const handleRotateToken = async () => {
    if (!tokenToRotate) return;

    setRotating(true);
    try {
      const payload = {
        token_id: tokenToRotate.token_id,
        expires_in_days:
          rotateExpiration === '' ? null : parseInt(rotateExpiration),
      };

      const response = await apiClient.post(
        '/users/service-account-tokens/rotate',
        payload
      );

      if (response.ok) {
        const data = await response.json();
        setRotatedTokenInDialog(data.token);
        await fetchTokensAndCounts(true); // Force refresh after rotation
      } else {
        const errorData = await response.json();
        throw new Error(errorData.detail || 'Failed to rotate token');
      }
    } catch (error) {
      setCreateError(error);
    } finally {
      setRotating(false);
    }
  };

  // Filter tokens based on search query.
  // Server-paginated mode pushes search to the backend, so the client list
  // is already filtered — do not double-filter, which would hide rows that
  // matched on backend-only fields (e.g. service_account_user_id).
  const filteredTokens = serverPaginated
    ? tokensWithCounts
    : tokensWithCounts.filter((token) => {
        if (!searchQuery?.trim()) return true;

        const query = searchQuery.toLowerCase();
        return (
          token.token_name?.toLowerCase().includes(query) ||
          token.creator_name?.toLowerCase().includes(query) ||
          token.service_account_name?.toLowerCase().includes(query) ||
          token.primaryRole?.toLowerCase().includes(query)
        );
      });

  if (loading && tokensWithCounts.length === 0) {
    return (
      <div className="flex items-center justify-center py-8">
        <CircularProgress size={32} />
        <span className="ml-3">Loading tokens...</span>
      </div>
    );
  }

  return (
    <>
      {/* Tokens Table */}
      {filteredTokens.length === 0 || isForceEmpty() ? (
        <Card>
          <EmptyState
            icon={<KeyRoundIcon size={20} strokeWidth={1.75} />}
            title={
              searchQuery?.trim()
                ? 'No tokens match your search'
                : 'No service accounts'
            }
            description={
              searchQuery?.trim()
                ? 'Try a different search term'
                : 'No service accounts have been created yet'
            }
          />
        </Card>
      ) : (
        <>
          <div className="text-sm text-content-tertiary mb-2">
            {filteredTokens.length}{' '}
            {filteredTokens.length === 1
              ? 'service account'
              : 'service accounts'}
          </div>
          <Card>
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Name</TableHead>
                  <TableHead>Created by</TableHead>
                  <TableHead>Role</TableHead>
                  <TableHead>Clusters</TableHead>
                  <TableHead>Jobs</TableHead>
                  <TableHead>GPUs</TableHead>
                  <TableHead>Created</TableHead>
                  <TableHead>Last used</TableHead>
                  <TableHead>Expires</TableHead>
                  <TableHead>Actions</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {filteredTokens.map((token) => (
                  <TableRow key={token.token_id}>
                    <TableCell className="truncate" title={token.token_name}>
                      {token.token_name}
                    </TableCell>
                    <TableCell className="truncate">
                      <div className="flex items-center">
                        <span>{token.creator_name || 'Unknown'}</span>
                        {token.creator_user_hash !== userRoleCache?.id && (
                          <span className="ml-2 px-1.5 py-0.5 text-xs bg-surface-muted text-content-secondary rounded">
                            Other
                          </span>
                        )}
                      </div>
                    </TableCell>
                    <TableCell className="truncate">
                      <div className="flex items-center gap-2">
                        <span className="capitalize">{token.primaryRole}</span>
                        {canManageServiceAccountToken(userRoleCache, token) ? (
                          <button
                            onClick={() => openAccessDialog(token)}
                            className="text-blue-fg hover:text-blue-fg-strong p-1"
                            title="Edit service account"
                          >
                            <PenIcon className="h-3 w-3" />
                          </button>
                        ) : (
                          showServiceAccountActions && (
                            <button
                              disabled
                              className="text-content-faintest cursor-not-allowed p-1"
                              title={SERVICE_ACCOUNT_ABOVE_YOU}
                            >
                              <PenIcon className="h-3 w-3" />
                            </button>
                          )
                        )}
                      </div>
                      <PluginSlot
                        name="users.service-accounts.role.detail"
                        context={{ serviceAccount: token }}
                      />
                    </TableCell>
                    <TableCell>
                      {token.clusterCount === undefined ? (
                        <span
                          className="px-2 py-0.5 rounded text-xs font-medium bg-surface-muted text-content-faint"
                          title="Counts hidden in server-paginated view"
                        >
                          —
                        </span>
                      ) : (
                        <Link
                          href={`/clusters?property=user&operator=%3A&value=${encodeURIComponent(token.service_account_name)}`}
                          className={`px-2 py-0.5 rounded text-xs font-medium transition-colors duration-200 cursor-pointer inline-block ${
                            token.clusterCount > 0
                              ? 'bg-blue-tint-strong text-blue-fg hover:bg-blue-line hover:text-blue-fg-strong'
                              : 'bg-surface-muted text-content-secondary hover:bg-surface-strong hover:text-content'
                          }`}
                          title={`View ${token.clusterCount} cluster${token.clusterCount !== 1 ? 's' : ''} for ${token.token_name}`}
                        >
                          {token.clusterCount}
                        </Link>
                      )}
                    </TableCell>
                    <TableCell>
                      {token.jobCount === undefined ? (
                        <span
                          className="px-2 py-0.5 rounded text-xs font-medium bg-surface-muted text-content-faint"
                          title="Counts hidden in server-paginated view"
                        >
                          —
                        </span>
                      ) : (
                        <Link
                          href={`/jobs?property=user&operator=%3A&value=${encodeURIComponent(token.service_account_name)}`}
                          className={`px-2 py-0.5 rounded text-xs font-medium transition-colors duration-200 cursor-pointer inline-block ${
                            token.jobCount > 0
                              ? 'bg-green-tint-strong text-green-fg hover:bg-green-line hover:text-green-fg-strong'
                              : 'bg-surface-muted text-content-secondary hover:bg-surface-strong hover:text-content'
                          }`}
                          title={`View ${token.jobCount} active job${token.jobCount !== 1 ? 's' : ''} for ${token.token_name}`}
                        >
                          {token.jobCount}
                        </Link>
                      )}
                    </TableCell>
                    <TableCell>
                      {token.gpuCount === undefined ? (
                        <span
                          className="px-2 py-0.5 rounded text-xs font-medium bg-surface-muted text-content-faint"
                          title="Counts hidden in server-paginated view"
                        >
                          —
                        </span>
                      ) : (
                        <span
                          className={`px-2 py-0.5 rounded text-xs font-medium ${
                            token.gpuCount > 0
                              ? 'bg-purple-tint-strong text-purple-fg'
                              : 'bg-surface-muted text-content-secondary'
                          }`}
                          title={`Total GPUs: ${token.gpuCount}`}
                        >
                          {token.gpuCount}
                        </span>
                      )}
                    </TableCell>
                    <TableCell className="truncate">
                      {token.created_at ? (
                        <TimestampWithTooltip
                          date={new Date(token.created_at * 1000)}
                        />
                      ) : (
                        'Never'
                      )}
                    </TableCell>
                    <TableCell className="truncate">
                      {token.last_used_at ? (
                        <TimestampWithTooltip
                          date={new Date(token.last_used_at * 1000)}
                        />
                      ) : (
                        'Never'
                      )}
                    </TableCell>
                    <TableCell className="truncate">
                      {!token.expires_at ? (
                        'Never'
                      ) : new Date(token.expires_at * 1000) < new Date() ? (
                        <span className="text-red-fg">Expired</span>
                      ) : (
                        <TimestampWithTooltip
                          date={new Date(token.expires_at * 1000)}
                        />
                      )}
                    </TableCell>
                    <TableCell>
                      <div className="flex items-center space-x-2">
                        {/* Greyed out when the account outranks a non-admin creator */}
                        {canManageServiceAccountToken(userRoleCache, token) ? (
                          <CustomTooltip
                            content={`Rotate token`}
                            className="capitalize text-sm text-muted-foreground"
                          >
                            <button
                              onClick={() => {
                                checkPermissionAndAct(
                                  'cannot rotate this service account token',
                                  () => {
                                    setTokenToRotate(token);
                                    setShowRotateDialog(true);
                                  },
                                  (roleData) =>
                                    canManageServiceAccountToken(
                                      roleData,
                                      token
                                    )
                                );
                              }}
                              className="text-brand hover:text-brand-bright font-medium inline-flex items-center"
                            >
                              <RotateCwIcon className="h-4 w-4" />
                            </button>
                          </CustomTooltip>
                        ) : (
                          showServiceAccountActions && (
                            <button
                              disabled
                              className="text-content-faintest cursor-not-allowed inline-flex items-center"
                              title={SERVICE_ACCOUNT_ABOVE_YOU}
                            >
                              <RotateCwIcon className="h-4 w-4" />
                            </button>
                          )
                        )}
                        {canManageServiceAccountToken(userRoleCache, token) ? (
                          <Tooltip
                            content={`Delete ${token.token_name}`}
                            className="capitalize text-sm text-muted-foreground"
                          >
                            <button
                              onClick={() => {
                                checkPermissionAndAct(
                                  'cannot delete this service account token',
                                  () => {
                                    setTokenToDelete(token);
                                    setShowDeleteDialog(true);
                                  },
                                  (roleData) =>
                                    canManageServiceAccountToken(
                                      roleData,
                                      token
                                    )
                                );
                              }}
                              className="text-red-fg hover:text-red-fg-stronger font-medium inline-flex items-center"
                            >
                              <Trash2Icon className="h-4 w-4" />
                            </button>
                          </Tooltip>
                        ) : (
                          showServiceAccountActions && (
                            <button
                              disabled
                              className="text-content-faintest cursor-not-allowed inline-flex items-center"
                              title={SERVICE_ACCOUNT_ABOVE_YOU}
                            >
                              <Trash2Icon className="h-4 w-4" />
                            </button>
                          )
                        )}
                      </div>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </Card>
          {serverPaginated && (
            <div className="flex items-center justify-between mt-3 text-sm text-content-secondary">
              <div>
                Showing {(page - 1) * limit + 1}-{Math.min(page * limit, total)}{' '}
                of {total}
              </div>
              <div className="flex items-center gap-2">
                <select
                  value={limit}
                  onChange={(e) => {
                    setLimit(Number(e.target.value));
                    setPage(1);
                  }}
                  className="h-7 px-2 border border-line-strong rounded text-sm"
                  disabled={loading}
                >
                  {[10, 20, 50, 100, 200].map((opt) => (
                    <option key={opt} value={opt}>
                      {opt} / page
                    </option>
                  ))}
                </select>
                <button
                  onClick={() => setPage((p) => Math.max(1, p - 1))}
                  disabled={!hasPrev || loading}
                  className="h-7 px-3 border border-line-strong rounded text-sm disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  Previous
                </button>
                <span>
                  Page {page} of {totalPages}
                </span>
                <button
                  onClick={() => setPage((p) => p + 1)}
                  disabled={!hasNext || loading}
                  className="h-7 px-3 border border-line-strong rounded text-sm disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  Next
                </button>
              </div>
            </div>
          )}
        </>
      )}

      {/* Create Service Account Dialog */}
      <Dialog
        open={showCreateDialog}
        onOpenChange={(open) => {
          setShowCreateDialog(open);
          if (!open) {
            setCreatedTokenInDialog(null);
            setCreateError(null);
          }
        }}
      >
        <DialogContent className="sm:max-w-2xl">
          <DialogHeader>
            <DialogTitle>Create Service Account</DialogTitle>
            <DialogDescription>
              Create a new service account with an API token for programmatic
              access to SkyPilot.
            </DialogDescription>
          </DialogHeader>
          <div className="flex flex-col gap-4 py-4">
            {createdTokenInDialog ? (
              /* Token Created Successfully - Show Token */
              <>
                <div className="p-4 bg-green-tint border border-green-line rounded-lg">
                  <div className="flex items-center mb-3">
                    <h4 className="text-sm font-medium text-green-fg-strongest">
                      ⚠️ Service account created successfully - save this token
                      now!
                    </h4>
                    <CustomTooltip
                      content={copySuccess ? 'Copied!' : 'Copy token'}
                      className="text-muted-foreground"
                    >
                      <button
                        onClick={() => copyToClipboard(createdTokenInDialog)}
                        className="flex items-center text-green-fg hover:text-green-fg-stronger transition-colors duration-200 p-1 ml-2"
                      >
                        {copySuccess ? (
                          <CheckIcon className="w-4 h-4" />
                        ) : (
                          <CopyIcon className="w-4 h-4" />
                        )}
                      </button>
                    </CustomTooltip>
                  </div>
                  <p className="text-sm text-green-fg-strong mb-3">
                    This service account token will not be shown again. Please
                    copy and store it securely.
                  </p>
                  <div className="bg-surface border border-green-line-strong rounded-md p-3">
                    <code className="text-sm text-content-heavy font-mono break-all block">
                      {createdTokenInDialog}
                    </code>
                  </div>
                </div>
              </>
            ) : (
              /* Token Creation Form */
              <>
                <div className="grid gap-2">
                  <label className="text-sm font-medium text-content">
                    Service Account Name
                  </label>
                  <input
                    className="border rounded px-3 py-2 w-full"
                    placeholder="e.g., ci-pipeline, monitoring-system"
                    value={newToken.token_name}
                    onChange={(e) =>
                      setNewToken({ ...newToken, token_name: e.target.value })
                    }
                  />
                </div>
                <div className="grid gap-2">
                  <label
                    htmlFor="create-sa-role-select"
                    className="text-sm font-medium text-content"
                  >
                    Role
                  </label>
                  <Select
                    value={newToken.role}
                    onValueChange={(role) => setNewToken({ ...newToken, role })}
                  >
                    <SelectTrigger
                      id="create-sa-role-select"
                      className="w-full focus:ring-0 focus:ring-offset-0"
                    >
                      <SelectValue placeholder="Select role" />
                    </SelectTrigger>
                    <SelectContent>
                      {grantableServiceAccountRoles(userRoleCache?.role).map(
                        (role) => (
                          <SelectItem key={role} value={role}>
                            {SERVICE_ACCOUNT_ROLE_LABELS[role]}
                          </SelectItem>
                        )
                      )}
                    </SelectContent>
                  </Select>
                </div>
                <div className="grid gap-2">
                  <label className="text-sm font-medium text-content">
                    Expiration (days)
                  </label>
                  <input
                    type="number"
                    className="border rounded px-3 py-2 w-full"
                    placeholder="e.g., 30"
                    min="0"
                    max="365"
                    value={newToken.expires_in_days ?? ''}
                    onChange={(e) =>
                      setNewToken({
                        ...newToken,
                        expires_in_days: e.target.value
                          ? parseInt(e.target.value)
                          : null,
                      })
                    }
                  />
                  <p className="text-xs text-content-tertiary">
                    Leave empty or enter 0 to never expire. Maximum 365 days.
                  </p>
                </div>
              </>
            )}
          </div>
          <DialogFooter>
            {createdTokenInDialog ? (
              <button
                className="inline-flex items-center justify-center rounded-md text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 bg-sky-solid text-white hover:bg-sky-solid-hover h-10 px-4 py-2"
                onClick={() => {
                  setShowCreateDialog(false);
                  setCreatedTokenInDialog(null);
                }}
              >
                Close
              </button>
            ) : (
              <>
                <button
                  className="inline-flex items-center justify-center rounded-md text-sm font-medium ring-offset-background transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 border border-input bg-background hover:bg-accent hover:text-accent-foreground h-10 px-4 py-2"
                  onClick={() => {
                    setShowCreateDialog(false);
                    setCreatedTokenInDialog(null);
                  }}
                  disabled={creating}
                >
                  Cancel
                </button>
                <button
                  className="inline-flex items-center justify-center rounded-md text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 bg-sky-solid text-white hover:bg-sky-solid-hover h-10 px-4 py-2"
                  onClick={handleCreateToken}
                  disabled={
                    creating || !newToken.token_name.trim() || !newToken.role
                  }
                >
                  {creating ? 'Creating...' : 'Create Token'}
                </button>
              </>
            )}
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Edit Service Account Dialog */}
      <Dialog
        open={Boolean(editingToken)}
        onOpenChange={(open) => {
          if (!open) closeAccessDialog();
        }}
      >
        <DialogContent
          className="sm:max-w-lg"
          onEscapeKeyDown={(e) => {
            // A picker in a plugin section closes its own menu on Escape.
            if (
              e.target instanceof Element &&
              e.target.closest('[role="combobox"][aria-expanded="true"]')
            ) {
              e.preventDefault();
            }
          }}
        >
          <DialogHeader>
            <DialogTitle>{editingToken?.token_name}</DialogTitle>
          </DialogHeader>
          <div className="flex flex-col gap-4 py-2">
            <div className="grid gap-2">
              <label
                htmlFor={
                  tokenActsAsCreator(editingToken)
                    ? undefined
                    : 'edit-sa-role-select'
                }
                className="text-sm font-medium text-content"
              >
                Role
              </label>
              {tokenActsAsCreator(editingToken) ? (
                <p className="text-sm text-content-secondary">
                  <span className="capitalize">{editingToken.primaryRole}</span>
                  . This token acts as {editingToken.creator_name}. Change their
                  role on the Users tab.
                </p>
              ) : (
                <Select value={draftRole} onValueChange={setDraftRole}>
                  <SelectTrigger
                    id="edit-sa-role-select"
                    className="w-full focus:ring-0 focus:ring-offset-0"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {editableRoles.map((role) => (
                      <SelectItem key={role} value={role}>
                        {SERVICE_ACCOUNT_ROLE_LABELS[role]}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              )}
            </div>
            {editingToken && (
              <PluginSlot
                name="users.service-accounts.access"
                context={{
                  serviceAccount: editingToken,
                  role: draftRole,
                  registerSection: registerAccessSection,
                }}
              />
            )}
            {accessError && (
              <p className="text-sm text-red-fg">{accessError}</p>
            )}
          </div>
          <DialogFooter>
            <button
              className="inline-flex items-center justify-center rounded-md text-sm font-medium ring-offset-background transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 border border-input bg-background hover:bg-accent hover:text-accent-foreground h-10 px-4 py-2"
              onClick={closeAccessDialog}
              disabled={savingAccess}
            >
              Cancel
            </button>
            <button
              className="inline-flex items-center justify-center rounded-md text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 bg-sky-solid text-white hover:bg-sky-solid-hover h-10 px-4 py-2"
              onClick={handleSaveAccess}
              disabled={
                savingAccess ||
                !(roleChanged || sectionsDirty) ||
                !sectionsValid
              }
            >
              {savingAccess ? 'Saving...' : 'Save'}
            </button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Delete Token Dialog */}
      <Dialog
        open={showDeleteDialog}
        onOpenChange={(open) => {
          setShowDeleteDialog(open);
          if (!open) {
            setTokenToDelete(null);
            setCreateError(null);
          }
        }}
      >
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>Delete Service Account Token</DialogTitle>
            <DialogDescription>
              Are you sure you want to delete the service account &quot;
              {tokenToDelete?.token_name}&quot;
              {tokenToDelete?.creator_user_hash !== userRoleCache?.id &&
              userRoleCache?.role === 'admin'
                ? ` owned by ${tokenToDelete?.creator_name}`
                : ''}
              ? This action cannot be undone and will immediately revoke access
              for any systems using this token.
            </DialogDescription>
          </DialogHeader>

          <DialogFooter>
            <button
              className="inline-flex items-center justify-center rounded-md text-sm font-medium ring-offset-background transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 border border-input bg-background hover:bg-accent hover:text-accent-foreground h-10 px-4 py-2"
              onClick={() => {
                setShowDeleteDialog(false);
                setTokenToDelete(null);
              }}
              disabled={deleting}
            >
              Cancel
            </button>
            <button
              className="inline-flex items-center justify-center rounded-md text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 bg-red-solid text-white hover:bg-red-solid-hover h-10 px-4 py-2"
              onClick={handleDeleteToken}
              disabled={deleting}
            >
              {deleting ? 'Deleting...' : 'Delete Token'}
            </button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Rotate Token Dialog */}
      <Dialog
        open={showRotateDialog}
        onOpenChange={(open) => {
          setShowRotateDialog(open);
          if (!open) {
            setTokenToRotate(null);
            setRotateExpiration('');
            setRotatedTokenInDialog(null);
            setCreateError(null);
          }
        }}
      >
        <DialogContent className="sm:max-w-2xl">
          <DialogHeader>
            <DialogTitle>Rotate Service Account Token</DialogTitle>
            <DialogDescription>
              Rotate the service account token &quot;{tokenToRotate?.token_name}
              &quot;
              {tokenToRotate?.creator_user_hash !== userRoleCache?.id &&
              userRoleCache?.role === 'admin'
                ? ` owned by ${tokenToRotate?.creator_name}`
                : ''}
              . This will generate a new token value and invalidate the current
              one.
            </DialogDescription>
          </DialogHeader>
          <div className="flex flex-col gap-4 py-4">
            {rotatedTokenInDialog ? (
              /* Token Rotated Successfully - Show Token */
              <>
                <div className="p-4 bg-green-tint border border-green-line rounded-lg">
                  <div className="flex items-center mb-3">
                    <h4 className="text-sm font-medium text-green-fg-strongest">
                      🔄 Service account token rotated successfully - save this
                      new token now!
                    </h4>
                    <CustomTooltip
                      content={copySuccess ? 'Copied!' : 'Copy token'}
                      className="text-muted-foreground"
                    >
                      <button
                        onClick={() => copyToClipboard(rotatedTokenInDialog)}
                        className="flex items-center text-green-fg hover:text-green-fg-stronger transition-colors duration-200 p-1 ml-2"
                      >
                        {copySuccess ? (
                          <CheckIcon className="w-4 h-4" />
                        ) : (
                          <CopyIcon className="w-4 h-4" />
                        )}
                      </button>
                    </CustomTooltip>
                  </div>
                  <p className="text-sm text-green-fg-strong mb-3">
                    This new token replaces the old one. Please copy and store
                    it securely. The old token is now invalid.
                  </p>
                  <div className="bg-surface border border-green-line-strong rounded-md p-3">
                    <code className="text-sm text-content-heavy font-mono break-all block">
                      {rotatedTokenInDialog}
                    </code>
                  </div>
                </div>
              </>
            ) : (
              /* Token Rotation Form */
              <>
                <div className="grid gap-2">
                  <label className="text-sm font-medium text-content">
                    New Expiration (days)
                  </label>
                  <input
                    type="number"
                    className="border rounded px-3 py-2 w-full"
                    placeholder="Leave empty to preserve current expiration"
                    min="0"
                    max="365"
                    value={rotateExpiration}
                    onChange={(e) => setRotateExpiration(e.target.value)}
                  />
                  <p className="text-xs text-content-tertiary">
                    Leave empty to preserve current expiration. Enter number of
                    days for new expiration, or enter 0 to set to never expire.
                    Maximum 365 days.
                  </p>
                </div>
                <div className="p-3 bg-amber-tint border border-amber-line rounded">
                  <p className="text-sm text-amber-fg-strong">
                    ⚠️ Any systems using the current token will need to be
                    updated with the new token.
                  </p>
                </div>
              </>
            )}
          </div>
          <DialogFooter>
            {rotatedTokenInDialog ? (
              <button
                className="inline-flex items-center justify-center rounded-md text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 bg-green-solid text-white hover:bg-green-solid-hover h-10 px-4 py-2"
                onClick={() => {
                  setShowRotateDialog(false);
                  setTokenToRotate(null);
                  setRotateExpiration('');
                  setRotatedTokenInDialog(null);
                }}
              >
                Close
              </button>
            ) : (
              <>
                <button
                  className="inline-flex items-center justify-center rounded-md text-sm font-medium ring-offset-background transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 border border-input bg-background hover:bg-accent hover:text-accent-foreground h-10 px-4 py-2"
                  onClick={() => {
                    setShowRotateDialog(false);
                    setTokenToRotate(null);
                    setRotateExpiration('');
                    setRotatedTokenInDialog(null);
                  }}
                  disabled={rotating}
                >
                  Cancel
                </button>
                <button
                  className="inline-flex items-center justify-center rounded-md text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 bg-sky-solid text-white hover:bg-sky-solid-hover h-10 px-4 py-2"
                  onClick={handleRotateToken}
                  disabled={rotating}
                >
                  {rotating ? 'Rotating...' : 'Rotate Token'}
                </button>
              </>
            )}
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}

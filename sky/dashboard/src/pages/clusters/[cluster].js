import React, {
  useState,
  useEffect,
  useMemo,
  useCallback,
  useRef,
} from 'react';
import { CircularProgress } from '@mui/material';
import { ClusterJobs } from '@/components/jobs';
import { useRouter } from 'next/router';
import { Layout } from '@/components/elements/layout';
import { LinkifiedText } from '@/components/elements/LinkifiedText';
import Link from 'next/link';
import { Status2Actions } from '@/components/clusters';
import { StatusBadge } from '@/components/elements/StatusBadge';
import { Card } from '@/components/ui/card';
import {
  useClusterDetails,
  getClusterHistory,
  streamClusterProvisionLogs,
  streamClusterJobLogs,
} from '@/data/connectors/clusters';
import dashboardCache from '@/lib/cache';
import { useWorkspacesConfig } from '@/hooks/useWorkspacesConfig';
import { RotateCwIcon, ChevronDownIcon, ChevronRightIcon } from 'lucide-react';
import yaml from 'js-yaml';
import {
  CustomTooltip as Tooltip,
  NonCapitalizedTooltip,
  formatFullTimestamp,
  formatAutostop,
  LogFilter,
} from '@/components/utils';
import { checkGrafanaAvailability } from '@/utils/grafana';
import {
  extractLinksFromLogs,
  LINK_SCOPE_CLUSTER,
  normalizeUrl,
  useCustomUrlPatterns,
  useScopedLinks,
  useTemplateLinks,
} from '@/utils/externalLinks';
import {
  SSHInstructionsModal,
  VSCodeInstructionsModal,
} from '@/components/elements/modals';
import { useMobile } from '@/hooks/useMobile';
import Head from 'next/head';
import { UserDisplay } from '@/components/elements/UserDisplay';
import { EntrypointAndYaml } from '@/components/elements/EntrypointYaml';
import { PluginSlot } from '@/plugins/PluginSlot';
import { TelemetrySection } from '@/components/TelemetrySection';
import { hasAccelerator } from '@/utils/gpuUtils';
import { isController } from '@/data/utils';
import { trackClusterAction } from '@/lib/analytics';
import { useLogStreamer } from '@/hooks/useLogStreamer';
import { useContextDisplayNames } from '@/hooks/useContextDisplayNames';
import { getInfraWithContextDisplayName } from '@/utils/infraUtils';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

function ClusterDetails() {
  const router = useRouter();
  const { cluster } = router.query; // Access the dynamic part of the URL

  const [isRefreshing, setIsRefreshing] = useState(false);
  const [isInitialLoad, setIsInitialLoad] = useState(true);
  const [isSSHModalOpen, setIsSSHModalOpen] = useState(false);
  const [isVSCodeModalOpen, setIsVSCodeModalOpen] = useState(false);
  const [historyData, setHistoryData] = useState(null);
  const [isHistoricalCluster, setIsHistoricalCluster] = useState(false);
  const [historyLoading, setHistoryLoading] = useState(false);
  // Counter incremented on refresh to force telemetry iframes to reload.
  // When this value changes, the iframe key changes, causing React to remount the iframe.
  const [telemetryRefreshTrigger, setTelemetryRefreshTrigger] = useState(0);
  const isMobile = useMobile();
  const {
    clusterData,
    clusterJobData,
    loading,
    clusterDetailsLoading,
    clusterJobsLoading,
    refreshData,
    refreshClusterJobsOnly,
  } = useClusterDetails({ cluster });

  // Per-workspace writability, so Connect/VSCode are disabled here for a
  // cluster in a workspace the user can only read — matching the clusters
  // list, which gates the same actions per row. Missing entry -> treated as
  // writable (open/default workspace).
  const { isWorkspaceWritable } = useWorkspacesConfig();
  const isClusterWorkspaceWritable = isWorkspaceWritable(
    clusterData?.workspace
  );

  // Telemetry state
  const [isGrafanaAvailable, setIsGrafanaAvailable] = useState(false);

  // Check Grafana availability on mount
  useEffect(() => {
    const checkGrafana = async () => {
      const available = await checkGrafanaAvailability();
      setIsGrafanaAvailable(available);
    };
    checkGrafana();
  }, []);

  // Update isInitialLoad when cluster details are first loaded (not waiting for jobs)
  React.useEffect(() => {
    if (!clusterDetailsLoading && isInitialLoad) {
      setIsInitialLoad(false);
    }
  }, [clusterDetailsLoading, isInitialLoad]);

  // Check for historical cluster if active cluster is not found
  React.useEffect(() => {
    const checkHistoryCluster = async () => {
      if (!cluster || clusterDetailsLoading || clusterData) return;

      setHistoryLoading(true);
      try {
        // The URL parameter may be either a cluster hash (when navigated
        // from the historical clusters list) or a cluster name (when the
        // user opened the active cluster page and the cluster was later
        // torn down via `sky down`). Send both filters; the server returns
        // rows matching either, which resolves the cluster in a single
        // round trip without fetching the entire history (which can
        // contain tens of thousands of rows).
        const historyData = await dashboardCache.get(getClusterHistory, [
          cluster,
          30,
          cluster,
        ]);
        // Prefer an exact hash match; otherwise fall back to a name match.
        // A reused cluster name can produce multiple history rows, in which
        // case the most recent (server-ordered by launched_at desc) wins.
        const foundHistoryCluster =
          historyData.find((c) => c.cluster_hash === cluster) ||
          historyData.find((c) => c.cluster === cluster);
        if (foundHistoryCluster) {
          setHistoryData(foundHistoryCluster);
          setIsHistoricalCluster(true);
        }
      } catch (error) {
        console.error('Error fetching cluster history:', error);
      } finally {
        setHistoryLoading(false);
      }
    };

    // Only check history if we've finished loading and no active cluster found
    if (!clusterDetailsLoading && !clusterData) {
      checkHistoryCluster();
    }
  }, [cluster, clusterDetailsLoading, clusterData]);

  const handleManualRefresh = async () => {
    setIsRefreshing(true);
    await refreshData();
    // Increment telemetry refresh trigger to force iframe reload
    setTelemetryRefreshTrigger((prev) => prev + 1);
    setIsRefreshing(false);
  };

  const handleConnectClick = () => {
    trackClusterAction('connect');
    setIsSSHModalOpen(true);
  };

  const handleVSCodeClick = () => {
    trackClusterAction('vscode');
    setIsVSCodeModalOpen(true);
  };

  // Render loading state until data is available
  if (!router.isReady) {
    return <div>Loading...</div>;
  }

  const title = cluster
    ? `Cluster: ${cluster} | SkyPilot Dashboard`
    : 'Cluster Details | SkyPilot Dashboard';

  return (
    <>
      <Head>
        <title>{title}</title>
      </Head>
      <>
        <div className="flex items-center justify-between mb-4 h-5">
          <div className="text-base flex items-center">
            <Link href="/clusters" className="text-brand hover:underline">
              Sky Clusters
            </Link>
            <span className="mx-2 text-content-tertiary">›</span>
            <Link
              href={`/clusters/${cluster}`}
              className="text-brand hover:underline"
            >
              {cluster}
            </Link>
          </div>

          <div className="text-sm flex items-center">
            <div className="text-sm flex items-center">
              {(clusterDetailsLoading || isRefreshing) && (
                <div className="flex items-center mr-4">
                  <CircularProgress size={15} className="mt-0" />
                  <span className="ml-2 text-content-tertiary">Loading...</span>
                </div>
              )}
              {clusterData && (
                <div className="flex items-center space-x-4">
                  <Tooltip
                    content="Refresh"
                    className="text-sm text-muted-foreground"
                  >
                    <button
                      onClick={handleManualRefresh}
                      disabled={clusterDetailsLoading || isRefreshing}
                      className="text-brand hover:text-brand-bright font-medium inline-flex items-center"
                    >
                      <RotateCwIcon className="w-4 h-4 mr-1.5" />
                      {!isMobile && <span>Refresh</span>}
                    </button>
                  </Tooltip>
                  <Status2Actions
                    withLabel={true}
                    cluster={clusterData.cluster}
                    status={clusterData.status}
                    onOpenSSHModal={handleConnectClick}
                    onOpenVSCodeModal={handleVSCodeClick}
                    writable={isClusterWorkspaceWritable}
                  />
                </div>
              )}
            </div>
          </div>
        </div>

        {(clusterDetailsLoading && isInitialLoad) || historyLoading ? (
          <div className="flex justify-center items-center py-12">
            <CircularProgress size={24} className="mr-2" />
            <span className="text-content-tertiary">
              Loading cluster details...
            </span>
          </div>
        ) : clusterData ? (
          <ActiveTab
            clusterData={clusterData}
            clusterJobData={clusterJobData}
            clusterJobsLoading={clusterJobsLoading}
            refreshClusterJobsOnly={refreshClusterJobsOnly}
            isVSCodeModalOpen={isVSCodeModalOpen}
            setIsVSCodeModalOpen={setIsVSCodeModalOpen}
            isGrafanaAvailable={isGrafanaAvailable}
            telemetryRefreshTrigger={telemetryRefreshTrigger}
            isHistoricalCluster={false}
          />
        ) : isHistoricalCluster && historyData ? (
          <ActiveTab
            clusterData={historyData}
            clusterJobData={[]}
            clusterJobsLoading={false}
            refreshClusterJobsOnly={() => {}}
            isVSCodeModalOpen={false}
            setIsVSCodeModalOpen={() => {}}
            isGrafanaAvailable={false}
            telemetryRefreshTrigger={0}
            isHistoricalCluster={true}
          />
        ) : (
          <div className="flex justify-center items-center py-12">
            <span className="text-content-tertiary">
              Cluster not found in active clusters or history.
            </span>
          </div>
        )}

        {/* SSH Instructions Modal */}
        <SSHInstructionsModal
          isOpen={isSSHModalOpen}
          onClose={() => setIsSSHModalOpen(false)}
          cluster={cluster}
        />

        {/* VSCode Instructions Modal */}
        <VSCodeInstructionsModal
          isOpen={isVSCodeModalOpen}
          onClose={() => setIsVSCodeModalOpen(false)}
          cluster={cluster}
        />
      </>
    </>
  );
}

function ActiveTab({
  clusterData,
  clusterJobData,
  clusterJobsLoading,
  refreshClusterJobsOnly,
  isVSCodeModalOpen,
  setIsVSCodeModalOpen,
  isGrafanaAvailable,
  telemetryRefreshTrigger,
  isHistoricalCluster = false,
}) {
  const contextDisplayNames = useContextDisplayNames();
  // Links extracted from provision logs and the latest job's tail logs,
  // matched against built-in plus admin-configured `dashboard.external_links`.
  const [clusterExtractedLinks, setClusterExtractedLinks] = useState({});
  const handleClusterLinksExtracted = useCallback((links) => {
    if (!links || Object.keys(links).length === 0) return;
    setClusterExtractedLinks((prev) => {
      let changed = false;
      const next = { ...prev };
      for (const [label, url] of Object.entries(links)) {
        if (next[label] !== url) {
          next[label] = url;
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, []);

  // Admin-configured url templates (dashboard.external_links entries with a
  // `url` field) resolved against this cluster's metadata.
  const templateLinkContext = useMemo(
    () => ({
      cluster_name: clusterData?.cluster,
      user: clusterData?.user,
      workspace: clusterData?.workspace,
    }),
    [clusterData?.cluster, clusterData?.user, clusterData?.workspace]
  );
  const templateLinks = useTemplateLinks(
    templateLinkContext,
    LINK_SCOPE_CLUSTER
  );

  // Merge order on label collision: template links are the base, persisted
  // DB-backed links override them, and live-scanned links only fill gaps,
  // same merge semantics the managed-job page uses (sky/dashboard/src/pages/
  // jobs/[job].js: combinedLinks). DB links currently come from
  // instance_links.generate_instance_links() at launch time. The merged map
  // is scope-filtered so server-computed links honor entry scopes too.
  const mergedClusterLinks = useMemo(() => {
    const combined = { ...templateLinks, ...(clusterData?.links || {}) };
    for (const [label, url] of Object.entries(clusterExtractedLinks)) {
      if (!(label in combined)) {
        combined[label] = url;
      }
    }
    return combined;
  }, [templateLinks, clusterData?.links, clusterExtractedLinks]);
  const combinedClusterLinks = useScopedLinks(
    mergedClusterLinks,
    LINK_SCOPE_CLUSTER
  );

  // The YAML the cluster was launched with. Not shown for the controllers,
  // whose YAML is generated rather than the user's.
  const clusterName = clusterData?.cluster || clusterData?.name;
  const creationYaml =
    clusterName && isController(clusterName)
      ? null
      : clusterData?.task_yaml || clusterData?.last_creation_yaml;

  // Helper functions for historical clusters
  const formatDuration = (durationSeconds) => {
    if (!durationSeconds || durationSeconds === 0) {
      return '-';
    }

    // Convert to a whole number if it's a float
    durationSeconds = Math.floor(durationSeconds);

    const units = [
      { value: 31536000, label: 'y' }, // years (365 days)
      { value: 2592000, label: 'mo' }, // months (30 days)
      { value: 86400, label: 'd' }, // days
      { value: 3600, label: 'h' }, // hours
      { value: 60, label: 'm' }, // minutes
      { value: 1, label: 's' }, // seconds
    ];

    let remaining = durationSeconds;
    let result = '';
    let count = 0;

    for (const unit of units) {
      if (remaining >= unit.value && count < 2) {
        const value = Math.floor(remaining / unit.value);
        result += `${value}${unit.label} `;
        remaining %= unit.value;
        count++;
      }
    }

    return result.trim() || '0s';
  };

  const formatCost = (cost) => {
    if (cost === null || cost === undefined || cost === 0) {
      return '-';
    }
    // Convert to number and check if it's valid
    const numericCost = Number(cost);
    if (isNaN(numericCost)) {
      return '-';
    }
    return `$${numericCost.toFixed(2)}`;
  };

  return (
    <div>
      {/* Cluster Info Card */}
      <div className="mb-6">
        <div className="rounded-lg border bg-card text-card-foreground shadow-sm">
          <div className="flex items-center justify-between px-4 pt-4">
            <h3 className="text-lg font-semibold">
              {isHistoricalCluster ? 'Historical Cluster Details' : 'Details'}
            </h3>
          </div>
          <div className="p-4">
            <div className="grid grid-cols-2 gap-6">
              <div>
                <div className="text-content-secondary font-medium text-base">
                  Status
                </div>
                <div className="text-base mt-1">
                  <PluginSlot
                    name="clusters.detail.status.badge"
                    context={clusterData}
                    fallback={
                      <StatusBadge
                        status={clusterData.status}
                        statusTooltip={clusterData.statusTooltip}
                      />
                    }
                  />
                </div>
              </div>
              <div>
                <div className="text-content-secondary font-medium text-base">
                  Cluster
                </div>
                <div className="text-base mt-1">
                  {clusterData.cluster_name_on_cloud ? (
                    <NonCapitalizedTooltip
                      content={`Name on ${clusterData.cloud || clusterData.infra?.split('(')[0]?.trim() || 'cloud'}: ${clusterData.cluster_name_on_cloud}`}
                      className="text-sm text-muted-foreground"
                    >
                      <span className="border-b border-dotted border-line-stronger cursor-help">
                        {clusterData.cluster || clusterData.name}
                      </span>
                    </NonCapitalizedTooltip>
                  ) : (
                    clusterData.cluster || clusterData.name
                  )}
                </div>
              </div>
              <div>
                <div className="text-content-secondary font-medium text-base">
                  User
                </div>
                <div className="text-base mt-1">
                  <UserDisplay
                    username={clusterData.user}
                    userHash={clusterData.user_hash}
                  />
                </div>
              </div>
              <div>
                <div className="text-content-secondary font-medium text-base">
                  Infra
                </div>
                <div className="text-base mt-1">
                  {(() => {
                    // The default rendering, also handed to the plugin slot
                    // as `defaultContent` so a plugin that only changes how
                    // *some* clusters read can return it unchanged for the
                    // rest. `fallback` keeps the no-plugin case identical.
                    // Terminated (historical) clusters use the same Infra
                    // rendering as live ones; the connector builds their
                    // `infra` as `cloud (zone-or-region)` too.
                    // A Kubernetes context is shown by its display name, if
                    // it has one, as in the clusters table. 25 is the length
                    // the cluster's region is truncated to.
                    const { infra, fullInfra } = getInfraWithContextDisplayName(
                      clusterData,
                      contextDisplayNames,
                      { maxLength: 25 }
                    );
                    const infraContent = clusterData.infra ? (
                      <NonCapitalizedTooltip
                        content={fullInfra}
                        className="text-sm text-muted-foreground"
                      >
                        <span>
                          <Link
                            href="/infra"
                            className="text-blue-fg hover:underline"
                          >
                            {clusterData.cloud ||
                              clusterData.infra.split('(')[0].trim()}
                          </Link>
                          {infra.includes('(') && (
                            <span>
                              {' ' + infra.substring(infra.indexOf('('))}
                            </span>
                          )}
                        </span>
                      </NonCapitalizedTooltip>
                    ) : (
                      'N/A'
                    );
                    return (
                      <PluginSlot
                        name="clusters.detail.infra"
                        context={{
                          cluster: clusterData,
                          isHistorical: isHistoricalCluster,
                          defaultContent: infraContent,
                        }}
                        fallback={infraContent}
                      />
                    );
                  })()}
                </div>
              </div>
              <div>
                <div className="text-content-secondary font-medium text-base">
                  Resources
                </div>
                <div className="text-base mt-1">
                  {clusterData.resources_str_full ||
                    clusterData.resources_str ||
                    'N/A'}
                </div>
              </div>
              <div>
                <div className="text-content-secondary font-medium text-base">
                  Started
                </div>
                <div className="text-base mt-1">
                  {clusterData.time
                    ? formatFullTimestamp(new Date(clusterData.time))
                    : 'N/A'}
                </div>
              </div>
              <div>
                <div className="text-content-secondary font-medium text-base">
                  Last Event
                </div>
                <div className="text-base mt-1">
                  <PluginSlot
                    name="clusters.detail.last_event"
                    context={{ last_event: clusterData.last_event }}
                    fallback={
                      <NonCapitalizedTooltip
                        content={clusterData.last_event || '-'}
                        className="text-sm text-muted-foreground"
                      >
                        <LinkifiedText text={clusterData.last_event || '-'} />
                      </NonCapitalizedTooltip>
                    }
                  />
                </div>
              </div>
              {/* Show duration and cost for historical clusters */}
              {isHistoricalCluster ? (
                <>
                  <div>
                    <div className="text-content-secondary font-medium text-base">
                      Duration
                    </div>
                    <div className="text-base mt-1">
                      {formatDuration(clusterData.duration)}
                    </div>
                  </div>
                  <div>
                    <div className="text-content-secondary font-medium text-base">
                      Cost
                    </div>
                    <div className="text-base mt-1">
                      {formatCost(clusterData.total_cost)}
                    </div>
                  </div>
                </>
              ) : (
                <div>
                  <div className="text-content-secondary font-medium text-base">
                    Autostop
                  </div>
                  <div className="text-base mt-1">
                    {formatAutostop(clusterData.autostop, clusterData.to_down)}
                  </div>
                </div>
              )}

              {/* External Links section: admin-configured url templates
                  resolved against cluster metadata, persisted DB links
                  (e.g., cloud instance console URLs from
                  instance_links.generate_instance_links() at launch time)
                  plus live regex matches against the admin-configured
                  `dashboard.external_links` allowlist and built-in patterns
                  (e.g., W&B). Only renders once at least one link is known. */}
              {Object.keys(combinedClusterLinks).length > 0 && (
                <div className="col-span-2">
                  <div className="text-content-secondary font-medium text-base">
                    External Links
                  </div>
                  <div className="text-base mt-1">
                    <div className="flex flex-wrap gap-4">
                      {Object.entries(combinedClusterLinks).map(
                        ([label, url]) => {
                          const normalizedUrl = normalizeUrl(url);
                          return (
                            <a
                              key={label}
                              href={normalizedUrl}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="text-blue-fg hover:text-blue-fg-stronger hover:underline"
                            >
                              {label}
                            </a>
                          );
                        }
                      )}
                    </div>
                  </div>
                </div>
              )}

              {/* Queue Details section - right column */}
              {clusterData.details && (
                <PluginSlot
                  name="clusters.detail.queue_details"
                  context={{
                    details: clusterData.details,
                    queueName: clusterData.kueue_queue_name,
                    infra: clusterData.full_infra,
                    clusterData: clusterData,
                    title: 'Queue Details',
                  }}
                />
              )}

              {/* Created by section - spans both columns */}
              <EntrypointAndYaml
                entrypoint={
                  clusterData.command || clusterData.last_creation_command
                }
                taskYaml={creationYaml}
              />
            </div>
          </div>
        </div>
      </div>

      {/* Telemetry Section (GPU + CPU/Memory) - Show for all Kubernetes clusters (in-cluster and external), but not SSH node pools */}
      {clusterData &&
        clusterData.full_infra &&
        clusterData.full_infra.toLowerCase().includes('kubernetes') &&
        !clusterData.full_infra.toLowerCase().includes('ssh') &&
        isGrafanaAvailable && (
          <div className="mb-6">
            <TelemetrySection
              clusterNameOnCloud={clusterData?.cluster_name_on_cloud}
              displayName={clusterData?.cluster}
              refreshTrigger={telemetryRefreshTrigger}
              storageKey="skypilot-clusters-telemetry-expanded"
              hasGpu={hasAccelerator(clusterData?.gpus)}
            />
          </div>
        )}

      {/* Plugin Slot: Cluster Infra Nodes */}
      <PluginSlot
        name="clusters.detail.nodes"
        context={{
          clusterHash: clusterData.cluster_hash,
          clusterName: clusterData.cluster,
          clusterNameOnCloud: clusterData.cluster_name_on_cloud,
          nodeNames: clusterData.node_names,
          numNodes: clusterData.num_nodes,
          infra: clusterData.full_infra,
          status: clusterData.status,
        }}
        wrapperClassName="mb-6"
      />

      {/* Jobs Table - Only show for active clusters */}
      {!isHistoricalCluster && (
        <div className="mb-8">
          <ClusterJobs
            clusterName={clusterData.cluster}
            clusterJobData={clusterJobData}
            loading={clusterJobsLoading}
            refreshClusterJobsOnly={refreshClusterJobsOnly}
            workspace={clusterData.workspace}
          />
        </div>
      )}

      {/* Plugin Slot: Cluster Detail Events */}
      <PluginSlot
        name="clusters.detail.events"
        context={{
          clusterHash: clusterData.cluster_hash,
        }}
        wrapperClassName="mb-8"
      />

      {/* Provision Logs - Only show for active clusters */}
      {!isHistoricalCluster && (
        <div className="mb-8">
          <ProvisionLogs
            clusterName={clusterData.cluster}
            numNodes={clusterData.num_nodes}
            onLinksExtracted={handleClusterLinksExtracted}
          />
        </div>
      )}

      {/* Background scan of the most-recent cluster job's tail logs for
          external-link matches. User observability URLs typically appear in
          job run output, not provision logs, so this is the primary source
          of links on the cluster page. Renders nothing visible. */}
      {!isHistoricalCluster &&
        clusterData.cluster &&
        Array.isArray(clusterJobData) &&
        clusterJobData.length > 0 && (
          <LatestJobLogLinkScanner
            clusterName={clusterData.cluster}
            jobs={clusterJobData}
            workspace={clusterData.workspace}
            onLinksExtracted={handleClusterLinksExtracted}
          />
        )}
    </div>
  );
}

function ProvisionLogs({ clusterName, numNodes, onLinksExtracted }) {
  const [isExpanded, setIsExpanded] = useState(false);
  const [selectedWorker, setSelectedWorker] = useState(null);
  const [logsRefreshToken, setLogsRefreshToken] = useState(0);

  const streamArgs = useMemo(
    () => ({
      clusterName,
      worker: selectedWorker,
    }),
    [clusterName, selectedWorker]
  );

  const handleStreamError = useCallback((error) => {
    console.error('Error streaming provision logs:', error);
  }, []);

  const { lines: displayLines, isLoading } = useLogStreamer({
    streamFn: streamClusterProvisionLogs,
    streamArgs,
    enabled: isExpanded && Boolean(clusterName),
    refreshTrigger: logsRefreshToken,
    onError: handleStreamError,
  });

  // Scan provision logs against the merged built-in plus admin-configured
  // URL patterns. Matches are reported up to the parent so the Details Card
  // can render a "Links" row.
  const urlPatterns = useCustomUrlPatterns(LINK_SCOPE_CLUSTER);
  const extractedLinksRef = useRef({});
  useEffect(() => {
    if (!displayLines || displayLines.length === 0) return;
    const extracted = extractLinksFromLogs(
      displayLines,
      urlPatterns,
      extractedLinksRef.current
    );
    extractedLinksRef.current = extracted;
    if (onLinksExtracted && Object.keys(extracted).length > 0) {
      onLinksExtracted(extracted);
    }
  }, [displayLines, urlPatterns, onLinksExtracted]);

  const handleRefreshLogs = () => {
    setLogsRefreshToken((t) => t + 1);
  };

  const handleWorkerChange = (val) => {
    setSelectedWorker(val === 'head' ? null : Number(val));
  };

  // Build worker options: Head, Worker1 .. WorkerN-1
  const workerOptions = useMemo(() => {
    const opts = [{ label: 'Head', value: 'head' }];
    if (numNodes > 1) {
      for (let i = 1; i < numNodes; i++) {
        opts.push({ label: `Worker${i}`, value: String(i) });
      }
    }
    return opts;
  }, [numNodes]);

  return (
    <Card>
      <div
        className={`flex items-center justify-between px-4 pt-4 ${!isExpanded ? 'pb-4' : ''}`}
      >
        <div className="flex items-center">
          <button
            onClick={() => setIsExpanded(!isExpanded)}
            className="flex items-center text-left focus:outline-none hover:text-content transition-colors duration-200"
          >
            {isExpanded ? (
              <ChevronDownIcon className="w-5 h-5 mr-2" />
            ) : (
              <ChevronRightIcon className="w-5 h-5 mr-2" />
            )}
            <h2 className="text-lg font-semibold">Provision Logs</h2>
          </button>
          {isExpanded && (
            <>
              {numNodes > 1 && (
                <Select
                  value={
                    selectedWorker === null ? 'head' : String(selectedWorker)
                  }
                  onValueChange={handleWorkerChange}
                >
                  <SelectTrigger
                    aria-label="Node"
                    className="focus:ring-0 focus:ring-offset-0 h-8 w-auto min-w-[120px] text-sm ml-3"
                  >
                    <SelectValue placeholder="Head" />
                  </SelectTrigger>
                  <SelectContent>
                    {workerOptions.map((opt) => (
                      <SelectItem key={opt.value} value={opt.value}>
                        {opt.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              )}
              <span className="ml-2 text-xs text-content-tertiary">
                (Logs are not streaming; click refresh to fetch the latest
                logs.)
              </span>
            </>
          )}
        </div>
        {isExpanded && (
          <div className="flex items-center space-x-3">
            <Tooltip content="Refresh logs" className="text-muted-foreground">
              <button
                onClick={handleRefreshLogs}
                disabled={isLoading}
                className="text-brand hover:text-brand-bright flex items-center"
              >
                <RotateCwIcon
                  className={`w-4 h-4 ${isLoading ? 'animate-spin' : ''}`}
                />
              </button>
            </Tooltip>
          </div>
        )}
      </div>
      {isExpanded && (
        <div className="p-4">
          {isLoading ? (
            <div className="flex items-center justify-center py-4">
              <CircularProgress size={20} className="mr-2" />
              <span>Loading...</span>
            </div>
          ) : displayLines.length === 0 ? (
            <div className="bg-surface-log flex items-center justify-center py-4 text-content-tertiary">
              <span>No provision logs available.</span>
            </div>
          ) : (
            <div className="max-h-[50vh] min-h-[200px] overflow-y-auto">
              <LogFilter logs={displayLines} />
            </div>
          )}
        </div>
      )}
    </Card>
  );
}

/**
 * Invisible component that streams the tail of the most-recent cluster
 * job's logs once and reports any matching external-link URLs to the
 * parent via onLinksExtracted. Re-runs when the latest job id changes
 * (e.g., a new job is submitted to the cluster).
 */
function LatestJobLogLinkScanner({
  clusterName,
  jobs,
  workspace,
  onLinksExtracted,
}) {
  // The scanned matches surface on the cluster detail page, so cluster
  // scope applies even though the scanned lines are a job's logs.
  const urlPatterns = useCustomUrlPatterns(LINK_SCOPE_CLUSTER);
  const extractedLinksRef = useRef({});

  // Pick the latest job by max numeric id. Job ids are monotonically
  // increasing per cluster, so this is the most recently submitted job.
  const latestJobId = useMemo(() => {
    if (!Array.isArray(jobs) || jobs.length === 0) return null;
    let maxId = null;
    for (const j of jobs) {
      const n = Number(j?.id);
      if (Number.isFinite(n) && (maxId === null || n > maxId)) {
        maxId = n;
      }
    }
    return maxId;
  }, [jobs]);

  useEffect(() => {
    if (!clusterName || latestJobId === null) return;

    const controller = new AbortController();
    let pendingLines = [];
    let buffered = '';

    const flush = () => {
      if (pendingLines.length === 0) return;
      const extracted = extractLinksFromLogs(
        pendingLines,
        urlPatterns,
        extractedLinksRef.current
      );
      extractedLinksRef.current = extracted;
      pendingLines = [];
      if (onLinksExtracted && Object.keys(extracted).length > 0) {
        onLinksExtracted(extracted);
      }
    };

    const onNewLog = (chunk) => {
      buffered += chunk;
      const parts = buffered.split('\n');
      buffered = parts.pop() || '';
      if (parts.length > 0) {
        pendingLines.push(...parts);
      }
    };

    (async () => {
      try {
        // Match the bound that streamManagedJobLogs uses for its log viewer
        // (sky/dashboard/src/data/connectors/jobs.jsx) so the cluster page's
        // proactive scan sees the same window the managed-job page sees.
        await streamClusterJobLogs({
          clusterName,
          jobId: latestJobId,
          workspace,
          onNewLog,
          signal: controller.signal,
          tail: 5000,
        });
      } catch (error) {
        if (error?.name !== 'AbortError') {
          console.debug('LatestJobLogLinkScanner stream failed:', error);
        }
      } finally {
        if (buffered) {
          pendingLines.push(buffered);
          buffered = '';
        }
        flush();
      }
    })();

    return () => {
      controller.abort();
    };
  }, [clusterName, latestJobId, workspace, urlPatterns, onLinksExtracted]);

  return null;
}

export default ClusterDetails;

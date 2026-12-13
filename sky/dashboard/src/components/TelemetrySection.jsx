import React, { useEffect, useState } from 'react';
import { useRouter } from 'next/router';
import {
  ChevronDownIcon,
  ChevronRightIcon,
  ExternalLinkIcon,
} from 'lucide-react';
import { CustomTooltip as Tooltip } from '@/components/utils';
import { getGrafanaUrl, buildGrafanaUrl } from '@/utils/grafana';
import { THEME_DARK, useTheme } from '@/hooks/useTheme';

// All Telemetry panels — GPU (DCGM) and per-pod CPU/Memory (cAdvisor) — live
// in the same SkyPilot cluster-filter dashboard so a single var-cluster
// (the SkyPilot cluster_name_on_cloud) filters all of them via the standard
// kube_pod_labels join.
const GRAFANA_DASHBOARD_SLUG = 'skypilot-dcgm-gpu/skypilot-dcgm-gpu-metrics';
const GRAFANA_ORG_ID = '1';

// Time range presets
const TIME_RANGE_PRESETS = [
  { label: '15m', value: '15m' },
  { label: '1h', value: '1h' },
  { label: '6h', value: '6h' },
  { label: '24h', value: '24h' },
  { label: '7d', value: '7d' },
];

// Finished-job Telemetry depends on Prometheus still holding the series.
// Cross-origin Grafana iframes cannot report empty queries, so we surface
// the hint in-dashboard (callout + footer) and set panel noValue in the
// Grafana dashboard JSON for the in-panel empty overlay.
const FINISHED_JOB_RETENTION_CALLOUT =
  'No data available in a panel usually means this window is outside Prometheus retention (or the job emitted no samples).';
const FINISHED_JOB_RETENTION_FOOTER =
  'Finished-job Telemetry visibility depends on your Prometheus retention settings.';

// Telemetry panels — all live in the same skypilot-dcgm-gpu dashboard,
// pre-scoped to a single SkyPilot cluster via var-cluster. The `family`
// field lets consumers hide GPU panels when the underlying cluster/job
// is CPU-only. A panel with `previewParam` shows only when the page URL
// carries that query parameter.
const TELEMETRY_PANELS = [
  { id: '1', title: 'GPU Utilization', keyPrefix: 'gpu-util', family: 'gpu' },
  {
    id: '2',
    title: 'GPU Memory Utilization',
    keyPrefix: 'gpu-memory',
    family: 'gpu',
  },
  { id: '3', title: 'GPU Temperature', keyPrefix: 'gpu-temp', family: 'gpu' },
  { id: '4', title: 'GPU Power Usage', keyPrefix: 'gpu-power', family: 'gpu' },
  {
    id: '6',
    title: 'CPU Usage (cores)',
    keyPrefix: 'cpu-usage',
    family: 'host',
  },
  { id: '7', title: 'Memory Usage', keyPrefix: 'mem-usage', family: 'host' },
  // The RDMA panels find the cluster's nodes through DCGM, so they are GPU
  // panels. In preview: shown with ?node_rdma.
  {
    id: '8',
    title: 'Node RDMA Network Throughput',
    keyPrefix: 'node-rdma',
    family: 'gpu',
    previewParam: 'node_rdma',
  },
  {
    id: '10',
    title: 'RDMA Link Drops',
    keyPrefix: 'rdma-link-drops',
    family: 'gpu',
    previewParam: 'node_rdma',
  },
];

/**
 * Absolute Grafana from/to (epoch ms strings) for a finished job window.
 *
 * @param {number|string|null|undefined} startAt - Job start_at (epoch seconds).
 * @param {number|string|null|undefined} endAt - Job end_at (epoch seconds).
 * @returns {{from: string, to: string}|null}
 */
export function jobRunTimeRange(startAt, endAt) {
  if (startAt == null || endAt == null) {
    return null;
  }
  const fromMs = Math.floor(Number(startAt) * 1000);
  const toMs = Math.floor(Number(endAt) * 1000);
  if (!Number.isFinite(fromMs) || !Number.isFinite(toMs) || toMs <= fromMs) {
    return null;
  }
  return { from: String(fromMs), to: String(toMs) };
}

/**
 * Build Grafana panel URL with filters. All panels live in the same
 * SkyPilot cluster-filter dashboard and share var-cluster, so the same
 * `cluster_name_on_cloud` filter scopes both GPU (DCGM) and per-pod
 * CPU/Memory (cAdvisor) panels via the kube_pod_labels join in each
 * panel's PromQL.
 */
const buildGrafanaPanelUrl = (panel, clusterNameOnCloud, timeRange, theme) => {
  const grafanaUrl = getGrafanaUrl();
  const params = new URLSearchParams({
    orgId: GRAFANA_ORG_ID,
    from: timeRange.from,
    to: timeRange.to,
    timezone: 'browser',
    'var-cluster': clusterNameOnCloud,
    'var-node': '$__all',
    'var-gpu': '$__all',
    // Grafana's own theme, matched to the dashboard's.
    theme: theme === THEME_DARK ? 'dark' : 'light',
    panelId: panel.id,
  });
  return `${grafanaUrl}/d-solo/${GRAFANA_DASHBOARD_SLUG}?${params.toString()}&__feature.dashboardSceneSolo`;
};

/**
 * Reusable Telemetry section that embeds Grafana panels for GPU metrics
 * (utilization, memory, temperature, power) and host-level CPU/Memory.
 *
 * @param {Object} props
 * @param {string} props.clusterNameOnCloud - The SkyPilot cluster name (drives var-cluster on every panel)
 * @param {string} props.displayName - The name to show in the "Showing:" text
 * @param {number} props.refreshTrigger - Increment to trigger iframe refresh
 * @param {string} props.storageKey - LocalStorage key for expanded state
 * @param {React.ReactNode} props.headerExtra - Optional extra content for header (e.g., task selector)
 * @param {string} props.noMetricsMessage - Custom message when no metrics available
 * @param {boolean} props.hasGpu - When false, hide GPU panels and only show CPU/Memory.
 * @param {number|string|null} [props.jobStartAt] - Finished-job start_at (epoch seconds).
 * @param {number|string|null} [props.jobEndAt] - Finished-job end_at (epoch seconds).
 */
export function TelemetrySection({
  clusterNameOnCloud,
  displayName,
  refreshTrigger = 0,
  storageKey = 'skypilot-telemetry-expanded',
  headerExtra = null,
  noMetricsMessage = 'No telemetry available.',
  hasGpu = true,
  jobStartAt = null,
  jobEndAt = null,
}) {
  const { resolvedTheme } = useTheme();
  const router = useRouter();
  const visiblePanels = TELEMETRY_PANELS.filter(
    (p) =>
      (hasGpu || p.family !== 'gpu') &&
      (!p.previewParam || router.query[p.previewParam] !== undefined)
  );
  const jobRange = jobRunTimeRange(jobStartAt, jobEndAt);
  const [timeRange, setTimeRange] = useState(
    () => jobRange || { from: 'now-1h', to: 'now' }
  );
  // When the user picks a relative preset, stop auto-pinning to the job
  // window. "Job run" clears this so we follow start_at/end_at again.
  const [manualRelativeOverride, setManualRelativeOverride] = useState(false);
  const [isExpanded, setIsExpanded] = useState(() => {
    if (typeof window !== 'undefined') {
      const saved = localStorage.getItem(storageKey);
      return saved === 'true';
    }
    return false;
  });

  useEffect(() => {
    if (manualRelativeOverride) {
      return;
    }
    const next = jobRunTimeRange(jobStartAt, jobEndAt);
    setTimeRange(next || { from: 'now-1h', to: 'now' });
  }, [jobStartAt, jobEndAt, manualRelativeOverride]);

  const handleTimeRangePreset = (preset) => {
    setManualRelativeOverride(true);
    setTimeRange({
      from: `now-${preset}`,
      to: 'now',
    });
  };

  const handleJobRunRange = () => {
    setManualRelativeOverride(false);
    if (jobRange) {
      setTimeRange(jobRange);
    }
  };

  const toggleExpanded = () => {
    const newValue = !isExpanded;
    setIsExpanded(newValue);
    if (typeof window !== 'undefined') {
      localStorage.setItem(storageKey, String(newValue));
    }
  };

  const openInGrafana = () => {
    const queryParams = new URLSearchParams({
      orgId: GRAFANA_ORG_ID,
      from: timeRange.from,
      to: timeRange.to,
      timezone: 'browser',
      'var-cluster': clusterNameOnCloud,
      'var-node': '$__all',
      'var-gpu': '$__all',
    });
    window.open(
      buildGrafanaUrl(`/d/${GRAFANA_DASHBOARD_SLUG}?${queryParams.toString()}`),
      '_blank'
    );
  };

  const isJobRunSelected =
    jobRange &&
    timeRange.from === jobRange.from &&
    timeRange.to === jobRange.to;

  const timeRangeButtonClass = (selected) =>
    `px-2 py-1 text-xs font-medium rounded border transition-colors ${
      selected
        ? 'bg-brand-solid text-white border-transparent'
        : 'bg-surface text-content-secondary border-line-strong hover:bg-surface-hover'
    }`;

  return (
    <div className="mt-6">
      <div className="rounded-lg border bg-card text-card-foreground shadow-sm">
        <div
          className={`flex items-center justify-between px-4 ${isExpanded ? 'pt-4' : 'py-4'}`}
        >
          <div className="flex items-center">
            <button
              onClick={toggleExpanded}
              className="flex items-center text-left focus:outline-none hover:text-content transition-colors duration-200"
            >
              {isExpanded ? (
                <ChevronDownIcon className="w-5 h-5 mr-2" />
              ) : (
                <ChevronRightIcon className="w-5 h-5 mr-2" />
              )}
              <h3 className="text-lg font-semibold">Telemetry</h3>
            </button>
            {headerExtra}
          </div>
          <Tooltip content="Open in Grafana">
            <button
              onClick={openInGrafana}
              className="p-1.5 rounded-md text-content-tertiary hover:text-content hover:bg-surface-muted transition-colors"
              aria-label="Open in Grafana"
            >
              <ExternalLinkIcon className="w-4 h-4" />
            </button>
          </Tooltip>
        </div>
        {isExpanded && (
          <div className="p-5">
            {/* Filtering Controls */}
            <div className="mb-4 p-4 bg-surface-subtle rounded-md border border-line">
              <div className="flex flex-col sm:flex-row gap-4 items-start sm:items-center">
                {/* Time Range Selection */}
                <div className="flex items-center gap-2">
                  <label className="text-sm font-medium text-content whitespace-nowrap">
                    Time Range:
                  </label>
                  <div className="flex gap-1 flex-wrap">
                    {jobRange && (
                      <button
                        onClick={handleJobRunRange}
                        className={timeRangeButtonClass(isJobRunSelected)}
                      >
                        Job run
                      </button>
                    )}
                    {TIME_RANGE_PRESETS.map((preset) => (
                      <button
                        key={preset.value}
                        onClick={() => handleTimeRangePreset(preset.value)}
                        className={timeRangeButtonClass(
                          timeRange.from === `now-${preset.value}` &&
                            timeRange.to === 'now'
                        )}
                      >
                        {preset.label}
                      </button>
                    ))}
                  </div>
                </div>
              </div>

              {/* Show current selection info */}
              <div className="mt-2 text-xs text-content-tertiary">
                Showing: {displayName} • Time:{' '}
                {isJobRunSelected
                  ? 'job run (start → end)'
                  : `${timeRange.from} to ${timeRange.to}`}
              </div>
            </div>

            {clusterNameOnCloud ? (
              <>
                {jobRange && (
                  <div
                    className="mb-3 rounded-md border border-line bg-surface-subtle px-3 py-2 text-xs text-content-secondary"
                    role="note"
                  >
                    {FINISHED_JOB_RETENTION_CALLOUT}
                  </div>
                )}
                <div className="grid gap-4 grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4">
                  {visiblePanels.map((panel) => (
                    <div
                      key={panel.id}
                      className="bg-surface rounded-md border border-line shadow-sm"
                    >
                      <div className="p-2">
                        <iframe
                          src={buildGrafanaPanelUrl(
                            panel,
                            clusterNameOnCloud,
                            timeRange,
                            resolvedTheme
                          )}
                          width="100%"
                          height="400"
                          frameBorder="0"
                          title={panel.title}
                          className="rounded"
                          key={`${panel.keyPrefix}-${clusterNameOnCloud}-${timeRange.from}-${timeRange.to}-${refreshTrigger}`}
                        />
                      </div>
                    </div>
                  ))}
                </div>
                {jobRange && (
                  <p className="mt-3 text-xs text-content-tertiary">
                    {FINISHED_JOB_RETENTION_FOOTER}
                  </p>
                )}
              </>
            ) : (
              <div className="p-4 text-center text-content-tertiary bg-surface-subtle rounded-md">
                {noMetricsMessage}
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

export default TelemetrySection;

/**
 * GPU name canonicalization utilities.
 *
 * Mirrors the logic from SkyPilot's Python backend
 * (sky.provision.kubernetes.utils.GFDLabelFormatter) so the dashboard
 * displays clean, consistent GPU names regardless of the raw label value
 * reported by different Kubernetes GPU discovery plugins.
 */

/**
 * Canonical GPU model names, ordered so that more-specific names are checked
 * before less-specific ones (e.g. H100-80GB before H100).
 * Keep in sync with sky/utils/gpu_names.py.
 */
export const CANONICAL_GPU_NAMES = [
  'GB300',
  'GB200',
  'B300',
  'B200',
  'B100',
  'GH200',
  'H200',
  'H100-MEGA',
  'H100',
  'A100-80GB',
  'A100',
  'A10G',
  'A10',
  'A16',
  'A30',
  'A40',
  'RTX6000-Ada',
  'L40S',
  'L40',
  'L4',
  'A6000',
  'A5000',
  'A4000',
  'V100',
  'P100',
  'P40',
  'P4000',
  'P4',
  'T4g',
  'T4',
  'K80',
  'M60',
];

/**
 * Canonicalize a raw GPU model string to a clean display name.
 *
 * @param {string} rawName - The raw GPU name (e.g. "NVIDIA A100-SXM4-80GB")
 * @returns {string} A canonical display name (e.g. "A100-80GB")
 */
/**
 * GKE TPU accelerator label values (`cloud.google.com/gke-tpu-accelerator`)
 * mapped to their TPU generation, so e.g. `tpu-v6e-slice` displays as
 * `TPU-v6e`. Keep in sync with GKE_TPU_ACCELERATOR_TO_GENERATION in
 * sky/provision/kubernetes/utils.py.
 */
const GKE_TPU_ACCELERATOR_TO_GENERATION = {
  'tpu-v4-podslice': 'v4',
  'tpu-v5-lite-device': 'v5e',
  'tpu-v5-lite-podslice': 'v5e',
  'tpu-v5p-slice': 'v5p',
  'tpu-v6e-slice': 'v6e',
  tpu7x: 'v7x',
};

export function canonicalizeGpuName(rawName) {
  if (!rawName) return 'Unknown';
  const value = rawName.trim();
  if (!value) return 'Unknown';

  const tpuGeneration = GKE_TPU_ACCELERATOR_TO_GENERATION[value.toLowerCase()];
  if (tpuGeneration) {
    return `TPU-${tpuGeneration}`;
  }

  // GFD inserts the board type between the model and its memory capacity.
  // Keep 80 GB cards separate when the inventory is grouped by this name.
  if (/\bA100-(?:SXM\d*|PCIE)-80GB\b/i.test(value)) {
    return 'A100-80GB';
  }

  for (const canonical of CANONICAL_GPU_NAMES) {
    // Word-boundary matching to prevent substring matches (e.g. L4 vs L40)
    const re = new RegExp(
      `\\b${canonical.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\b`,
      'i'
    );
    if (re.test(value)) {
      return canonical;
    }
  }

  // Fallback: clean up the name
  return (
    value
      .toUpperCase()
      .replace(/^NVIDIA[\s-]*/i, '')
      .replace(/^GEFORCE[\s-]*/i, '')
      .replace(/RTX[\s-]/i, 'RTX')
      .replace(/-SXM[\d]*/, '')
      .replace(/-PCIE/, '')
      .trim() || 'Unknown'
  );
}

/**
 * Check whether a cluster or managed-job task has any accelerator requested.
 *
 * Accepts the structured `accelerators` field SkyPilot exposes on both
 * clusters and managed jobs. The value can be:
 *   - An object: {"A100": 4}, {"H100-80GB": 8}, or {} for none
 *   - A Python-repr string: "{'A100': 4}" or "None" or ""
 *   - null / undefined
 *
 * Used to decide whether to render GPU telemetry panels; CPU-only resources
 * should suppress GPU panels to avoid empty charts.
 *
 * @param {Object|string|null} accelerators - The accelerators field
 * @returns {boolean} True if any accelerator is requested.
 */
export function hasAccelerator(accelerators) {
  if (accelerators == null) return false;
  let parsed = accelerators;
  // Handle Python-repr strings like "{'A100': 4}" or "None".
  if (typeof accelerators === 'string') {
    const trimmed = accelerators.trim();
    if (!trimmed || trimmed === 'None' || trimmed === 'null') return false;
    try {
      parsed = JSON.parse(trimmed.replace(/'/g, '"').replace(/None/g, 'null'));
    } catch {
      return false;
    }
  }
  if (typeof parsed === 'object' && parsed !== null) {
    // Any entry with a non-zero count means an accelerator is requested.
    return Object.values(parsed).some((v) => Number(v) > 0);
  }
  return false;
}

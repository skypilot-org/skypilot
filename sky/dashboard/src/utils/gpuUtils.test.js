import { canonicalizeGpuName } from '@/utils/gpuUtils';

describe('canonicalizeGpuName', () => {
  it('maps GKE TPU accelerator labels to their generation', () => {
    expect(canonicalizeGpuName('tpu-v6e-slice')).toBe('TPU-v6e');
    expect(canonicalizeGpuName('tpu-v5p-slice')).toBe('TPU-v5p');
    expect(canonicalizeGpuName('tpu-v5-lite-podslice')).toBe('TPU-v5e');
    expect(canonicalizeGpuName('tpu-v5-lite-device')).toBe('TPU-v5e');
    expect(canonicalizeGpuName('tpu-v4-podslice')).toBe('TPU-v4');
  });

  it('matches TPU labels case-insensitively and ignores whitespace', () => {
    expect(canonicalizeGpuName(' TPU-V6E-SLICE ')).toBe('TPU-v6e');
  });

  it('falls back to the cleaned-up name for unknown TPU labels', () => {
    expect(canonicalizeGpuName('tpu-v9-something')).toBe('TPU-V9-SOMETHING');
  });

  it.each([
    ['A100-80GB', 'A100-80GB'],
    ['NVIDIA-A100-SXM4-80GB', 'A100-80GB'],
    ['nvidia-a100-pcie-80gb', 'A100-80GB'],
    ['NVIDIA-A100-SXM4-40GB', 'A100'],
    ['A100', 'A100'],
  ])('keeps A100 memory variants distinct: %s', (label, expected) => {
    expect(canonicalizeGpuName(label)).toBe(expected);
  });

  it('still canonicalizes GPU names', () => {
    expect(canonicalizeGpuName('NVIDIA-H100-80GB-HBM3')).toBe('H100');
    expect(canonicalizeGpuName('nvidia-l4')).toBe('L4');
    expect(canonicalizeGpuName('')).toBe('Unknown');
  });
});

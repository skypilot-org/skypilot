import { resourcesSize, sortByResourcesSize } from '@/data/utils';

const rows = [
  '1x(cpus=16, mem=64, ...)',
  '112x(gpus=GB300:4, cpus=128, mem=768, ...)',
  '1x(gpus=B200:8, cpus=64, mem=512, ...)',
  '97x(gpus=GB300:4, cpus=128, mem=768, ...)',
  '21x(cpus=184, mem=700, ...)',
  '8x(gpus=GB300:4, cpus=128, mem=768, ...)',
  '1x(cpus=2, mem=4, ...)',
  '-',
].map((resources_str) => ({ resources_str }));

const order = (direction) =>
  sortByResourcesSize(rows, direction).map((row) => row.resources_str);

test('ranks clusters by size, not by text', () => {
  // As text, '112x' sorts before '1x' and '97x' before '8x'.
  expect(order('descending')).toEqual([
    '112x(gpus=GB300:4, cpus=128, mem=768, ...)',
    '97x(gpus=GB300:4, cpus=128, mem=768, ...)',
    '8x(gpus=GB300:4, cpus=128, mem=768, ...)',
    '1x(gpus=B200:8, cpus=64, mem=512, ...)',
    '21x(cpus=184, mem=700, ...)',
    '1x(cpus=16, mem=64, ...)',
    '1x(cpus=2, mem=4, ...)',
    '-',
  ]);
  expect(order('ascending')).toEqual([
    '1x(gpus=B200:8, cpus=64, mem=512, ...)',
    '8x(gpus=GB300:4, cpus=128, mem=768, ...)',
    '97x(gpus=GB300:4, cpus=128, mem=768, ...)',
    '112x(gpus=GB300:4, cpus=128, mem=768, ...)',
    '1x(cpus=2, mem=4, ...)',
    '1x(cpus=16, mem=64, ...)',
    '21x(cpus=184, mem=700, ...)',
    '-',
  ]);
});

test('reads the size of each resources format', () => {
  expect(resourcesSize('112x(gpus=GB300:4, cpus=128, mem=768, ...)')).toEqual([
    2,
    448,
    'GB300',
  ]);
  expect(resourcesSize('2x[spot](gpus=H100:8, p5.48xlarge, ...)')).toEqual([
    2,
    16,
    'H100',
  ]);
  expect(resourcesSize('1x(gpus=tpu-v4-512:1, ...)')).toEqual([
    2,
    512,
    'tpu-v4-512',
  ]);
  expect(resourcesSize('4x(cpus=0.5, mem=1, ...)')).toEqual([1, 2, '']);
  expect(resourcesSize('-')).toEqual([0, 0, '']);
  expect(resourcesSize(undefined)).toEqual([0, 0, '']);
});

test('equal sizes group by accelerator and keep their order', () => {
  const tied = [
    { id: 'a', resources_str: '2x(gpus=H100:8, ...)' },
    { id: 'b', resources_str: '4x(gpus=A100:4, ...)' },
    { id: 'c', resources_str: '4x(gpus=H100:4, ...)' },
    { id: 'd', resources_str: '2x(gpus=H100:8, ...)' },
  ];
  expect(sortByResourcesSize(tied, 'descending').map((r) => r.id)).toEqual([
    'b',
    'a',
    'c',
    'd',
  ]);
});

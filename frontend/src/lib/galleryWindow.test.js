import test from 'node:test';
import assert from 'node:assert/strict';
import { mergeSections } from './galleryWindow.js';

test('merges, deduplicates and trims oldest edge', () => {
  const current = [{ id: 'a', assets: [{ id: 1 }, { id: 2 }] }];
  const incoming = [{ id: 'a', assets: [{ id: 2 }, { id: 3 }] }, { id: 'b', assets: [{ id: 4 }] }];
  const result = mergeSections(current, incoming, 3);
  assert.deepEqual(result.sections.flatMap(section => section.assets.map(asset => asset.id)), [2, 3, 4]);
  assert.deepEqual(result.removedAssetIds, [1]);
});

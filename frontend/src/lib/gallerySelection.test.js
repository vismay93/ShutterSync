import test from 'node:test';
import assert from 'node:assert/strict';
import { setAssetSelection } from './gallerySelection.js';

test('applies one drag-select mode across assets without mutating prior state', () => {
  const current = new Set([1, 2]);
  const selected = setAssetSelection(current, 3, true);
  const cleared = setAssetSelection(selected, 2, false);
  assert.deepEqual([...current], [1, 2]);
  assert.deepEqual([...selected], [1, 2, 3]);
  assert.deepEqual([...cleared], [1, 3]);
});

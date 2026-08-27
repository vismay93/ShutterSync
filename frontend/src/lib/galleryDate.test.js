import test from 'node:test';
import assert from 'node:assert/strict';
import { galleryDatePreset, galleryDateRange } from './galleryDate.js';

test('returns an empty range', () => assert.deepEqual(galleryDateRange(), { date_from: '', date_to: '' }));
test('returns a complete range', () => assert.deepEqual(galleryDateRange('2026-01-01', '2026-01-31'), { date_from: '2026-01-01', date_to: '2026-01-31' }));
test('rejects partial and reversed ranges', () => {
  assert.throws(() => galleryDateRange('2026-01-01', ''));
  assert.throws(() => galleryDateRange('2026-02-01', '2026-01-01'));
});
test('creates local date-range presets', () => {
  const now = new Date(2026, 7, 12, 15, 30);
  assert.deepEqual(galleryDatePreset('this-month', now), { from: '2026-08-01', to: '2026-08-31' });
  assert.deepEqual(galleryDatePreset('this-year', now), { from: '2026-01-01', to: '2026-12-31' });
  assert.deepEqual(galleryDatePreset('last-30', now), { from: '2026-07-14', to: '2026-08-12' });
});

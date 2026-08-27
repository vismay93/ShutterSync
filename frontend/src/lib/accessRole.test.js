import test from 'node:test';
import assert from 'node:assert/strict';
import { syncSourceForHostAccess } from './accessRole.js';

test('host sessions can sync only from a server-local folder', () => {
  assert.equal(syncSourceForHostAccess(true), 'local');
});

test('QR-admitted LAN sessions can sync only from their browser device', () => {
  assert.equal(syncSourceForHostAccess(false), 'device');
});

test('no source is exposed before access status is known', () => {
  assert.equal(syncSourceForHostAccess(null), null);
});

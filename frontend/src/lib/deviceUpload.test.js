import test from 'node:test';
import assert from 'node:assert/strict';
import {
  chunkUploadOptions, createUploadController, getFileHandle, mergePreparedMedia,
  prepareMediaFiles, releaseFileHandles, runDeferredQueue, validateFileHandle,
} from './deviceUpload.js';

test('streams a Blob chunk without client-side checksum work', () => {
  const chunk = new Blob(['resumable part']);
  const options = chunkUploadOptions(chunk);
  assert.equal(options.method, 'PUT');
  assert.equal(options.body, chunk);
  assert.equal(options.headers['Content-Type'], 'application/octet-stream');
  assert.equal(options.headers['X-Chunk-Checksum'], undefined);
});

test('prepares file metadata without reading photo contents', async () => {
  const files = [
    { name: 'IMG_0001.JPG', type: 'image/jpeg', size: 42, lastModified: 100, webkitRelativePath: 'DCIM/IMG_0001.JPG' },
    { name: 'empty.jpg', type: 'image/jpeg', size: 0, lastModified: 100, webkitRelativePath: 'DCIM/empty.jpg' },
    { name: 'notes.txt', type: 'text/plain', size: 5, lastModified: 100, webkitRelativePath: 'DCIM/notes.txt' },
  ];
  const prepared = await prepareMediaFiles(files);
  assert.equal(prepared.length, 1);
  assert.equal(prepared[0].file, undefined);
  assert.equal(getFileHandle(prepared[0].selectionKey), files[0]);
  assert.equal(prepared[0].path, 'DCIM/IMG_0001.JPG');
  releaseFileHandles();
});

test('reselection replaces a suspended browser file handle without changing its path', async () => {
  const oldFile = { name: 'IMG_0001.JPG', type: 'image/jpeg', size: 42, lastModified: 100, webkitRelativePath: 'DCIM/IMG_0001.JPG' };
  const existing = await prepareMediaFiles([oldFile]);
  const freshFile = { ...oldFile };
  const refreshed = await prepareMediaFiles([freshFile], existing);
  const merged = mergePreparedMedia(existing, refreshed);
  assert.equal(merged.length, 1);
  assert.equal(merged[0].file, undefined);
  assert.equal(getFileHandle(merged[0].selectionKey), freshFile);
  assert.equal(merged[0].path, 'DCIM/IMG_0001.JPG');
  assert.equal(merged[0].selectionKey, existing[0].selectionKey);
});

test('validates that a browser file handle remains readable', async () => {
  const file = new File(['photo'], 'photo.jpg', { type: 'image/jpeg' });
  await validateFileHandle(file);
  await assert.rejects(
    validateFileHandle({ name: 'revoked.jpg', size: 5, slice: () => ({ arrayBuffer: async () => new ArrayBuffer(0) }) }),
    /Reselect|reselect/,
  );
});

test('defers a failed file, continues, then retries it at the end', async () => {
  const order = [];
  const retries = [];
  const remaining = await runDeferredQueue(['first', 'second'], async (item, round) => {
    order.push(`${item}:${round}`);
    if (item === 'first' && round === 0) throw new Error('temporary failure');
  }, { concurrency: 1, maxRounds: 2, retryDelayMs: 0, beforeRetry: (round, count) => retries.push([round, count]) });
  assert.deepEqual(order, ['first:0', 'second:0', 'first:1']);
  assert.deepEqual(retries, [[1, 1]]);
  assert.deepEqual(remaining, []);
});

test('pauses and resumes scheduling of pending files', async () => {
  const controller = createUploadController();
  const states = [];
  controller.pause();
  let resumed = false;
  const waiting = controller.wait(state => states.push(state)).then(() => { resumed = true; });
  await Promise.resolve();
  assert.equal(resumed, false);
  assert.equal(states[0].status, 'paused');
  controller.resume();
  await waiting;
  assert.equal(resumed, true);
});

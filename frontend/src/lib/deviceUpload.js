import { fetchWithTimeout } from '../api.js';

const MEDIA_EXTENSIONS = new Set(['jpg', 'jpeg', 'png', 'gif', 'webp', 'heic', 'heif', 'hif', 'tif', 'tiff', 'arw', 'nef', 'dng', 'mov', 'mp4', 'm4v', 'avi', 'mkv', 'webm']);
const ACTIVE_UPLOAD_KEY = 'shuttersync_active_upload';
const ACTIVE_UPLOAD_MAX_AGE = 24 * 60 * 60 * 1000;
const fileHandles = new Map();
let lastServerReachableAt = 0;

export async function prepareMediaFiles(fileList, existing = [], onProgress = () => {}) {
  const files = Array.from(fileList);
  const existingByKey = new Map(existing.map(item => [item.selectionKey, item]));
  const keys = new Set(existingByKey.keys());
  const paths = new Set(existing.map(item => item.path));
  const additions = [];
  for (let index = 0; index < files.length; index += 1) {
    const file = files[index];
    const extension = file.name.split('.').pop().toLowerCase();
    if (file.size > 0 && (file.type.startsWith('image/') || file.type.startsWith('video/') || MEDIA_EXTENSIONS.has(extension))) {
      const originalPath = file.webkitRelativePath || file.name;
      const selectionKey = `${originalPath}\0${file.size}\0${file.lastModified}`;
      fileHandles.set(selectionKey, file);
      if (existingByKey.has(selectionKey)) {
        // A new picker result refreshes a handle revoked during suspension.
        additions.push(existingByKey.get(selectionKey));
      } else if (!keys.has(selectionKey)) {
        keys.add(selectionKey);
        let path = originalPath;
        let suffix = existing.length + index + 1;
        while (paths.has(path)) path = `selection-${suffix++}/${file.name}`;
        paths.add(path);
        additions.push({
          selectionKey,
          path,
          name: file.name,
          size: file.size,
          type: file.type || 'application/octet-stream',
          lastModified: Number(file.lastModified || 0),
        });
      }
    }
    if ((index + 1) % 500 === 0) {
      onProgress(index + 1, files.length);
      await new Promise(resolve => globalThis.setTimeout(resolve, 0));
    }
  }
  onProgress(files.length, files.length);
  return additions;
}

export function mergePreparedMedia(existing, prepared) {
  const replacements = new Map(prepared.map(item => [item.selectionKey, item]));
  const merged = existing.map(item => {
    const replacement = replacements.get(item.selectionKey);
    replacements.delete(item.selectionKey);
    return replacement || item;
  });
  return [...merged, ...replacements.values()];
}

export function getFileHandle(selectionKey) { return fileHandles.get(selectionKey); }
export function releaseFileHandles() { fileHandles.clear(); }

export function chunkUploadOptions(blob) {
  return { method: 'PUT', headers: { 'Content-Type': 'application/octet-stream' }, body: blob };
}

export function createUploadController() {
  let paused = false;
  let waiters = [];
  return {
    get paused() { return paused; },
    pause() { paused = true; },
    resume() {
      paused = false;
      const pending = waiters;
      waiters = [];
      pending.forEach(resolve => resolve());
    },
    async wait(progress) {
      if (!paused) return;
      progress({
        kind: 'network_sync', client_upload: true, status: 'paused', stage: 'waiting_for_user',
        message: 'Upload paused. The current chunk will finish safely; pending chunks will wait.',
      });
      await new Promise(resolve => waiters.push(resolve));
    },
  };
}

const delay = ms => new Promise(resolve => globalThis.setTimeout(resolve, ms));

export async function waitForServer(maxWaitMs = 60000) {
  const started = Date.now();
  while (Date.now() - started < maxWaitMs) {
    try {
      const response = await fetchWithTimeout('/api/health', {}, 5000);
      if (response.ok) {
        lastServerReachableAt = Date.now();
        return;
      }
    } catch { /* The host is not reachable yet. */ }
    await delay(2000);
  }
  throw new Error('ShutterSync is unreachable. Check that this device is on the same Wi-Fi network.');
}

async function waitForNetwork(progress) {
  if (Date.now() - lastServerReachableAt < 5000) return;
  try {
    const response = await fetchWithTimeout('/api/health', {}, 5000);
    if (response.ok) {
      lastServerReachableAt = Date.now();
      return;
    }
  } catch { /* Verify again after reporting the interrupted connection. */ }
  progress({
    kind: 'network_sync', client_upload: true, status: 'running', stage: 'waiting_for_network',
    message: 'Wi-Fi connection lost. Upload will resume when ShutterSync is reachable.',
  });
  if (globalThis.navigator?.onLine === false && globalThis.window?.addEventListener) {
    await new Promise(resolve => window.addEventListener('online', resolve, { once: true }));
  }
  await waitForServer();
}

async function waitForForeground(progress) {
  if (!globalThis.document?.hidden) return;
  progress({
    kind: 'network_sync', client_upload: true, status: 'running', stage: 'waiting_for_device',
    message: 'Upload paused in the background. Return to ShutterSync to continue.',
  });
  await new Promise(resolve => {
    const visible = () => {
      if (!document.hidden) {
        document.removeEventListener('visibilitychange', visible);
        resolve();
      }
    };
    document.addEventListener('visibilitychange', visible);
  });
  progress({
    kind: 'network_sync', client_upload: true, status: 'running', stage: 'waiting_for_network',
    message: 'Reconnecting to ShutterSync…',
  });
  await delay(1500);
  await waitForServer();
}

export async function validateFileHandle(file) {
  try {
    const probe = await file.slice(0, 1).arrayBuffer();
    if (file.size > 0 && probe.byteLength === 0) {
      throw new Error(`Cannot read "${file.name}". Reselect it and grant photo access.`);
    }
  } catch (error) {
    if (error?.name === 'NotReadableError' || (globalThis.DOMException && error instanceof DOMException)) {
      throw new Error(`"${file.name}" is no longer accessible. Reselect it and grant photo access.`);
    }
    throw error;
  }
}

export function createSpeedTracker(windowMs = 5000) {
  const samples = [];
  return {
    record(bytes) {
      const now = Date.now();
      samples.push({ time: now, bytes });
      while (samples.length > 1 && samples[0].time < now - windowMs) samples.shift();
    },
    speed() {
      if (samples.length < 2) return 0;
      const elapsed = (samples.at(-1).time - samples[0].time) / 1000;
      if (elapsed < 0.5) return 0;
      return Math.max(0, (samples.at(-1).bytes - samples[0].bytes) / elapsed);
    },
    eta(remaining) {
      const speed = this.speed();
      return speed > 0 ? Math.max(0, remaining) / speed : null;
    },
  };
}

function persistUploadSession(sessionId, config, fileCount, total) {
  try {
    sessionStorage.setItem(ACTIVE_UPLOAD_KEY, JSON.stringify({
      sessionId,
      config,
      fileCount,
      total,
      timestamp: Date.now(),
    }));
  } catch { /* Storage can be disabled or full on mobile browsers. */ }
}

export function clearUploadSession() {
  try { sessionStorage.removeItem(ACTIVE_UPLOAD_KEY); } catch { /* unavailable */ }
}

export function getPersistedUploadSession() {
  try {
    const raw = sessionStorage.getItem(ACTIVE_UPLOAD_KEY);
    if (!raw) return null;
    const data = JSON.parse(raw);
    if (!data.sessionId || !data.config || Date.now() - Number(data.timestamp || 0) > ACTIVE_UPLOAD_MAX_AGE) {
      clearUploadSession();
      return null;
    }
    return data;
  } catch {
    clearUploadSession();
    return null;
  }
}

function chunkBytes(remote, index) {
  const offset = index * Number(remote.chunk_size);
  return Math.min(Number(remote.chunk_size), Number(remote.size) - offset);
}

async function confirmChunk(sessionId, fileId, index, query) {
  try {
    const response = await fetchWithTimeout(
      `/api/network-uploads/${sessionId}/files/${fileId}/chunks/${index}?${query}`,
      {},
      15000,
    );
    const received = response.ok && Boolean((await response.json()).received);
    if (received) lastServerReachableAt = Date.now();
    return received;
  } catch {
    return false;
  }
}

async function uploadFile(sessionId, task, query, progress, controller, round) {
  const { remote, file, name, receivedChunks } = task;
  await validateFileHandle(file);
  for (let index = 0; index < Number(remote.chunks); index += 1) {
    if (receivedChunks.has(index)) continue;
    await controller.wait(progress);
    await waitForForeground(progress);
    await waitForNetwork(progress);
    const offset = index * Number(remote.chunk_size);
    const end = Math.min(offset + Number(remote.chunk_size), file.size);
    const blob = file.slice(offset, end);
    progress({
      kind: 'network_sync', client_upload: true, status: 'running',
      stage: round ? 'retrying_uploads' : 'uploading',
      current: task.uploaded(), total: task.total, file: name,
      pending: task.pending(), failed: task.failed(),
      message: `Uploading ${name} · part ${index + 1} of ${remote.chunks}`,
    });
    try {
      const response = await fetchWithTimeout(
        `/api/network-uploads/${sessionId}/files/${remote.id}/chunks/${index}?${query}`,
        chunkUploadOptions(blob),
        5 * 60 * 1000,
      );
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || `Part ${index + 1} failed`);
      lastServerReachableAt = Date.now();
    } catch (error) {
      // A response can disappear after the atomic receipt was published.
      if (!await confirmChunk(sessionId, remote.id, index, query)) throw error;
    }
    receivedChunks.add(index);
    task.acknowledge(blob.size);
  }
}

export async function runDeferredQueue(items, attempt, options = {}) {
  const concurrency = Math.max(1, Number(options.concurrency || 1));
  const maxRounds = Math.max(1, Number(options.maxRounds || 3));
  let pending = items.map((item, order) => ({ item, order, error: null }));
  for (let round = 0; round < maxRounds && pending.length; round += 1) {
    options.onRound?.(round, pending.length);
    const failed = [];
    let cursor = 0;
    async function worker() {
      while (cursor < pending.length) {
        const entry = pending[cursor++];
        try { await attempt(entry.item, round); }
        catch (error) { failed.push({ ...entry, error }); }
      }
    }
    await Promise.all(Array.from({ length: Math.min(concurrency, pending.length) }, worker));
    pending = failed.sort((a, b) => a.order - b.order);
    if (pending.length && round + 1 < maxRounds) {
      const backoff = options.retryDelayMs ?? Math.min(30000, 2000 * 2 ** round);
      if (backoff > 0) await delay(backoff);
      await options.beforeRetry?.(round + 1, pending.length);
    }
  }
  return pending;
}

export async function startDeviceUpload(files, config, onProgress, controller = createUploadController()) {
  const selected = [...files].sort((a, b) => a.path.localeCompare(b.path));
  if (!selected.length) throw new Error('Select at least one photo or video to back up.');
  const resolved = selected.map(item => {
    const file = getFileHandle(item.selectionKey);
    if (!file) throw new Error(`Reselect "${item.name}" so the browser can read it again.`);
    return { ...item, file };
  });
  for (let index = 0; index < resolved.length; index += 1) {
    await validateFileHandle(resolved[index].file);
    if ((index + 1) % 100 === 0) await delay(0);
  }

  const query = new URLSearchParams({
    destination_type: config.destination_type,
    destination_location: config.destination_location,
  });
  await waitForNetwork(onProgress);
  const manifestResponse = await fetchWithTimeout('/api/network-uploads', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      destination_type: config.destination_type,
      destination_location: config.destination_location,
      camera_override: config.camera_override || '',
      files: resolved.map(item => ({
        path: item.path,
        size: item.file.size,
        last_modified: item.file.lastModified,
        mime_type: item.file.type || 'application/octet-stream',
      })),
    }),
  }, 120000);
  const manifest = await manifestResponse.json();
  if (!manifestResponse.ok) throw new Error(manifest.detail || 'Could not prepare device upload');

  const total = resolved.reduce((sum, item) => sum + item.file.size, 0);
  persistUploadSession(manifest.id, config, resolved.length, total);
  let uploaded = 0;
  const transfers = [];
  manifest.files.forEach((remote, fileIndex) => {
    const receivedChunks = new Set(remote.received.map(Number));
    for (const index of receivedChunks) uploaded += chunkBytes(remote, index);
    if (receivedChunks.size < Number(remote.chunks)) {
      transfers.push({ remote, local: resolved[fileIndex], receivedChunks });
    }
  });
  let failedCount = 0;
  let pendingCount = transfers.length;
  const speedTracker = createSpeedTracker();
  speedTracker.record(uploaded);
  const publishProgress = values => {
    speedTracker.record(uploaded);
    const speed = speedTracker.speed();
    onProgress({ ...values, current: uploaded, total, speed, eta: speed ? speedTracker.eta(total - uploaded) : null });
  };
  publishProgress({
    kind: 'network_sync', client_upload: true, status: 'running', stage: 'uploading',
    pending: pendingCount, failed: 0,
  });

  const constrained = globalThis.matchMedia?.('(pointer: coarse)').matches || Number(globalThis.navigator?.deviceMemory || 8) <= 4;
  let wakeLock;
  try { wakeLock = await navigator.wakeLock?.request('screen'); } catch { /* optional */ }
  let remaining;
  try {
    remaining = await runDeferredQueue(transfers, async (transfer, round) => {
      const { remote, local, receivedChunks } = transfer;
      await uploadFile(manifest.id, {
        remote,
        file: local.file,
        name: local.name,
        receivedChunks,
        total,
        uploaded: () => uploaded,
        pending: () => pendingCount,
        failed: () => failedCount,
        acknowledge: bytes => {
          uploaded += bytes;
          publishProgress({
            kind: 'network_sync', client_upload: true, status: 'running', stage: 'uploading',
            file: local.name, pending: pendingCount, failed: failedCount,
          });
        },
      }, query, publishProgress, controller, round);
      pendingCount -= 1;
      failedCount = Math.max(0, failedCount - 1);
      publishProgress({
        kind: 'network_sync', client_upload: true, status: 'running', stage: 'uploading',
        file: local.name, pending: pendingCount, failed: failedCount,
      });
    }, {
      concurrency: constrained ? 1 : 2,
      maxRounds: 6,
      beforeRetry: () => waitForServer(),
      onRound: (round, count) => {
        failedCount = round ? count : 0;
        if (round) publishProgress({
          kind: 'network_sync', client_upload: true, status: 'running', stage: 'retrying_uploads',
          pending: count, failed: count,
          message: `Retrying ${count.toLocaleString()} deferred file${count === 1 ? '' : 's'}…`,
        });
      },
    });
  } finally {
    try { await wakeLock?.release(); } catch { /* optional */ }
  }
  if (remaining.length) {
    const names = remaining.slice(0, 3).map(entry => entry.item.local.name).join(', ');
    throw new Error(`${remaining.length} file${remaining.length === 1 ? '' : 's'} could not be uploaded${names ? `: ${names}` : ''}. Tap Resume Upload after the connection is stable.`);
  }

  onProgress({
    kind: 'network_sync', client_upload: false, status: 'running', stage: 'assembling',
    current: total, total, pending: 0, failed: 0, speed: 0, eta: null,
  });
  let response;
  for (let attempt = 0; attempt < 6; attempt += 1) {
    try {
      response = await fetchWithTimeout(`/api/network-uploads/${manifest.id}/complete`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          destination_type: config.destination_type,
          destination_location: config.destination_location,
          camera_override: config.camera_override || '',
        }),
      }, 60000);
      break;
    } catch (error) {
      if (attempt === 5) throw error;
      await delay(Math.min(30000, 2000 * 2 ** attempt));
      await waitForServer();
    }
  }
  const complete = await response.json();
  if (!response.ok) throw new Error(complete.detail || 'Could not start server backup');
  return {
    jobId: complete.job_id,
    sessionId: manifest.id,
    forget: () => {
      clearUploadSession();
      releaseFileHandles();
    },
  };
}

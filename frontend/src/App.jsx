import { useCallback, useEffect, useRef, useState } from 'react';
import Shell from './components/Shell.jsx';
import Toast from './components/Toast.jsx';
import FolderBrowser from './components/FolderBrowser.jsx';
import AccessInvite from './components/AccessInvite.jsx';
import SyncView from './views/SyncView.jsx';
import GalleryView from './views/GalleryView.jsx';
import ActivityView from './views/ActivityView.jsx';
import SetupView from './views/SetupView.jsx';
import { destinationPayload, fetchWithTimeout, jsonRequest } from './api.js';
import {
  clearUploadSession, createUploadController, getPersistedUploadSession, releaseFileHandles, startDeviceUpload,
} from './lib/deviceUpload.js';

const DEFAULT_DESTINATION = { destination_type: 'local', destination_location: '' };
function storedDestination() { try { return JSON.parse(localStorage.getItem('shuttersyncDestination')) || DEFAULT_DESTINATION; } catch { return DEFAULT_DESTINATION; } }

export default function App() {
  const [view, setView] = useState('sync');
  const [menuOpen, setMenuOpen] = useState(false);
  const [destination, setDestination] = useState(storedDestination);
  const deviceFilesRef = useRef([]);
  const [deviceFileSummary, setDeviceFileSummary] = useState({ count: 0, bytes: 0 });
  const [job, setJob] = useState(null);
  const [browser, setBrowser] = useState(null);
  const [toast, setToast] = useState(null);
  const [inviteOpen, setInviteOpen] = useState(false);
  const [hostAccess, setHostAccess] = useState(null);
  const [configured, setConfigured] = useState(null);
  const toastTimer = useRef();
  const uploadSession = useRef(null);
  const uploadController = useRef(null);
  const lastUploadConfig = useRef(null);

  const setDeviceFiles = useCallback(updater => {
    const previous = deviceFilesRef.current;
    const next = typeof updater === 'function' ? updater(previous) : updater;
    deviceFilesRef.current = next;
    setDeviceFileSummary({
      count: next.length,
      bytes: next.reduce((sum, item) => sum + Number(item.size || 0), 0),
    });
  }, []);

  const notify = useCallback((message, error = false) => {
    window.clearTimeout(toastTimer.current); setToast({ message, error });
    toastTimer.current = window.setTimeout(() => setToast(null), error ? 7000 : 4500);
  }, []);
  useEffect(() => () => window.clearTimeout(toastTimer.current), []);
  useEffect(() => { localStorage.setItem('shuttersyncDestination', JSON.stringify(destination)); }, [destination]);
  useEffect(() => {
    fetchWithTimeout('/api/access/status', {}, 10000)
      .then(response => response.ok ? response.json() : null)
      .then(async status => {
        const host = Boolean(status?.host); setHostAccess(host);
        if (!host) return setConfigured(true);
        const setup = await jsonRequest('/api/setup', 'GET');
        setConfigured(Boolean(setup.configured));
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    const saved = getPersistedUploadSession();
    if (!saved) return undefined;
    lastUploadConfig.current = saved.config;
    const query = new URLSearchParams({
      destination_type: saved.config.destination_type,
      destination_location: saved.config.destination_location,
    });
    let cancelled = false;
    fetchWithTimeout(`/api/network-uploads/${saved.sessionId}?${query}`, {}, 10000)
      .then(async response => {
        const manifest = await response.json();
        if (!response.ok) throw new Error(manifest.detail || 'Upload session was not found');
        if (cancelled || !['uploading', 'queued', 'assembling', 'ready'].includes(manifest.status)) return;
        if (manifest.job_id) {
          try {
            const jobResponse = await fetchWithTimeout(`/api/jobs/${manifest.job_id}`, {}, 10000);
            if (jobResponse.ok) {
              const serverJob = await jobResponse.json();
              if (serverJob.status === 'complete') {
                clearUploadSession();
                return;
              }
              if (!cancelled && !['failed', 'cancelled'].includes(serverJob.status)) {
                uploadSession.current = { forget: () => { clearUploadSession(); releaseFileHandles(); } };
                setJob(serverJob);
                setView('activity');
                return;
              }
            }
          } catch { /* The server may have restarted; completion can be reclaimed. */ }
        }
        const pending = manifest.files.filter(item => item.received.length < Number(item.chunks)).length;
        const receivedBytes = manifest.files.reduce((sum, item) => sum + item.received.reduce((fileSum, index) => {
          const offset = Number(index) * Number(item.chunk_size);
          return fileSum + Math.min(Number(item.chunk_size), Number(item.size) - offset);
        }, 0), 0);
        if (pending === 0) {
          try {
            const completionResponse = await fetchWithTimeout(`/api/network-uploads/${saved.sessionId}/complete`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify(saved.config),
            }, 60000);
            const completion = await completionResponse.json();
            if (completionResponse.ok && !cancelled) {
              uploadSession.current = { forget: () => { clearUploadSession(); releaseFileHandles(); } };
              setJob({ id: completion.job_id, kind: 'network_sync', status: 'running', stage: 'assembling', current: 0, total: 0 });
              setView('activity');
              return;
            }
          } catch { /* Show the resumable state below. */ }
        }
        setJob({
          kind: 'network_sync', client_upload: true, status: 'failed', stage: 'interrupted',
          current: receivedBytes, total: Number(saved.total || 0), pending, failed: pending,
          message: pending
            ? `Found an interrupted upload with ${pending.toLocaleString()} file${pending === 1 ? '' : 's'} pending. Reselect the same media if this page was refreshed, then resume.`
            : 'All media reached the server, but processing needs to be resumed.',
        });
        setView('activity');
      })
      .catch(() => { /* A later upload attempt can rediscover the session server-side. */ });
    return () => { cancelled = true; };
  }, []);

  useEffect(() => {
    if (!job?.id || ['complete', 'failed', 'cancelled'].includes(job.status)) return undefined;
    let cancelled = false; let timer; let failures = 0;
    const poll = async () => {
      try {
        const response = await fetchWithTimeout(`/api/jobs/${job.id}`, {}, 30000);
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || 'Could not read job status');
        if (cancelled) return;
        failures = 0; setJob(data);
        if (!['complete', 'failed', 'cancelled'].includes(data.status)) timer = window.setTimeout(poll, 700);
        else if (data.status === 'complete') {
          uploadSession.current?.forget?.(); uploadSession.current = null; setDeviceFiles([]);
          if (data.kind === 'thumbnails') notify(`Thumbnail batch complete — ${data.result?.complete || 0} generated.`);
          else notify(`Sync complete — ${data.result?.copied || 0} copied, ${data.result?.duplicates || 0} duplicates skipped.`);
        } else if (data.status === 'cancelled') notify('Work cancelled. Completed files remain safely cataloged.');
        else notify(data.error || 'The job needs attention.', true);
      } catch {
        if (cancelled) return;
        failures += 1; if (failures === 1) notify('Connection interrupted. The server job is still running; reconnecting…', true);
        timer = window.setTimeout(poll, Math.min(10000, 1000 * 2 ** Math.min(failures - 1, 4)));
      }
    };
    poll(); return () => { cancelled = true; window.clearTimeout(timer); };
  }, [job?.id, job?.status, notify, setDeviceFiles]);

  const openBrowser = useCallback(options => setBrowser(options), []);
  const closeBrowser = useCallback(() => setBrowser(null), []);
  const chooseFolder = useCallback((value, name) => { browser?.onChoose(value, name); setBrowser(null); }, [browser]);
  const deviceUpload = async config => {
    lastUploadConfig.current = config;
    const controller = createUploadController();
    uploadController.current = controller;
    try {
      const result = await startDeviceUpload(deviceFilesRef.current, config, progress => setJob(current => ({ ...current, ...progress })), controller);
      uploadSession.current = result;
      uploadController.current = null;
      setJob({ id: result.jobId, kind: 'network_sync', status: 'running', stage: 'assembling', current: 0, total: 0 });
    } catch (error) {
      uploadController.current = null;
      throw error;
    }
  };
  const controlDeviceUpload = name => {
    if (name === 'retry') {
      if (!lastUploadConfig.current) return notify('Choose the upload destination again.', true);
      if (!deviceFilesRef.current.length) {
        setView('sync');
        notify('Reselect the same photos or videos, then start or resume the upload.', true);
        return;
      }
      setJob({
        kind: 'network_sync', client_upload: true, status: 'running', stage: 'preparing_upload',
        current: 0, total: deviceFileSummary.bytes, pending: deviceFileSummary.count, failed: 0,
        message: 'Resuming the interrupted upload…',
      });
      deviceUpload(lastUploadConfig.current).catch(error => {
        setJob(current => ({ ...current, status: 'failed', stage: 'failed', error: error.message }));
        notify(error.message, true);
      });
      return;
    }
    const controller = uploadController.current;
    if (!controller) return;
    if (name === 'pause') {
      controller.pause();
      setJob(current => ({ ...current, status: 'paused', stage: 'waiting_for_user', message: 'Pause requested. Pending work will stop after the current part finishes.' }));
    } else {
      controller.resume();
      setJob(current => ({ ...current, status: 'running', stage: 'uploading', message: 'Upload resumed.' }));
    }
  };
  const startThumbnails = useCallback(async assetIds => {
    try {
      const data = await jsonRequest('/api/thumbnails/start', 'POST', destinationPayload(destination, { asset_ids: assetIds || null, limit: 500 }));
      setJob({ id: data.job_id, kind: 'thumbnails', status: 'queued', stage: 'queued' }); setView('activity'); notify('Thumbnail batch started.');
    } catch (error) { notify(error.message, true); }
  }, [destination, notify]);
  if (hostAccess === null || configured === null) return <main className="setup-page"><section className="setup-card"><p>Opening ShutterSync…</p></section></main>;
  if (hostAccess && !configured) return <SetupView onComplete={volumes => {
    setConfigured(true);
    setDestination(current => ({ ...current, destination_location: volumes[0] || '' }));
  }} />;

  return <>
    <Shell view={view} setView={setView} menuOpen={menuOpen} setMenuOpen={setMenuOpen} onInvite={hostAccess ? () => setInviteOpen(true) : null}>
      {view === 'sync' && <SyncView hostAccess={hostAccess} destination={destination} setDestination={setDestination} setView={setView} setJob={setJob} notify={notify} openBrowser={openBrowser} deviceFiles={deviceFilesRef.current} deviceFileSummary={deviceFileSummary} setDeviceFiles={setDeviceFiles} onDeviceUpload={deviceUpload} releaseDeviceFiles={releaseFileHandles} />}
      {view === 'gallery' && <GalleryView destination={destination} setDestination={setDestination} notify={notify} openBrowser={openBrowser} startThumbnails={startThumbnails} />}
      {view === 'activity' && <ActivityView destination={destination} job={job} setJob={setJob} notify={notify} restartThumbnails={() => startThumbnails(null)} controlDeviceUpload={controlDeviceUpload} />}
    </Shell>
    <FolderBrowser browser={browser} onClose={closeBrowser} onChoose={chooseFolder} notify={notify} />
    <AccessInvite open={inviteOpen} onClose={() => setInviteOpen(false)} notify={notify} />
    <Toast toast={toast} dismiss={() => setToast(null)} />
  </>;
}

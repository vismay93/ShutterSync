import { AlertTriangle, CheckCircle2, Clock3, History, Pause, Play, RefreshCw, RotateCcw, StopCircle } from 'lucide-react';
import { useCallback, useEffect, useState } from 'react';
import { destinationQuery, jsonRequest, request } from '../api.js';

const labels = {
  queued: 'Getting things ready', preparing_upload: 'Preparing your device upload', uploading: 'Uploading from this device', retrying_uploads: 'Retrying deferred files', waiting_for_network: 'Waiting for Wi-Fi',
  waiting_for_device: 'Waiting for this device', waiting_for_user: 'Upload paused', interrupted: 'Upload ready to resume', assembling: 'Verifying uploaded files', processing_uploads: 'Finishing uploaded media', metadata: 'Reading metadata',
  copying: 'Organizing your library', waiting_for_destination: 'Waiting for the destination drive', thumbnails: 'Building gallery previews',
  cancelling: 'Stopping safely', cancelled: 'Work cancelled', complete: 'All done', failed: 'Needs attention',
};

export default function ActivityView({ destination, job, setJob, notify, restartThumbnails, controlDeviceUpload }) {
  const [history, setHistory] = useState([]);
  const [loading, setLoading] = useState(false);
  const loadHistory = useCallback(async () => {
    if (!destination.destination_location) return;
    setLoading(true);
    try {
      const data = await request(`/api/activity?${destinationQuery(destination)}`);
      const rows = [
        ...(data.jobs || []).map(item => ({ when: item.updated_at || item.created_at, status: item.status, title: String(item.kind || 'job').replaceAll('_', ' '), detail: item.error || item.stage || '' })),
        ...(data.sync_runs || []).map(item => ({ when: item.finished_at || item.started_at, status: item.status, title: item.source_type === 'device' ? 'device upload' : 'sync', detail: `${Number(item.copied || 0).toLocaleString()} copied · ${Number(item.duplicates || 0).toLocaleString()} duplicates · ${Number(item.failed || 0).toLocaleString()} failed` })),
      ].sort((a, b) => String(b.when || '').localeCompare(String(a.when || ''))).slice(0, 40);
      setHistory(rows);
    } catch (error) { notify(error.message, true); }
    finally { setLoading(false); }
  }, [destination, notify]);
  useEffect(() => { loadHistory(); }, [loadHistory]);
  useEffect(() => {
    if (['complete', 'failed', 'cancelled'].includes(job?.status)) loadHistory();
  }, [job?.id, job?.status, loadHistory]);
  const action = async name => {
    if (job?.client_upload && !job?.id) return controlDeviceUpload(name);
    if (!job?.id) return;
    try { setJob(await jsonRequest(`/api/jobs/${job.id}/${name}`, 'POST')); }
    catch (error) { notify(error.message, true); }
  };
  return <section>
    <div className="section-heading"><div><span className="eyebrow">Live status</span><h2>Work happening now</h2><p>Track file transfer and organization, with safe pause and resume controls.</p></div></div>
    <JobCard job={job} action={action} restartThumbnails={restartThumbnails} />
    <section className="history-card"><header><div><span className="eyebrow">Recent history</span><h3>Previous work</h3></div><button className="button secondary" onClick={loadHistory} disabled={loading}><RefreshCw className={loading ? 'spin' : ''} /> Refresh</button></header>
      <div className="history-list">{history.length ? history.map((item, index) => <article className="history-row" key={`${item.when}-${index}`}><StatusIcon status={item.status} /><div><strong>{item.title}</strong><span>{item.detail}</span></div><time>{formatDate(item.when)}</time></article>) : <div className="empty-state"><History /><strong>No activity recorded</strong><p>Completed syncs will appear here.</p></div>}</div>
    </section>
  </section>;
}

function JobCard({ job, action, restartThumbnails }) {
  if (!job) return <div className="activity-card empty-state"><Clock3 /><strong>No activity running</strong><p>Start a sync and its progress will appear here.</p></div>;
  const total = Number(job.total || job.queued || 0);
  const current = Number(job.current || 0);
  const percent = job.stage === 'complete' ? 100 : total ? Math.round(current / total * 100) : 4;
  const result = job.result;
  const active = ['queued', 'running', 'paused', 'cancelling'].includes(job.status);
  const bytes = ['preparing_upload', 'uploading', 'retrying_uploads', 'waiting_for_network', 'waiting_for_device', 'waiting_for_user', 'interrupted', 'assembling'].includes(job.stage) && job.kind === 'network_sync';
  const message = job.error_type === 'disk_error'
    ? 'A disk error occurred. Check that the destination is connected and has free space, then try again.'
    : job.error || job.message || (job.file ? `Processing ${job.file}` : 'Your originals remain safe while ShutterSync works.');
  return <div className="activity-card progress-panel"><div className="progress-head"><div><span className={`status-pill ${job.status}`}>{job.status}</span><h3>{labels[job.stage] || 'Working on your library'}</h3><p>{message}</p></div><strong>{percent}%</strong></div>
    <div className="progress-track"><i style={{ width: `${percent}%` }} /></div><div className="progress-meta"><span>{bytes ? `${formatBytes(current)} of ${formatBytes(total)}` : `${current.toLocaleString()} of ${total ? total.toLocaleString() : '…'} assets`}</span>{bytes && Number(job.speed || 0) > 0 && <span>{formatBytes(job.speed)}/s</span>}{bytes && job.eta != null && <span>~{formatDuration(job.eta)} remaining</span>}<span>{job.updated_at ? `Updated ${formatDate(job.updated_at)}` : 'In progress'}</span></div>
    {job.client_upload && <div className="result-grid"><div><strong>{Number(job.pending || 0).toLocaleString()}</strong><span>Pending</span></div><div><strong>{Number(job.failed || 0).toLocaleString()}</strong><span>Deferred</span></div></div>}
    {result && <div className="result-grid">{(job.kind === 'thumbnails' ? [['Queued', result.total], ['Generated', result.complete], ['Failed', result.failed]] : [['Discovered', result.discovered], ['Copied', result.copied], ['Duplicates', result.duplicates], ['Failed', result.failed]]).map(([label, value]) => <div key={label}><strong>{Number(value || 0).toLocaleString()}</strong><span>{label}</span></div>)}</div>}
    {active && job.client_upload && !job.id && <div className="job-controls">{job.status === 'paused' ? <button className="button secondary" onClick={() => action('resume')}><Play /> Resume upload</button> : <button className="button secondary" onClick={() => action('pause')}><Pause /> Pause after current part</button>}</div>}
    {active && job.id && <div className="job-controls">{job.status === 'paused' ? <button className="button secondary" onClick={() => action('resume')}><Play /> Resume</button> : <button className="button secondary" disabled={job.status === 'cancelling'} onClick={() => action('pause')}><Pause /> Pause</button>}<button className="button danger" disabled={job.status === 'cancelling'} onClick={() => action('cancel')}><StopCircle /> {job.status === 'cancelling' ? 'Stopping…' : 'Cancel'}</button></div>}
    {!active && job.kind === 'thumbnails' && <div className="job-controls"><button className="button secondary" onClick={restartThumbnails}><RotateCcw /> Restart thumbnails</button></div>}
    {!active && job.status === 'failed' && job.client_upload && <div className="job-controls"><button className="button primary" onClick={() => action('retry')}><RotateCcw /> Resume upload</button></div>}
  </div>;
}

function StatusIcon({ status }) {
  if (status === 'complete') return <CheckCircle2 className="status-icon complete" />;
  if (['failed', 'cancelled'].includes(status)) return <AlertTriangle className="status-icon failed" />;
  return <Clock3 className="status-icon running" />;
}
function formatDate(value) { return value ? new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(value)) : '—'; }
function formatBytes(bytes) { if (!bytes) return '0 B'; const units = ['B', 'KB', 'MB', 'GB', 'TB']; const p = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), 4); return `${(bytes / 1024 ** p).toFixed(p ? 1 : 0)} ${units[p]}`; }
function formatDuration(seconds) { if (seconds < 60) return `${Math.max(1, Math.round(seconds))}s`; if (seconds < 3600) return `${Math.round(seconds / 60)}m`; const hours = Math.floor(seconds / 3600); const minutes = Math.round((seconds % 3600) / 60); return `${hours}h ${minutes}m`; }

import { ArrowRight, ChevronDown, Folder, HardDrive, ImagePlus, Laptop, SlidersHorizontal, Sparkles, Upload, X } from 'lucide-react';
import { useState } from 'react';
import { jsonRequest } from '../api.js';
import { syncSourceForHostAccess } from '../lib/accessRole.js';
import { mergePreparedMedia, prepareMediaFiles } from '../lib/deviceUpload.js';

const hostSourceOptions = [['local', 'Local folder', Folder]];
const lanSourceOptions = [['device', 'This device', Laptop]];
const destinationOptions = [['local', 'Folder or mounted volume', HardDrive]];

function Segmented({ value, onChange, options, label }) {
  return <div className="segmented" role="radiogroup" aria-label={label}>{options.map(([key, text, Icon]) => <button type="button" key={key} className={value === key ? 'active' : ''} onClick={() => onChange(key)}><Icon />{text}</button>)}</div>;
}

export default function SyncView({ hostAccess, destination, setDestination, setView, setJob, notify, openBrowser, deviceFiles, deviceFileSummary, setDeviceFiles, onDeviceUpload, releaseDeviceFiles }) {
  const sourceType = syncSourceForHostAccess(hostAccess);
  const sourceOptions = hostAccess === true ? hostSourceOptions : hostAccess === false ? lanSourceOptions : [];
  const [sourceLocation, setSourceLocation] = useState('');
  const [cameraOverride, setCameraOverride] = useState('');
  const [advanced, setAdvanced] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [selectionProgress, setSelectionProgress] = useState(null);

  const bytes = deviceFileSummary.bytes;
  const addFiles = async list => {
    setSelectionProgress({ current: 0, total: list.length });
    const additions = await prepareMediaFiles(list, deviceFiles, (current, total) => setSelectionProgress({ current, total }));
    setDeviceFiles(current => mergePreparedMedia(current, additions));
    setSelectionProgress(null);
    if (!additions.length) notify(deviceFiles.length ? 'No new supported media was added.' : 'No supported photos or videos were found.', true);
  };
  const submit = async event => {
    event.preventDefault();
    if (!sourceType) return notify('Device access is still being verified. Try again in a moment.', true);
    const config = { source_type: sourceType, source_location: sourceLocation, ...destination, camera_override: cameraOverride };
    if (sourceType !== 'device' && !sourceLocation.trim()) return notify('Choose a source folder first.', true);
    if (sourceType === 'device' && !deviceFileSummary.count) return notify('Select at least one non-empty photo or video first.', true);
    if (!destination.destination_location.trim()) return notify('Choose a destination folder first.', true);
    setSubmitting(true);
    try {
      localStorage.setItem('shuttersyncDestination', JSON.stringify(destination));
      if (sourceType === 'device') {
        setJob({ kind: 'network_sync', client_upload: true, status: 'running', stage: 'preparing_upload', current: 0, total: bytes, pending: deviceFiles.length, failed: 0, message: 'Preparing the selected media for upload…' });
        setView('activity');
        await onDeviceUpload(config);
        notify('Upload complete. The server is organizing and verifying your backup.');
      } else {
        const data = await jsonRequest('/api/sync', 'POST', config);
        setJob({ id: data.job_id, status: 'queued', stage: 'queued', current: 0, total: 0 });
        notify('Sync started. Follow its progress in Activity.');
      }
      setView('activity');
    } catch (error) {
      if (sourceType === 'device') setJob(current => ({ ...current, status: 'failed', stage: 'failed', error: error.message }));
      notify(error.message, true);
    }
    finally { setSubmitting(false); }
  };
  return <section className="sync-view">
    <div className="hero-copy"><div><span className="kicker"><Sparkles /> Private photo organization</span><h2>Bring every memory<br /><em>into focus.</em></h2><p>Move photos and videos into a clean, searchable archive—with metadata preserved and duplicates left behind.</p></div><div className="hero-stat"><strong>MD5</strong><span>Bit-for-bit duplicate detection</span></div></div>
    <form onSubmit={submit}>
      <section className="route-card">
        <div className="route-column"><div className="step-title"><span>1</span><div><h3>Choose a source</h3><p>Where your originals live</p></div></div>
          {sourceType ? <Segmented label="Source type" value={sourceType} onChange={() => {}} options={sourceOptions} /> : <div className="device-panel"><div className="selection-summary"><div><strong>Checking device access…</strong><span>Your permitted source will appear here.</span></div></div></div>}
          {sourceType === 'device' ? <div className="device-panel">
            <div className="device-actions"><label className={`button secondary ${selectionProgress ? 'disabled' : ''}`}><Folder /> Add folder<input type="file" hidden disabled={Boolean(selectionProgress)} multiple webkitdirectory="" directory="" accept="image/*,video/*,.arw,.nef,.dng,.heic,.heif,.hif" onChange={async event => { const input = event.currentTarget; await addFiles(input.files); input.value = ''; }} /></label><label className={`button secondary ${selectionProgress ? 'disabled' : ''}`}><ImagePlus /> Add media<input type="file" hidden disabled={Boolean(selectionProgress)} multiple accept="image/*,video/*,.arw,.nef,.dng,.heic,.heif,.hif" onChange={async event => { const input = event.currentTarget; await addFiles(input.files); input.value = ''; }} /></label></div>
            <div className="selection-summary"><div><strong>{selectionProgress ? `Reading file list… ${selectionProgress.current.toLocaleString()} / ${selectionProgress.total.toLocaleString()}` : `${deviceFileSummary.count.toLocaleString()} selected`}</strong><span>{selectionProgress ? 'No photo content is decoded on this device' : formatBytes(bytes)}</span></div>{deviceFileSummary.count > 0 && !selectionProgress && <button type="button" className="icon-button" onClick={() => { releaseDeviceFiles(); setDeviceFiles([]); }} aria-label="Clear selected files"><X /></button>}</div>
          </div> : sourceType === 'local' ? <label className="field"><span>Folder path</span><div className="input-action"><input value={sourceLocation} onChange={event => setSourceLocation(event.target.value)} placeholder="/path/to/imports" /><button type="button" className="button secondary" onClick={() => openBrowser({ onChoose: setSourceLocation })}>Browse</button></div></label> : null}
        </div>
        <div className="route-arrow"><ArrowRight /></div>
        <div className="route-column"><div className="step-title"><span>2</span><div><h3>Choose a destination</h3><p>Where your organized library belongs</p></div></div>
          <Segmented label="Destination type" value={destination.destination_type} onChange={value => setDestination(current => ({ ...current, destination_type: value }))} options={destinationOptions} />
          <label className="field"><span>Folder path</span><div className="input-action"><input value={destination.destination_location} onChange={event => setDestination(current => ({ ...current, destination_location: event.target.value }))} placeholder="/path/to/photo-archive" /><button type="button" className="button secondary" onClick={() => openBrowser({ onChoose: value => setDestination(current => ({ ...current, destination_location: value })) })}>Browse</button></div></label>
        </div>
      </section>
      <section className="options-card"><button className="options-heading" type="button" onClick={() => setAdvanced(!advanced)} aria-expanded={advanced}><span><SlidersHorizontal /><span><strong>Fine-tune organization</strong><small>Optional details for this sync</small></span></span><ChevronDown className={advanced ? 'rotated' : ''} /></button>
        {advanced && <div className="options-body"><label className="field"><span>Camera override <i>optional</i></span><input value={cameraOverride} onChange={event => setCameraOverride(event.target.value)} placeholder="Auto-detect from EXIF" /><small>Leave blank to use the camera make and model.</small></label></div>}
      </section>
      <div className="organize-preview"><div><Upload /><div><strong>Your organization recipe</strong><p><span>Month</span><b>/</b><span>Day</span><b>/</b><span>Camera</span><b>/</b><span>Original filename</span></p></div></div><button className="button primary large" disabled={!sourceType || submitting || Boolean(selectionProgress)}><span>{selectionProgress ? 'Reading selection…' : submitting ? 'Preparing…' : 'Start sync'}</span><ArrowRight /></button></div>
    </form>
  </section>;
}

function formatBytes(bytes) {
  if (!bytes) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  const power = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  return `${(bytes / 1024 ** power).toFixed(power ? 1 : 0)} ${units[power]}`;
}

import { HardDrive, ShieldCheck } from 'lucide-react';
import { useState } from 'react';
import { jsonRequest } from '../api.js';

export default function SetupView({ onComplete }) {
  const [value, setValue] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  const submit = async event => {
    event.preventDefault();
    const volumes = value.split('\n').map(item => item.trim()).filter(Boolean);
    if (!volumes.length) return setError('Add at least one folder or mounted volume.');
    setSaving(true); setError('');
    try {
      const result = await jsonRequest('/api/setup', 'POST', { volumes });
      onComplete(result.volumes);
    } catch (caught) { setError(caught.message); }
    finally { setSaving(false); }
  };

  return <main className="setup-page">
    <section className="setup-card">
      <span className="feature-icon"><HardDrive /></span>
      <span className="eyebrow">Welcome to ShutterSync</span>
      <h1>Choose where ShutterSync can work</h1>
      <p>Add the folders or mounted volumes you want to use for imports and backups. This allowlist stays on this computer in a private <code>.env</code> file.</p>
      <form onSubmit={submit}>
        <label className="field"><span>Allowed folders and volumes</span><textarea rows="5" value={value} onChange={event => setValue(event.target.value)} placeholder={'/path/to/photos\n/mnt/photo-nas'} autoFocus /><small>Enter one absolute path per line. Internal drives, external disks, and mounted NAS folders are supported.</small></label>
        {error && <p className="setup-error" role="alert">{error}</p>}
        <div className="setup-privacy"><ShieldCheck /><span>Paths are saved locally and never committed to the repository.</span></div>
        <button className="button primary large" disabled={saving}>{saving ? 'Saving…' : 'Save and open ShutterSync'}</button>
      </form>
    </section>
  </main>;
}

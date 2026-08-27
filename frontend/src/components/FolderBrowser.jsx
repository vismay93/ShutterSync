import { ChevronLeft, Folder, FolderOpen } from 'lucide-react';
import { useCallback, useEffect, useState } from 'react';
import Modal from './Modal.jsx';
import { request } from '../api.js';

export default function FolderBrowser({ browser, onClose, onChoose, notify }) {
  const [current, setCurrent] = useState(null);
  const [selected, setSelected] = useState(null);
  const [loading, setLoading] = useState(false);

  const browse = useCallback(async (path = '', name = '') => {
    setLoading(true);
    try {
      const data = await request(`/api/browse?path=${encodeURIComponent(path)}`);
      setCurrent(data);
      setSelected(null);
    } catch (error) { notify(error.message, true); }
    finally { setLoading(false); }
  }, [browser, notify]);

  useEffect(() => { if (browser) browse(''); }, [browser, browse]);
  const folders = current?.folders || [];
  return <Modal open={Boolean(browser)} onClose={onClose} eyebrow="Select folder" title={current?.path || 'Choose a location'} className="folder-modal">
    <div className="folder-list">
      {loading ? <div className="loading-row">Loading folders…</div> : folders.length ? folders.map(folder => {
        const value = folder.path;
        return <button key={value} className={selected?.value === value ? 'selected' : ''} onClick={() => setSelected({ value, name: folder.name })} onDoubleClick={() => browse(value, folder.name)}>
          <Folder /><span>{folder.name}</span>
        </button>;
      }) : <div className="empty-inline">No child folders</div>}
    </div>
    <footer className="modal-actions">
      <button className="button secondary" disabled={!current?.parent} onClick={() => browse(current?.parent || '')}><ChevronLeft /> Up</button>
      <button className="button primary" onClick={() => {
        const value = selected?.value || current?.path;
        if (value && value !== 'Allowed locations') onChoose(value, selected?.name || current?.path);
      }}><FolderOpen /> Choose folder</button>
    </footer>
  </Modal>;
}

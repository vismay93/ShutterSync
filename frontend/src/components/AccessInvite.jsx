import { Check, Copy, QrCode, RefreshCw, X } from 'lucide-react';
import QRCode from 'qrcode';
import { useCallback, useEffect, useState } from 'react';
import { jsonRequest } from '../api.js';

export default function AccessInvite({ open, onClose, notify }) {
  const [invite, setInvite] = useState(null);
  const [qr, setQr] = useState('');
  const [loading, setLoading] = useState(false);

  const create = useCallback(async () => {
    setLoading(true);
    try {
      const next = await jsonRequest('/api/access/invite', 'POST');
      const image = await QRCode.toDataURL(next.url, {
        width: 320, margin: 2,
        color: { dark: '#163f33', light: '#ffffffff' },
        errorCorrectionLevel: 'M',
      });
      setInvite(next);
      setQr(image);
    } catch (error) {
      notify(error.message, true);
    } finally {
      setLoading(false);
    }
  }, [notify]);

  useEffect(() => {
    if (open) create();
    else { setInvite(null); setQr(''); }
  }, [open, create]);

  if (!open) return null;
  const copy = async () => {
    try { await navigator.clipboard.writeText(invite.url); notify('Invitation link copied.'); }
    catch { notify('Could not copy the invitation link.', true); }
  };
  return <div className="modal-backdrop" role="presentation" onMouseDown={event => { if (event.target === event.currentTarget) onClose(); }}>
    <section className="modal access-invite" role="dialog" aria-modal="true" aria-labelledby="access-invite-title">
      <header className="modal-head"><div><span className="eyebrow">Secure local access</span><h2 id="access-invite-title">Connect a mobile device</h2></div><button className="icon-button" onClick={onClose} aria-label="Close invitation"><X /></button></header>
      <div className="modal-body access-invite-body">
        <p>Scan this QR code with the mobile camera. It opens ShutterSync on this local network and creates a private browser session.</p>
        <div className="qr-frame">{qr ? <img src={qr} alt="QR code containing the local ShutterSync invitation" /> : <QrCode className={loading ? 'pulse' : ''} />}</div>
        {invite && <>
          <div className="invite-validity"><Check /><span><strong>Valid for 12 hours</strong><small>The link can be claimed once. The resulting browser session expires at {new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(invite.expires_at))}.</small></span></div>
          <div className="invite-url"><code>{invite.url}</code><button className="icon-button" onClick={copy} aria-label="Copy invitation link"><Copy /></button></div>
        </>}
      </div>
      <footer className="modal-actions"><small>Both devices must be connected to the same trusted local network.</small><button className="button secondary" onClick={create} disabled={loading}><RefreshCw className={loading ? 'spin' : ''} /> New code</button></footer>
    </section>
  </div>;
}

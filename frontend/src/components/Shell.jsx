import { Activity, Images, Menu, QrCode, RefreshCw, ShieldCheck, X } from 'lucide-react';

const items = [
  ['sync', 'Sync', RefreshCw],
  ['gallery', 'Gallery', Images],
  ['activity', 'Activity', Activity],
];

const titles = {
  sync: ['Photo library', 'Create a sync'],
  gallery: ['Your archive', 'Your gallery'],
  activity: ['Live status', 'Sync activity'],
};

export default function Shell({ view, setView, menuOpen, setMenuOpen, onInvite, children }) {
  const [eyebrow, title] = titles[view];
  const navigate = next => { setView(next); setMenuOpen(false); };
  return <div className="app-shell">
    <aside className={`sidebar ${menuOpen ? 'open' : ''}`}>
      <div className="brand"><span className="brand-mark"><i /><i /><i /><i /></span><span>ShutterSync</span></div>
      <button className="drawer-close icon-button" onClick={() => setMenuOpen(false)} aria-label="Close navigation"><X /></button>
      <nav aria-label="Primary navigation">
        {items.map(([key, label, Icon]) => <button key={key} className={`nav-item ${view === key ? 'active' : ''}`} onClick={() => navigate(key)}>
          <Icon /><span>{label}</span>
        </button>)}
      </nav>
      <div className="sidebar-foot">
        <div className="privacy-note"><ShieldCheck /><div><strong>Local & private</strong><small>Your files stay under your control</small></div></div>
        <span>ShutterSync v1.0.0</span>
      </div>
    </aside>
    {menuOpen && <button className="drawer-scrim" onClick={() => setMenuOpen(false)} aria-label="Close navigation" />}
    <main className="main-content">
      <header className="topbar">
        <button className="menu-button icon-button" onClick={() => setMenuOpen(true)} aria-label="Open navigation"><Menu /></button>
        <div><span className="eyebrow">{eyebrow}</span><h1>{title}</h1></div>
        <div className="topbar-status">{onInvite && <button className="button secondary invite-button" onClick={onInvite}><QrCode /> Connect mobile</button>}<span className="status-dot" /><span>Ready</span><span className="avatar">SS</span></div>
      </header>
      <div className="view-wrap">{children}</div>
    </main>
  </div>;
}

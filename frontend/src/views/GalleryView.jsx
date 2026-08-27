import { Archive, ArrowDown, ArrowLeft, CalendarDays, Camera, Check, ChevronDown, ChevronUp, FolderOpen, Image, ImagePlus, Images, Maximize2, MoveRight, RefreshCw, Search, Share2, Video, X } from 'lucide-react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { destinationPayload, destinationQuery, jsonRequest, request } from '../api.js';
import { galleryDatePreset, galleryDateRange } from '../lib/galleryDate.js';
import { mergeSections } from '../lib/galleryWindow.js';
import { setAssetSelection } from '../lib/gallerySelection.js';
import Modal from '../components/Modal.jsx';

const BATCH = 120;
const WINDOW = 600;

export default function GalleryView({ destination, setDestination, openBrowser, notify, startThumbnails }) {
  const [openSource, setOpenSource] = useState(true);
  const [draft, setDraft] = useState(destination);
  const [recent, setRecent] = useState(() => readRecent());
  const [data, setData] = useState({ summary: {}, sections: [], cameras: [], has_more: false, next_offset: 0 });
  const [filters, setFilters] = useState({ query: '', media_kind: '', archived: false, cameras: [], from: '', to: '' });
  const [selected, setSelected] = useState(new Set());
  const [collapsed, setCollapsed] = useState(new Set());
  const [zoom, setZoom] = useState(() => Number(localStorage.getItem('shuttersyncThumbnailZoom') || 175));
  const [loading, setLoading] = useState(false);
  const [suggestions, setSuggestions] = useState([]);
  const [modal, setModal] = useState(null);
  const [lightboxId, setLightboxId] = useState(null);
  const [dragging, setDragging] = useState(false);
  const dragSelection = useRef(null);
  const suppressOpenUntil = useRef(0);

  const activeDestination = destination.destination_location ? destination : null;
  const load = useCallback(async (offset = 0, append = false) => {
    if (!destination.destination_location) return;
    setLoading(true);
    try {
      const range = galleryDateRange(filters.from, filters.to);
      const params = destinationQuery(destination);
      params.set('query', filters.query); params.set('media_kind', filters.media_kind); params.set('archived', String(filters.archived));
      params.set('date_from', range.date_from); params.set('date_to', range.date_to); params.set('limit', String(BATCH)); params.set('offset', String(offset));
      filters.cameras.forEach(camera => params.append('camera', camera));
      const incoming = await request(`/api/gallery?${params}`);
      setData(current => ({ ...incoming, sections: mergeSections(current.sections, incoming.sections || [], WINDOW, !append).sections }));
      if (!append) setSelected(new Set());
      setOpenSource(false);
    } catch (error) { notify(error.message, true); }
    finally { setLoading(false); }
  }, [destination, filters, notify]);
  const loadSuggestions = useCallback(async () => {
    if (!destination.destination_location) return;
    try { setSuggestions((await request(`/api/event-suggestions?${destinationQuery(destination)}`)).suggestions || []); }
    catch (error) { notify(error.message, true); }
  }, [destination, notify]);
  useEffect(() => { localStorage.setItem('shuttersyncThumbnailZoom', String(zoom)); }, [zoom]);

  const assets = useMemo(() => data.sections.flatMap(section => section.assets), [data.sections]);
  const openDestination = () => {
    if (!draft.destination_location.trim()) return notify('Choose a gallery destination first.', true);
    setDestination(draft); rememberRecent(draft); setRecent(readRecent());
    window.setTimeout(() => { /* state updates before load via effect below */ }, 0);
  };
  useEffect(() => { if (destination.destination_location) { setDraft(destination); load(0); loadSuggestions(); } }, [destination]);
  const toggleAsset = id => setSelected(current => { const next = new Set(current); next.has(id) ? next.delete(id) : next.add(id); return next; });
  const applyDragTarget = useCallback(id => {
    const drag = dragSelection.current;
    id = Number(id);
    if (!drag || !Number.isFinite(id) || drag.visited.has(id)) return;
    drag.visited.add(id);
    setSelected(current => setAssetSelection(current, id, drag.shouldSelect));
  }, []);
  const startDragSelection = useCallback((event, id) => {
    if (event.button !== 0 || event.pointerType === 'touch' || event.target.closest('.tile-check')) return;
    dragSelection.current = {
      pointerId: event.pointerId, startX: event.clientX, startY: event.clientY,
      startId: Number(id), shouldSelect: !selected.has(Number(id)), active: false, visited: new Set(),
    };
  }, [selected]);
  const moveDragSelection = useCallback(event => {
    const drag = dragSelection.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    if (!drag.active && Math.hypot(event.clientX - drag.startX, event.clientY - drag.startY) < 7) return;
    if (!drag.active) {
      drag.active = true;
      // Capturing on pointer-down retargets an ordinary click from the media
      // button to the tile, so capture only after this becomes a real drag.
      event.currentTarget.setPointerCapture?.(event.pointerId);
      setDragging(true);
      applyDragTarget(drag.startId);
    }
    event.preventDefault();
    const tile = document.elementFromPoint(event.clientX, event.clientY)?.closest('[data-asset-id]');
    if (tile) applyDragTarget(tile.dataset.assetId);
  }, [applyDragTarget]);
  const finishDragSelection = useCallback(event => {
    const drag = dragSelection.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    if (drag.active) suppressOpenUntil.current = Date.now() + 350;
    dragSelection.current = null;
    setDragging(false);
  }, []);
  const openAsset = useCallback(id => {
    if (Date.now() >= suppressOpenUntil.current) setLightboxId(Number(id));
  }, []);
  const toggleSection = section => setSelected(current => {
    const next = new Set(current); const ids = section.assets.map(asset => Number(asset.id));
    const all = ids.every(id => next.has(id)); ids.forEach(id => all ? next.delete(id) : next.add(id)); return next;
  });
  const actionComplete = async message => { setModal(null); setSelected(new Set()); await load(0); await loadSuggestions(); notify(message); };
  const createEvent = async name => {
    try { await jsonRequest('/api/events', 'POST', destinationPayload(destination, { name, asset_ids: [...selected] })); await actionComplete('Event created.'); }
    catch (error) { notify(error.message, true); }
  };
  const moveToEvent = async eventId => {
    try { await jsonRequest(`/api/events/${encodeURIComponent(eventId)}/assets`, 'POST', destinationPayload(destination, { asset_ids: [...selected] })); await actionComplete('Photos moved to the event.'); }
    catch (error) { notify(error.message, true); }
  };
  return <section className={`gallery-view ${dragging ? 'drag-selecting' : ''}`}>
    <div className="section-heading gallery-heading"><div><span className="eyebrow">Your archive</span><h2>Photo gallery</h2><p>Browse memories by month and virtual event.</p></div><div className="heading-actions"><button className="button secondary" onClick={() => setOpenSource(!openSource)}><FolderOpen /> Catalog</button><button className="button secondary" onClick={() => load(0)} disabled={!activeDestination || loading}><RefreshCw className={loading ? 'spin' : ''} /> Refresh</button></div></div>
    {openSource && <section className="source-card"><div><span className="feature-icon"><FolderOpen /></span><div><h3>Choose a catalog</h3><p>Open a recent folder or mounted-volume destination.</p></div></div><div className="source-grid"><label className="field"><span>Recent destinations</span><select value="" onChange={event => { const item = recent.find(value => destinationKey(value) === event.target.value); if (item) setDraft(item); }}><option value="">Choose recent…</option>{recent.map(item => <option key={destinationKey(item)} value={destinationKey(item)}>{item.destination_location}</option>)}</select></label><label className="field source-location"><span>Destination</span><div className="input-action"><input value={draft.destination_location} onChange={event => setDraft(current => ({ ...current, destination_location: event.target.value }))} placeholder="/path/to/photo-archive" /><button type="button" className="button secondary" onClick={() => openBrowser({ onChoose: value => setDraft(current => ({ ...current, destination_location: value })) })}>Browse</button></div></label><button className="button primary" onClick={openDestination}>Open gallery</button></div></section>}
    <div className="stats-grid"><Metric icon={Images} label="Total assets" value={data.summary?.files} detail="Photos & videos" /><Metric icon={Image} label="Archive size" value={formatBytes(data.summary?.bytes)} detail="Deduplicated storage" /><Metric icon={RefreshCw} label="Sync runs" value={data.summary?.runs} detail="Completed and attempted" /></div>
    {suggestions.length > 0 && <section className="suggestions-panel"><header><div><span className="eyebrow">Suggested events</span><h3>Review detected moments</h3></div><span className="count-pill">{suggestions.length}</span></header><div className="suggestion-list">{suggestions.map(item => <button key={item.id} onClick={() => setModal({ type: 'suggestion', item })}><CalendarDays /><span><strong>{item.proposed_name || item.name || 'New event'}</strong><small>{item.start_date} — {item.end_date} · {(item.assets || []).length || item.asset_count || 0} photos</small></span><ArrowDown /></button>)}</div></section>}
    <form className="gallery-toolbar" onSubmit={event => { event.preventDefault(); load(0); }}><label className="search-field"><Search /><input value={filters.query} onChange={event => setFilters(current => ({ ...current, query: event.target.value }))} placeholder="Search photos, cameras, or events" /></label><select aria-label="File type" value={filters.media_kind} onChange={event => setFilters(current => ({ ...current, media_kind: event.target.value }))}><option value="">All files</option><option value="raw">RAW originals</option><option value="processed">Processed images</option><option value="video">Videos</option></select><CameraFilter cameras={data.cameras || []} selected={filters.cameras} setSelected={cameras => setFilters(current => ({ ...current, cameras }))} /><DateFilter filters={filters} setFilters={setFilters} notify={notify} /><label className="archive-toggle"><input type="checkbox" checked={filters.archived} onChange={event => setFilters(current => ({ ...current, archived: event.target.checked }))} /> Archived</label><button className="button primary" type="submit">Search</button></form>
    <div className="gallery-subbar"><span>{destination.destination_location ? 'Local catalog' : 'Choose a catalog first'}</span><label>Density <input type="range" min="110" max="240" value={zoom} onChange={event => setZoom(Number(event.target.value))} /></label></div>
    {selected.size > 0 && <div className="selection-bar"><div><Check /><strong>{selected.size.toLocaleString()} selected</strong><button className="text-button" onClick={() => setSelected(new Set())}>Clear</button></div><div><button className="button secondary" onClick={() => setModal({ type: 'create' })}><ImagePlus /> Create event</button><button className="button secondary" onClick={() => setModal({ type: 'move' })}><MoveRight /> Move to event</button><button className="button secondary icon-only" title="Generate thumbnails" onClick={() => startThumbnails([...selected])}><Images /></button></div></div>}
    <div className="gallery-content">{loading && !assets.length ? <div className="empty-state"><RefreshCw className="spin" /><strong>Opening your gallery…</strong></div> : !assets.length ? <div className="empty-state"><Images /><strong>No photos found</strong><p>{activeDestination ? 'Try changing the current filters.' : 'Choose a destination to see your memories.'}</p></div> : data.sections.map(section => <GallerySection key={section.id} section={section} destination={destination} selected={selected} collapsed={collapsed.has(section.id)} zoom={zoom} toggleAsset={toggleAsset} toggleSection={toggleSection} toggleCollapsed={() => setCollapsed(current => { const next = new Set(current); next.has(section.id) ? next.delete(section.id) : next.add(section.id); return next; })} openLightbox={openAsset} startDragSelection={startDragSelection} moveDragSelection={moveDragSelection} finishDragSelection={finishDragSelection} rename={async name => { try { await jsonRequest(`/api/events/${section.event_id}`, 'PATCH', destinationPayload(destination, { name })); await load(0); notify('Event renamed.'); } catch (error) { notify(error.message, true); } }} />)}</div>
    {data.has_more && <div className="load-more"><button className="button secondary" disabled={loading} onClick={() => load(data.next_offset, true)}>{loading ? 'Loading…' : 'Load older photos'} <ArrowDown /></button></div>}
    <EventModal modal={modal} destination={destination} selected={selected} onClose={() => setModal(null)} createEvent={createEvent} moveToEvent={moveToEvent} notify={notify} complete={actionComplete} />
    <Lightbox assetId={lightboxId} assets={assets} destination={destination} onClose={() => setLightboxId(null)} onNavigate={setLightboxId} notify={notify} refresh={() => load(0)} onMove={id => { setLightboxId(null); setSelected(new Set([id])); setModal({ type: 'move' }); }} />
  </section>;
}

function GallerySection({ section, destination, selected, collapsed, zoom, toggleAsset, toggleSection, toggleCollapsed, openLightbox, startDragSelection, moveDragSelection, finishDragSelection, rename }) {
  const all = section.assets.every(asset => selected.has(Number(asset.id)));
  const renameEvent = () => { const value = window.prompt('Event name', section.title); if (value?.trim() && value.trim() !== section.title) rename(value.trim()); };
  return <section className="gallery-section"><header><div><button className={`section-check ${all ? 'checked' : ''}`} onClick={() => toggleSection(section)} aria-label={all ? 'Clear section selection' : 'Select section'}>{all && <Check />}</button><div><div className="section-title-row"><h3>{section.title}</h3>{section.kind === 'event' && <button className="text-button" onClick={renameEvent}>Rename</button>}</div><span>{section.date_label} · {section.assets.length.toLocaleString()} items</span></div></div><button className="icon-button" onClick={toggleCollapsed} aria-label={collapsed ? 'Expand section' : 'Collapse section'}>{collapsed ? <ChevronDown /> : <ChevronUp />}</button></header>{!collapsed && <div className="gallery-grid" style={{ '--tile-size': `${zoom}px` }}>{section.assets.map(asset => <GalleryTile key={asset.id} asset={asset} destination={destination} selected={selected.has(Number(asset.id))} toggle={() => toggleAsset(Number(asset.id))} open={() => openLightbox(Number(asset.id))} onPointerDown={event => startDragSelection(event, asset.id)} onPointerMove={moveDragSelection} onPointerUp={finishDragSelection} onPointerCancel={finishDragSelection} />)}</div>}</section>;
}

function GalleryTile({ asset, destination, selected, toggle, open, onPointerDown, onPointerMove, onPointerUp, onPointerCancel }) {
  const thumbnail = asset.thumbnail_path ? assetUrl(asset.id, 'thumbnail', destination) : null;
  return <article className={`gallery-tile ${selected ? 'selected' : ''}`} data-asset-id={asset.id} onPointerDown={onPointerDown} onPointerMove={onPointerMove} onPointerUp={onPointerUp} onPointerCancel={onPointerCancel}><button className="tile-media" onClick={open} aria-label={`Open ${asset.file_name || 'photo'}`}>{thumbnail ? <img src={thumbnail} alt="" loading="lazy" draggable="false" /> : <span className="media-placeholder">{String(asset.mime_type || '').startsWith('video') ? <Video /> : <Image />}</span>}<span className="tile-overlay"><Maximize2 /></span>{String(asset.mime_type || '').startsWith('video') && <span className="video-badge"><Video /></span>}</button><button className="tile-check" onClick={event => { event.stopPropagation(); toggle(); }} aria-label={selected ? 'Deselect photo' : 'Select photo'}>{selected && <Check />}</button></article>;
}

function CameraFilter({ cameras, selected, setSelected }) {
  const [open, setOpen] = useState(false);
  return <div className="popover"><button type="button" className="popover-toggle" onClick={() => setOpen(!open)}><Camera />{selected.length ? `${selected.length} cameras` : 'All cameras'}<ChevronDown /></button>{open && <div className="popover-panel camera-panel"><div className="filter-panel-head"><strong>Cameras</strong><div><button type="button" className="text-button" onClick={() => setSelected([...cameras])}>Select all</button><button type="button" className="text-button" onClick={() => setSelected([])}>Clear</button></div></div><div className="camera-list">{cameras.length ? cameras.map(camera => <label key={camera}><input type="checkbox" checked={selected.includes(camera)} onChange={() => setSelected(selected.includes(camera) ? selected.filter(item => item !== camera) : [...selected, camera])} /> {camera}</label>) : <p>No cameras found.</p>}</div></div>}</div>;
}

function DateFilter({ filters, setFilters, notify }) {
  const [open, setOpen] = useState(false); const [draft, setDraft] = useState({ from: filters.from, to: filters.to });
  const apply = () => { try { galleryDateRange(draft.from, draft.to); setFilters(current => ({ ...current, ...draft })); setOpen(false); } catch (error) { notify(error.message, true); } };
  const clear = () => { setDraft({ from: '', to: '' }); setFilters(current => ({ ...current, from: '', to: '' })); setOpen(false); };
  return <div className="popover"><button type="button" className="popover-toggle" aria-haspopup="dialog" aria-expanded={open} onClick={() => { setDraft({ from: filters.from, to: filters.to }); setOpen(!open); }}><CalendarDays />{filters.from ? `${filters.from} → ${filters.to}` : 'Any date'}<ChevronDown /></button>{open && <div className="popover-panel date-panel" role="dialog" aria-label="Choose gallery date range"><div className="filter-panel-head"><div><strong>Date range</strong><small>Choose an inclusive start and end date.</small></div><button type="button" className="icon-button" onClick={() => setOpen(false)} aria-label="Close date range picker"><X /></button></div><div className="date-presets"><button type="button" onClick={() => setDraft(galleryDatePreset('this-month'))}>This month</button><button type="button" onClick={() => setDraft(galleryDatePreset('this-year'))}>This year</button><button type="button" onClick={() => setDraft(galleryDatePreset('last-30'))}>Last 30 days</button></div><div className="date-fields"><label>From<input type="date" value={draft.from} max={draft.to} onChange={event => setDraft(current => ({ ...current, from: event.target.value }))} /></label><span aria-hidden="true">→</span><label>To<input type="date" value={draft.to} min={draft.from} onChange={event => setDraft(current => ({ ...current, to: event.target.value }))} /></label></div><div className="date-actions"><button className="button secondary" type="button" onClick={clear}>Clear</button><div><button className="button secondary" type="button" onClick={() => setOpen(false)}>Cancel</button><button className="button primary" type="button" onClick={apply}>Apply</button></div></div></div>}</div>;
}

function EventModal({ modal, destination, selected, onClose, createEvent, moveToEvent, notify, complete }) {
  const [name, setName] = useState(''); const [events, setEvents] = useState([]); const [eventId, setEventId] = useState(''); const [suggested, setSuggested] = useState(new Set());
  useEffect(() => { setName(modal?.item?.proposed_name || modal?.item?.name || ''); setSuggested(new Set((modal?.item?.assets || []).map(asset => Number(asset.id)))); if (modal?.type === 'move') request(`/api/events?${destinationQuery(destination)}`).then(data => { setEvents(data.events || []); setEventId(data.events?.[0]?.id || ''); }).catch(error => notify(error.message, true)); }, [modal]);
  if (!modal) return null;
  if (modal.type === 'suggestion') {
    const item = modal.item; const suggestionAssets = item.assets || [];
    const approve = async () => { try { await jsonRequest(`/api/event-suggestions/${item.id}/approve`, 'POST', destinationPayload(destination, { name, asset_ids: [...suggested] })); await complete('Suggested event saved.'); } catch (error) { notify(error.message, true); } };
    const dismiss = async () => { try { await jsonRequest(`/api/event-suggestions/${item.id}/dismiss`, 'POST', destinationPayload(destination)); await complete('Suggestion dismissed.'); } catch (error) { notify(error.message, true); } };
    return <Modal open onClose={onClose} eyebrow="Event suggestion" title="Review detected moment" className="wide-modal"><div className="modal-body"><label className="field"><span>Event name</span><input value={name} onChange={event => setName(event.target.value)} /></label><p>Select the photos that belong in this virtual event.</p><div className="suggestion-assets">{suggestionAssets.map(asset => <button key={asset.id} className={suggested.has(Number(asset.id)) ? 'selected' : ''} onClick={() => setSuggested(current => { const next = new Set(current); next.has(Number(asset.id)) ? next.delete(Number(asset.id)) : next.add(Number(asset.id)); return next; })}>{asset.thumbnail_path ? <img src={assetUrl(asset.id, 'thumbnail', destination)} alt="" /> : <Image />}{suggested.has(Number(asset.id)) && <Check />}</button>)}</div></div><footer className="modal-actions"><button className="button danger" onClick={dismiss}>Dismiss suggestion</button><button className="button primary" disabled={!name.trim() || !suggested.size} onClick={approve}>Save event</button></footer></Modal>;
  }
  return <Modal open onClose={onClose} eyebrow="Virtual event" title={modal.type === 'create' ? 'Create an event' : 'Move photos to an event'}><div className="modal-body">{modal.type === 'create' ? <label className="field"><span>Event name</span><input autoFocus value={name} onChange={event => setName(event.target.value)} placeholder="e.g. Summer in Kyoto" /></label> : <label className="field"><span>Destination event</span><select value={eventId} onChange={event => setEventId(event.target.value)}>{events.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>}<p>{selected.size} selected photos. Original files remain in their current folders.</p></div><footer className="modal-actions"><button className="button secondary" onClick={onClose}>Cancel</button><button className="button primary" disabled={modal.type === 'create' ? !name.trim() : !eventId} onClick={() => modal.type === 'create' ? createEvent(name.trim()) : moveToEvent(eventId)}>{modal.type === 'create' ? 'Create event' : 'Move photos'}</button></footer></Modal>;
}

function Lightbox({ assetId, assets, destination, onClose, onNavigate, notify, refresh, onMove }) {
  const [metadata, setMetadata] = useState(null);
  const index = assets.findIndex(asset => Number(asset.id) === Number(assetId)); const asset = assets[index];
  useEffect(() => { setMetadata(null); if (assetId) request(`/api/assets/${assetId}/metadata?${destinationQuery(destination)}`).then(setMetadata).catch(error => notify(error.message, true)); }, [assetId]);
  if (!asset) return null;
  const previous = () => onNavigate(Number(assets[(index - 1 + assets.length) % assets.length].id)); const next = () => onNavigate(Number(assets[(index + 1) % assets.length].id));
  const video = String(asset.mime_type || '').startsWith('video');
  const raw = ['ARW', 'NEF', 'DNG'].includes(String(asset.format || '').toUpperCase()) || /x-(sony|nikon|adobe-dng)/.test(asset.mime_type || '');
  const heif = ['HEIC', 'HEIF', 'HIF'].includes(String(asset.format || '').toUpperCase()) || /\.(heic|heif|hif)$/i.test(asset.file_name || '') || /image\/hei[cf]/i.test(asset.mime_type || '');
  const content = assetUrl(asset.id, raw || heif ? 'thumbnail' : 'content', destination);
  const archive = async () => { try { await jsonRequest(`/api/assets/${asset.id}/archive`, 'PATCH', destinationPayload(destination, { archived: !asset.is_archived })); onClose(); await refresh(); notify(asset.is_archived ? 'Photo restored.' : 'Photo archived.'); } catch (error) { notify(error.message, true); } };
  const share = async () => { const original = assetUrl(asset.id, 'content', destination); try { if (navigator.share) await navigator.share({ title: asset.file_name, url: original }); else { await navigator.clipboard.writeText(new URL(original, location.origin)); notify('Media link copied.'); } } catch (error) { if (error.name !== 'AbortError') notify(error.message, true); } };
  return <div className="lightbox" role="dialog" aria-modal="true"><button className="lightbox-close icon-button" onClick={onClose}><X /></button><div className="lightbox-stage"><button className="lightbox-nav previous" onClick={previous}><ArrowLeft /></button>{video ? <video src={content} controls autoPlay /> : <img src={content} alt={asset.file_name} />}<button className="lightbox-nav next" onClick={next}><ArrowLeft /></button></div><aside className="lightbox-info"><div><span className="eyebrow">{video ? 'Video' : 'Photo'} {index + 1} of {assets.length}</span><h2>{asset.file_name}</h2><p>{formatDate(asset.captured_at)} · {asset.camera || asset.camera_model || 'Unknown camera'}</p>{metadata ? <dl className="metadata-grid">{Object.entries(metadata).filter(([, value]) => value !== null && typeof value !== 'object').slice(0, 12).map(([key, value]) => <div key={key}><dt>{key.replaceAll('_', ' ')}</dt><dd>{String(value)}</dd></div>)}</dl> : <p>Loading metadata…</p>}</div><div className="lightbox-actions"><button className="button secondary" onClick={share}><Share2 /> Share or copy</button><button className="button secondary" onClick={() => onMove(Number(asset.id))}><MoveRight /> Add to event</button><button className="button secondary" onClick={archive}><Archive /> {asset.is_archived ? 'Restore' : 'Archive'}</button></div></aside></div>;
}

function Metric({ icon: Icon, label, value, detail }) { return <article><Icon /><div><span>{label}</span><strong>{value === undefined || value === null ? '—' : value}</strong><small>{detail}</small></div></article>; }
function assetUrl(id, type, destination) { return `/api/assets/${id}/${type}?${destinationQuery(destination)}`; }
function destinationKey(item) { return `${item.destination_type}:${item.destination_location}`; }
function readRecent() { try { return JSON.parse(localStorage.getItem('shuttersyncRecentDestinations') || '[]'); } catch { return []; } }
function rememberRecent(item) { try { localStorage.setItem('shuttersyncRecentDestinations', JSON.stringify([item, ...readRecent().filter(value => destinationKey(value) !== destinationKey(item))].slice(0, 8))); } catch { /* optional */ } }
function formatBytes(bytes) { bytes = Number(bytes || 0); if (!bytes) return '0 B'; const units = ['B', 'KB', 'MB', 'GB', 'TB']; const p = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), 4); return `${(bytes / 1024 ** p).toFixed(p ? 1 : 0)} ${units[p]}`; }
function formatDate(value) { return value ? new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(value)) : 'Date unavailable'; }

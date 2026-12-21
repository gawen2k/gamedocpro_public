import { useContext, useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { ApiError, apiMessage } from './apiError';
import { isComposing } from './editor';
import { DocumentBlockEditButton } from './DocumentBlock';
import { ImageSectionEditor, type MediaSectionChange } from './ImageSectionEditor';
import AssetHistoryPanel from './AssetHistoryPanel';
import ReferencesPanel from './ReferencesPanel';
import { readMediaHistoryRevertObservation } from './mediaHistoryRevert';
import { historyReadDeniedEvent, historyReadDenialMatches, notifyHistoryReadDenied } from './historyReadAccess';
import { projectRequest } from './project';
import type { Block } from './types';
import { mediaAligns, mediaLayout, mediaWidths, type MediaLayout } from './mediaLayout';
import { CachedThumbnail, DocumentThumbnailCache, MediaThumbnail } from './MediaViewer';
import { mutationTicket, workspaceRequest, type MutationTicket } from './workspace';
import { assetRoute, mediaContentUrl, newUploadAttempt, sizeLabel, thumbnailSizesFor, uploadMedia, type AssetView, type InsertMediaTarget, type MediaCapabilities, type MediaReference, type MediaRoute, type UploadAttempt } from './media';
import { t } from './i18n';

type Scope = Pick<MediaRoute, 'projectId'>;
type StateReport = (dirty: boolean, busy: boolean) => void;
const descriptions = { provided: t('설명 있음'), missing: t('설명 없음'), needs_review: t('설명 확인 필요') };
function useReport(report: StateReport | undefined, dirty: boolean, busy: boolean) {
  const ref = useRef(report); ref.current = report;
  useEffect(() => { ref.current?.(dirty, busy); }, [dirty, busy]);
  useEffect(() => () => { ref.current?.(false, false); }, []);
}

/**
 * A media preview. With `thumbnailSizes` (document blocks, ADR 0117) an image shows its server-made
 * thumbnail and opens the original on click; media details and sheet cells keep the original.
 */
export function MediaPreview({ route, view, thumbnailSizes, cacheKey, editing = false, documentImage = !!thumbnailSizes }: { route: Scope; view: AssetView; thumbnailSizes?: string; cacheKey?: string; editing?: boolean; documentImage?: boolean }) {
  const [failed, setFailed] = useState(false);
  useEffect(() => setFailed(false), [view.asset.id, view.asset.blob.sha256]);
  const url = mediaContentUrl(route, view.asset.id);
  if (thumbnailSizes && view.file_status === 'available' && view.display === 'image') return <MediaThumbnail route={route} view={view} sizes={thumbnailSizes} cacheKey={cacheKey} interactive={!editing} fallback={<MediaPreview route={route} view={view} editing={editing} documentImage={documentImage} />} />;
  if (view.file_status !== 'available') return <p role="alert" className="doc-warning">{view.file_status === 'missing' ? t('원본 파일이 누락됐습니다.') : t('원본 파일의 무결성을 확인하지 못했습니다.')} {t('저장 상태를 확인해 주세요.')}</p>;
  if (failed || view.display === 'download') return <div className="media-file-preview"><span aria-hidden="true">▧</span>{!(documentImage && view.display === 'image') && <p>{view.asset.original_filename ?? view.asset.title}</p>}<small>{failed ? t('이 브라우저에서 표시하거나 재생할 수 없습니다. 원본 파일은 보존돼 있습니다.') : t('이 형식은 화면에서 실행하지 않습니다. 원본 파일을 내려받아 확인해 주세요.')}</small></div>;
  if (view.display === 'image') return <img className="media-image" src={url} alt={view.asset.title} draggable={editing ? false : undefined} onError={() => setFailed(true)} />;
  if (view.display === 'audio') return <audio className="media-player" aria-label={view.asset.title} src={url} controls preload="metadata" onError={() => setFailed(true)} />;
  return <video className="media-player" aria-label={view.asset.title} src={url} controls preload="metadata" playsInline onError={() => setFailed(true)} />;
}

export function MediaUploadForm({ route, module = 'general', inherit, replaceTarget = null, insertTarget = null, disabled = false, onStateChange, onSaved, onCancel }: {
  route: Scope; module?: string; inherit?: AssetView; replaceTarget?: MediaReference | null;
  insertTarget?: Omit<InsertMediaTarget, 'block_id'> | null; disabled?: boolean;
  onStateChange?: StateReport; onSaved: (assetId: string) => Promise<void>; onCancel: () => void;
}) {
  const [capabilities, setCapabilities] = useState<MediaCapabilities | null>(null);
  const [capabilityRevision, setCapabilityRevision] = useState(0);
  const [capabilityError, setCapabilityError] = useState('');
  const [file, setFile] = useState<File | null>(null);
  const [title, setTitle] = useState(inherit?.asset.title ?? '');
  const [description, setDescription] = useState('');
  const [context, setContext] = useState(insertTarget?.body ?? '');
  const [plain, setPlain] = useState(false);
  const [busy, setBusy] = useState(false);
  const [frozen, setFrozen] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const [error, setError] = useState('');
  const [stage, setStage] = useState('');
  const attempt = useRef<UploadAttempt | null>(null);
  const pending = useRef(false);
  const composing = useRef(false);
  const mounted = useRef(true);
  const dirty = !!file || !!description || !!context || !!title || frozen;
  useReport(onStateChange, dirty, busy);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => {
    const controller = new AbortController();
    void workspaceRequest<MediaCapabilities>(route, '/assets/capabilities', { signal: controller.signal }).then(value => { if (!controller.signal.aborted) { setCapabilities(value); setCapabilityError(''); } }).catch(problem => { if (!controller.signal.aborted) setCapabilityError(apiMessage(problem)); });
    return () => controller.abort();
  }, [route.projectId, capabilityRevision]);
  const mode = plain ? 'plain_git' : 'lfs';
  const limit = capabilities ? plain ? capabilities.plain_git_max_bytes : capabilities.lfs_max_bytes : 0;
  const canStore = !!capabilities && (plain || capabilities.lfs_available);
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (pending.current || disabled || composing.current || !file || !canStore || file.size > limit) return;
    if (!attempt.current) attempt.current = newUploadAttempt(file, {
      title: title.trim() || file.name, module, description, tags: [], storage_mode: mode,
      replace_target: replaceTarget, insert_target: insertTarget ? { ...insertTarget, body: context } : null,
      inherit_asset_id: inherit?.asset.id ?? null, inherit_asset_digest: inherit?.digest ?? null,
    });
    pending.current = true; setBusy(true); setFrozen(true); setError('');
    try {
      const result = await uploadMedia(route, attempt.current, value => { if (mounted.current) setStage(value); });
      if (!result.saved) throw new ApiError(t('원본 저장 결과를 확인하지 못했습니다. 같은 파일로 다시 시도해 주세요.'), 0);
      // The original is already durable even if refreshing the surrounding view fails.
      setUncertain(false); onStateChange?.(false, false);
      try { await onSaved(result.asset_id); }
      catch { if (mounted.current) { setError(t('파일은 저장됐지만 최신 화면을 확인하지 못했습니다. 같은 요청으로 상태를 다시 확인해 주세요.')); setStage(t('원본 저장됨 · 화면 확인 필요')); } }
    } catch (problem) {
      if (mounted.current) { setError(apiMessage(problem)); setStage(t('저장 실패 · 선택한 파일과 입력 유지됨')); setUncertain(!(problem instanceof ApiError) || problem.status === 0 || problem.status >= 500); }
    } finally { pending.current = false; if (mounted.current) setBusy(false); }
  }
  async function cancel() {
    if (pending.current || uncertain) return;
    const upload = attempt.current?.upload;
    if (upload && upload.state !== 'complete' && !attempt.current?.result) {
      pending.current = true; setBusy(true);
      try { await projectCancel(route, upload.upload_id); }
      catch (problem) { setError(apiMessage(problem)); return; }
      finally { pending.current = false; if (mounted.current) setBusy(false); }
    }
    onStateChange?.(false, false); onCancel();
  }
  const locked = disabled || busy || frozen;
  return <form className="media-upload doc-card" aria-label={replaceTarget ? t('선택한 미디어 교체') : t('미디어 추가')} onSubmit={event => { void submit(event); }} onKeyDown={event => { if (event.key === 'Enter' && (composing.current || isComposing(event.nativeEvent))) event.preventDefault(); }}>
    <h3>{replaceTarget ? t('이 블록의 미디어 교체') : insertTarget ? t('문서에 미디어 추가') : t('새 미디어 보존')}</h3>
    {replaceTarget && <p className="doc-muted">{t('이 위치의 참조만 새 파일로 바꿉니다. 다른 위치와 이전 원본은 보존됩니다. 기존 설명은 확인 필요로 남습니다.')}</p>}
    <fieldset disabled={locked}>
      <label>{t('미디어 파일')}<input type="file" aria-label={t('미디어 파일')} onChange={event => { const next = event.target.files?.[0] ?? null; setFile(next); if (!title && next) setTitle(next.name); setError(''); }} /></label>
      {file && <p className="media-selected-file">{file.name} · {sizeLabel(file.size)}</p>}
      <label>{t('미디어 제목')}<input value={title} maxLength={200} onChange={event => setTitle(event.target.value)} placeholder={t('파일명으로도 보존할 수 있습니다')} /></label>
      <label>{inherit ? t('새 설명 (비우면 기존 설명 보존)') : t('미디어 설명 (선택)')}<textarea aria-label={t('미디어 설명')} value={description} onChange={event => setDescription(event.target.value)} rows={3} onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }} /></label>
      {insertTarget && <label>{t('이 문서에서 사용하는 이유 (선택)')}<textarea aria-label={t('미디어 사용 맥락')} value={context} onChange={event => setContext(event.target.value)} rows={2} onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }} /></label>}
      {capabilities && <div className="media-storage-choice">
        {!capabilities.lfs_available && <p className="doc-warning">{t('Git LFS가 설치되지 않았습니다. Git LFS를 설치하거나 아래 일반 Git 저장을 선택해 주세요.')}</p>}
        <label><input type="checkbox" checked={plain} onChange={event => setPlain(event.target.checked)} />{t('일반 Git으로 저장 ({size} 이하 파일)', { size: sizeLabel(capabilities.plain_git_max_bytes) })}</label>
        <small>{plain ? t('파일 원본을 일반 Git 이력에 기록합니다.') : capabilities.lfs_available ? t('Git LFS로 원본을 보존합니다. 파일당 {size}까지 가능합니다.', { size: sizeLabel(capabilities.lfs_max_bytes) }) : t('일반 Git 저장을 명시적으로 선택하면 업로드할 수 있습니다.')}</small>
      </div>}
    </fieldset>
    {file && limit > 0 && file.size > limit && <p className="doc-error" role="alert">{t('선택한 저장 방식의 파일 크기 한도({size})를 넘습니다. 다른 파일이나 Git LFS 저장을 선택해 주세요.', { size: sizeLabel(limit) })}</p>}
    {error && <p className="doc-error" role="alert">{error}</p>}
    {capabilityError && <p className="doc-error" role="alert">{capabilityError}</p>}
    {!capabilities && capabilityError && <button type="button" disabled={busy} onClick={() => setCapabilityRevision(value => value + 1)}>{t('저장 방식 다시 확인')}</button>}
    {uncertain && <p className="doc-warning">{t('저장 결과를 확인할 때까지 같은 파일과 입력을 유지합니다. 다시 시도하면 동일한 요청을 확인합니다.')}</p>}
    <div className="media-form-actions"><span role="status">{stage || t('설명 없이도 원본을 보존할 수 있습니다.')}</span><button type="button" disabled={busy || uncertain} onClick={() => { void cancel(); }}>{t('작성 취소')}</button><button className="doc-primary" disabled={disabled || busy || !file || !canStore || file.size > limit}>{busy ? t('저장 중…') : frozen ? t('같은 요청 다시 시도') : replaceTarget ? t('선택한 미디어 교체') : t('미디어 저장')}</button></div>
  </form>;
}

async function projectCancel(route: Scope, uploadId: string) {
  return projectRequest(`/projects/${encodeURIComponent(route.projectId)}/assets/uploads/${encodeURIComponent(uploadId)}`, { method: 'DELETE', key: crypto.randomUUID() });
}

export function MediaDescriptionEditor({ route, view, disabled, onStateChange, onSaved, onCancel }: {
  route: Scope; view: AssetView; disabled?: boolean; onStateChange?: StateReport; onSaved: () => Promise<void>; onCancel: () => void;
}) {
  const [description, setDescription] = useState(view.asset.description);
  const [busy, setBusy] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const [error, setError] = useState('');
  const [latest, setLatest] = useState<AssetView | null>(null);
  const ticket = useRef<{ fingerprint: string; value: MutationTicket<unknown> } | null>(null);
  const digest = useRef(view.digest);
  const composing = useRef(false);
  const pending = useRef(false);
  const [saved, setSaved] = useState(false);
  const dirty = !saved && (description !== view.asset.description || uncertain);
  useReport(onStateChange, dirty, busy);
  async function save(event: FormEvent) {
    event.preventDefault(); if (pending.current || disabled || composing.current) return;
    const fingerprint = JSON.stringify([digest.current, description]);
    if (ticket.current?.fingerprint !== fingerprint) ticket.current = { fingerprint, value: mutationTicket({ expected_digest: digest.current, description, tags: view.asset.tags, source_capture_id: view.asset.source_capture_id }) };
    pending.current = true; setBusy(true); setError('');
    try {
      await workspaceRequest(route, `/assets/${encodeURIComponent(view.asset.id)}/description`, { method: 'PATCH', ticket: ticket.current.value });
      setSaved(true); setUncertain(false); onStateChange?.(false, false);
      try { await onSaved(); }
      catch { setError(t('설명은 저장됐지만 최신 화면을 확인하지 못했습니다. 다시 시도해 주세요.')); }
    } catch (problem) { setError(apiMessage(problem)); setUncertain(!(problem instanceof ApiError) || problem.status === 0 || problem.status >= 500); }
    finally { pending.current = false; setBusy(false); }
  }
  async function checkLatest() {
    try { setLatest(await workspaceRequest<AssetView>(route, `/assets/${encodeURIComponent(view.asset.id)}`)); }
    catch (problem) { setError(apiMessage(problem)); }
  }
  return <form className="media-description-editor" aria-label={t('미디어 설명 편집')} onSubmit={event => { void save(event); }}><label>{t('미디어 설명')}<textarea aria-label={t('미디어 설명 편집기')} value={description} rows={5} disabled={disabled || busy || uncertain || saved} onChange={event => setDescription(event.target.value)} onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }} onKeyDown={event => { if (event.key === 'Enter' && (composing.current || isComposing(event.nativeEvent)) && (event.ctrlKey || event.metaKey)) event.preventDefault(); }} /></label>
    {error && <p className="doc-error" role="alert">{error}</p>}
    {error && <button type="button" disabled={busy} onClick={() => { void checkLatest(); }}>{t('최신 설명 확인')}</button>}
    {latest && <div className="media-latest"><strong>{t('최신 설명')}</strong><pre>{latest.asset.description || t('설명 없음')}</pre><p>{t('현재 입력은 그대로 보존됩니다. 최신 설명으로 돌아가려면 편집을 취소해 주세요.')}</p></div>}
    <div className="media-form-actions"><span role="status">{busy ? t('설명 저장 중…') : saved ? t('원본 저장됨 · 화면 확인 필요') : error ? t('저장 실패 · 입력 유지됨') : dirty ? t('저장하지 않은 설명') : t('저장된 설명')}</span><button type="button" disabled={busy || uncertain} onClick={() => { onStateChange?.(false, false); onCancel(); }}>{t('설명 편집 취소')}</button><button className="doc-primary" disabled={disabled || busy || (!dirty && !saved)}>{saved || uncertain ? t('같은 요청 다시 시도') : t('설명 저장')}</button></div>
  </form>;
}

const alignOptions: Record<string, string> = { '': t('자동'), left: t('왼쪽'), center: t('가운데'), right: t('오른쪽') };

/** Save the layout and any changed text for one media block. */
export function MediaLayoutPicker({ route, documentId, block, display, preview, disabled = false, onStateChange, onSaved, onCancel }: {
  route: Scope; documentId: string; block: Block; display?: AssetView['display']; preview?: (layout: MediaLayout) => ReactNode; disabled?: boolean;
  onStateChange?: StateReport; onSaved: () => Promise<void>; onCancel?: () => void;
}) {
  const original = useRef(block);
  const target = onCancel ? original.current : block;
  const current = mediaLayout(target.attrs);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [uncertain, setUncertain] = useState(false);
  const ticket = useRef<{ fingerprint: string; value: MutationTicket<unknown> } | null>(null);
  const pending = useRef(false);
  useReport(onStateChange, !!onCancel || uncertain, busy);
  async function save(change: MediaSectionChange) {
    if (pending.current || disabled) return;
    if (!Object.keys(change).length) return;
    const fingerprint = JSON.stringify([target.digest, change]);
    // The same choice after an unknown result retries the same request; a new choice is a new request.
    if (ticket.current?.fingerprint !== fingerprint) ticket.current = { fingerprint, value: mutationTicket({ expected_digest: target.digest, ...change }) };
    pending.current = true; setBusy(true); setError('');
    try {
      await workspaceRequest(route, `/documents/${encodeURIComponent(documentId)}/blocks/${encodeURIComponent(target.id ?? '')}/media-layout`, { method: 'PATCH', ticket: ticket.current.value });
      try {
        await onSaved();
        ticket.current = null; setUncertain(false); onStateChange?.(false, false);
      } catch {
        setUncertain(true);
        setError(t('배치는 저장됐지만 최신 화면을 확인하지 못했습니다. 다시 시도해 주세요.'));
      }
    } catch (problem) {
      setError(apiMessage(problem));
      setUncertain(!(problem instanceof ApiError) || problem.status === 0 || problem.status >= 500);
    } finally { pending.current = false; setBusy(false); }
  }
  if (onCancel && preview) return <ImageSectionEditor block={target} preview={preview}
    disabled={disabled} busy={busy} uncertain={uncertain} error={error} onSave={save} onCancel={onCancel} />;
  const unused = (current.align || current.width) && display && display !== 'image' && display !== 'video';
  return <div className="media-layout-picker" role="group" aria-label={t('미디어 배치와 크기')}>
    <label>{t('배치')}<select aria-label={t('미디어 배치')} value={current.align ?? ''} disabled={disabled || busy} onChange={event => { const align = (event.target.value || null) as MediaLayout['align']; if (align !== current.align) void save({ align }); }}>
      {['', ...mediaAligns].map(value => <option key={value} value={value}>{alignOptions[value]}</option>)}
    </select></label>
    <label>{t('크기')}<select aria-label={t('미디어 크기')} value={current.width ?? ''} disabled={disabled || busy} onChange={event => { const width = (event.target.value || null) as MediaLayout['width']; if (width !== current.width) void save({ width }); }}>
      {current.width && !mediaWidths.some(width => width === current.width) && <option value={current.width}>{current.width}</option>}
      {['', ...mediaWidths].map(value => <option key={value} value={value}>{value || t('자동')}</option>)}
    </select></label>
    <span role="status">{busy ? t('배치 저장 중…') : uncertain ? t('저장 결과 확인 필요 · 같은 선택으로 다시 시도') : ''}</span>
    {unused && <p className="doc-muted">{t('이 종류는 배치를 쓰지 않습니다. 설정은 원본에 그대로 남습니다.')}</p>}
    {error && <p className="doc-error" role="alert">{error}</p>}
  </div>;
}

export function MediaAssetCard({ route, assetId, block, documentId, writable = false, disabled = false, onStateChange, onSaved, view: initial, historyCanRead, historyVerifyRead, historyCanInteract, historyCanWrite, navigate }: {
  route: Scope; assetId: string; block?: Block; documentId?: string; writable?: boolean; disabled?: boolean;
  onStateChange?: StateReport; onSaved?: () => Promise<void>; view?: AssetView; historyCanRead?: () => boolean; historyVerifyRead?: (signal: AbortSignal) => Promise<void>; historyCanInteract?: () => boolean; historyCanWrite?: () => boolean; navigate?: (url: string) => boolean | void;
}) {
  const thumbnailCache = useContext(DocumentThumbnailCache);
  const cacheKey = documentId && block?.kind === 'gd-media' ? `${documentId}/${assetId}` : undefined;
  const cachedThumbnail = cacheKey ? thumbnailCache?.get(cacheKey) : undefined;
  const [view, setView] = useState<AssetView | null>(initial ?? null);
  const [error, setError] = useState('');
  const [action, setAction] = useState<'description' | 'replace' | 'section' | null>(null);
  const [referencesOpen, setReferencesOpen] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(false); const historyRevertLocked = useRef(false); const historyComposing = useRef(false); const historyIdentity = `${route.projectId}:${assetId}:${documentId ?? ''}`; const historyOwner = useRef(historyIdentity); historyOwner.current = historyIdentity;
  useEffect(() => { setHistoryOpen(false); setReferencesOpen(false); historyComposing.current = false; const denied = (event: Event) => { if (historyReadDenialMatches(event, route)) { setHistoryOpen(false); setReferencesOpen(false); } }; window.addEventListener(historyReadDeniedEvent, denied); return () => window.removeEventListener(historyReadDeniedEvent, denied); }, [historyIdentity]);
  async function verifyHistoryRead(signal: AbortSignal) { if (historyOwner.current !== historyIdentity || signal.aborted) throw new DOMException('Aborted', 'AbortError'); if (historyVerifyRead) await historyVerifyRead(signal); else if (documentId) { await readMediaHistoryRevertObservation(route, documentId, signal); } if (historyOwner.current !== historyIdentity || signal.aborted) throw new DOMException('Aborted', 'AbortError'); }
  async function read() { const value = await workspaceRequest<AssetView>(route, `/assets/${encodeURIComponent(assetId)}`); setView(value); setError(''); return value; }
  useEffect(() => {
    const controller = new AbortController();
    setView(initial ?? null); setError(''); setAction(null);
    void workspaceRequest<AssetView>(route, `/assets/${encodeURIComponent(assetId)}`, { signal: controller.signal }).then(value => {
      if (controller.signal.aborted) return;
      if (cacheKey && (value.file_status !== 'available' || value.display !== 'image')) thumbnailCache?.remove(cacheKey);
      setView(value);
    }).catch(problem => {
      if (controller.signal.aborted) return;
      if (problem instanceof ApiError) {
        if (cacheKey && [401, 403, 404].includes(problem.status)) thumbnailCache?.remove(cacheKey);
        if ([401, 403].includes(problem.status)) notifyHistoryReadDenied(route, problem);
      }
      setError(apiMessage(problem));
    });
    return () => controller.abort();
  }, [route.projectId, assetId, thumbnailCache, cacheKey]);
  async function saved() { await read(); await onSaved?.(); onStateChange?.(false, false); setAction(null); }
  const replacing = block?.id && documentId && block.kind === 'gd-media';
  const replaceTarget: MediaReference | null = replacing ? { resource_id: documentId, kind: 'block', block_id: block.id, digest: block.digest } : null;
  // Inside a document the media reads like any other block: no description badge, description,
  // usage note, detail or download links. The media library page keeps them; the image popup
  // offers the original download.
  const inDocument = !!replacing;
  const imageSection = inDocument && view?.display === 'image';
  const side = block?.attrs.align === 'left' || block?.attrs.align === 'right';
  const preview = (layout: MediaLayout, editing = false) => view && <MediaPreview route={route} view={view}
    thumbnailSizes={replacing ? thumbnailSizesFor(layout) : undefined} cacheKey={cacheKey} editing={editing} />;
  const sectionText = imageSection && !action && block?.body.trim() ? block.body : null;
  const above = imageSection && !action ? block?.attrs.text_above : undefined;
  const below = imageSection && !action ? block?.attrs.text_below : undefined;
  return <>
    {imageSection && <div className="doc-block-heading media-section-heading">
      <span className="media-section-title">{view.asset.title}</span>
      {writable && <DocumentBlockEditButton disabled={disabled || !!action} onEdit={() => setAction('section')} />}
    </div>}
    {above && <p className="media-section-copy media-section-above">{above}</p>}<div className="media-card" data-asset-id={assetId} data-display={view?.display} onCompositionStartCapture={() => { historyComposing.current = true; }} onCompositionEndCapture={() => { historyComposing.current = false; }}>
    <div className="media-card-actions media-card-history-actions"><button type="button" aria-expanded={historyOpen} onClick={() => { if (!historyRevertLocked.current && !historyComposing.current && (historyCanInteract?.() ?? true)) setHistoryOpen(value => !value); }}>{t('미디어 Git 이력')}</button>{navigate && <button type="button" aria-expanded={referencesOpen} onClick={() => { if (!historyComposing.current && (historyCanInteract?.() ?? true)) setReferencesOpen(value => !value); }}>{t('참조')}</button>}</div>
    {referencesOpen && navigate && <ReferencesPanel key={`references:${historyIdentity}`} scope={{ projectId: route.projectId }} base={{ target_kind: 'asset', resource_id: assetId }} title={view?.asset.title ?? assetId} editing={!!action || !!disabled} navigate={navigate} canRead={() => historyOwner.current === historyIdentity && (historyCanRead?.() ?? true)} onClose={() => { if (!historyComposing.current) setReferencesOpen(false); }} />}
    {historyOpen && <AssetHistoryPanel key={historyIdentity} scope={{ projectId: route.projectId, assetId }} title={view?.asset.title ?? assetId} editing={!!action || !!disabled} canRead={() => historyOwner.current === historyIdentity && (historyCanRead?.() ?? true)} verifyRead={verifyHistoryRead} canWrite={() => !action && !disabled && !historyComposing.current && (historyCanInteract?.() ?? true) && (historyCanWrite?.() ?? true)} onRevertLockChange={value => { historyRevertLocked.current = value; }} onClose={() => { if (!historyRevertLocked.current && !historyComposing.current && (historyCanInteract?.() ?? true)) setHistoryOpen(false); }} />}
    {error && <p className="doc-error" role="alert">{error}</p>}
    {!view && !error && (cachedThumbnail ? <CachedThumbnail thumbnail={cachedThumbnail} /> : <p role="status">{t('미디어를 불러오는 중…')}</p>)}
    {view && <>{!imageSection && <div className="media-card-heading"><div><h3>{view.asset.title}</h3><p className="doc-muted">{view.asset.original_filename ?? t('이름 없는 파일')} · {sizeLabel(view.asset.blob.size_bytes)} · {view.asset.blob.mime_type}</p></div>{!inDocument && <span className={`media-description-status media-description-${view.asset.description_status}`}>{descriptions[view.asset.description_status]}</span>}</div>}
      {action !== 'section' && preview(mediaLayout(block?.attrs ?? {}))}
      {inDocument ? null : action === 'description' ? <MediaDescriptionEditor route={route} view={view} disabled={disabled} onStateChange={onStateChange} onSaved={saved} onCancel={() => { setAction(null); void read().catch(problem => setError(apiMessage(problem))); }} /> : <div className="media-description"><strong>{t('미디어 설명')}</strong><p>{view.asset.description || t('아직 설명이 없습니다. 파일 원본은 보존돼 있습니다.')}</p></div>}
      {!inDocument && block?.body && <div className="media-context"><strong>{t('이 문서에서 사용하는 이유')}</strong><pre>{block.body}</pre></div>}
      {replacing && block && documentId && action === 'section' && <MediaLayoutPicker
        route={route} documentId={documentId} block={block} disabled={disabled} preview={layout => preview(layout, true)}
        onStateChange={onStateChange} onCancel={() => setAction(null)}
        onSaved={async () => { await onSaved?.(); setAction(null); }}
      />}
      {writable && replacing && block && documentId && !imageSection && !action && <MediaLayoutPicker route={route} documentId={documentId} block={block} display={view.display} disabled={disabled} onStateChange={onStateChange} onSaved={async () => { await onSaved?.(); }} />}
      {inDocument ? writable && !action && replaceTarget && <div className="media-card-actions media-section-actions"><button disabled={disabled} onClick={() => setAction('replace')}>{t('이 미디어 교체')}</button></div>
        : <div className="media-card-actions"><a href={assetRoute(route.projectId, assetId)} onClick={event => { if (!event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey && !window.dispatchEvent(new Event('gdp:before-navigate', { cancelable: true }))) event.preventDefault(); }}>{t('미디어 상세')}</a><a href={mediaContentUrl(route, assetId, true)} download={view.asset.original_filename ?? view.asset.title}>{t('원본 내려받기')}</a>{writable && <><button disabled={disabled || !!action} onClick={() => setAction('description')}>{t('설명 수정')}</button>{replaceTarget && <button disabled={disabled || !!action} onClick={() => setAction('replace')}>{t('이 미디어 교체')}</button>}</>}</div>}
      {action === 'replace' && replaceTarget && <MediaUploadForm route={route} module={view.asset.module} inherit={view} replaceTarget={replaceTarget} disabled={disabled} onStateChange={onStateChange} onSaved={saved} onCancel={() => { setAction(null); void read().catch(problem => setError(apiMessage(problem))); }} />}
    </>}
  </div>{sectionText && <p className={`media-section-copy ${side ? 'media-section-side' : 'media-section-below media-section-default'}`}>{sectionText}</p>}{below && <p className="media-section-copy media-section-below">{below}</p>}
  </>;
}

export function MediaBlock({ route, documentId, block, writable, disabled, onStateChange, onSaved, historyCanRead, historyVerifyRead, historyCanInteract, historyCanWrite, navigate }: {
  route: Scope; documentId: string; block: Block; writable?: boolean; disabled?: boolean; onStateChange?: StateReport; onSaved: () => Promise<void>; historyCanRead?: () => boolean; historyVerifyRead?: (signal: AbortSignal) => Promise<void>; historyCanInteract?: () => boolean; historyCanWrite?: () => boolean; navigate?: (url: string) => boolean | void;
}) { return <MediaAssetCard key={`${documentId}/${block.attrs.asset}`} route={route} assetId={block.attrs.asset} block={block} documentId={documentId} historyCanRead={historyCanRead} historyVerifyRead={historyVerifyRead} historyCanInteract={historyCanInteract} historyCanWrite={historyCanWrite} navigate={navigate} writable={writable} disabled={disabled} onStateChange={onStateChange} onSaved={onSaved} />; }

export function MediaAttach({ route, documentId, expectedDigest, module, afterBlockId = null, disabled, onStateChange, onSaved, onCancel }: {
  route: Scope; documentId: string; expectedDigest: string; module?: string; afterBlockId?: string | null; disabled?: boolean; onStateChange?: StateReport; onSaved: () => Promise<void>; onCancel: () => void;
}) { return <MediaUploadForm route={route} module={module} insertTarget={{ document_id: documentId, expected_digest: expectedDigest, after_block_id: afterBlockId, body: '' }} disabled={disabled} onStateChange={onStateChange} onSaved={onSaved} onCancel={onCancel} />; }

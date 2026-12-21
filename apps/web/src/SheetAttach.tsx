import { useEffect, useRef, useState, type FormEvent } from 'react';
import { ApiError, apiMessage } from './apiError';
import { isComposing } from './editor';
import { mutationTicket, workspaceRequest, type MutationTicket, type ResourceList, type SavedChange, type WorkspaceRoute } from './workspace';
import type { SheetSchemaView } from './sheet';
import type { SavedView, ViewList } from './views';
import type { InsertSheetEmbedInput } from '../../../packages/contracts/http-types';
import { t } from './i18n';

export function SheetAttach({ route, documentId, expectedDigest, afterBlockId, disabled, onStateChange, onSaved, onCancel }: {
  route: WorkspaceRoute; documentId: string; expectedDigest: string; afterBlockId: string | null; disabled?: boolean;
  onStateChange: (dirty: boolean, busy: boolean) => void; onSaved: () => Promise<void>; onCancel: () => void;
}) {
  const [sheets, setSheets] = useState<ResourceList['items']>([]); const [sheetId, setSheetId] = useState('');
  const [schema, setSchema] = useState<SheetSchemaView | null>(null); const [views, setViews] = useState<SavedView[]>([]); const [viewId, setViewId] = useState('');
  const [busy, setBusy] = useState(false); const [loading, setLoading] = useState(false); const [uncertain, setUncertain] = useState(false); const [error, setError] = useState(''); const [saved, setSaved] = useState(false);
  const pending = useRef(false); const composing = useRef(false); const idsKey = useRef(crypto.randomUUID()); const blockId = useRef<string | null>(null); const attempt = useRef<MutationTicket<Omit<InsertSheetEmbedInput, 'request_id'>> | null>(null);
  const reporter = useRef(onStateChange); reporter.current = onStateChange;
  useEffect(() => { reporter.current(true, busy); }, [busy]);
  useEffect(() => () => reporter.current(false, false), []);
  useEffect(() => {
    const controller = new AbortController();
    void workspaceRequest<ResourceList>(route, '/resources?kind=sheet&limit=1000', { signal: controller.signal }).then(value => { if (!controller.signal.aborted) setSheets(value.items); }).catch(problem => { if (!controller.signal.aborted) setError(apiMessage(problem)); });
    return () => controller.abort();
  }, [route.projectId]);
  useEffect(() => {
    const controller = new AbortController(); setSchema(null); setViews([]); setViewId(''); setError('');
    if (!sheetId) return;
    setLoading(true);
    void Promise.all([workspaceRequest<SheetSchemaView>(route, `/sheets/${sheetId}/schema`, { signal: controller.signal }), workspaceRequest<ViewList>(route, `/views?sheet_id=${sheetId}&limit=1000`, { signal: controller.signal })]).then(([value, list]) => { if (!controller.signal.aborted) { setSchema(value); setViews(list.items); } }).catch(problem => { if (!controller.signal.aborted) setError(apiMessage(problem)); }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [route.projectId, sheetId]);
  async function submit(event: FormEvent) {
    event.preventDefault(); if (pending.current || composing.current || disabled || !schema || !sheetId) return;
    pending.current = true; setBusy(true); setError(''); let confirmed = saved;
    try {
      if (!saved) {
        if (!blockId.current) blockId.current = (await workspaceRequest<{ ids: string[] }>(route, '/ids', { ticket: { key: idsKey.current, body: { kinds: ['blk'] } } })).ids[0];
        if (!attempt.current) attempt.current = mutationTicket({ expected_digest: expectedDigest, after_block_id: afterBlockId, block_id: blockId.current, sheet_id: sheetId, view_id: viewId || null, expected_schema_digest: schema.digest, expected_view_digest: views.find(item => item.view.id === viewId)?.digest ?? null });
        const result = await workspaceRequest<SavedChange>(route, `/documents/${documentId}/sheet-embeds`, { ticket: attempt.current });
        if (!result.saved) throw new ApiError(t('원본 저장 결과를 확인하지 못했습니다. 같은 요청으로 다시 확인해 주세요.'), 0);
        confirmed = true; setSaved(true); setUncertain(false);
      }
      await onSaved();
    } catch (problem) {
      setError(apiMessage(problem));
      if (!confirmed && (!(problem instanceof ApiError) || problem.status === 0 || problem.status >= 500 || (problem.status >= 200 && problem.status < 300))) setUncertain(true);
    } finally { pending.current = false; setBusy(false); }
  }
  const locked = busy || uncertain || saved;
  return <form className="sheet-attach doc-card" aria-label={t('문서에 시트 삽입')} onSubmit={event => { void submit(event); }} onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }} onKeyDown={event => { if (event.key === 'Enter' && (composing.current || isComposing(event.nativeEvent))) event.preventDefault(); }}>
    <h2>{t('시트 연결')}</h2><p className="doc-muted">{t('같은 시트의 원본을 문서에서 편집합니다. 행을 복사하지 않습니다.')}</p><fieldset disabled={locked || disabled}><label>{t('연결할 시트')}<select aria-label={t('연결할 시트')} required value={sheetId} onChange={event => { setSheetId(event.target.value); attempt.current = null; }}><option value="">{t('시트를 선택해 주세요')}</option>{sheets.map(item => <option key={item.id} value={item.id}>{item.title}</option>)}</select></label><label>{t('연결할 보기')}<select aria-label={t('연결할 보기')} value={viewId} disabled={loading || !schema} onChange={event => { setViewId(event.target.value); attempt.current = null; }}><option value="">{t('전체 시트')}</option>{views.map(item => <option key={item.view.id} value={item.view.id}>{item.view.title}</option>)}</select></label></fieldset>{error && <p role="alert" className="doc-error">{error}</p>}{uncertain && <p className="doc-warning">{t('입력과 요청을 유지했습니다. 같은 요청으로 저장 결과를 확인해 주세요.')}</p>}<div className="sheet-actions"><button type="button" disabled={locked} onClick={onCancel}>{t('시트 연결 취소')}</button><button className="doc-primary" disabled={busy || disabled || !schema || loading}>{busy ? t('저장 중…') : saved ? t('화면 다시 확인') : uncertain ? t('같은 시트 연결 다시 저장') : t('시트 삽입')}</button></div>
  </form>;
}

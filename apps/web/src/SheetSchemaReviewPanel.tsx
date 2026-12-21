import { useEffect, useRef, useState } from 'react';
import { ApiError, apiMessage } from './apiError';
import type { ProjectScope } from './projectScope';
import { shortDateTime } from './projectScope';
import type { FormulaReferences } from './FormulaEditor';
import FormulaReferencePicker from './FormulaReferencePicker';
import { ColumnDefinitionFields, columnDraft, newColumn, schemaColumns, type ColumnDraft } from './SheetForms';
import { checkRowProposalWrite, notifyRowProposalSaved } from './rowProposalGuard';
import { issueSchemaReviewColumns, listSchemaReviews, readSchemaReview, readSchemaReviewHint, runSchemaReviewTicket, saveSchemaReviewHint, schemaReviewBindingKey, schemaReviewDecisionTicket, schemaReviewPrepareTicket, schemaReviewTicketOutcome, type SchemaReviewTicket, type SheetSchemaReviewView } from './schemaReview';
import type { SheetSchemaView } from './sheet';
import type { Column } from './sheet';
import { mutationTicket, type MutationTicket } from './workspace';
import './sheet-authoring.css';
import { t } from './i18n';

type Props = { scope: ProjectScope; current: SheetSchemaView; visible: boolean; disabled: boolean; canRead: () => boolean; canWrite: () => boolean; onClose: () => void; onApplied?: (value: SheetSchemaReviewView) => void; onStateChange?: (dirty: boolean, busy: boolean) => void };
const status: Record<SheetSchemaReviewView['status'], string> = { ready: t('미적용 · 열 변경 검토 준비됨'), no_change: t('변경 없음'), applied: t('검토한 열 변경 원본 적용됨'), discarded: t('검토 폐기됨 · 원본 미반영'), conflicted: t('원문 변경 · 새 검토 필요') };
type Allocation = { fingerprint: string; ticket: MutationTicket<{ kinds: 'col'[]; request_id: string }>; ids?: string[] };
type DraftSnapshot = { base: SheetSchemaView; columns: ColumnDraft[]; description: string; mapping: Record<string, string | null>; allowLoss: boolean };
const allocationMemory = new Map<string, Allocation & { draft: DraftSnapshot }>();
const columnKinds: Record<Column['kind'], string> = { text: t('텍스트'), integer: t('정수'), decimal: t('소수'), boolean: t('참/거짓'), enum: t('선택 목록'), ref: t('자료 참조'), asset_ref: t('미디어 참조'), formula: t('계산 결과') };
function definition(column: Column | undefined) {
  if (!column) return t('없음');
  const constraints = column.constraints;
  return [column.label, columnKinds[column.kind], column.description && t('설명: {value}', { value: column.description }), column.unit && t('단위: {value}', { value: column.unit }), column.nullable ? t('값 없음 허용') : t('값 필요'), column.editable ? t('직접 편집 허용') : t('직접 편집 불가'), column.default == null ? t('기본값 없음') : t('기본값: {value}', { value: String(column.default) }), constraints?.minimum != null && t('최소 {value}', { value: constraints.minimum }), constraints?.maximum != null && t('최대 {value}', { value: constraints.maximum }), constraints?.scale != null && t('소수 {value}자리', { value: constraints.scale }), constraints?.rounding && t('반올림: {value}', { value: { half_even: t('절반이면 짝수 쪽'), half_up: t('절반이면 올림'), down: t('소수 버림') }[constraints.rounding] }), constraints?.unique && t('중복 제한'), constraints?.enum_values && t('선택값: {value}', { value: constraints.enum_values.join(', ') })].filter(Boolean).join(' · ');
}
export default function SheetSchemaReviewPanel(props: Props) {
  const { scope, current: source, visible, disabled, canRead } = props; const sheet = source.schema.id;
  const identity = `${scope.projectId}:${sheet}`; const owner = useRef(identity); owner.current = identity;
  const [dataOwner, setDataOwner] = useState(identity); const owned = dataOwner === identity;
  const [base, setBase] = useState(() => structuredClone(source)); const [columns, setColumns] = useState<ColumnDraft[]>(() => source.schema.columns.map(columnDraft));
  const currentColumns = useRef(columns); currentColumns.current = columns;
  const initial = useRef(JSON.stringify(columns)); const [description, setDescription] = useState(t('열 정의와 계산식 변경'));
  const [mapping, setMapping] = useState<Record<string, string | null>>({}); const [allowLoss, setAllowLoss] = useState(false);
  const [references, setReferences] = useState<FormulaReferences>({ sheets: [] }); const [views, setViews] = useState<SheetSchemaReviewView[]>([]);
  const [busy, setBusy] = useState(false); const [loaded, setLoaded] = useState(false); const [total, setTotal] = useState<number | null>(null);
  const [hasPending, setHasPending] = useState(false); const [error, setError] = useState(''); const [notice, setNotice] = useState('');
  const [hasAllocation, setHasAllocation] = useState(false);
  const [lossReviewed, setLossReviewed] = useState<string | null>(null); const [invalid, setInvalid] = useState<string[]>([]);
  const actions = useRef(props); actions.current = props; const mounted = useRef(false); const epoch = useRef(0);
  const active = useRef<AbortController | null>(null); const busyRef = useRef(false); const composing = useRef(false);
  const pending = useRef<SchemaReviewTicket | null>(null); const lastId = useRef<string | null>(null);
  const allocation = useRef<Allocation | null>(null);
  const formBinding = useRef<string | null>(null); const bindingDrafts = useRef(new Map<string, DraftSnapshot>());
  const awaitingSaved = useRef(false);
  const draftDirty = owned && JSON.stringify(columns) !== initial.current;
  const dirty = draftDirty || hasPending || hasAllocation || !!Object.keys(mapping).length || allowLoss || description !== t('열 정의와 계산식 변경');
  const allowed = () => actions.current.visible && !actions.current.disabled && !composing.current && actions.current.canRead();
  const current = (version: number, signal: AbortSignal) => mounted.current && owner.current === identity && epoch.current === version && !signal.aborted;
  useEffect(() => { actions.current.onStateChange?.(dirty, busy); }, [dirty, busy]);
  useEffect(() => {
    if (!awaitingSaved.current || JSON.stringify(columns) !== initial.current || pending.current) return;
    const drafts = source.schema.columns.map(columnDraft); setColumns(drafts); initial.current = JSON.stringify(drafts); setBase(structuredClone(source)); setMapping({}); setAllowLoss(false); setDescription(t('열 정의와 계산식 변경')); awaitingSaved.current = false;
  }, [source.digest]);
  function save(ticket: SchemaReviewTicket | null, id = lastId.current) {
    pending.current = ticket; lastId.current = id; setHasPending(!!ticket);
    if (!saveSchemaReviewHint(scope, sheet, id, ticket)) setNotice(t('원래 요청은 현재 세션에 보존했습니다. 브라우저 저장이 제한되어 결과 확인을 마친 뒤 이동해 주세요.'));
  }
  function failed(problem: unknown) {
    setError(apiMessage(problem));
    if (problem instanceof ApiError && [401, 403, 404].includes(problem.status)) { setViews([]); setLoaded(false); setTotal(null); setLossReviewed(null); setNotice(t('현재 권한으로 검토 결과를 표시할 수 없습니다. 작성 내용과 원래 요청은 보존했습니다.')); }
  }
  function snapshot(): DraftSnapshot { return structuredClone({ base, columns, description, mapping, allowLoss }); }
  function restore(draft: DraftSnapshot) { setBase(draft.base); setColumns(draft.columns); setDescription(draft.description); setMapping(draft.mapping); setAllowLoss(draft.allowLoss); }
  function rememberAllocation() {
    const binding = schemaReviewBindingKey(scope, sheet); if (!binding || !allocation.current) return;
    const value = structuredClone({ ...allocation.current, draft: snapshot() }); allocationMemory.set(binding, value); setHasAllocation(true);
    try { sessionStorage.setItem(`${binding}.allocation`, JSON.stringify(value)); } catch { setNotice(t('열 식별자 요청은 현재 세션에 보존했습니다. 원래 요청 확인을 마친 뒤 이동해 주세요.')); }
  }
  function clearAllocation() {
    const binding = schemaReviewBindingKey(scope, sheet); allocation.current = null; setHasAllocation(false); if (!binding) return;
    allocationMemory.delete(binding); try { sessionStorage.removeItem(`${binding}.allocation`); } catch { /* The remaining receipt can only replay its same ID allocation. */ }
  }
  function readAllocation(binding: string) {
    let value = allocationMemory.get(binding);
    let raw: string | null = null; try { raw = sessionStorage.getItem(`${binding}.allocation`); } catch { /* The exact allocation stays in this tab's memory. */ }
    if (raw) {
      if (raw.length > 1024 * 1024) throw new ApiError(t('보존한 열 작성 입력이 너무 큽니다. 원래 요청은 지우지 않았습니다.'), 422);
      value = JSON.parse(raw) as Allocation & { draft: DraftSnapshot };
    }
    if (!value) return;
    if (!value.draft?.base || value.draft.base.schema.id !== sheet || !Array.isArray(value.draft.columns) || !value.draft.columns.length || value.draft.columns.length > 256 || typeof value.fingerprint !== 'string' || !value.ticket?.body || !Array.isArray(value.ticket.body.kinds) || !value.ticket.body.kinds.length || value.ticket.body.kinds.length > 256 || value.ticket.body.kinds.some(kind => kind !== 'col') || !/^[A-Za-z0-9_-]{16,100}$/.test(value.ticket.key) || !/^req_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(value.ticket.body.request_id)) throw new ApiError(t('원래 열 식별자 요청의 형식을 확인하지 못했습니다. 기록은 보존했습니다.'), 422);
    allocation.current = { fingerprint: value.fingerprint, ticket: value.ticket, ...(value.ids ? { ids: value.ids } : {}) }; setHasAllocation(true); restore(value.draft);
    setNotice(t('원래 열 식별자 요청과 작성 입력을 복구했습니다. 전체 열 변경 검토로 같은 요청을 확인할 수 있습니다.'));
  }
  function begin() {
    if (!owned || busyRef.current || !allowed()) return null;
    active.current?.abort(); const controller = new AbortController(); active.current = controller; const version = ++epoch.current;
    busyRef.current = true; setBusy(true); setError(''); setNotice(''); return { controller, version };
  }
  function finish(operation: { version: number }) { if (mounted.current && owner.current === identity && epoch.current === operation.version) { busyRef.current = false; setBusy(false); } }
  useEffect(() => {
    mounted.current = true; ++epoch.current; active.current?.abort(); busyRef.current = false;
    pending.current = null; lastId.current = null; allocation.current = null; formBinding.current = null;
    const drafts = source.schema.columns.map(columnDraft); setDataOwner(identity); setBase(structuredClone(source)); setColumns(drafts); initial.current = JSON.stringify(drafts);
    setViews([]); setReferences({ sheets: [] }); setLoaded(false); setBusy(false); setTotal(null); setHasPending(false); setHasAllocation(false); setError(''); setNotice(''); setMapping({}); setAllowLoss(false); setLossReviewed(null); setInvalid([]);
    return () => { mounted.current = false; ++epoch.current; active.current?.abort(); };
  }, [identity]);
  useEffect(() => { if (!visible) { active.current?.abort(); ++epoch.current; busyRef.current = false; setBusy(false); } }, [visible]);
  useEffect(() => {
    const navigation = (event: Event) => { if (owner.current === identity && (dirty || busyRef.current)) { event.preventDefault(); setNotice(t('열 작성 내용과 원래 요청을 유지합니다. 적용 또는 작성 취소를 마친 뒤 이동해 주세요.')); } };
    const unload = (event: BeforeUnloadEvent) => { if (owner.current === identity && (dirty || busyRef.current)) { event.preventDefault(); event.returnValue = ''; } };
    window.addEventListener('gdp:before-navigate', navigation); window.addEventListener('beforeunload', unload);
    return () => { window.removeEventListener('gdp:before-navigate', navigation); window.removeEventListener('beforeunload', unload); };
  }, [identity, dirty]);
  async function refresh() {
    const operation = begin(); if (!operation) return;
    try {
      const list = await listSchemaReviews(scope, sheet, operation.controller.signal);
      if (!current(operation.version, operation.controller.signal) || !allowed()) return;
      const binding = schemaReviewBindingKey(scope, sheet)!;
      if (formBinding.current !== binding) {
        if (formBinding.current) bindingDrafts.current.set(formBinding.current, snapshot());
        const previous = bindingDrafts.current.get(binding);
        if (previous) restore(previous);
        else if (formBinding.current) { const drafts = source.schema.columns.map(columnDraft); restore({ base: structuredClone(source), columns: drafts, description: t('열 정의와 계산식 변경'), mapping: {}, allowLoss: false }); initial.current = JSON.stringify(drafts); }
        formBinding.current = binding; allocation.current = null; setHasAllocation(false); readAllocation(binding);
      }
      const hint = readSchemaReviewHint(scope, sheet); pending.current = hint?.pending ?? null; lastId.current = hint?.lastId ?? null; setHasPending(!!pending.current);
      const ids = list.items.map(item => item.id); if (lastId.current && !ids.includes(lastId.current)) ids.push(lastId.current);
      if (pending.current && pending.current.action !== 'prepare' && !ids.includes(pending.current.id)) ids.push(pending.current.id);
      const results = await Promise.all(ids.map(id => readSchemaReview(scope, sheet, id, operation.controller.signal)));
      if (!current(operation.version, operation.controller.signal) || !allowed()) return;
      setViews(results); setTotal(list.total); setLoaded(true); setInvalid([]); setLossReviewed(null);
      if (pending.current) setNotice(t('원래 요청의 결과가 미확인입니다. 조회는 적용하지 않으며 같은 요청을 명시 확인할 수 있습니다.'));
    } catch (problem) { if (current(operation.version, operation.controller.signal) && allowed()) failed(problem); }
    finally { finish(operation); }
  }
  useEffect(() => { if (owned && visible && !disabled && !loaded && !busyRef.current && canRead()) void refresh(); }, [identity, owned, visible, disabled]);
  async function execute(ticket: SchemaReviewTicket) {
    if (!loaded || busyRef.current || !allowed()) return;
    if (ticket.action === 'apply' && (!actions.current.canWrite() || !checkRowProposalWrite(scope, sheet))) { setNotice(t('적용 전에 시트의 셀 초안·한글 조합·저장 상태를 확인해 주세요. 입력은 유지됩니다.')); return; }
    const operation = begin(); if (!operation) return; save(ticket);
    try {
      const value = await runSchemaReviewTicket(scope, sheet, ticket, operation.controller.signal);
      if (!current(operation.version, operation.controller.signal) || !allowed()) return;
      setViews(previous => [value, ...previous.filter(item => item.id !== value.id)].slice(0, 20)); setLossReviewed(null);
      if (schemaReviewTicketOutcome(ticket, value)) { save(null, value.id); setNotice(ticket.action === 'prepare' ? t('전체 영향과 실제 차이를 검토한 뒤 적용하거나 폐기해 주세요.') : t('원래 요청의 실제 결과를 확인했습니다.')); }
      if (value.status === 'applied' && value.receipt?.saved) {
        clearAllocation(); initial.current = JSON.stringify(currentColumns.current); awaitingSaved.current = true;
        setMapping({}); setAllowLoss(false); setDescription(t('열 정의와 계산식 변경'));
        if (actions.current.canWrite() && checkRowProposalWrite(scope, sheet)) notifyRowProposalSaved(scope, sheet, value.receipt.operation_id);
        actions.current.onApplied?.(value);
      }
    } catch (problem) {
      if (!current(operation.version, operation.controller.signal) || !allowed()) return;
      failed(problem);
      if (problem instanceof ApiError && [412, 422].includes(problem.status)) {
        save(null); if (ticket.action !== 'prepare') setInvalid(items => [...new Set([...items, ticket.id])]);
        setNotice(t('원래 요청이 적용되지 않았음을 확인했습니다. 입력을 보존했으니 현재 원문과 다시 검토해 주세요.'));
      } else if (!(problem instanceof ApiError) || ![401, 403, 404].includes(problem.status)) setNotice(t('응답을 확인하지 못했습니다. 원래 본문과 키를 보존했으며 같은 요청으로 확인할 수 있습니다.'));
    } finally { finish(operation); }
  }
  async function prepare() {
    if (pending.current || !loaded || !actions.current.canWrite() || !allowed() || !checkRowProposalWrite(scope, sheet)) return;
    const added = columns.filter(column => !column.original); const fingerprint = JSON.stringify(columns.map(column => [column.key, column.original?.id]));
    const operation = begin(); if (!operation) return;
    try {
      let newIds: string[] = [];
      if (added.length) {
        if (!allocation.current) allocation.current = { fingerprint, ticket: mutationTicket({ kinds: added.map(() => 'col' as const) }) };
        if (allocation.current.fingerprint !== fingerprint) throw new ApiError(t('먼저 원래 열 식별자 발급 요청을 확인해 주세요.'), 409);
        rememberAllocation();
        const frozen = allocation.current;
        if (!frozen.ids) {
          const issued = await issueSchemaReviewColumns(scope, sheet, frozen.ticket, operation.controller.signal);
          if (!current(operation.version, operation.controller.signal) || !allowed() || allocation.current !== frozen) return;
          frozen.ids = issued;
        }
        const verified = frozen.ids;
        if (!Array.isArray(verified) || verified.length !== added.length || new Set(verified).size !== verified.length || verified.some(id => typeof id !== 'string' || !/^col_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(id))) throw new ApiError(t('발급된 열 식별자를 확인하지 못했습니다. 같은 요청은 보존했습니다.'), 200);
        rememberAllocation(); newIds = verified;
      }
      if (!current(operation.version, operation.controller.signal) || !allowed()) return;
      let offset = 0; const ids = columns.map(column => column.original?.id ?? newIds[offset++]);
      const authored = schemaColumns(columns, ids); const issuedMap = Object.fromEntries(columns.map((column, index) => [column.key, ids[index]])); const explicit = Object.fromEntries(base.schema.columns.map(column => [column.id, columns.some(item => item.original?.id === column.id) ? column.id : mapping[column.id] ? issuedMap[mapping[column.id]!] ?? mapping[column.id] : null]));
      const ticket = schemaReviewPrepareTicket(scope, base.schema, base.digest, authored, explicit, description, allowLoss);
      clearAllocation();
      // The new columns now retain their issued IDs for all later edits and retries.
      const fixed = columns.map((column, index) => ({ ...column, original: column.original ?? authored[index] }));
      currentColumns.current = fixed; setColumns(fixed); finish(operation); await execute(ticket);
    } catch (problem) { if (current(operation.version, operation.controller.signal) && allowed()) failed(problem); }
    finally { finish(operation); }
  }
  function reset() {
    if (busyRef.current || pending.current || !allowed()) return;
    if (allocation.current && !allocation.current.ids) { setNotice(t('원래 열 식별자 요청을 먼저 확인해 주세요. 작성 내용과 요청은 유지됩니다.')); return; }
    const drafts = actions.current.current.schema.columns.map(columnDraft); setColumns(drafts); initial.current = JSON.stringify(drafts); setBase(structuredClone(actions.current.current)); clearAllocation(); setMapping({}); setAllowLoss(false); setLossReviewed(null); setNotice(t('열 작성 입력을 취소하고 현재 저장된 열을 다시 읽었습니다.'));
  }
  function decide(value: SheetSchemaReviewView, action: 'apply' | 'discard') {
    if (pending.current || action === 'apply' && (invalid.includes(value.id) || !!value.preview?.discarded_values && lossReviewed !== value.id)) return;
    try { void execute(schemaReviewDecisionTicket(value, action)); } catch (problem) { failed(problem); }
  }
  if (!visible) return null;
  const locked = disabled || busy || hasPending || hasAllocation || !owned; const stale = source.digest !== base.digest;
  return <section className="sheet-schema-review doc-card" aria-label={t('열 정의와 계산식')} onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }} onKeyDown={event => { if (event.key === 'Enter' && composing.current) event.preventDefault(); }}>
    <div className="sheet-actions"><h2>{t('열 정의·계산식')}</h2><button type="button" disabled={busy} onClick={() => actions.current.onClose()}>{t('닫기 · 작성 유지')}</button></div>
    <p>{t('기존 열과 행을 고정하고 전체 저장 자료로 변경 영향을 검토합니다. 계산 결과는 원본 값으로 저장하지 않습니다.')}</p>
    {stale && <p className="doc-warning">{t('열 작성 후 저장된 원문이 바뀌었습니다. 입력은 유지하며 대상을 자동으로 바꾸지 않습니다.')}</p>}
    {owned && loaded && <fieldset disabled={locked}>
      {owned && columns.map((column, index) => <ColumnDefinitionFields key={column.key} column={column} index={index} columns={columns} references={references} removable={columns.length > 1} onChange={next => { setColumns(items => items.map(item => item.key === column.key ? next : item)); setLossReviewed(null); }} onRemove={() => { setColumns(items => items.filter(item => item.key !== column.key)); setLossReviewed(null); }} />)}
      <button type="button" disabled={columns.length >= 256} onClick={() => setColumns(items => [...items, newColumn(t('열 {n}', { n: items.length + 1 }))])}>{t('열 추가')}</button>
      {base.schema.columns.filter(column => !columns.some(item => item.original?.id === column.id)).map(old => <label key={old.id}>{t('{label}의 기존 값', { label: old.label })}<select aria-label={t('{label} 기존 값 매핑', { label: old.label })} value={mapping[old.id] ?? ''} onChange={event => setMapping(items => ({ ...items, [old.id]: event.target.value || null }))}><option value="">{t('제거 영향 검토')}</option>{columns.map(column => <option value={column.original?.id ?? column.key} key={column.key}>{t('{label}에 보존', { label: column.label })}</option>)}</select></label>)}
      <label>{t('변경 이유')}<textarea aria-label={t('열 변경 이유')} value={description} maxLength={2000} onChange={event => setDescription(event.target.value)} /></label>
      <label><input type="checkbox" checked={allowLoss} onChange={event => setAllowLoss(event.target.checked)} />{t('기존 값 제거가 필요한 변경도 영향을 검토합니다. 적용하면 커밋 전 변경으로 저장되며, 커밋 전에는 변경 사항 화면의 diff로 이전 값을 확인할 수 있습니다.')}</label>
      <div className="sheet-actions"><button type="button" disabled={stale || !props.canWrite()} onClick={() => { void prepare(); }}>{t('전체 열 변경 검토')}</button><button type="button" onClick={reset}>{t('작성 취소 후 현재 열로 다시 시작')}</button></div>
    </fieldset>}
    {owned && loaded && <FormulaReferencePicker scope={scope} sheetId={sheet} disabled={locked} onChange={setReferences} />}
    <div className="sheet-actions"><button type="button" disabled={disabled || busy || !owned} onClick={() => { void refresh(); }}>{t('저장된 열 검토 확인')}</button>{owned && hasPending && <button type="button" disabled={disabled || busy || !loaded} onClick={() => { if (pending.current) void execute(pending.current); }}>{t('원래 열 변경 요청 그대로 확인')}</button>}</div>
    {owned && loaded && hasAllocation && <button type="button" disabled={disabled || busy || hasPending} onClick={() => { void prepare(); }}>{t('원래 열 식별자 요청 그대로 확인')}</button>}
    {owned && error && <p role="alert" className="doc-error">{error}</p>}{owned && notice && <p role="status" className="doc-notice">{notice}</p>}
    {owned && total !== null && <p>{t('저장된 검토 전체 {total}개 · 이번 확인 {count}개', { total, count: views.length })}</p>}
    {owned && views.map(value => { const preview = invalid.includes(value.id) ? null : value.preview; return <article key={value.id} className="schema-review-card" data-schema-review-id={value.id}>
      <h3>{status[value.status]}</h3><time dateTime={value.created_at}>{shortDateTime(value.created_at)}</time>
      {value.error && <p className="doc-warning">{value.error.message}</p>}
      {preview && <><p>{value.freshness === 'historical' ? t('결정 당시 검토한 원문입니다.') : t('아직 적용하지 않은 실제 변경 전후입니다.')}</p><p>{t('전체 {total}행 · 영향 {affected}행 · 열 추가 {added}개 · 제거 {removed}개 · 제거되는 값 {discarded}개', { total: preview.total_rows, affected: preview.affected_row_ids.length, added: preview.added_column_ids.length, removed: preview.removed_column_ids.length, discarded: preview.discarded_values })}</p>
        <div className="schema-review-table"><table aria-label={t('열 정의 변경 전후')}><thead><tr><th>{t('열')}</th><th>{t('변경 전')}</th><th>{t('변경 후')}</th></tr></thead><tbody>{[...new Set([...preview.before_schema.columns.map(column => column.id), ...preview.after_schema.columns.map(column => column.id)])].map(id => { const before = preview.before_schema.columns.find(column => column.id === id); const after = preview.after_schema.columns.find(column => column.id === id); return <tr key={id}><th>{after?.label ?? before?.label}</th><td>{definition(before)}</td><td>{after ? definition(after) : t('제거')}</td></tr>; })}</tbody></table></div>
        <details><summary>{t('실제 원문 차이')}</summary><pre>{preview.diff || t('변경 없음')}</pre></details>{!!preview.warnings.length && <ul>{preview.warnings.map((warning, index) => <li key={index}>{warning}</li>)}</ul>}
        {!!preview.discarded_values && value.status === 'ready' && <label><input type="checkbox" checked={lossReviewed === value.id} disabled={disabled || busy || hasPending} onChange={event => setLossReviewed(event.target.checked ? value.id : null)} />{t('제거되는 {count}개 값을 확인했습니다.', { count: preview.discarded_values })}</label>}
      </>}
      {value.checkpoint && <p>{t('이전 방식의 변경 전 원문 Git 보존 기록')} · {value.checkpoint.commit_oid.slice(0, 12)}</p>}
      {value.receipt && <p role="status">{t('원본 저장됨 · {state} · 원격 미동기화', { state: value.receipt.committed ? t('커밋됨') : t('커밋 전 변경 · 커밋은 변경 사항 화면에서 합니다') })}</p>}
      <div className="sheet-actions">{value.status === 'ready' && <button type="button" disabled={disabled || busy || hasPending || invalid.includes(value.id) || !!preview?.discarded_values && lossReviewed !== value.id} onClick={() => decide(value, 'apply')}>{t('검토한 열 변경 적용')}</button>}{['ready', 'no_change', 'conflicted'].includes(value.status) && <button type="button" disabled={disabled || busy || hasPending} onClick={() => decide(value, 'discard')}>{t('열 검토 폐기')}</button>}</div>
    </article>; })}
  </section>;
}

import { useEffect, useRef, useState } from 'react';
import { apiMessage } from './apiError';
import type { ProjectScope } from './projectScope';
import type { FormulaReferences } from './FormulaEditor';
import { projectRequest } from './project';
import { readFormulaReferences } from './schemaReview';
import type { ResourceList } from './workspace';
import { t } from './i18n';

export default function FormulaReferencePicker({ scope, sheetId, disabled, onChange }: {
  scope: ProjectScope; sheetId?: string; disabled: boolean; onChange: (value: FormulaReferences) => void;
}) {
  const [catalog, setCatalog] = useState<{ id: string; title: string }[]>([]); const [selected, setSelected] = useState('');
  const [sources, setSources] = useState<FormulaReferences>({ sheets: [] }); const [error, setError] = useState('');
  const [busy, setBusy] = useState(false); const [cursor, setCursor] = useState<string | null>(null); const [total, setTotal] = useState(0);
  const controller = useRef<AbortController | null>(null); const scopeIdentity = `${scope.projectId}`; const identity = useRef(scopeIdentity); identity.current = scopeIdentity;
  const actions = useRef({ disabled, onChange }); actions.current = { disabled, onChange };
  useEffect(() => () => { controller.current?.abort(); }, [scopeIdentity]);
  async function load(rows = false, next = false) {
    if (busy || actions.current.disabled) return;
    controller.current?.abort(); const signal = new AbortController(); controller.current = signal; setBusy(true); setError('');
    try {
      if (!rows) {
        const value = await projectRequest<ResourceList>(`/projects/${encodeURIComponent(scope.projectId)}/resources?kind=sheet&limit=1000`, { signal: signal.signal });
        if (signal.signal.aborted || identity.current !== scopeIdentity || actions.current.disabled) return;
        setCatalog(value.items.map(item => ({ id: item.id, title: item.title })));
      } else if (selected) {
        const value = await readFormulaReferences(scope, sheetId ?? selected, selected, signal.signal, next && cursor ? cursor : undefined);
        if (signal.signal.aborted || identity.current !== scopeIdentity || actions.current.disabled) return;
        const entry = { id: selected, title: value.schema.schema.title, columns: value.schema.schema.columns.map(column => ({ id: column.id, label: column.label })), rows: value.query.rows.map(row => ({ id: row.row_id, title: Object.values(row.values).filter(item => item !== null).slice(0, 2).map(String).join(' · ').slice(0, 160) || t('값 없는 행') })) };
        const old = sources.sheets.find(sheet => sheet.id === selected);
        if (next && old) entry.rows = [...old.rows, ...entry.rows.filter(row => !old.rows.some(item => item.id === row.id))];
        const result = { sheets: [...sources.sheets.filter(sheet => sheet.id !== selected), entry] };
        setSources(result); actions.current.onChange(result); setCursor(value.query.next_cursor); setTotal(value.query.total_count);
      }
    } catch (problem) { if (!signal.signal.aborted && identity.current === scopeIdentity) setError(apiMessage(problem)); }
    finally { if (!signal.signal.aborted && identity.current === scopeIdentity) setBusy(false); }
  }
  return <details className="formula-reference-picker"><summary>{t('다른 행·시트의 값 참조')}</summary><p>{t('참조할 자료를 직접 읽고 고정된 행·열을 선택합니다. 목록에 없는 자료를 추측하지 않습니다.')}</p>
    <button type="button" disabled={disabled || busy} onClick={() => { void load(); }}>{t('참조 시트 목록 읽기')}</button>
    {!!catalog.length && <><select aria-label={t('계산식 참조 시트')} value={selected} disabled={disabled || busy} onChange={event => { setSelected(event.target.value); setCursor(null); setTotal(0); }}><option value="">{t('시트를 선택해 주세요')}</option>{catalog.map(sheet => <option value={sheet.id} key={sheet.id}>{sheet.title}</option>)}</select><button type="button" disabled={disabled || busy || !selected} onClick={() => { void load(true); }}>{t('선택 시트의 열·행 읽기')}</button></>}
    {!!total && <p>{t('선택 시트 전체 {total}행 · 후보 {candidates}행을 확인했습니다.', { total, candidates: sources.sheets.find(sheet => sheet.id === selected)?.rows.length ?? 0 })}</p>}
    {cursor && <button type="button" disabled={disabled || busy || (sources.sheets.find(sheet => sheet.id === selected)?.rows.length ?? 0) >= 1000} onClick={() => { void load(true, true); }}>{t('다음 참조 행 읽기')}</button>}
    {error && <p role="alert">{error}</p>}
  </details>;
}

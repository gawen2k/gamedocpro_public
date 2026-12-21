import { useRef, useState, type FormEvent } from 'react';
import { isComposing } from './editor';
import { t } from './i18n';
import { parseCell, scalarText, type Column, type SheetSchema } from './sheet';
import { FormulaEditor, formulaDraft, formulaNode, newFormula, type FormulaDraft, type FormulaReferences } from './FormulaEditor';
import FormulaReferencePicker from './FormulaReferencePicker';
import type { ProjectScope } from './projectScope';
import './sheet-authoring.css';

export interface ColumnDraft { key: string; label: string; kind: Column['kind']; nullable: boolean; minimum: string; maximum: string; scale: string; enumValues: string; refKind: 'row' | 'doc' | 'sheet' | 'asset'; description: string; unit: string; editable: boolean; defaultValue: string | null; rounding: 'half_even' | 'half_up' | 'down'; unique: boolean; formula: FormulaDraft | null; original?: Column }
export function newColumn(label = t('이름'), kind: ColumnDraft['kind'] = 'text'): ColumnDraft {
  return { key: crypto.randomUUID(), label, kind, nullable: kind === 'ref' || kind === 'asset_ref', minimum: '', maximum: '', scale: '2', enumValues: '', refKind: 'doc', description: '', unit: '', editable: kind !== 'formula', defaultValue: null, rounding: 'half_even', unique: false, formula: kind === 'formula' ? newFormula() : null };
}
export function columnDraft(column: Column): ColumnDraft {
  return { key: column.id, label: column.label, kind: column.kind, nullable: column.nullable, minimum: column.constraints?.minimum == null ? '' : String(column.constraints.minimum), maximum: column.constraints?.maximum == null ? '' : String(column.constraints.maximum), scale: String(column.constraints?.scale ?? 2), enumValues: column.constraints?.enum_values?.join('\n') ?? '', refKind: column.constraints?.ref_kind ?? 'doc', description: column.description, unit: column.unit ?? '', editable: column.editable, defaultValue: column.default == null ? null : scalarText(column.default), rounding: column.constraints?.rounding ?? 'half_even', unique: column.constraints?.unique ?? false, formula: column.formula ? formulaDraft(column.formula) : null, original: structuredClone(column) };
}
export function schemaColumns(drafts: ColumnDraft[], ids: string[]): Column[] {
  if (!drafts.length) throw new Error(t('열을 하나 이상 추가해 주세요.'));
  if (drafts.length !== ids.length || new Set(ids).size !== ids.length) throw new Error(t('열의 고정 식별자를 다시 확인해 주세요.'));
  const mapping = Object.fromEntries(drafts.map((draft, index) => [draft.key, ids[index]]));
  return drafts.map((draft, index) => {
    if (!draft.label.trim()) throw new Error(t('열 이름을 입력해 주세요.'));
    const original = draft.original; const previous = original ? columnDraft(original) : null;
    const constraints: NonNullable<Column['constraints']> = structuredClone(original?.constraints ?? {});
    if (draft.kind === 'integer') for (const field of ['minimum', 'maximum'] as const) if (draft[field] !== '') {
      if (!/^-?\d+$/.test(draft[field]) || !Number.isSafeInteger(Number(draft[field]))) throw new Error(t('최소값과 최대값은 안전한 정수로 입력해 주세요.'));
      constraints[field] = Number(draft[field]);
    } else if (previous && previous[field] !== draft[field]) constraints[field] = null;
    if (constraints.minimum != null && constraints.maximum != null && constraints.minimum > constraints.maximum) throw new Error(t('최대값은 최소값 이상이어야 합니다.'));
    if (draft.kind === 'decimal') { if (!/^\d+$/.test(draft.scale) || Number(draft.scale) > 28) throw new Error(t('소수 자릿수는 0~28로 입력해 주세요.')); constraints.scale = Number(draft.scale); constraints.rounding = draft.rounding; }
    if (draft.kind === 'enum' && (!previous || draft.kind !== previous.kind || draft.enumValues !== previous.enumValues)) { const values = draft.enumValues.split(/\r?\n/).map(value => value.trim()).filter(Boolean); if (!values.length || new Set(values).size !== values.length) throw new Error(t('허용값을 줄마다 하나씩 중복 없이 입력해 주세요.')); constraints.enum_values = values; }
    if (draft.kind === 'ref') constraints.ref_kind = draft.refKind;
    if (!previous || previous.unique !== draft.unique) constraints.unique = draft.unique;
    const column: Column = original ? structuredClone(original) : { id: ids[index], label: draft.label.trim(), kind: draft.kind, description: draft.description, nullable: draft.nullable, editable: draft.kind !== 'formula' && draft.editable, constraints, default: null, unit: draft.unit || null, formula: null };
    column.id = ids[index];
    for (const field of ['label', 'kind', 'description', 'nullable', 'editable'] as const) if (!previous || draft[field] !== previous[field]) Object.assign(column, { [field]: field === 'label' ? draft.label.trim() : draft[field] });
    if (!previous || draft.unit !== previous.unit) column.unit = draft.unit || null;
    if (!previous || JSON.stringify(constraints) !== JSON.stringify(original?.constraints ?? {})) column.constraints = constraints;
    if (draft.kind === 'formula') {
      if (!draft.formula) throw new Error(t('계산식을 작성해 주세요.'));
      column.editable = false;
      const formula = formulaNode(draft.formula, mapping);
      if (!previous || previous.kind !== 'formula' || JSON.stringify(formula) !== JSON.stringify(original?.formula)) column.formula = formula;
      if (!previous || previous.kind !== 'formula') column.default = null;
    } else {
      if (original?.kind === 'formula' || !original) column.formula = null;
      if (!previous || draft.defaultValue !== previous.defaultValue || draft.kind !== previous.kind) column.default = draft.defaultValue === null ? null : parseCell(column, draft.defaultValue);
    }
    return column;
  });
}

export function ColumnDefinitionFields({ column, index, columns, references, locked, onChange, onRemove, removable = true }: {
  column: ColumnDraft; index: number; columns: ColumnDraft[]; references?: FormulaReferences; locked?: boolean;
  onChange: (value: ColumnDraft) => void; onRemove: () => void; removable?: boolean;
}) {
  const update = (change: Partial<ColumnDraft>) => onChange({ ...column, ...change });
  return <fieldset className="sheet-column-card" aria-label={t('열 {n} 설정', { n: index + 1 })} disabled={locked}>
    <div className="sheet-form-row"><label>{t('열 이름')}<input aria-label={t('열 {n} 이름', { n: index + 1 })} value={column.label} onChange={event => update({ label: event.target.value })} required /></label>
      <label>{t('열 형식')}<select aria-label={t('열 {n} 형식', { n: index + 1 })} value={column.kind} onChange={event => { const kind = event.target.value as Column['kind']; update({ kind, ...(kind === 'formula' ? { editable: false, formula: column.formula ?? newFormula() } : {}) }); }}>
        <option value="text">{t('텍스트')}</option><option value="integer">{t('정수')}</option><option value="decimal">{t('소수')}</option><option value="boolean">{t('참 / 거짓')}</option><option value="enum">{t('선택 목록')}</option><option value="ref">{t('자료 참조')}</option><option value="asset_ref">{t('미디어 참조')}</option><option value="formula">{t('계산 결과')}</option>
      </select></label>
      <label><input type="checkbox" checked={column.nullable} onChange={event => update({ nullable: event.target.checked })} />{t('값 없음 허용')}</label>
      <button type="button" disabled={!removable} onClick={onRemove}>{t('열 삭제')}</button>
    </div>
    <label>{t('열 설명')}<textarea aria-label={t('열 {n} 설명', { n: index + 1 })} value={column.description} onChange={event => update({ description: event.target.value })} /></label>
    <div className="sheet-form-row"><label>{t('단위')}<input aria-label={t('열 {n} 단위', { n: index + 1 })} value={column.unit} onChange={event => update({ unit: event.target.value })} /></label>
      <label><input type="checkbox" disabled={column.kind === 'formula'} checked={column.kind !== 'formula' && column.editable} onChange={event => update({ editable: event.target.checked })} />{t('직접 편집 허용')}</label>
      <label><input type="checkbox" checked={column.unique} onChange={event => update({ unique: event.target.checked })} />{t('중복 값 제한')}</label>
    </div>
    {column.kind === 'integer' && <div className="sheet-form-row"><label>{t('최소값')}<input aria-label={t('열 {n} 최소값', { n: index + 1 })} value={column.minimum} onChange={event => update({ minimum: event.target.value })} /></label><label>{t('최대값')}<input aria-label={t('열 {n} 최대값', { n: index + 1 })} value={column.maximum} onChange={event => update({ maximum: event.target.value })} /></label></div>}
    {column.kind === 'decimal' && <div className="sheet-form-row"><label>{t('소수 자릿수')}<input aria-label={t('열 {n} 소수 자릿수', { n: index + 1 })} inputMode="numeric" value={column.scale} onChange={event => update({ scale: event.target.value })} /></label><label>{t('반올림 방식')}<select aria-label={t('열 {n} 반올림 방식', { n: index + 1 })} value={column.rounding} onChange={event => update({ rounding: event.target.value as ColumnDraft['rounding'] })}><option value="half_even">{t('정확히 절반이면 짝수 쪽')}</option><option value="half_up">{t('정확히 절반이면 올림')}</option><option value="down">{t('소수 버림')}</option></select></label></div>}
    {column.kind === 'enum' && <label>{t('허용값 (줄마다 하나)')}<textarea aria-label={t('열 {n} 허용값', { n: index + 1 })} value={column.enumValues} onChange={event => update({ enumValues: event.target.value })} /></label>}
    {column.kind === 'ref' && <label>{t('참조 자료 종류')}<select aria-label={t('열 {n} 참조 종류', { n: index + 1 })} value={column.refKind} onChange={event => update({ refKind: event.target.value as ColumnDraft['refKind'] })}><option value="doc">{t('문서')}</option><option value="sheet">{t('시트')}</option><option value="row">{t('행')}</option><option value="asset">{t('미디어')}</option></select></label>}
    {column.kind === 'formula' && column.formula ? <FormulaEditor value={column.formula} columns={columns.map(item => ({ id: item.key, label: item.label }))} references={references} label={t('열 {n} 계산식', { n: index + 1 })} onChange={formula => update({ formula })} />
      : column.kind !== 'formula' && <label>{t('기본값')}<input aria-label={t('열 {n} 기본값', { n: index + 1 })} disabled={column.defaultValue === null} value={column.defaultValue ?? ''} onChange={event => update({ defaultValue: event.target.value })} /><span><input type="checkbox" aria-label={t('열 {n} 기본값 없음', { n: index + 1 })} checked={column.defaultValue === null} onChange={event => update({ defaultValue: event.target.checked ? null : column.kind === 'boolean' ? 'false' : column.kind === 'integer' ? '0' : '' })} />{t('기본값 없음')}</span></label>}
  </fieldset>;
}

export function SheetCreateForm({ title, description, columns, locked, pending, onTitle, onDescription, onColumns, onCancel, onCreate, scope }: {
  title: string; description: string; columns: ColumnDraft[]; locked: boolean; pending: boolean;
  onTitle: (value: string) => void; onDescription: (value: string) => void; onColumns: (value: ColumnDraft[]) => void;
  onCancel: () => void; onCreate: (event: FormEvent) => void; scope?: ProjectScope;
}) {
  const [references, setReferences] = useState<FormulaReferences>({ sheets: [] });
  function update(key: string, change: Partial<ColumnDraft>) { onColumns(columns.map(column => column.key === key ? { ...column, ...change } : column)); }
  return <form className="sheet-create doc-card" aria-label={t('새 시트 설정')} onSubmit={onCreate} onKeyDown={event => { if (event.key === 'Enter' && isComposing(event.nativeEvent)) event.preventDefault(); }}>
    <p className="doc-eyebrow">{t('새 데이터 시트')}</p><h1>{t('비교할 기획을 표로 만드세요.')}</h1>
    <fieldset disabled={locked}><label>{t('시트 제목')}<input aria-label={t('시트 제목')} required value={title} onChange={event => onTitle(event.target.value)} /></label><label>{t('시트 설명')}<textarea aria-label={t('시트 설명')} rows={3} value={description} onChange={event => onDescription(event.target.value)} /></label>
      <h2>{t('열 설정')}</h2>{columns.map((column, index) => <ColumnDefinitionFields key={column.key} column={column} index={index} columns={columns} references={references} removable={columns.length > 1} onChange={value => update(column.key, value)} onRemove={() => onColumns(columns.filter(item => item.key !== column.key))} />)}<button type="button" onClick={() => onColumns([...columns, newColumn(t('열 {n}', { n: columns.length + 1 }))])}>{t('열 추가')}</button>
    </fieldset>{scope && columns.some(column => column.kind === 'formula') && <FormulaReferencePicker scope={scope} disabled={locked} onChange={setReferences} />}<div className="doc-form-actions"><button type="button" disabled={locked} onClick={onCancel}>{t('작성 취소')}</button><button className="doc-primary" disabled={pending || !title.trim()}>{pending ? t('생성 중…') : t('시트 만들기')}</button></div>
  </form>;
}

export function SheetValueInput({ column, value, disabled, label, onChange, choices = [] }: {
  column: Column; value: string | null; disabled?: boolean; label: string; onChange: (value: string | null) => void; choices?: { id: string; title: string }[];
}) {
  const common = { 'aria-label': label, disabled, value: value ?? '', onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>) => onChange(event.target.value) };
  return <div className="sheet-value-input">{column.kind === 'enum' || column.kind === 'boolean' ? <select {...common}><option value="" disabled>{t('선택해 주세요')}</option>{(column.kind === 'boolean' ? ['true', 'false'] : column.constraints?.enum_values ?? []).map(item => <option value={item} key={item}>{item}</option>)}</select>
    : column.kind === 'ref' || column.kind === 'asset_ref' ? <select {...common}><option value="">{t('자료를 선택해 주세요')}</option>{value && !choices.some(choice => choice.id === value) && <option value={value}>{t('현재 연결한 자료')}</option>}{choices.map(choice => <option key={choice.id} value={choice.id}>{choice.title}</option>)}</select>
    : column.kind === 'text' ? <textarea {...common} rows={2} spellCheck={false} /> : <input {...common} inputMode={column.kind === 'decimal' ? 'decimal' : 'numeric'} />}
    {column.nullable && <label className="sheet-check"><input type="checkbox" aria-label={t('{label} 값 없음', { label })} checked={value === null} disabled={disabled} onChange={event => onChange(event.target.checked ? null : '')} />{t('값 없음')}</label>}
  </div>;
}

export function SheetRowForm({ schema, inputs, pending, uncertain, choices, onInputs, onSubmit, onCancel }: {
  schema: SheetSchema; inputs: Record<string, string | null>; pending: boolean; uncertain: boolean;
  choices: { id: string; title: string }[]; onInputs: (value: Record<string, string | null>) => void; onSubmit: (event: FormEvent) => void; onCancel: () => void;
}) {
  const composing = useRef(false);
  return <form className="sheet-row-form doc-card" aria-label={t('행 추가')} onSubmit={onSubmit} onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }} onKeyDown={event => { if (event.key === 'Enter' && (composing.current || isComposing(event.nativeEvent))) event.preventDefault(); }}>
    <h2>{t('새 행')}</h2><fieldset disabled={pending || uncertain}>{schema.columns.filter(column => column.kind !== 'formula').map(column => <label key={column.id}>{column.label}<SheetValueInput column={column} label={t('{label} 새 행 값', { label: column.label })} value={inputs[column.id] ?? null} disabled={pending || uncertain} choices={choices} onChange={value => onInputs({ ...inputs, [column.id]: value })} /></label>)}</fieldset>
    <div className="doc-form-actions"><button type="button" disabled={pending || uncertain} onClick={onCancel}>{t('행 작성 취소')}</button><button className="doc-primary" disabled={pending}>{pending ? t('저장 중…') : uncertain ? t('같은 행 다시 저장') : t('행 저장')}</button></div>
  </form>;
}

export function rowInputValues(values: Record<string, string | number | boolean | null>): Record<string, string | null> {
  return Object.fromEntries(Object.entries(values).map(([id, value]) => [id, value === null ? null : scalarText(value)]));
}

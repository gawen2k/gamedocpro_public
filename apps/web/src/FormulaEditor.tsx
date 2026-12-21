import type { Column } from './sheet';
import { t } from './i18n';
import type { FormulaCall, FormulaColumn, FormulaLiteral } from '../../../packages/contracts/http-types';

export type FormulaNode = FormulaCall | FormulaColumn | FormulaLiteral;
type Operation = FormulaCall['op'];
type ValueKind = 'integer' | 'decimal' | 'text' | 'boolean' | 'null' | 'sheet' | 'row' | 'target_column';
export type FormulaDraft = { key: string } & (
  { op: 'literal'; kind: ValueKind; text: string } | { op: 'column'; columnId: string }
  | { op: Operation; args: FormulaDraft[] }
);
export type FormulaReferences = { sheets: { id: string; title: string; columns: { id: string; label: string }[]; rows: { id: string; title: string }[] }[] };
export const formulaOperations: Record<Operation, string> = {
  add: t('더하기'), subtract: t('빼기'), multiply: t('곱하기'), divide: t('나누기'), eq: t('같음'), lt: t('작음'), lte: t('이하'), gt: t('큼'), gte: t('이상'),
  min: t('최솟값'), max: t('최댓값'), round: t('반올림'), coalesce: t('첫 번째 유효한 값'), lookup: t('참조값 찾기'),
};
const binary = new Set<Operation>(['subtract', 'divide', 'eq', 'lt', 'lte', 'gt', 'gte', 'round']);
const key = () => crypto.randomUUID();
export const newFormula = (): FormulaDraft => ({ key: key(), op: 'literal', kind: 'integer', text: '0' });
export function formulaDraft(value: FormulaNode, depth = 0): FormulaDraft {
  if (depth > 32) throw new Error(t('계산식의 깊이를 확인해 주세요.'));
  if (value.op === 'column') return { key: key(), op: 'column', columnId: value.column_id };
  if (value.op === 'literal') {
    const kind: ValueKind = value.value === null ? 'null' : typeof value.value === 'number' ? 'integer' : typeof value.value === 'boolean' ? 'boolean' : /^sheet_/.test(value.value) ? 'sheet' : /^row_/.test(value.value) ? 'row' : /^col_/.test(value.value) ? 'target_column' : 'text';
    return { key: key(), op: 'literal', kind, text: value.value === null ? '' : String(value.value) };
  }
  return { key: key(), op: value.op, args: value.args.map(child => formulaDraft(child, depth + 1)) };
}
export function formulaNode(draft: FormulaDraft, ids: Record<string, string> = {}, budget = { nodes: 0 }, depth = 0): FormulaNode {
  if (++budget.nodes > 512 || depth > 32) throw new Error(t('계산식이 너무 큽니다. 식을 나누어 작성해 주세요.'));
  if (draft.op === 'column') {
    const id = ids[draft.columnId] ?? draft.columnId;
    if (!/^col_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(id)) throw new Error(t('계산할 열을 선택해 주세요.'));
    return { op: 'column', column_id: id };
  }
  if (draft.op === 'literal') {
    if (draft.kind === 'null') return { op: 'literal', value: null };
    if (draft.kind === 'boolean') {
      if (!['true', 'false'].includes(draft.text)) throw new Error(t('참 또는 거짓을 선택해 주세요.'));
      return { op: 'literal', value: draft.text === 'true' };
    }
    if (draft.kind === 'integer') {
      if (!/^-?(?:0|[1-9][0-9]*)$/.test(draft.text) || !Number.isSafeInteger(Number(draft.text))) throw new Error(t('계산식의 정수를 정확한 범위로 입력해 주세요.'));
      return { op: 'literal', value: Number(draft.text) };
    }
    if (draft.kind === 'decimal' && !/^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$/.test(draft.text)) throw new Error(t('계산식의 소수는 지수나 쉼표 없이 입력해 주세요.'));
    const value = draft.kind === 'target_column' ? ids[draft.text] ?? draft.text : draft.text;
    if (['sheet', 'row', 'target_column'].includes(draft.kind) && !new RegExp(`^${draft.kind === 'target_column' ? 'col' : draft.kind}_[A-Za-z0-9][A-Za-z0-9_-]*$`).test(value)) throw new Error(t('참조할 자료를 선택해 주세요.'));
    return { op: 'literal', value };
  }
  if (!Object.hasOwn(formulaOperations, draft.op) || (binary.has(draft.op) ? draft.args.length !== 2 : draft.op === 'lookup' ? ![2, 3].includes(draft.args.length) : draft.args.length < 1 || draft.args.length > 32)) throw new Error(t('계산에 필요한 값의 개수를 확인해 주세요.'));
  return { op: draft.op, args: draft.args.map(child => formulaNode(child, ids, budget, depth + 1)) };
}
function replacement(op: FormulaDraft['op'], columns: Pick<Column, 'id' | 'label'>[]): FormulaDraft {
  if (op === 'literal') return newFormula();
  if (op === 'column') return { key: key(), op, columnId: columns[0]?.id ?? '' };
  if (op === 'lookup') return { key: key(), op, args: [{ key: key(), op: 'literal', kind: 'row', text: '' }, { key: key(), op: 'literal', kind: 'target_column', text: '' }] };
  return { key: key(), op, args: [newFormula(), op === 'round' ? { key: key(), op: 'literal', kind: 'integer', text: '2' } : newFormula()] };
}
export function FormulaEditor({ value, columns, references, disabled = false, label = t('계산식'), onChange, depth = 0 }: {
  value: FormulaDraft; columns: Pick<Column, 'id' | 'label'>[]; references?: FormulaReferences; disabled?: boolean;
  label?: string; onChange: (value: FormulaDraft) => void; depth?: number;
}) {
  if (depth > 32) return <p role="alert">{t('계산식의 깊이를 줄여 주세요. 기존 식은 보존했습니다.')}</p>;
  const update = (child: FormulaDraft) => onChange({ ...child, key: value.key });
  const referenceOptions = value.op === 'literal' && value.kind === 'sheet' ? references?.sheets.map(sheet => ({ id: sheet.id, title: sheet.title }))
    : value.op === 'literal' && value.kind === 'row' ? references?.sheets.flatMap(sheet => sheet.rows.map(row => ({ id: row.id, title: `${sheet.title} · ${row.title}` })))
      : references?.sheets.flatMap(sheet => sheet.columns.map(column => ({ id: column.id, title: `${sheet.title} · ${column.label}` }))) ?? [];
  return <fieldset className="formula-editor" aria-label={label} disabled={disabled}>
    <legend>{label}</legend>
    <label>{t('구성')}<select aria-label={t('{label} 구성', { label })} value={value.op} onChange={event => update(replacement(event.target.value as FormulaDraft['op'], columns))}>
      <option value="literal">{t('직접 입력한 값')}</option><option value="column">{t('현재 행의 열')}</option>
      {Object.entries(formulaOperations).map(([op, title]) => <option key={op} value={op}>{title}</option>)}
    </select></label>
    {value.op === 'literal' ? <>
      <label>{t('값 종류')}<select aria-label={t('{label} 값 종류', { label })} value={value.kind} onChange={event => update({ ...value, kind: event.target.value as ValueKind, text: event.target.value === 'boolean' ? 'true' : '' })}>
        <option value="integer">{t('정수')}</option><option value="decimal">{t('정확한 소수')}</option><option value="text">{t('텍스트')}</option><option value="boolean">{t('참 / 거짓')}</option><option value="null">{t('값 없음')}</option><option value="sheet">{t('참조 시트')}</option><option value="row">{t('참조 행')}</option><option value="target_column">{t('참조할 열')}</option>
      </select></label>
      {value.kind === 'boolean' ? <select aria-label={t('{label} 값', { label })} value={value.text} onChange={event => update({ ...value, text: event.target.value })}><option value="true">{t('참')}</option><option value="false">{t('거짓')}</option></select>
        : ['sheet', 'row', 'target_column'].includes(value.kind) ? <select aria-label={t('{label} 참조 대상', { label })} value={value.text} onChange={event => update({ ...value, text: event.target.value })}><option value="">{t('자료를 선택해 주세요')}</option>{value.text && !referenceOptions?.some(item => item.id === value.text) && <option value={value.text}>{t('기존에 지정한 자료')}</option>}{referenceOptions?.map(item => <option key={item.id} value={item.id}>{item.title}</option>)}</select>
          : value.kind !== 'null' && <input aria-label={t('{label} 값', { label })} value={value.text} inputMode={value.kind === 'integer' ? 'numeric' : value.kind === 'decimal' ? 'decimal' : 'text'} onChange={event => update({ ...value, text: event.target.value })} />}
    </> : value.op === 'column' ? <label>{t('열')}<select aria-label={t('{label} 열', { label })} value={value.columnId} onChange={event => update({ ...value, columnId: event.target.value })}><option value="">{t('열을 선택해 주세요')}</option>{value.columnId && !columns.some(column => column.id === value.columnId) && <option value={value.columnId}>{t('기존에 지정한 열')}</option>}{columns.map(column => <option key={column.id} value={column.id}>{column.label}</option>)}</select></label>
      : <>
        {value.op === 'lookup' && <><p>{t('참조 행과 열을 선택합니다. 현재 행의 행 참조 열을 사용하거나 고정된 행을 선택할 수 있습니다.')}</p><label><input type="checkbox" checked={value.args.length === 3} onChange={event => update({ ...value, args: event.target.checked ? [{ key: key(), op: 'literal', kind: 'sheet', text: '' }, ...value.args] : value.args.slice(-2) })} />{t('대상 시트도 고정')}</label></>}
        {value.op === 'round' && <p>{t('첫 값은 반올림할 수, 두 번째 값은 0~28 사이의 소수 자릿수입니다.')}</p>}
        {value.args.map((child, index) => <div className="formula-operand" key={child.key}>
          <FormulaEditor value={child} columns={columns} references={references} label={t('{label} {index}번째 값', { label, index: index + 1 })} onChange={next => update({ ...value, args: value.args.map((item, offset) => offset === index ? next : item) })} depth={depth + 1} />
          {!binary.has(value.op) && value.op !== 'lookup' && <button type="button" disabled={value.args.length < 2} onClick={() => update({ ...value, args: value.args.filter((_, offset) => offset !== index) })}>{t('이 값 제거')}</button>}
        </div>)}
        {!binary.has(value.op) && value.op !== 'lookup' && <button type="button" disabled={value.args.length >= 32 || depth >= 32} onClick={() => update({ ...value, args: [...value.args, newFormula()] })}>{t('계산할 값 추가')}</button>}
      </>}
  </fieldset>;
}

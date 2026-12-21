import { ApiError } from './apiError';
import { t } from './i18n';
import type { ProjectScope } from './projectScope';
import { validSearchScope } from './search';

export const beforeRowProposalApplyEvent = 'gdp:before-row-proposal-apply';
export const rowProposalSavedEvent = 'gdp:row-proposal-saved';
type Target = { scope: ProjectScope; sheetId: string };
const sheetId = /^sheet_[A-Za-z0-9][A-Za-z0-9_-]*$/;
const operationId = /^op_[A-Za-z0-9][A-Za-z0-9_-]*$/;
function target(value: unknown): value is Target {
  return !!value && typeof value === 'object' && 'scope' in value && validSearchScope(value.scope) && 'sheetId' in value && typeof value.sheetId === 'string' && sheetId.test(value.sheetId);
}
function matches(value: unknown, scope: ProjectScope, id: string): value is Target {
  return target(value) && value.scope.projectId === scope.projectId && value.sheetId === id;
}
export function checkRowProposalWrite(scope: ProjectScope, id: string) {
  const detail = { scope, sheetId: id }; if (!target(detail)) throw new ApiError(t('변경안을 적용할 프로젝트와 시트를 확인해 주세요.'), 422);
  return window.dispatchEvent(new CustomEvent(beforeRowProposalApplyEvent, { cancelable: true, detail }));
}
export function notifyRowProposalSaved(scope: ProjectScope, id: string, operation: string) {
  const detail = { scope, sheetId: id, operationId: operation }; if (!target(detail) || !operationId.test(operation)) throw new ApiError(t('행 변경안의 원본 저장 영수증을 확인할 수 없습니다.'), 422);
  window.dispatchEvent(new CustomEvent(rowProposalSavedEvent, { detail }));
  window.dispatchEvent(new CustomEvent('gdp:operation-saved', { detail: { scope, operationId: operation } }));
}
export function installRowProposalGuard(scope: ProjectScope, id: string, blocked: () => boolean, onBlocked: () => void, onSaved: () => void) {
  const apply = (event: Event) => { const value: unknown = (event as CustomEvent).detail; if (matches(value, scope, id) && blocked()) { event.preventDefault(); onBlocked(); } };
  const saved = (event: Event) => { const value: unknown = (event as CustomEvent).detail; if (matches(value, scope, id) && 'operationId' in value && typeof value.operationId === 'string' && operationId.test(value.operationId)) onSaved(); };
  window.addEventListener(beforeRowProposalApplyEvent, apply); window.addEventListener(rowProposalSavedEvent, saved);
  return () => { window.removeEventListener(beforeRowProposalApplyEvent, apply); window.removeEventListener(rowProposalSavedEvent, saved); };
}

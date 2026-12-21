import { t } from './i18n';
import { ApiError } from './apiError';
import type { ProjectScope } from './projectScope';
import { validSearchScope } from './search';

export const beforeProposalApplyEvent = 'gdp:before-proposal-apply';
export const proposalSavedEvent = 'gdp:proposal-saved';
type Target = { scope: ProjectScope; documentId: string };
const documentId = /^doc_[A-Za-z0-9][A-Za-z0-9_-]*$/;
const operationId = /^op_[A-Za-z0-9][A-Za-z0-9_-]*$/;
function target(value: unknown): value is Target {
  return !!value && typeof value === 'object' && 'scope' in value && validSearchScope(value.scope) && 'documentId' in value && typeof value.documentId === 'string' && documentId.test(value.documentId);
}
function matches(value: unknown, scope: ProjectScope, id: string): value is Target {
  return target(value) && value.scope.projectId === scope.projectId && value.documentId === id;
}
export function checkProposalWrite(scope: ProjectScope, id: string) {
  const detail = { scope, documentId: id }; if (!target(detail)) throw new ApiError(t('변경안을 적용할 프로젝트와 문서를 확인해 주세요.'), 422);
  return window.dispatchEvent(new CustomEvent(beforeProposalApplyEvent, { cancelable: true, detail }));
}
export function notifyProposalSaved(scope: ProjectScope, id: string, operation: string) {
  const detail = { scope, documentId: id, operationId: operation }; if (!target(detail) || !operationId.test(operation)) throw new ApiError(t('변경안의 원본 저장 영수증을 확인할 수 없습니다.'), 422);
  window.dispatchEvent(new CustomEvent(proposalSavedEvent, { detail }));
  window.dispatchEvent(new CustomEvent('gdp:operation-saved', { detail: { scope, operationId: operation } }));
}
export function installProposalGuard(scope: ProjectScope, id: string, blocked: () => boolean, onBlocked: () => void, onSaved: () => void) {
  const apply = (event: Event) => { const value: unknown = (event as CustomEvent).detail; if (matches(value, scope, id) && blocked()) { event.preventDefault(); onBlocked(); } };
  const saved = (event: Event) => { const value: unknown = (event as CustomEvent).detail; if (matches(value, scope, id) && 'operationId' in value && typeof value.operationId === 'string' && operationId.test(value.operationId)) onSaved(); };
  window.addEventListener(beforeProposalApplyEvent, apply); window.addEventListener(proposalSavedEvent, saved);
  return () => { window.removeEventListener(beforeProposalApplyEvent, apply); window.removeEventListener(proposalSavedEvent, saved); };
}

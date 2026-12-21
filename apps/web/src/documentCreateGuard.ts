import { ApiError } from './apiError';
import type { ProjectScope } from './projectScope';
import { validSearchScope } from './search';
import { t } from './i18n';

export const beforeDocumentCreateEvent = 'gdp:before-document-create';
export const documentCreatedEvent = 'gdp:document-created';
type Created = { scope: ProjectScope; documentId: string; operationId: string };
const documentId = /^doc_[A-Za-z0-9][A-Za-z0-9_-]*$/;
const operationId = /^op_[A-Za-z0-9][A-Za-z0-9_-]*$/;
function matches(value: unknown, scope: ProjectScope): value is { scope: ProjectScope } {
  return !!value && typeof value === 'object' && 'scope' in value && validSearchScope(value.scope) && value.scope.projectId === scope.projectId;
}
export function checkDocumentCreate(scope: ProjectScope) {
  if (!validSearchScope(scope)) throw new ApiError(t('새 문서를 만들 프로젝트를 확인해 주세요.'), 422);
  return window.dispatchEvent(new CustomEvent(beforeDocumentCreateEvent, { cancelable: true, detail: { scope } }));
}
export function notifyDocumentCreated(scope: ProjectScope, id: string, operation: string) {
  if (!validSearchScope(scope) || !documentId.test(id) || !operationId.test(operation)) throw new ApiError(t('새 문서의 원본 저장 영수증을 확인할 수 없습니다.'), 422);
  window.dispatchEvent(new CustomEvent<Created>(documentCreatedEvent, { detail: { scope, documentId: id, operationId: operation } }));
  window.dispatchEvent(new CustomEvent('gdp:operation-saved', { detail: { scope, operationId: operation } }));
}
export function installDocumentCreateGuard(scope: ProjectScope, blocked: () => boolean, onBlocked: () => void, onCreated: () => void) {
  const create = (event: Event) => { if (matches((event as CustomEvent).detail, scope) && blocked()) { event.preventDefault(); onBlocked(); } };
  const saved = (event: Event) => { const value: unknown = (event as CustomEvent).detail; if (matches(value, scope) && 'documentId' in value && typeof value.documentId === 'string' && documentId.test(value.documentId) && 'operationId' in value && typeof value.operationId === 'string' && operationId.test(value.operationId)) onCreated(); };
  window.addEventListener(beforeDocumentCreateEvent, create); window.addEventListener(documentCreatedEvent, saved);
  return () => { window.removeEventListener(beforeDocumentCreateEvent, create); window.removeEventListener(documentCreatedEvent, saved); };
}

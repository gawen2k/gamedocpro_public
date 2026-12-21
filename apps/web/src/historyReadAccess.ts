import { ApiError } from './apiError';
import type { WorkspaceRoute } from './workspace';
type Scope = Pick<WorkspaceRoute, 'projectId'>;
export const historyReadDeniedEvent = 'gdp:history-read-denied';
export function historyReadDenial(problem: unknown) { return problem instanceof ApiError && [401, 403, 404].includes(problem.status); }
export function notifyHistoryReadDenied(scope: Scope, problem: unknown) {
  if (!historyReadDenial(problem) || !/^proj_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(scope.projectId)) return;
  // This event only revokes displayed history. It is neither permission proof
  // nor a request to replace any current editor, selection, draft, or ACK ticket.
  window.dispatchEvent(new CustomEvent(historyReadDeniedEvent, { detail: { projectId: scope.projectId } }));
}
export function historyReadDenialMatches(event: Event, scope: Scope) {
  const value: unknown = (event as CustomEvent).detail;
  return !!value && typeof value === 'object' && 'projectId' in value && value.projectId === scope.projectId;
}

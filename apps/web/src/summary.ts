import { ApiError } from './apiError';
import { projectRequest } from './project';
import { t } from './i18n';
import type { ProjectScope } from './projectScope';
import type { SummaryView } from '../../../packages/contracts/http-types';

export type { SummaryView };
const digest = /^[a-f0-9]{64}$/;
const moduleId = /^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$/;

export function summaryQuery(scope: ProjectScope, module: string | null) {
  if (module !== null && !moduleId.test(module)) throw new ApiError(t('모듈 범위를 확인해 주세요.'), 422);
  return new URLSearchParams({ scope: module === null ? 'project' : 'module', ...(module ? { module } : {}) });
}
/** Reads the saved project or module summary; summaries are no longer generated or reviewed here. */
export async function readSummary(scope: ProjectScope, module: string | null, signal?: AbortSignal) {
  const value = await projectRequest<SummaryView>(`/projects/${encodeURIComponent(scope.projectId)}/summaries?${summaryQuery(scope, module)}`, { signal });
  if (value.project_id !== scope.projectId || value.scope !== (module === null ? 'project' : 'module') || value.module !== module || !digest.test(value.manifest_digest)) throw new ApiError(t('요약 범위 응답을 확인할 수 없습니다.'), 0);
  return value;
}

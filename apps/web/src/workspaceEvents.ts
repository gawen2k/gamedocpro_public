import { t } from './i18n';
import { ApiError } from './apiError';
import { projectEventStream } from './project';
import type { WorkspaceEvent, WorkspaceJobStatus, WorkspaceStatusSnapshot } from '../../../packages/contracts/http-types';

export type { WorkspaceEvent, WorkspaceJobStatus, WorkspaceStatusSnapshot } from '../../../packages/contracts/http-types';
export type WorkspaceScope = { projectId: string };
const digest = /^[a-f0-9]{64}$/;
const id = /^[A-Za-z0-9][A-Za-z0-9_-]*$/;
const kinds = new Set(['workspace.snapshot', 'workspace.reset', 'workspace.external_change', 'workspace.recovery_required', 'resource.saved', 'catalog.updated', 'search.updated', 'summary.stale', 'job.started', 'job.progress', 'job.answer_delta', 'job.awaiting_review', 'job.completed', 'job.failed', 'job.cancelled', 'git.commit_queued', 'git.committed', 'git.sync_failed']);
const counter = (value: unknown): value is number => Number.isSafeInteger(value) && (value as number) >= 0;
const nullableBoolean = (value: unknown) => value === null || typeof value === 'boolean';
const nullableId = (value: unknown) => value === null || typeof value === 'string' && id.test(value);
export const workspaceStatusChangedEvent = 'gdp:workspace-status-changed';

function identity(scope: WorkspaceScope, value: WorkspaceStatusSnapshot | WorkspaceEvent) {
  return value.project_id === scope.projectId && /^[a-f0-9]{32}$/.test(value.epoch)
    && counter(value.sequence) && value.cursor === `${value.epoch}:${value.sequence}`;
}
function validJob(value: WorkspaceJobStatus) {
  return !!value && typeof value.id === 'string' && id.test(value.id) && typeof value.request_id === 'string' && id.test(value.request_id)
    && counter(value.revision) && value.revision > 0 && typeof value.kind === 'string' && value.kind.length > 0 && value.kind.length <= 64
    && typeof value.status === 'string' && value.status.length > 0 && value.status.length <= 64
    && nullableId(value.operation_id);
}
export function validateWorkspaceSnapshot(scope: WorkspaceScope, value: WorkspaceStatusSnapshot): WorkspaceStatusSnapshot {
  if (!value || !identity(scope, value) || !Number.isFinite(Date.parse(value.observed_at)) || value.synced !== false
      || !value.storage || !['ready', 'limited', 'unavailable'].includes(value.storage.status)
      || !['initialized', 'uninitialized', 'unavailable'].includes(value.storage.journal)
      || ![value.storage.saved, value.storage.committed, value.storage.recovery_required, value.storage.reconciliation_required].every(nullableBoolean)
      || (value.storage.generation !== null && !counter(value.storage.generation)) || (value.storage.pending_count !== null && !counter(value.storage.pending_count))
      || !value.git || !['ready', 'limited', 'unavailable'].includes(value.git.status) || value.git.remote_sync !== 'unverified'
      || !Array.isArray(value.jobs) || value.jobs.length > 512 || value.jobs.some(job => !validJob(job))
      || new Set(value.jobs.map(job => `${job.kind}:${job.id}`)).size !== value.jobs.length
      || (value.source_manifest !== null && !digest.test(value.source_manifest)) || !nullableBoolean(value.external_change)
      || !Array.isArray(value.issues) || value.issues.length > 64 || value.issues.some(code => typeof code !== 'string' || !/^[a-z0-9_]{1,100}$/.test(code))) {
    throw new ApiError(t('현재 프로젝트의 통합 상태 응답을 확인할 수 없습니다.'), 422);
  }
  return value;
}
export function validateWorkspaceEvent(scope: WorkspaceScope, value: WorkspaceEvent, eventId: string, eventType: string): WorkspaceEvent {
  if (!value || !identity(scope, value) || value.sequence < 1 || value.cursor !== eventId || value.type !== eventType || !kinds.has(value.type)
      || typeof value.occurred_at !== 'string' || !Number.isFinite(Date.parse(value.occurred_at))
      || !nullableId(value.request_id) || !nullableId(value.operation_id)
      || (value.job !== null && !validJob(value.job)) || !Array.isArray(value.resource_ids) || value.resource_ids.length > 256
      || value.resource_ids.some(item => typeof item !== 'string' || !id.test(item)) || (value.generation !== null && !counter(value.generation))
      || (value.preview_text !== null && (typeof value.preview_text !== 'string' || [...value.preview_text].length > 4096))) {
    throw new ApiError(t('현재 프로젝트의 작업 상태 이벤트를 확인할 수 없습니다.'), 422);
  }
  if (value.job && (value.request_id !== value.job.request_id || value.operation_id !== null && value.operation_id !== value.job.operation_id)) {
    throw new ApiError(t('작업 상태의 요청 식별자를 확인할 수 없습니다.'), 422);
  }
  if (value.snapshot !== null) {
    validateWorkspaceSnapshot(scope, value.snapshot);
    if (value.snapshot.epoch !== value.epoch || value.snapshot.sequence !== value.sequence) throw new ApiError(t('작업 상태 관측 위치가 다릅니다.'), 422);
  }
  return value;
}

export async function consumeWorkspaceEvents(scope: WorkspaceScope, signal: AbortSignal, onEvent: (event: WorkspaceEvent) => void,
                                              options: { cursor?: string; onConnected?: () => void } = {}): Promise<void> {
  const response = await projectEventStream(`/projects/${encodeURIComponent(scope.projectId)}/workspace/events`, {
    signal, cursor: options.cursor,
  });
  const reader = response.body!.getReader(); const decoder = new TextDecoder('utf-8', { fatal: true });
  let buffer = ''; let cursor = options.cursor ?? null;
  options.onConnected?.();
  try {
    while (!signal.aborted) {
      const chunk = await reader.read();
      if (chunk.done) break;
      buffer = (buffer + decoder.decode(chunk.value, { stream: true })).replaceAll('\r\n', '\n');
      if (buffer.length > 1048576) throw new ApiError(t('작업 상태 이벤트 크기 한도를 넘었습니다.'), 422);
      let boundary = buffer.indexOf('\n\n');
      while (boundary !== -1) {
        const frame = buffer.slice(0, boundary); buffer = buffer.slice(boundary + 2);
        let eventId = ''; let eventType = ''; const data: string[] = [];
        for (const line of frame.split('\n')) {
          if (line.startsWith('id:')) eventId = line.slice(3).trim();
          else if (line.startsWith('event:')) eventType = line.slice(6).trim();
          else if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''));
        }
        if (data.length) {
          let value: unknown;
          try { value = JSON.parse(data.join('\n')); } catch { throw new ApiError(t('작업 상태 이벤트 형식을 확인할 수 없습니다.'), 422); }
          if (eventType === 'workspace.error') {
            const status = value && typeof value === 'object' && 'status' in value ? value.status : 503;
            throw new ApiError(t('작업 상태 연결을 다시 확인해 주세요. 입력은 유지됩니다.'), typeof status === 'number' ? status : 503);
          }
          const event = validateWorkspaceEvent(scope, value as WorkspaceEvent, eventId, eventType);
          const [oldEpoch, oldSequence] = cursor?.split(':') ?? [];
          if (oldEpoch === event.epoch && Number(oldSequence) >= event.sequence) { boundary = buffer.indexOf('\n\n'); continue; }
          if (cursor && (oldEpoch !== event.epoch || event.sequence !== Number(oldSequence) + 1) && !['workspace.reset', 'workspace.snapshot'].includes(event.type)) {
            throw new ApiError(t('누락된 작업 상태를 다시 확인하고 있습니다.'), 409);
          }
          cursor = event.cursor; onEvent(event);
        }
        boundary = buffer.indexOf('\n\n');
      }
    }
    if (!signal.aborted) throw new ApiError(t('작업 상태 연결이 종료되어 다시 연결합니다.'), 0);
  } finally { await reader.cancel().catch(() => {}); reader.releaseLock(); }
}

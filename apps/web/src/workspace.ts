import { projectRequest } from './project';
import type { Block, Document } from './types';
import { t } from './i18n';
import type { ResourceList, ResourceSummary, CreateDocumentInput, EditDocumentBodyInput, EditDocumentMetadataInput } from '../../../packages/contracts/http-types';

export type { ResourceList, ResourceSummary, CreateDocumentInput, EditDocumentBodyInput, EditDocumentMetadataInput };
export interface WorkspaceDocument extends Document { generation: number; diagnostics: string[] }
export interface GitStatus {
  generation: number; pending_count: number; saved: boolean; committed: boolean; synced: boolean;
  head: string; recovery_required: boolean; reconciliation_required: boolean;
  external_changes: string[]; initial_dirty_paths: string[];
}
export interface SavedChange { saved: boolean; committed: boolean; generation: number; resource_ids: string[] }
export interface WorkspaceRoute { projectId: string; documentId: string | null; blockId: string | null }
export interface MutationTicket<T> { key: string; body: T }
const idPattern = /^[a-z]+_[A-Za-z0-9][A-Za-z0-9_-]*$/;

export function workspaceRoute(path: string, search: string): WorkspaceRoute | null {
  const match = /^\/p\/([^/]+)\/docs(?:\/([^/]+))?$/.exec(path);
  if (!match) return null;
  try {
    const projectId = decodeURIComponent(match[1]);
    const documentId = match[2] ? decodeURIComponent(match[2]) : null;
    const params = new URLSearchParams(search);
    const blockId = params.get('block');
    if (!idPattern.test(projectId) || (documentId && !/^doc_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(documentId)) || (blockId && !/^blk_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(blockId))) return null;
    return { projectId, documentId, blockId };
  } catch { return null; }
}

export function documentRoute(projectId: string, documentId?: string | null, blockId?: string | null): string {
  return `/p/${encodeURIComponent(projectId)}/docs${documentId ? `/${encodeURIComponent(documentId)}` : ''}${blockId ? `?${new URLSearchParams({ block: blockId })}` : ''}`;
}

export function mutationTicket<T extends object>(body: T): MutationTicket<T & { request_id: string }> {
  return { key: crypto.randomUUID(), body: { ...body, request_id: `req_${crypto.randomUUID()}` } };
}

export function workspaceRequest<T>(route: Pick<WorkspaceRoute, 'projectId'>, suffix: string, options: { ticket?: MutationTicket<unknown>; method?: 'POST' | 'PATCH'; signal?: AbortSignal } = {}): Promise<T> {
  return projectRequest<T>(`/projects/${encodeURIComponent(route.projectId)}${suffix}`, {
    signal: options.signal,
    ...(options.ticket ? { body: options.ticket.body, key: options.ticket.key, method: options.method ?? 'POST' } : {}),
  }).then(value => {
    if (options.ticket && /^\/(documents|sheets|views|assets|deletions|restorations|file-names)(?:\/|$)/.test(suffix) && value && typeof value === 'object' && 'saved' in value && value.saved === true && 'operation_id' in value && typeof value.operation_id === 'string' && /^op_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(value.operation_id)) {
      window.dispatchEvent(new CustomEvent('gdp:operation-saved', { detail: { scope: { projectId: route.projectId }, operationId: value.operation_id } }));
    }
    return value;
  });
}

export function blockTitle(block: Block, index: number): string {
  if (block.kind === 'gd-media') return t('미디어 참조');
  if (block.kind === 'gd-sheet') return t('시트 참조');
  if (!block.editable) return t('원문 보존');
  return block.body.match(/^#{1,6}\s+(.+)$/m)?.[1] ?? t('텍스트 블록 {n}', { n: index + 1 });
}

import { ApiError } from './apiError';
import { t } from './i18n';
import { projectRequest } from './project';

export type DocumentExportScope = { projectId: string; documentId: string };
export type DocumentExportStorageState = 'uninitialized' | 'saved' | 'saved_pending';
export type DocumentExportFile = { blob: Blob; size: number; sha256: string; storageState: DocumentExportStorageState };
export const documentExportMaxBytes = 8388608;
export const documentExportFilename = 'parkd-document.md';
const invalid = () => new ApiError(t('문서 내보내기 파일의 범위와 무결성을 확인하지 못했습니다. 다시 요청해 주세요.'), 422);
export function validDocumentExportScope(value: unknown): value is DocumentExportScope {
  if (!value || typeof value !== 'object') return false;
  const scope = value as Partial<DocumentExportScope>;
  return typeof scope.projectId === 'string' && /^proj_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(scope.projectId) && typeof scope.documentId === 'string' && /^doc_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(scope.documentId);
}
export function documentExportMessage(problem: unknown) {
  const status = problem instanceof ApiError ? problem.status : 0;
  if ([401, 403, 404].includes(status)) return t('현재 문서의 읽기 권한이나 위치를 확인하지 못했습니다. 현재 입력과 저장 요청은 유지됩니다.');
  if (status === 413) return t('문서나 원본 목록이 내보내기 크기·처리 시간 한도를 넘었습니다. 일부만 포함한 파일은 만들지 않았습니다.');
  if (status === 409 || status === 412) return t('저장 원본의 일관성을 확인하지 못했거나 내보내는 동안 원본이 변경됐습니다. 현재 입력을 유지한 채 저장 상태를 확인해 주세요.');
  if (status === 422) return t('문서 내보내기 파일의 범위와 무결성을 확인하지 못했습니다. 다시 요청해 주세요.');
  return t('문서 내보내기를 완료하지 못했습니다. 현재 입력을 유지한 채 연결과 저장 상태를 확인해 주세요.');
}
export function documentExportUrl(scope: DocumentExportScope) {
  if (!validDocumentExportScope(scope)) throw invalid();
  return `/api/v1/projects/${encodeURIComponent(scope.projectId)}/documents/${encodeURIComponent(scope.documentId)}/export`;
}
async function hash(bytes: Uint8Array<ArrayBuffer>) { const digest = await crypto.subtle.digest('SHA-256', bytes); return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join(''); }
async function readFile(scope: DocumentExportScope, signal: AbortSignal): Promise<DocumentExportFile> {
  const url = documentExportUrl(scope); const headers: Record<string, string> = { Accept: 'text/markdown' };
  headers['X-GDP-Session'] = (await projectRequest<{ token: string }>('/local-session', { signal })).token;
  signal.throwIfAborted();
  const response = await fetch(url, { method: 'GET', credentials: 'same-origin', cache: 'no-store', headers, signal });
  if (signal.aborted) { await response.body?.cancel().catch(() => {}); signal.throwIfAborted(); }
  if (!response.ok) { await response.body?.cancel().catch(() => {}); throw new ApiError('', response.status); }
  const length = response.headers.get('Content-Length') ?? ''; const expected = response.headers.get('X-GDP-Export-SHA256') ?? '';
  const storageState = response.headers.get('X-GDP-Export-Storage-State');
  if (response.status !== 200 || !/^text\/markdown;\s*charset=utf-8$/i.test(response.headers.get('Content-Type')?.trim() ?? '') || response.headers.get('Content-Disposition') !== `attachment; filename="${documentExportFilename}"` || response.headers.get('X-Content-Type-Options') !== 'nosniff' || response.headers.get('X-GDP-Project-ID') !== scope.projectId || response.headers.get('X-GDP-Document-ID') !== scope.documentId || response.headers.get('X-GDP-Export-Version') !== '1' || !['uninitialized', 'saved', 'saved_pending'].includes(storageState ?? '') || !/^[a-f0-9]{64}$/.test(expected) || !/^[1-9][0-9]{0,7}$/.test(length) || Number(length) > documentExportMaxBytes) {
    await response.body?.cancel().catch(() => {}); throw invalid();
  }
  const reader = response.body?.getReader(); if (!reader) throw invalid();
  const chunks: Uint8Array[] = []; let size = 0;
  try {
    while (true) {
      signal.throwIfAborted(); const { value, done } = await reader.read(); signal.throwIfAborted(); if (done) break;
      size += value.byteLength;
      if (size > documentExportMaxBytes || size > Number(length)) throw invalid();
      chunks.push(value);
    }
  } catch (problem) { await reader.cancel().catch(() => {}); throw problem; }
  finally { reader.releaseLock(); }
  if (size !== Number(length)) throw invalid();
  const bytes = new Uint8Array(size); let offset = 0; for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; } chunks.length = 0;
  if (await hash(bytes) !== expected) throw invalid();
  signal.throwIfAborted();
  // Preserve raw BOM, line endings, unsupported Markdown and reference bytes.
  return { blob: new Blob([bytes], { type: 'text/markdown;charset=utf-8' }), size, sha256: expected, storageState: storageState as DocumentExportStorageState };
}
export async function readDocumentExport(scope: DocumentExportScope, signal: AbortSignal): Promise<DocumentExportFile> {
  try { return await readFile(scope, signal); }
  catch (problem) { if (signal.aborted) throw problem; throw new ApiError(documentExportMessage(problem), problem instanceof ApiError ? problem.status : 0); }
}

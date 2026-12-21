import { ApiError } from './apiError';
import { t } from './i18n';
import { projectRequest } from './project';

export type SheetExportScope = { projectId: string; sheetId: string };
export type SheetExportFormat = 'csv' | 'tsv';
export type SheetExportArchive = { blob: Blob; size: number; sha256: string; format: SheetExportFormat };
export const sheetExportMaxBytes = 67108864;
export const sheetExportFilename = 'parkd-sheet-export.zip';
export const sheetExportProfile = 'parkd-delimited-text-v1';
const invalid = () => new ApiError(t('시트 내보내기 파일의 범위와 무결성을 확인하지 못했습니다. 다시 요청해 주세요.'), 422);
export function validSheetExportScope(value: unknown): value is SheetExportScope {
  if (!value || typeof value !== 'object') return false;
  const scope = value as Partial<SheetExportScope>;
  return typeof scope.projectId === 'string' && /^proj_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(scope.projectId) && typeof scope.sheetId === 'string' && /^sheet_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(scope.sheetId);
}
export function sheetExportMessage(problem: unknown) {
  const status = problem instanceof ApiError ? problem.status : 0;
  if ([401, 403, 404].includes(status)) return t('현재 시트의 읽기 권한이나 위치를 확인하지 못했습니다. 현재 입력과 저장 요청은 유지됩니다.');
  if (status === 413) return t('시트가 내보내기 크기·행·셀 수 또는 처리 시간 한도를 넘었습니다. 일부만 포함한 파일은 만들지 않았습니다.');
  if (status === 409 || status === 412) return t('저장 원본의 일관성을 확인하지 못했거나 내보내는 동안 원본이 변경됐습니다. 현재 입력을 유지한 채 저장 상태를 확인해 주세요.');
  if (status === 422) return t('시트 내보내기 파일의 범위와 무결성을 확인하지 못했습니다. 다시 요청해 주세요.');
  return t('시트 내보내기를 완료하지 못했습니다. 현재 입력을 유지한 채 연결과 저장 상태를 확인해 주세요.');
}
export function sheetExportUrl(scope: SheetExportScope, format: SheetExportFormat) {
  if (!validSheetExportScope(scope) || !['csv', 'tsv'].includes(format)) throw invalid();
  return `/api/v1/projects/${encodeURIComponent(scope.projectId)}/sheets/${encodeURIComponent(scope.sheetId)}/export?${new URLSearchParams({ format })}`;
}
async function hash(bytes: Uint8Array<ArrayBuffer>) { const digest = await crypto.subtle.digest('SHA-256', bytes); return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join(''); }
async function readArchive(scope: SheetExportScope, format: SheetExportFormat, signal: AbortSignal): Promise<SheetExportArchive> {
  const url = sheetExportUrl(scope, format); const headers: Record<string, string> = { Accept: 'application/zip' };
  try { headers['X-GDP-Session'] = (await projectRequest<{ token: string }>('/local-session', { signal })).token; }
  catch (problem) { if (signal.aborted) throw problem; throw new ApiError(sheetExportMessage(problem), problem instanceof ApiError ? problem.status : 0); }
  signal.throwIfAborted();
  let response: Response;
  try { response = await fetch(url, { method: 'GET', credentials: 'same-origin', cache: 'no-store', headers, signal }); }
  catch (problem) { if (signal.aborted) throw problem; throw new ApiError(sheetExportMessage(problem), 0); }
  if (signal.aborted) { await response.body?.cancel().catch(() => {}); signal.throwIfAborted(); }
  if (!response.ok) { await response.body?.cancel().catch(() => {}); throw new ApiError(sheetExportMessage(new ApiError('', response.status)), response.status); }
  const length = response.headers.get('Content-Length') ?? ''; const expected = response.headers.get('X-GDP-Export-SHA256') ?? '';
  if (response.status !== 200 || response.headers.get('Content-Type')?.trim().toLowerCase() !== 'application/zip' || response.headers.get('Content-Disposition') !== `attachment; filename="${sheetExportFilename}"` || response.headers.get('X-Content-Type-Options') !== 'nosniff' || response.headers.get('X-GDP-Project-ID') !== scope.projectId || response.headers.get('X-GDP-Sheet-ID') !== scope.sheetId || response.headers.get('X-GDP-Export-Format') !== format || !/^[a-f0-9]{64}$/.test(expected) || !/^[1-9][0-9]{0,8}$/.test(length) || Number(length) > sheetExportMaxBytes) {
    await response.body?.cancel().catch(() => {}); throw invalid();
  }
  const reader = response.body?.getReader(); if (!reader) throw invalid();
  const chunks: Uint8Array[] = []; let size = 0;
  try {
    while (true) {
      signal.throwIfAborted(); const { value, done } = await reader.read(); signal.throwIfAborted(); if (done) break;
      size += value.byteLength;
      if (size > sheetExportMaxBytes || size > Number(length)) throw invalid();
      chunks.push(value);
    }
  } catch (problem) { await reader.cancel().catch(() => {}); throw problem; }
  finally { reader.releaseLock(); }
  if (size !== Number(length)) throw invalid();
  const bytes = new Uint8Array(size); let offset = 0; for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; } chunks.length = 0;
  if (size < 22 || bytes[0] !== 0x50 || bytes[1] !== 0x4b || bytes[2] !== 3 || bytes[3] !== 4 || await hash(bytes) !== expected) throw invalid();
  signal.throwIfAborted();
  // Keep the server's ZIP bytes intact; schema_source may contain large AST integers.
  return { blob: new Blob([bytes], { type: 'application/zip' }), size, sha256: expected, format };
}
export async function readSheetExport(scope: SheetExportScope, format: SheetExportFormat, signal: AbortSignal): Promise<SheetExportArchive> {
  try { return await readArchive(scope, format, signal); }
  catch (problem) { if (signal.aborted) throw problem; throw new ApiError(sheetExportMessage(problem), problem instanceof ApiError ? problem.status : 0); }
}

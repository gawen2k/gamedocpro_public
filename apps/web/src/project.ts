import { t } from './i18n';
import { ApiError } from './apiError';
import type { ProjectView } from '../../../packages/contracts/http-types';

export type {
  ProjectView as Project,
  ProjectConfig,
  DirectoryList as Directories,
} from '../../../packages/contracts/http-types';
export type Draft = { name: string; description: string; parent: string; folder: string; key: string };
const draftKey = 'gdp.project-draft.v1';
let localToken: string | null = null;
let memoryDraft: Draft | null = null;

export function newDraft(): Draft {
  return { name: '', description: '', parent: '', folder: '', key: crypto.randomUUID() };
}
export function readDraft(): Draft {
  const fallback = newDraft();
  try {
    const value: unknown = JSON.parse(sessionStorage.getItem(draftKey) ?? 'null');
    if (!value || typeof value !== 'object') return memoryDraft ?? fallback;
    const draft = value as Partial<Draft>;
    if (![draft.name, draft.description, draft.parent, draft.folder, draft.key].every(item => typeof item === 'string')) return fallback;
    if ((draft.name?.length ?? 0) > 80 || (draft.description?.length ?? 0) > 2000 || (draft.parent?.length ?? 0) > 4096 || (draft.folder?.length ?? 0) > 100 || !/^[A-Za-z0-9_-]{16,100}$/.test(draft.key ?? '')) return fallback;
    return { name: draft.name!, description: draft.description!, parent: draft.parent!, folder: draft.folder!, key: draft.key! };
  } catch { return memoryDraft ?? fallback; }
}
export function saveDraft(draft: Draft): boolean {
  memoryDraft = draft;
  try { sessionStorage.setItem(draftKey, JSON.stringify(draft)); return true; } catch { return false; }
}
export function clearDraft() { memoryDraft = null; try { sessionStorage.removeItem(draftKey); } catch { /* Memory-only mode. */ } }

/** Announces a successful write to one project's API so read-only views (the project home cards) can refresh. */
export const projectWrittenEvent = 'gdp:project-written';
export type ProjectWritten = { projectId: string; path: string };
function announceWrite(path: string) {
  const match = /^\/projects\/([^/?]+)(\/[^?]*)?(?:\?.*)?$/.exec(path); if (!match) return;
  try {
    window.dispatchEvent(new CustomEvent<ProjectWritten>(projectWrittenEvent, { detail: { projectId: decodeURIComponent(match[1]), path: match[2] ?? '' } }));
  } catch { /* An undecodable path names no project to refresh. */ }
}

/** These two answer without the program's session token; the second one hands it out. */
const openPaths = ['/config', '/local-session'];
async function sessionToken(signal?: AbortSignal): Promise<string> {
  localToken ??= (await projectRequest<{ token: string }>('/local-session', { signal })).token;
  return localToken;
}

type Options = {
  body?: unknown; rawBody?: Blob; contentType?: string;
  extraHeaders?: Record<string, string>; key?: string;
  signal?: AbortSignal; method?: 'GET' | 'POST' | 'PATCH' | 'PUT' | 'DELETE';
};
export async function projectRequest<T>(path: string, options: Options = {}, retried = false): Promise<T> {
  if (options.rawBody !== undefined && options.body !== undefined) throw new ApiError(t('파일과 JSON 본문을 함께 전송할 수 없습니다.'), 0);
  const guarded = !openPaths.includes(path);
  const headers: Record<string, string> = { ...options.extraHeaders, Accept: 'application/json' };
  if (guarded) headers['X-GDP-Session'] = await sessionToken(options.signal);
  if (options.body !== undefined) headers['Content-Type'] = 'application/json';
  if (options.rawBody !== undefined) headers['Content-Type'] = options.contentType ?? 'application/octet-stream';
  if (options.key) headers['Idempotency-Key'] = options.key;
  let response: Response;
  try {
    response = await fetch(`/api/v1${path}`, {
      method: options.method ?? (options.body !== undefined || options.rawBody !== undefined ? 'POST' : 'GET'), credentials: 'same-origin', cache: 'no-store', headers,
      ...(options.body !== undefined ? { body: JSON.stringify(options.body) } : {}),
      ...(options.rawBody !== undefined ? { body: options.rawBody } : {}),
      ...(options.signal ? { signal: options.signal } : {}),
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error;
    throw new ApiError(t('GameDocPro에 연결할 수 없습니다. 프로그램이 실행 중인지 확인하고 다시 시도해 주세요.'), 0);
  }
  const data: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    if (response.status === 401 && guarded && !retried) { localToken = null; return projectRequest<T>(path, options, true); }
    let message = t('요청을 완료하지 못했습니다. 입력 내용과 연결 상태를 확인해 주세요.');
    if (data && typeof data === 'object' && 'detail' in data && data.detail && typeof data.detail === 'object' && 'message' in data.detail && typeof data.detail.message === 'string') message = data.detail.message;
    const problem = new ApiError(message, response.status);
    if (data && typeof data === 'object' && 'detail' in data && data.detail && typeof data.detail === 'object') {
      if ('code' in data.detail && typeof data.detail.code === 'string') problem.code = data.detail.code;
      if ('details' in data.detail) problem.details = data.detail.details;
    }
    throw problem;
  }
  const method = options.method ?? (options.body !== undefined || options.rawBody !== undefined ? 'POST' : 'GET');
  if (method !== 'GET' && (response.status === 204 || data)) announceWrite(path);
  if (response.status === 204) return undefined as T;
  if (!data) throw new ApiError(t('서버 응답을 확인할 수 없습니다.'), response.status);
  return data as T;
}

export async function projectEventStream(path: string, options: { signal: AbortSignal; cursor?: string }, retried = false): Promise<Response> {
  const headers: Record<string, string> = { Accept: 'text/event-stream', 'X-GDP-Session': await sessionToken(options.signal) };
  if (options.cursor) headers['Last-Event-ID'] = options.cursor;
  let response: Response;
  try { response = await fetch(`/api/v1${path}`, { credentials: 'same-origin', cache: 'no-store', headers, signal: options.signal }); }
  catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error;
    throw new ApiError(t('작업 상태 연결이 끊겼습니다. 다시 연결하는 동안 입력은 유지됩니다.'), 0);
  }
  if (response.status === 401 && !retried) {
    await response.body?.cancel(); localToken = null; return projectEventStream(path, options, true);
  }
  if (!response.ok || !response.headers.get('content-type')?.toLowerCase().startsWith('text/event-stream') || !response.body) {
    await response.body?.cancel(); throw new ApiError(t('현재 프로젝트의 작업 상태를 확인할 수 없습니다.'), response.status || 503);
  }
  return response;
}

export function projectRoute(project: Pick<ProjectView, 'id'>) { return `/p/${encodeURIComponent(project.id)}`; }
/** Where opening a project lands: its document workspace. The project info page stays at `projectRoute`. */
export function projectEntryRoute(project: Pick<ProjectView, 'id'>) { return `/p/${encodeURIComponent(project.id)}/docs`; }
export function suggestedFolder(name: string) {
  return name.trim().replace(/[\s/\\:*?"<>|]+/g, '-').replace(/^\.+|\.+$/g, '').slice(0, 100);
}

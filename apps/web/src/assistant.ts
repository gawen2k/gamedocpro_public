import { projectRequest } from './project';
import { intlLocale, t } from './i18n';

export type AssistantScope = { projectId: string };
export type Provider = 'claude' | 'codex';
export type Transport = 'direct' | 'mcp';
export type Permission = 'read' | 'write';
export type AssistantSettings = { provider: Provider; transport: Transport; scope: Permission };
export type AssistantProvider = { id: Provider; available: boolean; version: string | null };
export type AssistantEvent =
  | { kind: 'text'; text: string }
  | { kind: 'tool'; id: string; name: string; input: string }
  | { kind: 'tool_result'; id: string; ok: boolean }
  | { kind: 'error'; message: string }
  | { kind: 'done' };
export type AssistantRun = AssistantSettings & {
  id: string; project_id: string; conversation_id: string; message: string;
  status: 'running' | 'done' | 'failed' | 'cancelled'; session: string | null;
  created_at: string; ended_at: string | null; next: number; events: AssistantEvent[];
};

export const assistantOpenEvent = 'gdp:open-assistant';
export const PROVIDER_LABELS = { claude: 'Claude Code', codex: 'Codex' };
const runsPath = (projectId: string) => `/projects/${encodeURIComponent(projectId)}/assistant/runs`;
const runPath = (projectId: string, runId: string) => `${runsPath(projectId)}/${encodeURIComponent(runId)}`;
export const assistantProviders = (signal?: AbortSignal) => projectRequest<{ items: AssistantProvider[] }>('/assistant/providers', { signal });
export const listRuns = (projectId: string, signal?: AbortSignal) => projectRequest<{ items: AssistantRun[] }>(runsPath(projectId), { signal });
export const readRun = (projectId: string, runId: string, after: number, signal?: AbortSignal) =>
  projectRequest<AssistantRun>(`${runPath(projectId, runId)}?after=${after}`, { signal });
export const startRun = (projectId: string, body: AssistantSettings & { message: string; request_id: string; session?: string }) =>
  projectRequest<AssistantRun>(runsPath(projectId), { body, key: body.request_id });
export const cancelRun = (projectId: string, runId: string) =>
  projectRequest<AssistantRun>(`${runPath(projectId, runId)}/cancel`, { body: {}, key: crypto.randomUUID() });
export const forgetConversation = (projectId: string, conversationId: string) =>
  projectRequest<{ removed: boolean }>(`/projects/${encodeURIComponent(projectId)}/assistant/conversations/${encodeURIComponent(conversationId)}`, { method: 'DELETE', body: {}, key: crypto.randomUUID() });

export const TOOL_LABELS: Record<string, string> = {
  list_projects: t('프로젝트 목록'), open_project: t('프로젝트 열기'), get_context: t('관련 자료 찾기'), get_document_outline: t('문서 구조 보기'),
  search_project: t('프로젝트 검색'), read_source: t('원문 읽기'), submit_result: t('결과 정리'), find_references: t('참조 찾기'),
  get_project_structure: t('구조 보기'), list_recent_changes: t('최근 변경 보기'), get_resource_history: t('자료 이력 보기'), list_working_changes: t('커밋 전 변경 보기'),
  create_document: t('문서 만들기'), edit_document: t('문서 고치기'),
  edit_documents: t('여러 문서 고치기'), edit_sheet: t('시트 고치기'),
};
/** What a tool call was about, from its recorded arguments (a JSON text): the search words or a title, never an ID. */
export function toolDetail(argumentsText: unknown): string {
  if (typeof argumentsText !== 'string') return '';
  try {
    const value: unknown = JSON.parse(argumentsText);
    if (!value || typeof value !== 'object') return '';
    const fields = value as Record<string, unknown>;
    for (const key of ['query', 'title', 'heading']) if (typeof fields[key] === 'string' && fields[key]) return String(fields[key]);
  } catch { /* cut or not JSON: the name alone */ }
  return '';
}
export function answerFooter(run: AssistantRun): string {
  const when = new Date(run.ended_at ?? run.created_at);
  const time = when.toLocaleTimeString(intlLocale(), { hour: '2-digit', minute: '2-digit', hour12: false });
  const calls = run.events.filter(event => event.kind === 'tool').length;
  return [time, calls ? t('도구 {count}회', { count: calls }) : ''].filter(Boolean).join(' · ');
}

export type Inline = { kind: 'text' | 'code' | 'strong'; text: string };
export type Segment = { kind: 'text' | 'code'; text: string };
/**
 * The answer as written: ``` code blocks apart, and every other part kept
 * as one text block whose line breaks, blank lines and "- " items show as typed (no list or heading markup).
 */
export function segments(text: string): Segment[] {
  const parts = text.split(/^```[^\n]*\n([\s\S]*?)^```[ \t]*$/m);
  const result: Segment[] = [];
  parts.forEach((part, index) => {
    if (index % 2) result.push({ kind: 'code', text: part.replace(/\n$/, '') });
    else if (part.trim()) result.push({ kind: 'text', text: part.trim() });
  });
  return result;
}
export function inline(text: string): Inline[] {
  return text.split(/(`[^`\n]+`|\*\*[^*\n]+\*\*)/).filter(Boolean).map((part): Inline => {
    if (part.length > 2 && part.startsWith('`') && part.endsWith('`')) return { kind: 'code', text: part.slice(1, -1) };
    if (part.length > 4 && part.startsWith('**') && part.endsWith('**')) return { kind: 'strong', text: part.slice(2, -2) };
    return { kind: 'text', text: part };
  });
}

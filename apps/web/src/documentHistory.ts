import { ApiError } from './apiError';
import { t } from './i18n';
import { workspaceRequest, type WorkspaceRoute } from './workspace';
import type { DocumentHistoryList, DocumentHistoryDetail, DocumentHistoryVersion, DocumentHistoryBlock, DocumentHistoryCommit } from '../../../packages/contracts/http-types';

/** Renaming a file inside its folder moves nothing; only another folder relocates blocks (ADR 0126). */
export const sameFolder = (left: string, right: string) => left.slice(0, left.lastIndexOf('/') + 1) === right.slice(0, right.lastIndexOf('/') + 1);
export type { DocumentHistoryList, DocumentHistoryDetail, DocumentHistoryVersion, DocumentHistoryBlock, DocumentHistoryCommit };
export type HistoryScope = Pick<WorkspaceRoute, 'projectId'> & { documentId: string };
export const historyWindowMaxItems = 100;
export const historyWindowMaxScans = 2000;
export type DocumentHistoryWindow = Omit<DocumentHistoryList, 'offset' | 'scanned_commits'> & { window_offset: number; window_scanned_commits: number; window_exhausted: boolean };

const oid = /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/;
const digest = /^[a-f0-9]{64}$/;
const docId = /^doc_[A-Za-z0-9][A-Za-z0-9_-]*$/;
const blockId = /^blk_[A-Za-z0-9][A-Za-z0-9_-]*$/;
const exclusions = ['unkeyed_markdown', 'sheet_cells', 'media_versions', 'restore', 'uncommitted_changes'];
const limits = { max_page_commits: 100, max_document_paths: 2000, max_document_bytes: 262144, max_snapshot_document_bytes: 16777216, max_request_object_bytes: 33554432, max_raw_diff_bytes: 1048576, max_commit_message_bytes: 65536, max_tree_bytes: 1048576, max_blocks_per_document: 2000, max_snapshot_blocks: 10000, request_timeout_seconds: 20 };
const changes = ['added', 'removed', 'body', 'kind', 'attrs', 'source', 'reordered', 'relocated'];
const encoder = new TextEncoder();
const problem = () => new ApiError(t('Git 이력의 문서·버전·원문 근거를 확인할 수 없습니다. 다시 조회해 주세요.'), 422);
const record = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value);
const exact = (value: unknown, fields: string[]) => record(value) && Object.keys(value).length === fields.length && fields.every(field => field in value);
const string = (value: unknown, max = 262144): value is string => typeof value === 'string' && encoder.encode(value).length <= max;
const integer = (value: unknown, max = Number.MAX_SAFE_INTEGER): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 && value <= max;
const same = (left: unknown, right: unknown) => canonical(left) === canonical(right);
function unicodeOrder(left: string, right: string) { const a = Array.from(left); const b = Array.from(right); for (let index = 0; index < Math.min(a.length, b.length); index++) { const difference = a[index].codePointAt(0)! - b[index].codePointAt(0)!; if (difference) return difference; } return a.length - b.length; }
function canonical(value: unknown): string { if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']'; if (record(value)) return '{' + Object.keys(value).sort(unicodeOrder).map(key => JSON.stringify(key) + ':' + canonical(value[key])).join(',') + '}'; return JSON.stringify(value); }
function path(value: unknown): value is string { return string(value, 4096) && value.startsWith('docs/') && value.endsWith('.md') && !/[\\\u0000-\u001f\u007f]/.test(value) && value.split('/').every(part => !!part && !part.startsWith('.')); }
function scope(value: HistoryScope) { if (!/^proj_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(value.projectId) || !docId.test(value.documentId)) throw problem(); }
function common(value: unknown, owner: HistoryScope): asserts value is Record<string, unknown> {
  scope(owner);
  if (!record(value) || value.format_version !== 1 || value.project_id !== owner.projectId || value.document_id !== owner.documentId || !same(value.limits, limits) || !same(value.exclusions, exclusions) || typeof value.shallow !== 'boolean') throw problem();
}
function commit(value: unknown): asserts value is DocumentHistoryCommit {
  if (!exact(value, ['commit_oid', 'parent_oids', 'author_name', 'author_email', 'authored_at', 'committer_name', 'committed_at', 'message', 'subject'])) throw problem();
  const item = value as DocumentHistoryCommit;
  if (!oid.test(item.commit_oid) || !Array.isArray(item.parent_oids) || item.parent_oids.length > 32 || item.parent_oids.some(parent => typeof parent !== 'string' || !oid.test(parent) || parent === item.commit_oid) || new Set(item.parent_oids).size !== item.parent_oids.length || !string(item.author_name, 16384) || !string(item.author_email, 16384) || !string(item.committer_name, 16384) || !string(item.message, 65536) || item.subject !== item.message.split('\n', 1)[0] || ![item.authored_at, item.committed_at].every(time => typeof time === 'string' && /^\d{4}-\d{2}-\d{2}T.*Z$/.test(time) && Number.isFinite(Date.parse(time)))) throw problem();
}
async function hash(bytes: Uint8Array, algorithm = 'SHA-256') { const result = await crypto.subtle.digest(algorithm, bytes as BufferSource); return Array.from(new Uint8Array(result), byte => byte.toString(16).padStart(2, '0')).join(''); }
async function block(value: unknown): Promise<DocumentHistoryBlock> {
  if (!exact(value, ['block_id', 'document_id', 'path', 'position', 'kind', 'body', 'attrs', 'digest', 'source', 'start', 'end', 'body_start', 'body_end', 'editable'])) throw problem();
  const item = value as DocumentHistoryBlock;
  if (!blockId.test(item.block_id) || !docId.test(item.document_id) || !path(item.path) || !integer(item.position, 10000) || !string(item.kind, 1024) || !item.kind || !string(item.source) || !string(item.body) || !record(item.attrs) || Object.values(item.attrs).some(attribute => typeof attribute !== 'string') || !digest.test(item.digest) || typeof item.editable !== 'boolean' || ![item.start, item.end, item.body_start, item.body_end].every(span => integer(span, 262144)) || !(item.start <= item.body_start && item.body_start <= item.body_end && item.body_end <= item.end)) throw problem();
  const raw = encoder.encode(item.source); if (raw.length !== item.end - item.start || !same(Array.from(raw.slice(item.body_start - item.start, item.body_end - item.start)), Array.from(encoder.encode(item.body))) || await hash(encoder.encode(canonical({ id: item.block_id, kind: item.kind, body: item.body.replace(/\r\n/g, '\n'), attrs: item.attrs }))) !== item.digest) throw problem();
  return item;
}
async function version(value: unknown, documentId: string): Promise<DocumentHistoryVersion | null> {
  if (value === null) return null;
  if (!exact(value, ['document_id', 'path', 'blob_oid', 'digest', 'source', 'metadata', 'blocks', 'diagnostics'])) throw problem();
  const item = value as DocumentHistoryVersion;
  if (item.document_id !== documentId || !path(item.path) || !oid.test(item.blob_oid) || !digest.test(item.digest) || !string(item.source) || !record(item.metadata) || item.metadata.id !== documentId || !Array.isArray(item.blocks) || item.blocks.length > 2000 || !Array.isArray(item.diagnostics) || item.diagnostics.length > 10000 || item.diagnostics.some(entry => !string(entry))) throw problem();
  const raw = encoder.encode(item.source);
  if (await hash(raw) !== item.digest) throw problem();
  const header = encoder.encode('blob ' + raw.length + '\0'); const object = new Uint8Array(header.length + raw.length); object.set(header); object.set(raw, header.length);
  if (await hash(object, item.blob_oid.length === 40 ? 'SHA-1' : 'SHA-256') !== item.blob_oid) throw problem();
  const validated = await Promise.all(item.blocks.map(block));
  if (new Set(validated.map(entry => entry.block_id)).size !== validated.length || new Set(validated.map(entry => entry.position)).size !== validated.length) throw problem();
  let previousEnd = 0;
  for (const entry of validated) { if (entry.document_id !== documentId || entry.path !== item.path || entry.start < previousEnd || entry.end > raw.length || !same(Array.from(raw.slice(entry.start, entry.end)), Array.from(encoder.encode(entry.source)))) throw problem(); previousEnd = entry.end; }
  return item;
}
export function validateDocumentHistoryList(owner: HistoryScope, value: unknown, expected: { head?: string | null; offset: number; limit: number }): DocumentHistoryList {
  common(value, owner);
  if (!exact(value, ['format_version', 'project_id', 'document_id', 'head_oid', 'scope', 'items', 'offset', 'limit', 'scanned_commits', 'next_offset', 'has_more', 'shallow', 'limits', 'exclusions'])) throw problem();
  const item = value as unknown as DocumentHistoryList;
  if ((item.head_oid !== null && !oid.test(item.head_oid)) || (expected.head !== undefined && item.head_oid !== expected.head) || item.scope !== 'first_parent' || item.offset !== expected.offset || item.limit !== expected.limit || !integer(item.scanned_commits, 100) || !Array.isArray(item.items) || item.items.length > Math.min(item.limit, item.scanned_commits) || typeof item.has_more !== 'boolean' || item.has_more !== (item.next_offset !== null) || (item.next_offset !== null && (!integer(item.next_offset) || item.next_offset !== item.offset + item.scanned_commits || item.next_offset <= item.offset)) || (item.head_oid === null && (item.items.length > 0 || item.scanned_commits > 0 || item.has_more))) throw problem();
  item.items.forEach(entry => { if (!exact(entry, ['commit', 'before_path', 'after_path', 'source_changed', 'path_changed'])) throw problem(); commit(entry.commit); if ((entry.before_path !== null && !path(entry.before_path)) || (entry.after_path !== null && !path(entry.after_path)) || (entry.before_path === null && entry.after_path === null) || typeof entry.source_changed !== 'boolean' || typeof entry.path_changed !== 'boolean' || (!entry.source_changed && !entry.path_changed) || entry.path_changed !== (entry.before_path !== entry.after_path)) throw problem(); });
  if (new Set(item.items.map(entry => entry.commit.commit_oid)).size !== item.items.length) throw problem();
  return item;
}
export async function validateDocumentHistoryDetail(owner: HistoryScope, value: unknown, expected: { head: string; commit: string; parent?: string }): Promise<DocumentHistoryDetail> {
  common(value, owner);
  if (!exact(value, ['format_version', 'project_id', 'document_id', 'head_oid', 'commit', 'parent_oid', 'before', 'after', 'metadata_changes', 'block_changes', 'raw_diff', 'source_changed', 'path_changed', 'shallow', 'limits', 'exclusions'])) throw problem();
  const item = value as unknown as DocumentHistoryDetail; commit(item.commit);
  const parent = expected.parent ?? item.commit.parent_oids[0] ?? null;
  if (item.head_oid !== expected.head || !oid.test(item.head_oid) || item.commit.commit_oid !== expected.commit || (item.commit.parent_oids.length > 1 && expected.parent === undefined) || item.parent_oid !== parent || (item.parent_oid !== null && !item.commit.parent_oids.includes(item.parent_oid)) || !string(item.raw_diff, 1048576) || typeof item.source_changed !== 'boolean' || typeof item.path_changed !== 'boolean' || !Array.isArray(item.metadata_changes) || item.metadata_changes.length > 10000 || !Array.isArray(item.block_changes) || item.block_changes.length > 10000) throw problem();
  const [before, after] = await Promise.all([version(item.before, owner.documentId), version(item.after, owner.documentId)]);
  if ((!before && !after) || (!item.commit.parent_oids.length && before !== null) || item.path_changed !== ((before?.path ?? null) !== (after?.path ?? null)) || item.source_changed !== ((before?.source ?? null) !== (after?.source ?? null))) throw problem();
  for (const field of item.metadata_changes) { if (!exact(field, ['field', 'before', 'after']) || !string(field.field, 16384) || !field.field || !same(field.before, before?.metadata[field.field] ?? null) || !same(field.after, after?.metadata[field.field] ?? null) || same(field.before, field.after)) throw problem(); }
  const metadataFields = [...new Set([...Object.keys(before?.metadata ?? {}), ...Object.keys(after?.metadata ?? {})])].filter(field => !same(before?.metadata[field] ?? null, after?.metadata[field] ?? null));
  if (!same([...metadataFields].sort(), item.metadata_changes.map(field => field.field).sort())) throw problem();
  if (new Set(item.metadata_changes.map(field => field.field)).size !== item.metadata_changes.length || new Set(item.block_changes.map(entry => entry.block_id)).size !== item.block_changes.length) throw problem();
  const beforeBlocks = new Map((before?.blocks ?? []).map(entry => [entry.block_id, entry]));
  const afterBlocks = new Map((after?.blocks ?? []).map(entry => [entry.block_id, entry]));
  const survivors = new Set([...beforeBlocks.keys()].filter(id => afterBlocks.has(id)));
  const oldRanks = new Map((before?.blocks ?? []).filter(entry => survivors.has(entry.block_id)).map((entry, index) => [entry.block_id, index]));
  const newRanks = new Map((after?.blocks ?? []).filter(entry => survivors.has(entry.block_id)).map((entry, index) => [entry.block_id, index]));
  for (const entry of item.block_changes) {
    if (!exact(entry, ['block_id', 'changes', 'before', 'after']) || !blockId.test(entry.block_id) || !Array.isArray(entry.changes) || entry.changes.length < 1 || entry.changes.length > 8 || entry.changes.some(change => !changes.includes(change)) || new Set(entry.changes).size !== entry.changes.length || (!entry.before && !entry.after) || entry.changes.includes('added') !== (entry.before === null) || entry.changes.includes('removed') !== (entry.after === null)) throw problem();
    const selectedBefore = beforeBlocks.get(entry.block_id); const selectedAfter = afterBlocks.get(entry.block_id);
    if (!selectedBefore && !selectedAfter) throw problem();
    for (const [current, selected] of [[entry.before, selectedBefore], [entry.after, selectedAfter]] as const) if (current !== null) { await block(current); if (current.block_id !== entry.block_id || (current.document_id === owner.documentId && !same(current, selected))) throw problem(); }
    const expectedChanges: string[] = [];
    if (entry.before === null) expectedChanges.push('added'); else if (entry.after === null) expectedChanges.push('removed'); else {
      for (const field of ['body', 'kind', 'attrs'] as const) if (!same(entry.before[field], entry.after[field])) expectedChanges.push(field);
      if (entry.before.document_id !== entry.after.document_id || !sameFolder(entry.before.path, entry.after.path)) expectedChanges.push('relocated');
      if (entry.before.document_id === owner.documentId && entry.after.document_id === owner.documentId && oldRanks.get(entry.block_id) !== newRanks.get(entry.block_id)) expectedChanges.push('reordered');
      if (entry.before.source !== entry.after.source && !expectedChanges.some(field => ['body', 'kind', 'attrs'].includes(field))) expectedChanges.push('source');
    }
    if (!same(entry.changes, expectedChanges)) throw problem();
  }
  const claimed = new Set(item.block_changes.map(entry => entry.block_id));
  for (const id of new Set([...beforeBlocks.keys(), ...afterBlocks.keys()])) {
    const old = beforeBlocks.get(id); const next = afterBlocks.get(id);
    if ((!old || !next || old.body !== next.body || old.kind !== next.kind || !same(old.attrs, next.attrs) || old.source !== next.source || !sameFolder(old.path, next.path) || oldRanks.get(id) !== newRanks.get(id)) && !claimed.has(id)) throw problem();
  }
  return item;
}
export async function readDocumentHistory(owner: HistoryScope, options: { head?: string; offset?: number; limit?: number; signal?: AbortSignal } = {}) {
  scope(owner); const offset = options.offset ?? 0; const limit = options.limit ?? 20;
  if (!integer(offset) || !integer(limit, 100) || limit < 1 || (options.head !== undefined && !oid.test(options.head))) throw problem();
  const query = new URLSearchParams({ limit: String(limit), offset: String(offset) }); if (options.head) query.set('head_oid', options.head);
  return validateDocumentHistoryList(owner, await workspaceRequest<unknown>(owner, `/documents/${encodeURIComponent(owner.documentId)}/history?${query}`, { signal: options.signal }), { head: options.head, offset, limit });
}
export async function readDocumentHistoryDetail(owner: HistoryScope, head: string, commitId: string, parent?: string, signal?: AbortSignal) {
  scope(owner); if (!oid.test(head) || !oid.test(commitId) || (parent !== undefined && !oid.test(parent))) throw problem();
  const query = new URLSearchParams({ head_oid: head }); if (parent) query.set('parent_oid', parent);
  return validateDocumentHistoryDetail(owner, await workspaceRequest<unknown>(owner, `/documents/${encodeURIComponent(owner.documentId)}/history/${commitId}?${query}`, { signal }), { head, commit: commitId, parent });
}
export function documentHistoryWindow(page: DocumentHistoryList): DocumentHistoryWindow {
  const { offset, scanned_commits, ...view } = page;
  return { ...view, window_offset: offset, window_scanned_commits: scanned_commits, window_exhausted: page.has_more && (page.items.length >= historyWindowMaxItems || scanned_commits > historyWindowMaxScans - limits.max_page_commits) };
}
export function appendDocumentHistory(previous: DocumentHistoryWindow, next: DocumentHistoryList): DocumentHistoryWindow {
  if (previous.project_id !== next.project_id || previous.document_id !== next.document_id || previous.head_oid !== next.head_oid || !previous.has_more || previous.window_exhausted || next.offset !== previous.next_offset || next.limit > previous.limit || previous.shallow !== next.shallow || previous.items.length + next.items.length > historyWindowMaxItems || previous.window_scanned_commits + next.scanned_commits > historyWindowMaxScans || new Set([...previous.items, ...next.items].map(item => item.commit.commit_oid)).size !== previous.items.length + next.items.length) throw problem();
  const windowScans = previous.window_scanned_commits + next.scanned_commits; const items = [...previous.items, ...next.items]; const { offset: _offset, scanned_commits: _scans, ...view } = next;
  return { ...view, limit: previous.limit, items, window_offset: previous.window_offset, window_scanned_commits: windowScans, window_exhausted: next.has_more && (items.length >= historyWindowMaxItems || windowScans > historyWindowMaxScans - limits.max_page_commits) };
}
// Shared read-only proofs for the deterministic body undo client. Keeping the
// Unicode canonicalization and codec span checks here avoids protocol drift.
export { block as validateHistoryBlock, version as validateHistoryVersion, hash as historyHash, canonical as canonicalHistoryJson, commit as validateHistoryCommit };

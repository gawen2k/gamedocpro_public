import { createHash } from 'node:crypto';
import type { DocumentHistoryBlock, DocumentHistoryDetail, DocumentHistoryList, DocumentHistoryVersion } from './documentHistory';
export const scope = { projectId: 'proj_' + '1'.repeat(32), documentId: 'doc_history' };
export const head = 'a'.repeat(40); export const parent = 'b'.repeat(40); export const side = 'c'.repeat(40);
export const limits = { max_page_commits: 100, max_document_paths: 2000, max_document_bytes: 262144, max_snapshot_document_bytes: 16777216, max_request_object_bytes: 33554432, max_raw_diff_bytes: 1048576, max_commit_message_bytes: 65536, max_tree_bytes: 1048576, max_blocks_per_document: 2000, max_snapshot_blocks: 10000, request_timeout_seconds: 20 } as const;
export const exclusions = ['unkeyed_markdown', 'sheet_cells', 'media_versions', 'restore', 'uncommitted_changes'] as const;
function unicodeOrder(left: string, right: string) { const a = Array.from(left); const b = Array.from(right); for (let index = 0; index < Math.min(a.length, b.length); index++) { const difference = a[index].codePointAt(0)! - b[index].codePointAt(0)!; if (difference) return difference; } return a.length - b.length; }
function canonical(value: unknown): string { if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']'; if (value && typeof value === 'object') { const item = value as Record<string, unknown>; return '{' + Object.keys(item).sort(unicodeOrder).map(key => JSON.stringify(key) + ':' + canonical(item[key])).join(',') + '}'; } return JSON.stringify(value); }
export function unicodeVersion(): DocumentHistoryVersion {
  const item = version('原文 001 · 保留\n'); const block = item.blocks[0]; const prefix = ':::future{#blk_history Ａ=wide 💡=idea}\n'; const source = prefix + block.body + ':::\n'; block.attrs = { '💡': 'idea', 'Ａ': 'wide' }; block.kind = 'unsupported/raw'; block.editable = false; block.source = source; block.end = block.start + Buffer.byteLength(source); block.body_start = block.start + Buffer.byteLength(prefix); block.body_end = block.body_start + Buffer.byteLength(block.body);
  // Explicit Python Unicode-codepoint key order, independently of the client
  // comparator, keeps this a cross-language protocol regression.
  block.digest = '156908618a82df882bb1273d1435d252df05e2a184a7822308ab3fe35161cec5';
  item.source = item.source.slice(0, item.source.indexOf(':::gd-block')) + source; item.digest = createHash('sha256').update(item.source).digest('hex'); item.blob_oid = createHash('sha1').update('blob ' + Buffer.byteLength(item.source) + '\0').update(item.source).digest('hex'); return item;
}
export function version(body = '체력 100 · 보스는 예외.\n', title = '과거 규칙'): DocumentHistoryVersion {
  const metadata = { id: scope.documentId, title }; const start = Buffer.byteLength('---\nid: doc_history\ntitle: ' + title + '\n---\n\n');
  const prefix = ':::gd-block{#blk_history}\n'; const blockSource = prefix + body + ':::\n'; const source = '---\nid: doc_history\ntitle: ' + title + '\n---\n\n' + blockSource;
  const block: DocumentHistoryBlock = { block_id: 'blk_history', document_id: scope.documentId, path: 'docs/history.md', position: 0, kind: 'gd-block', body, attrs: {}, digest: createHash('sha256').update(canonical({ id: 'blk_history', kind: 'gd-block', body: body.replace(/\r\n/g, '\n'), attrs: {} })).digest('hex'), source: blockSource, start, end: start + Buffer.byteLength(blockSource), body_start: start + Buffer.byteLength(prefix), body_end: start + Buffer.byteLength(prefix + body), editable: true };
  return { document_id: scope.documentId, path: block.path, blob_oid: createHash('sha1').update('blob ' + Buffer.byteLength(source) + '\0').update(source).digest('hex'), digest: createHash('sha256').update(source).digest('hex'), source, metadata, blocks: [block], diagnostics: [] };
}
export function versionWithBlocks(order: number[]): DocumentHistoryVersion {
  const metadata = { id: scope.documentId, title: '같은 고정 문서' }; const front = '---\nid: doc_history\ntitle: 같은 고정 문서\n---\n\n'; const bodies: string[] = []; const blocks: DocumentHistoryBlock[] = []; let offset = Buffer.byteLength(front);
  for (const [position, number] of order.entries()) {
    const id = 'blk_history_' + number; const body = '조건 001 · 예외 유지.\n'; const prefix = ':::gd-block{#' + id + '}\n'; const source = prefix + body + ':::\n';
    blocks.push({ block_id: id, document_id: scope.documentId, path: 'docs/history.md', position, kind: 'gd-block', body, attrs: {}, digest: createHash('sha256').update(canonical({ id, kind: 'gd-block', body, attrs: {} })).digest('hex'), source, start: offset, end: offset + Buffer.byteLength(source), body_start: offset + Buffer.byteLength(prefix), body_end: offset + Buffer.byteLength(prefix + body), editable: true });
    offset += Buffer.byteLength(source); bodies.push(source);
  }
  const source = front + bodies.join('');
  return { document_id: scope.documentId, path: 'docs/history.md', blob_oid: createHash('sha1').update('blob ' + Buffer.byteLength(source) + '\0').update(source).digest('hex'), digest: createHash('sha256').update(source).digest('hex'), source, metadata, blocks, diagnostics: [] };
}
export const commit = { commit_oid: head, parent_oids: [parent, side], author_name: '기획자', author_email: 'fixture@localhost', authored_at: '2026-10-15T00:00:00Z', committer_name: '게임닥', committed_at: '2026-10-15T00:00:01Z', message: '보스 예외 유지\n\nReason: 비용 001 미정 보존\n', subject: '보스 예외 유지' };
export function list(patch: Partial<DocumentHistoryList> = {}): DocumentHistoryList { return { format_version: 1, project_id: scope.projectId, document_id: scope.documentId, head_oid: head, scope: 'first_parent', items: [{ commit, before_path: 'docs/history.md', after_path: 'docs/history.md', source_changed: true, path_changed: false }], offset: 0, limit: 20, scanned_commits: 1, next_offset: null, has_more: false, shallow: false, limits, exclusions: [...exclusions], ...patch }; }
export function detail(patch: Partial<DocumentHistoryDetail> = {}): DocumentHistoryDetail {
  const before = version(); const after = version('체력 120 · 보스는 예외.\n', '현재 규칙');
  return { format_version: 1, project_id: scope.projectId, document_id: scope.documentId, head_oid: head, commit, parent_oid: parent, before, after, metadata_changes: [{ field: 'title', before: '과거 규칙', after: '현재 규칙' }], block_changes: [{ block_id: 'blk_history', changes: ['body'], before: before.blocks[0], after: after.blocks[0] }], raw_diff: '--- a/docs/history.md\n+++ b/docs/history.md\n-체력 100\n+체력 120\n', source_changed: true, path_changed: false, shallow: false, limits, exclusions: [...exclusions], ...patch };
}
export const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });

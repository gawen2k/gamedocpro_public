import { createHash } from 'node:crypto';
import type { DocumentImportSourceView, DocumentImportTargets, DocumentImportView } from './documentImport';
export const scope = { projectId: 'proj_mdimport' };
export const sourceId = 'idsource_' + '1'.repeat(32); export const reviewId = 'dimport_' + '2'.repeat(32);
export const originalText = '\ufeff# 원문\r\n\r\n<script>secretRaw()</script>\r\n<div data-opaque="001">보존\n끝';
export const rawBytes = new TextEncoder().encode(originalText);
export const sha256 = createHash('sha256').update(rawBytes).digest('hex');
export const previewDigest = 'a'.repeat(64);
export function sourceView(patch: Partial<DocumentImportSourceView> = {}): DocumentImportSourceView {
  return { format_version: 1, id: sourceId, project_id: scope.projectId, storage_mode: 'local', request_id: 'req_source', sha256, size_bytes: rawBytes.length, created_at: '2026-10-15T00:00:00Z', preview: { excerpt: originalText, excerpt_truncated: false, metadata_truncated: false, document_id: null, title: null, module: null, status: null, block_count: 0, unsupported_count: 2, bom: true, newline: 'mixed', ends_with_newline: false, errors: [], error_count: 0 }, ...patch };
}
export function targetViews(): DocumentImportTargets { return { project_id: scope.projectId, storage_mode: 'local', targets: [{ document_id: 'doc_target', title: '기존 문서', module: 'design', status: 'draft', sha256: 'f'.repeat(64), size_bytes: 100, block_count: 1 }], truncated: false }; }
export function importView(patch: Partial<DocumentImportView> = {}): DocumentImportView {
  return { format_version: 1, id: reviewId, project_id: scope.projectId, request_id: 'req_prepare', source_id: sourceId, source_sha256: sha256, mode: 'new', document_id: 'doc_created', target_title: '새 기획 문서', status: 'ready', preview_digest: previewDigest, preview: { digest: previewDigest, counts: { source_bytes: rawBytes.length, projected_bytes: rawBytes.length + 150, block_count: 1, unsupported_count: 2, changed_blocks: 1, error_count: 0 }, before: null, after: { sha256: '6'.repeat(64), size_bytes: rawBytes.length + 150, excerpt: '---\nid: doc_created\n---\n' + originalText, excerpt_truncated: false }, reference_coverage: 'supported_only', opaque_references_unverified: true, errors: [], errors_truncated: false, read_digest: 'b'.repeat(64), head_oid: 'c'.repeat(40) }, created_at: '2026-10-15T00:00:00Z', finished_at: null, revision: 1, checkpoint_status: 'not_started', checkpoint: null, receipt: null, error: null, ...patch };
}
export function appliedView(committed = false): DocumentImportView { return importView({ status: 'applied', finished_at: '2026-10-15T00:01:00Z', revision: 2, receipt: { operation_id: 'op_imported', generation: 1, saved: true, committed, synced: false, commit_oid: committed ? 'e'.repeat(40) : null } }); }
export const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } });
export function originalResponse(headers: Record<string, string> = {}, body: Uint8Array = rawBytes) { return new Response(body as unknown as BodyInit, { headers: { 'Content-Type': 'application/octet-stream', 'Content-Disposition': 'attachment; filename="parkd-document-import-source.md"', 'Content-Length': String(rawBytes.length), 'X-Content-Type-Options': 'nosniff', 'X-GDP-Project-ID': scope.projectId, 'X-GDP-Source-ID': sourceId, 'X-GDP-Source-SHA256': sha256, ...headers } }); }
export function fileFromBytes(bytes: Uint8Array = rawBytes, name = '원본.md') { const file = new File([bytes as unknown as BlobPart], name); Object.defineProperty(file, 'arrayBuffer', { configurable: true, value: async () => new Uint8Array(bytes).buffer }); return file; }

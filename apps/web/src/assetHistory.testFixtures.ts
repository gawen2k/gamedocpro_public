import { createHash } from 'node:crypto';
import { canonicalHistoryJson } from './documentHistory';
import { version as docVersion, commit, parent, head } from './documentHistory.testFixtures';
import { assetHistoryLimits, assetHistoryExclusions, type AssetHistoryDetail, type AssetHistoryList, type AssetHistoryVersion } from './assetHistory';
export { head, parent, commit };
export const scope = { projectId: 'proj_' + '1'.repeat(32), assetId: 'asset_history' };
export const bytes = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10, 1, 2, 3]);
export const hash = (value: string | Uint8Array) => createHash('sha256').update(value).digest('hex');
const gitBlob = (source: string) => createHash('sha1').update('blob ' + Buffer.byteLength(source) + '\0').update(source).digest('hex');
export function version(description = '과거 설명 001', id = scope.assetId): AssetHistoryVersion {
  const asset = { format_version: 1 as const, id, kind: 'image' as const, module: 'combat', status: 'draft' as const, title: '과거 전투 이미지', description, description_status: 'provided' as const, tags: ['보스'], source_capture_id: null, original_filename: '과거.png', blob: { sha256: hash(bytes), extension: 'png', mime_type: 'image/png', size_bytes: bytes.length } };
  const source = JSON.stringify(asset, null, 2) + '\n';
  return { asset_id: id, path: `assets/meta/${id}.json`, metadata_blob_oid: gitBlob(source), digest: hash(source), source, asset, blob_path: `assets/blobs/${asset.blob.sha256.slice(0, 2)}/${asset.blob.sha256}.png`, content_blob_oid: 'c'.repeat(40), content_git_size: bytes.length };
}
export function document(asset = scope.assetId, owner = 'doc_history') {
  const doc = docVersion('당시 전투 맥락 001\n'); const block = doc.blocks[0]; const front = `---\nid: ${owner}\ntitle: 과거 규칙\n---\n\n`; const prefix = `:::gd-media{#blk_history asset=${asset}}\n`;
  block.document_id = owner; block.path = `docs/${owner}.md`; block.kind = 'gd-media'; block.attrs = { asset }; block.editable = false; block.source = prefix + block.body + ':::\n'; block.start = Buffer.byteLength(front); block.body_start = block.start + Buffer.byteLength(prefix); block.body_end = block.body_start + Buffer.byteLength(block.body); block.end = block.start + Buffer.byteLength(block.source); block.digest = hash(canonicalHistoryJson({ id: block.block_id, kind: block.kind, attrs: block.attrs, body: block.body }));
  return { ...doc, document_id: owner, path: block.path, metadata: { ...doc.metadata, id: owner }, blocks: [block], source: front + block.source, digest: hash(front + block.source), blob_oid: gitBlob(front + block.source) };
}
export function detail(replacement = false): AssetHistoryDetail {
  const before = version(); const after = version('현재 기록의 새 설명 001'); const old = document(); const next = document(replacement ? 'asset_other' : scope.assetId, replacement ? 'doc_moved' : 'doc_history');
  const reference = (doc: ReturnType<typeof document>) => ({ document_id: doc.document_id, path: doc.path, block_id: doc.blocks[0].block_id, asset_id: doc.blocks[0].attrs.asset, block: doc.blocks[0] });
  return { format_version: 1, project_id: scope.projectId, asset_id: scope.assetId, head_oid: head, commit: { ...commit, parent_oids: [parent] }, parent_oid: parent, reference_coverage: 'complete_gd_media_document_references', before, after, metadata_changes: [{ field: 'description', before_present: true, after_present: true, before: before.asset.description, after: after.asset.description }], before_documents: [old], after_documents: [next], before_related_assets: [before], after_related_assets: [replacement ? version('교체 후 별도 asset 설명', 'asset_other') : after], reference_changes: replacement ? [{ block_id: 'blk_history', changes: ['replaced', 'relocated'], before: reference(old), after: reference(next) }] : [], raw_diff: '--- before\n+++ after\n-과거 설명\n+새 설명\n', source_changed: true, blob_changed: false, path_changed: false, reference_changed: replacement, shallow: false, limits: assetHistoryLimits, exclusions: [...assetHistoryExclusions] };
}
export function list(patch: Partial<AssetHistoryList> = {}): AssetHistoryList { return { format_version: 1, project_id: scope.projectId, asset_id: scope.assetId, head_oid: head, scope: 'first_parent', reference_coverage: 'complete_gd_media_document_references', items: [{ commit: { ...commit, parent_oids: [parent] }, before_path: version().path, after_path: version().path, source_changed: true, blob_changed: false, path_changed: false, reference_changed: false }], offset: 0, limit: 20, scanned_commits: 1, next_offset: null, has_more: false, shallow: false, limits: assetHistoryLimits, exclusions: [...assetHistoryExclusions], ...patch }; }
export const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });
export function contentHeaders() { const value = version(); return { 'Content-Type': 'image/png', 'Content-Length': String(bytes.length), ETag: `"${value.asset.blob.sha256}"`, 'X-GDP-History-Head': head, 'X-GDP-History-Commit': head, 'X-GDP-History-Asset-Id': scope.assetId, 'X-GDP-Content-SHA256': value.asset.blob.sha256, 'X-GDP-Content-Size': String(bytes.length), 'X-GDP-Content-Verified': 'true', 'X-GDP-Storage-Mode': 'plain_git', 'X-Content-Type-Options': 'nosniff' }; }

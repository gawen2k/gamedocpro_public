import { createHash } from 'node:crypto';
import type { DocumentExportScope, DocumentExportStorageState } from './documentExport';
export const exportScope: DocumentExportScope = { projectId: 'proj_md_export', documentId: 'doc_export' };
export const sourceBytes = new TextEncoder().encode('\ufeff---\r\nformat_version: 1\r\nid: doc_export\r\ntitle: 원본 001\r\n---\r\n:::gd-block{id="blk_one"}\r\n원래  두 칸\n<unsupported data-value="001">원문</unsupported>\r\n:::\r\n:::gd-media{asset="asset_one"}\r\n:::\n:::gd-sheet{sheet="sheet_one" view="view_one"}\r\n:::\r\n마지막 개행 없음');
export function documentResponse(options: { scope?: DocumentExportScope; bytes?: Uint8Array<ArrayBuffer>; storageState?: DocumentExportStorageState; headers?: Record<string, string>; status?: number; body?: ReadableStream<Uint8Array> } = {}) {
  const scope = options.scope ?? exportScope; const bytes = options.bytes ?? sourceBytes;
  return new Response(options.body ?? bytes.slice(), { status: options.status ?? 200, headers: {
    'Content-Type': 'text/markdown; charset=utf-8', 'Content-Disposition': 'attachment; filename="parkd-document.md"', 'Content-Length': String(bytes.length),
    'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'private, no-store', 'X-GDP-Project-ID': scope.projectId, 'X-GDP-Document-ID': scope.documentId,
    'X-GDP-Export-SHA256': createHash('sha256').update(bytes).digest('hex'), 'X-GDP-Export-Version': '1',
    'X-GDP-Export-Storage-State': options.storageState ?? 'saved_pending', ...options.headers,
  } });
}
export async function blobBytes(blob: Blob): Promise<Uint8Array> { return new Promise((resolve, reject) => { const reader = new FileReader(); reader.onload = () => resolve(new Uint8Array(reader.result as ArrayBuffer)); reader.onerror = reject; reader.readAsArrayBuffer(blob); }); }

import { createHash } from 'node:crypto';
import type { SheetExportFormat, SheetExportScope } from './sheetExport';
export const exportScope: SheetExportScope = { projectId: 'proj_export', sheetId: 'sheet_export' };
// The transport treats ZIP bytes as opaque. Actual ZIP entries are checked by HTTP E2E.
export const archiveBytes = new Uint8Array([0x50, 0x4b, 3, 4, ...new TextEncoder().encode('opaque schema_source 9007199254740993123456789')]);
export function archiveResponse(options: { scope?: SheetExportScope; format?: SheetExportFormat; bytes?: Uint8Array<ArrayBuffer>; headers?: Record<string, string>; status?: number; body?: ReadableStream<Uint8Array> } = {}) {
  const scope = options.scope ?? exportScope; const bytes = options.bytes ?? archiveBytes;
  return new Response(options.body ?? bytes.slice(), { status: options.status ?? 200, headers: {
    'Content-Type': 'application/zip', 'Content-Disposition': 'attachment; filename="parkd-sheet-export.zip"', 'Content-Length': String(bytes.length),
    'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'private, no-store', 'X-GDP-Project-ID': scope.projectId, 'X-GDP-Sheet-ID': scope.sheetId,
    'X-GDP-Export-Format': options.format ?? 'csv', 'X-GDP-Export-SHA256': createHash('sha256').update(bytes).digest('hex'), ...options.headers,
  } });
}
export async function blobBytes(blob: Blob): Promise<Uint8Array> { return new Promise((resolve, reject) => { const reader = new FileReader(); reader.onload = () => resolve(new Uint8Array(reader.result as ArrayBuffer)); reader.onerror = reject; reader.readAsArrayBuffer(blob); }); }

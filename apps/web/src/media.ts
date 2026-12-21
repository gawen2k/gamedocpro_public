import { projectRequest } from './project';
import { t } from './i18n';
import { workspaceRequest, type MutationTicket } from './workspace';
import type { AssetInsertTarget, MediaMutationResult, MediaUpload, ReadSetEntry, StartAssetUpload } from '../../../packages/contracts/http-types';
export type { Asset, AssetView, MediaCapabilities, MediaMutationResult } from '../../../packages/contracts/http-types';

export interface MediaRoute { projectId: string; assetId: string | null }
export type MediaReference = ReadSetEntry;
export type InsertMediaTarget = Required<AssetInsertTarget>;
export type UploadInput = Required<StartAssetUpload>;
export type UploadStatus = MediaUpload;
export interface UploadAttempt {
  file: File; idsKey: string; startKey: string; contentKey: string; completeKey: string; requestId: string;
  input: Omit<UploadInput, 'asset_id' | 'insert_target'> & { insert_target: Omit<InsertMediaTarget, 'block_id'> | null };
  ids?: string[]; ticket?: MutationTicket<UploadInput>; upload?: UploadStatus;
  result?: MediaMutationResult;
}

const id = /^[a-z]+_[A-Za-z0-9][A-Za-z0-9_-]*$/;
export function mediaRoute(path: string): MediaRoute | null {
  const match = /^\/p\/([^/]+)\/assets(?:\/([^/]+))?$/.exec(path);
  if (!match) return null;
  try {
    const projectId = decodeURIComponent(match[1]);
    const assetId = match[2] ? decodeURIComponent(match[2]) : null;
    if (!id.test(projectId) || (assetId && !/^asset_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(assetId))) return null;
    return { projectId, assetId };
  } catch { return null; }
}
export function assetRoute(projectId: string, assetId?: string | null) {
  return `/p/${encodeURIComponent(projectId)}/assets${assetId ? `/${encodeURIComponent(assetId)}` : ''}`;
}
export function mediaContentUrl(route: Pick<MediaRoute, 'projectId'>, assetId: string, download = false): string {
  return `/api/v1/projects/${encodeURIComponent(route.projectId)}/assets/${encodeURIComponent(assetId)}/content${download ? '?download=true' : ''}`;
}
/** Server-made thumbnail widths (ADR 0117 section 4). */
export const thumbnailWidths = [320, 640, 1280] as const;
export function mediaThumbnailUrl(route: Pick<MediaRoute, 'projectId'>, assetId: string, width: typeof thumbnailWidths[number], version?: string | null): string {
  return `/api/v1/projects/${encodeURIComponent(route.projectId)}/assets/${encodeURIComponent(assetId)}/thumbnail?${new URLSearchParams({ w: String(width), ...(version ? { v: version } : {}) })}`;
}
export function thumbnailSrcSet(route: Pick<MediaRoute, 'projectId'>, assetId: string, version: string | null, smallSource: string): string {
  return [
    `${smallSource} 320w`,
    ...thumbnailWidths.slice(1).map(width => `${mediaThumbnailUrl(route, assetId, width, version)} ${width}w`),
  ].join(', ');
}
type ReadyThumbnail = { kind: 'ready'; width: number; height: number; animated: boolean; blob: Blob; etag: string | null };
/**
 * What a document shows for an image (ADR 0117 section 4):
 * - ready: the thumbnail, opening the original on click
 * - original: no generator on this server, show the original as before
 * - missing: the original file is missing (follows the existing missing-file notice)
 * - unavailable: a placeholder with an "원본 보기" button; the original is not loaded automatically
 * - pending: still being made; retry after ``retry`` seconds
 */
export type ThumbnailProbe =
  | ReadyThumbnail
  | { kind: 'original' }
  | { kind: 'missing' }
  | { kind: 'unavailable'; reason: string }
  | { kind: 'pending'; retry: number };
/** Read the smallest thumbnail's state. The cookie authorizes it like the original content URL. */
export async function probeThumbnail(route: Pick<MediaRoute, 'projectId'>, assetId: string, signal?: AbortSignal, cached?: ReadyThumbnail): Promise<ThumbnailProbe> {
  const response = await fetch(mediaThumbnailUrl(route, assetId, thumbnailWidths[0]), {
    method: 'GET', credentials: 'same-origin', signal,
    ...(cached?.etag ? { cache: 'no-store', headers: { 'If-None-Match': cached.etag } } : {}),
  });
  if (response.status === 304 && cached?.etag) return cached;
  if (response.ok) {
    const blob = await response.blob();
    if (!['image/jpeg', 'image/webp'].includes(blob.type) || !blob.size) return { kind: 'unavailable', reason: 'invalid_thumbnail' };
    const number = (name: string) => Number.parseInt(response.headers.get(name) ?? '', 10) || 0;
    return { kind: 'ready', blob, etag: response.headers.get('ETag'), width: number('X-Thumbnail-Width'), height: number('X-Thumbnail-Height'), animated: response.headers.get('X-Thumbnail-Animated') === '1' };
  }
  if (response.status === 503) {
    const retry = Number.parseInt(response.headers.get('Retry-After') ?? '', 10);
    return { kind: 'pending', retry: Number.isFinite(retry) && retry > 0 ? Math.min(retry, 30) : 2 };
  }
  let reason = `http_${response.status}`;
  try {
    const body = await response.json() as { detail?: { code?: string; details?: { reason?: string } } };
    if (body.detail?.code === 'thumbnail_unavailable' && body.detail.details?.reason) reason = body.detail.details.reason;
  } catch { /* keep the status reason */ }
  if (reason === 'generator_unavailable') return { kind: 'original' };
  if (reason === 'content_missing') return { kind: 'missing' };
  return { kind: 'unavailable', reason };
}

/** One document workspace owns this bounded cache. Store bytes without retaining object URLs. */
export class DocumentThumbnails {
  private entries = new Map<string, ReadyThumbnail>();
  private bytes = 0;

  get(key: string) { return this.entries.get(key); }

  remove(key: string) {
    const previous = this.entries.get(key);
    if (!previous) return;
    this.bytes -= previous.blob.size;
    this.entries.delete(key);
  }

  store(key: string, thumbnail: ReadyThumbnail) {
    this.remove(key);
    const maxBytes = 16 * 1024 * 1024;
    if (thumbnail.blob.size > maxBytes) return;
    this.entries.set(key, thumbnail);
    this.bytes += thumbnail.blob.size;
    while (this.bytes > maxBytes || this.entries.size > 64) {
      const oldest = this.entries.keys().next().value;
      if (oldest === undefined) break;
      this.remove(oldest);
    }
  }
}
/** The image's displayed CSS width for `sizes`: the block width inside a 780px document. */
export function thumbnailSizesFor(layout: { align: string | null; width: string | null }): string {
  const percent = layout.width ? Number.parseFloat(layout.width) : layout.align === 'left' || layout.align === 'right' ? 50 : 100;
  return `(max-width: 820px) ${percent >= 100 ? 100 : Math.max(percent, 50)}vw, ${Math.round(780 * percent / 100)}px`;
}
export function sizeLabel(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}
export function newUploadAttempt(file: File, input: Omit<UploadAttempt['input'], 'request_id' | 'original_filename' | 'size_bytes'>): UploadAttempt {
  const requestId = `req_${crypto.randomUUID()}`;
  const key = crypto.randomUUID();
  return {
    file, idsKey: crypto.randomUUID(), startKey: key, contentKey: key, completeKey: key, requestId,
    input: { ...input, request_id: requestId, original_filename: file.name, size_bytes: file.size },
  };
}
export async function uploadMedia(route: Pick<MediaRoute, 'projectId'>, attempt: UploadAttempt, onStage: (stage: string) => void): Promise<MediaMutationResult> {
  if (attempt.result) return attempt.result;
  onStage(t('저장 준비 중…'));
  if (!attempt.ids) attempt.ids = (await workspaceRequest<{ ids: string[] }>(route, '/ids', { ticket: { key: attempt.idsKey, body: { kinds: attempt.input.insert_target ? ['asset', 'blk'] : ['asset'] } } })).ids;
  if (!attempt.ticket) attempt.ticket = {
    key: attempt.startKey,
    body: { ...attempt.input, asset_id: attempt.ids[0], insert_target: attempt.input.insert_target ? { ...attempt.input.insert_target, block_id: attempt.ids[1] } : null },
  };
  if (!attempt.upload) attempt.upload = await workspaceRequest<UploadStatus>(route, '/assets/uploads', { ticket: attempt.ticket });
  if (attempt.upload.state === 'started') {
    onStage(t('파일 전송 중…'));
    attempt.upload = await projectRequest<UploadStatus>(`/projects/${encodeURIComponent(route.projectId)}/assets/uploads/${encodeURIComponent(attempt.upload.upload_id)}/content`, {
      method: 'PUT', key: attempt.contentKey,
      rawBody: attempt.file, contentType: 'application/octet-stream',
    });
  }
  onStage(t('파일 검증과 원본 저장 중…'));
  attempt.result = await workspaceRequest<MediaMutationResult>(route, `/assets/uploads/${encodeURIComponent(attempt.upload.upload_id)}/complete`, { ticket: { key: attempt.completeKey, body: { request_id: attempt.requestId, expected_sha256: attempt.upload.sha256 } } });
  return attempt.result;
}


import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MediaAssetCard } from './MediaBlock';
import { DocumentThumbnailCache, MediaThumbnail } from './MediaViewer';
import { DocumentThumbnails, probeThumbnail, thumbnailSizesFor, type AssetView } from './media';
import { stubProjectFetch } from './testFetch';

// ADR 0117 stage 6: document images show the server thumbnail and open the original in a viewer.
const route = { projectId: 'proj_media' };
const view = {
  asset: { id: 'asset_map', kind: 'image', title: '지도', module: 'combat', status: 'draft', description: '', description_status: 'missing', tags: [], source_capture_id: null, original_filename: 'map.gif', format_version: 1, blob: { sha256: 'c'.repeat(64), extension: 'gif', mime_type: 'image/gif', size_bytes: 10 } },
  digest: 'd'.repeat(64), generation: 1, references: [], file_status: 'available', display: 'image',
  content_url: '/api/v1/projects/proj_media/assets/asset_map/content',
} as unknown as AssetView;

let container: HTMLDivElement; let root: Root;
type Reply = () => Response | Promise<Response>;
function json(status: number, body: unknown, headers: Record<string, string> = {}) { return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json', ...headers } }); }
function unavailable(reason: string) { return json(404, { detail: { code: 'thumbnail_unavailable', message: '없음', details: { reason } } }); }
function ready(animated = false, etag = '"first"') { return new Response(etag, { status: 200, headers: { 'Content-Type': 'image/jpeg', ETag: etag, 'X-Thumbnail-Width': '320', 'X-Thumbnail-Height': '160', 'X-Thumbnail-Animated': animated ? '1' : '0' } }); }
function serve(...replies: Reply[]) {
  const fetch = vi.fn(async (_url: string, _init?: RequestInit) => (replies.length > 1 ? replies.shift()! : replies[0])());
  return stubProjectFetch(fetch);
}
const createObjectURL = vi.fn();
const revokeObjectURL = vi.fn();
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  createObjectURL.mockReset().mockImplementation(() => `blob:thumbnail-${createObjectURL.mock.calls.length}`);
  revokeObjectURL.mockClear();
  const NativeURL = URL;
  vi.stubGlobal('URL', class extends NativeURL { static createObjectURL = createObjectURL; static revokeObjectURL = revokeObjectURL; });
  container = document.createElement('div'); container.id = 'root'; document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); vi.useRealTimers(); });
async function render() {
  await act(async () => root.render(createElement(MediaThumbnail, { route, view, sizes: '780px', fallback: createElement('img', { className: 'original-fallback', src: view.content_url }) })));
  await act(async () => { await Promise.resolve(); });
}
const dialog = () => document.querySelector<HTMLElement>('[role="dialog"]');
function press(key: string, target: EventTarget = document) { target.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true })); }

describe('document thumbnails', () => {
  it('shows a thumbnail with srcset and opens the original viewer; Esc closes and returns focus', async () => {
    const fetch = serve(() => ready(true));
    await render();
    expect(fetch.mock.calls[0][0]).toBe('/api/v1/projects/proj_media/assets/asset_map/thumbnail?w=320');
    const trigger = container.querySelector<HTMLButtonElement>('button.media-thumb')!;
    expect(trigger.getAttribute('aria-label')).toBe('지도 원본 보기');
    const image = trigger.querySelector('img')!;
    expect(image.getAttribute('srcset')).toMatch(/^blob:thumbnail-1 320w, .*w=640.* 640w, .*w=1280.* 1280w$/);
    expect(image.getAttribute('sizes')).toBe('780px');
    expect(image.getAttribute('width')).toBe('320'); expect(image.getAttribute('height')).toBe('160');
    expect(trigger.textContent).toContain('움직이는 이미지');
    trigger.focus();
    await act(async () => trigger.click());
    const opened = dialog()!;
    expect(opened.getAttribute('aria-modal')).toBe('true');
    expect(opened.querySelector('img')!.getAttribute('src')).toBe(view.content_url);
    expect(document.activeElement?.textContent).toBe('닫기');
    const links = [...opened.querySelectorAll('a')];
    expect(links.map(link => link.textContent)).toEqual(['원본 내려받기']);
    expect(links[0].getAttribute('href')).toContain('download=true');
    // The page behind cannot be used or scrolled while the popup is open.
    expect(container.inert).toBe(true);
    expect(document.documentElement.classList.contains('media-viewer-open')).toBe(true);
    const [fit, actual] = [...opened.querySelectorAll<HTMLButtonElement>('[aria-label="보기 크기"] button')];
    expect(fit.getAttribute('aria-pressed')).toBe('true');
    await act(async () => actual.click());
    expect(actual.getAttribute('aria-pressed')).toBe('true');
    expect(opened.querySelector('.media-viewer-actual')).not.toBeNull();
    await act(async () => press('Escape'));
    expect(dialog()).toBeNull();
    expect(container.inert).toBe(false);
    expect(document.documentElement.classList.contains('media-viewer-open')).toBe(false);
    expect(document.activeElement).toBe(trigger);
  });

  it('closes when the image or the dimmed backdrop is clicked, without leaving the page', async () => {
    serve(() => ready());
    await render();
    const trigger = container.querySelector<HTMLButtonElement>('button.media-thumb')!;
    const before = window.location.href;
    await act(async () => trigger.click());
    await act(async () => dialog()!.querySelector<HTMLImageElement>('.media-viewer-stage img')!.click());
    expect(dialog()).toBeNull();
    expect(document.activeElement).toBe(trigger);
    await act(async () => trigger.click());
    await act(async () => dialog()!.click());  // the backdrop itself
    expect(dialog()).toBeNull();
    await act(async () => trigger.click());
    await act(async () => dialog()!.querySelector<HTMLButtonElement>('[aria-label="보기 크기"] button')!.click());
    expect(dialog()).not.toBeNull();  // controls do not close it
    await act(async () => press('Escape'));
    expect(window.location.href).toBe(before);
  });

  it('keeps Tab focus inside the viewer and closes with the close button', async () => {
    serve(() => ready());
    await render();
    await act(async () => container.querySelector<HTMLButtonElement>('button.media-thumb')!.click());
    const close = document.activeElement as HTMLButtonElement;
    expect(close.textContent).toBe('닫기');
    const first = dialog()!.querySelector<HTMLButtonElement>('button')!;
    await act(async () => press('Tab', close));
    expect(document.activeElement).toBe(first);
    await act(async () => press('Tab'));  // not trapped mid-dialog
    await act(async () => close.click());
    expect(dialog()).toBeNull();
  });

  it('shows the original as before when the server has no generator', async () => {
    serve(() => unavailable('generator_unavailable'));
    await render();
    expect(container.querySelector('.original-fallback')).not.toBeNull();
    expect(container.querySelector('button.media-thumb')).toBeNull();
  });

  it('does not load the original automatically when a thumbnail cannot be made', async () => {
    serve(() => unavailable('too_large'));
    await render();
    const placeholder = container.querySelector('.media-thumb-unavailable')!;
    expect(placeholder.textContent).toContain('미리보기를 만들 수 없음');
    expect(placeholder.getAttribute('data-reason')).toBe('too_large');
    expect(container.querySelector('img')).toBeNull();
    await act(async () => placeholder.querySelector('button')!.click());
    expect(dialog()?.querySelector('img')?.getAttribute('src')).toBe(view.content_url);
  });

  it('follows the missing-original notice for a missing file', async () => {
    serve(() => unavailable('content_missing'));
    await render();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain('원본 파일이 누락됐습니다');
  });

  it('shows loading while the thumbnail is being made and retries after Retry-After', async () => {
    vi.useFakeTimers();
    const fetch = serve(() => json(503, { detail: { code: 'thumbnail_pending' } }, { 'Retry-After': '2' }), () => ready());
    await render();
    expect(container.querySelector('[role="status"]')?.textContent).toBe('미리보기를 불러오는 중…');
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(container.querySelector('button.media-thumb')).not.toBeNull();
  });

  it('replaces a thumbnail that fails to load with the placeholder', async () => {
    serve(() => ready());
    await render();
    await act(async () => container.querySelector('button.media-thumb img')!.dispatchEvent(new Event('error')));
    expect(container.querySelector('.media-thumb-unavailable')).not.toBeNull();
  });

  it('displays the previous thumbnail while checking the asset and keeps its bytes on 304', async () => {
    const cache = new DocumentThumbnails();
    let releaseAsset!: (value: Response) => void;
    let releaseThumbnail!: (value: Response) => void;
    const pendingAsset = new Promise<Response>(resolve => { releaseAsset = resolve; });
    const pendingThumbnail = new Promise<Response>(resolve => { releaseThumbnail = resolve; });
    const fetch = serve(() => json(200, view), () => ready(), () => pendingAsset, () => pendingThumbnail);
    const block = { id: 'blk_map', kind: 'gd-media', start: 0, end: 40, body: '', attrs: { asset: view.asset.id }, digest: view.digest, editable: true };
    const card = () => createElement(DocumentThumbnailCache.Provider, { value: cache },
      createElement(MediaAssetCard, { route: { ...route }, assetId: view.asset.id, documentId: 'doc_map', block }));
    await act(async () => root.render(card()));
    const firstBlob = createObjectURL.mock.calls[0][0];
    await act(async () => root.render(null));
    await act(async () => root.render(card()));
    expect(container.querySelector('img')?.getAttribute('src')).toMatch(/^blob:/);
    expect(fetch).toHaveBeenCalledTimes(3);
    await act(async () => releaseAsset(json(200, view)));
    const image = container.querySelector<HTMLImageElement>('button.media-thumb img')!;
    const cachedSource = image.getAttribute('src');
    expect(cachedSource).toMatch(/^blob:/);
    expect(fetch.mock.calls[3][1]?.headers).toEqual({ 'If-None-Match': '"first"' });
    await act(async () => releaseThumbnail(new Response(null, { status: 304 })));
    expect(image.getAttribute('src')).toBe(cachedSource);
    expect(image.getAttribute('srcset')).toContain(`${cachedSource} 320w`);
    expect(createObjectURL.mock.calls.every(([blob]) => blob === firstBlob)).toBe(true);
  });

  it('replaces the cached image on update, hides it on denial, and isolates workspace caches', async () => {
    const cache = new DocumentThumbnails();
    const cacheKey = 'doc_map/asset_map';
    const thumbnail = (owner: DocumentThumbnails) => createElement(DocumentThumbnailCache.Provider, { value: owner },
      createElement(MediaThumbnail, { route, view, sizes: '780px', fallback: null, cacheKey }));
    const reopen = async (owner: DocumentThumbnails) => {
      await act(async () => root.render(null));
      await act(async () => root.render(thumbnail(owner)));
    };
    serve(() => ready());
    await reopen(cache);
    const first = cache.get(cacheKey);

    serve(() => ready(false, '"changed"'));
    await reopen(cache);
    const changed = cache.get(cacheKey);
    expect(changed?.etag).toBe('"changed"');
    expect(changed?.blob).not.toBe(first?.blob);
    expect(container.querySelector('img')?.getAttribute('srcset')).toContain('v=%22changed%22');

    serve(() => new Promise<Response>(() => {}));
    await reopen(new DocumentThumbnails());
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('[role="status"]')).not.toBeNull();

    serve(() => json(403, {}));
    await reopen(cache);
    expect(container.querySelector('img')).toBeNull();
    expect(cache.get(cacheKey)).toBeUndefined();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain('접근할 수 없습니다');
  });
});

describe('thumbnail helpers', () => {
  it('maps responses to display states', async () => {
    serve(() => unavailable('decode_failed'));
    expect(await probeThumbnail(route, 'asset_map')).toEqual({ kind: 'unavailable', reason: 'decode_failed' });
    serve(() => json(401, { detail: { code: 'authentication_required' } }));
    expect(await probeThumbnail(route, 'asset_map')).toEqual({ kind: 'unavailable', reason: 'http_401' });
  });

  it('sizes follow the block layout inside the 780px document', () => {
    expect(thumbnailSizesFor({ align: null, width: null })).toBe('(max-width: 820px) 100vw, 780px');
    expect(thumbnailSizesFor({ align: 'right', width: null })).toBe('(max-width: 820px) 50vw, 390px');
    expect(thumbnailSizesFor({ align: 'left', width: '33%' })).toBe('(max-width: 820px) 50vw, 257px');
    expect(thumbnailSizesFor({ align: null, width: '75%' })).toBe('(max-width: 820px) 75vw, 585px');
  });
});

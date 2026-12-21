import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MediaAssetCard, MediaDescriptionEditor, MediaPreview, MediaUploadForm } from './MediaBlock';
import { assetRoute, mediaContentUrl, mediaRoute, newUploadAttempt, uploadMedia, type AssetView } from './media';
import { stubProjectFetch } from './testFetch';

const scope = { projectId: 'proj_first' };
const digest = 'a'.repeat(64);
const view: AssetView = { asset: { format_version: 1, id: 'asset_first', kind: 'image', module: 'combat', status: 'draft', title: '숲 입구', description: '기존 설명  두 칸', description_status: 'provided', tags: ['강화'], source_capture_id: null, original_filename: 'forest.png', blob: { sha256: digest, extension: 'png', mime_type: 'image/png', size_bytes: 64 } }, digest, generation: 1, references: [], file_status: 'available', content_url: '/ignored', display: 'image' };
let container: HTMLDivElement;
let root: Root;
beforeEach(() => { vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
function response(body: unknown, status = 200) { return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }); }
async function input(value: string) {
  await act(async () => { const element = container.querySelector('textarea')!; Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(element, value); element.dispatchEvent(new Event('input', { bubbles: true })); });
}
async function submit() { await act(async () => { container.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })); }); }

describe('media links and binary request identity', () => {
  it('keeps project and asset identity in routes, and never places the session token in a content URL', () => {
    const url = new URL(assetRoute('proj_first', 'asset_first'), 'http://127.0.0.1');
    expect(mediaRoute(url.pathname)).toEqual({ projectId: 'proj_first', assetId: 'asset_first' });
    for (const path of ['/p/proj_first/assets/doc_first', '/p/%2fprivate/assets', '/p/proj_first/assets/asset_%2fescape', '/p/proj_first/assets/%']) expect(mediaRoute(path)).toBeNull();
    expect(mediaContentUrl(scope, 'asset_first', true)).toBe('/api/v1/projects/proj_first/assets/asset_first/content?download=true');
  });
  it('retries a lost final response with the same asset ID, storage choice, hash and request key without sending a second file', async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(response({ ids: ['asset_first'] })).mockResolvedValueOnce(response({ upload_id: 'upload_first', asset_id: 'asset_first', state: 'started', size_bytes: 4, sha256: null, storage_mode: 'plain_git', max_bytes: 8 * 1024 * 1024 })).mockResolvedValueOnce(response({ upload_id: 'upload_first', asset_id: 'asset_first', state: 'uploaded', size_bytes: 4, sha256: digest, storage_mode: 'plain_git', max_bytes: 8 * 1024 * 1024 })).mockRejectedValueOnce(new TypeError('response lost')).mockResolvedValueOnce(response({ asset_id: 'asset_first', saved: true }));
    stubProjectFetch(fetcher);
    const file = new File(['keep'], 'original.png', { type: 'image/png' });
    const attempt = newUploadAttempt(file, { title: '숲 입구', module: 'combat', description: '', tags: [], storage_mode: 'plain_git', replace_target: null, insert_target: null, inherit_asset_id: null, inherit_asset_digest: null });
    await expect(uploadMedia(scope, attempt, () => {})).rejects.toThrow();
    await expect(uploadMedia(scope, attempt, () => {})).resolves.toMatchObject({ saved: true, asset_id: 'asset_first' });
    expect(fetcher.mock.calls).toHaveLength(5); expect(fetcher.mock.calls[3]).toEqual(fetcher.mock.calls[4]);
    expect(fetcher.mock.calls[2][1].body).toBe(file); expect(fetcher.mock.calls[2][1].headers['Content-Type']).toBe('application/octet-stream');
    expect(JSON.parse(fetcher.mock.calls[1][1].body)).toMatchObject({ asset_id: 'asset_first', description: '', storage_mode: 'plain_git' });
    expect(JSON.parse(fetcher.mock.calls[4][1].body)).toEqual({ request_id: attempt.requestId, expected_sha256: digest });
  });
});

describe('media rendering and input preservation', () => {
  it('renders unsafe or unsupported media as inert text and uses native controls only for an allowed display', async () => {
    const unsafe = { ...view, display: 'download' as const, asset: { ...view.asset, original_filename: '<script>window.unsafe = true</script>.svg' } };
    await act(async () => root.render(createElement(MediaPreview, { route: scope, view: unsafe })));
    expect(container.querySelector('script, iframe, object, img, video, audio')).toBeNull(); expect(container.textContent).toContain('<script>');
    await act(async () => root.render(createElement(MediaPreview, { route: scope, view: { ...view, display: 'video' } })));
    expect(container.querySelector('video')?.controls).toBe(true); expect(container.querySelector('video')?.getAttribute('src')).toBe(mediaContentUrl(scope, view.asset.id));
    await act(async () => root.render(createElement(MediaPreview, { route: scope, view: { ...view, file_status: 'corrupt' } })));
    expect(container.querySelector('video, img')).toBeNull(); expect(container.textContent).toContain('무결성');
  });
  it('retains a description buffer when fresh props and a stale save arrive, including tag and capture identity', async () => {
    const fetcher = vi.fn().mockResolvedValue(response({ detail: { message: '최신 원문을 확인해 주세요.' } }, 412)); stubProjectFetch(fetcher);
    const saved = vi.fn(); const report = vi.fn();
    const props = { route: scope, view, onSaved: saved, onCancel: vi.fn(), onStateChange: report };
    await act(async () => root.render(createElement(MediaDescriptionEditor, props))); await input('사용자가 편집한 설명  두 칸');
    await act(async () => root.render(createElement(MediaDescriptionEditor, { ...props, view: { ...view, digest: 'b'.repeat(64), asset: { ...view.asset, description: '다른 사용자의 최신 설명' } }, onStateChange: (dirty, busy) => report(dirty, busy) })));
    await submit();
    expect(container.querySelector('textarea')!.value).toBe('사용자가 편집한 설명  두 칸'); expect(container.textContent).toContain('입력 유지됨'); expect(saved).not.toHaveBeenCalled();
    expect(JSON.parse(fetcher.mock.calls[0][1].body)).toMatchObject({ expected_digest: digest, description: '사용자가 편집한 설명  두 칸', tags: ['강화'], source_capture_id: null });
  });
  it('locks an uncertain description and replays its exact request after response loss', async () => {
    const fetcher = vi.fn().mockRejectedValueOnce(new TypeError('response lost')).mockResolvedValueOnce(response({ saved: true })); stubProjectFetch(fetcher);
    const saved = vi.fn().mockResolvedValue(undefined);
    await act(async () => root.render(createElement(MediaDescriptionEditor, { route: scope, view, onSaved: saved, onCancel: vi.fn() }))); await input('남겨 둘 설명'); await submit();
    expect(container.querySelector('textarea')!.disabled).toBe(true); expect([...container.querySelectorAll('button')].find(button => button.textContent === '설명 편집 취소')!.disabled).toBe(true);
    await submit(); expect(fetcher.mock.calls[0]).toEqual(fetcher.mock.calls[1]); expect(saved).toHaveBeenCalledOnce();
  });
  it('requires explicit limited Git selection when LFS is unavailable and preserves a blank description', async () => {
    const fetcher = vi.fn().mockResolvedValue(response({ lfs_available: false, plain_git_max_bytes: 8 * 1024 * 1024, lfs_max_bytes: 128 * 1024 * 1024 })); stubProjectFetch(fetcher);
    await act(async () => root.render(createElement(MediaUploadForm, { route: scope, onSaved: vi.fn(), onCancel: vi.fn() })));
    const checkbox = container.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
    expect(checkbox.checked).toBe(false); expect(container.textContent).toContain('Git LFS가 설치되지 않았습니다.'); expect(container.querySelector('textarea')!.value).toBe('');
    const fileInput = container.querySelector<HTMLInputElement>('input[type="file"]')!;
    await act(async () => { Object.defineProperty(fileInput, 'files', { value: [new File(['keep'], 'fixture.bin')], configurable: true }); fileInput.dispatchEvent(new Event('change', { bubbles: true })); });
    expect([...container.querySelectorAll('button')].find(button => button.textContent === '미디어 저장')!.disabled).toBe(true);
    await act(async () => checkbox.click()); expect([...container.querySelectorAll('button')].find(button => button.textContent === '미디어 저장')!.disabled).toBe(false);
  });
  it('retries a failed storage capability read without discarding the selected file or description', async () => {
    const fetcher = vi.fn().mockRejectedValueOnce(new TypeError('connection lost')).mockResolvedValueOnce(response({ lfs_available: false, plain_git_max_bytes: 8 * 1024 * 1024, lfs_max_bytes: 128 * 1024 * 1024 })); stubProjectFetch(fetcher);
    await act(async () => root.render(createElement(MediaUploadForm, { route: scope, onSaved: vi.fn(), onCancel: vi.fn() })));
    const fileInput = container.querySelector<HTMLInputElement>('input[type="file"]')!;
    await act(async () => { Object.defineProperty(fileInput, 'files', { value: [new File(['keep'], 'keep.bin')], configurable: true }); fileInput.dispatchEvent(new Event('change', { bubbles: true })); }); await input('조회가 실패해도 남는 설명');
    await act(async () => [...container.querySelectorAll('button')].find(button => button.textContent === '저장 방식 다시 확인')!.click());
    expect(container.textContent).toContain('keep.bin'); expect(container.querySelector('textarea')!.value).toBe('조회가 실패해도 남는 설명'); expect(container.querySelector('input[type="checkbox"]')).not.toBeNull(); expect(fetcher).toHaveBeenCalledTimes(2);
  });
  it('does not submit a description while Korean composition is active', async () => {
    const fetcher = vi.fn(); stubProjectFetch(fetcher);
    await act(async () => root.render(createElement(MediaDescriptionEditor, { route: scope, view, onSaved: vi.fn(), onCancel: vi.fn() }))); await input('조합 중 설명');
    await act(async () => container.querySelector('textarea')!.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }))); await submit(); expect(fetcher).not.toHaveBeenCalled();
  });
  it('cancels a replacement by refreshing the asset without reporting a successful save', async () => {
    const fetcher = vi.fn().mockImplementation(async (url: string) => response(url.includes('/capabilities') ? { lfs_available: false, plain_git_max_bytes: 8 * 1024 * 1024, lfs_max_bytes: 128 * 1024 * 1024 } : view)); stubProjectFetch(fetcher);
    const saved = vi.fn(); const report = vi.fn();
    const block = { id: 'blk_first', kind: 'gd-media', start: 0, end: 40, body: '사용 맥락', attrs: { asset: view.asset.id }, digest, editable: true };
    await act(async () => root.render(createElement(MediaAssetCard, { route: scope, assetId: view.asset.id, documentId: 'doc_first', block, writable: true, onSaved: saved, onStateChange: report })));
    await act(async () => [...container.querySelectorAll('button')].find(button => button.textContent === '이 미디어 교체')!.click());
    await act(async () => [...container.querySelectorAll('button')].find(button => button.textContent === '작성 취소')!.click());
    expect(saved).not.toHaveBeenCalled(); expect(container.querySelector('input[type="file"]')).toBeNull(); expect(report).toHaveBeenLastCalledWith(false, false);
    expect(fetcher.mock.calls.every(([, options]) => options.method === 'GET')).toBe(true);
  });
});

import { afterEach, describe, expect, it, vi } from 'vitest';
import { clearDraft, newDraft, projectRequest, readDraft, saveDraft, suggestedFolder } from './project';
import { stubProjectFetch } from './testFetch';

afterEach(() => { clearDraft(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });
describe('project setup drafts', () => {
  it('retains only setup inputs and the idempotency key across navigation', () => {
    const draft = { ...newDraft(), name: '한글 기획', description: '원문\n그대로' };
    expect(saveDraft(draft)).toBe(true);
    expect(readDraft()).toEqual(draft);
    clearDraft();
    expect(readDraft().name).toBe('');
  });
  it('rejects malformed or injected draft state', () => {
    sessionStorage.setItem('gdp.project-draft.v1', '{');
    expect(readDraft()).toMatchObject({ name: '', description: '', parent: '', folder: '' });
    sessionStorage.setItem('gdp.project-draft.v1', JSON.stringify({ ...newDraft(), name: '이름', extra: 'anything' }));
    expect(readDraft()).not.toHaveProperty('extra');
  });
  it('suggests a single folder component without changing the project title', () => {
    expect(suggestedFolder('별의 항해')).toBe('별의-항해');
    expect(suggestedFolder('../기획/시트')).toBe('-기획-시트');
  });
});

describe('media request transport', () => {
  it('sends the original file as a PUT body and keeps its request key', async () => {
    const file = new File(['원본 파일'], '한글.dat', { type: 'application/octet-stream' });
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ state: 'uploaded' }), { status: 200 }));
    stubProjectFetch(fetcher);
    expect(await projectRequest('/projects/proj_test/assets/uploads/upload_test/content', { method: 'PUT', rawBody: file, key: 'same-upload-request' })).toEqual({ state: 'uploaded' });
    expect(fetcher).toHaveBeenCalledWith('/api/v1/projects/proj_test/assets/uploads/upload_test/content', expect.objectContaining({ method: 'PUT', body: file, credentials: 'same-origin', headers: expect.objectContaining({ 'Idempotency-Key': 'same-upload-request', 'Content-Type': 'application/octet-stream' }) }));
  });
  it('accepts a successful empty cancellation response and preserves rejection details', async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(new Response(null, { status: 204 })).mockResolvedValueOnce(new Response(JSON.stringify({ detail: { message: '업로드 요청 식별자가 다릅니다.' } }), { status: 409 }));
    stubProjectFetch(fetcher);
    await expect(projectRequest('/uploads/upload_test', { method: 'DELETE', key: 'request' })).resolves.toBeUndefined();
    await expect(projectRequest('/uploads/upload_test', { method: 'DELETE', key: 'other' })).rejects.toMatchObject({ status: 409, message: '업로드 요청 식별자가 다릅니다.' });
  });
  it('rejects mixed JSON and file inputs before sending a request', async () => {
    const fetcher = vi.fn(); stubProjectFetch(fetcher);
    await expect(projectRequest('/uploads', { body: {}, rawBody: new Blob(['data']) })).rejects.toThrow('파일과 JSON');
    expect(fetcher).not.toHaveBeenCalled();
  });
});

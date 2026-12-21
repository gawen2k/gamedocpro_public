import { webcrypto } from 'node:crypto';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import GitWorkspace from './GitWorkspace';
import { ApiError } from './apiError';
import { commitMessageProblem, gitRoute, refreshSelection, requiredPaths, type GitChangedFile, type GitFileDiff, type GitWorkingChanges } from './gitChanges';

import { toggleUnitSelection } from './changedTree';

const head = 'a'.repeat(40);
const file = (path: string, patch: Partial<GitChangedFile> = {}): GitChangedFile => ({ path, change: 'modified', size_bytes: 10, operation_ids: ['op_a'], linked_paths: [], saved: true, resource: null, same_as_head: false, renamed_from: null, restorable: null, first_saved_at: null, last_saved_at: null, saved_at_unknown: false, contributors: [], contributors_unknown: false, ...patch });
const files = [
  file('docs/combat/doc_a.md', { resource: { id: 'doc_a', kind: 'doc', title: '전투 규칙' } }),
  file('sheets/sheet_m/rows/01.jsonl', { change: 'added', linked_paths: ['sheets/sheet_m/rows/02.jsonl'], resource: { id: 'sheet_m', kind: 'sheet', title: '몬스터' } }),
  file('sheets/sheet_m/rows/02.jsonl', { change: 'added', linked_paths: ['sheets/sheet_m/rows/01.jsonl'], resource: { id: 'sheet_m', kind: 'sheet', title: '몬스터' } }),
];
const status = { generation: 3, pending_count: 2, pending_file_count: 2, saved: true, committed: false, head, synced: false, recovery_required: false, reconciliation_required: false, external_changes: [], initial_dirty_paths: [] };
const changes = (items: GitChangedFile[] = files): GitWorkingChanges => ({ generation: 3, head, status: { ...status, committed: !items.length, pending_count: items.length ? 2 : 0 }, files: items });
const diff = (path: string): GitFileDiff => ({ path, change: 'modified', renamed_from: null, base_oid: head, target_oid: null, binary: false, old_size: 10, new_size: 12, too_large: false, truncated: false,
  hunks: [{ old_start: 4, old_count: 2, new_start: 4, new_count: 2, lines: [
    { kind: 'context', old_line: 4, new_line: 4, text: '보스 제외' },
    { kind: 'remove', old_line: 5, new_line: null, text: '체력 100' },
    { kind: 'add', old_line: null, new_line: 5, text: '체력 120' },
  ] }] });
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

let container: HTMLDivElement; let root: Root;
beforeEach(() => { vi.stubGlobal('crypto', webcrypto); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.appendChild(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
const settle = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 20)); });
const button = (name: string) => [...container.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent?.startsWith(name));
const checkbox = (title: string) => container.querySelector<HTMLInputElement>(`input[aria-label="${title} 커밋에 포함"]`)!;

function fetcher(custom?: (url: string, init: RequestInit) => Response | undefined) {
  let current = changes();
  const mock = vi.fn(async (url: string, init: RequestInit = {}) => {
    const override = custom?.(url, init); if (override) return override;
    if (url.includes('local-session')) return response({ token: 'git-session' });
    if (url.includes('/git/changes/diff')) return response(diff(new URL(url, 'http://x').searchParams.get('path')!));
    if (url.includes('/git/changes')) return response(current);
    if (/\/git\/commit(?:\?|$)/.test(url)) { const body = JSON.parse(String(init.body)); current = changes(current.files.filter(item => !body.paths.includes(item.path))); return response({ commit_oid: 'b'.repeat(40), paths: body.paths, operations: [], status }); }
    if (url.includes('/git/log')) return response({ head, commits: [{ oid: head, short_oid: 'aaaaaaa', parent_oids: [], subject: '첫 커밋', body: '본문 설명', author_name: 'GameDocPro', contributors: ['민지', '지훈'], contributors_unknown: true, committed_at: '2026-11-27T01:00:00Z', changed_files: 1 }], next_cursor: null });
    if (/\/git\/commits\/a{40}\/diff/.test(url)) return response({ ...diff('docs/combat/doc_a.md'), target_oid: head });
    if (/\/git\/commits\/a{40}/.test(url)) return response({ commit: { oid: head, short_oid: 'aaaaaaa', parent_oids: [], subject: '첫 커밋', body: '', author_name: 'ParkD', contributors: ['민지', '지훈'], contributors_unknown: true, committed_at: '2026-11-27T01:00:00Z', changed_files: 1 }, parent_oid: null, files: [{ path: 'docs/combat/doc_a.md', change: 'added' }], truncated: false });
    if (/\/projects\/proj_a(?:\?|$)/.test(url)) return response({ id: 'proj_a', name: '시험 프로젝트' });
    return response({});
  });
  vi.stubGlobal('fetch', mock); return mock;
}
async function render(view: 'changes' | 'history' = 'changes', navigate = vi.fn()) {
  await act(async () => root.render(createElement(GitWorkspace, { route: { projectId: 'proj_a', view }, navigate })));
  await settle();
}
const commits = (mock: ReturnType<typeof fetcher>) => mock.mock.calls.filter(([url]) => /\/git\/commit(?:\?|$)/.test(String(url)));

describe('git changes helpers', () => {
  it('parses the changes and history routes only for valid project scopes', () => {
    expect(gitRoute('/p/proj_a/changes')).toEqual({ projectId: 'proj_a', view: 'changes' });
    expect(gitRoute('/p/proj_a/history')).toEqual({ projectId: 'proj_a', view: 'history' });
    expect(gitRoute('/p/bad id/changes')).toBeNull();
  });
  it('keeps linked files together and starts new files checked after a refresh', () => {
    const none = toggleUnitSelection(files, new Set(files.map(item => item.path)), [files[2].path]);
    expect([...none]).toEqual(['docs/combat/doc_a.md']);
    expect([...toggleUnitSelection(files, none, [files[1].path])].sort()).toEqual(files.map(item => item.path).sort());
    const refreshed = refreshSelection(files.slice(0, 1), [...files, file('docs/new.md')], new Set());
    expect([...refreshed].sort()).toEqual(['docs/new.md', 'sheets/sheet_m/rows/01.jsonl', 'sheets/sheet_m/rows/02.jsonl']);
  });
  it('rejects empty, oversized and receipt-like messages and reads linked paths from a 409', () => {
    expect(commitMessageProblem('  ')).toContain('입력');
    expect(commitMessageProblem('x'.repeat(2001))).toContain('2000');
    expect(commitMessageProblem('수정\nParkD-Generation: 3')).toContain('Operation-ID');
    expect(commitMessageProblem('전투 규칙 수정')).toBeNull();
    const error = new ApiError('함께', 409); error.code = 'linked_files_required'; error.details = { paths: ['docs/b.md', 3] };
    expect(requiredPaths(error)).toEqual(['docs/b.md']); expect(requiredPaths(new ApiError('x', 409))).toEqual([]);
  });
});

describe('git workspace', () => {
  it('lists changed files checked with resource titles, shows the line diff and commits the chosen files', async () => {
    const mock = fetcher(); await render();
    expect(container.querySelector('main')?.textContent).not.toContain('커밋 전 변경');
    expect(container.textContent).not.toContain('이미 원본 파일에 들어 있습니다'); expect(container.textContent).not.toContain('아직 저장하지 않은 입력은 포함되지 않습니다');
    expect(container.querySelector('aside')?.textContent).toContain('전투 규칙');
    expect(container.querySelectorAll('input.sidebar-change-check')).toHaveLength(2);
    expect(checkbox('전투 규칙').checked).toBe(true);
    expect(checkbox('몬스터').checked).toBe(true);
    expect(container.querySelector('.git-diff-line.is-remove del')?.textContent).toBe('체력 100');
    expect(container.querySelector('.git-diff-line.is-add ins')?.textContent).toBe('체력 120');
    expect(container.querySelector('.git-diff-gap')?.textContent).toContain('생략');
    expect(button('커밋 (2개)')!.disabled).toBe(true);
    await act(async () => checkbox('몬스터').click());
    expect(checkbox('몬스터').checked).toBe(false);
    const textarea = container.querySelector<HTMLTextAreaElement>('aside textarea')!;
    await act(async () => { const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!; setter.call(textarea, '전투 규칙 수정'); textarea.dispatchEvent(new Event('input', { bubbles: true })); });
    await act(async () => button('커밋 (1개)')!.click()); await settle();
    const [[url, sent]] = commits(mock); const init = sent!;
    expect(String(url)).toContain('/projects/proj_a/git/commit');
    expect(JSON.parse(String(init.body))).toEqual({ paths: ['docs/combat/doc_a.md'], message: '전투 규칙 수정', expected_generation: 3 });
    expect(new Headers(init.headers).get('Idempotency-Key')).toMatch(/^[A-Za-z0-9-]{16,}$/);
    expect(container.textContent).toContain('커밋했습니다 · bbbbbbb');
    expect(container.querySelector('input[aria-label="전투 규칙 커밋에 포함"]')).toBeNull();
    expect(checkbox('몬스터').checked).toBe(false);
  });
  it('adds the linked files the server requires and keeps the message', async () => {
    let first = true;
    fetcher(url => { if (/\/git\/commit(?:\?|$)/.test(url) && first) { first = false; return response({ detail: { code: 'linked_files_required', message: '함께 저장된 파일을 같이 커밋해야 합니다.', details: { paths: ['sheets/sheet_m/rows/02.jsonl'] } } }, 409); } return undefined; });
    await render();
    await act(async () => checkbox('몬스터').click());
    const textarea = container.querySelector<HTMLTextAreaElement>('aside textarea')!;
    await act(async () => { const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!; setter.call(textarea, '몬스터 행'); textarea.dispatchEvent(new Event('input', { bubbles: true })); });
    await act(async () => button('커밋 (')!.click()); await settle();
    expect(container.textContent).toContain('함께 바뀐 파일 1개를 같이 골랐습니다');
    expect(checkbox('몬스터').checked).toBe(true); expect(textarea.value).toBe('몬스터 행');
  });
  it('shows a renamed document as one change and commits both of its paths', async () => {
    const resource = { id: 'doc_a', kind: 'doc' as const, title: '전투 규칙' };
    const before = 'docs/combat/doc_a.md'; const after = 'docs/combat/전투 규칙--a.md';
    const renamed = [file(before, { change: 'deleted', size_bytes: null, linked_paths: [after], resource }),
      file(after, { change: 'added', linked_paths: [before], renamed_from: before, resource })];
    const mock = fetcher(url => {
      if (url.includes('/git/changes/diff')) return response({ ...diff(after), change: 'added', renamed_from: before, hunks: [] });
      if (url.includes('/git/changes')) return response(changes(renamed));
      return undefined;
    });
    await render();
    const item = [...container.querySelectorAll<HTMLButtonElement>('aside .sidebar-change-item')];
    expect(item.map(entry => entry.textContent)).toEqual(['전투 규칙이름 변경']);
    await act(async () => item[0].click()); await settle();
    expect(container.querySelectorAll('.git-diff-title')).toHaveLength(1);
    expect(container.querySelector('.git-diff-title')!.textContent).toBe(`이름 변경${before} → ${after}`);
    expect(container.textContent).toContain('파일 이름이나 위치만 바뀌었습니다');
    const textarea = container.querySelector<HTMLTextAreaElement>('aside textarea')!;
    await act(async () => { const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!; setter.call(textarea, '파일명 정리'); textarea.dispatchEvent(new Event('input', { bubbles: true })); });
    await act(async () => button('커밋 (')!.click()); await settle();
    expect([...JSON.parse(String(commits(mock)[0][1]!.body)).paths].sort()).toEqual([before, after].sort());
  });
  it('restores a document deleted before a commit with what it needs, then clears it without a new commit', async () => {
    // ADR 0120 되살리기: the deleted row keeps its ID and HEAD title; the dialog checks first.
    const deletedDoc = file('docs/story/doc_old.md', { change: 'deleted', size_bytes: null, operation_ids: ['op_d'], linked_paths: ['assets/meta/asset_map.json'], restorable: { kind: 'document', id: 'doc_old', title: '옛 기획' } });
    const deletedMeta = file('assets/meta/asset_map.json', { change: 'deleted', size_bytes: null, operation_ids: ['op_d'], linked_paths: ['docs/story/doc_old.md'], restorable: { kind: 'media', id: 'asset_map', title: '숲 지도' } });
    const restoredFiles = [
      file('docs/story/doc_old.md', { operation_ids: ['op_d', 'op_r'], same_as_head: true, resource: { id: 'doc_old', kind: 'doc', title: '옛 기획' } }),
      file('assets/meta/asset_map.json', { operation_ids: ['op_d', 'op_r'], same_as_head: true, resource: { id: 'asset_map', kind: 'asset', title: '숲 지도' } }),
    ];
    let current = changes([deletedDoc, deletedMeta]);
    const restorations: Record<string, unknown>[] = [];
    fetcher((url, init) => {
      if (url.includes('/git/changes') && !url.includes('/diff')) return response(current);
      if (/\/git\/commit(?:\?|$)/.test(url)) { current = changes([]); return response({ commit_oid: head, paths: JSON.parse(String(init.body)).paths, operations: [], status }); }
      if (!url.includes('/restorations')) return undefined;
      const body = JSON.parse(String(init.body)) as { items: unknown[]; dry_run?: boolean }; restorations.push(body);
      if (body.dry_run && body.items.length === 1) return response({ detail: { code: 'restore_requires', message: '함께 지운 자료를 참조합니다.', details: { ids: ['asset_map'], items: [{ kind: 'media', id: 'asset_map' }], total: 1 } } }, 409);
      if (!body.dry_run) current = changes(restoredFiles);
      return response({ saved: !body.dry_run, committed: false, operation_id: body.dry_run ? null : 'op_r', dry_run: !!body.dry_run, restored_document_ids: ['doc_old'], restored_asset_ids: ['asset_map'], restored_paths: [] });
    });
    await render();
    expect(container.querySelector('aside')?.textContent).toContain('옛 기획');
    await act(async () => { [...container.querySelectorAll<HTMLButtonElement>('aside button')].find(item => item.textContent?.includes('옛 기획'))?.click(); }); await settle();
    await act(async () => button('되살리기')!.click()); await settle();
    expect(restorations.map(item => item.items)).toEqual([[{ kind: 'document', id: 'doc_old' }], [{ kind: 'document', id: 'doc_old' }, { kind: 'media', id: 'asset_map' }]]);
    expect(document.body.textContent).toContain('함께 지운 자료를 참조해 같이 되살립니다');
    const confirm = [...document.body.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === '2개 되살리기')!;
    await act(async () => confirm.click()); await settle();
    expect(restorations.at(-1)).toMatchObject({ items: [{ kind: 'document', id: 'doc_old' }, { kind: 'media', id: 'asset_map' }] });
    expect(restorations.at(-1)).not.toHaveProperty('dry_run');
    expect(container.textContent).toContain('2개 자료를 마지막 커밋 내용으로 되살렸습니다');
    expect(container.textContent).toContain('HEAD와 같음');
    const textarea = container.querySelector<HTMLTextAreaElement>('aside textarea')!;
    await act(async () => { const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!; setter.call(textarea, '되살린 문서 정리'); textarea.dispatchEvent(new Event('input', { bubbles: true })); });
    await act(async () => button('커밋 (')!.click()); await settle();
    expect(container.textContent).toContain('새 커밋 없이 목록에서 정리했습니다');
  });
  it('shows an empty state when everything is committed', async () => {
    fetcher(url => url.includes('/git/changes') && !url.includes('/diff') ? response(changes([])) : undefined); await render();
    expect(container.textContent).toContain('커밋 전 변경이 없습니다');
    expect(button('커밋 (')).toBeUndefined();
  });
  it('lists commits newest first and opens a commit with its files and diff', async () => {
    fetcher(); await render('history');
    expect(container.querySelector('main')?.textContent).not.toContain('Git 이력');
    const toggle = button('첫 커밋')!;
    expect(toggle.closest('aside')).not.toBeNull(); expect(toggle.textContent).toContain('수정자 민지, 지훈, 확인 불가'); expect(toggle.textContent).toContain('파일 1개');
    expect(toggle.querySelector('time')?.getAttribute('dateTime')).toBe('2026-11-27T01:00:00Z');
    expect(toggle.getAttribute('aria-current')).toBe('true'); expect(container.querySelector('main')?.textContent).not.toMatch(/본문 설명|첫 커밋|수정자/);
    expect(container.querySelector('[aria-label="이 커밋에서 바뀐 파일"]')?.textContent).toContain('docs/combat/doc_a.md');
    expect(container.querySelector('.git-diff-line.is-add')?.textContent).toContain('체력 120');
  });
});

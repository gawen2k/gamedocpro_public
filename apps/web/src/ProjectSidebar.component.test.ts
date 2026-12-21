import { webcrypto } from 'node:crypto';
import { act, createElement, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { InlineGitView } from './GitWorkspace';
import ProjectSidebar, { useSidebarTab } from './ProjectSidebar';
import type { GitChangedFile, GitFileDiff, GitWorkingChanges } from './gitChanges';
import { sample } from './projectTree.testFixtures';
import { DEFAULT_SIDEBAR_WIDTH, SIDEBAR_WIDTH_STORAGE_KEY } from './sidebarWidth';

const head = 'a'.repeat(40);
const scope = { projectId: 'proj_a' };
const status = { generation: 3, pending_count: 1, pending_file_count: 1, saved: true, committed: false, head, synced: false, recovery_required: false, reconciliation_required: false, external_changes: [], initial_dirty_paths: [] };
const changedFiles: GitChangedFile[] = [
  { path: 'docs/combat/doc_combat.md', change: 'modified', size_bytes: 120, operation_ids: ['op_1'], linked_paths: [], saved: true, resource: { id: 'doc_combat', kind: 'doc', title: '전투 시스템 개요' }, same_as_head: false, renamed_from: null, restorable: null, first_saved_at: null, last_saved_at: null, saved_at_unknown: false, contributors: [], contributors_unknown: false },
];
const workingChanges = (files: GitChangedFile[] = changedFiles): GitWorkingChanges => ({
  generation: 3,
  head,
  status: { ...status, committed: !files.length, pending_count: files.length },
  files,
});
const sampleDiff = (path: string): GitFileDiff => ({
  path,
  change: 'modified',
  renamed_from: null,
  base_oid: head,
  target_oid: null,
  binary: false,
  old_size: 10,
  new_size: 14,
  too_large: false,
  truncated: false,
  hunks: [{ old_start: 1, old_count: 1, new_start: 1, new_count: 1, lines: [
    { kind: 'remove', old_line: 1, new_line: null, text: '체력 100' },
    { kind: 'add', old_line: null, new_line: 1, text: '체력 150' },
  ] }],
});
const response = (body: unknown, code = 200) => new Response(JSON.stringify(body), { status: code, headers: { 'Content-Type': 'application/json' } });

let container: HTMLDivElement;
let root: Root;
beforeEach(() => {
  vi.stubGlobal('crypto', webcrypto);
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1440 });
  localStorage.clear();
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
  localStorage.clear();
});
const settle = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 25)); });

function stubFetch() {
  let current = workingChanges();
  const mock = vi.fn(async (url: string, init: RequestInit = {}) => {
    if (url.includes('local-session')) return response({ token: 'sidebar-session' });
    if (url.includes('/structure')) return response(sample);
    if (url.includes('/git/changes/diff')) return response(sampleDiff(new URL(url, 'http://x').searchParams.get('path')!));
    if (url.includes('/git/changes')) return response(current);
    if (/\/git\/commit(?:\?|$)/.test(url)) {
      const body = JSON.parse(String(init.body)) as { paths: string[] };
      current = workingChanges(current.files.filter(item => !body.paths.includes(item.path)));
      return response({ commit_oid: 'b'.repeat(40), paths: body.paths, operations: [], status: { ...status, committed: !current.files.length, pending_count: current.files.length } });
    }
    if (url.includes('/git/log')) {
      return response({
        head,
        commits: [{ oid: head, short_oid: 'aaaaaaa', parent_oids: [], subject: '첫 커밋', body: '설명 본문', author_name: 'GameDocPro', contributors: ['민지'], contributors_unknown: false, committed_at: '2026-11-27T01:00:00Z', changed_files: 1 }],
        next_cursor: null,
      });
    }
    if (/\/git\/commits\/a{40}\/diff/.test(url)) return response({ ...sampleDiff('docs/combat/doc_combat.md'), target_oid: head });
    if (/\/git\/commits\/a{40}/.test(url)) {
      return response({
        commit: { oid: head, short_oid: 'aaaaaaa', parent_oids: [], subject: '첫 커밋', body: '설명 본문', author_name: 'GameDocPro', contributors: ['민지'], contributors_unknown: false, committed_at: '2026-11-27T01:00:00Z', changed_files: 1 },
        parent_oid: null,
        files: [{ path: 'docs/combat/doc_combat.md', change: 'modified' }],
        truncated: false,
      });
    }
    return response({});
  });
  vi.stubGlobal('fetch', mock);
  return mock;
}

function Harness({ onCommitted }: { onCommitted?: () => void }) {
  const [expanded, setExpanded] = useState(true);
  const sidebar = useSidebarTab(scope, status, onCommitted);
  return createElement('div', { className: `doc-workspace doc-v2${expanded ? '' : ' doc-sidebar-closed'}` },
    createElement('div', { className: 'doc-layout', style: sidebar.resize.layoutStyle },
      createElement(ProjectSidebar, {
        label: '문서',
        pendingCount: status.pending_count,
        expanded,
        drawerOpen: false,
        onToggle: () => setExpanded(value => !value),
        onCloseDrawer: () => {},
        tab: sidebar.tab,
        onTabChange: sidebar.setTab,
        gitState: sidebar.gitState,
        resize: sidebar.resize,
        children: createElement('div', { className: 'tree-placeholder' }, '프로젝트 트리'),
      }),
      sidebar.gitShown
        ? createElement('main', { className: 'doc-main doc-main-git', 'aria-label': sidebar.tab === 'history' ? '커밋 이력' : '변경 사항' },
          createElement(InlineGitView, { scope, tab: sidebar.tab === 'history' ? 'history' : 'changes', gitState: sidebar.gitState }))
        : createElement('main', { className: 'doc-main' }, '문서 본문'),
    ),
  );
}

describe('ProjectSidebar redesign', () => {
  it('renders 3 icon-only tabs, omits removed guidance texts and right-side Git tabs, shows only changed tree items, and commits from the left sidebar', async () => {
    const onCommitted = vi.fn();
    const requests = stubFetch();
    await act(async () => root.render(createElement(Harness, { onCommitted })));
    await settle();

    const tabButtons = [...container.querySelectorAll<HTMLButtonElement>('[role="tab"]')];
    expect(tabButtons.map(item => item.getAttribute('aria-label'))).toEqual(['프로젝트', '변경 사항', '커밋 이력']);
    // Icon-only tabs have no visible text label.
    expect(tabButtons.every(item => item.textContent === '')).toBe(true);

    // Switch to 변경 사항 tab.
    await act(async () => tabButtons[1].click());
    await settle();

    // Removed guidance strings and right-side Git tabs must not appear.
    expect(container.textContent).not.toContain('오른쪽 화면에서 변경 내용을 확인하고 골라서 커밋합니다.');
    expect(container.textContent).not.toContain('저장한 내용은 이미 원본 파일에 들어 있습니다.');
    expect(container.querySelector('.git-inline-tabs')).toBeNull();

    // Left sidebar shows only the folder & document with changes (boss and growth folders omitted).
    const sidebar = container.querySelector('aside.doc-sidebar')!;
    const refreshes = () => [...sidebar.querySelectorAll<HTMLButtonElement>('button[aria-label$="새로 고침"]')];
    const refreshTab = async (label: string, endpoint: string) => {
      const [refresh] = refreshes();
      expect(refreshes()).toHaveLength(1);
      expect(refresh.getAttribute('aria-label')).toBe(label);
      expect(refresh.closest('.doc-sidebar-heading')).not.toBeNull();
      const count = () => requests.mock.calls.filter(([url]) => url.includes(endpoint)).length;
      const before = count();
      await act(async () => refresh.click());
      await settle();
      expect(count()).toBe(before + 1);
    };
    await refreshTab('변경 사항 새로 고침', '/git/changes');
    const folders = [...sidebar.querySelectorAll('.project-tree-group .project-tree-label')].map(el => el.textContent);
    expect(folders).toEqual(['combat']);
    const items = [...sidebar.querySelectorAll('.sidebar-change-item .project-tree-label')].map(el => el.textContent);
    expect(items).toEqual(['전투 시스템 개요']);

    // Right main area shows the selected document's diff without a duplicate list or commit form.
    const main = container.querySelector('main.doc-main-git')!;
    expect(main.querySelector('textarea')).toBeNull();
    expect(main.querySelector('.git-diff-line.is-add ins')?.textContent).toBe('체력 150');

    // Commit message & submit live inside the left sidebar.
    const textarea = sidebar.querySelector<HTMLTextAreaElement>('textarea')!;
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!;
      setter.call(textarea, '체력 상향');
      textarea.dispatchEvent(new Event('input', { bubbles: true }));
    });
    const commitBtn = [...sidebar.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === '커밋 (1개)')!;
    expect(commitBtn.disabled).toBe(false);
    await act(async () => commitBtn.click());
    await settle();

    expect(onCommitted).toHaveBeenCalledTimes(1);
    expect(main.textContent).toContain('커밋했습니다 · bbbbbbb');
    expect(main.textContent).toContain('커밋 전 변경이 없습니다');

    // Switch to 커밋 이력 icon tab: commits list on the left, selected commit diff on the right.
    await act(async () => tabButtons[2].click());
    await settle();
    await refreshTab('커밋 이력 새로 고침', '/git/log?');
    expect(sidebar.querySelector('.sidebar-history-list')?.textContent).toContain('첫 커밋');
    expect(container.querySelector('main.doc-main-git')?.textContent).not.toContain('설명 본문');
    expect(container.querySelector('main.doc-main-git .git-diff-line.is-add ins')?.textContent).toBe('체력 150');
  });

  it('resizes via the vertical border, caches width, resets to default when exceeding viewport, and hides handle when collapsed', async () => {
    stubFetch();
    await act(async () => root.render(createElement(Harness)));
    await settle();

    const layout = container.querySelector<HTMLDivElement>('.doc-layout')!;
    const resizer = container.querySelector<HTMLDivElement>('[role="separator"]')!;
    expect(layout.style.getPropertyValue('--sidebar-width')).toBe(`${DEFAULT_SIDEBAR_WIDTH}px`);

    // Drag the vertical border to 380px.
    await act(async () => {
      resizer.dispatchEvent(new MouseEvent('pointerdown', { bubbles: true, button: 0, clientX: 252 }));
      window.dispatchEvent(new MouseEvent('pointermove', { bubbles: true, clientX: 380 }));
      window.dispatchEvent(new MouseEvent('pointerup', { bubbles: true, clientX: 380 }));
    });
    expect(layout.style.getPropertyValue('--sidebar-width')).toBe('380px');
    expect(localStorage.getItem(SIDEBAR_WIDTH_STORAGE_KEY)).toBe('380');

    // Shrink the viewport so a wide cached width (e.g. 520px on 1440px → 800px viewport) exceeds bounds → resets to default.
    await act(async () => {
      resizer.dispatchEvent(new MouseEvent('pointerdown', { bubbles: true, button: 0, clientX: 380 }));
      window.dispatchEvent(new MouseEvent('pointermove', { bubbles: true, clientX: 520 }));
      window.dispatchEvent(new MouseEvent('pointerup', { bubbles: true, clientX: 520 }));
    });
    expect(layout.style.getPropertyValue('--sidebar-width')).toBe('520px');

    await act(async () => {
      Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 800 });
      window.dispatchEvent(new Event('resize'));
    });
    expect(layout.style.getPropertyValue('--sidebar-width')).toBe(`${DEFAULT_SIDEBAR_WIDTH}px`);
    expect(localStorage.getItem(SIDEBAR_WIDTH_STORAGE_KEY)).toBe(String(DEFAULT_SIDEBAR_WIDTH));

    // Collapsing the sidebar hides the resize handle.
    const toggle = container.querySelector<HTMLButtonElement>('.doc-sidebar-toggle')!;
    await act(async () => toggle.click());
    expect(container.querySelector('.doc-sidebar-closed')).not.toBeNull();
    expect(container.querySelector('[role="separator"]')).toBeNull();
  });
});

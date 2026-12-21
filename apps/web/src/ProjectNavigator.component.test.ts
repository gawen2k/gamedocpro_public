import { webcrypto } from 'node:crypto';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ProjectNavigator, { type ProjectNavigatorProps } from './ProjectNavigator';
import { sectionLinks } from './projectTree';
import { sample, structureOf } from './projectTree.testFixtures';
import { presetStorageKey } from './treeRules';
import { workspaceStatusChangedEvent } from './workspaceEvents';

const scope = { projectId: 'proj_tree' };
const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });
let container: HTMLDivElement; let root: Root;
beforeEach(() => { vi.stubGlobal('crypto', webcrypto); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.appendChild(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); localStorage.clear(); });
const settle = (ms = 20) => act(async () => { await new Promise(resolve => setTimeout(resolve, ms)); });

function fetcher(structure: () => Response | Promise<Response>) {
  const mock = vi.fn(async (url: string) => {
    if (url.includes('local-session')) return response({ token: 'tree-session' });
    if (url.includes('/structure')) return structure();
    return response({});
  });
  vi.stubGlobal('fetch', mock); return mock;
}
const structureCalls = (mock: ReturnType<typeof vi.fn>) => mock.mock.calls.filter(([url]) => String(url).includes('/structure'));
async function render(extra: Partial<ProjectNavigatorProps> = {}) {
  const props: ProjectNavigatorProps = { scope, currentId: 'sheet_monsters', onOpen: vi.fn(event => event.preventDefault()), links: sectionLinks(scope), ...extra };
  await act(async () => root.render(createElement(ProjectNavigator, props))); await settle();
  return props;
}
const tree = () => container.querySelector('nav[aria-label="프로젝트 탐색"]')!;
const links = () => [...tree().querySelectorAll<HTMLAnchorElement>('a')];
const linkTitles = () => links().map(link => link.querySelector('.project-tree-label')?.textContent);

describe('N1 rendering the confirmed tree', () => {
  it('offers the project-wide file name alignment only where documents can be written', async () => {
    const entry = () => [...container.querySelectorAll<HTMLButtonElement>('.project-tree-menu button')].find(item => item.textContent === '문서 파일명 맞추기');
    fetcher(() => response(sample)); await render();
    expect(entry()).toBeUndefined();
    const onAlignFileNames = vi.fn(); await render({ onAlignFileNames });
    await act(async () => entry()!.click());
    expect(onAlignFileNames).toHaveBeenCalledTimes(1);
  });
  it('reads the structure for the scope and shows folders, documents and nested data with fixed-ID links', async () => {
    const mock = fetcher(() => response(sample)); await render();
    expect(String(structureCalls(mock)[0][0])).toContain('/projects/proj_tree/structure');
    const folders = [...tree().querySelectorAll('button.project-tree-group')].map(button => button.querySelector('.project-tree-label')?.textContent);
    expect(folders).toEqual(['boss', 'combat', 'growth']);
    expect(links().find(link => link.textContent?.includes('몬스터 밸런스'))?.getAttribute('href')).toBe('/p/proj_tree/sheets/sheet_monsters');
    expect(linkTitles()).toContain('무기 계수 초안');
    // Document status badges (초안·검토 중 …) are not shown in the tree.
    expect(container.querySelector('.project-tree-status')).toBeNull();
  });
  it('opens the current resource at every place it appears and marks each one current', async () => {
    fetcher(() => response(sample)); await render({ currentId: 'asset_formula' });
    const current = links().filter(link => link.getAttribute('aria-current') === 'page');
    expect(current).toHaveLength(2); expect(current.every(link => link.textContent?.includes('피해 공식 도식.png'))).toBe(true);
  });
  it('collapses documents without the current resource and expands them on request, remembering the choice', async () => {
    fetcher(() => response(sample)); await render({ currentId: null });
    expect(linkTitles()).not.toContain('몬스터 밸런스');
    const caret = tree().querySelector<HTMLButtonElement>('button[aria-label="전투 시스템 개요 하위 자료 펼치기"]')!;
    await act(async () => caret.click());
    expect(linkTitles()).toContain('몬스터 밸런스');
    await render({ currentId: null, refreshKey: 'again' });
    expect(linkTitles()).toContain('몬스터 밸런스');
    const folder = [...tree().querySelectorAll<HTMLButtonElement>('button.project-tree-group')].find(button => button.textContent?.includes('growth'))!;
    await act(async () => folder.click());
    expect(folder.getAttribute('aria-expanded')).toBe('false'); expect(linkTitles()).not.toContain('성장 곡선 메모');
  });
});

describe('N2 navigation and secondary paths', () => {
  it('hands every link click to the workspace navigation guard', async () => {
    fetcher(() => response(sample)); const props = await render();
    const link = links().find(item => item.textContent?.includes('전투 시스템 개요'))!;
    await act(async () => link.click());
    expect(props.onOpen).toHaveBeenCalledWith(expect.anything(), '/p/proj_tree/docs/doc_combat');
    const menu = [...container.querySelectorAll<HTMLAnchorElement>('nav[aria-label="자료 공간"] a')];
    expect(menu.map(item => item.textContent)).toEqual(['기획 문서 시작 화면', '데이터 시트 작업 공간', '미디어 자료실', '변경 사항', '커밋 이력']);
    await act(async () => menu[2].click());
    expect(props.onOpen).toHaveBeenLastCalledWith(expect.anything(), '/p/proj_tree/assets');
  });
  it('reorders folders by drag (no arrow buttons) and by Alt+Arrow keys, as a display preference', async () => {
    fetcher(() => response(sample)); await render({ currentId: null });
    const folders = () => [...tree().querySelectorAll('button.project-tree-group')].map(button => button.querySelector('.project-tree-label')?.textContent);
    expect(tree().querySelector('button[aria-label$="폴더 위로"], button[aria-label$="폴더 아래로"]')).toBeNull();
    expect(tree().querySelector('.project-tree-folder')!.getAttribute('draggable')).toBe('true');
    const boss = [...tree().querySelectorAll<HTMLButtonElement>('button.project-tree-group')].find(button => button.textContent?.includes('boss'))!;
    await act(async () => { boss.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', altKey: true, bubbles: true, cancelable: true })); });
    expect(folders()).toEqual(['combat', 'boss', 'growth']);
    const moved = [...tree().querySelectorAll<HTMLButtonElement>('button.project-tree-group')].find(button => button.textContent?.includes('boss'))!;
    await act(async () => { moved.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', altKey: true, bubbles: true, cancelable: true })); });
    expect(folders()).toEqual(['boss', 'combat', 'growth']);
  });
  it('drags a document inside its folder to reorder (display only) and onto another module folder to move it', async () => {
    fetcher(() => response(sample));
    const onMoveDocument = vi.fn(async () => true);
    await render({ currentId: null, onMoveDocument });
    const drag = (type: string, target: Element, clientY = 0) => act(async () => {
      const event = new MouseEvent(type, { bubbles: true, cancelable: true, clientY });
      Object.defineProperty(event, 'dataTransfer', { value: { setData: vi.fn(), effectAllowed: '', dropEffect: '' } });
      target.dispatchEvent(event);
    });
    const row = (title: string) => [...tree().querySelectorAll('.project-tree-row')].find(item => item.querySelector('.project-tree-label')?.textContent === title)!;
    const combatItems = () => [...tree().querySelectorAll<HTMLButtonElement>('button.project-tree-group')].find(button => button.textContent?.includes('combat'))!
      .closest('li')!.querySelectorAll(':scope > ul > li > .project-tree-row .project-tree-label');
    expect([...combatItems()].map(item => item.textContent)).toEqual(['전투 시스템 개요', '무기 계수 초안']);
    expect(row('전투 시스템 개요').getAttribute('draggable')).toBe('true');
    expect(row('무기 계수 초안').getAttribute('draggable')).toBeNull();
    // Same folder: dropping on the lower half of the sheet row puts the document after it.
    await drag('dragstart', row('전투 시스템 개요')); await drag('dragover', row('무기 계수 초안'), 10); await drag('drop', row('무기 계수 초안'), 10);
    expect([...combatItems()].map(item => item.textContent)).toEqual(['무기 계수 초안', '전투 시스템 개요']);
    expect(onMoveDocument).not.toHaveBeenCalled();
    // Another module folder: the original module changes through the workspace callback.
    const growth = [...tree().querySelectorAll('.project-tree-folder')].find(item => item.textContent?.includes('growth'))!;
    await drag('dragstart', row('전투 시스템 개요')); await drag('dragover', growth); await drag('drop', growth);
    expect(onMoveDocument).toHaveBeenCalledTimes(1);
    expect(onMoveDocument.mock.calls[0]).toEqual([expect.objectContaining({ id: 'doc_combat' }), 'growth']);
  });
  it('filters the tree by title and keeps the matching ancestors', async () => {
    fetcher(() => response(sample)); await render({ currentId: null });
    const input = container.querySelector<HTMLInputElement>('input[aria-label="트리에서 찾기"]')!;
    await act(async () => { const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!; setter.call(input, '도식'); input.dispatchEvent(new Event('input', { bubbles: true })); });
    expect(linkTitles()).toEqual(['보스 패턴: 서리 거인', '피해 공식 도식.png', '전투 시스템 개요', '피해 공식 도식.png']);
  });
  it('switches the grouping preset and saves the choice for the project', async () => {
    fetcher(() => response(sample)); await render();
    expect(container.querySelector('.project-tree-menu select')).toBeNull();
    const radios = [...container.querySelectorAll<HTMLInputElement>('.project-tree-presets input[type="radio"]')];
    expect(radios.map(radio => radio.closest('label')!.textContent)).toEqual(['모듈별', '기획 상태별', '태그 경로별']); expect(radios[0].checked).toBe(true);
    await act(async () => { radios[1].click(); });
    expect(radios[1].checked).toBe(true);
    const folders = [...tree().querySelectorAll('button.project-tree-group')].map(button => button.querySelector('.project-tree-label')?.textContent);
    expect(folders).toEqual(['검토 중', '아이디어', '초안']);
    expect(JSON.parse(localStorage.getItem(presetStorageKey('proj_tree'))!)).toEqual({ id: 'status-embed', version: 1 });
  });
});

describe('N3 refresh and failure states', () => {
  it('re-reads after a saved operation of the same project only', async () => {
    const mock = fetcher(() => response(sample)); await render();
    const before = structureCalls(mock).length;
    window.dispatchEvent(new CustomEvent('gdp:operation-saved', { detail: { scope: { projectId: 'proj_other' }, operationId: 'op_1' } }));
    await settle(300); expect(structureCalls(mock)).toHaveLength(before);
    window.dispatchEvent(new CustomEvent('gdp:operation-saved', { detail: { scope, operationId: 'op_2' } }));
    await settle(300); expect(structureCalls(mock)).toHaveLength(before + 1);
  });
  it('re-reads after a save on the project event stream (an external MCP edit) of the same project only', async () => {
    const mock = fetcher(() => response(sample)); await render();
    const before = structureCalls(mock).length;
    const emit = (type: string, target = scope) => window.dispatchEvent(new CustomEvent(workspaceStatusChangedEvent, { detail: { scope: target, event: { type } } }));
    emit('resource.saved', { projectId: 'proj_other' }); emit('git.commit_queued');
    await settle(400); expect(structureCalls(mock)).toHaveLength(before);
    emit('resource.saved'); emit('catalog.updated');
    await settle(400); expect(structureCalls(mock)).toHaveLength(before + 1);
    expect(linkTitles()).toContain('전투 시스템 개요');
  });
  it('keeps the last tree when a refresh fails and retries on request', async () => {
    let fail = false;
    const mock = fetcher(() => fail ? response({ detail: { code: 'project_missing', message: '프로젝트를 찾을 수 없습니다.' } }, 404) : response(sample));
    await render(); fail = true; await render({ refreshKey: 'next' });
    expect(container.querySelector('[role="alert"]')?.textContent).toContain('이전 트리를 표시합니다');
    expect(linkTitles()).toContain('전투 시스템 개요');
    fail = false;
    const retry = [...container.querySelectorAll<HTMLButtonElement>('button')].find(button => button.textContent === '다시 확인')!;
    await act(async () => retry.click()); await settle();
    expect(container.querySelector('[role="alert"]')).toBeNull(); expect(structureCalls(mock).length).toBeGreaterThanOrEqual(3);
  });
  it('says when relations are unavailable instead of claiming nothing is connected', async () => {
    fetcher(() => response(structureOf(sample.resources, [], true))); await render();
    expect(container.textContent).toContain('자료 사이 연결을 확인하지 못해 모든 자료를 폴더에 표시합니다.');
    expect(container.textContent).toContain('문서 원문을 해석하지 못했습니다.');
  });
  it('rejects a malformed response without drawing a tree', async () => {
    fetcher(() => response({ resources: 'nope' })); await render();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain('프로젝트 구조 응답 형식을 확인하지 못했습니다.');
    expect(links()).toHaveLength(0);
  });
});

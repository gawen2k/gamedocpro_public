import { act, createElement, Fragment } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { DrawerBackdrop, DrawerClose, DrawerToggle, MenuButton, TopbarActions, useWorkspaceDrawer, useWorkspaceNotice, WorkspaceNotice } from './WorkspaceChrome';

let container: HTMLDivElement; let root: Root;
beforeEach(() => { vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.appendChild(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
const more = () => container.querySelector<HTMLButtonElement>('button[aria-label="작업 메뉴"]')!;
const actions = () => container.querySelector<HTMLDivElement>('.doc-topbar-actions')!;
const press = (key: string) => act(async () => { document.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true })); });

describe('C1 top bar actions menu', () => {
  it('keeps the same action elements, opens on ⋯ and closes after an action ran', async () => {
    const search = vi.fn();
    await act(async () => root.render(createElement(TopbarActions, null,
      createElement('button', { type: 'button', onClick: search }, '프로젝트 검색'), createElement('a', { href: '/main', onClick: (event: Event) => event.preventDefault() }, '프로젝트 정보'))));
    expect(more().getAttribute('aria-expanded')).toBe('false'); expect(actions().id).toBe(more().getAttribute('aria-controls'));
    expect([...actions().children].map(item => item.textContent)).toEqual(['프로젝트 검색', '프로젝트 정보']);
    await act(async () => more().click());
    expect(more().getAttribute('aria-expanded')).toBe('true'); expect(actions().classList.contains('is-open')).toBe(true);
    expect(document.activeElement?.textContent).toBe('프로젝트 검색');
    await act(async () => actions().querySelector('button')!.click());
    expect(search).toHaveBeenCalledTimes(1); expect(actions().classList.contains('is-open')).toBe(false);
  });
  it('closes on Escape with focus back on ⋯ and on a pointer press outside', async () => {
    await act(async () => root.render(createElement(Fragment, null, createElement('p', { id: 'outside' }, '본문'),
      createElement(TopbarActions, null, createElement('button', { type: 'button' }, 'Git 이력')))));
    await act(async () => more().click()); await press('Escape');
    expect(actions().classList.contains('is-open')).toBe(false); expect(document.activeElement).toBe(more());
    await act(async () => more().click());
    await act(async () => { container.querySelector('#outside')!.dispatchEvent(new Event('pointerdown', { bubbles: true })); });
    expect(actions().classList.contains('is-open')).toBe(false);
  });
  it('leaves an open editor focused and unaware of the menu presses', async () => {
    const heard = vi.fn();
    await act(async () => root.render(createElement(Fragment, null, createElement('textarea', { onKeyDown: heard }),
      createElement(TopbarActions, null, createElement('button', { type: 'button' }, 'Git 이력')))));
    const editor = container.querySelector('textarea')!; editor.focus();
    // The grid closes its cell editor on a press outside it unless the pressed control opts out.
    expect(more().classList.contains('click-outside-ignore')).toBe(true);
    const pressed = new MouseEvent('mousedown', { bubbles: true, cancelable: true }); more().dispatchEvent(pressed); expect(pressed.defaultPrevented).toBe(true);
    await act(async () => more().click());
    expect(actions().classList.contains('is-open')).toBe(true); expect(document.activeElement).toBe(editor);
    await act(async () => { editor.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); });
    expect(actions().classList.contains('is-open')).toBe(false); expect(document.activeElement).toBe(editor); expect(heard).not.toHaveBeenCalled();
  });
});

function Drawer({ routeKey }: { routeKey: string }) {
  const drawer = useWorkspaceDrawer(routeKey);
  return createElement('div', { className: drawer.open ? 'doc-drawer-open' : '' },
    createElement(DrawerToggle, { open: drawer.open, onToggle: drawer.toggle }),
    createElement(DrawerClose, { onClose: drawer.close }),
    createElement(DrawerBackdrop, { open: drawer.open, onClose: drawer.close }));
}

describe('C2 navigation drawer', () => {
  const toggle = () => container.querySelector<HTMLButtonElement>('.doc-drawer-toggle')!;
  const opened = () => !!container.querySelector('.doc-drawer-open');
  it('opens from the top bar and closes by its button, the backdrop, Escape and a route change', async () => {
    await act(async () => root.render(createElement(Drawer, { routeKey: 'doc_a' })));
    expect(toggle().getAttribute('aria-label')).toBe('프로젝트 탐색 열기'); expect(container.querySelector('.doc-drawer-backdrop')).toBeNull();
    await act(async () => toggle().click());
    expect(opened()).toBe(true); expect(toggle().getAttribute('aria-expanded')).toBe('true');
    await act(async () => container.querySelector<HTMLButtonElement>('.doc-drawer-close')!.click()); expect(opened()).toBe(false);
    await act(async () => toggle().click()); await act(async () => container.querySelector<HTMLDivElement>('.doc-drawer-backdrop')!.click()); expect(opened()).toBe(false);
    await act(async () => toggle().click()); await press('Escape'); expect(opened()).toBe(false); expect(document.activeElement).toBe(toggle());
    await act(async () => toggle().click());
    await act(async () => root.render(createElement(Drawer, { routeKey: 'doc_b' }))); expect(opened()).toBe(false);
  });
});

describe('desktop project management menu and document menu', () => {
  it('keeps primary actions inline and groups management items behind ⋯ with the original elements', async () => {
    const backup = vi.fn();
    await act(async () => root.render(createElement(TopbarActions, { menu: createElement(Fragment, null,
      createElement('button', { type: 'button', onClick: backup }, '프로젝트 전체 백업'), createElement('a', { href: '/main', onClick: (event: Event) => event.preventDefault() }, '프로젝트 정보')),
      children: createElement('button', { type: 'button' }, '프로젝트 검색') })));
    const manage = actions().querySelector<HTMLElement>('.doc-topbar-manage')!;
    expect(manage.getAttribute('role')).toBe('group'); expect(manage.getAttribute('aria-label')).toBe('프로젝트 관리');
    expect(more().classList.contains('doc-topbar-more-desktop')).toBe(true); expect(more().title).toBe('프로젝트 관리');
    expect([...manage.children].map(item => item.textContent)).toEqual(['프로젝트 전체 백업', '프로젝트 정보']);
    await act(async () => more().click()); expect(actions().classList.contains('is-open')).toBe(true);
    await act(async () => manage.querySelector('button')!.click());
    expect(backup).toHaveBeenCalledTimes(1); expect(actions().classList.contains('is-open')).toBe(false);
  });
  it('opens the document menu without moving focus out of a composing input and closes after a choice', async () => {
    const exported = vi.fn();
    await act(async () => root.render(createElement(Fragment, null, createElement('textarea', { 'aria-label': '조합 중 본문' }),
      createElement(MenuButton, { label: '문서 메뉴', children: createElement('button', { type: 'button', onClick: exported }, '문서 내보내기') }))));
    const input = container.querySelector('textarea')!; input.focus();
    const toggle = container.querySelector<HTMLButtonElement>('button[aria-label="문서 메뉴"]')!;
    expect(container.querySelector('.chrome-menu')).toBeNull();
    await act(async () => toggle.click());
    expect(toggle.getAttribute('aria-expanded')).toBe('true'); expect(document.activeElement).toBe(input);
    await act(async () => container.querySelector<HTMLButtonElement>('.chrome-menu button')!.click());
    expect(exported).toHaveBeenCalledTimes(1); expect(container.querySelector('.chrome-menu')).toBeNull(); expect(document.activeElement).toBe(input);
    await act(async () => toggle.click()); await press('Escape');
    expect(container.querySelector('.chrome-menu')).toBeNull(); expect(document.activeElement).toBe(toggle);
  });
});

function NoticeHarness() {
  const { notice, noticeId, setNotice, dismissNotice } = useWorkspaceNotice();
  return createElement('div', null,
    createElement('button', { type: 'button', onClick: () => setNotice('제목을 저장했습니다.') }, '알림 표시'),
    createElement(WorkspaceNotice, { message: notice, noticeId, onDismiss: dismissNotice }));
}

describe('workspace notice banner', () => {
  afterEach(() => { vi.useRealTimers(); });
  it('auto-dismisses after 4 seconds, resets on repeated identical messages, pauses on hover, and closes on click', async () => {
    vi.useFakeTimers();
    await act(async () => root.render(createElement(NoticeHarness)));
    const show = () => container.querySelector<HTMLButtonElement>('button')!;
    await act(async () => show().click());
    expect(container.querySelector('.doc-notice')?.textContent).toContain('제목을 저장했습니다.');
    // Repeating the same message after 2.5s restarts the 4s timer.
    await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
    await act(async () => show().click());
    await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
    expect(container.querySelector('.doc-notice')).not.toBeNull();
    // Hover pauses auto-dismiss; mouseleave resumes it.
    const banner = container.querySelector<HTMLDivElement>('.doc-notice')!;
    await act(async () => { banner.dispatchEvent(new MouseEvent('mouseover', { bubbles: true })); });
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(container.querySelector('.doc-notice')).not.toBeNull();
    await act(async () => { banner.dispatchEvent(new MouseEvent('mouseout', { bubbles: true })); });
    await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
    expect(container.querySelector('.doc-notice')).toBeNull();
    // Manual close button dismisses immediately.
    await act(async () => show().click());
    expect(container.querySelector('.doc-notice')).not.toBeNull();
    await act(async () => container.querySelector<HTMLButtonElement>('button[aria-label="알림 닫기"]')!.click());
    expect(container.querySelector('.doc-notice')).toBeNull();
  });
});

import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import LandingPage from './LandingPage';

let container: HTMLDivElement; let root: Root;
beforeEach(() => { vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });

describe('landing page', () => {
  it('shows the brand and opens the main page without any request', async () => {
    const fetcher = vi.fn(); vi.stubGlobal('fetch', fetcher); const navigate = vi.fn();
    await act(async () => root.render(createElement(LandingPage, { navigate })));
    expect(container.querySelector('h1 img')?.getAttribute('alt')).toBe('GameDocPro');
    expect(container.querySelector('.project-sidebar, .project-list-section')).toBeNull();
    const link = container.querySelector<HTMLAnchorElement>('.landing-main-link')!;
    expect(link.getAttribute('href')).toBe('/main');
    await act(async () => link.click()); expect(navigate).toHaveBeenCalledExactlyOnceWith('/main');
    expect(fetcher).not.toHaveBeenCalled();
  });
  it('leaves a modified click to the browser', async () => {
    const navigate = vi.fn(); await act(async () => root.render(createElement(LandingPage, { navigate })));
    const event = new MouseEvent('click', { bubbles: true, cancelable: true, ctrlKey: true });
    const stop = (value: Event) => value.preventDefault(); window.addEventListener('click', stop);
    try { await act(async () => container.querySelector('.landing-main-link')!.dispatchEvent(event)); } finally { window.removeEventListener('click', stop); }
    expect(navigate).not.toHaveBeenCalled();
  });
});

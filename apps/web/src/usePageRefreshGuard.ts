import { useLayoutEffect, useRef } from 'react';
import { beforeUIRefreshEvent } from './uiVersion';

export { beforeUIRefreshEvent } from './uiVersion';

/** Protect form state from background version refreshes without changing normal navigation. */
export function usePageRefreshGuard(blocked: boolean): void {
  const current = useRef(blocked);
  useLayoutEffect(() => { current.current = blocked; }, [blocked]);
  useLayoutEffect(() => {
    const protect = (event: Event) => { if (current.current) event.preventDefault(); };
    window.addEventListener(beforeUIRefreshEvent, protect);
    return () => window.removeEventListener(beforeUIRefreshEvent, protect);
  }, []);
}

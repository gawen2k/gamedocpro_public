import { workspaceRoute } from './workspace';
import { sheetRoute } from './sheet';
import { mediaRoute } from './media';
import { viewRoute } from './views';
import type { SearchScope } from './search';

/** The project a screen or panel belongs to. */
export type ProjectScope = SearchScope;
/** Asks the current workspace to reload when navigation targets the same fixed location. */
export const workspaceRefreshEvent = 'gdp:refresh-current-workspace';

export function sameProjectScope(a: ProjectScope | null, b: ProjectScope | null) { return !!a && !!b && a.projectId === b.projectId; }
function fixedWorkspaceTarget(href: string): object | null {
  if (!href.startsWith('/p/') || href.includes('\\') || /[\u0000- \u007f]/.test(href)) return null;
  try {
    const url = new URL(href, 'https://parkd.invalid');
    if (url.origin !== 'https://parkd.invalid' || url.hash || href.split('?')[0] !== url.pathname) return null;
    const document = workspaceRoute(url.pathname, url.search); if (document) return { kind: 'doc', ...document };
    const sheet = sheetRoute(url.pathname, url.search); if (sheet) return { kind: 'sheet', ...sheet };
    const media = mediaRoute(url.pathname); if (media) return { kind: 'asset', ...media };
    const view = viewRoute(url.pathname); if (view) return { kind: 'view', ...view };
    return null;
  } catch { return null; }
}
export function sameWorkspaceTarget(before: string, after: string): boolean {
  const previous = fixedWorkspaceTarget(before); const next = fixedWorkspaceTarget(after);
  return !!previous && !!next && JSON.stringify(previous) === JSON.stringify(next);
}
export function workspaceRefreshMatches(event: Event, currentHref: string): boolean {
  const value: unknown = (event as CustomEvent).detail;
  return !!value && typeof value === 'object' && 'href' in value && typeof value.href === 'string' && sameWorkspaceTarget(currentHref, value.href);
}
export function shortDateTime(value: string) {
  return new Intl.DateTimeFormat(undefined, { dateStyle: 'short', timeStyle: 'short' }).format(new Date(value));
}

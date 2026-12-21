import { describe, expect, it } from 'vitest';
import { sameProjectScope, sameWorkspaceTarget, workspaceRefreshMatches } from './projectScope';
const scope = { projectId: 'proj_11111111111111111111111111111111' };
describe('project scope and fixed workspace targets', () => {
  it('refreshes only the same decoded fixed target, including reordered query parameters', () => {
    const url = `/p/${scope.projectId}/sheets/sheet_one?row=row_one&col=col_one`;
    expect(sameWorkspaceTarget(url, `/p/${scope.projectId}/sheets/sheet_one?col=col_one&row=row_one`)).toBe(true);
    for (const changed of [url.replace('row_one', 'row_two'), url.replace('col_one', 'col_two'), url.replace(scope.projectId, 'proj_' + '2'.repeat(32)), 'https://outside.invalid' + url]) expect(sameWorkspaceTarget(url, changed)).toBe(false);
    expect(workspaceRefreshMatches(new CustomEvent('refresh', { detail: { href: url } }), url)).toBe(true);
    expect(workspaceRefreshMatches(new CustomEvent('refresh', { detail: { href: '/p/other/assets/asset_one' } }), url)).toBe(false);
  });
  it('does not treat removed conversation routes as workspace targets', () => {
    const url = `/p/${scope.projectId}/conversations/conv_one?capture=capture_one`;
    expect(sameWorkspaceTarget(url, url)).toBe(false);
  });
  it('compares the project only', () => {
    expect(sameProjectScope(scope, { ...scope })).toBe(true);
    expect(sameProjectScope(scope, { projectId: 'proj_' + '2'.repeat(32) })).toBe(false);
    expect(sameProjectScope(scope, null)).toBe(false);
  });
});

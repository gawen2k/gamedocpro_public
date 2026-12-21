/** Opens the system or project settings popup shown by the site shell (main.tsx). */
export const settingsOpenEvent = 'gdp:settings-open';

export type SettingsRequest =
  | { kind: 'system' }
  | { kind: 'project'; projectId: string; projectName?: string };

export function openSystemSettings(): void {
  window.dispatchEvent(new CustomEvent<SettingsRequest>(settingsOpenEvent, { detail: { kind: 'system' } }));
}

export function openProjectSettings(scope: { projectId: string }, projectName?: string): void {
  window.dispatchEvent(new CustomEvent<SettingsRequest>(settingsOpenEvent, { detail: { kind: 'project', projectId: scope.projectId, ...(projectName ? { projectName: projectName.slice(0, 200) } : {}) } }));
}

export function validSettingsRequest(value: unknown): value is SettingsRequest {
  if (!value || typeof value !== 'object') return false;
  const record = value as Record<string, unknown>;
  if (record.kind === 'system') return true;
  return record.kind === 'project' && typeof record.projectId === 'string' && /^proj_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(record.projectId)
    && (record.projectName === undefined || typeof record.projectName === 'string');
}

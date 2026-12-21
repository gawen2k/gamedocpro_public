import { useEffect } from 'react';
import { announceWorkspaceStatusSlot } from './WorkspaceStatusBar';
import { ChromeIcon, type ChromeIconName } from './WorkspaceChrome';

/**
 * Shared right-panel host for the sheet and media workspaces (the document workspace keeps the same
 * contract inline): marks the page as a panel host and offers the top-bar status slot.
 */
export function useWorkspacePanelHost(active = true) {
  useEffect(() => {
    if (!active) return;
    document.documentElement.classList.add('doc-panel-host'); announceWorkspaceStatusSlot();
    return () => { document.documentElement.classList.remove('doc-panel-host'); window.setTimeout(announceWorkspaceStatusSlot); };
  }, [active]);
}

export type PanelTab<K extends string> = readonly [key: K, label: string, icon: ChromeIconName];

export function PanelTabs<K extends string>({ idPrefix, label, tabs, shown, disabled, iconOnly = false, dots, onChoose }: {
  idPrefix: string;
  label: string;
  tabs: readonly PanelTab<K>[];
  shown: K;
  disabled?: (key: K) => boolean;
  iconOnly?: boolean;
  dots?: Partial<Record<K, boolean>>;
  onChoose: (key: K) => void;
}) {
  return <div className={`doc-panel-tabs${iconOnly ? ' doc-panel-tabs-icons' : ''}`} role="tablist" aria-label={label}>{tabs.map(([key, text, icon]) => <button key={key} type="button" role="tab" id={`${idPrefix}-tab-${key}`} aria-label={iconOnly ? text : undefined} title={iconOnly ? text : undefined} aria-selected={shown === key} aria-controls={`${idPrefix}-${key}`} disabled={disabled?.(key) ?? false} onClick={() => onChoose(key)}><ChromeIcon name={icon} size={iconOnly ? 17 : 15} />{!iconOnly && text}{dots?.[key] && <span className="doc-panel-tab-dot" aria-hidden="true" />}</button>)}</div>;
}

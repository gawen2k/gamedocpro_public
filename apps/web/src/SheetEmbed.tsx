import type { Block } from './types';
import { t } from './i18n';
import type { WorkspaceRoute } from './workspace';
import { DocumentBlockView } from './DocumentBlock';
import SheetWorkspace from './SheetWorkspace';

export function SheetEmbed({ route, block, disabled, proposalBlocked, writable, navigate, onStateChange, onSaved, historyCanRead, historyVerifyRead }: {
  route: WorkspaceRoute; block: Block; disabled?: boolean; proposalBlocked?: boolean; writable: boolean; navigate: (url: string) => void;
  onStateChange: (dirty: boolean, busy: boolean) => void; onSaved: () => Promise<void>; historyCanRead?: () => boolean; historyVerifyRead?: (signal: AbortSignal) => Promise<void>;
}) {
  const sheetId = block.attrs.sheet; const viewId = block.attrs.view || null;
  if (!/^sheet_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(sheetId ?? '') || (viewId && !/^view_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(viewId)) || block.body.trim()) return <DocumentBlockView block={block} />;
  return <div className="document-sheet-embed" data-sheet-embed={block.id ?? undefined} aria-label={t('문서 시트 편집')}>
    <SheetWorkspace route={{ projectId: route.projectId, sheetId, rowId: null, columnId: null }} viewId={viewId} embedded disabled={disabled || !writable} proposalBlocked={proposalBlocked === undefined ? undefined : proposalBlocked || !writable} navigate={navigate} onStateChange={onStateChange} onSaved={onSaved} historyCanRead={historyCanRead} historyVerifyRead={historyVerifyRead} />
  </div>;
}

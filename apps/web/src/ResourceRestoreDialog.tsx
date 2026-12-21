import { useEffect, useRef, useState } from 'react';
import { ApiError, apiMessage } from './apiError';
import Modal from './Modal';
import { t } from './i18n';
import { mutationTicket, workspaceRequest, type MutationTicket, type WorkspaceRoute } from './workspace';
import './resource-delete.css';

/**
 * Restore documents and media deleted before a commit from HEAD (ADR 0120 되살리기). The server
 * checks first (dry run); resources the restored documents still reference that were deleted
 * with them are shown and restored together. Restoring is an ordinary uncommitted save whose
 * files equal HEAD again, so committing them later records nothing.
 */
export type RestoreItem = { kind: 'document' | 'media'; id: string; title?: string };
export type RestorationResult = {
  saved: boolean; committed: boolean; operation_id: string | null; dry_run: boolean;
  restored_document_ids: string[]; restored_asset_ids: string[]; restored_paths: string[] | null;
};
type Phase =
  | { step: 'checking' }
  | { step: 'ready'; extra: RestoreItem[] }
  | { step: 'failed'; message: string; detail: string };

const MAX_CHECKS = 5;
const kindLabel = { document: t('문서'), media: t('미디어') } as const;

function failure(problem: unknown): { message: string; detail: string } {
  const details = problem instanceof ApiError && problem.details && typeof problem.details === 'object'
    ? problem.details as { block_ids?: string[]; missing_ids?: string[]; ids?: string[] } : null;
  const listed = details?.block_ids ?? details?.missing_ids ?? (problem instanceof ApiError && problem.code !== 'restore_requires' ? details?.ids : undefined);
  return { message: apiMessage(problem), detail: listed?.length ? listed.slice(0, 10).join(', ') + (listed.length > 10 ? t(' 외 {count}개', { count: listed.length - 10 }) : '') : '' };
}

export default function ResourceRestoreDialog({ route, items, onClose, onRestored }: {
  route: Pick<WorkspaceRoute, 'projectId'>; items: RestoreItem[];
  onClose: () => void;
  onRestored: (result: RestorationResult) => void;
}) {
  const [phase, setPhase] = useState<Phase>({ step: 'checking' });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const attempt = useRef<{ fingerprint: string; ticket: MutationTicket<unknown> } | null>(null);
  const { projectId } = route;
  const identity = items.map(item => `${item.kind}:${item.id}`).join(',');

  useEffect(() => {
    let live = true;
    (async () => {
      const extra: RestoreItem[] = [];
      for (let check = 0; check < MAX_CHECKS; check += 1) {
        try {
          await workspaceRequest<RestorationResult>({ projectId }, '/restorations', {
            ticket: mutationTicket({ items: [...items, ...extra].map(({ kind, id }) => ({ kind, id })), dry_run: true }) });
          if (live) setPhase({ step: 'ready', extra });
          return;
        } catch (problem) {
          const details = problem instanceof ApiError && problem.code === 'restore_requires' && problem.details && typeof problem.details === 'object'
            ? (problem.details as { items?: RestoreItem[] }).items ?? [] : [];
          const known = new Set([...items, ...extra].map(item => item.id));
          const added = details.filter(item => !known.has(item.id));
          if (!added.length) { if (live) setPhase({ step: 'failed', ...failure(problem) }); return; }
          extra.push(...added);  // deleted together and still referenced: shown and restored together
        }
      }
      if (live) setPhase({ step: 'failed', message: t('함께 되살릴 자료가 너무 많이 이어집니다. 변경 사항 목록에서 나눠 되살려 주세요.'), detail: '' });
    })();
    return () => { live = false; };
  }, [projectId, identity]);  // items are read through their identity

  async function confirm() {
    if (busy || phase.step !== 'ready') return;
    const body = { items: [...items, ...phase.extra].map(({ kind, id }) => ({ kind, id })) };
    const fingerprint = JSON.stringify(body);
    if (attempt.current?.fingerprint !== fingerprint) attempt.current = { fingerprint, ticket: mutationTicket(body) };
    setBusy(true); setError('');
    try {
      const saved = await workspaceRequest<RestorationResult>({ projectId }, '/restorations', { ticket: attempt.current.ticket });
      if (!saved.saved) throw new ApiError(t('되살리기 결과를 확인하지 못했습니다. 같은 요청으로 다시 시도해 주세요.'), 0);
      onRestored(saved);
    } catch (problem) { setError(apiMessage(problem)); }
    finally { setBusy(false); }
  }

  const label = (item: RestoreItem) => `${kindLabel[item.kind]} · ${item.title || item.id}`;
  return <Modal title={t('커밋 전 삭제 되살리기')} description={items.map(label).join(', ')} onClose={busy ? () => undefined : onClose} className="modal-narrow resource-delete-dialog">
    {phase.step === 'checking' && <p role="status">{t('되살릴 수 있는지 확인하는 중…')}</p>}
    {phase.step === 'failed' && <div role="alert">
      <p className="resource-delete-error">{phase.message}</p>
      {phase.detail && <p className="resource-delete-muted">{phase.detail}</p>}
    </div>}
    {phase.step === 'ready' && <div className="resource-delete-body">
      <p>{t('마지막 커밋(HEAD)의 내용 그대로 다시 저장합니다. 되살린 파일은 HEAD와 같아서, 커밋하면 새 기록 없이 변경 목록에서 정리됩니다.')}</p>
      {phase.extra.length > 0 && <div className="resource-delete-unused" role="group" aria-label={t('함께 되살릴 자료')}>
        <p className="resource-delete-muted">{t('되살릴 문서가 함께 지운 자료를 참조해 같이 되살립니다.')}</p>
        <ul className="resource-delete-references">{phase.extra.map(item => <li key={item.id}><strong>{item.id}</strong><small>{kindLabel[item.kind]}</small></li>)}</ul>
      </div>}
      {error && <p className="resource-delete-error" role="alert">{error}</p>}
    </div>}
    <div className="resource-delete-actions">
      <button type="button" disabled={busy} onClick={onClose}>{phase.step === 'ready' ? t('취소') : t('닫기')}</button>
      {phase.step === 'ready' && <button type="button" className="resource-restore-confirm" disabled={busy} onClick={confirm}>
        {busy ? t('되살리는 중…') : phase.extra.length ? t('{count}개 되살리기', { count: items.length + phase.extra.length }) : t('되살리기')}
      </button>}
    </div>
  </Modal>;
}

import { useEffect, useRef, useState } from 'react';
import { ApiError, apiMessage } from './apiError';
import Modal from './Modal';
import { mutationTicket, workspaceRequest, type MutationTicket } from './workspace';
import type { WorkspaceRoute } from './workspace';
import './resource-delete.css';
import { t } from './i18n';

/**
 * Delete a whole document or asset (ADR 0120). The server checks the request first (dry run):
 * references refuse it with their places; media only the document used are offered to delete in
 * the same save. Deleting is an uncommitted save like any edit; the user commits it on 변경 사항.
 */
export type DeleteTarget =
  | { kind: 'document'; id: string; title: string; digest: string }
  | { kind: 'media'; id: string; title: string; digest?: string };

type DeletionResult = {
  saved: boolean; committed: boolean; operation_id: string | null; dry_run: boolean;
  deleted_document_ids: string[]; deleted_asset_ids: string[]; unused_asset_ids: string[];
  deleted_paths: { path: string; in_head: boolean }[];
};
type ReferenceLocation = { resource_id: string; title?: string; block_id?: string; row_id?: string; kind: string };
type Phase =
  | { step: 'checking' }
  | { step: 'ready'; unused: { id: string; title: string }[]; uncommitted: boolean }
  | { step: 'blocked'; message: string; references: ReferenceLocation[]; complete: boolean }
  | { step: 'failed'; message: string };

const referenceKinds: Record<string, string> = { link: t('링크'), embed: t('삽입'), redirect: t('보관 연결'), ref: t('참조 열'), related: t('연결 자료'), view: t('보기') };

function requestBody(target: DeleteTarget, assets: string[]) {
  return {
    documents: target.kind === 'document' ? [{ document_id: target.id, expected_digest: target.digest }] : [],
    assets: [...(target.kind === 'media' ? [{ asset_id: target.id, ...(target.digest ? { expected_digest: target.digest } : {}) }] : []),
      ...assets.map(asset_id => ({ asset_id }))],
  };
}

export type { DeletionResult };

export default function ResourceDeleteDialog({ route, target, onClose, onDeleted }: {
  route: Pick<WorkspaceRoute, 'projectId'>; target: DeleteTarget;
  onClose: () => void;
  onDeleted: (result: DeletionResult) => void;
}) {
  const [phase, setPhase] = useState<Phase>({ step: 'checking' });
  const [chosen, setChosen] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const attempt = useRef<{ fingerprint: string; ticket: MutationTicket<unknown> } | null>(null);
  const { projectId } = route;

  useEffect(() => {
    let live = true;
    (async () => {
      try {
        const scope = { projectId };
        const checked = await workspaceRequest<DeletionResult>(scope, '/deletions', {
          ticket: mutationTicket({ ...requestBody(target, []), dry_run: true }) });
        const unused = await Promise.all(checked.unused_asset_ids.map(async id => {
          try { return { id, title: (await workspaceRequest<{ asset: { title: string } }>(scope, `/assets/${encodeURIComponent(id)}`)).asset.title }; }
          catch { return { id, title: id }; }
        }));
        if (live) setPhase({ step: 'ready', unused, uncommitted: checked.deleted_paths.some(item => !item.in_head) });
      } catch (problem) {
        if (!live) return;
        const details = problem instanceof ApiError && problem.details && typeof problem.details === 'object' ? problem.details as { references?: ReferenceLocation[]; references_complete?: boolean } : null;
        if (problem instanceof ApiError && (problem.code === 'document_referenced' || problem.code === 'media_in_use') && details?.references) {
          setPhase({ step: 'blocked', message: apiMessage(problem), references: details.references, complete: details.references_complete !== false });
        } else setPhase({ step: 'failed', message: apiMessage(problem) });
      }
    })();
    return () => { live = false; };
  }, [projectId, target]);

  async function confirm() {
    if (busy || phase.step !== 'ready') return;
    const body = requestBody(target, chosen);
    const fingerprint = JSON.stringify(body);
    if (attempt.current?.fingerprint !== fingerprint) attempt.current = { fingerprint, ticket: mutationTicket(body) };
    setBusy(true); setError('');
    try {
      const saved = await workspaceRequest<DeletionResult>({ projectId }, '/deletions', { ticket: attempt.current.ticket });
      if (!saved.saved) throw new ApiError(t('삭제 결과를 확인하지 못했습니다. 같은 요청으로 다시 시도해 주세요.'), 0);
      onDeleted(saved);
    } catch (problem) { setError(apiMessage(problem)); }
    finally { setBusy(false); }
  }

  const toggle = (id: string) => setChosen(value => value.includes(id) ? value.filter(item => item !== id) : [...value, id]);
  return <Modal title={target.kind === 'document' ? t('문서 삭제') : t('미디어 삭제')} description={`‘${target.title}’`} onClose={busy ? () => undefined : onClose} className="modal-narrow resource-delete-dialog">
    {phase.step === 'checking' && <p role="status">{t('지워도 되는지 확인하는 중…')}</p>}
    {phase.step === 'failed' && <p className="resource-delete-error" role="alert">{phase.message}</p>}
    {phase.step === 'blocked' && <div role="alert">
      <p className="resource-delete-error">{phase.message}</p>
      <ul className="resource-delete-references" aria-label={t('이 자료를 참조하는 곳')}>
        {phase.references.map((item, index) => <li key={`${item.resource_id}-${item.block_id ?? item.row_id ?? ''}-${index}`}>
          <strong>{item.title || item.resource_id}</strong><small>{referenceKinds[item.kind] ?? item.kind}{item.block_id ? ` · ${item.block_id}` : ''}{item.row_id ? ` · ${item.row_id}` : ''}</small>
        </li>)}
      </ul>
      {!phase.complete && <p className="resource-delete-muted">{t('참조 위치가 더 있습니다. 목록은 일부입니다.')}</p>}
    </div>}
    {phase.step === 'ready' && <div className="resource-delete-body">
      <p>{target.kind === 'document' ? t('문서 파일을 지웁니다.') : t('미디어 정보와 파일을 지웁니다.')} {t('저장은 커밋이 아니며, 커밋하기 전에는 변경 사항 화면에서 되살릴 수 있습니다.')}</p>
      {phase.uncommitted && <p className="resource-delete-warning">{t('아직 커밋한 적이 없는 자료가 있습니다. 지우면 Git 이력에서 되살릴 수 없습니다(마지막 커밋에 없으므로 되살리기 대상도 아닙니다).')}</p>}
      {phase.unused.length > 0 && <fieldset className="resource-delete-unused">
        <legend>{t('이 문서에서만 쓰던 미디어 {n}개', { n: phase.unused.length })}</legend>
        <p className="resource-delete-muted">{t('함께 지울 미디어를 고르세요. 고르지 않으면 미디어는 남습니다.')}</p>
        {phase.unused.map(item => <button key={item.id} type="button" className="resource-delete-checkbox" role="checkbox" aria-checked={chosen.includes(item.id)} disabled={busy} onClick={() => toggle(item.id)}>
          <span aria-hidden="true">{chosen.includes(item.id) ? '✓' : ''}</span>{item.title}
        </button>)}
      </fieldset>}
      {error && <p className="resource-delete-error" role="alert">{error}</p>}
    </div>}
    <div className="resource-delete-actions">
      <button type="button" className="resource-delete-cancel" disabled={busy} onClick={onClose}>{phase.step === 'ready' ? t('취소') : t('닫기')}</button>
      {phase.step === 'ready' && <button type="button" className="resource-delete-confirm" disabled={busy} onClick={confirm}>
        {busy ? t('지우는 중…') : chosen.length ? (target.kind === 'document' ? t('문서와 미디어 {n}개 삭제', { n: chosen.length }) : t('미디어와 미디어 {n}개 삭제', { n: chosen.length })) : (target.kind === 'document' ? t('문서 삭제') : t('미디어 삭제'))}
      </button>}
    </div>
  </Modal>;
}

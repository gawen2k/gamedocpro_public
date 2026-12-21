import { useEffect, useRef, useState } from 'react';
import { ApiError, apiMessage } from './apiError';
import type { FileNamesInput, FileNamesPreview, FileNamesPreviewInput, FileNamesResult } from '../../../packages/contracts/http-types';
import Modal from './Modal';
import { t } from './i18n';
import { mutationTicket, workspaceRequest, type MutationTicket, type WorkspaceRoute } from './workspace';
import './resource-delete.css';

/**
 * Bring document file names in line with their titles (ADR 0126): one document or the whole
 * project. The server's read-only preview lists every rename first; confirming saves exactly the
 * previewed documents as one uncommitted save. Content, fixed IDs and folders stay.
 */
type Phase =
  | { step: 'checking' }
  | { step: 'ready'; preview: FileNamesPreview }
  | { step: 'failed'; message: string };

const skipReasons = {
  relative_links: t('다른 문서가 파일 경로로 가리킵니다. 그 링크를 게임닥 문서 링크로 바꾼 뒤 다시 실행해 주세요.'),
  readonly: t('원문에 읽지 못한 부분이 있어 그대로 둡니다.'),
} as const;
const fileName = (path: string) => path.split('/').at(-1) ?? path;

export default function FileNamesDialog({ route, documentId, onClose, onRenamed }: {
  route: Pick<WorkspaceRoute, 'projectId'>; documentId: string | null;
  onClose: () => void;
  onRenamed: (result: FileNamesResult, remaining: number) => void;
}) {
  const [phase, setPhase] = useState<Phase>({ step: 'checking' });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const attempt = useRef<MutationTicket<unknown> | null>(null);
  const { projectId } = route;

  useEffect(() => {
    let live = true;
    const body: Partial<FileNamesPreviewInput> = documentId ? { document_ids: [documentId] } : {};
    (async () => {
      try {
        const preview = await workspaceRequest<FileNamesPreview>({ projectId }, '/file-names/preview', {
          ticket: { key: crypto.randomUUID(), body } });
        if (live) setPhase({ step: 'ready', preview });
      } catch (problem) { if (live) setPhase({ step: 'failed', message: apiMessage(problem) }); }
    })();
    return () => { live = false; };
  }, [projectId, documentId]);

  const preview = phase.step === 'ready' ? phase.preview : null;
  const runnable = !!preview && preview.items.length > 0 && preview.blockers.length === 0;

  async function confirm() {
    if (busy || !preview || !runnable) return;
    const body: Omit<FileNamesInput, 'request_id'> = { scope: preview.scope, style: preview.style,
      documents: preview.items.map(item => ({ document_id: item.document_id, expected_digest: item.expected_digest })) };
    // One dialog holds one preview, so a retry after an uncertain answer repeats the same request.
    attempt.current ??= mutationTicket(body);
    setBusy(true); setError('');
    try {
      const saved = await workspaceRequest<FileNamesResult>({ projectId }, '/file-names', { ticket: attempt.current });
      if (!saved.saved) throw new ApiError(t('파일명 변경 결과를 확인하지 못했습니다. 같은 요청으로 다시 시도해 주세요.'), 0);
      onRenamed(saved, preview.total - preview.items.length);
    } catch (problem) { setError(apiMessage(problem)); }
    finally { setBusy(false); }
  }

  return <Modal title={t('파일명 맞추기')} description={documentId ? t('이 문서의 저장 파일 이름을 제목에 맞춥니다.') : t('프로젝트 문서의 저장 파일 이름을 제목에 맞춥니다.')} onClose={busy ? () => undefined : onClose} className="modal-narrow resource-delete-dialog">
    {phase.step === 'checking' && <p role="status">{t('바뀔 파일명을 확인하는 중…')}</p>}
    {phase.step === 'failed' && <p className="resource-delete-error" role="alert">{phase.message}</p>}
    {preview && <div className="resource-delete-body">
      {preview.blockers.length > 0 && <div role="alert">{preview.blockers.map(item => <p key={item.code} className="resource-delete-warning">{item.message}</p>)}</div>}
      {preview.items.length > 0 ? <>
        <p>{t('문서 {total}개의 파일 이름이 바뀝니다. 내용과 문서 링크는 그대로이고, 커밋 전 변경으로 저장됩니다.', { total: preview.total })}</p>
        {preview.total > preview.items.length && <p className="resource-delete-muted">{t('한 번에 {count}개까지 바꿉니다. 커밋한 뒤 다시 실행하면 나머지를 이어서 바꿉니다.', { count: preview.items.length })}</p>}
        <ul className="resource-delete-references file-names-list" aria-label={t('바뀔 파일명')} tabIndex={0}>
          {preview.items.map(item => <li key={item.document_id}><strong>{fileName(item.to_path)}</strong><small>{t('지금 {name}', { name: fileName(item.from_path) })}</small></li>)}
        </ul>
      </> : <p>{preview.skipped_total ? t('지금 바꿀 수 있는 파일명이 없습니다.') : t('파일명이 이미 제목과 맞습니다.')}</p>}
      {preview.skipped.length > 0 && <div role="group" aria-label={t('바꾸지 않는 문서')}>
        <p className="resource-delete-muted">{t('바꾸지 않는 문서 {total}개', { total: preview.skipped_total })}</p>
        <ul className="resource-delete-references file-names-list" tabIndex={0}>{preview.skipped.map(item => <li key={item.document_id}><strong>{item.title || item.document_id}</strong><small>{skipReasons[item.reason]}</small></li>)}</ul>
      </div>}
      {error && <p className="resource-delete-error" role="alert">{error}</p>}
    </div>}
    <div className="resource-delete-actions">
      <button type="button" disabled={busy} onClick={onClose}>{runnable ? t('취소') : t('닫기')}</button>
      {runnable && <button type="button" className="resource-restore-confirm" disabled={busy} onClick={() => { void confirm(); }}>{busy ? t('바꾸는 중…') : t('{count}개 파일명 바꾸기', { count: preview.items.length })}</button>}
    </div>
  </Modal>;
}

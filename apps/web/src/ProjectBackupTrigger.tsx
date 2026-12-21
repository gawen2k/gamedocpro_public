import { openProjectBackup, openProjectRestore, type ProjectBackupScope } from './projectBackup';
import './project-backup.css';
import { t } from './i18n';
/** `restore` adds the new-project restore entry; the project home leaves it to the project list. */
export default function ProjectBackupTrigger({ scope, projectName, restore = true }: { scope: ProjectBackupScope; projectName?: string; restore?: boolean }) {
  return <><button type="button" className="project-backup-trigger click-outside-ignore" onMouseDown={event => event.preventDefault()} onClick={() => openProjectBackup({ ...scope, projectName })}>{t('프로젝트 전체 백업')}</button>{restore && <button type="button" className="project-backup-trigger click-outside-ignore" onMouseDown={event => event.preventDefault()} onClick={openProjectRestore}>{t('백업에서 복원')}</button>}</>;
}

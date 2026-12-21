import type { MouseEvent } from 'react';
import { openProjectDiagnostics, type DiagnosticsScope } from './projectDiagnostics';
import './project-diagnostics.css';
import { t } from './i18n';

export default function ProjectDiagnosticsTrigger({ scope, projectName }: { scope: DiagnosticsScope; projectName?: string }) {
  // Keep a composing editor's focus and native selection when using the toolbar.
  function preserveFocus(event: MouseEvent<HTMLButtonElement>) { event.preventDefault(); }
  return <button type="button" className="project-diagnostics-trigger" onMouseDown={preserveFocus} onClick={() => openProjectDiagnostics(scope, projectName)}>{t('프로젝트 진단')}</button>;
}

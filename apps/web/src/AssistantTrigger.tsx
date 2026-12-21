import { assistantOpenEvent, type AssistantScope } from './assistant';
import { t } from './i18n';
import './assistant.css';

export default function AssistantTrigger({ scope }: { scope: AssistantScope }) {
  return <button type="button" className="assistant-trigger" onMouseDown={event => event.preventDefault()}
    onClick={() => window.dispatchEvent(new CustomEvent(assistantOpenEvent, { detail: scope }))}>{t('AI 도우미')}</button>;
}

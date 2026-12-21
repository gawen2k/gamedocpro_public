import BrandTitle from './BrandTitle';
import { t } from './i18n';
import LanguageSwitch from './LanguageSwitch';
import './landing-page.css';
import './language-switch.css';

export default function LandingPage({ navigate }: { navigate: (path: string, replace?: boolean) => void }) {
  return <main className="public-landing">
    <LanguageSwitch className="landing-language" />
    <div className="public-landing-copy">
      <p className="public-landing-kicker">{t('당신의 게임 기획 파트너')}</p>
      <h1><BrandTitle /></h1>
      <p className="public-landing-description">{t('떠오른 아이디어를 기획으로.')}<br />{t('문서와 데이터, 참고 자료를 한곳에 담고')}<br />{t('당신만의 게임을 만들어 가세요.')}</p>
      <a className="landing-main-link" href="/main" onClick={event => { if (event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) { event.preventDefault(); navigate('/main'); } }}>{t('메인 페이지로')} <span aria-hidden="true">→</span></a>
    </div>
  </main>;
}

import BrandTitle from './BrandTitle';
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { EditorContent, useEditor } from '@tiptap/react';
import StarterKit from '@tiptap/starter-kit';
import { Markdown } from '@tiptap/markdown';
import DataEditor, { GridCellKind, type GridCell, type Item } from '@glideapps/glide-data-grid';
import '@glideapps/glide-data-grid/dist/index.css';
import { isComposing, MediaReference } from './editor';
import { initialRows, parseTsv, patchCell, pasteCells } from './grid';
import type { Block, Diagnostics, Document, Row } from './types';
import { usePageRefreshGuard } from './usePageRefreshGuard';
import './beautiful.css';
import { t } from './i18n';

let token = '';
async function request<T>(path: string, body?: unknown): Promise<T> {
  const response = await fetch(`/api/m0/${path}`, {
    method: body === undefined ? 'GET' : 'POST',
    headers: { 'Content-Type': 'application/json', 'X-GDP-Session': token },
    ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(response.status === 412 ? t('원문이 변경됐습니다. 최신 블록을 다시 선택하세요.') : JSON.stringify(data.detail));
  return data as T;
}

type LabIconName = 'search' | 'document' | 'grid' | 'spark' | 'folder' | 'check' | 'clock' | 'shield';
function LabIcon({ name, size = 18 }: { name: LabIconName; size?: number }) {
  const paths: Record<LabIconName, ReactNode> = {
    search: <><circle cx="10.8" cy="10.8" r="6.8" /><path d="m16 16 4.5 4.5" /></>,
    document: <><path d="M6 3.5h8l4 4V20H6zM14 3.5v4h4M9 12h6M9 16h6" /></>,
    grid: <><rect x="3.5" y="3.5" width="17" height="17" rx="2" /><path d="M3.5 9h17M3.5 15h17M10 3.5v17" /></>,
    spark: <path d="m12 2 2.5 7.5L22 12l-7.5 2.5L12 22l-2.5-7.5L2 12l7.5-2.5L12 2Z" />,
    folder: <path d="M3 7V5.5A2 2 0 0 1 5 3.5h5l2 3h7a2 2 0 0 1 2 2V19H3zM3 9h18" />,
    check: <path d="m5 12 4 4L19 6" />,
    clock: <><circle cx="12" cy="12" r="9" /><path d="M12 7v5l3.5 2" /></>,
    shield: <><path d="M12 2.5 20 6v5.5c0 5-3.2 8.3-8 10-4.8-1.7-8-5-8-10V6z" /><path d="m9 12 2 2 4-4" /></>,
  };
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{paths[name]}</svg>;
}

function ProseEditor({ block, apply, reportDirty }: { block: Block; apply: (body: string) => Promise<void>; reportDirty: (dirty: boolean) => void }) {
  const [dirty, setDirty] = useState(false);
  const [pending, setPending] = useState(false);
  const composing = useRef(false);
  const applyRef = useRef<() => void>(() => {});
  useEffect(() => { reportDirty(dirty); }, [dirty, reportDirty]);
  const editor = useEditor({
    extensions: [StarterKit.configure({ link: { openOnClick: false } }), Markdown, MediaReference],
    content: block.body,
    contentType: 'markdown',
    onUpdate: () => setDirty(true),
    editorProps: {
      attributes: { 'aria-label': t('문서 블록 편집기'), role: 'textbox' },
      handleDOMEvents: {
        compositionstart: () => { composing.current = true; return false; },
        compositionend: () => { composing.current = false; return false; },
      },
      handleKeyDown: (_view, event) => {
        if ((composing.current || isComposing(event)) && event.key === 'Enter') return true;
        if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
          event.preventDefault(); applyRef.current(); return true;
        }
        return false;
      },
    },
  });
  useEffect(() => {
    editor?.commands.setContent(block.body, { contentType: 'markdown', emitUpdate: false });
    setDirty(false);
  }, [block.digest, block.body, editor]);
  const commit = async () => {
    if (!editor || !dirty || composing.current || pending) return;
    setPending(true);
    try { await apply(editor.getMarkdown()); setDirty(false); }
    catch { /* The parent displays the error; preserve the unsaved editor content. */ }
    finally { setPending(false); }
  };
  applyRef.current = () => { void commit(); };
  return <div className="editor-wrap">
    <div className="editor-toolbar"><span>{t('선택한 텍스트 블록')}</span><span className="muted">{t('Ctrl + Enter로 적용')}</span></div>
    <EditorContent editor={editor} />
    <div className="editor-footer"><span>{dirty ? t('편집 중') : t('원문과 일치')}</span>
      <button disabled={!dirty || pending} onClick={() => { editor?.commands.setContent(block.body, { contentType: 'markdown', emitUpdate: false }); setDirty(false); }}>{t('되돌리기')}</button>
      <button className="primary" disabled={!dirty || pending} onClick={() => void commit()}>{pending ? t('검증 중…') : t('변경 검증·적용')}</button></div>
  </div>;
}

function SheetLab({ report, rows, setRows }: { report: (message: string) => void; rows: Row[]; setRows: (rows: Row[]) => void }) {
  const [sort, setSort] = useState(false);
  const [tsv, setTsv] = useState(t('MON_001\t고블린 정찰병\t135'));
  const [error, setError] = useState('');
  const composing = useRef(false);
  const visible = useMemo(() => sort ? [...rows].sort((a, b) => b.hp - a.hp) : rows, [rows, sort]);
  const columns = useMemo(() => [
    { title: t('코드'), id: 'code', width: 150 }, { title: t('이름'), id: 'name', width: 240 },
    { title: t('체력'), id: 'hp', width: 120 },
  ], []);
  const getCellContent = useCallback(([column, index]: Item): GridCell => {
    const row = visible[index];
    if (column === 2) return { kind: GridCellKind.Number, data: row.hp, displayData: String(row.hp), allowOverlay: true };
    return { kind: GridCellKind.Text, data: column === 0 ? row.code : row.name, displayData: column === 0 ? row.code : row.name, allowOverlay: true };
  }, [visible]);
  function paste(start: readonly [number, number], values: readonly (readonly string[])[]) {
    try {
      setRows(pasteCells(rows, visible.map(row => row.row_id), start, values));
      setError(''); report(t('{n}행 붙여넣기 검증 완료 · 메모리 반영', { n: values.length }));
    } catch (problem) { setError((problem as Error).message); }
  }
  return <>
    <div className="section-heading"><div><h2>{t('몬스터 비교표')}</h2><p>{t('가상 예제 · {n}행 · 내부 ID로 편집 대상 고정', { n: rows.length })}</p></div>
      <button onClick={() => setSort(!sort)}>{sort ? t('기본 순서') : t('체력 높은 순')}</button></div>
    <div className="grid-shell" onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }}
      onKeyDownCapture={event => { if ((composing.current || isComposing(event.nativeEvent)) && event.key === 'Enter') event.stopPropagation(); }}>
      <DataEditor columns={columns} rows={visible.length} getCellContent={getCellContent} width="100%" height={245}
        rowMarkers="number" smoothScrollX smoothScrollY getCellsForSelection={true}
        onCellEdited={([column, index], value) => {
          if (value.kind !== GridCellKind.Text && value.kind !== GridCellKind.Number) return;
          try { setRows(patchCell(rows, visible[index].row_id, column, value.data ?? '')); setError(''); report(t('{id} 수정 · 메모리 반영', { id: visible[index].row_id })); }
          catch (problem) { setError((problem as Error).message); }
        }} onPaste={(target, values) => { paste(target, values); return false; }} />
    </div>
    <section className="paste-panel"><h3>{t('범위 붙여넣기')}</h3><p>{t('탭으로 구분한 값을 첫 번째 표시 행부터 적용합니다. 오류가 있으면 전체를 반영하지 않습니다.')}</p>
      <textarea aria-label={t('TSV 붙여넣기')} value={tsv} onChange={event => setTsv(event.target.value)} spellCheck={false} />
      <button className="primary" onClick={() => paste([0, 0], parseTsv(tsv))}>{t('범위 검증·적용')}</button>
      {error && <p role="alert" className="error">{error}</p>}
    </section>
    <details><summary>{t('현재 행 값 확인')}</summary><table aria-label={t('현재 시트 데이터')}><thead><tr><th>ID</th><th>{t('코드')}</th><th>{t('이름')}</th><th>{t('체력')}</th></tr></thead><tbody>{visible.map(row => <tr key={row.row_id}><td>{row.row_id}</td><td>{row.code}</td><td>{row.name}</td><td>{row.hp}</td></tr>)}</tbody></table></details>
  </>;
}

type BeautifulWorkspaceProps = {
  tab: 'document' | 'sheet';
  setTab: (tab: 'document' | 'sheet') => void;
  document: Document | null;
  selected: string | null;
  setSelected: (id: string) => void;
  block: Block | undefined;
  apply: (body: string) => Promise<void>;
  reportDirty: (dirty: boolean) => void;
  editorDirty: boolean;
  diagnostics: Diagnostics | null;
  status: string;
  error: string;
  applied: number;
  rows: Row[];
  setRows: (rows: Row[]) => void;
  report: (message: string) => void;
};

function BeautifulWorkspace({ tab, setTab, document, selected, setSelected, block, apply, reportDirty, editorDirty, diagnostics, status, error, applied, rows, setRows, report }: BeautifulWorkspaceProps) {
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const blocks = document?.blocks.filter(item => item.id) ?? [];
  return <div className={`bui-workspace${sidebarOpen ? '' : ' bui-sidebar-closed'}`}>
    <header className="bui-topbar">
      <div className="bui-identity"><BrandTitle /></div>
      <div className="bui-top-center"><span className="bui-project-dot" />{t('안개숲 탐험')} <span className="bui-top-divider">/</span> <strong>{tab === 'document' ? t('기획 문서') : t('몬스터 비교표')}</strong></div>
      <div className="bui-top-actions"><span className="bui-private-badge">{t('예제 미리보기')}</span><a href="/lab" aria-disabled={editorDirty} onClick={event => { if (editorDirty) event.preventDefault(); }}>{t('기존 시안 보기')}</a></div>
    </header>
    <div className="bui-layout">
      <aside className="bui-sidebar" aria-label={t('Beautiful UI 자료 탐색')}>
        <div className="bui-sidebar-head"><span>WORKSPACE</span><button aria-label={sidebarOpen ? t('탐색 패널 접기') : t('탐색 패널 펼치기')} aria-expanded={sidebarOpen} onClick={() => setSidebarOpen(!sidebarOpen)}>{sidebarOpen ? '‹' : '›'}</button></div>
        <div className="bui-sidebar-content">
          <div className="bui-project-card"><span className="bui-project-symbol"><LabIcon name="folder" size={19} /></span><span><strong>{t('안개숲 탐험')}</strong><small>{t('가상 예제 프로젝트')}</small></span></div>
          <div className="bui-nav-label">LIBRARY <span>02</span></div>
          <nav aria-label={t('Beautiful UI 작업 영역')}>
            <button className={tab === 'document' ? 'active' : ''} disabled={editorDirty && tab !== 'document'} aria-current={tab === 'document' ? 'page' : undefined} onClick={() => setTab('document')}><LabIcon name="document" size={17} /><span>{t('기획 문서')}</span><small>01</small></button>
            <button className={tab === 'sheet' ? 'active' : ''} disabled={editorDirty && tab !== 'sheet'} aria-current={tab === 'sheet' ? 'page' : undefined} onClick={() => setTab('sheet')}><LabIcon name="grid" size={17} /><span>{t('몬스터 시트')}</span><small>03</small></button>
          </nav>
          <div className="bui-sidebar-spacer" />
          <div className="bui-sidebar-note"><LabIcon name="shield" size={18} /><div><strong>{t('안전한 실험 공간')}</strong><span>{t('변경은 브라우저 메모리에만 남습니다.')}</span></div></div>
        </div>
      </aside>
      <main className="bui-main">
        <div className="bui-main-head"><div><span className="bui-eyebrow">DESIGN WORKSPACE <span>·</span> M0 PREVIEW</span><h1>{tab === 'document' ? String(document?.metadata.title ?? t('기획 문서')) : t('몬스터 비교표')}</h1><p>{tab === 'document' ? String(document?.metadata.summary ?? t('예제 문서를 불러오는 중입니다.')) : t('가상 예제의 몬스터 데이터를 비교하고 메모리에서 편집합니다.')}</p></div><span className="bui-memory-pill"><LabIcon name="clock" size={15} />{t('메모리 변경')}</span></div>
        <div className="bui-context-row" aria-label={t('현재 작업 문맥')}>
          <div className="bui-context-card"><span><LabIcon name="folder" size={16} />{t('프로젝트')}</span><strong>{t('안개숲 탐험')}</strong><small>{t('가상 예제')}</small></div>
          <div className="bui-context-card"><span><LabIcon name={tab === 'document' ? 'document' : 'grid'} size={16} />{t('열린 자료')}</span><strong>{tab === 'document' ? t('기획 문서') : t('몬스터 시트')}</strong><small>{tab === 'document' ? t('{n}개 블록', { n: blocks.length }) : t('{n}개 행', { n: rows.length })}</small></div>
          <div className="bui-context-card"><span><LabIcon name="check" size={16} />{t('검증 결과')}</span><strong>{t('{n}회 적용', { n: applied })}</strong><small>{t('영구 저장 전')}</small></div>
        </div>
        <div className="bui-mode-tabs" role="group" aria-label={t('자료 종류')}><button aria-pressed={tab === 'document'} disabled={editorDirty && tab !== 'document'} onClick={() => setTab('document')}>{t('문서 편집')}</button><button aria-pressed={tab === 'sheet'} disabled={editorDirty && tab !== 'sheet'} onClick={() => setTab('sheet')}>{t('데이터 시트')}</button></div>
        {error && <div className="error" role="alert">{error}</div>}
        {editorDirty && <p className="bui-dirty-note">{t('다른 자료로 이동하려면 편집을 적용하거나 되돌려 주세요.')}</p>}
        {tab === 'document' ? <section className="bui-paper" aria-label={t('예제 기획 문서')}>
          <div className="bui-paper-head"><div><span className="bui-eyebrow">DOCUMENT / EXAMPLE</span><h2>{t('문서 블록 편집')}</h2><p>{t('선택한 블록만 검증해 메모리에 반영합니다. 참조와 미지원 구문은 보존합니다.')}</p></div><span className="bui-draft-tag">{t('가상 자료')}</span></div>
          {!document && !error && <p role="status">{t('원문을 불러오는 중입니다…')}</p>}
          <div className="bui-block-list" aria-label={t('문서 블록')}>{blocks.map(item => <button key={item.id} disabled={editorDirty && selected !== item.id} aria-pressed={selected === item.id} onClick={() => setSelected(item.id!)}><span className="bui-block-icon"><LabIcon name={item.editable ? 'document' : 'shield'} size={15} /></span><span><strong>{item.kind.includes('media') ? t('미디어 참조') : item.kind.includes('sheet') ? t('시트 참조') : item.editable ? t('텍스트 블록') : t('원문 보존')}</strong><small>{item.id}</small></span><span className="bui-block-arrow">↗</span></button>)}</div>
          {block && (block.editable ? <ProseEditor key={block.id} block={block} apply={apply} reportDirty={reportDirty} /> : <div className="raw-block"><h3>{block.kind.includes('media') ? t('미디어 설명과 참조') : t('원문 보존 블록')}</h3><p>{t('이 블록은 읽기 전용으로 보존합니다.')}</p><pre>{block.body}</pre><code>{JSON.stringify(block.attrs)}</code></div>)}
          <details className="source"><summary>{t('현재 Markdown 원문')}</summary><pre data-testid="source">{document?.source}</pre></details>
        </section> : <section className="bui-paper" aria-label={t('예제 몬스터 시트')}><div className="bui-paper-head"><div><span className="bui-eyebrow">DATA SHEET / EXAMPLE</span><h2>{t('몬스터 데이터')}</h2><p>{t('정렬해도 행 ID를 기준으로 편집합니다.')}</p></div><span className="bui-draft-tag">{t('가상 자료')}</span></div><SheetLab report={report} rows={rows} setRows={setRows} /></section>}
      </main>
      <aside className="bui-assistant" aria-label={t('Beautiful UI 검증 패널')}>
        <div className="bui-assistant-head"><span className="bui-assistant-symbol"><LabIcon name="spark" size={19} /></span><span><strong>{t('기획 비서')}</strong><small>{t('현재 AI 연결 전')}</small></span><span className="bui-offline">{t('비활성')}</span></div>
        <div className="bui-assistant-body">
          <section className="bui-assistant-card"><span className="bui-card-kicker">CURRENT CONTEXT</span><h2>{t('지금 보고 있는 자료')}</h2><div className="bui-context-chips"><span><LabIcon name={tab === 'document' ? 'document' : 'grid'} size={14} />{tab === 'document' ? t('기획 문서') : t('몬스터 시트')}</span><span><LabIcon name="folder" size={14} />{t('안개숲 탐험')}</span></div><p>{t('AI 질문과 변경 제안은 아직 연결되지 않았습니다.')}</p></section>
          <section className="bui-activity"><span className="bui-card-kicker">WORKSPACE ACTIVITY</span><h2>{t('작업 상태')}</h2><div className="bui-activity-row"><span className={document ? 'bui-activity-check' : 'bui-activity-wait'}><LabIcon name={document ? 'check' : 'clock'} size={14} /></span><span><strong>{t('예제 자료')}</strong><small>{document ? t('문서 로드 완료') : t('자료를 불러오는 중')}</small></span></div><div className="bui-activity-row"><span className={applied ? 'bui-activity-check' : 'bui-activity-wait'}><LabIcon name={applied ? 'check' : 'clock'} size={14} /></span><span><strong>{t('편집 검증')}</strong><small role="status">{status}</small></span></div><div className="bui-activity-row"><span className="bui-activity-wait"><LabIcon name="clock" size={14} /></span><span><strong>{t('영구 저장')}</strong><small>{t('현재 미연결 · 새로고침 시 초기화')}</small></span></div></section>
          <details className="bui-environment"><summary>{t('실행 환경 확인')}</summary>{diagnostics ? <dl><dt>Python</dt><dd>{diagnostics.python}</dd><dt>SQLite FTS5</dt><dd>{diagnostics.fts5 ? t('사용 가능') : t('사용 불가')}</dd></dl> : <p>{t('진단 중…')}</p>}</details>
        </div>
        <div className="bui-prompt"><label htmlFor="bui-prompt-input">{t('AI 대화')}</label><div><textarea id="bui-prompt-input" disabled placeholder={t('AI 대화는 후속 단계에서 사용할 수 있습니다')} /><button disabled aria-label={t('AI 메시지 전송 불가')}>↗</button></div><small>{t('입력·첨부·답변 생성은 현재 비활성입니다.')}</small></div>
      </aside>
    </div>
  </div>;
}

export default function App() {
  const [tab, setTab] = useState<'document' | 'sheet'>('document');
  const [document, setDocument] = useState<Document | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [diagnostics, setDiagnostics] = useState<Diagnostics | null>(null);
  const [status, setStatus] = useState(t('예제를 불러오는 중'));
  const [error, setError] = useState('');
  const [applied, setApplied] = useState(0);
  const [editorDirty, setEditorDirty] = useState(false);
  const [rows, setRows] = useState<Row[]>(initialRows);
  const initialRowValues = useRef(JSON.stringify(rows));
  usePageRefreshGuard(editorDirty || applied > 0 || tab === 'sheet' || JSON.stringify(rows) !== initialRowValues.current);
  useEffect(() => {
    let active = true;
    async function load() {
      token = (await request<{ token: string }>('session')).token;
      const doc = await request<Document>('example');
      if (!active) return;
      setDocument(doc); setSelected(doc.blocks.find(block => block.editable)?.id ?? null);
      setStatus(t('예제 원문 준비 완료'));
      const diagnostic = await request<Diagnostics>('diagnostics');
      if (active) setDiagnostics(diagnostic);
    }
    void load().catch(problem => { if (active) setError(String(problem)); });
    return () => { active = false; };
  }, []);
  const block = document?.blocks.find(item => item.id === selected);
  async function apply(body: string) {
    if (!document || !block?.id) return;
    try {
      const next = await request<Document>('replace', { source: document.source, block_id: block.id, expected_digest: block.digest, body });
      setDocument(next); setError(''); setApplied(value => value + 1); setStatus(t('블록 변경 검증 완료 · 메모리 반영'));
    } catch (problem) { setError(String(problem)); throw problem; }
  }
  if (new URLSearchParams(window.location.search).get('design') === 'beautiful') return <BeautifulWorkspace tab={tab} setTab={setTab} document={document} selected={selected} setSelected={setSelected} block={block} apply={apply} reportDirty={setEditorDirty} editorDirty={editorDirty} diagnostics={diagnostics} status={status} error={error} applied={applied} rows={rows} setRows={setRows} report={setStatus} />;
  return <div className="workspace">
    <header className="lab-topbar">
      <div className="lab-brand"><BrandTitle /></div>
      <div className="lab-search-preview" aria-label={t('통합 검색은 후속 단계에서 제공')}><LabIcon name="search" size={17} /><span>{t('문서, 시트, 자료 검색')}</span><kbd>{t('준비 중')}</kbd></div>
      <div className="lab-top-actions"><span className="lab-phase">{t('M0 편집 검증')}</span></div>
    </header>
    <div className="lab-shell">
      <aside className="sidebar" aria-label={t('프로젝트 자료 탐색')}>
        <p className="sidebar-label">PROJECT</p>
        <div className="lab-project-picker"><span className="lab-project-icon"><LabIcon name="folder" size={19} /></span><span><strong>{t('안개숲 탐험')}</strong><small>{t('가상 예제 프로젝트')}</small></span></div>
        <div className="sidebar-section"><p className="sidebar-label">{t('자료 탐색')}</p><nav aria-label={t('작업 영역')}>
          <button aria-label={t('기획 문서')} aria-current={tab === 'document' ? 'page' : undefined} onClick={() => setTab('document')}><LabIcon name="document" size={17} /><span>{t('기획 문서')}</span><span className="nav-count" aria-hidden="true">01</span></button>
          <button aria-label={t('몬스터 시트')} disabled={editorDirty} aria-current={tab === 'sheet' ? 'page' : undefined} onClick={() => setTab('sheet')}><LabIcon name="grid" size={17} /><span>{t('몬스터 시트')}</span><span className="nav-count" aria-hidden="true">03</span></button>
        </nav></div>
        <div className="sidebar-reference"><p className="sidebar-label">{t('현재 자료')}</p><div><LabIcon name="document" size={15} /><span>{t('안개숲 탐험 — 가상 예제')}</span></div><div><LabIcon name="grid" size={15} /><span>{t('몬스터 비교표')}</span></div></div>
        <div className="sidebar-bottom"><LabIcon name="shield" size={17} /><span>{t('검증용 예제')}<br /><small>{t('변경은 메모리에만 반영')}</small></span></div>
      </aside>
      <div className="workspace-main">
        <div className="lab-tabstrip"><span className="lab-tab-home">{t('안개숲 탐험')}</span><span className="lab-tab-active"><LabIcon name={tab === 'document' ? 'document' : 'grid'} size={15} />{tab === 'document' ? t('기획 문서') : t('몬스터 시트')}</span></div>
        <div className="lab-contextbar"><span className="breadcrumb">{t('가상 예제')} <span>/</span> {tab === 'document' ? t('문서') : t('시트')}</span><span className="lab-context-status"><LabIcon name="clock" size={15} />{t('영구 저장 연결 전')}</span></div>
        <div className="notice"><LabIcon name="shield" size={16} /><span>{t('검증용 작업 공간입니다. 변경은 메모리에만 반영되며 새로고침하면 예제로 돌아갑니다.')}</span></div>
        <div className="content-layout"><main className="lab-main">
          {error && <div className="error" role="alert">{error}</div>}
          {tab === 'document' ? <>
            <div className="section-heading"><div><p className="eyebrow"><LabIcon name="document" size={15} />{t('기획 문서 · EXAMPLE')}</p><h1>{String(document?.metadata.title ?? t('문서 준비 중'))}</h1><p>{String(document?.metadata.summary ?? t('텍스트 블록을 선택해 직접 편집하세요.'))}</p></div><span className="tag">{t('초안 · 가상 자료')}</span></div>
            <div className="lab-document-meta"><span><LabIcon name="check" size={15} />{t('원문 보존 검증')}</span><span><LabIcon name="clock" size={15} />{t('메모리 변경만 가능')}</span></div>
            {!document && !error && <p role="status">{t('원문을 불러오는 중입니다…')}</p>}
            {editorDirty && <p className="muted">{t('다른 화면으로 이동하려면 현재 편집을 적용하거나 되돌려 주세요.')}</p>}
            <div className="lab-section-label"><span>{t('문서 블록')}</span><small>{t('선택한 블록만 편집할 수 있습니다')}</small></div>
            <div className="block-tabs" aria-label={t('문서 블록')}>{document?.blocks.filter(item => item.id).map(item => <button key={item.id} disabled={editorDirty && selected !== item.id} aria-pressed={selected === item.id} onClick={() => setSelected(item.id)}>{item.kind.includes('media') ? t('미디어 참조') : item.kind.includes('sheet') ? t('시트 참조') : item.editable ? t('텍스트 블록') : t('원문 보존')}<small>{item.id}</small></button>)}</div>
            {block && (block.editable ? <ProseEditor key={block.id} block={block} apply={apply} reportDirty={setEditorDirty} /> : <div className="raw-block"><h3>{block.kind.includes('media') ? t('미디어 설명과 참조') : t('원문 보존 블록')}</h3><p>{t('이 블록은 읽기 전용으로 보존합니다.')}</p><pre>{block.body}</pre><code>{JSON.stringify(block.attrs)}</code></div>)}
            <details className="source"><summary>{t('현재 Markdown 원문')}</summary><pre data-testid="source">{document?.source}</pre></details>
          </> : <SheetLab report={setStatus} rows={rows} setRows={setRows} />}
        </main><aside className="inspector" aria-label={t('AI와 검증 상태')}>
          <div className="assistant-heading"><span className="assistant-mark"><LabIcon name="spark" size={19} /></span><div><h2>{t('AI 기획 비서')}</h2><small>{t('M0에서는 실행하지 않습니다')}</small></div><span className="assistant-offline">{t('비활성')}</span></div>
          <div className="assistant-intro"><span className="assistant-intro-icon"><LabIcon name="spark" size={18} /></span><strong>{t('기획 자료를 함께 살펴볼 준비 중')}</strong><p>{t('향후 이곳에서 문서와 시트에 대한 질문을 하고, 근거와 변경안을 확인할 수 있습니다.')}</p><div className="assistant-context"><span><LabIcon name="document" size={14} />{t('현재 문서')}</span><span><LabIcon name="grid" size={14} />{t('몬스터 시트')}</span></div></div>
          <div className="lab-assistant-message"><LabIcon name="shield" size={16} /><p>{t('실제 AI 연결 전이므로 이 화면에서는 답변을 생성하거나 기획 원본을 변경하지 않습니다.')}</p></div>
          <div className="lab-assistant-composer"><textarea aria-label={t('AI 입력은 현재 사용할 수 없습니다')} disabled placeholder={t('AI 대화는 후속 단계에서 제공됩니다')} /><small>{t('입력과 첨부는 아직 연결되지 않았습니다.')}</small></div>
          <section className="lab-inspector-section"><h3>{t('검증 상태')}</h3><div className="status-card"><span className="status-label">{t('현재 결과')}</span><p role="status">{status}</p><small data-testid="applied-count">{t('블록 적용 {n}회', { n: applied })}</small></div></section>
          <details className="lab-diagnostics" open><summary>{t('실행 환경과 보존 기준')}</summary>{diagnostics ? <dl><dt>Python</dt><dd>{diagnostics.python}</dd><dt>SQLite FTS5</dt><dd>{diagnostics.fts5 ? t('사용 가능') : t('사용 불가')}</dd><dt>{t('AI 실행')}</dt><dd>{t('격리 검증 전 차단')}</dd></dl> : <p className="muted">{t('진단 중…')}</p>}<ul><li>{t('선택한 블록만 변경')}</li><li>{t('미디어·시트 참조 유지')}</li><li>{t('지원하지 않는 구문은 원문 보존')}</li></ul><p className="inspector-note">{t('파일 저장·Git 기록·원격 동기화는 연결되지 않았습니다.')}</p></details>
        </aside></div>
      </div>
    </div>
  </div>;
}

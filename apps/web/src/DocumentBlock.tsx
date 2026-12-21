import { createElement, Fragment, useMemo, type MouseEvent, type ReactNode } from 'react';
import { marked, type MarkedListItem, type MarkedToken } from 'marked';
import { isComposing } from './editor';
import { decodeMarkedEntities, isEditableDocumentBlock, isSafeDocumentLink, resolveInternalDocumentLink } from './documentBlock';
import { ChromeIcon } from './WorkspaceChrome';
import type { Block } from './types';
import { unknownDirectiveKind } from './mediaLayout';
import { t } from './i18n';

export type DocumentLinkContext = {
  projectId: string;
  onNavigate?: (event: MouseEvent<HTMLAnchorElement>, href: string) => void;
};

function isExternalLink(href: string): boolean {
  return /^(?:https?|mailto):/i.test(href);
}

function renderInlineTokens(tokens: MarkedToken[] | undefined, prefix: string, linkContext?: DocumentLinkContext): ReactNode[] {
  if (!tokens?.length) return [];
  return tokens.map((token, index) => {
    const key = `${prefix}-${index}`;
    switch (token.type) {
      case 'text': {
        const nested = 'tokens' in token ? token.tokens : undefined;
        if (nested?.length) return <Fragment key={key}>{renderInlineTokens(nested, key, linkContext)}</Fragment>;
        return <Fragment key={key}>{decodeMarkedEntities(token.text ?? token.raw)}</Fragment>;
      }
      case 'strong':
        return <strong key={key}>{renderInlineTokens(token.tokens, key, linkContext)}</strong>;
      case 'em':
        return <em key={key}>{renderInlineTokens(token.tokens, key, linkContext)}</em>;
      case 'del':
        return <del key={key}>{renderInlineTokens(token.tokens, key, linkContext)}</del>;
      case 'codespan':
        return <code key={key}>{decodeMarkedEntities(token.text ?? '')}</code>;
      case 'br':
        return <br key={key} />;
      case 'escape':
        return <Fragment key={key}>{decodeMarkedEntities(token.text ?? token.raw)}</Fragment>;
      case 'link': {
        const href = 'href' in token && typeof token.href === 'string' ? token.href : '';
        const children = token.tokens?.length ? renderInlineTokens(token.tokens, key, linkContext) : decodeMarkedEntities(token.text ?? token.raw);
        if (!isSafeDocumentLink(href)) return <Fragment key={key}>{children}</Fragment>;
        const resolved = linkContext ? resolveInternalDocumentLink(href, linkContext.projectId) : null;
        const targetHref = resolved ?? href;
        const external = !resolved && isExternalLink(targetHref);
        const appInternal = resolved !== null || targetHref.startsWith('/p/');
        const title = 'title' in token && typeof token.title === 'string' ? token.title : undefined;
        return <a key={key} href={targetHref} title={title} target={external ? '_blank' : undefined} rel={external ? 'noopener noreferrer nofollow' : undefined} onClick={appInternal && linkContext?.onNavigate ? event => linkContext.onNavigate?.(event, targetHref) : undefined}>{children}</a>;
      }
      case 'image':
      case 'html':
        return <Fragment key={key}>{token.raw}</Fragment>;
      default:
        return <Fragment key={key}>{token.raw}</Fragment>;
    }
  });
}

function renderListItem(item: MarkedListItem, key: string, linkContext?: DocumentLinkContext): ReactNode {
  const prefix = item.task ? (item.checked ? '[x] ' : '[ ] ') : null;
  const children = item.tokens.map((token, index) => {
    const tokenKey = `${key}-${index}`;
    if (token.type === 'text') {
      const nested = 'tokens' in token ? token.tokens : undefined;
      return <Fragment key={tokenKey}>{nested?.length ? renderInlineTokens(nested, tokenKey, linkContext) : decodeMarkedEntities(token.text ?? token.raw)}</Fragment>;
    }
    return renderBlockToken(token, tokenKey, linkContext);
  });
  return <li key={key}>{prefix}{children}</li>;
}

function renderBlockToken(token: MarkedToken, key: string, linkContext?: DocumentLinkContext): ReactNode {
  switch (token.type) {
    case 'space':
    case 'def':
      return null;
    case 'heading': {
      const depth = 'depth' in token && typeof token.depth === 'number' ? Math.min(6, Math.max(1, token.depth)) : 2;
      const tag = `h${depth}` as 'h1' | 'h2' | 'h3' | 'h4' | 'h5' | 'h6';
      return createElement(tag, { key }, renderInlineTokens(token.tokens, key, linkContext));
    }
    case 'paragraph':
      return <p key={key}>{renderInlineTokens(token.tokens, key, linkContext)}</p>;
    case 'blockquote':
      return <blockquote key={key}>{renderBlockTokens(token.tokens, key, linkContext)}</blockquote>;
    case 'code': {
      const lang = 'lang' in token && typeof token.lang === 'string' && token.lang.trim() ? token.lang.trim().split(/\s+/)[0] : undefined;
      return <pre key={key}><code className={lang ? `language-${lang}` : undefined}>{token.text ?? ''}</code></pre>;
    }
    case 'hr':
      return <hr key={key} />;
    case 'list': {
      const items = 'items' in token && Array.isArray(token.items) ? token.items as MarkedListItem[] : [];
      const ordered = 'ordered' in token && token.ordered === true;
      const start = 'start' in token && typeof token.start === 'number' && token.start !== 1 ? token.start : undefined;
      const rendered = items.map((item, index) => renderListItem(item, `${key}-li-${index}`, linkContext));
      return ordered ? <ol key={key} start={start}>{rendered}</ol> : <ul key={key}>{rendered}</ul>;
    }
    case 'table': {
      const table = token as Extract<MarkedToken, { type: 'table' }>;
      return <div className="document-block-table-wrap" key={key}><table aria-label={t('문서 표')}><thead><tr>{table.header.map((cell, column) => {
        const align = table.align[column] ?? undefined;
        return <th scope="col" key={column} style={align ? { textAlign: align } : undefined}>{renderInlineTokens(cell.tokens, `${key}-th-${column}`, linkContext)}</th>;
      })}</tr></thead><tbody>{table.rows.map((row, rowIndex) => <tr key={rowIndex}>{row.map((cell, column) => {
        const align = table.align[column] ?? undefined;
        return <td key={column} style={align ? { textAlign: align } : undefined}>{renderInlineTokens(cell.tokens, `${key}-td-${rowIndex}-${column}`, linkContext)}</td>;
      })}</tr>)}</tbody></table></div>;
    }
    case 'html':
      return <p key={key}>{token.raw}</p>;
    case 'text': {
      const nested = 'tokens' in token ? token.tokens : undefined;
      return <p key={key}>{nested?.length ? renderInlineTokens(nested, key, linkContext) : decodeMarkedEntities(token.text ?? token.raw)}</p>;
    }
    default:
      return <p key={key}>{token.raw}</p>;
  }
}

function renderBlockTokens(tokens: MarkedToken[] | undefined, prefix: string, linkContext?: DocumentLinkContext): ReactNode[] {
  if (!tokens?.length) return [];
  return tokens.map((token, index) => renderBlockToken(token, `${prefix}-${index}`, linkContext));
}

function DocumentBlockMarkdown({ body, linkContext }: { body: string; linkContext?: DocumentLinkContext }) {
  // Build the element tree only when the body or link context changes, not on every parent render.
  const rendered = useMemo(() => renderBlockTokens(marked.lexer(body, { gfm: true, breaks: true }), 'md', linkContext), [body, linkContext]);
  return <div className="document-block-prose">{rendered}</div>;
}

export type DocumentBlockViewProps = {
  block: Block;
  onEdit?: () => void;
  disabled?: boolean;
  linkContext?: DocumentLinkContext;
};

export function DocumentBlockEditButton({ onEdit, disabled, title = t('블록 편집') }: {
  onEdit: () => void; disabled?: boolean; title?: string;
}) {
  return <button type="button" className="document-block-edit document-block-edit-icon"
    aria-label={t('블록 편집')} title={title} disabled={disabled} onClick={onEdit}>
    <ChromeIcon name="pen" size={16} />
  </button>;
}

export function DocumentBlockView({ block, onEdit, disabled = false, linkContext }: DocumentBlockViewProps) {
  const editable = isEditableDocumentBlock(block);
  const canEdit = editable && Boolean(onEdit) && !disabled;
  const title = block.kind === 'gd-media' ? t('미디어 설명과 참조') : block.kind === 'gd-sheet' ? t('시트 참조') : t('원문 보존');
  return <div className={`document-block-view${editable ? '' : ' document-block-raw'}`} data-block-id={block.id ?? undefined}
    tabIndex={canEdit ? 0 : undefined} onDoubleClick={() => { if (canEdit) onEdit?.(); }}
    onKeyDown={event => {
      if (canEdit && event.key === 'F2' && !isComposing(event.nativeEvent)) { event.preventDefault(); onEdit?.(); }
    }}>
    {editable ? <DocumentBlockMarkdown body={block.body} linkContext={linkContext} /> : <div className="raw-block">
      {(block.id || block.kind !== 'unsupported/raw') && <p className="muted">{t('{title} · 읽기 전용', { title })}</p>}
      {unknownDirectiveKind(block) && <p className="doc-warning" role="note">{t('이 버전이 모르는 {kind} 속성이나 값이 있어 원문 그대로 보존했습니다. 앱을 업데이트하면 보일 수 있습니다.', { kind: unknownDirectiveKind(block) === 'media' ? t('미디어') : t('시트') })}</p>}
      <pre>{block.body}</pre>
      {Object.keys(block.attrs).length > 0 && <code>{JSON.stringify(block.attrs)}</code>}
    </div>}
    {editable && onEdit && <DocumentBlockEditButton title={t('이 블록부터 문서 편집')} disabled={disabled} onEdit={onEdit} />}
  </div>;
}

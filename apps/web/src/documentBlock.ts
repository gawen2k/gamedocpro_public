import type { Block } from './types';

const internalIdPattern = /^[a-z]+_[A-Za-z0-9][A-Za-z0-9_-]*$/;

function validPrefixedId(value: string, prefix: string): boolean {
  return internalIdPattern.test(value) && value.startsWith(`${prefix}_`);
}

export type ParsedInternalLink = (
  | { kind: 'doc'; id: string; blockId?: string }
  | { kind: 'sheet'; id: string; rowId?: string; columnId?: string }
  | { kind: 'asset'; id: string }
  | { kind: 'view'; id: string }
) & {
  /** Set only by `gd://project/<project_id>/…`, a link to another project (ADR 0127). */
  projectId?: string;
};

/** Parse environment-independent GameDocPro links (`gd://…` and `doc:<id>(#<blk>)?`, ADR 0125). */
export function parseInternalDocumentLink(value: string): ParsedInternalLink | null {
  if (!value || /[\u0000-\u0020\u007f-\u009f\\]/.test(value)) return null;
  if (value.startsWith('doc:')) {
    const rest = value.slice(4);
    const hash = rest.indexOf('#');
    const docId = hash >= 0 ? rest.slice(0, hash) : rest;
    const blockId = hash >= 0 ? rest.slice(hash + 1) : '';
    if (!validPrefixedId(docId, 'doc')) return null;
    if (hash >= 0) {
      if (!validPrefixedId(blockId, 'blk')) return null;
      return { kind: 'doc', id: docId, blockId };
    }
    return { kind: 'doc', id: docId };
  }
  if (!value.startsWith('gd://')) return null;
  const owned = /^gd:\/\/project\/([^/?#]+)\/(?!project\/)(.+)$/.exec(value);
  if (owned) {
    const target = validPrefixedId(owned[1], 'proj') ? parseInternalDocumentLink(`gd://${owned[2]}`) : null;
    return target && { ...target, projectId: owned[1] };
  }
  const rest = value.slice(5);
  const slash = rest.indexOf('/');
  if (slash <= 0) return null;
  const section = rest.slice(0, slash);
  const tail = rest.slice(slash + 1);
  const hash = tail.indexOf('#');
  const beforeHash = hash >= 0 ? tail.slice(0, hash) : tail;
  const fragment = hash >= 0 ? tail.slice(hash + 1) : '';
  const question = beforeHash.indexOf('?');
  const resourceId = question >= 0 ? beforeHash.slice(0, question) : beforeHash;
  const query = question >= 0 ? beforeHash.slice(question + 1) : '';
  if (!resourceId || resourceId.includes('/')) return null;
  if (section === 'doc') {
    if (query || !validPrefixedId(resourceId, 'doc')) return null;
    if (hash >= 0) {
      if (!validPrefixedId(fragment, 'blk')) return null;
      return { kind: 'doc', id: resourceId, blockId: fragment };
    }
    return { kind: 'doc', id: resourceId };
  }
  if (hash >= 0) return null;
  if (section === 'sheet') {
    if (!validPrefixedId(resourceId, 'sheet')) return null;
    if (!query) return { kind: 'sheet', id: resourceId };
    const params = new URLSearchParams(query);
    for (const key of params.keys()) {
      if (key !== 'row' && key !== 'col') return null;
    }
    const rows = params.getAll('row');
    const cols = params.getAll('col');
    if (rows.length > 1 || cols.length > 1) return null;
    const rowId = rows[0];
    const columnId = cols[0];
    if (!rowId) return columnId ? null : { kind: 'sheet', id: resourceId };
    if (!validPrefixedId(rowId, 'row') || (columnId && !validPrefixedId(columnId, 'col'))) return null;
    return { kind: 'sheet', id: resourceId, rowId, ...(columnId ? { columnId } : {}) };
  }
  if (query) return null;
  if (section === 'asset' && validPrefixedId(resourceId, 'asset')) return { kind: 'asset', id: resourceId };
  if (section === 'view' && validPrefixedId(resourceId, 'view')) return { kind: 'view', id: resourceId };
  return null;
}

const query = (params: URLSearchParams) => { const text = params.toString(); return text && `?${text}`; };

export function resolveInternalDocumentLink(
  value: string,
  projectId: string,
): string | null {
  const parsed = parseInternalDocumentLink(value);
  if (!parsed) return null;
  const params = new URLSearchParams();
  const project = parsed.projectId ?? projectId;
  if (parsed.kind === 'doc') {
    if (parsed.blockId) params.set('block', parsed.blockId);
    return `/p/${project}/docs/${parsed.id}${query(params)}`;
  }
  if (parsed.kind === 'sheet') {
    if (parsed.rowId) params.set('row', parsed.rowId);
    if (parsed.columnId) params.set('col', parsed.columnId);
    return `/p/${project}/sheets/${parsed.id}${query(params)}`;
  }
  if (parsed.kind === 'asset') return `/p/${project}/assets/${parsed.id}`;
  return `/p/${project}/views/${parsed.id}`;
}

export function isSafeDocumentLink(value: string): boolean {
  if (!value || /[\u0000-\u0020\u007f-\u009f\\]/.test(value) || value.startsWith('//')) return false;
  if (parseInternalDocumentLink(value) !== null) return true;
  const scheme = /^([a-z][a-z0-9+.-]*):/i.exec(value)?.[1].toLowerCase();
  if (!scheme) return true;
  if (!['http', 'https', 'mailto'].includes(scheme)) return false;
  try {
    const url = new URL(value);
    return scheme === 'mailto' ? url.pathname.length > 0 : Boolean(url.hostname);
  } catch { return false; }
}

// Strip single-line CommonMark inline code spans so literal code samples such as
// `<HP>` or `<script>` do not trip raw-HTML detection outside fenced code blocks.
export function stripInlineCode(line: string): string {
  let result = '';
  let index = 0;
  while (index < line.length) {
    if (line[index] !== '`') {
      result += line[index];
      index++;
      continue;
    }
    let end = index;
    while (end < line.length && line[end] === '`') end++;
    const ticks = line.slice(index, end);
    let close = end;
    let matched = -1;
    while (close < line.length) {
      const next = line.indexOf('`', close);
      if (next < 0) break;
      let runEnd = next;
      while (runEnd < line.length && line[runEnd] === '`') runEnd++;
      if (runEnd - next === ticks.length) { matched = runEnd; break; }
      close = runEnd;
    }
    if (matched >= 0) {
      result += ' '.repeat(matched - index);
      index = matched;
    } else {
      result += ticks;
      index = end;
    }
  }
  return result;
}

const rawHtmlPattern = /<(?:!|\?|\/[A-Za-z]|[A-Za-z][A-Za-z0-9-]*(?:\s[^>\r\n]*=|[\s/]*>)|(?:[A-Za-z][A-Za-z0-9+.-]*:[^\s<>]*|[^\s<>@]+@[^\s<>@]+)>)|^\s*<[A-Za-z][A-Za-z0-9-]*\s*$/;

// HTML inside fenced or inline code samples stays text. Raw HTML tags, comments,
// declarations and angle-bracket autolinks elsewhere never reach editable prose.
export function hasRawDocumentHtml(body: string): boolean {
  let fence: { character: string; length: number } | null = null;
  for (const line of body.split(/\r?\n/)) {
    const marker = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line);
    if (fence) {
      if (marker && marker[1][0] === fence.character && marker[1].length >= fence.length && !marker[2].trim()) fence = null;
      continue;
    }
    if (marker && !(marker[1][0] === '`' && marker[2].includes('`'))) {
      fence = { character: marker[1][0], length: marker[1].length };
      continue;
    }
    if (rawHtmlPattern.test(stripInlineCode(line))) return true;
  }
  return false;
}

const markedEntityMap: Record<string, string> = {
  quot: '"',
  '#39': "'",
  lt: '<',
  gt: '>',
  amp: '&',
};

export function decodeMarkedEntities(value: string): string {
  return value.replace(/&(quot|#39|lt|gt|amp);/g, (_match, entity: string) => markedEntityMap[entity] ?? _match);
}

export function isEditableDocumentBlock(block: Block): boolean {
  if (block.kind !== 'gd-block' || !block.editable || block.id === null) return false;
  return block.attrs?.mode === 'loose' || !hasRawDocumentHtml(block.body);
}

export type DocumentBodySection = { kind: 'source'; body: string } | { kind: 'table'; headers: string[]; rows: string[][] };

function tableCells(line: string): string[] {
  let text = line.trim();
  const unescaped = (position: number) => {
    let backslashes = 0;
    for (let index = position - 1; index >= 0 && text[index] === '\\'; index--) backslashes++;
    return backslashes % 2 === 0;
  };
  if (text.startsWith('|')) text = text.slice(1);
  if (text.endsWith('|') && unescaped(text.length - 1)) text = text.slice(0, -1);
  const cells: string[] = [];
  let cell = '';
  for (let index = 0; index < text.length; index++) {
    if (text[index] === '|' && unescaped(index)) { cells.push(cell); cell = ''; }
    else cell += text[index];
  }
  cells.push(cell);
  return cells.map(value => value.trim().replace(/\\\|/g, '|'));
}

// Render only plain, rectangular Markdown tables. All remaining source is
// returned verbatim and displayed as text; no HTML parser or external media runs.
export function documentBodySections(body: string): DocumentBodySection[] {
  const lines = body.match(/[^\n]*\n|[^\n]+$/g) ?? [];
  const sections: DocumentBodySection[] = [];
  let source = '';
  let fence: { character: string; length: number } | null = null;
  for (let index = 0; index < lines.length; index++) {
    const line = lines[index];
    const marker = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line.trimEnd());
    if (fence) {
      if (marker && marker[1][0] === fence.character && marker[1].length >= fence.length && !marker[2].trim()) fence = null;
      source += line; continue;
    }
    if (marker && !(marker[1][0] === '`' && marker[2].includes('`'))) {
      fence = { character: marker[1][0], length: marker[1].length };
      source += line; continue;
    }
    const header = tableCells(line);
    const separator = index + 1 < lines.length ? tableCells(lines[index + 1]) : [];
    const table = !/^(?: {4,}|\t)/.test(line) && line.includes('|') && header.length > 0 && separator.length === header.length && separator.every(cell => /^:?-{3,}:?$/.test(cell));
    if (!table) { source += line; continue; }
    const rows: string[][] = [];
    let rowIndex = index + 2;
    let rectangular = true;
    while (rowIndex < lines.length && lines[rowIndex].trim() && lines[rowIndex].includes('|')) {
      const cells = tableCells(lines[rowIndex]);
      if (cells.length !== header.length || /^(?: {4,}|\t)/.test(lines[rowIndex])) { rectangular = false; break; }
      rows.push(cells); rowIndex++;
    }
    if (!rectangular) { source += line; continue; }
    if (source) { sections.push({ kind: 'source', body: source }); source = ''; }
    sections.push({ kind: 'table', headers: header, rows });
    index = rowIndex - 1;
  }
  if (source) sections.push({ kind: 'source', body: source });
  return sections;
}

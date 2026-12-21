import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join, relative } from 'node:path';
import { parseAst } from 'rolldown/parseAst';
import { describe, expect, it } from 'vitest';
import { englishCatalog } from './index';

// Guards the Korean-source / English-catalog scheme:
//  - no Korean literal in UI code unless it is the first argument of t('…') (or the line is marked `i18n-ignore`),
//  - every t('…') key has an English entry whose placeholders match and which contains no Hangul.
const hangul = /[\u1100-\u11ff\u3130-\u318f\uac00-\ud7a3]/;
const srcRoot = join(__dirname, '..');

function sourceFiles(dir: string): string[] {
  return readdirSync(dir).flatMap(name => {
    const full = join(dir, name);
    if (statSync(full).isDirectory()) return name === 'i18n' || name === 'assets' ? [] : sourceFiles(full);
    return /\.(ts|tsx)$/.test(name) && !/\.test(Fixtures)?\.tsx?$/.test(name) && !name.endsWith('.d.ts') ? [full] : [];
  });
}

const placeholders = (text: string) => [...text.matchAll(/\{(\w+)(?:\|[^|}]*\|[^}]*)?\}/g)].map(match => match[1]).sort();
const keyPlaceholders = (text: string) => [...text.matchAll(/\{(\w+)\}/g)].map(match => match[1]).sort();

type Node = { type: string; start: number; end: number; [key: string]: unknown };
const isNode = (value: unknown): value is Node => !!value && typeof value === 'object' && typeof (value as Node).type === 'string';

function scan(file: string) {
  const text = readFileSync(file, 'utf8');
  const lines = text.split('\n');
  const lineOf = (offset: number) => text.slice(0, offset).split('\n').length; // 1-based
  const ignored = (offset: number) => { const line = lineOf(offset); return /i18n-ignore/.test(lines[line - 1] ?? '') || /i18n-ignore/.test(lines[line - 2] ?? ''); };
  const loose: string[] = []; const keys: string[] = []; const contextual = (call: Node, source: string) => { const context = (call.arguments as Node[])[2]; return context && context.type === 'Literal' && typeof context.value === 'string' ? `${source}\u0004${context.value}` : source; };
  const isTranslateCall = (node: Node | undefined): node is Node => !!node && node.type === 'CallExpression' && (node.callee as Node).type === 'Identifier' && (node.callee as { name: string }).name === 't';
  const report = (node: Node, value: string) => { if (!ignored(node.start)) loose.push(`${relative(srcRoot, file)}:${lineOf(node.start)}: ${value.trim().slice(0, 60)}`); };
  const visit = (node: Node, parent?: Node, grand?: Node) => {
    if (node.type === 'Literal' && typeof node.value === 'string' && hangul.test(node.value)) {
      if (isTranslateCall(parent) && (parent.arguments as Node[])[0] === node) keys.push(contextual(parent, node.value)); else report(node, node.value);
    } else if (node.type === 'JSXText' && hangul.test(String(node.value))) {
      report(node, String(node.value));
    } else if (node.type === 'TemplateElement') {
      const cooked = String((node.value as { cooked?: string }).cooked ?? '');
      if (hangul.test(cooked)) {
        if (parent && (parent.quasis as Node[]).length === 1 && isTranslateCall(grand) && (grand.arguments as Node[])[0] === parent) keys.push(contextual(grand, cooked)); else report(node, cooked);
      }
    }
    for (const value of Object.values(node)) {
      if (Array.isArray(value)) value.forEach(child => { if (isNode(child)) visit(child, node, parent); });
      else if (isNode(value)) visit(value, node, parent);
    }
  };
  visit(parseAst(text, { lang: file.endsWith('x') ? 'tsx' : 'ts' }) as unknown as Node);
  return { loose, keys };
}

describe('i18n coverage', () => {
  const results = sourceFiles(srcRoot).map(file => ({ file, ...scan(file) }));
  it('has no untranslated Korean text in UI code', () => {
    expect(results.flatMap(result => result.loose)).toEqual([]);
  });
  it('has an English entry for every t() key', () => {
    const missing = results.flatMap(result => result.keys.filter(key => !(key in englishCatalog)).map(key => `${relative(srcRoot, result.file)}: ${key}`));
    expect(missing).toEqual([]);
  });
  it('keeps English entries well-formed', () => {
    const problems: string[] = [];
    for (const [key, value] of Object.entries(englishCatalog)) {
      if (hangul.test(value)) problems.push(`Hangul in value: ${key}`);
      if (JSON.stringify(keyPlaceholders(key)) !== JSON.stringify([...new Set(placeholders(value))].sort()) && JSON.stringify(keyPlaceholders(key)) !== JSON.stringify(placeholders(value))) problems.push(`placeholder mismatch: ${key} -> ${value}`);
    }
    expect(problems).toEqual([]);
  });
});

import { describe, expect, it } from 'vitest';
import { marked, type MarkedToken } from 'marked';
import shared from '../../../tests/fixtures/markdown-headings.json';

// The server's get_document_outline reads headings with gdp.markdown_outline.markdown_headings. The same
// fixture checks that the web block viewer's lexer (DocumentBlock.tsx) draws exactly those headings.
type HeadingCase = { name: string; body: string; headings: [number, string, number][] };
const fixture = shared as unknown as { cases: HeadingCase[] };

describe('outline headings match the block viewer', () => {
  it.each(fixture.cases.map(item => [item.name, item] as const))('%s', (_name, item) => {
    const tokens = marked.lexer(item.body, { gfm: true, breaks: true });
    // The server trims each line of a heading's text; the viewer's inline renderer ignores that whitespace.
    const drawn = tokens.filter((token): token is Extract<MarkedToken, { type: 'heading' }> => token.type === 'heading')
      .map(token => [token.depth, token.text.split('\n').map((line: string) => line.trim()).join('\n')]);
    expect(drawn).toEqual(item.headings.map(([level, text]) => [level, text]));
  });
});

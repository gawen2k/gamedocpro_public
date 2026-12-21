declare module 'marked' {
  export interface MarkedLexerOptions {
    gfm?: boolean;
    breaks?: boolean;
  }

  export interface MarkedTableCell {
    text: string;
    tokens: MarkedToken[];
  }

  export type MarkedToken =
    | { type: 'space'; raw: string }
    | { type: 'code'; raw: string; lang?: string; text: string }
    | { type: 'heading'; raw: string; depth: number; text: string; tokens: MarkedToken[] }
    | { type: 'table'; raw: string; align: Array<'center' | 'left' | 'right' | null>; header: MarkedTableCell[]; rows: MarkedTableCell[][] }
    | { type: 'hr'; raw: string }
    | { type: 'blockquote'; raw: string; text: string; tokens: MarkedToken[] }
    | { type: 'list'; raw: string; ordered: boolean; start: number | ''; loose: boolean; items: MarkedListItem[] }
    | { type: 'html'; raw: string; text: string }
    | { type: 'paragraph'; raw: string; text: string; tokens: MarkedToken[] }
    | { type: 'text'; raw: string; text: string; tokens?: MarkedToken[] }
    | { type: 'def'; raw: string; tag: string; href: string; title: string }
    | { type: 'escape'; raw: string; text: string }
    | { type: 'link'; raw: string; href: string; title: string | null; text: string; tokens: MarkedToken[] }
    | { type: 'image'; raw: string; href: string; title: string | null; text: string }
    | { type: 'strong'; raw: string; text: string; tokens: MarkedToken[] }
    | { type: 'em'; raw: string; text: string; tokens: MarkedToken[] }
    | { type: 'codespan'; raw: string; text: string }
    | { type: 'br'; raw: string }
    | { type: 'del'; raw: string; text: string; tokens: MarkedToken[] }
    | { type: string; raw: string; text?: string; tokens?: MarkedToken[] };

  export interface MarkedListItem {
    type: 'list_item';
    raw: string;
    task: boolean;
    checked?: boolean;
    loose: boolean;
    text: string;
    tokens: MarkedToken[];
  }

  export const marked: {
    lexer(src: string, options?: MarkedLexerOptions): MarkedToken[];
  };
}

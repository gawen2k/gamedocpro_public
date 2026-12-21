export interface Block {
  id: string | null;
  kind: string;
  start: number;
  end: number;
  body: string;
  attrs: Record<string, string>;
  digest: string;
  editable: boolean;
}

export interface Document {
  source: string;
  digest: string;
  metadata: Record<string, unknown>;
  blocks: Block[];
}

export interface Row {
  row_id: string;
  name: string;
  hp: number;
  code: string;
}

export interface Diagnostics {
  phase: string;
  python: string;
  sqlite: string;
  fts5: boolean;
  cli: Record<string, unknown>;
}

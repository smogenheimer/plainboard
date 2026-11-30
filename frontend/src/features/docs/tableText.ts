// Markdown tables as text: finding the one at the cursor and writing one back. No React here, so it can be tested alone.
import remarkGfm from "remark-gfm";
import remarkParse from "remark-parse";
import { unified } from "unified";

export type Align = "" | "left" | "center" | "right";
export interface TableData {
  rows: string[][];
  align: Align[];
}
/** A Markdown table in a text: where it stands and what it holds. `source` is its text, `nth` of `total` says
 * which of the places with exactly that text it is, and `indent` is what its lines after the first begin with
 * (a table in a list item or a quote). */
export interface FoundTable extends TableData {
  start: number;
  end: number;
  source: string;
  nth: number;
  total: number;
  indent: string;
}

/** What the parser gives, as far as it is read here. */
interface Node {
  type: string;
  position?: { start: { offset?: number }; end: { offset?: number } };
  children?: Node[];
  align?: (string | null)[] | null;
}

// The same parser the page is shown with, so a table here is exactly what is a table there: where one ends,
// what a code block is, what belongs to a list item or a quote.
const parser = unified().use(remarkParse).use(remarkGfm);
const from = (n: Node) => n.position?.start.offset ?? 0;
const to = (n: Node) => n.position?.end.offset ?? 0;

// The cursor moves far more often than the text changes: the tables of the last text are kept.
let last: { value: string; tables: Node[] } | null = null;
function tablesOf(value: string): Node[] {
  if (last?.value === value) return last.tables;
  const tables: Node[] = [];
  const walk = (n: Node) => {
    if (n.type === "table") tables.push(n);
    else n.children?.forEach(walk);
  };
  // A text without a line that could be a delimiter row holds no table: no need to parse it. Whether such a
  // line makes a table is the parser's to say (one column needs no pipe).
  if (/^[ \t>]*[ \t:|-]*-[ \t:|-]*$/m.test(value)) walk(parser.parse(value) as Node);
  last = { value, tables };
  return tables;
}

/** Every place `source` stands in `value`. */
function places(value: string, source: string): number[] {
  const out: number[] = [];
  for (let at = value.indexOf(source); at !== -1; at = value.indexOf(source, at + 1)) out.push(at);
  return out;
}

/** The Markdown table the cursor at `pos` stands in, if any. */
export function findTable(value: string, pos: number): FoundTable | null {
  const lineStart = value.lastIndexOf("\n", pos - 1) + 1;
  const lineEnd = value.indexOf("\n", pos);
  // Anywhere on one of its lines counts, also in front of the first pipe of an indented row.
  const table = tablesOf(value).find((n) => from(n) <= (lineEnd === -1 ? value.length : lineEnd) && to(n) >= lineStart);
  if (!table) return null;
  const start = from(table);
  const end = to(table);
  // A cell as it is written, not as it is shown: `code` and **bold** stay what they are.
  const raw = (table.children ?? []).map((row) => (row.children ?? []).map((cell) => (cell.children?.length ? value.slice(from(cell.children[0]), to(cell.children[cell.children.length - 1])).replace(/\\\|/g, "|") : "")));
  const marks = table.align ?? [];
  const width = Math.max(marks.length, ...raw.map((r) => r.length));
  const rows = raw.map((r) => Array.from({ length: width }, (_, c) => r[c] ?? ""));
  const align = Array.from({ length: width }, (_, c): Align => (marks[c] === "left" || marks[c] === "center" || marks[c] === "right" ? (marks[c] as Align) : ""));
  const source = value.slice(start, end);
  const all = places(value, source);
  // What its lines after the first begin with, read off the delimiter row (every table has one): the
  // indentation of a list item or a footnote, the marker of a quote.
  const indent = /^[ \t>]*/.exec(source.split("\n")[1] ?? "")![0];
  return { rows, align, start, end, source, nth: all.indexOf(start), total: all.length, indent };
}

/** Where a table found earlier starts now. The text may have changed since (an upload that finished put its
 * link in). The table is the same one only while its text stands in as many places as before: then it is the
 * `nth` of them again. -1 when not, which means the table itself was changed and can no longer be told apart
 * from another one with the same text. */
export function tableStart(value: string, found: FoundTable): number {
  const all = places(value, found.source);
  return all.length === found.total ? all[found.nth] : -1;
}

/** A table's Markdown with every line after the first behind `indent`, so a table in a list item or a quote
 * stays in it (the first line stands where the table began). */
export function indented(markdown: string, indent: string): string {
  return indent ? markdown.replace(/\n/g, `\n${indent}`) : markdown;
}

/** Clean Markdown: pipes escaped, line breaks as spaces, columns padded, empty rows left out. */
export function tableMarkdown({ rows, align }: TableData): string {
  const clean = rows.map((r) => r.map((c) => c.replace(/\r?\n/g, " ").trim().replace(/\|/g, "\\|")));
  const kept = [clean[0], ...clean.slice(1).filter((r) => r.some((c) => c))];
  const widths = align.map((_, c) => Math.max(3, ...kept.map((r) => r[c].length)));
  const line = (r: string[]) => `| ${r.map((c, i) => (align[i] === "right" ? c.padStart(widths[i]) : align[i] === "center" ? c.padStart(Math.floor((widths[i] + c.length) / 2)).padEnd(widths[i]) : c.padEnd(widths[i]))).join(" | ")} |`;
  const sep = `| ${align.map((a, i) => (a === "center" ? `:${"-".repeat(widths[i] - 2)}:` : a === "right" ? `${"-".repeat(widths[i] - 1)}:` : a === "left" ? `:${"-".repeat(widths[i] - 1)}` : "-".repeat(widths[i]))).join(" | ")} |`;
  return [line(kept[0]), sep, ...kept.slice(1).map(line)].join("\n");
}

// Markdown tables as text: finding the one at the cursor and writing one back. No React here, so it can be tested alone.

export type Align = "" | "left" | "center" | "right";
export interface TableData {
  rows: string[][];
  align: Align[];
}
/** A Markdown table in a text: where it stands and what it holds. `source` is its text, `nth` of `total` says
 * which of the places with exactly that text it is, and `indent` is what stands before its header row (a table
 * inside a list item). */
export interface FoundTable extends TableData {
  start: number;
  end: number;
  source: string;
  nth: number;
  total: number;
  indent: string;
}

const SEPARATOR = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;
/** The line that opens or closes a fenced code block, also one in a list item or a quote (behind its marker or
 * indentation). A backtick fence takes no backtick after it: "```code```" is code within a line. */
const FENCE = /^(?:\s|>|[-*+]\s|\d{1,9}[.)]\s)*(~{3,}(.*)|`{3,}([^`]*))$/;
/** A line that starts another block and so ends a table: heading, quote, code fence, list item, rule. */
const BLOCK = /^ {0,3}(#{1,6}(\s|$)|>|```|~~~|[-*+]\s|\d{1,9}[.)]\s|([-*_][ \t]*){3,}$)/;

function cells(line: string): string[] {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|") && !s.endsWith("\\|")) s = s.slice(0, -1);
  return s.split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, "|"));
}

/** Every place `source` stands in `value`. */
function places(value: string, source: string): number[] {
  const out: number[] = [];
  for (let at = value.indexOf(source); at !== -1; at = value.indexOf(source, at + 1)) out.push(at);
  return out;
}

/** The Markdown table the cursor at `pos` stands in, if any. A table is a header row with a pipe, a delimiter
 * row with as many cells, and the lines after it up to a blank line or the start of another block; a body row
 * needs no pipe. What stands in a fenced code block is text, not a table. */
export function findTable(value: string, pos: number): FoundTable | null {
  const lines = value.split("\n");
  const starts: number[] = [];
  let at = 0;
  for (const l of lines) {
    starts.push(at);
    at += l.length + 1;
  }
  const i = starts.findLastIndex((s) => s <= pos);
  const isHeader = (n: number) => n + 1 < lines.length && lines[n].includes("|") && SEPARATOR.test(lines[n + 1]) && cells(lines[n]).length === cells(lines[n + 1]).length;
  let fence = "";
  for (let first = 0; first <= i; first++) {
    const mark = FENCE.exec(lines[first]);
    const ticks = mark ? /^(`+|~+)/.exec(mark[1])![0] : "";
    if (fence) {
      if (ticks[0] === fence[0] && ticks.length >= fence.length && !(mark![2] ?? mark![3]).trim()) fence = "";
      continue;
    }
    if (ticks) {
      fence = ticks;
      continue;
    }
    if (!isHeader(first)) continue;
    let last = first + 1;
    while (last + 1 < lines.length && lines[last + 1].trim() !== "" && !BLOCK.test(lines[last + 1])) last++;
    if (i > last) {
      first = last;
      continue;
    }
    const align: Align[] = cells(lines[first + 1]).map((c) => (c.startsWith(":") && c.endsWith(":") ? "center" : c.endsWith(":") ? "right" : c.startsWith(":") ? "left" : ""));
    const raw = [lines[first], ...lines.slice(first + 2, last + 1)].map(cells);
    const width = Math.max(align.length, ...raw.map((r) => r.length));
    const rows = raw.map((r) => Array.from({ length: width }, (_, c) => r[c] ?? ""));
    const start = starts[first];
    const end = starts[last] + lines[last].length;
    const source = value.slice(start, end);
    const all = places(value, source);
    return { rows, align: Array.from({ length: width }, (_, c) => align[c] ?? ""), start, end, source, nth: all.indexOf(start), total: all.length, indent: /^\s*/.exec(lines[first])![0] };
  }
  return null;
}

/** Where a table found earlier starts now. The text may have changed since (an upload that finished put its
 * link in). The table is the same one only while its text stands in as many places as before: then it is the
 * `nth` of them again. -1 when not, which means the table itself was changed and can no longer be told apart
 * from another one with the same text. */
export function tableStart(value: string, found: FoundTable): number {
  const all = places(value, found.source);
  return all.length === found.total ? all[found.nth] : -1;
}

/** A table's Markdown with every line behind `indent`, so a table in a list item stays in it. */
export function indented(markdown: string, indent: string): string {
  return indent ? markdown.replace(/^/gm, indent) : markdown;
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

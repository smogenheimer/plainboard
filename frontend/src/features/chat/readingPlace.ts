/** What one reads in the chat, and where it stands: the lines in view and the rows below them, each with
 * its distance from the end of the content. When something changes, the first of them that is still there
 * says how far the text moved. */
export interface Place {
  marks: { node: Node; fromEnd: number }[];
  /** The scroller's height: its lower edge is what the reversed scroller keeps in place. */
  height: number;
  /** The topmost line's row, to find the line again when another row takes that one's place (the live
   * answer becomes the stored message). */
  top: { row: Element; before: Element | null; rows: Set<Element>; path: number[]; text: string } | null;
}

const MEDIA = new Set(["IMG", "VIDEO", "SVG", "CANVAS"]);

function rectOf(node: Node): DOMRect {
  if (node instanceof Element) return node.getBoundingClientRect();
  const range = document.createRange();
  range.selectNodeContents(node);
  return range.getBoundingClientRect();
}

/** The lines of text between two heights. Pictures and diagrams are kept apart: they grow when they load,
 * so the text next to them says better where one is. A code block, or a box that scrolls by itself, counts as one. */
function collect(el: Element, top: number, bottom: number, lines: Node[], media: Node[]) {
  for (const node of el.childNodes) {
    if (node instanceof Text ? !node.data.trim() : !(node instanceof Element)) continue;
    const rect = rectOf(node);
    if (!rect.height || rect.bottom <= top) continue;
    if (rect.top >= bottom) return;
    if (node instanceof Text) lines.push(node);
    else if (node instanceof Element) {
      if (MEDIA.has(node.tagName.toUpperCase())) media.push(node);
      else if (node.tagName === "PRE" || (node.scrollHeight > node.clientHeight && /auto|scroll/.test(getComputedStyle(node).overflowY))) lines.push(node);
      else collect(node, top, bottom, lines, media);
    }
  }
}

export function takePlace(scroller: Element, content: Element): Place | null {
  const view = scroller.getBoundingClientRect();
  const all = Array.from(content.children).filter((row) => !row.hasAttribute("data-loading"));
  // The rows stand below one another: look for the first one in view by halves.
  let from = 0;
  let to = all.length;
  while (from < to) {
    const mid = (from + to) >> 1;
    if (all[mid].getBoundingClientRect().bottom > view.top) to = mid;
    else from = mid + 1;
  }
  const rows = all.slice(from);
  if (!rows.length) return null;
  const lines: Node[] = [];
  const media: Node[] = [];
  for (const row of rows) {
    if (row.getBoundingClientRect().top >= view.bottom) break;
    collect(row, view.top, view.bottom, lines, media);
  }
  const end = content.getBoundingClientRect().bottom;
  const marks = [...lines, ...media, ...rows.slice(1), rows[0]].map((node) => ({ node, fromEnd: end - rectOf(node).top }));
  const line = lines[0];
  const row = line && rows.find((r) => r.contains(line));
  if (!row) return { marks, height: scroller.clientHeight, top: null };
  const path: number[] = [];
  for (let node: Node = line; node !== row; node = node.parentNode!) path.unshift(Array.prototype.indexOf.call(node.parentNode!.childNodes, node));
  return { marks, height: scroller.clientHeight, top: { row, before: row.previousElementSibling, rows: new Set(rows), path, text: line.textContent ?? "" } };
}

/** The topmost line in the row that took its row's place, if it stands there again. */
function again({ row, before, rows, path, text }: NonNullable<Place["top"]>, content: Element): Node | null {
  if (row.isConnected || (before && !before.isConnected)) return null;
  const next = before ? before.nextElementSibling : content.firstElementChild;
  if (!next || rows.has(next)) return null;
  let node: Node | undefined = next;
  for (const index of path) node = node?.childNodes[index];
  return node?.textContent?.startsWith(text) ? node : null;
}

/** How far the text one reads has moved down from its place by what changed since, in pixels (up: negative). */
export function movedFrom(place: Place, scroller: Element, content: Element): number {
  const line = place.top && again(place.top, content);
  const mark = line ? { node: line, fromEnd: place.marks[0].fromEnd } : place.marks.find((m) => m.node.isConnected && rectOf(m.node).height > 0);
  if (!mark) return 0;
  const fromEnd = content.getBoundingClientRect().bottom - rectOf(mark.node).top;
  return scroller.clientHeight - place.height - (fromEnd - mark.fromEnd);
}

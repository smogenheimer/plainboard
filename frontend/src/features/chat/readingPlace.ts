/** How far the scroller stands from the end of its content. The scroller is a normal one, not a reversed one
 * (column-reverse), although that keeps the end in view by itself: when something comes in above while a scroll
 * is still going on, Chrome and WebKit add its height to the scroll of a reversed scroller, and the text is
 * suddenly thousands of pixels further up (#311). */
export const toEndOf = (el: Element) => el.scrollHeight - el.clientHeight - el.scrollTop;

/** What one reads in the chat, and where it stands: the lines in view and the rows below them, each with
 * its distance from the start of the content. When something changes, the first of them that is still there
 * says how far the text moved. */
export interface Place {
  marks: { node: Node; at: number }[];
  /** The topmost line's row, to find the line again when another row takes that one's place (the live
   * answer becomes the stored message). */
  top: { row: Element; before: Element | null; rows: Set<Element>; path: number[]; text: string } | null;
}

/** Of a line at the upper edge, so much has to show for it to be the one that is read. */
const SLIVER = 8;

const MEDIA = new Set(["IMG", "VIDEO", "SVG", "CANVAS"]);

function rectOf(node: Node): DOMRect {
  if (node instanceof Element) return node.getBoundingClientRect();
  const range = document.createRange();
  range.selectNodeContents(node);
  return range.getBoundingClientRect();
}

const standsAt = (node: Node, content: Element) => rectOf(node).top - content.getBoundingClientRect().top;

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
    collect(row, view.top + SLIVER, view.bottom, lines, media);
  }
  const marks = [...lines, ...media, ...rows.slice(1), rows[0]].map((node) => ({ node, at: standsAt(node, content) }));
  const line = lines[0];
  const row = line && rows.find((r) => r.contains(line));
  if (!row) return { marks, top: null };
  const path: number[] = [];
  for (let node: Node = line; node !== row; node = node.parentNode!) path.unshift(Array.prototype.indexOf.call(node.parentNode!.childNodes, node));
  return { marks, top: { row, before: row.previousElementSibling, rows: new Set(rows), path, text: line.textContent ?? "" } };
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
export function movedFrom(place: Place, content: Element): number {
  const line = place.top && again(place.top, content);
  const mark = line ? { node: line, at: place.marks[0].at } : place.marks.find((m) => m.node.isConnected && rectOf(m.node).height > 0);
  return mark ? standsAt(mark.node, content) - mark.at : 0;
}

// Markdown tables in the docs editor: which lines belong to the table at the cursor. Run: npm test.
import assert from "node:assert/strict";
import { test } from "node:test";
import { findTable, indented, tableMarkdown, tableStart, type Align } from "../src/features/docs/tableText.ts";

const TABLE = "| A | B |\n| --- | --- |\n| x | y |";

test("the table at the cursor is found from any of its lines, with its range", () => {
  const text = `Intro\n\n${TABLE}\n\nOutro`;
  for (const pos of [text.indexOf("| A"), text.indexOf("---"), text.indexOf("| x") + 3, text.indexOf(TABLE) + TABLE.length]) {
    const found = findTable(text, pos);
    assert.ok(found);
    assert.equal(text.slice(found.start, found.end), TABLE);
    assert.deepEqual(found.rows, [["A", "B"], ["x", "y"]]);
  }
  assert.equal(findTable(text, 2), null);
  assert.equal(findTable(text, text.indexOf("Outro")), null);
});

test("a heading or another block right after the table ends it", () => {
  for (const next of ["## Next | steps", "> quote | here", "- item | one", "1. item | one", "```", "---"]) {
    const text = `${TABLE}\n${next}`;
    const found = findTable(text, 0);
    assert.ok(found);
    assert.equal(text.slice(found.start, found.end), TABLE, next);
    assert.equal(findTable(text, text.length), null, next);
  }
});

test("a body row needs no pipe", () => {
  const text = `${TABLE}\nbar\n\nafter`;
  for (const pos of [0, text.indexOf("bar")]) {
    const found = findTable(text, pos);
    assert.ok(found);
    assert.deepEqual(found.rows, [["A", "B"], ["x", "y"], ["bar", ""]]);
    assert.equal(text.slice(found.start, found.end), `${TABLE}\nbar`);
  }
});

test("lines with a pipe are no table without a matching delimiter row", () => {
  assert.equal(findTable("a | b\nc | d", 0), null);
  assert.equal(findTable("a | b\n---\nc", 0), null);
  assert.equal(findTable("text\n\na | b", 8), null);
});

test("two tables in a row are told apart", () => {
  const second = "| C |\n| :-: |\n| z |";
  const text = `${TABLE}\n\n${second}`;
  const found = findTable(text, text.indexOf("| z"));
  assert.ok(found);
  assert.equal(text.slice(found.start, found.end), second);
  assert.deepEqual(found.align, ["center"]);
});

test("a cell is read as it is written", () => {
  const text = "| Name | Use |\n| :-- | --: |\n| `a\\|b` | **bold** and [link](x) |\n|  | only this |";
  const found = findTable(text, 0);
  assert.ok(found);
  assert.deepEqual(found.rows, [["Name", "Use"], ["`a|b`", "**bold** and [link](x)"], ["", "only this"]]);
  assert.deepEqual(found.align, ["left", "right"]);
});

test("a table is found again after the text around it moved", () => {
  const text = `Intro\n\n${TABLE}\n`;
  const found = findTable(text, text.indexOf("| x"));
  assert.ok(found);
  assert.equal(tableStart(text, found), found.start);
  const moved = `![shot](a.png)\n${text}`;
  assert.equal(tableStart(moved, found), moved.indexOf(TABLE));
  assert.equal(tableStart(text.replace("| x |", "| x ![shot](a.png) |"), found), -1);
});

test("of two tables with the same text, the one that was opened is found again, never the other", () => {
  const text = `${TABLE}\n\nbetween\n\n${TABLE}\n`;
  const second = text.lastIndexOf(TABLE);
  const first = findTable(text, 0);
  const last = findTable(text, second);
  assert.ok(first && last);
  assert.deepEqual([first.nth, first.total, last.nth, last.total], [0, 2, 1, 2]);
  const moved = `![shot](a.png)\n${text}`;
  assert.equal(tableStart(moved, first), moved.indexOf(TABLE));
  assert.equal(tableStart(moved, last), moved.lastIndexOf(TABLE));
  // A link put into the first one: it is no longer what was opened, and the second must not stand in for it.
  assert.equal(tableStart(text.replace("| x |", "| x ![shot](a.png) |"), first), -1);
});

/** What saving does: the table's text replaced by the new one, behind the table's indentation. */
function replaced(text: string, pos: number, rows: string[][]): string {
  const found = findTable(text, pos);
  assert.ok(found, text);
  const md = indented(tableMarkdown({ rows, align: rows[0].map(() => "") }), found.indent);
  return text.slice(0, found.start) + md + text.slice(found.end);
}

test("a table in a list item or a quote stays in it when it is replaced", () => {
  const rows = [["A"], ["y"]];
  const item = "- item\n\n  | A |\n  | --- |\n  | x |\n\nafter";
  // From the indentation in front of a row, too.
  for (const pos of [item.indexOf("| x"), item.indexOf("  | ---")]) assert.equal(replaced(item, pos, rows), "- item\n\n  | A   |\n  | --- |\n  | y   |\n\nafter");
  assert.equal(replaced("1. | A |\n   | --- |\n   | x |", 4, rows), "1. | A   |\n   | --- |\n   | y   |");
  assert.equal(replaced("> | A |\n> | --- |\n> | x |\n\nafter", 3, rows), "> | A   |\n> | --- |\n> | y   |\n\nafter");
  assert.equal(replaced(`${TABLE}\n`, 0, [["A", "B"], ["x", "z"]]), "| A   | B   |\n| --- | --- |\n| x   | z   |\n");
  // A footnote's lines go on behind four spaces, however long its label is.
  const note = replaced("[^long]: | A |\n    | --- |\n    | x |", 10, rows);
  assert.equal(note, "[^long]: | A   |\n    | --- |\n    | y   |");
  assert.deepEqual(findTable(note, 10)?.rows, rows);
});

test("a table of one column needs no pipe at all", () => {
  const text = "A\n:---\nx\n\nafter";
  const found = findTable(text, 0);
  assert.ok(found);
  assert.deepEqual([found.rows, found.align], [[["A"], ["x"]], ["left"]]);
  assert.equal(findTable("A\n---\nx", 0), null);
});

test("a table written in a code block is text, not a table", () => {
  for (const fence of ["```", "~~~", "````md"]) {
    const text = `${fence}\n${TABLE}\n${fence.replace("md", "")}\n\n${TABLE}\n`;
    assert.equal(findTable(text, text.indexOf("| x")), null, fence);
    const after = findTable(text, text.lastIndexOf("| x"));
    assert.ok(after, fence);
    assert.equal(after.start, text.lastIndexOf(TABLE));
  }
  const inItem = "- ```\n  | A |\n  | --- |\n  | x |\n  ```\n";
  assert.equal(findTable(inItem, inItem.indexOf("| x")), null);
  const indentedCode = "text\n\n    | A |\n    | --- |\n    | x |\n";
  assert.equal(findTable(indentedCode, indentedCode.indexOf("| x")), null);
});

test("the table after a code block is found, however that block ends", () => {
  const blocks = [
    "- ```\n  code\n  ```", // a block in a list item
    "1. ~~~\n   | A |\n   | --- |\n   ~~~",
    "> ```\n> code\n> ```", // in a quote, closed
    "> ```\n> code", // in a quote, ended by the quote's end
    "    ```", // indented code, not a fence
    "```example```", // code within a line
  ];
  for (const block of blocks) {
    const text = `${block}\n\n${TABLE}\n`;
    const found = findTable(text, text.lastIndexOf("| x"));
    assert.ok(found, block);
    assert.equal(found.start, text.lastIndexOf(TABLE), block);
  }
});

test("what the editor writes is read back the same", () => {
  const rows = [["Name", "a|b"], ["x", ""]];
  const align: Align[] = ["", "right"];
  const found = findTable(tableMarkdown({ rows, align }), 0);
  assert.ok(found);
  assert.deepEqual(found.rows, rows);
  assert.deepEqual(found.align, align);
});

// Markdown tables in the docs editor: which lines belong to the table at the cursor. Run: npm test.
import assert from "node:assert/strict";
import { test } from "node:test";
import { findTable, indented, tableMarkdown, tableStart, type Align } from "../src/features/docs/tableText.ts";

const TABLE = "| A | B |\n| --- | --- |\n| x | y |";

test("the table at the cursor is found from any of its lines, with its range", () => {
  const text = `Intro\n\n${TABLE}\n\nOutro`;
  for (const pos of [text.indexOf("| A"), text.indexOf("---"), text.indexOf("| x") + 3]) {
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

test("a table in a list item keeps its indentation", () => {
  const text = "- item\n\n  | A |\n  | --- |\n  | x |\n";
  const found = findTable(text, text.indexOf("| x"));
  assert.ok(found);
  assert.equal(found.indent, "  ");
  assert.deepEqual(found.rows, [["A"], ["x"]]);
  const md = indented(tableMarkdown({ rows: [["A"], ["y"]], align: [""] }), found.indent);
  assert.equal(md, "  | A   |\n  | --- |\n  | y   |");
  assert.equal(indented("| A |", ""), "| A |");
});

test("a table written in a fenced code block is text, not a table", () => {
  for (const fence of ["```", "~~~", "````md"]) {
    const text = `${fence}\n${TABLE}\n${fence.replace("md", "")}\n\n${TABLE}\n`;
    assert.equal(findTable(text, text.indexOf("| x")), null, fence);
    const after = findTable(text, text.lastIndexOf("| x"));
    assert.ok(after, fence);
    assert.equal(after.start, text.lastIndexOf(TABLE));
  }
});

test("a code block in a list item or a quote ends where it ends, and the table after it is found", () => {
  for (const block of ["- ```\n  code\n  ```", "1. ~~~\n   | A |\n   | --- |\n   ~~~", "> ```\n> code\n> ```"]) {
    const text = `${block}\n\n${TABLE}\n`;
    const found = findTable(text, text.lastIndexOf("| x"));
    assert.ok(found, block);
    assert.equal(found.start, text.lastIndexOf(TABLE), block);
  }
  const inItem = "- ```\n  | A |\n  | --- |\n  | x |\n  ```\n";
  assert.equal(findTable(inItem, inItem.indexOf("| x")), null);
});

test("backticks around code within a line open no code block", () => {
  const text = `\`\`\`example\`\`\`\n\n${TABLE}\n`;
  const found = findTable(text, text.indexOf("| x"));
  assert.ok(found);
  assert.equal(found.start, text.indexOf(TABLE));
});

test("what the editor writes is read back the same", () => {
  const rows = [["Name", "a|b"], ["x", ""]];
  const align: Align[] = ["", "right"];
  const found = findTable(tableMarkdown({ rows, align }), 0);
  assert.ok(found);
  assert.deepEqual(found.rows, rows);
  assert.deepEqual(found.align, align);
});

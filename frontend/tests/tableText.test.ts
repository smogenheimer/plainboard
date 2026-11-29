// Markdown tables in the docs editor: which lines belong to the table at the cursor. Run: npm test.
import assert from "node:assert/strict";
import { test } from "node:test";
import { findTable, tableMarkdown, tableStart, type Align } from "../src/features/docs/tableText.ts";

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
  assert.equal(tableStart(text, found, TABLE), found.start);
  const moved = `![shot](a.png)\n${text}`;
  assert.equal(tableStart(moved, found, TABLE), moved.indexOf(TABLE));
  assert.equal(tableStart(text.replace("| x |", "| x ![shot](a.png) |"), found, TABLE), -1);
});

test("what the editor writes is read back the same", () => {
  const rows = [["Name", "a|b"], ["x", ""]];
  const align: Align[] = ["", "right"];
  const found = findTable(tableMarkdown({ rows, align }), 0);
  assert.ok(found);
  assert.deepEqual(found.rows, rows);
  assert.deepEqual(found.align, align);
});

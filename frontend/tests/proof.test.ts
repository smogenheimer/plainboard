// The before/after pair of a ticket's visual proof (#34). Run: npm test.
import assert from "node:assert/strict";
import { test } from "node:test";
import { proofPair } from "../src/lib/proof.ts";

const file = (id: number, filename: string, extra: object = {}) => ({ id, filename, content_type: "image/png", task_id: 1, size: 1, uploaded_by_agent_id: null, created_at: "", ...extra });

test("the newest current before and after images make the pair", () => {
  const pair = proofPair([file(1, "Before.png"), file(2, "after-login.png"), file(3, "before.png", { replaces_id: 1 }), file(4, "notes.png"), file(5, "after.txt", { content_type: "text/plain" })]);
  assert.equal(pair.before?.id, 3);
  assert.equal(pair.after?.id, 2);
});

test("a replaced or purged picture does not count", () => {
  const pair = proofPair([file(1, "after.png", { purged_at: "x" }), file(2, "before.png"), file(3, "other.png", { replaces_id: 2 })]);
  assert.deepEqual(pair, {});
});

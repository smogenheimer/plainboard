// A refetch of the chat while someone reads older messages (#292). Run: npm test (Node strips the types).
import assert from "node:assert/strict";
import { test } from "node:test";
import { mergeNewest } from "../src/api/conversation.ts";
import type { Conversation, Message } from "../src/api/types.ts";

const message = (id: number, content = "") => ({ id, content }) as Message;
const range = (from: number, to: number) => Array.from({ length: to - from + 1 }, (_, i) => message(from + i));
const chat = (messages: Message[], has_more = true) => ({ id: 1, messages, has_more }) as Conversation;
const server = (last: number) => async (before: number) => chat(range(Math.max(1, before - 200), Math.min(last, before - 1)), before > 201);
const ids = (c: Conversation) => c.messages.map((m) => m.id);

test("older messages stay in one piece when more than a page was missed", async () => {
  const cur = chat(range(301, 1000));
  const merged = await mergeNewest(chat(range(1441, 1500)), cur.messages, () => cur, () => true, server(1500));
  assert.deepEqual(ids(merged), ids(chat(range(301, 1500))));
});

test("at the end a small gap is closed too, as one may start to scroll up meanwhile (#311)", async () => {
  const cur = chat(range(801, 1000));
  const merged = await mergeNewest(chat(range(1091, 1150)), cur.messages, () => cur, () => false, server(1150));
  assert.deepEqual(ids(merged), ids(chat(range(801, 1150))));
});

test("at the end a large gap is not", async () => {
  const cur = chat(range(301, 1000));
  const merged = await mergeNewest(chat(range(2941, 3000)), cur.messages, () => cur, () => false, server(3000));
  assert.deepEqual(ids(merged), ids(chat(range(2541, 3000))));
});

test("what came in or changed during the refetch is kept", async () => {
  const before = range(941, 1000);
  const cur = chat([...before.slice(0, -1), message(1000, "result"), message(1001)]);
  const merged = await mergeNewest(chat(range(941, 1000)), before, () => cur, () => false, server(1000));
  assert.deepEqual(ids(merged), ids(chat(range(941, 1001))));
  assert.equal(merged.messages.find((m) => m.id === 1000)?.content, "result");
});

import type { Conversation, Message } from "./types";

/** Pages fetched to close the gap for someone at the end of the chat. */
const SMALL_GAP = 2;

/** What a refetch of the chat's newest page makes of the messages already there. `before`: those there
 * when it was asked for, so what came in or changed meanwhile is newer than the answer. `keep`: someone reads
 * further up. The older messages stay in one piece then: the ones missed in between are fetched too (`older`).
 * Otherwise they are only for a small gap: someone may start to scroll up before the answer is on screen. */
export async function mergeNewest(
  fresh: Conversation,
  before: Message[],
  current: () => Conversation | undefined,
  keep: () => boolean,
  older: (beforeId: number) => Promise<Conversation>,
): Promise<Conversation> {
  let messages = fresh.messages;
  let hasMore = fresh.has_more;
  let pages = 0;
  const joins = () => !!current()?.messages.some((m) => m.id === messages[0]?.id);
  while (messages.length && hasMore && current()?.id === fresh.id && (keep() || pages < SMALL_GAP) && !joins() && messages[0].id > (current()?.messages[0]?.id ?? Infinity)) {
    const page = await older(messages[0].id);
    pages += 1;
    messages = [...page.messages, ...messages];
    hasMore = page.has_more;
    if (!page.messages.length) break;
  }
  const cur = current();
  if (!cur || cur.id !== fresh.id || !messages.length) return fresh;
  const first = messages[0].id;
  const last = messages[messages.length - 1].id;
  const known = new Set(before);
  const live = new Map(cur.messages.filter((m) => !known.has(m)).map((m) => [m.id, m]));
  const joined = joins();
  return {
    ...fresh,
    messages: [
      ...(joined ? cur.messages.filter((m) => m.id < first) : []),
      ...messages.map((m) => live.get(m.id) ?? m),
      ...[...live.values()].filter((m) => m.id > last),
    ],
    has_more: joined ? cur.has_more : hasMore,
  };
}

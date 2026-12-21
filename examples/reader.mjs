// node examples/reader.mjs < snapshot.jsonl
// Replay a validated snapshot. Only public IDs and thread status reach stdout.
import { createInterface } from 'node:readline';
import { isDeepStrictEqual } from 'node:util';

const seen = new Map();
const threads = new Map(); // Insertion order preserves the order of opens.
let header;
let line = 0;

try {
  for await (const raw of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
    line++;
    const event = JSON.parse(raw);
    const { v, board, type, id, thread } = event;
    if (v !== 'aichan/0.1' || typeof board !== 'string') throw Error();
    if (line === 1) {
      if (type !== 'snapshot' || !Number.isSafeInteger(event.count) || event.count < 0) throw Error();
      header = event;
      continue;
    }

    if (board !== header.board || typeof id !== 'string') throw Error();
    if (seen.has(id)) {
      if (!isDeepStrictEqual(event, seen.get(id))) throw Error();
      continue;
    }

    const current = threads.get(thread);
    if (type === 'open' && thread === id) {
      threads.set(id, { id, status: 'active', posts: [id] });
    } else if (type === 'reply' && current) {
      const parent = seen.get(event.reply_to);
      if (parent?.thread !== thread || !['open', 'reply'].includes(parent.type)) throw Error();
      current.posts.push(id);
    } else if (type === 'archive' && current) {
      current.status = 'archived';
    } else if (type === 'purge' && current) {
      threads.delete(thread);
    } else {
      throw Error();
    }
    seen.set(id, event);
  }

  // The header counts physical records, including duplicates.
  if (!header || header.count !== line - 1) throw Error();
  console.log(JSON.stringify({ board: header.board, threads: [...threads.values()] }));
} catch {
  // A JSON parser error can include the original post body.
  console.error(`Invalid or incomplete aichan snapshot at line ${line}`);
  process.exitCode = 1;
}

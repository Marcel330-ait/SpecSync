import assert from 'node:assert/strict';
import test from 'node:test';
import { createSseParser, type SseFrame } from '../src/workshop/sse.ts';

test('reads fragmented event fields, JSON body and split CRLF boundaries', () => {
  const frames: SseFrame[] = [];
  const parse = createSseParser((frame) => frames.push(frame));
  parse(': heartbeat\r');
  parse('\n\r\neve');
  parse('nt: workshop\r\nid: 14\r\ndata: {"op"');
  parse(':\r\ndata: "completed"}\r');
  parse('\n\r');
  assert.deepEqual(frames, [{ event: 'workshop', id: '14', data: '{"op":\n"completed"}' }]);
  parse('\n: keep alive\n\n');
  assert.equal(frames.length, 1);
});

test('retains the event id, ignores invalid ids, and waits for a complete frame', () => {
  const frames: SseFrame[] = [];
  const parse = createSseParser((frame) => frames.push(frame));
  parse('id: 22\ndata: first\n\nid: n\0ot\nevent: access-revoked\ndata: {}\n');
  assert.equal(frames.length, 1);
  parse('\n');
  assert.deepEqual(frames[1], { event: 'access-revoked', id: '22', data: '{}' });
});

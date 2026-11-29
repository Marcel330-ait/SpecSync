const MAX_FRAME_CHARS = 64 * 1024;

export interface SseFrame {
  event: string;
  id: string;
  data: string;
}

export function createSseParser(emit: (frame: SseFrame) => void) {
  let text = '';
  let pendingCr = false;
  let event = '';
  let id = '';
  let data: string[] = [];
  let dataSize = 0;

  function readLine(line: string) {
    if (line === '') {
      if (data.length) emit({ event: event || 'message', id, data: data.join('\n') });
      event = '';
      data = [];
      dataSize = 0;
      return;
    }
    const colon = line.indexOf(':');
    const field = colon < 0 ? line : line.slice(0, colon);
    const value = colon < 0 ? '' : line.slice(colon + 1).replace(/^ /, '');
    if (field === 'event') event = value;
    if (field === 'id' && !value.includes('\0')) id = value;
    if (field === 'data') {
      dataSize += value.length + 1;
      if (dataSize > MAX_FRAME_CHARS) throw new Error('The execution event is too large.');
      data.push(value);
    }
  }

  return (chunk: string) => {
    if (!chunk) return;
    const start = pendingCr && chunk[0] === '\n' ? 1 : 0;
    pendingCr = chunk.endsWith('\r');
    let cursor = start;
    const lines = /\r\n|[\r\n]/g;
    lines.lastIndex = start;
    for (const match of chunk.matchAll(lines)) {
      readLine(text + chunk.slice(cursor, match.index));
      text = '';
      cursor = match.index + match[0].length;
    }
    text += chunk.slice(cursor);
    if (text.length > MAX_FRAME_CHARS) throw new Error('The execution event is too large.');
  };
}

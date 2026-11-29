import { useEffect, useState } from 'react';
import { ApiError, api, apiEventStream } from '../api';
import { createSseParser } from './sse';
import { workshopTasksPath, type WorkshopEvent } from './workshop-types';

export type StreamStatus = 'connecting' | 'live' | 'reconnecting' | 'polling' | 'complete' | 'unavailable';
type StreamState = {
  taskId: string;
  status: StreamStatus;
  events: WorkshopEvent[];
  error: string | null;
};

class StreamProtocolError extends Error {}

const RECONNECT_MS = 1_000;
const POLL_INTERVAL_MS = 5_000;
const POLL_PAGE_DELAY_MS = 250;
const SSE_PROBE_INTERVAL_MS = 15_000;
const SSE_IDLE_TIMEOUT_MS = 15_000;
const SSE_PROBE_TIMEOUT_MS = 4_000;
const EVENT_PAGE_SIZE = 100;

function readEvent(value: unknown, taskId: string): WorkshopEvent {
  const event = value as WorkshopEvent | null;
  if (!event || event.task_id !== taskId || !Number.isSafeInteger(event.sequence)
    || event.sequence < 1 || typeof event.event_type !== 'string') {
    throw new StreamProtocolError('The server returned an invalid execution record.');
  }
  return event;
}

function readEventPage(value: unknown, taskId: string, after: number) {
  const page = value as { items: unknown[]; next_after: number; has_more: boolean } | null;
  if (!page || !Array.isArray(page.items) || page.items.length > EVENT_PAGE_SIZE || typeof page.has_more !== 'boolean') {
    throw new StreamProtocolError('The server returned an invalid execution page.');
  }
  const events = page.items.map((item) => readEvent(item, taskId));
  if (events.some((event, index) => event.sequence !== after + index + 1)
    || page.next_after !== after + events.length || (page.has_more && !events.length)) {
    throw new StreamProtocolError('The execution history has an invalid cursor.');
  }
  return { events, nextAfter: page.next_after, hasMore: page.has_more };
}

export function useWorkshopEvents(taskId: string) {
  const [state, setState] = useState<StreamState>(() => ({ taskId, status: 'connecting', events: [], error: null }));
  const [reconnect, setReconnect] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    const taskPath = workshopTasksPath + '/' + taskId;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let flush: ReturnType<typeof setTimeout> | undefined;
    let request: AbortController | undefined;
    let requestTimeout: ReturnType<typeof setTimeout> | undefined;
    let cursor = 0;
    let streamFailures = 0;
    let pollFailures = 0;
    let nextProbeAt = 0;
    let incoming: WorkshopEvent[] = [];
    setState({ taskId, status: 'connecting', events: [], error: null });

    function commitEvents() {
      clearTimeout(flush);
      flush = undefined;
      if (signal.aborted || !incoming.length) return;
      const batch = incoming;
      incoming = [];
      setState((previous) => ({ ...previous, events: [...previous.events, ...batch] }));
    }

    function updateStatus(status: StreamStatus, error: string | null = null) {
      setState((previous) => previous.status === status && previous.error === error
        ? previous : { ...previous, status, error });
    }

    function clearUnavailable(error: unknown, fromHistory = false) {
      if (!(error instanceof ApiError)) return false;
      const denied = [401, 403].includes(error.status) || (error.status === 404
        && (fromHistory || error.code === 'agent_task_not_found'));
      if (!denied) return false;
      clearTimeout(flush);
      incoming = [];
      setState({ taskId, status: 'unavailable', events: [], error: 'Access to this execution has changed.' });
      return true;
    }

    function armRequestTimeout(timeout: number) {
      clearTimeout(requestTimeout);
      requestTimeout = setTimeout(() => request?.abort(), timeout);
    }

    function startRequest(timeout: number) {
      request = new AbortController();
      armRequestTimeout(timeout);
      return request.signal;
    }

    async function poll() {
      let delay = POLL_INTERVAL_MS;
      try {
        const response = await api<unknown>(taskPath + '/events?after=' + cursor + '&limit=' + EVENT_PAGE_SIZE, {
          signal: startRequest(SSE_IDLE_TIMEOUT_MS),
        });
        if (signal.aborted) return;
        const page = readEventPage(response, taskId, cursor);
        cursor = page.nextAfter;
        incoming.push(...page.events);
        commitEvents();
        updateStatus('polling');
        pollFailures = 0;
        if (page.hasMore) delay = POLL_PAGE_DELAY_MS;
      } catch (error) {
        if (signal.aborted || clearUnavailable(error, true)) return;
        updateStatus('polling', 'Event updates are delayed. Retrying automatically.');
        pollFailures = Math.min(pollFailures + 1, 2);
        delay = Math.min(POLL_INTERVAL_MS * 2 ** pollFailures, SSE_PROBE_INTERVAL_MS);
      } finally {
        clearTimeout(requestTimeout);
      }

      const untilProbe = nextProbeAt - Date.now();
      if (untilProbe <= delay) {
        retry = setTimeout(() => void connect(true), Math.max(untilProbe, POLL_PAGE_DELAY_MS));
      } else {
        retry = setTimeout(() => void poll(), delay);
      }
    }

    async function connect(probing = false) {
      const attemptSignal = startRequest(probing ? SSE_PROBE_TIMEOUT_MS : SSE_IDLE_TIMEOUT_MS);
      let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
      let openedAt: number | undefined;
      let revoked = false;
      let invalidStream = false;
      const startingCursor = cursor;


      try {
        const response = await apiEventStream(taskPath + '/stream?after=0', attemptSignal, cursor || undefined);
        if (signal.aborted) return;
        if (response.status === 204) {
          updateStatus('complete');
          return;
        }
        if (!response.body || !response.headers.get('Content-Type')?.startsWith('text/event-stream')) {
          void response.body?.cancel().catch(() => undefined);
          throw new StreamProtocolError('The server did not open an execution event stream.');
        }
        reader = response.body.getReader();
        const decoder = new TextDecoder();
        const parse = createSseParser((frame) => {
          if (frame.event === 'access-revoked') {
            revoked = true;
            return;
          }
          if (revoked || frame.event !== 'workshop') return;
          const event = readEvent(JSON.parse(frame.data) as unknown, taskId);
          if (String(event.sequence) !== frame.id) throw new StreamProtocolError('The event ID does not match.');
          if (event.sequence <= cursor) return;
          if (event.sequence !== cursor + 1) throw new StreamProtocolError('The execution event stream has a gap.');
          cursor = event.sequence;
          incoming.push(event);
          flush ??= setTimeout(commitEvents, 35);
        });
        while (!attemptSignal.aborted && !revoked) {
          const { value, done } = await reader.read();
          if (done) break;
          parse(decoder.decode(value, { stream: true }));
          if (!revoked) {
            armRequestTimeout(SSE_IDLE_TIMEOUT_MS);
            openedAt ??= performance.now();
            updateStatus('live');
          }
        }
        if (revoked) throw new ApiError(403, 'workshop_access_revoked', 'Access to this execution has changed.');
      } catch (error) {
        if (signal.aborted || clearUnavailable(error)) return;
        invalidStream = error instanceof StreamProtocolError || error instanceof SyntaxError || error instanceof ApiError
          && [404, 405, 406, 415, 422].includes(error.status);
      } finally {
        clearTimeout(requestTimeout);
        if (reader) {
          void reader.cancel().catch(() => undefined);
          reader.releaseLock();
        }
      }

      if (signal.aborted) return;
      commitEvents();
      // The server rotates healthy connections. A short response with no events is a failure,
      // even if an intermediary sent valid SSE headers before closing it.
      const healthy = cursor > startingCursor || (openedAt !== undefined && performance.now() - openedAt >= 10_000);
      streamFailures = healthy ? 0 : streamFailures + 1;
      if (invalidStream || (probing && !healthy) || streamFailures >= 2) {
        updateStatus('polling');
        nextProbeAt = Date.now() + SSE_PROBE_INTERVAL_MS;
        void poll();
      } else {
        updateStatus('reconnecting');
        retry = setTimeout(() => void connect(), RECONNECT_MS);
      }
    }

    void connect();
    return () => {
      controller.abort();
      request?.abort();
      clearTimeout(requestTimeout);
      clearTimeout(retry);
      clearTimeout(flush);
    };
  }, [taskId, reconnect]);

  return {
    ...state,
    retry: () => setReconnect((previous) => previous + 1),
  };
}


import { LOCAL_PILOT } from './pilot';

const PREFIX = '/api/v1';
const SESSION_TOKEN = 'specsync.session';
let pilotToken: string | null = null;
export const SESSION_EXPIRED = 'specsync:session-expired';

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly details?: unknown,
    readonly traceId?: string,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

export function getToken() {
  return LOCAL_PILOT ? pilotToken : sessionStorage.getItem(SESSION_TOKEN);
}

export function setToken(token: string | null) {
  if (LOCAL_PILOT) {
    pilotToken = token;
    return;
  }
  if (token) sessionStorage.setItem(SESSION_TOKEN, token);
  else sessionStorage.removeItem(SESSION_TOKEN);
}

export function mutationKey() {
  return crypto.randomUUID();
}

type ApiOptions = RequestInit & { idempotencyKey?: string };

async function request(path: string, { idempotencyKey, ...options }: ApiOptions = {}): Promise<Response> {
  const headers = new Headers(options.headers);
  const token = getToken();
  const method = (options.method ?? 'GET').toUpperCase();
  const anonymous = path === '/auth/login' || path === '/auth/local-session' || path === '/auth/accept-invitation';
  if (token && !anonymous) headers.set('Authorization', `Bearer ${token}`);
  if (typeof options.body === 'string' && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  if (['POST', 'PATCH', 'PUT', 'DELETE'].includes(method) && !anonymous) {
    headers.set('Idempotency-Key', idempotencyKey ?? mutationKey());
  }

  let response: Response;
  try {
    response = await fetch(`${PREFIX}${path}`, { ...options, headers, cache: 'no-store' });
  } catch (error) {
    if (options.signal?.aborted) throw error;
    throw new ApiError(0, 'network_error', 'Could not reach the workspace. Check your connection and try again.');
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    if (
      token &&
      token === getToken() &&
      !anonymous &&
      (response.status === 401 || body?.code === 'membership_required')
    ) {
      window.dispatchEvent(new Event(SESSION_EXPIRED));
    }
    throw new ApiError(
      response.status,
      body?.code ?? 'request_failed',
      body?.message ?? `The request failed (${response.status}).`,
      body?.details,
      body?.trace_id,
    );
  }
  return response;
}

export async function api<T>(path: string, options?: ApiOptions): Promise<T> {
  const response = await request(path, options);
  return response.status === 204 ? (undefined as T) : (response.json() as Promise<T>);
}

export function apiEventStream(path: string, signal: AbortSignal, lastEventId?: number) {
  const headers = new Headers({ Accept: 'text/event-stream' });
  if (lastEventId !== undefined) headers.set('Last-Event-ID', String(lastEventId));
  return request(path, { signal, headers });
}

export interface SourceMetadata {
  original_filename: string;
  content_type: string;
  byte_size: number;
}

interface SourceDownload extends SourceMetadata {
  url: string;
}

interface SourceFetchOptions {
  signal?: AbortSignal;
  maxBytes?: number;
}

export const XLSX_UPLOAD_MIB = 1024;
const MAX_BUFFERED_SOURCE_BYTES = 50 * 1024 * 1024;
const MAX_XLSX_SOURCE_BYTES = XLSX_UPLOAD_MIB * 1024 * 1024;
const MAX_WORKBOOK_THUMBNAIL_BYTES = 2 * 1024 * 1024;
const MAX_WORKBOOK_IMAGE_BYTES = 16 * 1024 * 1024;

type SavePicker = {
  showSaveFilePicker?: (options: { suggestedName: string }) => Promise<{
    createWritable: () => Promise<WritableStream<Uint8Array>>;
  }>;
};

function sourceLimitError() {
  return new ApiError(413, 'source_transfer_limit', 'The original exceeds the allowed transfer size.');
}

async function boundedSource(response: Response, maxBytes: number): Promise<Blob> {
  const announced = Number(response.headers.get('Content-Length'));
  if (announced > maxBytes) {
    await response.body?.cancel().catch(() => undefined);
    throw sourceLimitError();
  }
  const type = response.headers.get('Content-Type')?.split(';', 1)[0].trim().toLowerCase() ?? '';
  if (!response.body) return new Blob([], { type });
  const reader = response.body.getReader();
  const parts: BlobPart[] = [];
  let total = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > maxBytes) {
        await reader.cancel().catch(() => undefined);
        throw sourceLimitError();
      }
      parts.push(value.slice());
    }
    return new Blob(parts, { type });
  } finally {
    reader.releaseLock();
  }
}

function getSourceContent(sourceFileId: string, link: SourceDownload, signal?: AbortSignal) {
  const signed = new URL(link.url, window.location.origin);
  const expectedPath = `${PREFIX}/source-files/${sourceFileId}/content`;
  if (signed.pathname !== expectedPath) {
    throw new ApiError(502, 'invalid_source_url', 'The source download link is invalid.');
  }
  return request(`${signed.pathname.slice(PREFIX.length)}${signed.search}`, { signal });
}

export async function fetchSource(sourceFileId: string, { signal, maxBytes = MAX_BUFFERED_SOURCE_BYTES }: SourceFetchOptions = {}) {
  const link = await api<SourceDownload>(`/source-files/${sourceFileId}/download`, { signal });
  const limit = Math.min(maxBytes, MAX_BUFFERED_SOURCE_BYTES);
  if (link.byte_size > limit) throw sourceLimitError();
  const response = await getSourceContent(sourceFileId, link, signal);
  const disposition = response.headers.get('Content-Disposition') ?? '';
  const encoded = /filename\*=utf-8''([^;]+)/i.exec(disposition)?.[1];
  const fallback = /filename="([^"]+)"/i.exec(disposition)?.[1];
  let filename = link.original_filename ?? fallback;
  if (encoded) {
    try { filename = decodeURIComponent(encoded); }
    catch { /* Keep the authenticated metadata or header fallback. */ }
  }
  return { blob: await boundedSource(response, limit), filename };
}

export async function fetchWorkbookThumbnail(fileId: string, imageId: string, signal: AbortSignal) {
  const response = await request(`/source-files/${fileId}/images/${imageId}?thumbnail=true`, { signal });
  return boundedSource(response, MAX_WORKBOOK_THUMBNAIL_BYTES);
}

export async function fetchGmailReferenceImage(messageId: string, index: number, signal: AbortSignal) {
  const response = await request(`/connections/gmail/messages/${messageId}/reference-images/${index}`, { signal });
  const blob = await boundedSource(response, 10 * 1024 * 1024);
  if (blob.type !== 'image/jpeg') {
    throw new ApiError(502, 'invalid_gmail_image_preview', 'The Gmail image preview could not be opened.');
  }
  return blob;
}

export async function downloadWorkbookImage(fileId: string, imageId: string, metadata: Pick<SourceMetadata, 'byte_size' | 'content_type'>) {
  const response = await request(`/source-files/${fileId}/images/${imageId}`);
  const blob = await boundedSource(response, Math.min(MAX_WORKBOOK_IMAGE_BYTES, metadata.byte_size));
  if (blob.type !== metadata.content_type || blob.size !== metadata.byte_size) {
    throw new ApiError(502, 'source_image_mismatch', 'The image did not match its source metadata.');
  }
  const extension = blob.type === 'image/jpeg' ? 'jpg' : 'png';
  saveBlob(blob, `workbook-image-${imageId.slice(0, 12)}.${extension}`);
}

async function saveLargeSource(sourceFileId: string, metadata: SourceMetadata) {
  const browser = window as Window & SavePicker;
  if (!browser.showSaveFilePicker) {
    throw new ApiError(400, 'streaming_download_unsupported', 'Open the workspace in Chrome or Edge to save this large original.');
  }
  if (metadata.byte_size > MAX_XLSX_SOURCE_BYTES) throw sourceLimitError();

  let target;
  try {
    // The picker must open during the user's click, before fetching a signed link.
    target = await browser.showSaveFilePicker({ suggestedName: metadata.original_filename });
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') return;
    if (error instanceof DOMException && error.name === 'SecurityError') {
      throw new ApiError(400, 'streaming_download_unsupported', 'Open the workspace directly in Chrome or Edge to save this large original.');
    }
    throw error;
  }

  const link = await api<SourceDownload>(`/source-files/${sourceFileId}/download`);
  if (link.byte_size !== metadata.byte_size) {
    throw new ApiError(409, 'source_length_changed', 'The original size changed. Reopen the source and try again.');
  }
  const response = await getSourceContent(sourceFileId, link);
  if (!response.body) {
    throw new ApiError(502, 'source_missing_stream', 'The original download stream was unavailable.');
  }
  const length = response.headers.get('Content-Length');
  if (length !== null && Number(length) !== link.byte_size) {
    await response.body.cancel().catch(() => undefined);
    throw new ApiError(502, 'source_length_mismatch', 'The downloaded size did not match the original.');
  }
  let total = 0;
  const checked = new TransformStream<Uint8Array, Uint8Array>({
    transform(chunk, controller) {
      total += chunk.byteLength;
      if (total > link.byte_size) throw sourceLimitError();
      controller.enqueue(chunk);
    },
    flush() {
      if (total !== link.byte_size) {
        throw new ApiError(502, 'source_length_mismatch', 'The downloaded size did not match the original.');
      }
    },
  });
  let destination;
  try {
    destination = await target.createWritable();
  } catch (error) {
    await response.body.cancel().catch(() => undefined);
    throw error;
  }
  await response.body.pipeThrough(checked).pipeTo(destination);
}

export async function openSource(sourceFileId: string, metadata: SourceMetadata) {
  if (metadata.byte_size > MAX_BUFFERED_SOURCE_BYTES) {
    await saveLargeSource(sourceFileId, metadata);
    return;
  }
  const { blob, filename } = await fetchSource(sourceFileId);
  saveBlob(blob, filename ?? 'source-file');
}

function saveBlob(blob: Blob, filename: string) {
  const objectUrl = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = objectUrl;
  link.download = filename;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000);
}

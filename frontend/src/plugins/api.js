// All plugin and management transports are local. A session expiry terminates this client.
export { validPluginId } from './routes.js';
import { validPluginId } from './routes.js';
import { redirectToLogin } from '../api.js';

/** @typedef {{method?: string, body?: unknown, candidate?: string, sourceReview?: string, signal?: AbortSignal, query?: URLSearchParams}} JsonRequest */
/** @typedef {{completed: number, total: number|null}} TransferProgress */
/** @typedef {{signal?: AbortSignal, onProgress?: (value: TransferProgress) => void}} UploadOptions */

export class PluginApiError extends Error {
  /** @param {string} code @param {number} [status] */
  constructor(code, status = 0) {
    super(code);
    this.code = code;
    this.status = status;
  }
}

/** Each component may be encoded once only. A raw URL is never an API coordinate.
 * @param {string[]} segments @param {URLSearchParams} [query] */
function endpoint(segments, query) {
  const parts = segments.map(segment => {
    if (typeof segment !== 'string' || !segment || segment === '.' || segment === '..' || /[/%\\?#\s]/.test(segment)) {
      throw new PluginApiError('invalid_path');
    }
    return encodeURIComponent(segment);
  });
  const suffix = query?.toString();
  return ['/api/plugins', ...parts].join('/') + (suffix ? '?' + suffix : '');
}

/** @param {string} path */
export function relativeRequest(path) {
  if (!path.startsWith('/') || path.startsWith('//') || /[#\\]/.test(path)) throw new PluginApiError('invalid_path');
  const split = path.indexOf('?');
  const pathname = split < 0 ? path : path.slice(0, split);
  const query = split < 0 ? undefined : new URLSearchParams(path.slice(split + 1));
  return { segments: pathname.slice(1).split('/'), query };
}

/** @param {number} status @param {unknown} data */
function failure(status, data) {
  const detail = /** @type {{detail?:unknown}|null} */ (data)?.detail;
  const code = typeof detail === 'string' && /^[a-z][a-z0-9_]{0,79}$/.test(detail) ? detail : 'request_failed';
  return new PluginApiError(status === 401 ? 'session_expired' : code, status);
}

/** @param {Response} response */
async function readResult(response) {
  if (!response.ok) throw failure(response.status, await response.json().catch(() => null));
  if (response.headers.has('content-disposition')) return response.blob();
  if (response.status === 204) return null;
  try { return await response.json(); }
  catch { throw new PluginApiError('invalid_response', response.status); }
}

/** @param {JsonRequest} options @param {AbortSignal} signal */
function requestOptions(options, signal) {
  const method = (options.method ?? 'GET').toUpperCase();
  const headers = new Headers({ Accept: 'application/json' });
  if (!['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE'].includes(method)) throw new PluginApiError('invalid_method');
  if (method !== 'GET' && method !== 'HEAD') headers.set('X-HealthOS-Request', '1');
  if (options.candidate) headers.set('X-HealthOS-Candidate', options.candidate);
  if (options.sourceReview) headers.set('If-Match', '"' + options.sourceReview + '"');
  if (options.body !== undefined) headers.set('Content-Type', 'application/json');
  const body = options.body === undefined || typeof options.body === 'string' ? options.body : JSON.stringify(options.body);
  return /** @type {RequestInit} */ ({ method, headers, body, signal, credentials: 'same-origin', mode: 'same-origin', cache: 'no-store', redirect: 'error' });
}

/** @param {string} raw */
function encodedName(raw) {
  const name = raw.split(/[\\/]/).pop() ?? '';
  if (!name || name === '.' || name === '..' || /\p{Cc}/u.test(name) || new TextEncoder().encode(name).length > 255) throw new PluginApiError('invalid_filename');
  return encodeURIComponent(name);
}

/** @param {XMLHttpRequest} xhr @param {File} file @param {string} url @param {UploadOptions & {signal: AbortSignal}} options */
function rawUpload(xhr, file, url, { onProgress, signal }) {
  return new Promise((resolve, reject) => {
    signal.throwIfAborted();
    const name = encodedName(file.name);
    const abort = () => xhr.abort();
    xhr.open('POST', url, true);
    xhr.withCredentials = true;
    xhr.responseType = 'json';
    xhr.setRequestHeader('X-HealthOS-Request', '1');
    xhr.setRequestHeader('X-HealthOS-Export-Filename', name);
    xhr.setRequestHeader('Content-Type', file.type || 'application/octet-stream');
    xhr.upload.onprogress = event => {
      if (!signal.aborted) onProgress?.({ completed: event.loaded, total: event.lengthComputable ? event.total : null });
    };
    xhr.onload = () => {
      if (xhr.status < 200 || xhr.status > 299) reject(failure(xhr.status, xhr.response));
      else if (!xhr.response) reject(new PluginApiError('invalid_response', xhr.status));
      else resolve(xhr.response);
    };
    xhr.onerror = () => reject(new PluginApiError('network_error'));
    xhr.onabort = () => reject(signal.reason ?? new DOMException('Aborted', 'AbortError'));
    xhr.onloadend = () => signal.removeEventListener('abort', abort);
    signal.addEventListener('abort', abort, { once: true });
    try { xhr.send(file); } catch (error) { signal.removeEventListener('abort', abort); reject(error); }
  });
}

/** @param {{onSessionExpired?: () => void, fetch?: typeof fetch, xhr?: () => XMLHttpRequest}} [adapters] */
export function createPluginAPI(adapters = {}) {
  const session = new AbortController();
  /** @param {unknown} error */
  function failed(error) {
    if (error instanceof PluginApiError && error.status === 401 && !session.signal.aborted) {
      session.abort(error);
      (adapters.onSessionExpired ?? redirectToLogin)();
    }
    throw error;
  }
  /** @param {AbortSignal} [extra] */
  function activeSignal(extra) {
    session.signal.throwIfAborted();
    return extra ? AbortSignal.any([session.signal, extra]) : session.signal;
  }
  return {
    /** @param {string[]} segments @param {JsonRequest} [options] */
    async request(segments, options = {}) {
      const url = endpoint(segments, options.query);
      const init = requestOptions(options, activeSignal(options.signal));
      try {
        const response = await (adapters.fetch ?? fetch)(url, init);
        if (init.method === 'HEAD' && response.ok) return null;
        return await readResult(response);
      } catch (error) {
        if (error instanceof TypeError) throw new PluginApiError('network_error');
        return failed(error);
      }
    },
    /** @param {string} id @param {string} path @param {File} file @param {UploadOptions} [options] */
    async upload(id, path, file, options = {}) {
      if (!validPluginId(id) || !/^\/imports\/[a-z][a-z0-9-]{0,47}$/.test(path)) throw new PluginApiError('invalid_path');
      const url = endpoint([id, ...relativeRequest(path).segments]);
      const signal = activeSignal(options.signal);
      signal.throwIfAborted();
      const xhr = adapters.xhr ? adapters.xhr() : new XMLHttpRequest();
      try { return await rawUpload(xhr, file, url, { ...options, signal }); }
      catch (error) { return failed(error); }
    },
  };
}

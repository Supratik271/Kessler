import { frontendEnv } from '@/lib/env';

const DEMO_CODE_STORAGE_KEY = 'kessler_demo_access_code';
const demoAuthListeners = new Set<() => void>();

export function getDemoAccessCode(): string {
  try {
    return window.sessionStorage.getItem(DEMO_CODE_STORAGE_KEY)?.trim() ?? '';
  } catch {
    return '';
  }
}

export function setDemoAccessCode(code: string): void {
  try {
    const trimmed = code.trim();
    if (trimmed) {
      window.sessionStorage.setItem(DEMO_CODE_STORAGE_KEY, trimmed);
    } else {
      window.sessionStorage.removeItem(DEMO_CODE_STORAGE_KEY);
    }
  } catch {
    // ignore storage errors in restricted contexts
  }
}

export function subscribeDemoAuthRequired(listener: () => void): () => void {
  demoAuthListeners.add(listener);
  return () => {
    demoAuthListeners.delete(listener);
  };
}

export function notifyDemoAuthRequired(): void {
  for (const listener of demoAuthListeners) {
    try {
      listener();
    } catch {
      // ignore listener errors
    }
  }
}

export class KesslerApiError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly retryAfterSeconds: number | null;
  readonly isNetworkError: boolean;
  readonly isRateLimited: boolean;
  readonly isValidationError: boolean;
  readonly isConflict: boolean;
  readonly isGone: boolean;
  readonly isServiceUnavailable: boolean;
  readonly isMalformedResponse: boolean;

  constructor(params: {
    message: string;
    status?: number;
    detail?: string;
    retryAfterSeconds?: number | null;
    isNetworkError?: boolean;
    isMalformedResponse?: boolean;
  }) {
    super(params.message);
    this.name = 'KesslerApiError';
    this.status = params.status ?? 0;
    this.detail = params.detail ?? params.message;
    this.retryAfterSeconds = params.retryAfterSeconds ?? null;
    this.isNetworkError = Boolean(params.isNetworkError);
    this.isRateLimited = this.status === 429;
    this.isValidationError = this.status === 422;
    this.isConflict = this.status === 409;
    this.isGone = this.status === 410;
    this.isServiceUnavailable = this.status === 503;
    this.isMalformedResponse = Boolean(params.isMalformedResponse);
  }
}

function extractErrorDetail(payload: unknown, fallback: string): string {
  if (typeof payload === 'string' && payload.trim()) return payload;
  if (payload && typeof payload === 'object') {
    const rec = payload as Record<string, unknown>;
    if (typeof rec.detail === 'string') return rec.detail;
    if (Array.isArray(rec.detail)) {
      const first = rec.detail[0];
      if (first && typeof first === 'object' && 'msg' in first) {
        const loc = Array.isArray((first as { loc?: unknown }).loc)
          ? (first as { loc: unknown[] }).loc.join('.')
          : '';
        return `${loc ? `${loc}: ` : ''}${String((first as { msg: unknown }).msg)}`;
      }
    }
    if (rec.detail && typeof rec.detail === 'object') {
      const d = rec.detail as Record<string, unknown>;
      if (typeof d.message === 'string') return d.message;
    }
    if (typeof rec.message === 'string') return rec.message;
  }
  return fallback;
}

export async function apiFetchJson<T>(
  path: string,
  options: {
    method?: 'GET' | 'POST' | 'DELETE';
    body?: unknown;
    headers?: Record<string, string>;
    signal?: AbortSignal;
    timeoutMs?: number;
    validate?: (data: unknown) => data is T;
  } = {},
): Promise<T> {
  const method = options.method ?? 'GET';
  const timeoutMs = options.timeoutMs ?? 15000;
  const controller = new AbortController();
  const timeoutId = window.setTimeout(() => controller.abort(new DOMException('Request timed out', 'TimeoutError')), timeoutMs);

  const onExternalAbort = () => controller.abort(options.signal?.reason);
  if (options.signal) {
    if (options.signal.aborted) {
      window.clearTimeout(timeoutId);
      throw new DOMException('Aborted', 'AbortError');
    }
    options.signal.addEventListener('abort', onExternalAbort, { once: true });
  }

  const url = `${frontendEnv.apiBaseUrl}${path}`;
  const demoCode = getDemoAccessCode();
  const headers: Record<string, string> = {
    Accept: 'application/json',
    ...(demoCode ? { 'X-Kessler-Demo-Code': demoCode } : {}),
    ...(options.headers ?? {}),
  };
  let serializedBody: string | undefined;
  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json';
    serializedBody = JSON.stringify(options.body);
  }

  try {
    const res = await fetch(url, {
      method,
      headers,
      ...(serializedBody !== undefined ? { body: serializedBody } : {}),
      signal: controller.signal,
    });

    const text = await res.text();
    let parsed: unknown = null;
    if (text) {
      try {
        parsed = JSON.parse(text);
      } catch {
        throw new KesslerApiError({
          message: `Malformed JSON response from ${path}`,
          status: res.status,
          isMalformedResponse: true,
        });
      }
    }

    if (!res.ok) {
      if (res.status === 401) {
        notifyDemoAuthRequired();
      }
      const retryRaw = res.headers.get('Retry-After');
      const retryParsed = retryRaw ? Number.parseInt(retryRaw, 10) : NaN;
      const detail = extractErrorDetail(parsed, `HTTP ${res.status} from ${path}`);
      throw new KesslerApiError({
        message: detail,
        status: res.status,
        detail,
        retryAfterSeconds: Number.isFinite(retryParsed) ? retryParsed : null,
      });
    }

    if (options.validate && !options.validate(parsed)) {
      throw new KesslerApiError({
        message: `Incompatible response schema from ${path}`,
        status: res.status,
        isMalformedResponse: true,
      });
    }

    return parsed as T;
  } catch (err) {
    if (err instanceof KesslerApiError) throw err;
    if (err instanceof DOMException && err.name === 'AbortError') throw err;
    const msg = err instanceof Error ? err.message : 'Backend connection failed';
    throw new KesslerApiError({
      message: msg,
      status: 0,
      isNetworkError: true,
    });
  } finally {
    window.clearTimeout(timeoutId);
    options.signal?.removeEventListener('abort', onExternalAbort);
  }
}

import { request as httpRequest } from "node:http";
import { Readable } from "node:stream";

import { buildBackendAuthHeaders } from "@/lib/backend-auth";

export const DEFAULT_FORWARDED_HEADERS = [
  "accept-ranges",
  "cache-control",
  "content-length",
  "content-range",
  "content-disposition",
  "content-type",
  "etag",
  "last-modified",
  "x-trace-id",
] as const;

export function getBackendApiBaseUrl() {
  const apiUrl =
    process.env.BACKEND_INTERNAL_URL ||
    process.env.NEXT_PUBLIC_API_URL ||
    "http://localhost:8000";

  return apiUrl.replace(/\/$/, "");
}

export function buildBackendUrl(path: string) {
  return `${getBackendApiBaseUrl()}${path.startsWith("/") ? path : `/${path}`}`;
}

export async function fetchBackend(
  path: string,
  init: RequestInit & {
    userId?: string;
    extraHeaders?: HeadersInit;
  } = {},
) {
  const { userId, extraHeaders, headers, ...rest } = init;
  const url = buildBackendUrl(path);
  const allHeaders = {
    ...(userId ? buildBackendAuthHeaders(userId) : {}),
    ...Object.fromEntries(new Headers(headers ?? {})),
    ...Object.fromEntries(new Headers(extraHeaders ?? {})),
  };
  const method = (rest.method ?? "GET").toUpperCase();
  if (method !== "GET" && method !== "HEAD" && (rest.body == null || typeof rest.body === "string") && url.startsWith("http:")) {
    return requestWithoutTimeout(url, method, allHeaders, rest.body ?? undefined, rest.signal ?? undefined);
  }
  return fetch(url, { ...rest, headers: allHeaders });
}

/** fetch() gives up when the backend takes over 300 s to answer (undici's headersTimeout), while the backend
 * carries on: applying new settings to every clip, +30s or a raw export can take longer on a slow PC. */
function requestWithoutTimeout(
  url: string, method: string, headers: Record<string, string>, body: string | undefined, signal: AbortSignal | undefined,
): Promise<Response> {
  return new Promise((resolve, reject) => {
    const request = httpRequest(url, { method, headers, signal }, (response) => {
      const responseHeaders = new Headers();
      for (const [name, value] of Object.entries(response.headers)) {
        if (value !== undefined) responseHeaders.set(name, Array.isArray(value) ? value.join(", ") : value);
      }
      const status = response.statusCode ?? 502;
      const noBody = status === 204 || status === 304;
      if (noBody) response.resume();
      resolve(new Response(noBody ? null : (Readable.toWeb(response) as ReadableStream), { status, headers: responseHeaders }));
    });
    request.on("error", reject);
    request.end(body);
  });
}

export function createProxyResponse(
  upstream: Response,
  forwardedHeaders: readonly string[] = DEFAULT_FORWARDED_HEADERS,
) {
  const responseHeaders = new Headers();
  for (const headerName of forwardedHeaders) {
    const value = upstream.headers.get(headerName);
    if (value) {
      responseHeaders.set(headerName, value);
    }
  }

  return new Response(upstream.body, {
    status: upstream.status,
    headers: responseHeaders,
  });
}

export async function createTextProxyResponse(
  upstream: Response,
  contentTypeFallback = "application/json",
) {
  const body = await upstream.text();
  return new Response(body, {
    status: upstream.status,
    headers: {
      "Content-Type": upstream.headers.get("content-type") || contentTypeFallback,
      ...(upstream.headers.get("x-trace-id")
        ? { "x-trace-id": upstream.headers.get("x-trace-id") as string }
        : {}),
    },
  });
}

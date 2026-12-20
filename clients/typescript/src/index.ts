/**
 * Stream Sandstorm runs over SSE, list recent runs, and request cancellation.
 *
 * Example:
 *   const client = new SandstormClient({ baseUrl: "http://localhost:8000" });
 *   for await (const event of client.query({ prompt: "say hello" })) {
 *     console.log(event.data);
 *   }
 */

import type {
  CancelResponse,
  ClientOptions,
  HealthResponse,
  QueryRequest,
  Run,
  SSEEvent,
} from "./types.js";

export type * from "./types.js";

export class SandstormClient {
  readonly baseUrl: string;
  private readonly apiKey?: string;
  private readonly fetchImpl: typeof globalThis.fetch;

  constructor(options: ClientOptions) {
    if (!options.baseUrl) {
      throw new Error("SandstormClient: baseUrl is required");
    }
    this.baseUrl = options.baseUrl.replace(/\/+$/, "");
    this.apiKey = options.apiKey;
    this.fetchImpl = options.fetch ?? globalThis.fetch?.bind(globalThis);
    if (!this.fetchImpl) {
      throw new Error(
        "SandstormClient: no fetch available — pass options.fetch or upgrade to Node 18+",
      );
    }
  }

  private async request(path: string, init: RequestInit = {}): Promise<Response> {
    const headers = new Headers(init.headers);
    if (this.apiKey && path !== "/health") {
      headers.set("Authorization", `Bearer ${this.apiKey}`);
    }
    const resp = await this.fetchImpl(this.baseUrl + path, { ...init, headers });
    if (!resp.ok) {
      // Validation errors can echo the original prompt, file data and provider keys.
      await resp.body?.cancel().catch(() => {});
      throw new Error(`${init.method ?? "GET"} ${path} failed: ${resp.status} ${resp.statusText}`);
    }
    return resp;
  }

  /** Stream a run. Aborting fetch is separate from requesting server-side cancellation. */
  async *query(
    request: QueryRequest,
    options: { signal?: AbortSignal } = {},
  ): AsyncIterable<SSEEvent> {
    const resp = await this.request("/query", {
      method: "POST",
      signal: options.signal,
      headers: {
        "Content-Type": "application/json",
        Accept: "text/event-stream",
      },
      body: JSON.stringify(request),
    });
    if (!resp.body) {
      throw new Error("POST /query returned no body");
    }
    yield* parseSSEStream(resp.body);
  }

  async health(): Promise<HealthResponse> {
    const resp = await this.request("/health");
    return (await resp.json()) as HealthResponse;
  }

  async listRuns(limit = 50): Promise<Run[]> {
    if (!Number.isInteger(limit) || limit < 1 || limit > 1000) {
      throw new Error(
        `listRuns: limit must be an integer between 1 and 1000 (got ${limit})`,
      );
    }
    const resp = await this.request(`/runs?limit=${limit}`);
    return (await resp.json()) as Run[];
  }

  async cancelRun(runId: string): Promise<CancelResponse> {
    if (!runId || runId === "." || runId === "..") {
      throw new Error("cancelRun: runId is required");
    }
    const path = `/runs/${encodeURIComponent(runId)}/cancel`;
    const resp = await this.request(path, { method: "POST" });
    return (await resp.json()) as CancelResponse;
  }
}

/** Parse an SSE response body into typed events. */
async function* parseSSEStream(body: ReadableStream<Uint8Array>): AsyncIterable<SSEEvent> {
  // Scan bytes for CR, LF and CRLF. Count each event separately, even when
  // one network chunk contains many events. UTF-8 continuation bytes cannot
  // be mistaken for line breaks.
  // Sandstorm can emit one 25 MiB artifact as 33⅓ MiB of base64 plus JSON.
  const MAX_BUFFER_BYTES = 34 * 1024 * 1024;
  const decoder = new TextDecoder();
  let buffer = "";
  let eventBytes = 0;
  let atLineStart = true;
  let afterCR = false;
  // Breaking out of async iteration also cancels the underlying fetch body.
  for await (const chunk of body) {
    let start = 0;
    for (let i = 0; i < chunk.length; i++) {
      const byte = chunk[i];
      if (afterCR && byte === 10 && eventBytes === 0) {
        // The last event ended with CRLF, possibly across chunks.
        start = i + 1;
        afterCR = false;
        continue;
      }
      if (++eventBytes > MAX_BUFFER_BYTES) {
        throw new Error(
          `Sandstorm SSE: event exceeds ${MAX_BUFFER_BYTES} bytes without a terminator`,
        );
      }
      const newline = byte === 10 || byte === 13;
      if (newline && atLineStart && !(afterCR && byte === 10)) {
        buffer += decoder.decode(chunk.subarray(start, i), { stream: true });
        const parsed = parseSSEEvent(buffer);
        if (parsed) yield parsed;
        start = i + 1;
        buffer = "";
        eventBytes = 0;
      }
      atLineStart = newline;
      afterCR = byte === 13;
    }
    buffer += decoder.decode(chunk.subarray(start), { stream: true });
  }
}

function parseSSEEvent(raw: string): SSEEvent | null {
  const lines = raw.split(/\r\n?|\n/);
  const dataLines: string[] = [];
  let event: string | undefined;
  for (const line of lines) {
    if (!line || line.startsWith(":")) continue; // comments / keepalives
    const colon = line.indexOf(":");
    const field = colon < 0 ? line : line.slice(0, colon);
    const value = colon < 0 ? "" : line.slice(colon + 1).replace(/^ /, "");
    if (field === "data") dataLines.push(value);
    if (field === "event") event = value || undefined;
  }
  if (dataLines.length === 0) return null;
  const data = dataLines.join("\n");
  let json: unknown = null;
  try {
    json = JSON.parse(data);
  } catch {
    // non-JSON SSE payload: leave `json` null
  }
  return { data, json, event };
}

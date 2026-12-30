/** Browser/Node shared wire layer. No Electron, filesystem or process imports. */
import type { OutboundEvent } from "./contracts";

export type WorkbenchRequest = {
  path: string;
  method?: "GET" | "POST" | "PUT" | "DELETE";
  body?: unknown;
  requestId?: string;
};
export type WorkbenchReply = { status: number; body: any };
export type StreamOptions = {
  sessionId?: string;
  types?: readonly string[];
  lastEventId?: number;
  signal?: AbortSignal;
  reconnect?: boolean;
};
export interface WorkbenchTransport {
  request(request: WorkbenchRequest, attachmentFile?: File): Promise<WorkbenchReply>;
  events?(options?: StreamOptions): AsyncIterable<OutboundEvent>;
}

export class ModotError extends Error {
  constructor(public status: number, public body: Record<string, unknown>) {
    super(String(body.error ?? body.code ?? ("HTTP " + status)));
  }
}

async function* frames(stream: ReadableStream<Uint8Array>) {
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    for (;;) {
      const next = await reader.read();
      if (next.done) return; // Never commit a partially received event.
      buffer += decoder.decode(next.value, { stream: true });
      let end;
      while ((end = /\r?\n\r?\n/.exec(buffer))) {
        const frame = buffer.slice(0, end.index);
        buffer = buffer.slice(end.index + end[0].length);
        const data = frame.split(/\r?\n/).filter(line => line.startsWith("data:"))
          .map(line => line.slice(5).trimStart()).join("\n");
        if (data) yield JSON.parse(data) as OutboundEvent;
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export class HttpTransport implements WorkbenchTransport {
  readonly baseUrl: string;
  readonly #token: string;

  constructor(baseUrl: string, token: string) {
    const url = new URL(baseUrl);
    if (url.protocol !== "http:" || !["127.0.0.1", "[::1]"].includes(url.hostname)
        || url.username || url.password || url.pathname !== "/" || url.search || url.hash || !token.trim()) {
      throw new Error("A loopback HTTP origin and a token are required");
    }
    this.baseUrl = url.origin;
    this.#token = token.trim();
  }

  private fetch(path: string, init: RequestInit, extra: Record<string, string>) {
    if (!path.startsWith("/api/")) throw new Error("Expected an absolute API path");
    return fetch(this.baseUrl + path, {
      ...init, redirect: "error", credentials: "omit", cache: "no-store",
      headers: { Authorization: "Bearer " + this.#token, "X-Harness-Client-Version": "2", ...extra },
    });
  }

  async request({ path, method = "GET", body, requestId }: WorkbenchRequest, attachmentFile?: File) {
    // A browser has no native file path. Let the existing uploader copy the File in chunks.
    if (attachmentFile !== undefined) {
      return { status: 400, body: { ok: false, code: "attachment_pathless" } };
    }
    const response = await this.fetch(path, { method, body: JSON.stringify(body) }, {
      ...(body === undefined ? {} : { "Content-Type": "application/json" }),
      ...(requestId ? { "X-Request-ID": requestId } : {}),
    });
    return { status: response.status, body: await response.json() };
  }

  async *events(options: StreamOptions = {}): AsyncGenerator<OutboundEvent> {
    const { signal, sessionId, types, reconnect = true } = options;
    const query = new URLSearchParams();
    if (sessionId) query.set("sessionId", sessionId);
    if (types?.length) query.set("types", types.join(","));
    let cursor = options.lastEventId;
    do {
      if (signal?.aborted) return;
      try {
        const response = await this.fetch("/api/v2/events/stream?" + query, { signal }, {
          Accept: "text/event-stream",
          ...(cursor === undefined ? {} : { "Last-Event-ID": String(cursor) }),
        });
        if (!response.ok) throw new ModotError(response.status, await response.json());
        if (!response.body || !response.headers.get("content-type")?.startsWith("text/event-stream")) {
          throw new Error("Expected an SSE response");
        }
        for await (const event of frames(response.body)) {
          cursor = event.id;
          yield event;
        }
      } catch (error) {
        if (signal?.aborted) return;
        if (!reconnect || !(error instanceof TypeError)) throw error;
      }
      if (!reconnect || signal?.aborted) return;
      await new Promise(resolve => setTimeout(resolve, 250));
    } while (!signal?.aborted);
  }
}

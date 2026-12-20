import type {
  EvidenceContextResponse,
  FollowUpRecord,
  ResearchMode,
  RunEvent,
  RunView,
  TelemetryResponse,
} from "./types";

const API_BASE = (import.meta.env.VITE_API_BASE as string | undefined) || "";

export class ApiError extends Error {
  status: number;
  detail: string;

  constructor(status: number, detail: string) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

export async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers || {}),
    },
  });
  if (!response.ok) {
    let detail = `请求失败 (${response.status})`;
    try {
      const data = await response.json();
      if (typeof data?.detail === "string") {
        detail = data.detail;
      } else if (Array.isArray(data?.detail)) {
        detail = data.detail.map((item: { msg?: string }) => item.msg || "").join("；");
      }
    } catch {
      // ignore non-JSON error bodies
    }
    throw new ApiError(response.status, detail);
  }
  return (await response.json()) as T;
}

export async function createSession(mode: ResearchMode): Promise<{ session_id: string; mode: ResearchMode }> {
  return requestJson("/sessions", {
    method: "POST",
    body: JSON.stringify({ mode }),
  });
}

export async function createRun(
  sessionId: string,
  payload: Record<string, unknown>,
): Promise<RunView> {
  return requestJson(`/sessions/${encodeURIComponent(sessionId)}/runs`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getRun(runId: string): Promise<RunView> {
  return requestJson(`/runs/${encodeURIComponent(runId)}`);
}

export async function reviseSpec(
  runId: string,
  payload: { subject_version: number; draft?: Record<string, unknown>; message?: string },
): Promise<RunView> {
  return requestJson(`/runs/${encodeURIComponent(runId)}/spec`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

export async function revisePlan(
  runId: string,
  payload: { subject_version: number; draft?: Record<string, unknown>; message?: string },
): Promise<RunView> {
  return requestJson(`/runs/${encodeURIComponent(runId)}/plan`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

export async function submitDecision(
  runId: string,
  payload: {
    approval_id: string;
    subject_version: number;
    subject_hash: string;
    decision_id: string;
    background?: boolean;
  },
): Promise<{ run_id: string; approval_id: string; decision_id: string; state: string; revision?: number }> {
  return requestJson(`/runs/${encodeURIComponent(runId)}/decisions`, {
    method: "POST",
    body: JSON.stringify({ background: true, ...payload }),
  });
}

export async function stopRun(runId: string): Promise<RunView | Record<string, unknown>> {
  return requestJson(`/runs/${encodeURIComponent(runId)}/stop`, {
    method: "POST",
  });
}

export async function cancelRun(runId: string): Promise<RunView | Record<string, unknown>> {
  return requestJson(`/runs/${encodeURIComponent(runId)}/cancel`, {
    method: "POST",
  });
}

export async function fetchEvidenceContext(
  runId: string,
  evidenceId: string,
  before = 0,
  after = 0,
): Promise<EvidenceContextResponse> {
  const params = new URLSearchParams({
    before: String(before),
    after: String(after),
  });
  return requestJson(
    `/runs/${encodeURIComponent(runId)}/evidence/${encodeURIComponent(evidenceId)}?${params.toString()}`,
  );
}

export async function fetchTelemetry(runId: string): Promise<TelemetryResponse> {
  return requestJson(`/runs/${encodeURIComponent(runId)}/telemetry`);
}

export async function fetchEvents(runId: string, after = 0, limit = 300): Promise<RunEvent[]> {
  return requestJson(`/runs/${encodeURIComponent(runId)}/events?after=${after}&limit=${limit}`);
}

export async function createFollowUp(
  runId: string,
  question: string,
  budgetMicro?: number,
): Promise<FollowUpRecord> {
  const payload: Record<string, unknown> = { question };
  if (typeof budgetMicro === "number" && budgetMicro > 0) {
    payload.budget_micro = budgetMicro;
  }
  return requestJson(`/runs/${encodeURIComponent(runId)}/followups`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function listFollowUps(runId: string): Promise<FollowUpRecord[]> {
  return requestJson(`/runs/${encodeURIComponent(runId)}/followups`);
}

const CURSOR_PREFIX = "repo_research_sse_seq:";

export function getStoredCursor(runId: string): number {
  try {
    const raw = window.sessionStorage.getItem(`${CURSOR_PREFIX}${runId}`);
    const parsed = raw ? Number.parseInt(raw, 10) : 0;
    return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
  } catch {
    return 0;
  }
}

export function setStoredCursor(runId: string, seq: number): void {
  try {
    window.sessionStorage.setItem(`${CURSOR_PREFIX}${runId}`, String(seq));
  } catch {
    // ignore storage quota errors
  }
}

export interface StreamHandlers {
  onEvent: (event: RunEvent) => void;
  onStatusChange?: (connected: boolean) => void;
}

/**
 * Gapless SSE subscriber using explicit HTTP `Last-Event-ID` header and strict monotonic `seq` deduplication.
 * Heartbeat comment frames (`: heartbeat`) never consume or advance `seq`.
 */
export function subscribeRunEvents(
  runId: string,
  initialCursor: number,
  handlers: StreamHandlers,
): () => void {
  let cancelled = false;
  let maxSeq = Math.max(0, initialCursor, getStoredCursor(runId));
  let activeController: AbortController | null = null;
  let reconnectTimer: number | null = null;

  const emitIfFresh = (candidate: RunEvent) => {
    if (typeof candidate.seq !== "number" || !Number.isInteger(candidate.seq)) {
      return;
    }
    if (candidate.seq <= maxSeq) {
      return;
    }
    maxSeq = candidate.seq;
    setStoredCursor(runId, maxSeq);
    handlers.onEvent(candidate);
  };

  const connect = async () => {
    if (cancelled) return;
    const controller = new AbortController();
    activeController = controller;
    const headers: Record<string, string> = {
      Accept: "text/event-stream",
    };
    if (maxSeq > 0) {
      headers["Last-Event-ID"] = String(maxSeq);
    }

    try {
      const response = await fetch(
        `${API_BASE}/runs/${encodeURIComponent(runId)}/events/stream`,
        {
          method: "GET",
          headers,
          signal: controller.signal,
        },
      );
      if (!response.ok || !response.body) {
        throw new Error(`SSE unavailable (${response.status})`);
      }
      handlers.onStatusChange?.(true);
      const reader = response.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";
      let eventId: number | null = null;
      let eventType = "";
      let dataLines: string[] = [];

      const flushFrame = () => {
        if (dataLines.length === 0) {
          eventId = null;
          eventType = "";
          return;
        }
        const raw = dataLines.join("\n");
        dataLines = [];
        const frameId = eventId;
        const frameType = eventType;
        eventId = null;
        eventType = "";
        try {
          const parsed = JSON.parse(raw) as Record<string, unknown>;
          const seq =
            typeof parsed.seq === "number"
              ? parsed.seq
              : frameId !== null
                ? frameId
                : NaN;
          const type =
            typeof parsed.type === "string" && parsed.type
              ? parsed.type
              : frameType || "EVENT";
          if (Number.isInteger(seq)) {
            emitIfFresh({ ...parsed, seq, type });
          }
        } catch {
          // ignore malformed frames
        }
      };

      while (!cancelled) {
        const { value, done } = await reader.read();
        if (done) {
          buffer += decoder.decode();
          break;
        }
        buffer += decoder.decode(value, { stream: true });
        let newlineIdx = buffer.indexOf("\n");
        while (newlineIdx !== -1) {
          const line = buffer.slice(0, newlineIdx).replace(/\r$/, "");
          buffer = buffer.slice(newlineIdx + 1);
          if (line === "") {
            flushFrame();
          } else if (line.startsWith(":")) {
            // SSE comment / heartbeat — intentionally never mutates `seq`
          } else if (line.startsWith("id:")) {
            const parsedId = Number.parseInt(line.slice(3).trim(), 10);
            if (Number.isFinite(parsedId)) {
              eventId = parsedId;
            }
          } else if (line.startsWith("event:")) {
            eventType = line.slice(6).trim();
          } else if (line.startsWith("data:")) {
            dataLines.push(line.slice(5).replace(/^ /, ""));
          }
          newlineIdx = buffer.indexOf("\n");
        }
      }
      if (buffer.trim()) {
        for (const rawLine of buffer.split("\n")) {
          const line = rawLine.replace(/\r$/, "");
          if (line.startsWith("data:")) {
            dataLines.push(line.slice(5).replace(/^ /, ""));
          } else if (line.startsWith("id:")) {
            const parsedId = Number.parseInt(line.slice(3).trim(), 10);
            if (Number.isFinite(parsedId)) eventId = parsedId;
          } else if (line.startsWith("event:")) {
            eventType = line.slice(6).trim();
          }
        }
      }
      flushFrame();
    } catch {
      // Fall back to /events polling on transient disconnect before reconnecting SSE
      if (!cancelled) {
        handlers.onStatusChange?.(false);
        try {
          const missed = await fetchEvents(runId, maxSeq);
          for (const item of missed) {
            emitIfFresh(item);
          }
        } catch {
          // ignore offline gap; next retry will send Last-Event-ID: maxSeq
        }
      }
    }

    if (!cancelled) {
      reconnectTimer = window.setTimeout(() => {
        void connect();
      }, 600);
    }
  };

  void connect();

  return () => {
    cancelled = true;
    if (reconnectTimer !== null) {
      window.clearTimeout(reconnectTimer);
    }
    activeController?.abort();
  };
}

import type { BoundaryEnvelope } from "@/types/api";

export type WsConnectionState = "connecting" | "connected" | "reconnecting" | "disconnected";

export interface EventStreamOptions {
  onEvent: (envelope: BoundaryEnvelope) => void;
  onStatusChange: (status: WsConnectionState) => void;
  url?: string;
}

export function buildEventsWsUrl(): string {
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${window.location.host}/_veritwin/ws/events`;
}

export function connectEventStream({
  onEvent,
  onStatusChange,
  url,
}: EventStreamOptions): () => void {
  let disposed = false;
  let socket: WebSocket | null = null;
  let retryTimer: ReturnType<typeof setTimeout> | null = null;
  let attempt = 0;

  const targetUrl = url ?? buildEventsWsUrl();

  function scheduleReconnect() {
    if (disposed) return;
    onStatusChange("reconnecting");
    const delayMs = Math.min(1000 * 2 ** attempt, 8000);
    attempt += 1;
    retryTimer = setTimeout(() => {
      connect();
    }, delayMs);
  }

  function connect() {
    if (disposed) return;
    onStatusChange(attempt === 0 ? "connecting" : "reconnecting");
    try {
      socket = new WebSocket(targetUrl);
    } catch {
      scheduleReconnect();
      return;
    }

    socket.onopen = () => {
      if (disposed) return;
      attempt = 0;
      onStatusChange("connected");
    };

    socket.onmessage = (message) => {
      if (disposed) return;
      try {
        const parsed = JSON.parse(String(message.data)) as BoundaryEnvelope;
        if (parsed && typeof parsed.step_index === "number") {
          onEvent(parsed);
        }
      } catch {
        // Ignore malformed event frames.
      }
    };

    socket.onerror = () => {
      if (disposed) return;
      socket?.close();
    };

    socket.onclose = () => {
      if (disposed) return;
      scheduleReconnect();
    };
  }

  connect();

  return () => {
    disposed = true;
    if (retryTimer !== null) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
    if (socket !== null) {
      socket.onopen = null;
      socket.onmessage = null;
      socket.onerror = null;
      socket.onclose = null;
      socket.close();
      socket = null;
    }
    onStatusChange("disconnected");
  };
}

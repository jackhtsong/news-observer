import { NextRequest, NextResponse } from "next/server";
import { events, links } from "@/lib/fixtures";
export const dynamic = "force-dynamic";

type Context = { params: Promise<{ path: string[] }> };
const DEFAULT_TIMEOUT_MS = 15000;
const dataMode = () => process.env.DATA_MODE ?? "fixture";
const responseHeaders = () => ({ "X-Data-Mode": dataMode(), "Cache-Control": "no-store" });

function proxyTimeoutMs(): number {
  const raw = process.env.API_PROXY_TIMEOUT_MS?.trim();
  if (!raw || !/^\d+$/.test(raw)) return DEFAULT_TIMEOUT_MS;
  const parsed = Number.parseInt(raw, 10);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : DEFAULT_TIMEOUT_MS;
}

function formatCause(cause: unknown): string | undefined {
  if (cause == null) return undefined;
  const code = typeof cause === "object" && "code" in cause && typeof cause.code === "string" && cause.code
    ? `code=${cause.code}`
    : undefined;
  if (cause instanceof Error) {
    const label = cause.message ? `${cause.name}: ${cause.message}` : cause.name;
    return code ? `${label} (${code})` : label;
  }
  const text = String(cause);
  return code ? `${text} (${code})` : text;
}

async function forward(request: NextRequest, path: string[]) {
  const headers = responseHeaders();
  const startedAt = Date.now();
  const timeoutMs = proxyTimeoutMs();
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  const signal = request.signal && typeof AbortSignal.any === "function"
    ? AbortSignal.any([request.signal, timeoutSignal])
    : timeoutSignal;
  const routePath = `/${path.map(encodeURIComponent).join("/")}`;
  try {
    const base = (process.env.API_BASE_URL ?? "http://127.0.0.1:43124").replace(/\/$/, "");
    const url = `${base}${routePath}${request.nextUrl.search}`;
    const upstream = await fetch(url, { cache: "no-store", signal });
    return new Response(upstream.body, {
      status: upstream.status,
      headers: { ...headers, "Content-Type": upstream.headers.get("Content-Type") ?? "application/json" },
    });
  } catch (error) {
    const elapsedMs = Date.now() - startedAt;
    const isTimeout = (error instanceof Error && error.name === "TimeoutError") || timeoutSignal.aborted;
    if (isTimeout) {
      console.error(`[api-proxy] upstream timeout path=${routePath} elapsedMs=${elapsedMs} timeoutMs=${timeoutMs}`);
      return NextResponse.json(
        { error: "FastAPI timed out waiting for a response.", cause: "timeout" },
        { status: 504, headers },
      );
    }
    const errName = error instanceof Error ? error.name : typeof error;
    const errMessage = error instanceof Error ? error.message : String(error);
    const errCause = error instanceof Error && "cause" in error ? formatCause(error.cause) : undefined;
    console.error(
      `[api-proxy] upstream unreachable path=${routePath} elapsedMs=${elapsedMs} error=${errName}: ${errMessage}` +
      (errCause ? ` cause=${errCause}` : ""),
    );
    return NextResponse.json(
      { error: "FastAPI is unreachable. Check API_BASE_URL and start the backend.", cause: "unreachable" },
      { status: 502, headers },
    );
  }
}

export async function GET(request: NextRequest, context: Context) {
  const { path } = await context.params;
  const allowed = ((path[0] === "health" || path[0] === "links") && path.length === 1) ||
    (path[0] === "events" && (path.length <= 2 || (path.length === 3 && path[2] === "links")));
  if (!allowed) return NextResponse.json({ error: "Not found" }, { status: 404 });
  const mode = dataMode();
  const headers = responseHeaders();
  if (mode === "fixture") {
    if (path[0] === "health") return NextResponse.json({ status: "ok", mode, backendConnected: false }, { headers });
    if (path[0] === "links") return NextResponse.json(
      links.map((link) => ({ ...link, rationale: "", citations: [], model: "" })),
      { headers },
    );
    if (path.length === 1) return NextResponse.json({
      generatedAt: new Date().toISOString(),
      sourceStatus: { news: "fixture", gdelt: "fixture" },
      events, nextCursor: null,
    }, { headers });
    const event = events.find((item) => item.id === path[1]);
    if (!event) return NextResponse.json({ error: "Event not found" }, { status: 404, headers });
    return NextResponse.json(path.length === 2 ? event : links.filter(
      (link) => link.sourceId === event.id || link.targetId === event.id,
    ), { headers });
  }
  if (mode !== "api") return NextResponse.json({ error: "DATA_MODE must be fixture or api" }, { status: 500, headers });
  return forward(request, path);
}

import type { events } from "./fixtures";
import { withBasePath } from "./base-path";
export type Event = Omit<(typeof events)[number], "sourceUrl" | "imageUrl" | "summary" | "rawRef"> & {
  sourceUrl: string | null;
  /** Article thumbnail, loaded directly from the publisher; null when none is known. */
  imageUrl: string | null;
  summary: string | null;
  rawRef: string | null;
  /** Kind-table columns (e.g. conflict actors and location); empty for news. */
  attributes?: Record<string, unknown>;
};
/** News↔news links store scores in citations; other links store a list. */
export type LinkScores = { plausibility?: number; evidence?: number; verdict?: string; world_knowledge?: string[] };
/** A relationship hypothesis between two events (packages/schema/link.schema.json). */
export type EventLink = {
  id: string; sourceId: string; targetId: string; relation: string; confidence: number;
  rationale: string; citations: unknown[] | LinkScores; model: string;
};
export type EventsResponse = {
  generatedAt: string;
  sourceStatus: Record<string, string>;
  events: Event[];
  nextCursor: string | null;
};
export type LoadedEvents = { data: EventsResponse; mode: string };
/** Load every page. `onFirstPage` gets the newest events early, while the rest still load. */
export async function getEvents(signal?: AbortSignal, onFirstPage?: (loaded: LoadedEvents) => void): Promise<LoadedEvents> {
  // A refresh can invalidate a cursor. Discard the partial dataset and retry
  // once, so the globe never combines pages from different snapshots.
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const collected: Event[] = [];
    const seen = new Set<string>();
    let cursor: string | null = null;
    while (true) {
      signal?.throwIfAborted();
      const query = cursor ? `?${new URLSearchParams({ cursor })}` : "";
      const response = await fetch(withBasePath(`/api/events${query}`), { signal, cache: "no-store" });
      if (response.status === 409 && attempt === 0) break;
      if (!response.ok) {
        const body = await response.json().catch(() => null);
        const source = body?.detail?.failingSource;
        const suffix = typeof source === "string" ? ` Source: ${source}.` : "";
        throw new Error(`Events request failed (${response.status}).${suffix} Check the API connection.`);
      }
      const page = (await response.json()) as EventsResponse;
      collected.push(...page.events);
      const samples = page.sourceStatus.news === "fixture" && page.sourceStatus.gdelt === "fixture";
      const mode = samples ? "fixture" : response.headers.get("X-Data-Mode") ?? "unknown";
      if (!page.nextCursor) return { data: { ...page, events: collected }, mode };
      if (!cursor && !signal?.aborted) onFirstPage?.({ data: page, mode });
      if (seen.has(page.nextCursor)) throw new Error("The API repeated an event cursor. Retry loading events.");
      seen.add(page.nextCursor);
      cursor = page.nextCursor;
    }
  }
  throw new Error("Events changed while loading. Retry loading events.");
}

async function readLinks(response: Response): Promise<EventLink[]> {
  const links: unknown = await response.json();
  if (!Array.isArray(links) || links.some(link => !link || typeof link.sourceId !== "string" || typeof link.targetId !== "string")) {
    throw new Error("The backend returned an invalid event links response.");
  }
  return links as EventLink[];
}

/** Load backend relationship hypotheses for either end of an event link. */
export async function getEventLinks(eventId: string, signal?: AbortSignal): Promise<EventLink[]> {
  const response = await fetch(withBasePath(`/api/events/${encodeURIComponent(eventId)}/links`), { signal, cache: "no-store" });
  if (!response.ok) throw new Error(`Related events request failed (${response.status}).`);
  return readLinks(response);
}

/** Load every relationship hypothesis once, so hovering a pin never waits on the network. */
export async function getLinks(signal?: AbortSignal): Promise<EventLink[]> {
  const response = await fetch(withBasePath("/api/links"), { signal, cache: "no-store" });
  if (!response.ok) throw new Error(`Links request failed (${response.status}).`);
  return readLinks(response);
}

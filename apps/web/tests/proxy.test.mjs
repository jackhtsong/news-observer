import { afterEach, mock, test } from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import ts from "typescript";

const compile = (code) => ts.transpileModule(code, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
}).outputText;

const asModule = (code) => `data:text/javascript;base64,${Buffer.from(code).toString("base64")}`;

// Minimal next/server stub so route.ts executes under node:test without Next.js runtime.
const nextServerSource = `
export class NextRequest extends Request {
  constructor(input, init) {
    super(input, init);
    this.nextUrl = new URL(typeof input === "string" ? input : input.url);
  }
}
export class NextResponse extends Response {
  static json(data, init = {}) {
    const headers = new Headers(init.headers);
    if (!headers.has("content-type")) headers.set("content-type", "application/json");
    return new NextResponse(JSON.stringify(data), { ...init, headers });
  }
}
`;
const nextServerUrl = asModule(nextServerSource);
const { NextRequest } = await import(nextServerUrl);

const srcRoot = new URL("../src/", import.meta.url);
const compiledCache = new Map();

function resolveLocalFile(specifier, fromUrl) {
  let base;
  if (specifier.startsWith("@/")) {
    base = new URL(specifier.slice(2), srcRoot);
  } else if (specifier.startsWith("./") || specifier.startsWith("../")) {
    base = new URL(specifier, fromUrl);
  } else {
    return null;
  }
  const candidates = [
    base,
    new URL(`${base.href}.ts`),
    new URL(`${base.href}.tsx`),
    new URL(`${base.href}.json`),
    new URL(`${base.href}/index.ts`),
  ];
  for (const candidate of candidates) {
    if (existsSync(fileURLToPath(candidate))) return candidate;
  }
  return null;
}

function bundleModule(fileUrl) {
  const key = fileUrl.href;
  if (compiledCache.has(key)) return compiledCache.get(key);
  if (key.endsWith(".json")) {
    const dataUrl = asModule(`export default ${readFileSync(fileUrl, "utf8")};`);
    compiledCache.set(key, dataUrl);
    return dataUrl;
  }
  let code = compile(readFileSync(fileUrl, "utf8"));
  code = code.replaceAll("import.meta.url", JSON.stringify(fileUrl.href));
  code = code.replace(
    /(\b(?:import|export)\b[^"']*?\bfrom\s*)(["'])([^"']+)\2(?:\s*(?:with|assert)\s*\{[^}]*\})?/g,
    (full, prefix, _quote, spec) => {
      if (spec === "next/server") return `${prefix}${JSON.stringify(nextServerUrl)}`;
      const resolved = resolveLocalFile(spec, fileUrl);
      if (resolved) return `${prefix}${JSON.stringify(bundleModule(resolved))}`;
      return full;
    },
  );
  const dataUrl = asModule(code);
  compiledCache.set(key, dataUrl);
  return dataUrl;
}

const routeFileUrl = new URL("../src/app/api/[...path]/route.ts", import.meta.url);
const routeBaseCode = Buffer.from(bundleModule(routeFileUrl).split(",")[1], "base64").toString("utf8");
let loadCounter = 0;
async function loadRoute() {
  loadCounter += 1;
  return import(asModule(`${routeBaseCode}\n// load=${loadCounter}\n`));
}

const savedEnv = {
  DATA_MODE: process.env.DATA_MODE,
  API_PROXY_TIMEOUT_MS: process.env.API_PROXY_TIMEOUT_MS,
  API_BASE_URL: process.env.API_BASE_URL,
};

afterEach(() => {
  mock.restoreAll();
  for (const [key, val] of Object.entries(savedEnv)) {
    if (val === undefined) delete process.env[key];
    else process.env[key] = val;
  }
});

function formatLogArgs(args) {
  return args.map((a) => {
    if (a instanceof Error) {
      const cause = a.cause instanceof Error ? `${a.cause.message} ${a.cause.code ?? ""}` : String(a.cause ?? "");
      return `${a.name}: ${a.message} ${cause}`;
    }
    if (typeof a === "object" && a !== null) {
      try { return JSON.stringify(a); } catch { return String(a); }
    }
    return String(a);
  }).join(" ");
}

test("returns 504 with cause=timeout and logs the real cause when upstream times out", async () => {
  process.env.DATA_MODE = "api";
  process.env.API_PROXY_TIMEOUT_MS = "25";
  process.env.API_BASE_URL = "http://127.0.0.1:43124";

  const errorLogs = [];
  mock.method(console, "error", (...args) => errorLogs.push(formatLogArgs(args)));
  mock.method(globalThis, "fetch", (_url, options) => new Promise((_resolve, reject) => {
    assert.ok(options?.signal, "proxy must pass an AbortSignal to fetch");
    const onAbort = () => reject(
      options.signal.reason ?? Object.assign(new Error("The operation was aborted due to timeout"), { name: "TimeoutError" })
    );
    if (options.signal.aborted) return onAbort();
    options.signal.addEventListener("abort", onAbort, { once: true });
  }));

  const { GET } = await loadRoute();
  const req = new NextRequest("http://localhost:3000/api/events");
  const res = await GET(req, { params: Promise.resolve({ path: ["events"] }) });

  assert.equal(res.status, 504);
  const body = await res.json();
  assert.equal(body.cause, "timeout");
  assert.match(String(body.error ?? body.detail ?? ""), /timed?\s*out/i);
  assert.ok(errorLogs.length > 0, "console.error must log timeout details");
  const combined = errorLogs.join("\n");
  assert.match(combined, /events/i);
  assert.match(combined, /time\s*out|timed\s*out|timeout|25/i);
});

test("returns 502 with cause=unreachable and logs ECONNREFUSED when backend is unreachable", async () => {
  process.env.DATA_MODE = "api";
  process.env.API_BASE_URL = "http://127.0.0.1:43124";

  const errorLogs = [];
  mock.method(console, "error", (...args) => errorLogs.push(formatLogArgs(args)));
  mock.method(globalThis, "fetch", async () => {
    throw new TypeError("fetch failed", {
      cause: Object.assign(new Error("connect ECONNREFUSED"), { code: "ECONNREFUSED" }),
    });
  });

  const { GET } = await loadRoute();
  const req = new NextRequest("http://localhost:3000/api/events");
  const res = await GET(req, { params: Promise.resolve({ path: ["events"] }) });

  assert.equal(res.status, 502);
  const body = await res.json();
  assert.equal(body.cause, "unreachable");
  assert.ok(errorLogs.length > 0, "console.error must log backend connection failure");
  const combined = errorLogs.join("\n");
  assert.match(combined, /ECONNREFUSED|fetch failed/i);
});

test("returns 502 and still logs ECONNREFUSED when error.cause has an empty message and code set", async () => {
  process.env.DATA_MODE = "api";
  process.env.API_BASE_URL = "http://127.0.0.1:43124";

  const errorLogs = [];
  mock.method(console, "error", (...args) => {
    errorLogs.push(
      args.map((a) => (typeof a === "string" ? a : (a instanceof Error ? `${a.name}: ${a.message}` : JSON.stringify(a)))).join(" "),
    );
  });
  mock.method(globalThis, "fetch", async () => {
    throw new TypeError("fetch failed", {
      cause: Object.assign(new Error(""), { code: "ECONNREFUSED" }),
    });
  });

  const { GET } = await loadRoute();
  const req = new NextRequest("http://localhost:3000/api/events");
  const res = await GET(req, { params: Promise.resolve({ path: ["events"] }) });

  assert.equal(res.status, 502);
  const body = await res.json();
  assert.equal(body.cause, "unreachable");
  assert.ok(errorLogs.length > 0, "console.error must log connection failure");
  assert.match(errorLogs.join("\n"), /ECONNREFUSED/);
});

test("passes through upstream HTTP statuses with X-Data-Mode and Cache-Control headers", async () => {
  process.env.DATA_MODE = "api";
  process.env.API_BASE_URL = "http://127.0.0.1:43124";

  const seenUrls = [];
  const replies = [
    Response.json({ detail: "Events changed; restart pagination without a cursor" }, { status: 409 }),
    Response.json({ detail: { failingSource: "database" } }, { status: 503 }),
  ];
  mock.method(globalThis, "fetch", async (url) => {
    seenUrls.push(String(url));
    return replies.shift();
  });

  const { GET } = await loadRoute();

  const res409 = await GET(
    new NextRequest("http://localhost:3000/api/events?cursor=old&limit=10"),
    { params: Promise.resolve({ path: ["events"] }) },
  );
  assert.equal(res409.status, 409);
  assert.equal(res409.headers.get("X-Data-Mode"), "api");
  assert.equal(res409.headers.get("Cache-Control"), "no-store");
  assert.deepEqual(await res409.json(), { detail: "Events changed; restart pagination without a cursor" });
  assert.match(seenUrls[0], /\/events\?cursor=old&limit=10$/);

  const res503 = await GET(
    new NextRequest("http://localhost:3000/api/events"),
    { params: Promise.resolve({ path: ["events"] }) },
  );
  assert.equal(res503.status, 503);
  assert.equal(res503.headers.get("X-Data-Mode"), "api");
  assert.equal(res503.headers.get("Cache-Control"), "no-store");
  assert.deepEqual(await res503.json(), { detail: { failingSource: "database" } });
});

test("rejects disallowed paths with 404 without calling upstream fetch", async () => {
  process.env.DATA_MODE = "api";
  process.env.API_BASE_URL = "http://127.0.0.1:43124";

  const fetchMock = mock.method(globalThis, "fetch", async () => {
    assert.fail("disallowed paths must not reach upstream fetch");
  });

  const { GET } = await loadRoute();
  for (const path of [["admin"], ["events", "abc", "delete"], ["..", "etc", "passwd"]]) {
    const res = await GET(
      new NextRequest(`http://localhost:3000/api/${path.join("/")}`),
      { params: Promise.resolve({ path }) },
    );
    assert.equal(res.status, 404, `expected 404 for /${path.join("/")}`);
  }
  assert.equal(fetchMock.mock.callCount(), 0);
});

test("fixture mode serves /health, /events, /links, /events/{id}, and /events/{id}/links without network", async () => {
  process.env.DATA_MODE = "fixture";
  const fetchMock = mock.method(globalThis, "fetch", async () => {
    assert.fail("fixture mode must not call upstream fetch");
  });

  const { GET } = await loadRoute();

  const healthRes = await GET(
    new NextRequest("http://localhost:3000/api/health"),
    { params: Promise.resolve({ path: ["health"] }) },
  );
  assert.equal(healthRes.status, 200);
  const health = await healthRes.json();
  assert.equal(health.status, "ok");
  assert.equal(health.mode, "fixture");

  const eventsRes = await GET(
    new NextRequest("http://localhost:3000/api/events"),
    { params: Promise.resolve({ path: ["events"] }) },
  );
  assert.equal(eventsRes.status, 200);
  const eventsBody = await eventsRes.json();
  assert.ok(Array.isArray(eventsBody.events) && eventsBody.events.length > 0);

  const linksRes = await GET(
    new NextRequest("http://localhost:3000/api/links"),
    { params: Promise.resolve({ path: ["links"] }) },
  );
  assert.equal(linksRes.status, 200);
  assert.ok(Array.isArray(await linksRes.json()));

  const firstId = eventsBody.events[0].id;
  const detailRes = await GET(
    new NextRequest(`http://localhost:3000/api/events/${encodeURIComponent(firstId)}`),
    { params: Promise.resolve({ path: ["events", firstId] }) },
  );
  assert.equal(detailRes.status, 200);
  assert.equal((await detailRes.json()).id, firstId);

  const eventLinksRes = await GET(
    new NextRequest(`http://localhost:3000/api/events/${encodeURIComponent(firstId)}/links`),
    { params: Promise.resolve({ path: ["events", firstId, "links"] }) },
  );
  assert.equal(eventLinksRes.status, 200);
  assert.ok(Array.isArray(await eventLinksRes.json()));

  const missingRes = await GET(
    new NextRequest("http://localhost:3000/api/events/definitely-missing-id"),
    { params: Promise.resolve({ path: ["events", "definitely-missing-id"] }) },
  );
  assert.equal(missingRes.status, 404);

  const disallowedRes = await GET(
    new NextRequest("http://localhost:3000/api/not-allowed"),
    { params: Promise.resolve({ path: ["not-allowed"] }) },
  );
  assert.equal(disallowedRes.status, 404);

  assert.equal(fetchMock.mock.callCount(), 0);
});

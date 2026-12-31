import { afterEach, mock, test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import ts from "typescript";

// Compile the actual browser loader; type-only fixture imports disappear.
const source = readFileSync(new URL("../src/lib/api.ts", import.meta.url), "utf8");
const compile = (code) => ts.transpileModule(code, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
}).outputText;
const asModule = (code) => `data:text/javascript;base64,${Buffer.from(code).toString("base64")}`;
const basePath = asModule(compile(readFileSync(new URL("../src/lib/base-path.ts", import.meta.url), "utf8")));
const compiled = compile(source).replace('"./base-path"', JSON.stringify(basePath));
const { getEvents, getEventLinks, getLinks } = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`);
const fixtures = JSON.parse(readFileSync(new URL("./fixtures/events.json", import.meta.url), "utf8"));
const liveStatus = { news: "ok", gdelt: "unknown", tigerdata: "ok" };
const response = (events, nextCursor = null, sourceStatus = liveStatus) => Response.json({
  generatedAt: "2026-10-03T12:00:00Z", events, nextCursor, sourceStatus,
}, { headers: { "X-Data-Mode": "api" } });
afterEach(() => mock.restoreAll());

test("loads all pages and preserves the cancellation signal", async () => {
  const controller = new AbortController();
  const calls = [];
  mock.method(globalThis, "fetch", async (url, options) => {
    calls.push(url);
    assert.equal(options.signal, controller.signal);
    return calls.length === 1 ? response(fixtures.slice(0, 1), "page+2=") : response(fixtures.slice(1));
  });
  const result = await getEvents(controller.signal);
  assert.deepEqual(result.data.events, fixtures);
  assert.deepEqual(calls, ["/api/events", "/api/events?cursor=page%2B2%3D"]);
  assert.equal(result.mode, "api");
});

test("hands over the first page early, then resolves with every event", async () => {
  const replies = [response(fixtures.slice(0, 1), "next"), response(fixtures.slice(1))];
  mock.method(globalThis, "fetch", async () => replies.shift());
  const early = [];
  const result = await getEvents(undefined, loaded => early.push(loaded));
  assert.deepEqual(early.map(loaded => loaded.data.events), [fixtures.slice(0, 1)]);
  assert.equal(early[0].mode, "api");
  assert.deepEqual(result.data.events, fixtures);
});

test("restarts once on 409 and discards old partial data", async () => {
  const replies = [response(fixtures.slice(0, 1), "next"), new Response(null, { status: 409 }), response(fixtures.slice(1))];
  const calls = [];
  mock.method(globalThis, "fetch", async (url) => { calls.push(url); return replies.shift(); });
  assert.deepEqual((await getEvents()).data.events, fixtures.slice(1));
  assert.equal(calls[2], "/api/events");
});

test("does not retry an endlessly changing dataset", async () => {
  const fetch = mock.method(globalThis, "fetch", async () => new Response(null, { status: 409 }));
  await assert.rejects(getEvents(), /409/);
  assert.equal(fetch.mock.callCount(), 2);
});

test("surfaces 504 timeout responses cleanly and rejects partial data", async () => {
  mock.method(globalThis, "fetch", async () =>
    Response.json({ error: "Upstream API request timed out", cause: "timeout" }, { status: 504 })
  );
  await assert.rejects(getEvents(), /504/);

  mock.restoreAll();
  const replies = [
    response(fixtures.slice(0, 1), "page-2"),
    Response.json({ error: "Upstream API request timed out", cause: "timeout" }, { status: 504 }),
  ];
  mock.method(globalThis, "fetch", async () => replies.shift());
  await assert.rejects(getEvents(), /504/);
});

test("labels API-served fallback fixtures as samples", async () => {
  mock.method(globalThis, "fetch", async () => response(fixtures, null, { news: "fixture", gdelt: "fixture", tigerdata: "dark" }));
  assert.equal((await getEvents()).mode, "fixture");
});

test("does not label unknown snapshot data as samples", async () => {
  mock.method(globalThis, "fetch", async () => response(fixtures, null, { news: "unknown", gdelt: "unknown", tigerdata: "fixture" }));
  assert.equal((await getEvents()).mode, "api");
});

test("names the failing source and rejects partial results", async () => {
  const replies = [response(fixtures.slice(0, 1), "next"), Response.json({ detail: { failingSource: "tigerdata" } }, { status: 503 })];
  mock.method(globalThis, "fetch", async () => replies.shift());
  await assert.rejects(getEvents(), /503.*tigerdata/);
});

test("rejects a repeated cursor instead of requesting forever", async () => {
  const fetch = mock.method(globalThis, "fetch", async () => response(fixtures, "loop"));
  await assert.rejects(getEvents(), /repeated an event cursor/);
  assert.equal(fetch.mock.callCount(), 2);
});

test("does not request data after cancellation", async () => {
  const fetch = mock.method(globalThis, "fetch");
  const controller = new AbortController();
  controller.abort();
  await assert.rejects(getEvents(controller.signal), { name: "AbortError" });
  assert.equal(fetch.mock.callCount(), 0);
});

test("relationship loader encodes event IDs and forwards cancellation", async () => {
 const controller = new AbortController();
 const links=[{id:'link1',sourceId:'source/a:b',targetId:'target'}];
 mock.method(globalThis,'fetch',async(url,options)=>{
  assert.equal(url,'/api/events/source%2Fa%3Ab/links');
  assert.equal(options.signal,controller.signal);
  return Response.json(links);
 });
 assert.deepEqual(await getEventLinks('source/a:b',controller.signal),links);
});
test("relationship loader distinguishes an empty list from errors and invalid responses", async () => {
 const replies=[Response.json([]),new Response(null,{status:503}),Response.json({links:[]}),Response.json([{}])];
 mock.method(globalThis,'fetch',async()=>replies.shift());
 assert.deepEqual(await getEventLinks('a'),[]);
 await assert.rejects(getEventLinks('a'),/503/);
 await assert.rejects(getEventLinks('a'),/invalid/);
 await assert.rejects(getEventLinks('a'),/invalid/);
});
test("bulk link loader reads every link once and validates the response", async () => {
 const controller = new AbortController();
 const links=[{id:'link1',sourceId:'a',targetId:'b',citations:{plausibility:.8}}];
 const replies=[Response.json(links),new Response(null,{status:502}),Response.json([{sourceId:'a'}])];
 const fetch=mock.method(globalThis,'fetch',async(url,options)=>{
  assert.equal(url,'/api/links');
  return replies.shift();
 });
 assert.deepEqual(await getLinks(controller.signal),links);
 assert.equal(fetch.mock.calls[0].arguments[1].signal,controller.signal);
 await assert.rejects(getLinks(),/502/);
 await assert.rejects(getLinks(),/invalid/);
});

test("requests go under the base path when the app is served from one", async () => {
  process.env.NEXT_PUBLIC_BASE_PATH = "/globe";
  try {
    const calls = [];
    mock.method(globalThis, "fetch", async (url) => { calls.push(url); return Response.json([]); });
    await getLinks();
    await getEventLinks("a/b");
    assert.deepEqual(calls, ["/globe/api/links", "/globe/api/events/a%2Fb/links"]);
  } finally {
    delete process.env.NEXT_PUBLIC_BASE_PATH;
  }
});

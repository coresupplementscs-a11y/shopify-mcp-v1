// Harness for the Shopify custom pixel: runs custom-pixel.before-20261223.js (old) and custom-pixel.js (new) in a fake
// sandbox. No network: the only fetch the pixel can see is the fake one below.
//   PIXEL_OLD=path PIXEL_NEW=path PIXEL_FALLBACK_URL=url node test-pixel.mjs
import fs from "node:fs";
import vm from "node:vm";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { fileURLToPath } from "node:url";

const OLD_PATH = process.env.PIXEL_OLD || fileURLToPath(new URL("./custom-pixel.before-20261223.js", import.meta.url));
const NEW_PATH = process.env.PIXEL_NEW || fileURLToPath(new URL("./custom-pixel.js", import.meta.url));
const SRC = { OLD: fs.readFileSync(OLD_PATH, "utf8"), NEW: fs.readFileSync(NEW_PATH, "utf8") };

const FIRST = "https://api.getcoresupps.com/e";
const RAILWAY = process.env.PIXEL_FALLBACK_URL || "https://tracker-production-c839.up.railway.app/e";
const COOKIE_DELAY_MS = 5;

const sha = (s) => createHash("sha256").update(s).digest("hex");
console.log(`node ${process.version}`);
console.log(`OLD      ${OLD_PATH}  sha256 ${sha(SRC.OLD)}`);
console.log(`NEW      ${NEW_PATH}  sha256 ${sha(SRC.NEW)}`);
console.log(`FALLBACK ${RAILWAY}\n`);

const unhandled = [];
process.on("unhandledRejection", (e) => unhandled.push(e));

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(cond, what) {
  for (let i = 0; i < 400; i++) { if (cond()) return; await sleep(5); }
  throw new Error("timed out waiting for " + what);
}

// Virtual clock for the pixel's own timers (the cookie delay uses real time).
function fakeClock() {
  let now = 0, next = 1;
  const timers = new Map();
  return {
    setTimeout: (fn, ms) => { const id = next++; timers.set(id, { fn, at: now + (ms || 0) }); return id; },
    clearTimeout: (id) => { timers.delete(id); },
    advance(ms) {
      now += ms;
      for (const [id, t] of [...timers]) if (t.at <= now) { timers.delete(id); t.fn(); }
    },
    pending: () => timers.size,
  };
}

// behaviour per URL: "ok" | "notok" | "reject" | "throw" (synchronous) | "hang"
function sandbox(which, { cookies = {}, behaviour = {}, abort = true, blockWrites = false, brokenReads = false } = {}) {
  const jar = new Map(Object.entries(cookies));
  const writes = [];
  const calls = [];
  const subs = [];
  const clock = fakeClock();
  const fakeFetch = (url, options) => {
    const call = { url, options, body: options.body };
    calls.push(call);
    const how = behaviour[url] || "ok";
    if (how === "throw") throw new TypeError("fetch is blocked");
    return new Promise((resolve, reject) => {
      call.resolve = resolve;
      call.reject = reject;
      if (options.signal) options.signal.addEventListener("abort", () => reject(new Error("AbortError")));
      if (how === "ok") resolve(options.mode === "no-cors" ? { ok: false, type: "opaque", status: 0 } : { ok: true, status: 204 });
      if (how === "notok") resolve({ ok: false, status: 403 });
      if (how === "reject") reject(new TypeError("Failed to fetch"));
    });
  };
  const globals = {
    analytics: { subscribe: (name, fn) => subs.push({ name, fn }) },
    browser: { cookie: {
      get: async (name) => {
        await sleep(COOKIE_DELAY_MS);
        if (brokenReads) throw new Error("cookie read blocked");
        return jar.get(name) || "";
      },
      set: async (str) => {
        await sleep(COOKIE_DELAY_MS);
        if (blockWrites) throw new Error("cookie write blocked");
        const pair = str.split(";")[0];
        const eq = pair.indexOf("=");
        const name = pair.slice(0, eq).trim(), value = pair.slice(eq + 1);
        jar.set(name, value);
        writes.push({ name, value, raw: str });
      },
    } },
    init: { data: { customer: null } },
    fetch: fakeFetch,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    URL,
  };
  if (abort) globals.AbortController = AbortController;
  vm.runInNewContext(SRC[which], globals, { filename: which });
  const dispatch = (event) => {
    const sub = subs.find((s) => s.name === event.name);
    assert.ok(sub, "no subscription for " + event.name);
    return sub.fn(event);
  };
  const payloads = () => calls.map((c) => JSON.parse(c.body));
  return { jar, writes, calls, subs, clock, dispatch, payloads };
}

const PAGE = "https://getcoresupps.com/products/spermfuel";
const variant = { id: "v1", sku: "SKU-1", price: { amount: "49.95", currencyCode: "USD" },
                  product: { id: "p1", title: "Test product" } };
const checkout = {
  token: "tok1", email: "buyer@example.test", phone: null, order: { id: "o1" }, currencyCode: "USD",
  totalPrice: { amount: "99.9" }, billingAddress: { firstName: "Test", lastName: "Buyer", phone: "+10000000000" },
  lineItems: [{ variant, quantity: 2 }],
};
function ev(name, href = PAGE) {
  const u = new URL(href);
  const data = {
    product_viewed: { productVariant: variant },
    product_added_to_cart: { cartLine: { quantity: 2, merchandise: variant,
                                         cost: { totalAmount: { amount: "99.9", currencyCode: "USD" } } } },
    checkout_started: { checkout },
    checkout_completed: { checkout },
    payment_info_submitted: { checkout },
    checkout_contact_info_submitted: { checkout },
    checkout_address_info_submitted: { checkout },
    checkout_shipping_info_submitted: { checkout },
    search_submitted: { searchResult: { query: "shilajit" } },
  }[name] || {};
  return {
    name, id: "evt-" + name, timestamp: "2026-12-23T10:00:00.000Z", clientId: "client-1", data,
    customData: name.startsWith("core_cod_") ? { price: "25000", quantity: "2", currency: "IQD", product_id: "p1", variant_id: "v1" } : undefined,
    context: { document: { location: { href, hostname: u.hostname }, referrer: "https://ref.example.test/page" } },
  };
}

const EXISTING_FBP = "fb.1.1700000000000.1234567890";

// --- scenarios ---------------------------------------------------------------
const scenarios = [];
const scenario = (id, title, versions, fn) => scenarios.push({ id, title, versions, fn });
const BOTH = ["OLD", "NEW"], NEW = ["NEW"];

scenario("1", "new visitor, page_viewed + product_viewed same tick: one fbp, jar holds it", BOTH, async (v) => {
  const s = sandbox(v);
  await Promise.all([s.dispatch(ev("page_viewed")), s.dispatch(ev("product_viewed"))]);
  const [a, b] = s.payloads();
  assert.equal(a.fbp, b.fbp, `two different fbp values: ${a.fbp} / ${b.fbp}`);
  assert.match(a.fbp, /^fb\.1\.\d+\.\d+$/);
  assert.equal(s.jar.get("_fbp"), a.fbp);
  assert.equal(s.writes.filter((w) => w.name === "_fbp").length, 1, "_fbp written more than once");
});

scenario("2", "same, plus product_added_to_cart 50 ms later: same fbp again", BOTH, async (v) => {
  const s = sandbox(v);
  const p = [s.dispatch(ev("page_viewed")), s.dispatch(ev("product_viewed"))];
  await sleep(50);
  p.push(s.dispatch(ev("product_added_to_cart")));
  await Promise.all(p);
  const fbps = new Set(s.payloads().map((x) => x.fbp));
  assert.equal(s.calls.length, 3);
  assert.equal(fbps.size, 1, `${fbps.size} different fbp values: ${[...fbps].join(" / ")}`);
});

scenario("2b", "extra: two URLs at once, then a new ?fbclid= with cookie writes blocked: fbp is reused", NEW, async (v) => {
  const s = sandbox(v);
  await Promise.all([s.dispatch(ev("page_viewed")), s.dispatch(ev("product_viewed", PAGE + "?variant=2"))]);
  assert.equal(new Set(s.payloads().map((x) => x.fbp)).size, 1, "concurrent URLs made two fbp values");
  const b = sandbox(v, { blockWrites: true });
  await b.dispatch(ev("page_viewed"));
  await b.dispatch(ev("page_viewed", PAGE + "?fbclid=second"));
  await b.dispatch(ev("search_submitted"));
  const [p1, p2, p3] = b.payloads();
  assert.equal(p1.fbp, p2.fbp);
  assert.equal(p1.fbp, p3.fbp);
  assert.ok(p2.fbc.endsWith(".second"), "new URL did not compute fbc again");
});

scenario("3", "existing _fbp cookie: used untouched, nothing written", BOTH, async (v) => {
  const s = sandbox(v, { cookies: { _fbp: EXISTING_FBP } });
  await Promise.all([s.dispatch(ev("page_viewed")), s.dispatch(ev("product_viewed"))]);
  assert.deepEqual(s.payloads().map((x) => x.fbp), [EXISTING_FBP, EXISTING_FBP]);
  assert.equal(s.writes.length, 0);
  assert.equal(s.jar.get("_fbp"), EXISTING_FBP);
});

scenario("4", "?fbclid=AbC_123-xyz, no _fbc: exact case, written once, same fbc on both events", BOTH, async (v) => {
  const s = sandbox(v, { cookies: { _fbp: EXISTING_FBP } });
  const href = PAGE + "?fbclid=AbC_123-xyz";
  const p = [s.dispatch(ev("page_viewed", href))];
  await sleep(2);   // a later millisecond, as in the browser, while the first lookup is still in flight
  p.push(s.dispatch(ev("product_viewed", href)));
  await Promise.all(p);
  const [a, b] = s.payloads();
  assert.match(a.fbc, /^fb\.1\.\d{13}\.AbC_123-xyz$/);
  assert.equal(a.fbc, b.fbc, `two different fbc values: ${a.fbc} / ${b.fbc}`);
  assert.equal(s.writes.filter((w) => w.name === "_fbc").length, 1, "_fbc written " + s.writes.length + " times");
  assert.equal(s.jar.get("_fbc"), a.fbc);
});

scenario("4b", "extra: cookie string format is the same as the old pixel's", NEW, async () => {
  const shape = async (v) => {
    const s = sandbox(v);
    await s.dispatch(ev("page_viewed", "https://www.getcoresupps.com/?fbclid=Zz9"));
    return s.writes.map((w) => w.raw.replace(/fb\.1\.\d+\.(\d+|Zz9)/, "<id>"));
  };
  const [o, n] = [await shape("OLD"), await shape("NEW")];
  assert.deepEqual(n, o);
  assert.equal(n[0], "_fbp=<id>; max-age=7776000; path=/; domain=.getcoresupps.com; SameSite=Lax");
});

scenario("5", "_fbc already ends with the URL's fbclid: unchanged, not rewritten", BOTH, async (v) => {
  const fbc = "fb.1.1700000000000.AbC_123-xyz";
  const s = sandbox(v, { cookies: { _fbp: EXISTING_FBP, _fbc: fbc } });
  const href = PAGE + "?fbclid=AbC_123-xyz";
  await Promise.all([s.dispatch(ev("page_viewed", href)), s.dispatch(ev("product_viewed", href))]);
  assert.deepEqual(s.payloads().map((x) => x.fbc), [fbc, fbc]);
  assert.equal(s.writes.length, 0);
});

const OPTS = (mode) => ({ method: "POST", mode, keepalive: true, headers: { "Content-Type": "text/plain" } });
function assertCall(call, url, mode) {
  assert.equal(call.url, url);
  const { body, signal, ...rest } = call.options;
  assert.deepEqual(JSON.parse(JSON.stringify(rest)), OPTS(mode));
  if (mode === "no-cors") assert.equal(signal, undefined, "fallback must not carry the first try's signal");
}

scenario("6", "first endpoint ok: exactly 1 fetch per event, to api.getcoresupps.com/e, mode cors", NEW, async (v) => {
  const s = sandbox(v, { cookies: { _fbp: EXISTING_FBP } });
  await Promise.all([s.dispatch(ev("page_viewed")), s.dispatch(ev("product_viewed"))]);
  assert.equal(s.calls.length, 2);
  s.calls.forEach((c) => assertCall(c, FIRST, "cors"));
  assert.equal(s.clock.pending(), 0, "timeout timer left running");
  s.clock.advance(60000);
  await sleep(10);
  assert.equal(s.calls.length, 2);
});

async function fallbackScenario(v, how) {
  const s = sandbox(v, { cookies: { _fbp: EXISTING_FBP }, behaviour: { [FIRST]: how } });
  await s.dispatch(ev("product_viewed"));
  assert.equal(s.calls.length, 2, "expected 2 fetches, got " + s.calls.length);
  assertCall(s.calls[0], FIRST, "cors");
  assertCall(s.calls[1], RAILWAY, "no-cors");
  assert.equal(s.calls[1].body, s.calls[0].body, "bodies differ");
  s.clock.advance(60000);
  await sleep(10);
  assert.equal(s.calls.length, 2);
}
scenario("7", "first rejects: 2 fetches, Railway no-cors, identical body", NEW, (v) => fallbackScenario(v, "reject"));
scenario("8", "first resolves ok:false (403): same fallback", NEW, (v) => fallbackScenario(v, "notok"));
scenario("8b", "extra: fetch throws synchronously for the first address: same fallback", NEW, (v) => fallbackScenario(v, "throw"));

async function hangScenario(v, { abort, late }) {
  const s = sandbox(v, { cookies: { _fbp: EXISTING_FBP }, behaviour: { [FIRST]: "hang" }, abort });
  let done = false;
  const p = s.dispatch(ev("product_viewed")).then(() => { done = true; });
  await until(() => s.calls.length === 1 && s.clock.pending() === 1, "first try");
  s.clock.advance(3999);
  await sleep(20);
  assert.equal(s.calls.length, 1, "fallback sent before 4000 ms");
  s.clock.advance(1);
  await until(() => s.calls.length === 2, "fallback");
  await p;
  assert.ok(done);
  assertCall(s.calls[1], RAILWAY, "no-cors");
  assert.equal(s.calls[1].body, s.calls[0].body);
  if (abort) assert.equal(s.calls[0].options.signal.aborted, true, "first try not aborted");
  else assert.equal(s.calls[0].options.signal, undefined);
  if (late === "ok") s.calls[0].resolve({ ok: true, status: 204 });
  if (late === "notok") s.calls[0].resolve({ ok: false, status: 500 });
  if (late === "reject") s.calls[0].reject(new TypeError("late failure"));
  s.clock.advance(60000);
  await sleep(20);
  assert.equal(s.calls.length, 2, "a third call was made");
}
scenario("9", "first hangs: fallback once at 4000 ms (AbortController aborts the first)", NEW,
  (v) => hangScenario(v, { abort: true, late: "ok" }));
for (const late of ["ok", "notok", "reject"]) {
  scenario("9-" + late, `no AbortController: fallback once at 4000 ms, late ${late} from the first causes no third call`, NEW,
    (v) => hangScenario(v, { abort: false, late }));
}

scenario("10", "both endpoints reject: nothing escapes track()", BOTH, async (v) => {
  for (const how of ["reject", "throw"]) {
    const s = sandbox(v, { cookies: { _fbp: EXISTING_FBP }, behaviour: { [FIRST]: how, [RAILWAY]: how } });
    assert.equal(await s.dispatch(ev("page_viewed")), undefined);
    assert.equal(s.calls.length, v === "NEW" ? 2 : 1);
  }
  const s = sandbox(v, { brokenReads: true, blockWrites: true });
  assert.equal(await s.dispatch(ev("page_viewed")), undefined);
  assert.ok(s.calls.length >= 1, "event not sent when cookies are blocked");
});

async function bodies(v, name) {
  const s = sandbox(v, { cookies: { _fbp: EXISTING_FBP, _fbc: "fb.1.1700000000000.abc" } });
  await s.dispatch(ev(name));
  assert.equal(s.calls.length, 1);
  return s.calls[0].body;
}
scenario("11", "product_viewed payload is identical to the old pixel's", NEW, async () => {
  const [o, n] = [await bodies("OLD", "product_viewed"), await bodies("NEW", "product_viewed")];
  assert.deepEqual(JSON.parse(n), JSON.parse(o));
  assert.equal(n, o);
  assert.equal(JSON.parse(n).custom.value, 49.95);
});
scenario("11b", "extra: byte-identical payloads for all 12 subscribed events", NEW, async () => {
  const names = sandbox("OLD").subs.map((s) => s.name);
  assert.equal(names.length, 12);
  for (const name of names) assert.equal(await bodies("NEW", name), await bodies("OLD", name), name);
});

scenario("11c", "extra: an event with no context.document is still sent, byte-identical", NEW, async () => {
  const body = async (v) => {
    const s = sandbox(v, { cookies: { _fbp: EXISTING_FBP } });
    await s.dispatch({ ...ev("page_viewed"), context: undefined });
    assert.equal(s.calls.length, 1);
    return s.calls[0].body;
  };
  assert.equal(await body("NEW"), await body("OLD"));
});

scenario("12", "subscribed event names and order identical old vs new", NEW, async () => {
  const names = (v) => sandbox(v).subs.map((s) => s.name);
  assert.deepEqual(names("NEW"), names("OLD"));
  assert.equal(names("NEW").length, 12);
});

scenario("13", "static: literal subscribe lines, no console., valid classic script", NEW, async () => {
  const src = SRC.NEW;
  const code = src.split(/\r?\n/).filter((l) => !/^\s*\/\//.test(l));
  const subLines = code.filter((l) => l.includes("subscribe"));
  assert.equal(subLines.length, 12);
  for (const l of subLines) assert.match(l, /^analytics\.subscribe\("[a-z_]+", track\);$/);
  const old = SRC.OLD.split(/\r?\n/).filter((l) => l.startsWith("analytics.subscribe("));
  assert.deepEqual(subLines, old);
  assert.ok(!/console\s*\./.test(src), "console. call found");
  assert.ok(!/^\s*(import|export)\b/m.test(src), "import/export found");
  new vm.Script(src);   // classic-script parse: rejects import/export and top-level await
});

// --- run ---------------------------------------------------------------------
let newFails = 0, newRuns = 0;
const oldFailed = [];
for (const sc of scenarios) {
  for (const v of sc.versions) {
    let error = null;
    try { await sc.fn(v); } catch (e) { error = e; }
    if (v === "NEW") newRuns++;
    if (error && v === "NEW") newFails++;
    if (error && v === "OLD") oldFailed.push(sc.id);
    console.log(`${error ? "FAIL" : "PASS"}  ${v}  ${sc.id.padEnd(8)} ${sc.title}` +
      (error ? `\n              -> ${error.message.split("\n")[0]}` : ""));
  }
}
await sleep(20);
const clean = unhandled.length === 0;
console.log(`${clean ? "PASS" : "FAIL"}  NEW  unhandled promise rejections during the whole run: ${unhandled.length}`);
const reproduced = oldFailed.includes("1");
console.log(`${reproduced ? "PASS" : "FAIL"}  SANITY   the harness reproduces the race on the OLD pixel (OLD failed: ${oldFailed.join(", ") || "none"})`);
console.log(`\nnew pixel: ${newRuns - newFails}/${newRuns} scenarios passed`);
process.exit(newFails || !clean || !reproduced ? 1 : 0);

#!/usr/bin/env node
// Somebody at OpenClaw's own chat, in a headless Chrome. It takes orders as one JSON object per line
// and answers each with one line, {"ok": true, "payload": ...} or {"ok": false, "error": {"message": ...}}:
//
//   {"open": URL}                        go there and wait until the page has signed in
//   {"call": METHOD, "params": {...}}    send this over the connection that the page signed in with
//   {"say": TEXT, "chat": KEY}           type this in a chat; gives everything that came after it
//
//   node tests/live/office.mjs PROFILE_FOLDER

import { createInterface } from "node:readline";

import { evaluate, pageConnection, quote, sleep, startChrome, waitFor } from "../../scripts/chrome.mjs";

const SIGN_IN_SECONDS = 90;
const TURN_SECONDS = 600;
const CALL_MS = 30_000;
const LATE = { tries: 40, ms: 250 }; // what a command of OpenClaw's own answers comes just after its turn

// Runs before the page's own scripts, so it sees the connection that the page opens.
const LISTEN_IN = `(() => {
  const Plain = window.WebSocket;
  window.turns = {}; // chat -> how many messages OpenClaw is done with
  window.WebSocket = class extends Plain {
    constructor(...address) {
      super(...address);
      this.addEventListener("message", ({ data }) => {
        const { event, payload } = JSON.parse(data);
        if (payload?.type === "hello-ok") Object.assign(window, { wire: this, hello: payload });
        if (event === "sessions.changed" && payload.reason === "agent.input.settled") {
          window.turns[payload.sessionKey] = (window.turns[payload.sessionKey] ?? 0) + 1;
        }
      });
    }
  };
  window.call = (method, params) => new Promise((done) => {
    const id = crypto.randomUUID();
    const finish = ({ ok, payload, error }) => {
      clearTimeout(late);
      window.wire.removeEventListener("message", hear);
      done({ ok, payload, error });
    };
    const hear = ({ data }) => {
      const said = JSON.parse(data);
      if (said.id === id) finish(said);
    };
    const late = setTimeout(() => finish({ ok: false, error: { message: "no answer" } }), ${CALL_MS});
    window.wire.addEventListener("message", hear);
    window.wire.send(JSON.stringify({ type: "req", id, method, params }));
  });
})()`;

const call = (cdp, method, params = {}) => evaluate(cdp, `call(${quote(method)}, ${JSON.stringify(params)})`);

async function open(cdp, url) {
  await cdp.send("Page.addScriptToEvaluateOnNewDocument", { source: LISTEN_IN });
  await cdp.send("Page.navigate", { url });
  await waitFor(cdp, "Boolean(window.hello)", "OpenClaw to let us in", SIGN_IN_SECONDS);
  // Not the whole answer: it also holds this browser's key.
  const auth = "(({ scopes, roleAllowsAdmin, sessionCap }) => ({ scopes, roleAllowsAdmin, sessionCap }))(hello.auth)";
  return { ok: true, payload: await evaluate(cdp, `({ auth: ${auth}, methods: hello.features.methods })`) };
}

async function messages(cdp, sessionKey) {
  const history = await call(cdp, "chat.history", { sessionKey });
  return history.ok ? history.payload.messages : [];
}

async function say(cdp, message, sessionKey) {
  const before = (await messages(cdp, sessionKey)).length;
  const turns = `(window.turns[${quote(sessionKey)}] ?? 0)`;
  const done = await evaluate(cdp, turns);
  const sent = await call(cdp, "chat.send", { sessionKey, message, idempotencyKey: crypto.randomUUID() });
  if (!sent.ok) return sent;
  await waitFor(cdp, `${turns} > ${done}`, "the end of the turn", TURN_SECONDS);
  let fresh = [];
  for (let tries = 0; tries < LATE.tries && fresh.at(-1)?.role !== "assistant"; tries += 1) {
    await sleep(LATE.ms);
    fresh = (await messages(cdp, sessionKey)).slice(before);
  }
  return { ok: true, payload: fresh };
}

function perform(cdp, order) {
  if (order.open) return open(cdp, order.open);
  if (order.say) return say(cdp, order.say, order.chat);
  return call(cdp, order.call, order.params);
}

const chrome = startChrome(process.argv[2]);
try {
  const cdp = await pageConnection(await chrome.endpoint);
  await Promise.all(["Page.enable", "Runtime.enable"].map((method) => cdp.send(method)));
  for await (const line of createInterface({ input: process.stdin })) {
    const answer = await perform(cdp, JSON.parse(line)).catch(({ message }) => ({ ok: false, error: { message } }));
    console.log(JSON.stringify(answer));
  }
} finally {
  chrome.child.kill();
}

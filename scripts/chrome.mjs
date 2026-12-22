// A headless Google Chrome of our own, told what to do over its debugging connection. It has its own
// profile folder, so nothing here reaches the browser you use yourself.
//
// Needs Node 22 or newer and Google Chrome (set CHROME_BINARY to point elsewhere).

import { spawn } from "node:child_process";

const CHROME = process.env.CHROME_BINARY || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const UI_WAIT_SECONDS = 30;
const POLL_MS = 250;

// --- Chrome and its debugging connection -------------------------------------

export function startChrome(profile) {
  const flags = [
    "--headless=new",
    "--remote-debugging-port=0",
    `--user-data-dir=${profile}`,
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "about:blank",
  ];
  const child = spawn(CHROME, flags, { stdio: ["ignore", "ignore", "pipe"] });
  const endpoint = new Promise((resolveEndpoint, reject) => {
    let seen = "";
    child.stderr.on("data", (chunk) => {
      seen += chunk;
      const match = seen.match(/DevTools listening on (ws:\/\/[^\s]+)/);
      if (match) resolveEndpoint(match[1]);
    });
    child.on("exit", (code) => reject(new Error(`Chrome exited early (code ${code})`)));
    child.on("error", (error) => reject(new Error(`cannot start Chrome at ${CHROME}: ${error.message}`)));
  });
  return { child, endpoint };
}

class Connection {
  constructor(socket) {
    this.socket = socket;
    this.nextId = 1;
    this.waiting = new Map();
    this.problems = [];
    socket.addEventListener("message", (event) => this.receive(JSON.parse(event.data)));
    // Without this a call that Chrome never answers would end the whole script, with exit code 13.
    socket.addEventListener("close", () => this.waiting.forEach(({ reject }) => reject(new Error("Chrome is gone"))));
  }

  static open(url) {
    return new Promise((resolveOpen, reject) => {
      const socket = new WebSocket(url);
      socket.addEventListener("open", () => resolveOpen(new Connection(socket)));
      socket.addEventListener("error", () => reject(new Error(`cannot connect to ${url}`)));
    });
  }

  receive(message) {
    if (message.id && this.waiting.has(message.id)) {
      const { resolveCall, reject } = this.waiting.get(message.id);
      this.waiting.delete(message.id);
      if (message.error) reject(new Error(message.error.message));
      else resolveCall(message.result);
      return;
    }
    // Remember what went wrong inside the page; a clean run has none of these.
    if (message.method === "Runtime.exceptionThrown") {
      this.problems.push(message.params.exceptionDetails.exception?.description || message.params.exceptionDetails.text);
    } else if (message.method === "Log.entryAdded" && message.params.entry.level === "error") {
      this.problems.push(message.params.entry.text);
    }
  }

  send(method, params = {}) {
    const id = this.nextId;
    this.nextId += 1;
    return new Promise((resolveCall, reject) => {
      this.waiting.set(id, { resolveCall, reject });
      this.socket.send(JSON.stringify({ id, method, params }));
    });
  }
}

export async function pageConnection(browserEndpoint) {
  const port = new URL(browserEndpoint).port;
  const targets = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  const page = targets.find((target) => target.type === "page");
  if (!page) throw new Error("Chrome opened no page");
  return Connection.open(page.webSocketDebuggerUrl);
}

// --- talking to the page --------------------------------------------------------

export async function evaluate(cdp, expression, gesture = false) {
  const reply = await cdp.send("Runtime.evaluate", {
    expression,
    awaitPromise: true,
    returnByValue: true,
    userGesture: gesture,
  });
  if (reply.exceptionDetails) {
    throw new Error(reply.exceptionDetails.exception?.description || reply.exceptionDetails.text);
  }
  return reply.result.value;
}

export const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

export async function waitFor(cdp, expression, what, seconds = UI_WAIT_SECONDS) {
  const deadline = Date.now() + seconds * 1000;
  while (Date.now() < deadline) {
    const value = await evaluate(cdp, expression);
    if (value) return value;
    await sleep(POLL_MS);
  }
  const notice = await evaluate(cdp, `document.getElementById("notice")?.textContent || ""`);
  throw new Error(`timed out after ${seconds}s waiting for ${what}${notice ? ` (page says: ${notice})` : ""}`);
}

export const quote = (text) => JSON.stringify(text);
// A person scrolls to a button before they press it.
export const click = (cdp, selector) =>
  evaluate(cdp, `(() => {
    const button = document.querySelector(${quote(selector)});
    button.scrollIntoView({ block: "center" });
    button.click();
  })()`, true);
export const present = (selector) => `Boolean(document.querySelector(${quote(selector)}))`;

// Payer page logic.
//
// Two rules shape this file:
//  1. What is shown is what is signed: an order is rendered from the exact
//     statement bytes that the device key signs, never from a separate copy.
//  2. Text that an AI agent may have written (address, reference, note) only
//     ever reaches the page through textContent.
"use strict";

const POLL_MS = 2500;
const LARGE_QUANTITY = 10;
const DB_NAME = "countersign";
const DB_STORE = "devices";
const KEY_ALGORITHM = { name: "ECDSA", namedCurve: "P-256" };

const base = location.pathname.replace(/\/$/, "");
const view = {
  shop: document.getElementById("shop"),
  customer: document.getElementById("customer"),
  device: document.getElementById("device"),
  notice: document.getElementById("notice"),
  orders: document.getElementById("orders"),
  blocked: document.getElementById("blocked"),
  log: document.getElementById("log"),
  logList: document.getElementById("log-list"),
};

let device = null; // a browser key kept here: { keyId, label, privateKey }
let enrolled = []; // the devices the shop has on file for this customer
let customer = null;
let shopName = "";
let latest = new Map(); // chunk id -> latest statement (base64url) from the server
let shownKey = "";
let busy = false;

// --- small helpers ---------------------------------------------------------

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function bytesFromBase64Url(text) {
  const padded = text.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((text.length + 3) % 4);
  const binary = atob(padded);
  return Uint8Array.from(binary, (char) => char.charCodeAt(0));
}

function base64UrlFromBytes(bytes) {
  let binary = "";
  bytes.forEach((byte) => (binary += String.fromCharCode(byte)));
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function parseStatement(encoded) {
  return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytesFromBase64Url(encoded)));
}

function money(minor, currency) {
  const sign = minor < 0 ? "-" : "";
  const value = Math.abs(minor);
  const whole = Math.floor(value / 100).toLocaleString("en-US");
  return `${sign}${currency} ${whole}.${String(value % 100).padStart(2, "0")}`;
}

function clock(date) {
  return date.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
}

function notify(text, kind) {
  view.notice.textContent = text;
  view.notice.className = kind ? `notice notice--${kind}` : "notice";
  view.notice.hidden = !text;
}

function remember(text) {
  const item = el("li");
  item.append(el("time", "", clock(new Date())), el("span", "", text));
  view.logList.prepend(item);
  view.log.hidden = false;
}

async function api(path, body) {
  const options = body
    ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
    : { cache: "no-store" };
  const response = await fetch(base + path, options);
  const doc = await response.json();
  if (!doc.ok) throw new Error(doc.error.message);
  return doc.data;
}

// --- the device key ----------------------------------------------------------

function database() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(DB_NAME, 1);
    request.onupgradeneeded = () => request.result.createObjectStore(DB_STORE);
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

async function storedDevice(name) {
  const db = await database();
  return new Promise((resolve, reject) => {
    const request = db.transaction(DB_STORE).objectStore(DB_STORE).get(name);
    request.onsuccess = () => resolve(request.result || null);
    request.onerror = () => reject(request.error);
  });
}

async function storeDevice(name, value) {
  const db = await database();
  return new Promise((resolve, reject) => {
    const transaction = db.transaction(DB_STORE, "readwrite");
    transaction.objectStore(DB_STORE).put(value, name);
    transaction.oncomplete = () => resolve();
    transaction.onerror = () => reject(transaction.error);
  });
}

function guessLabel() {
  const agent = navigator.userAgent;
  if (/iPhone/.test(agent)) return "iPhone";
  if (/iPad/.test(agent)) return "iPad";
  if (/Android/.test(agent)) return "Android phone";
  if (/Macintosh/.test(agent)) return "Mac";
  if (/Windows/.test(agent)) return "Windows PC";
  return "This device";
}

function inviteCode() {
  return new URLSearchParams(location.hash.slice(1)).get("invite");
}

async function setUpBrowserKey(label) {
  // The private key is created here and cannot be exported, not even by this page.
  const pair = await crypto.subtle.generateKey(KEY_ALGORITHM, false, ["sign"]);
  const jwk = await crypto.subtle.exportKey("jwk", pair.publicKey);
  const publicKey = { kty: jwk.kty, crv: jwk.crv, x: jwk.x, y: jwk.y };
  const result = await api("/enroll", { jwk: publicKey, label, invite: inviteCode() });
  device = { keyId: result.key_id, label: result.label, privateKey: pair.privateKey };
  await storeDevice(customer.name, device);
}

async function setUpPasskey(label) {
  // The device creates and keeps the key; it asks for a fingerprint, face or PIN.
  const made = await createPasskey(shopName, customer);
  const passkey = { credential_id: made.credentialId, origin: location.origin };
  await api("/enroll", { jwk: made.jwk, label, invite: inviteCode(), passkey });
}

// --- rendering -------------------------------------------------------------

function deviceLine(means) {
  if (means.kind === "passkey") {
    const line = el("p", "device__line", "Signs with a passkey: ");
    line.append(el("strong", "", means.label), el("span", "device__how", " · your device asks for your fingerprint, face or PIN"));
    return line;
  }
  const line = el("p", "device__line", "Signing device: ");
  line.append(el("strong", "", means.label));
  return line;
}

function setUpForm(passkeys) {
  const form = el("form", "setup");
  const intro = passkeys
    ? "Your device keeps the signing key and asks for your fingerprint, face or PIN each time. The shop never receives it."
    : "A signing key is created on this device and stays here. The shop never receives it.";
  form.append(el("h2", "", "Set up this device to sign"), el("p", "", intro));
  const field = el("label", "field");
  const input = el("input");
  input.name = "label";
  input.maxLength = 60;
  input.required = true;
  input.value = guessLabel();
  field.append(el("span", "", "Name for this device"), input);
  const main = el("button", "button--sign", passkeys ? "Set up with fingerprint, face or PIN" : "Set up this device");
  main.type = "submit";
  main.dataset.means = passkeys ? "passkey" : "browser key";
  form.append(field, main);
  if (passkeys) {
    const other = el("button", "button--quiet", "Use a key kept in this browser instead");
    other.type = "submit";
    other.dataset.means = "browser key";
    form.append(other);
  }
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!form.reportValidity()) return;
    const buttons = form.querySelectorAll("button");
    buttons.forEach((button) => (button.disabled = true));
    const label = input.value.trim();
    try {
      if (event.submitter && event.submitter.dataset.means === "passkey") await setUpPasskey(label);
      else await setUpBrowserKey(label);
      history.replaceState(null, "", location.pathname);
      notify("This device can now sign for your account.", "good");
      remember(`Set up signing device "${label}"`);
      await refresh(true);
    } catch (error) {
      notify(`Set-up failed: ${error.message}`, "bad");
      buttons.forEach((button) => (button.disabled = false));
    }
  });
  return form;
}

function renderDevice(passkeyOrigins) {
  view.device.replaceChildren();
  const means = signingMeans(device, enrolled);
  if (means) view.device.append(deviceLine(means));
  // A set-up link always offers to set up this device, also next to an existing one.
  if (!inviteCode()) {
    if (!means) {
      view.device.append(
        el("p", "notice", "This device is not set up to sign for your account. Ask the shop for a set-up link.")
      );
    }
    return;
  }
  if (!window.isSecureContext || !window.crypto || !crypto.subtle) {
    view.device.append(el("p", "notice notice--bad", "This page needs a secure (https) connection to create a signing key."));
    return;
  }
  view.device.append(setUpForm(passkeysWorkHere(passkeyOrigins)));
}

function fact(list, name, value, mono) {
  list.append(el("dt", "", name), el("dd", mono ? "mono" : "", value));
}

function renderOrder(entry, canSign) {
  const statement = parseStatement(entry.statement);
  const order = statement.order;
  const slip = el("article", "slip");
  slip.dataset.chunk = statement.chunk_id;

  const kicker = el("p", "slip__kicker");
  kicker.append(
    el("span", "", "Order request"),
    el("span", "", `offer valid until ${clock(new Date(order.expires_at))}`)
  );
  slip.append(kicker, el("p", "slip__supplier", order.supplier));

  const lines = el("ul", "lines");
  for (const item of order.items) {
    const line = el("li", "line");
    const name = el("span", "line__name");
    const quantity = el("span", item.quantity >= LARGE_QUANTITY ? "line__qty line__qty--large" : "line__qty");
    quantity.textContent = `${item.quantity} ×`;
    name.append(quantity, ` ${item.name}`);
    line.append(
      name,
      el("span", "line__amount", money(item.quantity * item.unit_price_minor, order.currency)),
      el("span", "line__sku", `${item.sku} · ${money(item.unit_price_minor, order.currency)} each`)
    );
    lines.append(line);
  }
  slip.append(lines);

  const total = el("p", "total");
  total.append(el("span", "", "Total"), el("span", "total__amount", money(order.total_minor, order.currency)));
  slip.append(total);

  const facts = el("dl", "facts");
  fact(facts, "Deliver to", order.delivery_address);
  fact(facts, "Reference", order.reference);
  fact(facts, "Fingerprint", statement.route.path.split("/").pop().slice(0, 16), true);
  fact(facts, "Unlocks", `${statement.route.method} ${statement.route.path.replace(/[0-9a-f]{48}$/, "…")} once`, true);
  slip.append(facts);

  if (entry.agent_note) {
    const claim = el("p", "claim");
    claim.append(el("b", "", "The agent's note (not verified)"), entry.agent_note);
    slip.append(claim);
  }
  const flag = mandateFlag(entry.mandate);
  if (flag) slip.append(flag);

  const actions = el("div", "actions");
  const sign = el("button", "button--sign", `Sign for ${money(order.total_minor, order.currency)}`);
  sign.type = "button";
  sign.disabled = !canSign;
  sign.addEventListener("click", () => signOrder(statement.chunk_id, sign));
  const refuse = el("button", "button--refuse", "Refuse");
  refuse.type = "button";
  refuse.addEventListener("click", () => openRefusal(slip, actions, statement.chunk_id, order, refuse));
  actions.append(sign, refuse);
  slip.append(actions);
  return slip;
}

function openRefusal(slip, actions, chunkId, order, opener) {
  if (slip.querySelector(".refusal")) return;
  opener.disabled = true;
  const form = el("form", "refusal");
  const field = el("label", "field");
  const reason = el("textarea");
  reason.maxLength = 300;
  reason.required = true;
  reason.placeholder = "This is not what we agreed";
  field.append(el("span", "", "Reason, sent back to the agent"), reason);
  const send = el("button", "button--refuse", "Send refusal");
  send.type = "submit";
  form.append(field, send);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    send.disabled = true;
    try {
      await api("/reject", { chunk_id: chunkId, reason: reason.value.trim() });
      remember(`Refused ${money(order.total_minor, order.currency)}: ${reason.value.trim()}`);
      notify("Refused. The agent was told why, and nothing was ordered.", "good");
      await refresh(true);
    } catch (error) {
      notify(`Could not refuse: ${error.message}`, "bad");
      send.disabled = false;
    }
  });
  actions.append(form);
  reason.focus();
}

function shownContent(statement) {
  return JSON.stringify([statement.chunk_id, statement.review_token, statement.route, statement.order]);
}

async function signOrder(chunkId, button) {
  if (busy) return;
  const encoded = latest.get(chunkId);
  const card = view.orders.querySelector(`[data-chunk="${CSS.escape(chunkId)}"]`);
  if (!encoded || !card) return;
  // Never sign bytes that differ from what is on screen.
  if (shownContent(parseStatement(encoded)) !== card.dataset.shown) {
    notify("This request changed. Read it again before signing.", "bad");
    await refresh(true);
    return;
  }
  busy = true;
  button.disabled = true;
  button.textContent = "Signing…";
  try {
    await api("/sign", await signatureFor(encoded, device, enrolled));
    const order = parseStatement(encoded).order;
    remember(`Signed ${money(order.total_minor, order.currency)} at ${order.supplier}`);
    notify("Signed. The shop's agent can place this one order, once.", "good");
  } catch (error) {
    notify(`Not signed: ${error.message}`, "bad");
  } finally {
    busy = false;
    await refresh(true);
  }
}

function renderBlocked(items) {
  view.blocked.replaceChildren();
  for (const item of items) {
    const box = el("article", "blocked");
    box.append(
      el("h2", "", "Blocked automatically"),
      el("p", "", "The agent asked for more than one specific order. Nobody can approve that: not you, not the shop."),
      el("p", "blocked__detail", item.reason)
    );
    view.blocked.append(box);
  }
}

function render(state, force) {
  view.shop.textContent = state.shop;
  view.customer.textContent = state.customer.title;
  document.title = `${state.customer.title} · ${state.shop}`;
  latest = new Map(state.orders.map((entry) => [entry.chunk_id, entry.statement]));
  enrolled = state.devices;
  shopName = state.shop;
  const canSign = Boolean(signingMeans(device, enrolled));
  const key = JSON.stringify([
    state.orders.map((entry) => shownContent(parseStatement(entry.statement))),
    state.blocked,
    state.devices,
    canSign,
    state.mandate,
    state.orders.map((entry) => entry.mandate),
  ]);
  if (!force && key === shownKey) return;
  // Leave the page alone while someone is typing a refusal.
  if (!force && view.orders.querySelector(".refusal")) return;
  // Something new arrived by itself: an older "signed" or "refused" banner no longer applies.
  if (!force && shownKey) notify("");
  shownKey = key;
  renderDevice(state.passkey_origins);
  renderMandate(state.mandate, canSign, state.shop);
  view.orders.replaceChildren();
  for (const entry of state.orders) {
    const card = renderOrder(entry, canSign);
    card.dataset.shown = shownContent(parseStatement(entry.statement));
    view.orders.append(card);
  }
  if (!state.orders.length) {
    view.orders.append(el("p", "empty", "Nothing is waiting for your signature."));
  }
  renderBlocked(state.blocked);
}

async function refresh(force) {
  try {
    const state = await api("/state");
    if (!customer) {
      customer = state.customer;
      device = await storedDevice(customer.name).catch(() => null);
    }
    render(state, force);
  } catch (error) {
    notify(`Cannot reach the shop: ${error.message}`, "bad");
  }
}

async function loop() {
  // Always load once; after that, only poll while the page is on screen.
  if (!busy && (!customer || !document.hidden)) await refresh(false);
  setTimeout(loop, POLL_MS);
}

loop();

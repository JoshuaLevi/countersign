// Customer page logic.
//
// Two rules shape this file:
//  1. What is shown is what is signed: a charge is rendered from the exact
//     statement bytes that the device key signs, never from a separate copy.
//  2. Text that an AI agent may have written (description, lines, note) only
//     ever reaches the page through textContent.
"use strict";

const POLL_MS = 2500;
const HISTORY_EVERY = 4; // polls between two looks at the card's record
const DB_NAME = "countersign";
const DB_STORE = "devices";
const KEY_ALGORITHM = { name: "ECDSA", namedCurve: "P-256" };

const base = location.pathname.replace(/\/$/, "");
const view = Object.fromEntries(
  ["sheet", "company", "customer", "rule", "device", "notice", "waiting", "blocked", "colophon"].map((id) => [
    id,
    document.getElementById(id),
  ])
);

let device = null; // a browser key kept here: { keyId, label, privateKey }
let enrolled = []; // the devices on file for this customer
let customer = null;
let company = "";
let card = "";
let latest = new Map(); // chunk id -> latest statement (base64url) from the server
let shownKey = "";
let polls = 0;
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
  const whole = Math.floor(minor / 100).toLocaleString("en-US");
  return `${currency.toUpperCase()} ${whole}.${String(minor % 100).padStart(2, "0")}`;
}

function visitName(visit) {
  const date = /^\d{4}-\d{2}-\d{2}$/.test(visit) ? new Date(`${visit}T12:00:00`) : null;
  if (!date || Number.isNaN(date.getTime())) return `Visit ${visit}`;
  return `Visit of ${date.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" })}`;
}

function notify(text, kind) {
  view.notice.textContent = text;
  view.notice.className = kind ? `notice notice--${kind}` : "notice";
  view.notice.hidden = !text;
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

// One thing at a time; whatever happens, the page ends up showing the latest state.
async function whileBusy(button, failed, work) {
  if (busy) return;
  busy = true;
  if (button) button.disabled = true;
  try {
    await work();
  } catch (error) {
    notify(`${failed}: ${error.message}`, "bad");
  } finally {
    busy = false;
    await refresh(true);
  }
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
  const known = [
    [/iPhone/, "iPhone"],
    [/iPad/, "iPad"],
    [/Android/, "Android phone"],
    [/Macintosh/, "Mac"],
    [/Windows/, "Windows PC"],
  ];
  const found = known.find(([pattern]) => pattern.test(navigator.userAgent));
  return found ? found[1] : "This device";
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
  // The device creates and keeps the key; it asks for a face, fingerprint or PIN.
  const made = await createPasskey(company, customer);
  const passkey = { credential_id: made.credentialId, origin: location.origin };
  await api("/enroll", { jwk: made.jwk, label, invite: inviteCode(), passkey });
}

// --- setting up ---------------------------------------------------------------

function deviceLine(means) {
  const line = el("p", "device__line", "Approves with: ");
  line.append(el("strong", "", means.label));
  if (means.kind === "passkey") line.append(el("span", "", " · asks for your face, fingerprint or PIN"));
  return line;
}

function submitButton(className, text, means) {
  const button = el("button", className, text);
  button.type = "submit";
  button.dataset.means = means;
  return button;
}

function setUpForm(passkeys) {
  const form = el("form", "setup");
  const intro = passkeys
    ? `From now on this device asks for your face, fingerprint or PIN before the card is charged. ${company} never receives the key.`
    : `From now on this browser approves charges on the card. ${company} never receives the key.`;
  form.append(el("h2", "", `Turn on approvals for ${card}`), el("p", "", intro));
  const field = el("label", "field");
  const input = el("input");
  Object.assign(input, { name: "label", maxLength: 60, required: true, value: guessLabel() });
  field.append(el("span", "", "Name for this device"), input);
  form.append(field, submitButton("button--sign", "Turn on approvals", passkeys ? "passkey" : "browser key"));
  if (passkeys) form.append(submitButton("button--quiet", "Use a key kept in this browser instead", "browser key"));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (form.reportValidity()) setUp(form, input.value.trim(), event.submitter);
  });
  return form;
}

async function setUp(form, label, pressed) {
  const buttons = form.querySelectorAll("button");
  buttons.forEach((button) => (button.disabled = true));
  try {
    if (pressed && pressed.dataset.means === "passkey") await setUpPasskey(label);
    else await setUpBrowserKey(label);
    history.replaceState(null, "", location.pathname);
    notify(`Approvals are on. ${card} now waits for your yes.`, "good");
    await refresh(true);
  } catch (error) {
    notify(`Set-up failed: ${error.message}`, "bad");
    buttons.forEach((button) => (button.disabled = false));
  }
}

function renderDevice(passkeyOrigins) {
  view.device.replaceChildren();
  const means = signingMeans(device, enrolled);
  // What still has to be set up comes first; once it works it is a footnote.
  const settled = means && !inviteCode();
  view.sheet.insertBefore(view.device, settled ? view.colophon : view.notice);
  if (means) view.device.append(deviceLine(means));
  // A set-up link always offers to set up this device, also next to an existing one.
  if (!inviteCode()) {
    if (!means) {
      view.device.append(el("p", "notice", `This device is not set up to approve charges. Ask ${company} for a set-up link.`));
    }
    return;
  }
  if (!window.isSecureContext || !window.crypto || !crypto.subtle) {
    view.device.append(el("p", "notice notice--bad", "This page needs a secure (https) connection to set up approvals."));
    return;
  }
  view.device.append(setUpForm(passkeysWorkHere(passkeyOrigins)));
}

// --- charges waiting for a yes -------------------------------------------------

function fact(list, name, value, mono) {
  list.append(el("dt", "", name), el("dd", mono ? "mono" : "", value));
}

function chargeLines(charge) {
  const lines = el("ul", "lines");
  for (const item of charge.items) {
    const line = el("li", "line");
    line.append(el("span", "line__name", item.text), el("span", "line__amount", money(item.amount_minor, charge.currency)));
    lines.append(line);
  }
  return lines;
}

function chargeFacts(statement) {
  const facts = el("dl", "facts");
  fact(facts, "Card", statement.charge.card);
  fact(facts, "Your yes", "allows this one charge, once");
  fact(facts, "Opens", `${statement.route.method} ${statement.route.path}`, true);
  return facts;
}

function renderCharge(entry, canSign) {
  const statement = parseStatement(entry.statement);
  const charge = statement.charge;
  const amount = money(charge.amount_minor, charge.currency);
  const slip = el("article", "slip");
  slip.dataset.chunk = statement.chunk_id;
  slip.dataset.shown = shownContent(statement);

  const kicker = el("p", "slip__kicker");
  kicker.append(el("span", "", "Charge request"), el("span", "", visitName(charge.visit)));
  const total = el("p", "total");
  total.append(el("span", "", "Total"), el("span", "total__amount", amount));
  slip.append(kicker, el("p", "slip__what", charge.description), chargeLines(charge), total, chargeFacts(statement));

  if (entry.agent_note) {
    const claim = el("p", "claim");
    claim.append(el("b", "", "The agent's note (not checked)"), entry.agent_note);
    slip.append(claim);
  }
  const flag = mandateFlag(entry.mandate);
  if (flag) slip.append(flag);

  const actions = el("div", "actions");
  const sign = el("button", "button--sign", `Approve ${amount}`);
  sign.type = "button";
  sign.disabled = !canSign;
  sign.addEventListener("click", () => signCharge(statement.chunk_id, sign));
  const refuse = el("button", "button--refuse", "No");
  refuse.type = "button";
  refuse.addEventListener("click", () => openRefusal(actions, statement.chunk_id, refuse));
  actions.append(sign, refuse);
  slip.append(actions);
  return slip;
}

function openRefusal(actions, chunkId, opener) {
  opener.disabled = true;
  const form = el("form", "refusal");
  const field = el("label", "field");
  const reason = el("textarea");
  Object.assign(reason, { maxLength: 300, required: true, placeholder: "I did not agree to this" });
  field.append(el("span", "", "Why not? The agent and the office will read this"), reason);
  const send = el("button", "button--refuse", "Send my no");
  send.type = "submit";
  form.append(field, send);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    sendRefusal(chunkId, reason.value.trim(), send);
  });
  actions.append(form);
  reason.focus();
}

async function sendRefusal(chunkId, reason, send) {
  if (busy) return;
  busy = true;
  send.disabled = true;
  try {
    await api("/reject", { chunk_id: chunkId, reason });
    notify("Refused. Nothing was charged, and the agent was told why.", "good");
  } catch (error) {
    // Keep the form, with what was typed, so it can be sent again.
    notify(`Could not refuse: ${error.message}`, "bad");
    send.disabled = false;
    return;
  } finally {
    busy = false;
  }
  await refresh(true);
}

// Everything that matters to the reader; the time stamps change with every poll.
function shownContent(statement) {
  return JSON.stringify([statement.chunk_id, statement.review_token, statement.route, statement.charge]);
}

async function signCharge(chunkId, button) {
  const encoded = latest.get(chunkId);
  const slip = view.waiting.querySelector(`[data-chunk="${CSS.escape(chunkId)}"]`);
  if (!encoded || !slip) return;
  // Never sign bytes that differ from what is on screen.
  if (shownContent(parseStatement(encoded)) !== slip.dataset.shown) {
    notify("This request changed. Read it again before you approve it.", "bad");
    await refresh(true);
    return;
  }
  const { charge } = parseStatement(encoded);
  await whileBusy(button, "Not approved", async () => {
    await api("/sign", await signatureFor(encoded, device, enrolled));
    notify(`Approved. ${charge.card} can be charged ${money(charge.amount_minor, charge.currency)}, once.`, "good");
  });
}

function renderBlocked(items) {
  view.blocked.replaceChildren(
    ...items.map((item) => {
      const box = el("article", "blocked");
      box.append(
        el("h2", "", "Blocked"),
        el("p", "", `The agent asked for more than one specific charge. Nobody can approve that: not you, not ${company}.`),
        el("p", "blocked__detail", item.reason)
      );
      return box;
    })
  );
}

// --- keeping the page up to date ---------------------------------------------------

function render(state, force) {
  ({ company, card, devices: enrolled } = state);
  view.company.textContent = company;
  view.customer.textContent = state.customer.title;
  view.rule.textContent = `A charge on ${card} needs your yes. One made without it shows up below in red.`;
  document.title = `${state.customer.title} · ${company}`;
  latest = new Map(state.waiting.map((entry) => [entry.chunk_id, entry.statement]));
  const canSign = Boolean(signingMeans(device, enrolled));
  const shown = state.waiting.map((entry) => [shownContent(parseStatement(entry.statement)), entry.mandate]);
  const key = JSON.stringify([shown, state.blocked, enrolled, canSign, state.mandate]);
  if (!force && key === shownKey) return;
  // Leave the page alone while someone is typing a refusal.
  if (!force && view.waiting.querySelector(".refusal")) return;
  // Something new arrived by itself: an older banner no longer applies.
  if (!force && shownKey) notify("");
  shownKey = key;
  renderDevice(state.passkey_origins);
  renderMandate(state.mandate, canSign, company);
  view.waiting.replaceChildren(...state.waiting.map((entry) => renderCharge(entry, canSign)));
  if (!state.waiting.length && canSign) view.waiting.append(el("p", "empty", "Nothing is waiting for your yes."));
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
    if (force || polls % HISTORY_EVERY === 0) renderHistory((await api("/history")).charges, company);
    polls += 1;
  } catch (error) {
    notify(`Cannot load this page: ${error.message}`, "bad");
  }
}

async function loop() {
  // Always load once; after that, only poll while the page is on screen.
  if (!busy && (!customer || !document.hidden)) await refresh(false);
  setTimeout(loop, POLL_MS);
}

loop();

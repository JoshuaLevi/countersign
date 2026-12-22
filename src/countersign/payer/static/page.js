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
  ["sheet", "plate", "company", "customer", "card", "device", "notice", "waiting", "blocked", "colophon"].map((id) => [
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
let troubled = false; // the notice says that the page cannot be brought up to date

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

// Only a currency whose sign nobody else uses here; any other keeps its three letters.
const SIGNS = { USD: "$" };

function money(minor, currency) {
  const whole = Math.floor(minor / 100).toLocaleString("en-US");
  return withSigns(`${currency.toUpperCase()} ${whole}.${String(minor % 100).padStart(2, "0")}`);
}

// Amounts in sentences that come from the server read "USD 100.00".
function withSigns(text) {
  return text.replace(/\b([A-Z]{3}) (?=\d)/g, (found, code) => SIGNS[code] || found);
}

function visitName(visit) {
  const date = /^\d{4}-\d{2}-\d{2}$/.test(visit) ? new Date(`${visit}T12:00:00`) : null;
  if (!date || Number.isNaN(date.getTime())) return `Visit ${visit}`;
  return `Visit on ${date.toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "long" })}`;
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

async function setUpBrowserKey(label, digits) {
  // The private key is created here and cannot be exported, not even by this page.
  const pair = await crypto.subtle.generateKey(KEY_ALGORITHM, false, ["sign"]);
  const jwk = await crypto.subtle.exportKey("jwk", pair.publicKey);
  const publicKey = { kty: jwk.kty, crv: jwk.crv, x: jwk.x, y: jwk.y };
  const result = await api("/enroll", { jwk: publicKey, label, invite: inviteCode(), digits });
  device = { keyId: result.key_id, label: result.label, privateKey: pair.privateKey };
  await storeDevice(customer.name, device);
}

let madeHere = null; // a mistyped digit should not leave a second passkey on the device

async function setUpPasskey(label, digits) {
  // The device creates and keeps the key; it asks for a face, fingerprint or PIN.
  madeHere = madeHere || (await createPasskey(company, customer));
  const passkey = { credential_id: madeHere.credentialId, origin: location.origin };
  await api("/enroll", { jwk: madeHere.jwk, label, invite: inviteCode(), digits, passkey });
  madeHere = null; // on file now; the next set-up link asks the device again
}

// --- setting up ---------------------------------------------------------------

function deviceLine(means) {
  const line = el("p", "device__line", "Approves with: ");
  line.append(el("strong", "", means.label));
  return line;
}

// Under a green button: what the device does when it is pressed.
function whatItAsks() {
  const asks = signingMeans(device, enrolled)?.kind === "passkey";
  return asks ? [el("p", "actions__asks", "Asks for your face, fingerprint or PIN")] : [];
}

function submitButton(className, text, means) {
  const button = el("button", className, text);
  button.type = "submit";
  button.dataset.means = means;
  return button;
}

function inputField(words, settings) {
  const field = el("label", "field");
  const input = Object.assign(el("input"), { required: true, ...settings });
  field.append(el("span", "", words), input);
  return [input, field];
}

function setUpForm(passkeys) {
  const form = el("form", "setup");
  const intro = passkeys
    ? `From now on this device asks for your face, fingerprint or PIN before the card is charged. ${company} never receives the key.`
    : `From now on this browser approves charges on the card. ${company} never receives the key.`;
  form.append(el("h2", "", `Turn on approvals for ${card}`), el("p", "", intro));
  const [digits, digitsField] = inputField("Your six digits", {
    name: "digits", inputMode: "numeric", autocomplete: "one-time-code", pattern: " *[0-9]{3} ?[0-9]{3} *", maxLength: 9,
    title: "six digits, for example 123 456",
  });
  const help = el("p", "field__help", `${company} tells you these by phone or in person, never in the message with this link.`);
  help.id = "digits-help";
  digits.setAttribute("aria-describedby", help.id);
  const [label, labelField] = inputField("Name for this device", { name: "label", maxLength: 60, value: guessLabel() });
  form.append(digitsField, help, labelField);
  form.append(submitButton("button--sign", "Turn on approvals", passkeys ? "passkey" : "browser key"));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (form.reportValidity()) setUp(form, label.value.trim(), digits.value, event.submitter);
  });
  return form;
}

// This key never asks for a face, so nobody is offered it before their device failed to make a passkey.
function offerBrowserKey(form) {
  if (form.querySelector('[data-means="browser key"]')) return;
  form.append(submitButton("button--quiet", "Use a key kept in this browser instead", "browser key"));
}

async function setUp(form, label, digits, pressed) {
  if (busy) return;
  busy = true;
  const passkey = Boolean(pressed) && pressed.dataset.means === "passkey";
  form.querySelectorAll("button").forEach((button) => (button.disabled = true));
  try {
    if (passkey) await setUpPasskey(label, digits);
    else await setUpBrowserKey(label, digits);
    history.replaceState(null, "", location.pathname);
    notify(`Approvals are on. ${card} now waits for your yes.`, "good");
  } catch (error) {
    // Keep the form, with what was typed, so it can be sent again.
    notify(`Set-up failed: ${error.message}`, "bad");
    if (passkey && !madeHere) offerBrowserKey(form);
    form.querySelectorAll("button").forEach((button) => (button.disabled = false));
    return;
  } finally {
    busy = false;
  }
  await refresh(true);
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

function chargeLines(charge) {
  const lines = el("ul", "lines");
  for (const item of charge.items) {
    const line = el("li", "line");
    line.append(el("span", "line__name", item.text), el("span", "line__amount", money(item.amount_minor, charge.currency)));
    lines.append(line);
  }
  return lines;
}

// For whoever wants to know exactly what is signed.
function routeDetails(route) {
  const details = el("details", "route");
  details.append(
    el("summary", "", "What your yes opens"),
    el("p", "", "The agent's computer cannot charge a card. Your yes opens one address at Stripe, and it closes after one use:"),
    el("code", "", `${route.method} ${route.path}`)
  );
  return details;
}

// --- talking with the agent about a bill ------------------------------------------

function saidBy(who, text, className) {
  const line = el("p", className);
  line.append(el("b", "", who), text);
  return line;
}

function talk(entry, description) {
  const box = el("section", "talk");
  const note = entry.agent_note === description ? "" : entry.agent_note; // some say the same thing twice
  if (note) box.append(saidBy("The agent's note (not checked)", note, "claim"));
  for (const turn of entry.questions) {
    box.append(saidBy("You asked", turn.question, "claim claim--you"));
    box.append(
      turn.answer
        ? saidBy("The agent's answer (not checked)", turn.answer, "claim")
        : el("p", "talk__wait", "The agent is looking this up. The answer appears here.")
    );
  }
  return box;
}

function renderCharge(entry, canSign) {
  const statement = parseStatement(entry.statement);
  const charge = statement.charge;
  const amount = money(charge.amount_minor, charge.currency);
  const slip = el("article", "slip");
  slip.dataset.chunk = statement.chunk_id;
  slip.dataset.shown = shownContent(statement);

  const total = el("p", "total");
  total.append(el("span", "", "Total"), el("span", "total__amount", amount));
  slip.append(
    el("p", "slip__when", visitName(charge.visit)),
    el("p", "slip__what", charge.description),
    el("p", "slip__by", "Written by the agent, from the notes of the visit."),
    chargeLines(charge),
    total,
    el("p", "slip__card", `One charge, on ${charge.card}.`)
  );

  const flag = mandateFlag(entry.mandate);
  if (entry.mandate && entry.mandate.by_itself) {
    slip.append(flag); // nothing to decide: the owner said yes to this in advance
    return slip;
  }
  const said = talk(entry, charge.description);
  if (said.childElementCount) slip.append(said);
  if (flag) slip.append(flag);
  slip.append(chargeActions(charge, amount, canSign, entry.may_ask), routeDetails(statement.route));
  return slip;
}

function chargeActions(charge, amount, canSign, mayAsk) {
  const actions = el("div", "actions");
  const sign = el("button", "button--sign", `Approve ${amount}`);
  sign.type = "button";
  sign.disabled = !canSign;
  sign.addEventListener("click", () => signCharge(chunkFor(charge.payment_id), sign));
  const refuse = answerButton("button--refuse", "No", () => openForm(actions, charge.payment_id, REFUSAL));
  actions.append(sign, ...whatItAsks(), refuse);
  if (mayAsk) {
    actions.append(answerButton("button--ask", "Ask a question", () => openForm(actions, charge.payment_id, QUESTION)));
  }
  return actions;
}

function answerButton(className, text, act) {
  const button = el("button", className, text);
  button.type = "button";
  button.addEventListener("click", act);
  return button;
}

// The two things an owner can write under a bill.
const REFUSAL = {
  path: "/reject",
  field: "reason",
  label: "Why not? The agent and the office will read this",
  example: "I did not agree to this",
  button: ["button--refuse", "Send my no"],
  done: "Refused. Nothing was charged, and the agent was told why.",
  failed: "Could not refuse",
};
const QUESTION = {
  path: "/question",
  field: "question",
  label: "What do you want to know? The agent answers here",
  example: "Is this not part of my plan?",
  button: ["button--ask", "Send my question"],
  done: "Sent. The agent looks it up and answers under the bill. Nothing is charged in the meantime.",
  failed: "Could not send your question",
};

function openForm(actions, paymentId, kind) {
  const open = actions.querySelector(".writing");
  if (open) open.remove();
  const form = el("form", "writing");
  const field = el("label", "field");
  const text = el("textarea");
  Object.assign(text, { maxLength: 300, required: true, placeholder: kind.example });
  field.append(el("span", "", kind.label), text);
  const send = el("button", ...kind.button);
  send.type = "submit";
  form.append(field, send);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    sendWords(paymentId, kind, text.value.replace(/\s+/g, " ").trim(), form);
  });
  actions.append(form);
  text.focus();
}

async function sendWords(paymentId, kind, words, form) {
  if (busy) return;
  busy = true;
  const send = form.querySelector("button");
  send.disabled = true;
  try {
    await api(kind.path, { chunk_id: chunkFor(paymentId), [kind.field]: words });
    form.remove();
    notify(kind.done, "sent");
  } catch (error) {
    // Keep the form, with what was typed, so it can be sent again.
    notify(`${kind.failed}: ${error.message}`, "bad");
    send.disabled = false;
    return;
  } finally {
    busy = false;
  }
  await refresh(true);
}

// The request that is waiting for this bill now. The agent replaces it when it answers a question.
function chunkFor(paymentId) {
  for (const [chunk, encoded] of latest) {
    if (parseStatement(encoded).charge.payment_id === paymentId) return chunk;
  }
  return "gone";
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
        el("p", "blocked__detail", withSigns(item.reason))
      );
      return box;
    })
  );
}

// --- keeping the page up to date ---------------------------------------------------

// A 1 has more air on one side than a 4. How far to move a number so that it hangs in the middle.
function offCenter(number) {
  const pen = document.createElement("canvas").getContext("2d");
  pen.font = getComputedStyle(view.plate).font;
  const ink = pen.measureText(number);
  return ink.width - ink.actualBoundingBoxRight + ink.actualBoundingBoxLeft;
}

// A street number belongs on the plate. A customer without one just has a name.
function showName(title) {
  const [, number, street] = /^(\d{1,4}[A-Za-z]?) (.+)$/.exec(title) || [title, "", title];
  view.plate.textContent = number;
  view.plate.hidden = !number;
  view.plate.classList.toggle("plate--long", number.length > 3);
  view.plate.style.textIndent = `${offCenter(number)}px`;
  view.customer.textContent = street;
  view.customer.setAttribute("aria-label", title);
}

function render(state, force) {
  ({ company, card, devices: enrolled } = state);
  view.company.textContent = company;
  showName(state.customer.title);
  view.card.textContent = `Your ${card}`;
  document.title = `${state.customer.title} · ${company}`;
  latest = new Map(state.waiting.map((entry) => [entry.chunk_id, entry.statement]));
  const canSign = Boolean(signingMeans(device, enrolled));
  const shown = state.waiting.map((entry) => [
    shownContent(parseStatement(entry.statement)), entry.mandate, entry.agent_note, entry.questions,
  ]);
  const key = JSON.stringify([shown, state.blocked, enrolled, canSign, state.mandate]);
  if (!force && key === shownKey) return;
  // Leave the page alone while someone is writing.
  if (!force && view.waiting.querySelector(".writing")) return;
  // Something new arrived by itself: an older banner no longer applies.
  if (!force && shownKey) notify("");
  shownKey = key;
  renderDevice(state.passkey_origins);
  renderMandate(state.mandate, canSign, company);
  view.waiting.replaceChildren(...state.waiting.map((entry) => renderCharge(entry, canSign)));
  const quiet = !state.waiting.length && !state.mandate.draft;
  if (quiet && canSign) view.waiting.append(el("p", "empty", "Nothing is waiting for your yes."));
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
    if (troubled) notify("");
    troubled = false;
  } catch (error) {
    troubled = true;
    notify(`${customer ? "This page is not up to date" : "This page cannot be loaded"}: ${error.message}.`, "bad");
  }
}

async function loop() {
  // Always load once; after that, only poll while the page is on screen.
  if (!busy && (!customer || !document.hidden)) await refresh(false);
  setTimeout(loop, POLL_MS);
}

// A set-up link that is opened where this page already is only changes the part after the "#".
window.addEventListener("hashchange", () => {
  notify("");
  refresh(true);
});
loop();

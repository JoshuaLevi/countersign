// The customer page: charges on somebody's own card. Loaded last; see shared.js
// for the two rules that shape it.
"use strict";

const HISTORY_EVERY = 4; // polls between two looks at the card's record

let card = "";
let polls = 0;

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

function chargeLines(charge) {
  const lines = el("ul", "lines");
  for (const item of charge.items) {
    const line = el("li", "line");
    line.append(el("span", "line__name", item.text), el("span", "line__amount", money(item.amount_minor, charge.currency)));
    lines.append(line);
  }
  return lines;
}

// --- talking with the agent about a bill ------------------------------------------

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

// --- a charge waiting for a yes -------------------------------------------------

function renderCharge(entry, canSign) {
  const statement = parseStatement(entry.statement);
  const charge = statement.charge;
  const amount = money(charge.amount_minor, charge.currency);
  const slip = slipFor(statement);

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
  slip.append(
    chargeActions(statement, amount, canSign, entry.may_ask),
    routeDetails(
      statement.route,
      "The agent's computer cannot charge a card. Your yes opens one address at Stripe, and it closes after one use:"
    )
  );
  return slip;
}

function chargeActions(statement, amount, canSign, mayAsk) {
  const done = `${statement.charge.card} can be charged ${amount}, once.`;
  const actions = actionsFor(statement, { yes: `Approve ${amount}`, done, refusal: REFUSAL, canSign });
  if (mayAsk) {
    const ask = () => openForm(actions, statement.charge.payment_id, QUESTION);
    actions.append(answerButton("button--ask", "Ask a question", ask));
  }
  return actions;
}

startPage({
  words: {
    turnOn: () => `Turn on approvals for ${card}`,
    fromNowOn: (passkeys) =>
      passkeys
        ? `From now on this device asks for your face, fingerprint or PIN before the card is charged. ${company} never receives the key.`
        : `From now on this browser approves charges on the card. ${company} never receives the key.`,
    digits: () => `${company} tells you these by phone or in person, never in the message with this link.`,
    ready: () => `Approvals are on. ${card} now waits for your yes.`,
    notSetUp: () => `This device is not set up to approve charges. Ask ${company} for a set-up link.`,
    blocked: () => `The agent asked for more than one specific charge. Nobody can approve that: not you, not ${company}.`,
    detail: withSigns,
  },
  header(state) {
    card = state.card;
    view.card.textContent = `Your ${card}`;
  },
  nameOf: (statement) => statement.charge.payment_id,
  content: (statement) => statement.charge,
  watched: (state) => [state.mandate, state.waiting.map((entry) => [entry.mandate, entry.questions])],
  show(state, canSign) {
    renderMandate(state.mandate, canSign, company);
    view.waiting.replaceChildren(...state.waiting.map((entry) => renderCharge(entry, canSign)));
    const quiet = !state.waiting.length && !state.mandate.draft;
    if (quiet && canSign) view.waiting.append(el("p", "empty", "Nothing is waiting for your yes."));
  },
  async after(force) {
    if (force || polls % HISTORY_EVERY === 0) renderHistory((await api("/history")).charges, company);
    polls += 1;
  },
});

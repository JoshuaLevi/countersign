// The page for every other request that needs somebody's yes. Loaded last; see
// shared.js for the two rules that shape it.
"use strict";

let service = "";

const REFUSAL = {
  path: "/reject",
  field: "reason",
  label: "Why not? The agent will read this",
  example: "I still need this",
  button: ["button--refuse", "Send my no"],
  done: "Refused. Nothing was done, and the agent was told why.",
  failed: "Could not refuse",
};

function renderRequest(entry, canSign) {
  const statement = parseStatement(entry.statement);
  const slip = slipFor(statement);
  slip.append(
    el("p", "slip__when", "The agent wants to do this:"),
    el("p", "slip__ask", statement.says),
    el("p", "slip__by", `Once, at ${statement.route.host}. These words come from the settings, not from the agent.`)
  );
  if (entry.agent_note) {
    const said = el("section", "talk");
    said.append(saidBy("The agent's note (not checked)", entry.agent_note, "claim"));
    slip.append(said);
  }
  const done = "The agent can do this now, once.";
  slip.append(
    actionsFor(statement, { yes: "Approve", done, refusal: REFUSAL, canSign }),
    routeDetails(
      statement.route,
      `The agent's computer cannot do this. Your yes opens one address at ${statement.route.host}, and it closes after one use:`
    )
  );
  return slip;
}

startPage({
  words: {
    turnOn: () => `Turn on approvals for ${service}`,
    fromNowOn: (passkeys) =>
      passkeys
        ? "From now on this device asks for your face, fingerprint or PIN before the agent may do something that needs your yes. The key stays on the device."
        : "From now on this browser approves what needs your yes. The key stays in this browser.",
    digits: () => "They were made together with this link. If somebody else sent you the link, they tell you the digits by phone or in person.",
    ready: () => "Approvals are on. What needs your yes now waits for it.",
    notSetUp: () => "This device is not set up to approve anything yet. That takes a set-up link.",
    blocked: () => "The agent asked for more than one exact request. Nobody can approve that, not even you.",
  },
  header(state) {
    service = state.service;
    view.card.textContent = `What needs your yes at ${service}`;
  },
  nameOf: (statement) => `${statement.route.method} ${statement.route.path}`,
  content: (statement) => statement.says,
  watched: () => null,
  show(state, canSign) {
    view.waiting.replaceChildren(...state.waiting.map((entry) => renderRequest(entry, canSign)));
    if (!state.waiting.length && canSign) view.waiting.append(el("p", "empty", "Nothing is waiting for your yes."));
  },
});

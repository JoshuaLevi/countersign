// Standing permission section of the payer page. Loaded before page.js and
// shares its helpers.
//
// The same two rules apply here:
//  1. What is shown is what is signed: the limits are rendered from the exact
//     bytes the device key signs.
//  2. Text that may come from an AI agent only reaches the page as textContent.
"use strict";

let shownMandate = ""; // the statement (base64url) whose limits are on screen

function longDate(text) {
  return new Date(text).toLocaleString("en-GB", {
    weekday: "short",
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function termList(items) {
  const list = el("ul", "permit__terms");
  for (const text of items) list.append(el("li", "", text));
  return list;
}

function boundaryDetails(rules, fingerprint) {
  const details = el("details", "permit__boundary");
  details.append(
    el("summary", "", "What the agent's computer can reach"),
    el(
      "p",
      "",
      "Before every order, the gateway proves that the agent's sandbox stays inside this list. " +
        "The list is the gateway's reading of the boundary; your signature covers the fingerprint."
    )
  );
  const list = el("ul", "permit__rules");
  for (const item of rules) {
    const row = el("li");
    row.append(el("span", "", item.plain || "other access"), el("code", "", item.rule));
    list.append(row);
  }
  details.append(list, el("p", "permit__fingerprint", `Boundary fingerprint ${fingerprint}`));
  return details;
}

function renderDraft(draft, canSign, shop) {
  const terms = parseStatement(draft.statement);
  const card = el("article", "permit permit--draft");
  card.append(
    el("p", "permit__kicker", "Standing permission requested"),
    el("p", "permit__lead", `${shop} asks: may routine parts be ordered on your account without asking you each time?`),
    termList([
      `Up to ${money(terms.budget_minor, terms.currency)} in total`,
      `At most ${terms.max_line_quantity} of any one part`,
      `Delivered only to ${terms.delivery_address}`,
      `Until ${longDate(terms.expires_at)}`,
    ]),
    el("p", "permit__note", "Anything outside these limits still waits for your signature. You can withdraw this at any time."),
    boundaryDetails(draft.boundary.rules, terms.boundary_sha256.slice(0, 12))
  );
  const actions = el("div", "actions");
  const sign = el("button", "button--sign", "Sign standing permission");
  sign.type = "button";
  sign.disabled = !canSign;
  sign.addEventListener("click", () => signMandate(draft.statement, sign));
  const decline = el("button", "button--quiet", "No, ask me every time");
  decline.type = "button";
  decline.addEventListener("click", () =>
    mandateAction("/mandate/decline", "Declined. You will be asked for every order.", "Declined a standing permission")
  );
  actions.append(sign, decline);
  card.append(actions);
  return card;
}

function renderActive(active) {
  const card = el("article", active.expired ? "permit permit--over" : "permit permit--active");
  card.append(el("p", "permit__kicker", active.expired ? "Standing permission ended" : "Standing permission in force"));
  const left = el("p", "permit__left");
  left.append(el("strong", "", active.left), ` left of ${active.budget}`);
  card.append(
    left,
    termList([
      `At most ${active.max_line_quantity} of any one part`,
      `Delivered only to ${active.delivery_address}`,
      `Until ${longDate(active.expires_at)}`,
    ])
  );
  if (active.orders.length) {
    const list = el("ol", "permit__orders");
    for (const order of active.orders) {
      const row = el("li");
      row.append(el("time", "", clock(new Date(order.at))), el("span", "", `${order.total} ordered inside your permission`));
      list.append(row);
    }
    card.append(list);
  }
  const withdraw = el("button", "button--quiet", "Withdraw permission");
  withdraw.type = "button";
  withdraw.addEventListener("click", () =>
    mandateAction("/mandate/withdraw", "Withdrawn. Every order needs your signature again.", "Withdrew the standing permission")
  );
  card.append(withdraw);
  return card;
}

function renderMandate(mandate, canSign, shop) {
  const host = document.getElementById("mandate");
  host.replaceChildren();
  shownMandate = "";
  if (!mandate) return;
  if (mandate.problem) host.append(el("p", "notice notice--bad", `Standing permission: ${mandate.problem}`));
  if (mandate.active) host.append(renderActive(mandate.active));
  if (mandate.draft) {
    host.append(renderDraft(mandate.draft, canSign, shop));
    shownMandate = mandate.draft.statement;
  }
}

// A note on an order slip: does the standing permission cover it, and if not, why not.
function mandateFlag(assessment) {
  if (!assessment) return null;
  const box = el("div", assessment.inside ? "flag flag--inside" : "flag flag--outside");
  if (assessment.inside) {
    box.append(el("b", "", "Inside your standing permission"), "It is being approved without asking you.");
    return box;
  }
  box.append(el("b", "", "Outside your standing permission"));
  const list = el("ul");
  for (const reason of assessment.reasons) list.append(el("li", "", reason));
  box.append(list);
  return box;
}

async function signMandate(encoded, button) {
  if (busy) return;
  // Never sign bytes that differ from what is on screen.
  if (encoded !== shownMandate) {
    notify("This request changed. Read it again before signing.", "bad");
    await refresh(true);
    return;
  }
  busy = true;
  button.disabled = true;
  button.textContent = "Signing…";
  try {
    await api("/mandate/sign", await signatureFor(encoded, device, enrolled));
    const terms = parseStatement(encoded);
    remember(`Signed a standing permission up to ${money(terms.budget_minor, terms.currency)}`);
    notify("Signed. Orders inside these limits go through without asking you.", "good");
  } catch (error) {
    notify(`Not signed: ${error.message}`, "bad");
  } finally {
    busy = false;
    await refresh(true);
  }
}

async function mandateAction(path, done, logged) {
  if (busy) return;
  busy = true;
  try {
    await api(path, {});
    remember(logged);
    notify(done, "good");
  } catch (error) {
    notify(`That did not work: ${error.message}`, "bad");
  } finally {
    busy = false;
    await refresh(true);
  }
}

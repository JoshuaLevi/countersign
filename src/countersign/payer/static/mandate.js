// Standing permission section of the customer page. Loaded before page.js and
// shares its helpers.
//
// The same two rules apply here:
//  1. What is shown is what is signed: the limits are rendered from the exact
//     bytes the device key signs.
//  2. Text that may come from an AI agent only reaches the page as textContent.
"use strict";

let shownMandate = ""; // the statement (base64url) whose limits are on screen

function longDate(text) {
  return new Date(text).toLocaleDateString("en-GB", { day: "numeric", month: "long", year: "numeric" });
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
      "Before every charge, the gateway proves that the agent's sandbox stays inside this list. " +
        "Your approval covers the list by its fingerprint."
    )
  );
  const list = el("ul", "permit__rules");
  for (const item of rules) {
    const row = el("li");
    row.append(el("span", "", item.plain || "other access"), el("code", "", item.rule));
    list.append(row);
  }
  details.append(list, el("p", "permit__fingerprint", `Fingerprint ${fingerprint}`));
  return details;
}

function renderDraft(draft, canSign, company) {
  const terms = parseStatement(draft.statement);
  const card = el("article", "permit permit--draft");
  card.append(
    el("p", "permit__kicker", "Standing permission requested"),
    el("p", "permit__lead", `${company} asks: may small charges go through without asking you each time?`),
    termList([
      `Up to ${money(terms.max_charge_minor, terms.currency)} per visit`,
      `Up to ${money(terms.monthly_minor, terms.currency)} a month`,
      `Only on ${terms.card}`,
      `Until ${longDate(terms.expires_at)}`,
    ]),
    el("p", "permit__note", "Anything above these limits still waits for your yes. You can withdraw this at any time."),
    boundaryDetails(draft.boundary.rules, terms.boundary_sha256.slice(0, 12))
  );
  const actions = el("div", "actions");
  const sign = el("button", "button--sign", "Allow this");
  sign.type = "button";
  sign.disabled = !canSign;
  sign.addEventListener("click", () => signMandate(draft.statement, sign));
  const decline = el("button", "button--quiet", "No, ask me every time");
  decline.type = "button";
  decline.addEventListener("click", () => mandateAction("/mandate/decline", "Declined. You will be asked about every charge."));
  actions.append(sign, decline);
  card.append(actions);
  return card;
}

function renderActive(active) {
  const card = el("article", active.expired ? "permit permit--over" : "permit permit--active");
  card.append(el("p", "permit__kicker", active.expired ? "Standing permission ended" : "Standing permission in force"));
  const left = el("p", "permit__left");
  left.append(el("strong", "", active.left), ` left of ${active.monthly} this month`);
  card.append(left, termList([`Up to ${active.most} per visit, on ${active.card}`, `Until ${longDate(active.expires_at)}`]));
  const withdraw = el("button", "button--quiet", "Withdraw permission");
  withdraw.type = "button";
  withdraw.addEventListener("click", () => mandateAction("/mandate/withdraw", "Withdrawn. Every charge needs your yes again."));
  card.append(withdraw);
  return card;
}

function renderMandate(mandate, canSign, company) {
  const host = document.getElementById("mandate");
  host.replaceChildren();
  shownMandate = "";
  if (mandate.problem) {
    const sentence = `${mandate.problem[0].toUpperCase()}${mandate.problem.slice(1)}.`;
    host.append(el("p", "notice notice--bad", sentence));
  }
  if (mandate.active) host.append(renderActive(mandate.active));
  if (mandate.draft) {
    host.append(renderDraft(mandate.draft, canSign, company));
    shownMandate = mandate.draft.statement;
  }
}

// A note on a charge: does the standing permission cover it, and if not, why not.
function mandateFlag(assessment) {
  if (!assessment) return null;
  const box = el("div", assessment.inside ? "flag flag--inside" : "flag flag--outside");
  if (assessment.inside) {
    const what = assessment.by_itself
      ? "It goes through without asking you."
      : "The gateway did not let it through by itself, so it is up to you.";
    box.append(el("b", "", "Inside your standing permission"), what);
    return box;
  }
  box.append(el("b", "", "Why you are asked"), assessment.reasons[0]);
  return box;
}

async function signMandate(encoded, button) {
  // Never sign bytes that differ from what is on screen.
  if (encoded !== shownMandate) {
    notify("This request changed. Read it again before you approve it.", "bad");
    await refresh(true);
    return;
  }
  await whileBusy(button, "Not approved", async () => {
    await api("/mandate/sign", await signatureFor(encoded, device, enrolled));
    notify("Approved. Charges inside these limits go through without asking you.", "good");
  });
}

async function mandateAction(path, done) {
  await whileBusy(null, "That did not work", async () => {
    await api(path, {});
    notify(done, "good");
  });
}

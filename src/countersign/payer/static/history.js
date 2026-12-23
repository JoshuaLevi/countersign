// "On your card": what was really charged, and who said yes to it.
// Loaded between shared.js and page.js, and uses the helpers of both.
//
// The list comes from the card's own record at Stripe, so a charge that someone
// made outside the agent, by hand, shows up here too: in red, without a yes.
"use strict";

const YES_WORDS = {
  signed: (line) => `You approved this · ${line.by}`,
  standing: (line) => `Inside the limits you signed · ${line.by}`,
  nobody: () => "Nobody approved this",
};

function shortDate(text) {
  return new Date(text).toLocaleDateString("en-GB", { day: "numeric", month: "short" });
}

function historyLine(line) {
  const row = el("li", `charge charge--${line.yes}`);
  row.dataset.payment = line.payment_id;
  // A bill has lines from the price list. A charge made by hand has at most a description.
  const words = line.items.length ? line.items : [line.description || "Charge without a description"];
  const what = el("span", "charge__what");
  what.append(...words.map((text) => el("span", "charge__item", text)));
  row.append(
    el("time", "charge__when", shortDate(line.at)),
    what,
    el("span", "charge__amount", withSigns(line.total)),
    el("span", "charge__yes", YES_WORDS[line.yes](line))
  );
  return row;
}

function renderHistory(charges, company) {
  const host = document.getElementById("history");
  const alarm = document.getElementById("history-alarm");
  const strange = charges.filter((line) => line.yes === "nobody").length;
  host.hidden = !charges.length;
  alarm.hidden = !strange;
  alarm.textContent =
    strange === 1
      ? `One charge below was made without your approval. Ask ${company} about it.`
      : `${strange} charges below were made without your approval. Ask ${company} about them.`;
  document.getElementById("history-list").replaceChildren(...charges.map(historyLine));
}

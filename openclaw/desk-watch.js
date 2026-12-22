// OpenClaw runs this every few minutes, inside the customer's sandbox. No model is involved
// until there is something to do: a new visit note, a message, or the owner's answer.
// What a run left undone, because Stripe was busy for instance, counts again after an hour.
const run = await exec({ command: "python3 desk.py news" });
if (run.status !== "completed" || run.exitCode !== 0) {
  throw new Error("the desk could not be read: " + String(run.message || run.aggregated || "").slice(-200));
}
const { news } = JSON.parse(run.aggregated);
const before = (trigger.state || {}).seen || {};
const now = Date.now();
const undone = (item) => /: (open|drafted|approved)$/.test(item) && now - before[item] >= 60 * 60 * 1000;
const due = news.filter((item) => !(item in before) || undone(item));
const seen = Object.fromEntries(news.map((item) => [item, due.includes(item) ? now : before[item]]));
return { fire: due.length > 0, message: "New or still to do: " + due.join("; "), state: { seen } };

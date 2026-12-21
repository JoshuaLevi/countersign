// OpenClaw runs this every few minutes, inside the home's sandbox. No model is involved
// until there is something to do: a new visit note, a message, or the owner's answer.
const run = await exec({ command: "python3 desk.py news" });
if (run.status !== "completed" || run.exitCode !== 0) {
  throw new Error("the desk could not be read: " + String(run.message || run.aggregated || "").slice(-200));
}
const { news } = JSON.parse(run.aggregated);
const seen = (trigger.state || {}).news || [];
const fresh = news.filter((item) => !seen.includes(item));
return { fire: fresh.length > 0, message: "New since the last run: " + fresh.join("; "), state: { news } };

#!/usr/bin/env node
// Plays the owner of a card on the customer page, in a separate headless Chrome.
//
// The page and the passkey protocol are the real ones. The owner's device is
// not: Chrome's "virtual authenticator" stands in for the secure chip, so the
// whole signing path can be tested without anyone touching a fingerprint
// reader. Nothing here reaches the browser you use yourself.
//
//   node scripts/browser.mjs --profile DIR --url URL [--shots DIR] [--label NAME] [--phone] ACTION...
//
// Actions run in order:
//   setup-passkey=DIGITS   set this device up with a passkey (the URL must be a set-up link)
//   setup-browser-key=DIGITS  set it up with a key kept in the browser instead
//   setup-fails=DIGITS     try it with these digits; it must NOT go through
//   invite=CODE            open another set-up link where the page already is
//   buttons | notice       print the buttons that can be pressed now, or what the page says about the last thing done
//   takes=SECONDS          the owner takes this long to show a face when a passkey is made
//   wait-charge[=SECONDS]  wait until a charge is waiting for a yes
//   wait-request[=SECONDS] the same at another service; prints what the page says it will do
//   approve                press "Approve ..." on the first charge, and again when the page asks for that; it must be accepted
//   approve-fails          press it; it must NOT go through
//   refuse=REASON          say no to the first charge
//   ask=TEXT               ask the agent something about the first charge
//   wait-answer[=SECONDS]  wait until the agent has answered, and print the answer
//   allow-mandate | allow-mandate-fails | decline-mandate | withdraw-mandate
//   stranger               the device stops recognizing the person
//   owner                  the device recognizes the person again
//   wait-text=TEXT         wait until the page shows TEXT
//   shot=NAME              save NAME.png under --shots
//
// Needs Node 22 or newer and Google Chrome (set CHROME_BINARY to point elsewhere).

import { chmodSync, existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";

import { click, evaluate, pageConnection, present, quote, startChrome, waitFor } from "./chrome.mjs";

const CHARGE_WAIT_SECONDS = 180;
const PHONE = { width: 430, height: 932, deviceScaleFactor: 2, mobile: true };
const DESKTOP = { width: 900, height: 1100, deviceScaleFactor: 2, mobile: false };
const AUTHENTICATOR = {
  protocol: "ctap2",
  transport: "internal",
  hasResidentKey: true,
  hasUserVerification: true,
  isUserVerified: true,
  automaticPresenceSimulation: true,
};

function parseArguments(argv) {
  const options = { profile: "", url: "", shots: "", label: "", phone: false, actions: [] };
  for (let index = 0; index < argv.length; index += 1) {
    const word = argv[index];
    if (word === "--phone") options.phone = true;
    else if (["--profile", "--url", "--shots", "--label"].includes(word)) options[word.slice(2)] = argv[(index += 1)] || "";
    else if (word.startsWith("--")) throw new Error(`unknown option ${word}`);
    else options.actions.push(word);
  }
  if (!options.profile || !options.url) throw new Error("--profile DIR and --url URL are required");
  return options;
}

// Press a button, then wait for the page's verdict. Only a red notice means that it did not work.
async function pressAndRead(cdp, selector, what) {
  await waitFor(cdp, present(`${selector}:not([disabled])`), what);
  await evaluate(cdp, `document.getElementById("notice").hidden = true`);
  await click(cdp, selector);
  const verdict = `(() => {
    const notice = document.getElementById("notice");
    if (notice.hidden || !notice.textContent) return null;
    const { top, bottom } = notice.getBoundingClientRect();
    const seen = top >= 0 && bottom <= innerHeight;
    return { good: !notice.classList.contains("notice--bad"), text: notice.textContent, seen };
  })()`;
  const answered = await waitFor(cdp, verdict, `an answer after ${what}`);
  if (!answered.seen) throw new Error(`the answer after ${what} is off the screen: ${answered.text}`);
  return answered;
}

async function expectGood(cdp, selector, what) {
  return goodText(await pressAndRead(cdp, selector, what));
}

function goodText(verdict) {
  if (!verdict.good) throw new Error(`the page refused: ${verdict.text}`);
  return verdict.text;
}

async function expectBad(cdp, selector, what) {
  const before = cdp.problems.length;
  const verdict = await pressAndRead(cdp, selector, what);
  if (verdict.good) throw new Error(`it went through, but it should not have: ${verdict.text}`);
  // Chrome also reports the server's "no" as an error in the page. Here that is the right answer.
  cdp.problems = cdp.problems.filter((problem, index) => index < before || !/status of 403\b/.test(problem));
  return `refused as expected: ${verdict.text}`;
}

// A yes that crosses another route has to be given again. Somebody who reads that on their phone does so.
async function approve(cdp) {
  const [button, what] = ["#waiting .slip .button--sign", "approving the charge"];
  const before = cdp.problems.length;
  const first = await pressAndRead(cdp, button, what);
  if (first.good || !first.text.endsWith("once more.")) return goodText(first);
  cdp.problems = cdp.problems.filter((problem, index) => index < before || !/status of 409\b/.test(problem));
  return expectGood(cdp, button, what);
}

async function setUp(cdp, means, label, digits, verdict = expectGood) {
  const button = `form.setup button[data-means="${means}"]`;
  await waitFor(cdp, present(button), `the set-up form with a "${means}" button`);
  for (const [name, value] of Object.entries({ label, digits }).filter(([, words]) => words)) {
    await evaluate(cdp, `document.querySelector("form.setup input[name=${name}]").value = ${quote(value)}`);
  }
  return verdict(cdp, button, "setting up this device");
}

async function write(cdp, button, words, what) {
  await waitFor(cdp, present(`#waiting .slip ${button}`), `a charge, and a button for ${what}`);
  await click(cdp, `#waiting .slip ${button}`);
  await waitFor(cdp, present("#waiting .writing textarea"), "the text field");
  await evaluate(cdp, `document.querySelector("#waiting .writing textarea").value = ${quote(words)}`);
  return expectGood(cdp, "#waiting .writing button[type=submit]", what);
}

async function answer(cdp, seconds) {
  const settled = `document.querySelector("#waiting .claim--you") && !document.querySelector("#waiting .talk__wait")`;
  await waitFor(cdp, settled, "the agent's answer", seconds);
  return evaluate(cdp, `[...document.querySelectorAll("#waiting .talk .claim")].at(-1).lastChild.textContent`);
}

async function screenshot(cdp, directory, name) {
  if (!directory) throw new Error("shot needs --shots DIR");
  await waitFor(cdp, `document.getAnimations().every((one) => one.playState === "finished")`, "a page at rest");
  const { cssContentSize: size } = await cdp.send("Page.getLayoutMetrics");
  const clip = { x: 0, y: 0, width: size.width, height: size.height, scale: 1 };
  const { data } = await cdp.send("Page.captureScreenshot", { format: "png", clip, captureBeyondViewport: true });
  mkdirSync(directory, { recursive: true });
  const file = join(directory, `${name}.png`);
  writeFileSync(file, Buffer.from(data, "base64"));
  return file;
}

// --- the stand-in device --------------------------------------------------------------

async function addAuthenticator(cdp, storeFile) {
  await cdp.send("WebAuthn.enable");
  const { authenticatorId } = await cdp.send("WebAuthn.addVirtualAuthenticator", { options: AUTHENTICATOR });
  // Chrome forgets a virtual device when it closes; put its passkeys back.
  if (existsSync(storeFile)) {
    for (const credential of JSON.parse(readFileSync(storeFile, "utf8"))) {
      await cdp.send("WebAuthn.addCredential", { authenticatorId, credential });
    }
  }
  return authenticatorId;
}

async function saveAuthenticator(cdp, authenticatorId, storeFile) {
  const { credentials } = await cdp.send("WebAuthn.getCredentials", { authenticatorId });
  writeFileSync(storeFile, JSON.stringify(credentials), { mode: 0o600 });
  chmodSync(storeFile, 0o600);
}

// The virtual device answers at once. A person first has to look at the phone.
const slowOwner = (ms) => `(() => {
  const ask = navigator.credentials.create.bind(navigator.credentials);
  navigator.credentials.create = async (request) => {
    const made = await ask(request);
    await new Promise((done) => setTimeout(done, ${ms}));
    return made;
  };
})()`;

// --- actions ------------------------------------------------------------------------------

async function perform(cdp, action, context) {
  const [name, value = ""] = action.split(/=(.*)/s);
  const recognize = (isUserVerified) =>
    cdp.send("WebAuthn.setUserVerified", { authenticatorId: context.authenticatorId, isUserVerified });
  switch (name) {
    case "setup-passkey":
      return setUp(cdp, "passkey", context.label, value);
    case "setup-browser-key":
      return setUp(cdp, "browser key", context.label, value);
    case "setup-fails":
      return setUp(cdp, "passkey", context.label, value, expectBad);
    case "invite":
      await evaluate(cdp, `location.hash = ${quote(`invite=${value}`)}`);
      await waitFor(cdp, present("form.setup"), "the set-up form");
      return "the set-up form is there";
    case "buttons":
      return evaluate(cdp, `[...document.querySelectorAll("button:enabled")].map((button) => button.textContent).join(" | ")`);
    case "notice":
      return evaluate(cdp, `document.getElementById("notice").textContent`);
    case "takes":
      await evaluate(cdp, slowOwner(Number(value) * 1000));
      return `the owner needs ${Number(value)} seconds to show a face`;
    case "wait-charge":
      await waitFor(cdp, present("#waiting .slip"), "a charge", Number(value) || CHARGE_WAIT_SECONDS);
      return evaluate(cdp, `document.querySelector("#waiting .slip .total__amount").textContent`);
    case "wait-request":
      await waitFor(cdp, present("#waiting .slip__ask"), "a request", Number(value) || CHARGE_WAIT_SECONDS);
      return evaluate(cdp, `document.querySelector("#waiting .slip__ask").textContent`);
    case "approve":
      return approve(cdp);
    case "approve-fails":
      return expectBad(cdp, "#waiting .slip .button--sign", "approving the charge");
    case "refuse":
      return write(cdp, ".button--refuse", value || "I did not agree to this", "sending the refusal");
    case "ask":
      return write(cdp, ".button--ask", value || "What is this for?", "sending the question");
    case "wait-answer":
      return answer(cdp, Number(value) || CHARGE_WAIT_SECONDS);
    case "allow-mandate":
      return expectGood(cdp, "#mandate .permit--draft .button--sign", "allowing the standing permission");
    case "allow-mandate-fails":
      return expectBad(cdp, "#mandate .permit--draft .button--sign", "allowing the standing permission");
    case "decline-mandate":
      return expectGood(cdp, "#mandate .permit--draft .button--quiet", "declining the standing permission");
    case "withdraw-mandate":
      return expectGood(cdp, "#mandate .permit--active .button--quiet", "withdrawing the standing permission");
    case "stranger":
      await recognize(false);
      return "the device no longer recognizes the person";
    case "owner":
      await recognize(true);
      return "the device recognizes the person again";
    case "wait-text":
      await waitFor(cdp, `document.body.innerText.includes(${quote(value)})`, `the text "${value}"`);
      return "shown";
    case "shot":
      return screenshot(cdp, context.shots, value || "page");
    default:
      throw new Error(`unknown action ${name}`);
  }
}

async function run(options) {
  const profile = resolve(options.profile);
  mkdirSync(profile, { recursive: true });
  const storeFile = join(profile, "virtual-passkeys.json");
  const chrome = startChrome(profile);
  let failed = false;
  try {
    const cdp = await pageConnection(await chrome.endpoint);
    await Promise.all(["Page.enable", "Runtime.enable", "Log.enable"].map((method) => cdp.send(method)));
    await cdp.send("Emulation.setDeviceMetricsOverride", options.phone ? PHONE : DESKTOP);
    const authenticatorId = await addAuthenticator(cdp, storeFile);
    await cdp.send("Page.navigate", { url: options.url });
    await waitFor(cdp, `document.getElementById("customer")?.textContent.trim().length > 1`, "the page to load");
    const context = { authenticatorId, shots: options.shots, label: options.label };
    for (const action of options.actions) {
      try {
        console.log(`ok    ${action}: ${await perform(cdp, action, context)}`);
      } catch (error) {
        console.log(`FAIL  ${action}: ${error.message}`);
        failed = true;
        break;
      }
    }
    await saveAuthenticator(cdp, authenticatorId, storeFile);
    for (const problem of cdp.problems) console.log(`page error: ${problem}`);
    failed = failed || cdp.problems.length > 0;
    await cdp.send("Browser.close").catch(() => {}); // it may be gone before it answers
  } finally {
    chrome.child.kill();
  }
  return failed ? 1 : 0;
}

try {
  process.exitCode = await run(parseArguments(process.argv.slice(2)));
} catch (error) {
  console.error(`browser.mjs: ${error.message}`);
  process.exitCode = 2;
}

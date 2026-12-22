// Lets the reader change the amount and check the owner's signature, as Countersign does before OpenShell opens a
// route. The phone signed a hash of the whole bill, so one cent more is another hash. Nothing leaves the browser.
const form = document.querySelector("#check");

const bytes = (text) => Uint8Array.from(atob(text.replaceAll("-", "+").replaceAll("_", "/")), (one) => one.charCodeAt(0));
const base64url = (data) => btoa(String.fromCharCode(...data)).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
const read = (text) => JSON.parse(new TextDecoder().decode(bytes(text)));
const hash = async (data) => new Uint8Array(await crypto.subtle.digest("SHA-256", data));

// A passkey writes the two numbers of its signature in ASN.1. The browser wants them as 32 bytes each.
function twoNumbers(signature) {
  const both = new Uint8Array(64);
  let at = 2;
  for (const end of [32, 64]) {
    const next = at + 2 + signature[at + 1];
    const number = signature.slice(at + 2, next).slice(-32);
    both.set(number, end - number.length);
    at = next;
  }
  return both;
}

/** Is this signature from this phone, and is it under the bill with this amount? */
async function holds(phone, yes, cents) {
  const statement = read(yes.statement);
  const bill = JSON.stringify({ ...statement, charge: { ...statement.charge, amount_minor: cents } });
  const signedHash = read(yes.client_data).challenge;
  const { kty, crv, x, y } = phone.public_key;
  const curve = { name: "ECDSA", namedCurve: "P-256", hash: "SHA-256" };
  const key = await crypto.subtle.importKey("jwk", { kty, crv, x, y }, curve, false, ["verify"]);
  const signed = new Uint8Array([...bytes(yes.authenticator_data), ...(await hash(bytes(yes.client_data)))]);
  return {
    phone: await crypto.subtle.verify(curve, key, twoNumbers(bytes(yes.signature)), signed),
    bill: base64url(await hash(new TextEncoder().encode(bill))) === signedHash,
  };
}

function start() {
  const [phone, yes] = JSON.parse(form.querySelector("script").textContent).map((line) => line.record);
  const amount = form.querySelector("input");
  const answer = form.querySelector("output");
  const cents = () => Math.round(Number(amount.value) * 100);
  const check = async () => {
    const asked = cents();
    const found = await holds(phone, yes, asked);
    if (asked !== cents()) return; // changed again in the meantime
    const fits = found.phone && found.bill;
    form.classList.toggle("is-wrong", !fits);
    const mark = document.createElement("strong");
    mark.textContent = fits ? "It fits." : "It doesn’t fit.";
    const signed = found.phone ? `This phone never signed USD ${(asked / 100).toFixed(2)}.` : "Another phone signed this.";
    answer.replaceChildren(mark, fits ? " This phone signed exactly this bill." : ` ${signed}`);
  };
  amount.addEventListener("input", check);
  form.querySelector("button").addEventListener("click", () => {
    amount.value = ((cents() + 1) / 100).toFixed(2);
    check();
  });
  form.addEventListener("submit", (event) => event.preventDefault());
  return check().then(() => { form.hidden = false; });
}

if (form && window.crypto?.subtle) start();

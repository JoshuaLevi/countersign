// How this device signs. Loaded before page.js and shares its helpers.
//
// There are two kinds of signing device:
//  - a passkey: kept by the device itself (secure chip or screen lock). It only
//    signs after the device checked a fingerprint, a face or a PIN, and it only
//    signs for the address it was created on;
//  - a browser key: a key this browser keeps and cannot export.
//
// Either way the page never sees a private key, and what gets signed is the
// statement on screen: a passkey is handed the SHA-256 of the exact statement
// bytes as its challenge, a browser key signs the bytes themselves.
"use strict";

const PASSKEY_ALGORITHM = -7; // ES256: ECDSA on P-256 with SHA-256
const PASSKEY_TIMEOUT_MS = 120000;
const PASSKEY_KEY_FORMAT = { name: "ECDSA", namedCurve: "P-256" };

// The browser's own words for a refused passkey prompt are long and technical.
function passkeyProblem(error) {
  const plain = {
    NotAllowedError: "your device did not confirm it was you",
    InvalidStateError: "this device already has a passkey for this card",
    SecurityError: "passkeys do not work at this address",
  }[error && error.name];
  return plain ? new Error(plain) : error;
}

function passkeysWorkHere(origins) {
  return Boolean(window.PublicKeyCredential && navigator.credentials && origins.includes(location.origin));
}

async function createPasskey(company, customer) {
  const request = {
    rp: { name: company, id: location.hostname },
    user: { id: crypto.getRandomValues(new Uint8Array(16)), name: customer.title, displayName: customer.title },
    challenge: crypto.getRandomValues(new Uint8Array(32)),
    pubKeyCredParams: [{ type: "public-key", alg: PASSKEY_ALGORITHM }],
    authenticatorSelection: { residentKey: "preferred", userVerification: "required" },
    attestation: "none",
    timeout: PASSKEY_TIMEOUT_MS,
  };
  const credential = await navigator.credentials.create({ publicKey: request }).catch((error) => {
    throw passkeyProblem(error);
  });
  if (!credential) throw new Error("no passkey was created");
  if (credential.response.getPublicKeyAlgorithm() !== PASSKEY_ALGORITHM) {
    throw new Error("this device made a key of a kind that cannot be checked");
  }
  // The device hands out the public half only; turn it into the form that is kept on file.
  const key = await crypto.subtle.importKey("spki", credential.response.getPublicKey(), PASSKEY_KEY_FORMAT, true, ["verify"]);
  const jwk = await crypto.subtle.exportKey("jwk", key);
  return {
    jwk: { kty: jwk.kty, crv: jwk.crv, x: jwk.x, y: jwk.y },
    credentialId: base64UrlFromBytes(new Uint8Array(credential.rawId)),
  };
}

async function passkeySignature(credentialIds, statementBytes) {
  const request = {
    challenge: await crypto.subtle.digest("SHA-256", statementBytes),
    rpId: location.hostname,
    allowCredentials: credentialIds.map((id) => ({ type: "public-key", id: bytesFromBase64Url(id) })),
    userVerification: "required",
    timeout: PASSKEY_TIMEOUT_MS,
  };
  const assertion = await navigator.credentials.get({ publicKey: request }).catch((error) => {
    throw passkeyProblem(error);
  });
  if (!assertion) throw new Error("the device did not sign");
  return {
    credentialId: base64UrlFromBytes(new Uint8Array(assertion.rawId)),
    signature: base64UrlFromBytes(new Uint8Array(assertion.response.signature)),
    authenticator_data: base64UrlFromBytes(new Uint8Array(assertion.response.authenticatorData)),
    client_data: base64UrlFromBytes(new Uint8Array(assertion.response.clientDataJSON)),
  };
}

// What this device can sign with for this customer, or null.
//   browserKey: the record page.js keeps in this browser (or null)
//   enrolled:   the devices on file for this customer, from /state
function signingMeans(browserKey, enrolled) {
  if (browserKey && browserKey.privateKey && enrolled.some((item) => item.key_id === browserKey.keyId)) {
    return { kind: "browser key", label: browserKey.label };
  }
  const passkeys = enrolled.filter((item) => item.kind === "passkey" && item.origin === location.origin);
  if (passkeys.length && window.PublicKeyCredential) {
    return { kind: "passkey", passkeys, label: passkeys.map((item) => item.label).join(", ") };
  }
  return null;
}

// The body of a sign request for one statement (base64url of its exact bytes).
async function signatureFor(encoded, browserKey, enrolled) {
  const means = signingMeans(browserKey, enrolled);
  if (!means) throw new Error("this device is not set up to approve charges on this card");
  const bytes = bytesFromBase64Url(encoded);
  if (means.kind === "browser key") {
    const signature = await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, browserKey.privateKey, bytes);
    return { key_id: browserKey.keyId, statement: encoded, signature: base64UrlFromBytes(new Uint8Array(signature)) };
  }
  const signed = await passkeySignature(means.passkeys.map((item) => item.credential_id), bytes);
  const used = means.passkeys.find((item) => item.credential_id === signed.credentialId);
  if (!used) throw new Error("that passkey is not set up for this card");
  return {
    key_id: used.key_id,
    statement: encoded,
    signature: signed.signature,
    authenticator_data: signed.authenticator_data,
    client_data: signed.client_data,
  };
}

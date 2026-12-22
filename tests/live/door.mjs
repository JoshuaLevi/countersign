#!/usr/bin/env node
// Stands in for the sign-in that a company has in front of its own pages, such as oauth2-proxy. Everybody
// who comes to this door has signed in as WHO. What a visitor says about that itself is thrown away.
//
//   node tests/live/door.mjs PORT INSIDE WHO

import http from "node:http";
import net from "node:net";

const [port, inside, who] = process.argv.slice(2);
const CLAIMS = /^(x-forwarded-|forwarded$|x-real-ip$|x-openclaw-|tailscale-)/i;

function vouched(headers) {
  const kept = Object.entries(headers).filter(([name]) => !CLAIMS.test(name));
  return {
    ...Object.fromEntries(kept),
    "x-forwarded-user": who,
    "x-forwarded-for": "203.0.113.7", // somebody's address on the internet; this one belongs to nobody
    "x-forwarded-proto": "http",
    "x-forwarded-host": headers.host,
  };
}

const door = http.createServer((request, response) => {
  const passed = http.request(
    { host: "127.0.0.1", port: inside, method: request.method, path: request.url, headers: vouched(request.headers) },
    (answer) => {
      response.writeHead(answer.statusCode, answer.headers);
      answer.pipe(response);
    },
  );
  passed.on("error", () => response.writeHead(502).end());
  request.pipe(passed);
});

door.on("upgrade", (request, visitor, first) => {
  const passed = net.connect(Number(inside), "127.0.0.1", () => {
    const headers = Object.entries(vouched(request.headers)).map(([name, value]) => `${name}: ${value}\r\n`);
    passed.write(`${request.method} ${request.url} HTTP/1.1\r\n${headers.join("")}\r\n`);
    passed.write(first);
    passed.pipe(visitor).pipe(passed);
  });
  for (const [one, other] of [[passed, visitor], [visitor, passed]]) {
    one.on("error", () => other.destroy());
    one.on("close", () => other.destroy());
  }
});

door.listen(Number(port), "127.0.0.1", () => console.log("open"));

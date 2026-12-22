#!/usr/bin/env node
// Stands in for Chrome: agrees with everything, and is gone before it answers "Browser.close".
import { createHash } from "node:crypto";
import { createServer } from "node:http";

const WEBSOCKET = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"; // RFC 6455
const ANSWER = { result: { value: true }, authenticatorId: "one", credentials: [] };

function read(frame) {
  const long = (frame[1] & 0x7f) === 126;
  const start = long ? 8 : 6;
  const length = long ? frame.readUInt16BE(2) : frame[1] & 0x7f;
  const mask = frame.subarray(start - 4, start);
  const text = frame.subarray(start, start + length).map((byte, index) => byte ^ mask[index % 4]);
  return { message: JSON.parse(text.toString()), rest: frame.subarray(start + length) };
}

function write(message) {
  const text = Buffer.from(JSON.stringify(message));
  return Buffer.concat([Buffer.from([0x81, text.length]), text]);
}

const server = createServer((request, response) => {
  const page = { type: "page", webSocketDebuggerUrl: `ws://127.0.0.1:${server.address().port}/page` };
  response.end(JSON.stringify([page]));
});
server.on("upgrade", (request, socket) => {
  const accept = createHash("sha1").update(request.headers["sec-websocket-key"] + WEBSOCKET).digest("base64");
  socket.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
  socket.on("data", (frames) => {
    while (frames.length) {
      const { message, rest } = read(frames);
      if (message.method === "Browser.close") process.exit(0);
      socket.write(write({ id: message.id, result: ANSWER }));
      frames = rest;
    }
  });
});
server.listen(0, "127.0.0.1", () => console.error(`DevTools listening on ws://127.0.0.1:${server.address().port}/browser`));

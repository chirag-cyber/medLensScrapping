const { writeFileSync } = require("node:fs");
const { chromium } = require("playwright");
const { WebSocket } = require("ws");

const endpoint = new URL("/_ops/medlens/browser", process.env.MEDLENS_RELAY_ORIGIN);
endpoint.protocol = "wss:";
const audience = "https://api.mymedisaathi.com/_ops/medlens";
const maxPayload = 8 * 1024 * 1024;

async function identityToken() {
  const url = new URL(process.env.ACTIONS_ID_TOKEN_REQUEST_URL);
  url.searchParams.set("audience", audience);
  const response = await fetch(url, {
    headers: { Authorization: `Bearer ${process.env.ACTIONS_ID_TOKEN_REQUEST_TOKEN}` },
    signal: AbortSignal.timeout(15000),
  });
  if (!response.ok) throw new Error("Could not request GitHub identity");
  const { value } = await response.json();
  if (!value) throw new Error("GitHub identity response was empty");
  return value;
}

async function main() {
  const server = await chromium.launchServer({
    host: "127.0.0.1",
    headless: true,
    args: [
      "--disable-blink-features=AutomationControlled",
      "--no-sandbox",
      "--disable-dev-shm-usage",
      "--disable-gpu",
    ],
  });

  let worker;
  let browser;
  let session;
  let stopping = false;
  async function stop(status) {
    if (stopping) return;
    stopping = true;
    worker?.terminate();
    browser?.terminate();
    await server.close();
    process.exitCode = status;
  }
  process.once("SIGTERM", () => void stop(0));
  process.once("SIGINT", () => void stop(0));

  try {
    worker = new WebSocket(endpoint, {
      headers: { Authorization: `Bearer ${await identityToken()}` },
      handshakeTimeout: 15000,
      perMessageDeflate: false,
      maxPayload,
    });
    worker.on("unexpected-response", (request, response) => {
      console.error(`Chromium relay rejected the connection (HTTP ${response.statusCode}).`);
      response.resume();
      void stop(1);
    });
    worker.on("error", () => {
      console.error("Chromium relay connection failed.");
      void stop(1);
    });
    worker.on("close", () => void stop(1));
    worker.on("message", (frame) => {
      const [id, kind, content] = JSON.parse(frame.toString());
      if (id === "ready") {
        writeFileSync(process.argv[2], "ready\n", { mode: 0o600 });
      } else if (kind === "open") {
        browser?.terminate();
        session = id;
        const connection = new WebSocket(server.wsEndpoint(), { maxPayload });
        browser = connection;
        connection.on("message", (data) => {
          if (worker.readyState === WebSocket.OPEN) {
            worker.send(JSON.stringify([id, "data", data.toString()]));
          }
        });
        connection.on("error", () => connection.terminate());
        connection.on("close", () => {
          if (worker.readyState === WebSocket.OPEN && session === id) {
            worker.send(JSON.stringify([id, "close", ""]));
          }
        });
      } else if (id === session && browser) {
        if (kind === "close") {
          browser.close();
          browser = undefined;
          session = undefined;
        } else if (kind === "data") {
          const connection = browser;
          if (connection.readyState === WebSocket.CONNECTING) {
            connection.once("open", () => connection.send(content));
          } else if (connection.readyState === WebSocket.OPEN) {
            connection.send(content);
          }
        }
      }
    });
  } catch {
    await stop(1);
  }
}

main().catch(() => {
  console.error("GitHub Chromium failed to start.");
  process.exitCode = 1;
});

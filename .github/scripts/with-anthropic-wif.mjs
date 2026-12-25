// Run a command that only understands ANTHROPIC_API_KEY using Workload Identity
// Federation instead of a stored key:
//
//   node with-anthropic-wif.mjs <command> [args...]
//
// A federated token made from a GitHub OIDC token lives for about ten minutes,
// which is shorter than an OpenWiki run. So the command talks to a proxy on
// 127.0.0.1 that adds a valid token to each request and renews it when needed.
// The command itself never sees the token, only a random key for this proxy.
//
// Needs `permissions: id-token: write`, ANTHROPIC_FEDERATION_RULE_ID and
// ANTHROPIC_ORGANIZATION_ID. ANTHROPIC_WORKSPACE_ID is needed only when the rule
// covers more than one workspace.
import { spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import http from "node:http";
import https from "node:https";
import { constants } from "node:os";
import { pipeline } from "node:stream";

const AUDIENCE = "https://api.anthropic.com";
const RENEW_BEFORE_MS = 120_000;
const ATTEMPTS = 3;
const ALLOWED_PATH = /^\/v1\/(messages|models)(\/|\?|$)/;
const DROP_HEADERS = [
  "authorization", "x-api-key", "host", "connection", "keep-alive",
  "proxy-authorization", "proxy-connection", "te", "trailer", "upgrade",
];

function required(name) {
  const value = process.env[name]?.trim();
  if (!value) {
    console.error(`with-anthropic-wif: ${name} is not set`);
    process.exit(2);
  }
  return value;
}

const [command, ...args] = process.argv.slice(2);
if (!command) {
  console.error("usage: with-anthropic-wif.mjs <command> [args...]");
  process.exit(2);
}
const ruleId = required("ANTHROPIC_FEDERATION_RULE_ID");
const organizationId = required("ANTHROPIC_ORGANIZATION_ID");
const workspaceId = process.env.ANTHROPIC_WORKSPACE_ID?.trim();
const oidcUrl = required("ACTIONS_ID_TOKEN_REQUEST_URL");
const oidcToken = required("ACTIONS_ID_TOKEN_REQUEST_TOKEN");
const upstream = new URL(process.env.ANTHROPIC_BASE_URL?.trim() || AUDIENCE);

async function requestJson(what, url, init) {
  const response = await fetch(url, { ...init, signal: AbortSignal.timeout(30_000) });
  if (!response.ok) {
    const error = new Error(
      `${what} failed: HTTP ${response.status} ${(await response.text()).slice(0, 500)}`,
    );
    error.permanent = response.status < 500 && response.status !== 429;
    throw error;
  }
  return response.json();
}

async function exchange() {
  // A GitHub token can be exchanged only once, so every attempt gets a new one.
  const oidc = new URL(oidcUrl);
  oidc.searchParams.set("audience", AUDIENCE);
  const { value: assertion } = await requestJson("GitHub OIDC request", oidc, {
    headers: { authorization: `Bearer ${oidcToken}` },
  });
  const granted = await requestJson("Token exchange", new URL("/v1/oauth/token", upstream), {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      grant_type: "urn:ietf:params:oauth:grant-type:jwt-bearer",
      assertion,
      federation_rule_id: ruleId,
      organization_id: organizationId,
      ...(workspaceId ? { workspace_id: workspaceId } : {}),
    }),
  });
  if (!granted.access_token) throw new Error("Token exchange returned no access_token");
  if (process.env.GITHUB_ACTIONS) console.log(`::add-mask::${granted.access_token}`);
  const lifetimeMs = granted.expires_in * 1000;
  return {
    value: granted.access_token,
    renewAt: Date.now() + lifetimeMs - Math.min(RENEW_BEFORE_MS, lifetimeMs / 2),
  };
}

async function exchangeWithRetry() {
  for (let attempt = 1; ; attempt += 1) {
    try {
      return await exchange();
    } catch (error) {
      if (error.permanent || attempt === ATTEMPTS) throw error;
      await new Promise((resolve) => setTimeout(resolve, attempt * 1000));
    }
  }
}

let current;
let pending;
async function accessToken() {
  if (current && Date.now() < current.renewAt) return current.value;
  // Requests that arrive together share one exchange.
  pending ??= exchangeWithRetry().finally(() => { pending = undefined; });
  current = await pending;
  return current.value;
}

function sendError(res, status, type, message) {
  if (res.headersSent) return res.destroy();
  res.writeHead(status, { "content-type": "application/json" });
  res.end(JSON.stringify({ type: "error", error: { type, message } }));
}

const proxyKey = randomBytes(32).toString("hex");
const transport = upstream.protocol === "http:" ? http : https;

const server = http.createServer(async (req, res) => {
  const given = req.headers["x-api-key"] ?? req.headers.authorization?.replace(/^Bearer /i, "");
  if (given !== proxyKey) {
    return sendError(res, 401, "authentication_error", "Unknown proxy key");
  }
  if (!ALLOWED_PATH.test(req.url)) {
    return sendError(res, 404, "not_found_error", "Path not allowed by the proxy");
  }
  let token;
  try {
    token = await accessToken();
  } catch (error) {
    console.error(`with-anthropic-wif: ${error.message}`);
    return sendError(res, 401, "authentication_error", "Could not renew the federated token");
  }
  const headers = { ...req.headers };
  for (const name of DROP_HEADERS) delete headers[name];
  headers.authorization = `Bearer ${token}`;
  const forwarded = transport.request(
    new URL(req.url, upstream),
    { method: req.method, headers },
    (answer) => {
      const answerHeaders = { ...answer.headers };
      delete answerHeaders.connection;
      delete answerHeaders["keep-alive"];
      res.writeHead(answer.statusCode, answerHeaders);
      pipeline(answer, res, () => {});
    },
  );
  forwarded.on("error", (error) => sendError(res, 502, "api_error", error.message));
  res.on("close", () => forwarded.destroy());
  req.pipe(forwarded);
});

try {
  await accessToken(); // Fail here, with the reason, rather than inside the command.
} catch (error) {
  console.error(`with-anthropic-wif: ${error.message}`);
  console.error("The reason for a 401 is in the Claude Console: Workload identity > history.");
  process.exit(1);
}

server.listen(0, "127.0.0.1", () => {
  const env = {
    ...process.env,
    ANTHROPIC_API_KEY: proxyKey,
    ANTHROPIC_BASE_URL: `http://127.0.0.1:${server.address().port}`,
  };
  delete env.ACTIONS_ID_TOKEN_REQUEST_URL;
  delete env.ACTIONS_ID_TOKEN_REQUEST_TOKEN;
  const child = spawn(command, args, { env, stdio: "inherit" });
  for (const signal of ["SIGINT", "SIGTERM"]) process.on(signal, () => child.kill(signal));
  child.on("error", (error) => {
    console.error(`with-anthropic-wif: ${error.message}`);
    process.exit(127);
  });
  child.on("exit", (code, signal) => process.exit(code ?? 128 + constants.signals[signal]));
});

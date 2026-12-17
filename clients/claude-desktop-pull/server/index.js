#!/usr/bin/env node
// Marshal Pull: a local MCP server (Claude Desktop extension) that saves Marshal
// discovery files straight into a folder on this computer, without a browser
// download dialog.
//
// Security:
//  * Credentials (Marshal token, optional Cloudflare Access service token) come from
//    the extension's settings, which Claude Desktop keeps in the OS credential store.
//    They are sent only to the configured Marshal server, never to another host:
//    every URL must have that exact origin and a /files/ path, and redirects are not
//    followed (a redirect means sign-in failed).
//  * Discovery file names are untrusted. Each path segment is cleaned for Windows and
//    macOS, "." and ".." are refused, and the final path must stay inside the
//    download folder. Existing files are never overwritten.
//  * Each file is written to a temporary name and renamed only when complete, after
//    the size and (when the server sends it) SHA-256 match.
//
// No dependencies: Node 18+ built-ins only. MCP over stdio, newline-delimited JSON-RPC.

"use strict";

const crypto = require("node:crypto");
const fs = require("node:fs");
const fsp = require("node:fs/promises");
const path = require("node:path");
const readline = require("node:readline");
const { Readable } = require("node:stream");
const { pipeline } = require("node:stream/promises");

const SERVER_NAME = "marshal-pull";
const SERVER_VERSION = "0.1.0";
const MAX_FILES_PER_CALL = 100;
const CONCURRENCY = 3;

function setting(name) {
  const v = (process.env[name] || "").trim();
  // An optional setting left empty can arrive as the literal placeholder.
  return v.startsWith("${") ? "" : v;
}

const CONFIG = {
  server: setting("MARSHAL_URL").replace(/\/+$/, ""),
  token: setting("MARSHAL_TOKEN"),
  cfId: setting("CF_ACCESS_CLIENT_ID"),
  cfSecret: setting("CF_ACCESS_CLIENT_SECRET"),
  dir: setting("MARSHAL_DOWNLOAD_DIR"),
};

function serverOrigin() {
  try {
    const u = new URL(CONFIG.server);
    if (u.protocol !== "https:" && !["localhost", "127.0.0.1", "[::1]"].includes(u.hostname)) {
      return null; // credentials only over HTTPS (plain HTTP allowed for a local server)
    }
    return u.origin;
  } catch {
    return null;
  }
}

// ------------------------------------------------------------------ local paths

const WIN_RESERVED = /^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$/i;

function cleanSegment(seg) {
  let s = seg.normalize("NFC");
  s = s.replace(/[\u0000-\u001f\u007f<>:"/\\|?*]/g, "_");
  s = s.replace(/[. ]+$/g, ""); // Windows drops trailing dots and spaces
  s = s.trim();
  if (!s || s === "." || s === "..") return null;
  if (WIN_RESERVED.test(s)) s = "_" + s;
  if (s.length > 150) {
    const ext = path.extname(s).slice(0, 20);
    s = s.slice(0, 150 - ext.length) + ext;
  }
  return s;
}

function localTarget(root, parts) {
  const cleaned = parts.map(cleanSegment);
  if (!cleaned.length || cleaned.some((p) => p === null)) {
    throw new Error("unsafe or empty path");
  }
  const full = path.resolve(root, ...cleaned);
  const rel = path.relative(root, full);
  if (!rel || rel.startsWith("..") || path.isAbsolute(rel)) {
    throw new Error("path escapes the download folder");
  }
  return full;
}

async function freeName(file) {
  // Never overwrite: "name.pdf" -> "name (1).pdf" -> ...
  const ext = path.extname(file);
  const stem = file.slice(0, file.length - ext.length);
  for (let i = 0; i < 1000; i++) {
    const candidate = i === 0 ? file : `${stem} (${i})${ext}`;
    try {
      await fsp.access(candidate);
    } catch {
      return candidate;
    }
  }
  throw new Error("too many files with the same name");
}

async function sha256File(file) {
  const h = crypto.createHash("sha256");
  await pipeline(fs.createReadStream(file), h);
  return h.digest("hex");
}

// ------------------------------------------------------------------ downloads

function parseFileUrl(raw, origin) {
  let u;
  try {
    u = new URL(String(raw).trim());
  } catch {
    throw new Error("not a URL");
  }
  if (u.origin !== origin) {
    throw new Error(`refused: not the configured Marshal server (${origin})`);
  }
  if (u.username || u.password) throw new Error("refused: URL carries credentials");
  const segs = u.pathname.split("/").filter(Boolean);
  if (segs[0] !== "files" || segs.length < 3) {
    throw new Error("refused: only Marshal file links (/files/<case>/<path>) can be saved");
  }
  const parts = segs.slice(1).map((s) => {
    try {
      return decodeURIComponent(s);
    } catch {
      throw new Error("bad URL encoding");
    }
  });
  if (parts.some((p) => p.includes("/") || p.includes("\\"))) {
    throw new Error("refused: encoded slash in path");
  }
  // Fetch exactly this file; drop any query (e.g. ?dl=1) and fragment.
  return { fetchUrl: origin + u.pathname, parts }; // parts[0] = case slug
}

function authHeaders() {
  const h = { Authorization: `Bearer ${CONFIG.token}`, "User-Agent": `${SERVER_NAME}/${SERVER_VERSION}` };
  if (CONFIG.cfId && CONFIG.cfSecret) {
    h["CF-Access-Client-Id"] = CONFIG.cfId;
    h["CF-Access-Client-Secret"] = CONFIG.cfSecret;
  }
  return h;
}

async function saveOne(rawUrl, root, origin) {
  const { fetchUrl, parts } = parseFileUrl(rawUrl, origin);
  const res = await fetch(fetchUrl, { headers: authHeaders(), redirect: "manual" });
  if (res.status >= 300 && res.status < 400) {
    throw new Error(
      "the server redirected to a sign-in page: check the Cloudflare Access service token in the extension settings"
    );
  }
  if ((res.status === 401 || res.status === 403) && res.headers.get("cf-access-domain")) {
    throw new Error(
      `Cloudflare Access refused the request (${res.status}): check the Cloudflare service token ID and secret`
    );
  }
  if (res.status === 401) throw new Error("Marshal refused the token (401): check the Marshal token setting");
  if (res.status === 403) throw new Error("access denied (403)");
  if (res.status === 404) throw new Error("file not found on Marshal (404)");
  if (!res.ok || !res.body) throw new Error(`download failed (HTTP ${res.status})`);

  const expectedSize = Number(res.headers.get("content-length") || NaN);
  const expectedSha = (res.headers.get("x-marshal-sha256") || "").toLowerCase() || null;

  const target = localTarget(root, parts);
  await fsp.mkdir(path.dirname(target), { recursive: true });

  // Already saved and identical: don't download a second copy.
  try {
    const st = await fsp.stat(target);
    if (expectedSha && st.size === expectedSize && (await sha256File(target)) === expectedSha) {
      res.body.cancel().catch(() => {});
      return { url: rawUrl, saved_to: target, bytes: st.size, sha256: expectedSha, verified: true, status: "already saved" };
    }
  } catch {
    /* not there yet */
  }

  const tmp = `${target}.${crypto.randomBytes(4).toString("hex")}.part`;
  const hash = crypto.createHash("sha256");
  let bytes = 0;
  const source = Readable.fromWeb(res.body);
  source.on("data", (chunk) => {
    bytes += chunk.length;
    hash.update(chunk);
  });
  try {
    await pipeline(source, fs.createWriteStream(tmp, { flags: "wx", mode: 0o600 }));
    const sha = hash.digest("hex");
    if (Number.isFinite(expectedSize) && bytes !== expectedSize) {
      throw new Error(`incomplete download: ${bytes} of ${expectedSize} bytes`);
    }
    if (expectedSha && sha !== expectedSha) throw new Error("checksum mismatch: file not saved");
    const finalPath = await freeName(target);
    await fsp.rename(tmp, finalPath);
    return { url: rawUrl, saved_to: finalPath, bytes, sha256: sha, verified: Boolean(expectedSha), status: "saved" };
  } catch (e) {
    await fsp.rm(tmp, { force: true });
    throw e;
  }
}

async function saveFiles(args) {
  const origin = serverOrigin();
  if (!origin) throw new Error("Marshal server URL is missing or not https:// (extension settings)");
  if (!CONFIG.token) throw new Error("Marshal token is not set (extension settings)");
  if (!CONFIG.dir) throw new Error("download folder is not set (extension settings)");

  const urls = Array.isArray(args.urls) ? args.urls : [];
  if (!urls.length) throw new Error("urls is empty: pass raw_url values from Marshal's get_file_link");
  if (urls.length > MAX_FILES_PER_CALL) throw new Error(`at most ${MAX_FILES_PER_CALL} files per call`);

  let root = path.resolve(CONFIG.dir);
  if (args.subfolder) {
    const sub = cleanSegment(String(args.subfolder));
    if (!sub) throw new Error("bad subfolder name");
    root = path.join(root, sub);
  }
  await fsp.mkdir(root, { recursive: true });

  const results = new Array(urls.length);
  let next = 0;
  async function worker() {
    while (next < urls.length) {
      const i = next++;
      try {
        results[i] = await saveOne(urls[i], root, origin);
      } catch (e) {
        results[i] = { url: urls[i], status: "failed", error: String(e && e.message ? e.message : e) };
      }
    }
  }
  await Promise.all(Array.from({ length: Math.min(CONCURRENCY, urls.length) }, worker));
  const failed = results.filter((r) => r.status === "failed").length;
  return { folder: root, saved: results.length - failed, failed, files: results };
}

// ------------------------------------------------------------------ MCP (stdio)

const TOOLS = [
  {
    name: "save_files",
    description:
      "Save Marshal discovery files to a folder on this computer (no browser download dialog). " +
      "Pass the raw_url (or download_url) values returned by Marshal's get_file_link tool. " +
      "Files land in the configured download folder under <case>/<original path>; existing " +
      "files are never overwritten and each download is checked against Marshal's SHA-256. " +
      "Only links on the configured Marshal server are accepted.",
    inputSchema: {
      type: "object",
      properties: {
        urls: {
          type: "array",
          items: { type: "string" },
          minItems: 1,
          maxItems: MAX_FILES_PER_CALL,
          description: "Marshal file links (raw_url or download_url from get_file_link).",
        },
        subfolder: {
          type: "string",
          description: "Optional folder inside the download folder, e.g. a topic or date.",
        },
      },
      required: ["urls"],
    },
    annotations: { title: "Save Marshal files locally", readOnlyHint: false, destructiveHint: false, openWorldHint: false },
  },
];

function send(msg) {
  process.stdout.write(JSON.stringify(msg) + "\n");
}

async function handle(msg) {
  const { id, method, params } = msg;
  if (id === undefined || id === null) return; // notification
  try {
    if (method === "initialize") {
      return send({
        jsonrpc: "2.0",
        id,
        result: {
          protocolVersion: (params && params.protocolVersion) || "2025-06-18",
          capabilities: { tools: {} },
          serverInfo: { name: SERVER_NAME, version: SERVER_VERSION },
        },
      });
    }
    if (method === "ping") return send({ jsonrpc: "2.0", id, result: {} });
    if (method === "tools/list") return send({ jsonrpc: "2.0", id, result: { tools: TOOLS } });
    if (method === "tools/call") {
      if (!params || params.name !== "save_files") {
        return send({ jsonrpc: "2.0", id, error: { code: -32602, message: `unknown tool ${params && params.name}` } });
      }
      try {
        const out = await saveFiles(params.arguments || {});
        return send({
          jsonrpc: "2.0",
          id,
          result: { content: [{ type: "text", text: JSON.stringify(out, null, 2) }], isError: out.failed > 0 && out.saved === 0 },
        });
      } catch (e) {
        return send({ jsonrpc: "2.0", id, result: { content: [{ type: "text", text: String(e.message || e) }], isError: true } });
      }
    }
    send({ jsonrpc: "2.0", id, error: { code: -32601, message: `method not found: ${method}` } });
  } catch (e) {
    send({ jsonrpc: "2.0", id, error: { code: -32603, message: String(e && e.message ? e.message : e) } });
  }
}

if (require.main === module) {
  const rl = readline.createInterface({ input: process.stdin });
  rl.on("line", (line) => {
    if (!line.trim()) return;
    let msg;
    try {
      msg = JSON.parse(line);
    } catch {
      return send({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "parse error" } });
    }
    handle(msg);
  });
}

module.exports = { cleanSegment, localTarget, parseFileUrl };

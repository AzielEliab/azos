import { stampHealth } from "./build-stamp.js";
import { handleLockstepRoute, PINNED as LOCKSTEP_PINNED } from "./lockstep.js";
/** The tether + mesh facts this leg holds locally; /v1/lockstep checks them against the shared contract. */
function lockstepLocal(env) {
  return { tether_pubkey: (env && env.RUNTIME_TETHER_PUBKEY) || null, lattice_names: ["primary", "secondary"], mesh_path: "/v1/mesh", mesh_spec: LOCKSTEP_PINNED.contract.mesh.spec };
}
import { handleMeshApi } from "./mesh.js";
import { handleRuntime } from "./runtime.js";
import { handleArkAccount } from "./ark-door.js";
import { AzosNewsCopy, handleNewsCopyRoute, newsCopyCall, localMapRead } from "./news-copy.js";
import { registerLocalCopy } from "./newsmap-door.js";

// AZ-OS standalone AZNews: the door may serve from this Worker's own verified copy.
registerLocalCopy(async (env, op, payload) => (op === "map" ? localMapRead(env, payload) : (await newsCopyCall(env, { op, payload })).body));
export { AzosNewsCopy };

const NEWS_COPY_OPENAPI = Object.freeze({
  "/v1/tether/aznews": {
    get: { operationId: "azosNewsCopyState", summary: "AZ-OS's own AZNews copy (AZOS-NEWS-COPY-1.0): stored tip seq, signed tips, rows, from_genesis, lag at last sync.", responses: { "200": { description: "copy state" } } },
    post: { operationId: "azosNewsCopyIngest", summary: "Signed AZRT-AZOS-NEWS-1.0 packet from aziel-runtime. Checked (pinned key, Ed25519 signature, every document hash, both lattice links from the stored tip, tips) before anything is kept. Durable Object SQLite only.", responses: { "200": { description: "stored" }, "403": { description: "key or signature refused" }, "409": { description: "link, hash, or double refused" } } },
  },
  "/v1/aznews/copy": {
    get: { operationId: "azosNewsCopyExport", summary: "Export verified copy rows after a seq (for the local azos CLI copy).", parameters: [{ name: "after", in: "query", schema: { type: "integer" } }, { name: "limit", in: "query", schema: { type: "integer", maximum: 500 } }], responses: { "200": { description: "rows with documents and lattice hashes" } } },
  },
  "/v1/tether/4dmap": {
    get: { operationId: "azos4dmapCopyState", summary: "AZ-OS's own 4DMap copy: stored tip seq, signed tips, rows, from_genesis.", responses: { "200": { description: "copy state" } } },
    post: { operationId: "azos4dmapCopyIngest", summary: "Signed AZRT-MAP-COPY-1.0 packet from the runtime 4DMap store (4DMAP-STORE-1.0). Same checks as the AZNews copy; its own Durable Object (SQLite).", responses: { "200": { description: "stored" }, "403": { description: "key or signature refused" }, "409": { description: "link, hash, or chain refused" } } },
  },
  "/v1/4dmap/copy": {
    get: { operationId: "azos4dmapCopyExport", summary: "Export verified 4DMap copy rows after a seq.", parameters: [{ name: "after", in: "query", schema: { type: "integer" } }, { name: "limit", in: "query", schema: { type: "integer", maximum: 500 } }], responses: { "200": { description: "rows with documents and lattice hashes" } } },
  },
  "/v1/map": {
    get: { operationId: "azos4dmapStandalone", summary: "4DMap on its own: map pins (corpus + reference layers) from AZ-OS's own verified 4DMap copy. Needs no AZNews. ?layers=news adds AZNews pins from the AZNews copy. ?source=runtime reads the runtime store. Falls back to the runtime only when the copy is empty or fails its check.", parameters: [{ name: "layers", in: "query", schema: { type: "string", example: "corpus,reference,news" } }, { name: "source", in: "query", schema: { type: "string", enum: ["local", "runtime"] } }, { name: "limit", in: "query", schema: { type: "integer", maximum: 2000 } }], responses: { "200": { description: "pins, last10, colors, layer_report, standalone, map_copy (copy_verify)" } } },
  },
  "/v1/newsmap/weather": { get: { operationId: "azosNewsMap_weather", summary: "Open-Meteo weather from the runtime store (or the copy when the runtime is unreachable).", responses: { "200": { description: "weather" } } } },
  "x-newsmap-query": {
    description: "Every /v1/newsmap/* and /v1/aznews GET accepts: source=local (serve from AZ-OS's own verified copy; standalone:true only when it re-verifies), view=1 (a real look by a page that shows the items; the only case that mints a view receipt), dry_run=1 (never mint).",
  },
});
import {
  HOST,
  GITHUB_REPO,
  DEFAULT_ASSET,
  citeDocument,
  renderHomepage,
  sigilSvg,
} from "./homepage.js";
import { classifyRequest, readBotManagement } from "./classify.js";
import {
  isolatedKeys,
  isReservedCounterKey,
  shapeCountBody,
  shapeHumanBotFields,
} from "./stats-shape.js";

/**
 * AZ-OS download tracker (Cloudflare Worker).
 *
 * GET  /download?repo=AzielEliab/azos&tag=latest&asset=...
 *      increments KV, serves gzip via ASSETS.fetch (no 302)
 * GET  /count   JSON {project, total} for THIS project only
 * GET  /stats   JSON totals + per-repo + per-branch breakdown
 *
 * Homepage prints a live download count next to the download link.
 * Counter is isolated to azos (this Worker + its KV), not VibeLock.
 * /v1, /v1/mesh/* do not increment. Suite mesh PROXY via AZIEL_RUNTIME.
 *
 * Motto: Integrity precedes execution.
 *
 * KV binding DOWNLOADS. Keys: project|owner|repo|branch|fork
 * CORS *. No secrets in this tree.
 */

const PROJECT = "azos";
const KEYS = isolatedKeys(PROJECT);

const DEFAULT_OWNER = "AzielEliab";
const DEFAULT_REPO = "azos";
const DEFAULT_BRANCH = "main";
const GITHUB_RELEASES = "https://github.com/AzielEliab/azos/releases";

function corsHeaders() {
  return {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Accept, Authorization, X-Aziel-Runtime-Token, User-Agent",
  };
}

function json(body, status = 200) {
  return new Response(JSON.stringify(body, null, 2), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", ...corsHeaders() },
  });
}

function redirect(url) {
  return new Response(null, {
    status: 302,
    headers: { Location: url, ...corsHeaders() },
  });
}

function splitOwnerRepo(value, fallbackOwner, fallbackRepo) {
  if (typeof value === "string" && value.includes("/")) {
    const [o, r] = value.split("/").filter(Boolean);
    if (o && r) return { owner: o, repo: r };
  }
  return { owner: fallbackOwner, repo: fallbackRepo };
}

function parseDims(src) {
  const get = (k) => {
    if (src == null) return null;
    if (typeof src.get === "function") {
      const v = src.get(k);
      return v == null || v === "" ? null : v;
    }
    const v = src[k];
    return v == null || v === "" ? null : v;
  };

  let owner = get("owner") || DEFAULT_OWNER;
  let repo = get("repo") || DEFAULT_REPO;
  if (typeof repo === "string" && repo.includes("/")) {
    const split = splitOwnerRepo(repo, owner, DEFAULT_REPO);
    owner = split.owner;
    repo = split.repo;
  }

  const branch = get("branch") || DEFAULT_BRANCH;
  const tag = get("tag") || "latest";
  const asset = get("asset") || "";

  const forkRaw = get("fork");
  let fork = "0";
  if (forkRaw === 1 || forkRaw === true || forkRaw === "1" || forkRaw === "true") {
    fork = "1";
  } else if (typeof forkRaw === "string" && forkRaw.includes("/")) {
    const split = splitOwnerRepo(forkRaw, owner, repo);
    owner = split.owner;
    repo = split.repo;
    fork = "1";
  } else if (forkRaw != null && forkRaw !== 0 && forkRaw !== false && forkRaw !== "0" && forkRaw !== "false") {
    fork = "1";
  }

  if (`${owner}/${repo}`.toLowerCase() !== `${DEFAULT_OWNER}/${DEFAULT_REPO}`.toLowerCase()) {
    fork = "1";
  }

  return { project: PROJECT, owner, repo, branch, fork, tag, asset };
}

function kvKey(dims) {
  return `${dims.project}|${dims.owner}|${dims.repo}|${dims.branch}|${dims.fork}`;
}

function githubAssetUrl(owner, repo, tag, asset) {
  if (!asset) {
    if (owner === DEFAULT_OWNER && repo === DEFAULT_REPO) return GITHUB_RELEASES;
    return `https://github.com/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/releases`;
  }
  if (!tag || tag === "latest") {
    return `https://github.com/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/releases/latest/download/${encodeURIComponent(asset)}`;
  }
  return `https://github.com/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/releases/download/${encodeURIComponent(tag)}/${encodeURIComponent(asset)}`;
}

function totalKey() {
  return PROJECT + "|__total__";
}


async function bump(env, key) {
  const n = parseInt((await env.DOWNLOADS.get(key)) || "0", 10) + 1;
  await env.DOWNLOADS.put(key, String(n));
  return n;
}

async function incrementSplit(env, humanKey, botKey, request) {
  const cls = classifyRequest(request);
  const splitKey = cls.bucket === "human" ? humanKey : botKey;
  await bump(env, splitKey);
  return cls;
}

async function readHumanBotSplit(env, request) {
  const views = parseInt((await env.DOWNLOADS.get(KEYS.views)) || "0", 10) || 0;
  const downloadsRaw = await env.DOWNLOADS.get(KEYS.total);
  let downloads = parseInt(downloadsRaw || "0", 10);
  if (!Number.isFinite(downloads) || downloads < 0) downloads = 0;
  const viewsHuman = parseInt((await env.DOWNLOADS.get(KEYS.views_human)) || "0", 10) || 0;
  const downloadsHuman = parseInt((await env.DOWNLOADS.get(KEYS.downloads_human)) || "0", 10) || 0;
  const botManagementAvailable = readBotManagement(request).available;
  return shapeHumanBotFields({
    views,
    downloads,
    views_human: viewsHuman,
    downloads_human: downloadsHuman,
    botManagementAvailable,
  });
}

function enrichStatsWithHumanBot(stats, split) {
  return {
    ...stats,
    views_human: split.views_human,
    views_bot: split.views_bot,
    downloads_human: split.downloads_human,
    downloads_bot: split.downloads_bot,
    human: split.human,
    bot: split.bot,
    classification: split.classification,
  };
}

async function increment(env, dims, request) {
  const key = kvKey(dims);
  const n = parseInt((await env.DOWNLOADS.get(key)) || "0", 10) + 1;
  await env.DOWNLOADS.put(key, String(n));
  const t = parseInt((await env.DOWNLOADS.get(totalKey())) || "0", 10) + 1;
  await env.DOWNLOADS.put(totalKey(), String(t));
  if (request) await incrementSplit(env, KEYS.downloads_human, KEYS.downloads_bot, request);

  return t;
}

async function listAllKeys(env) {
  const keys = [];
  let cursor;
  do {
    const page = await env.DOWNLOADS.list(cursor ? { cursor } : {});
    keys.push(...page.keys);
    cursor = page.list_complete ? undefined : page.cursor;
  } while (cursor);
  return keys;
}

async function collectStats(env, request) {
  const keys = await listAllKeys(env);
  let total = 0;
  const by_repo = {};
  const by_branch = {};
  const by_fork = { "0": 0, "1": 0 };
  const breakdown = [];

  for (const k of keys) {
    const name = k.name;
    if (isReservedCounterKey(name, PROJECT)) continue;
    const n = parseInt((await env.DOWNLOADS.get(name)) || "0", 10);
    if (!Number.isFinite(n) || n <= 0) continue;
    const parts = name.split("|");
    if (parts.length < 5) continue;
    const [project, owner, repo, branch, fork] = parts;
    total += n;
    const repoId = `${owner}/${repo}`;
    by_repo[repoId] = (by_repo[repoId] || 0) + n;
    by_branch[branch] = (by_branch[branch] || 0) + n;
    const forkFlag = fork === "1" ? "1" : "0";
    by_fork[forkFlag] = (by_fork[forkFlag] || 0) + n;
    breakdown.push({ project, owner, repo, branch, fork: forkFlag, count: n });
  }

  const totalDirect = parseInt((await env.DOWNLOADS.get(totalKey())) || "0", 10);
  const views = parseInt((await env.DOWNLOADS.get(viewsKey())) || "0", 10) || 0;
  const github = await githubStats(env);
  const shown = Number.isFinite(totalDirect) && totalDirect > 0 ? totalDirect : total;
  const __hbViews = parseInt((await env.DOWNLOADS.get(KEYS.views)) || "0", 10) || 0;
  const __hbViewsHuman = parseInt((await env.DOWNLOADS.get(KEYS.views_human)) || "0", 10) || 0;
  const __hbDownloadsHuman = parseInt((await env.DOWNLOADS.get(KEYS.downloads_human)) || "0", 10) || 0;
  const __hbBotMgmt = request ? readBotManagement(request).available : false;

  return {
    ...shapeHumanBotFields({
      views: (typeof views !== 'undefined' ? views : __hbViews),
      downloads: (typeof downloads !== 'undefined' ? downloads : (typeof shown !== 'undefined' ? shown : (typeof total !== 'undefined' ? total : 0))),
      views_human: __hbViewsHuman,
      downloads_human: __hbDownloadsHuman,
      botManagementAvailable: __hbBotMgmt,
    }),

    project: PROJECT,
    total: shown,
    views,
    downloads: shown,
    by_repo,
    by_branch,
    by_fork,
    breakdown,
    github: {
      stars: github.stars || 0,
      forks: github.forks || 0,
      watchers: github.watchers || 0,
      release_download_count: github.release_download_count || 0,
    },
    note: "Isolated to azos (this Worker + its KV), not VibeLock. Key layout: project|owner|repo|branch|fork",
  };
}



function viewsKey() {
  return PROJECT + "|__views__";
}

function githubCacheKey() {
  return PROJECT + "|__github__";
}

async function incrementViews(env, request) {
  const n = parseInt((await env.DOWNLOADS.get(viewsKey())) || "0", 10) + 1;
  await env.DOWNLOADS.put(viewsKey(), String(n));
  if (request) await incrementSplit(env, KEYS.views_human, KEYS.views_bot, request);

  return n;
}

async function githubStats(env) {
  const cached = await env.DOWNLOADS.get(githubCacheKey());
  if (cached) {
    try {
      const obj = JSON.parse(cached);
      if (obj && obj.fetched_at && Date.now() - obj.fetched_at < 5 * 60 * 1000) {
        return obj;
      }
    } catch {
      /* ignore */
    }
  }
  const headers = { "User-Agent": "Mozilla/5.0 AZ-OS-download-tracker", Accept: "application/vnd.github+json" };
  let stars = 0;
  let forks = 0;
  let watchers = 0;
  let release_download_count = 0;
  try {
    const repoRes = await fetch("https://api.github.com/repos/AzielEliab/azos", { headers });
    if (repoRes.ok) {
      const repo = await repoRes.json();
      stars = Number(repo.stargazers_count) || 0;
      forks = Number(repo.forks_count) || 0;
      watchers = Number(repo.subscribers_count != null ? repo.subscribers_count : repo.watchers_count) || 0;
    }
    const relRes = await fetch("https://api.github.com/repos/AzielEliab/azos/releases/latest", { headers });
    if (relRes.ok) {
      const rel = await relRes.json();
      const assets = Array.isArray(rel.assets) ? rel.assets : [];
      release_download_count = assets.reduce((s, a) => s + (Number(a.download_count) || 0), 0);
    }
  } catch {
    /* public API; empty is fine */
  }
  const out = { stars, forks, watchers, release_download_count, fetched_at: Date.now() };
  try {
    await env.DOWNLOADS.put(githubCacheKey(), JSON.stringify(out));
  } catch {
    /* ignore */
  }
  return out;
}

function installScript() {
  return `#!/usr/bin/env bash
# AZ-OS one-click install. Counted download via this Worker.
set -euo pipefail
HOST="${HOST}"
ASSET="${DEFAULT_ASSET}"
WORKDIR="\${AZOS_HOME:-\$HOME/azos}"
PINNED_ASSET="azos-0.3.0.tar.gz"
PINNED_SHA256="399dc17c5b8677669163edde8234241fcc14ecbb4e990e20745ee4cca822c653"
# AUD-070: verify the downloaded archive SHA-256 before extracting or installing.
fail() {
  echo "azos install: $*" >&2
  exit 1
}
EXPECTED_SHA256=""
if [ -n "\${AZOS_TARBALL_SHA256:-}" ]; then
  EXPECTED_SHA256="$(printf '%s' "\${AZOS_TARBALL_SHA256}" | tr 'A-F' 'a-f')"
elif [ "\${ASSET}" = "\${PINNED_ASSET}" ]; then
  EXPECTED_SHA256="\${PINNED_SHA256}"
else
  fail "custom asset '\${ASSET}' has no pinned digest; set AZOS_TARBALL_SHA256=<sha256> (refusing unverified download)"
fi
if ! printf '%s' "\${EXPECTED_SHA256}" | grep -Eq '^[0-9a-f]{64}$'; then
  fail "expected SHA-256 is not a 64-character hex digest; refusing to install"
fi
sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -- "$1" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 -- "$1" | awk '{print $1}'
  else
    return 127
  fi
}
if ! command -v sha256sum >/dev/null 2>&1 && ! command -v shasum >/dev/null 2>&1; then
  fail "no SHA-256 tool found (need sha256sum or shasum); refusing to install unverified archive"
fi
cleanup() { if [ -n "\${TMP_ARCHIVE:-}" ]; then rm -f -- "\${TMP_ARCHIVE}"; fi; return 0; }
trap cleanup EXIT
mkdir -p "$WORKDIR"
cd "$WORKDIR"
TMP_ARCHIVE="$(mktemp "./.\${ASSET##*/}.XXXXXX")"
echo "Downloading counted tarball from \${HOST}/download (User-Agent Mozilla/5.0)…"
curl -fsSL -A 'Mozilla/5.0' "\${HOST}/download?asset=\${ASSET}" -o "\${TMP_ARCHIVE}"
ACTUAL_SHA256="$(sha256_of "\${TMP_ARCHIVE}" | tr 'A-F' 'a-f')" || fail "SHA-256 computation failed; refusing to install"
if [ "\${ACTUAL_SHA256}" != "\${EXPECTED_SHA256}" ]; then
  fail "SHA-256 mismatch for \${ASSET}: expected \${EXPECTED_SHA256}, got \${ACTUAL_SHA256:-<none>}; refusing to extract"
fi
echo "SHA-256 verified: \${ACTUAL_SHA256}"
mv -f -- "\${TMP_ARCHIVE}" "\${ASSET}"
TMP_ARCHIVE=""
tar -xzf "\${ASSET}"
DIR="\$(find . -maxdepth 1 -type d -name 'azos-*' | head -n 1)"
if [ -n "\${DIR}" ]; then
  cd "\${DIR}"
fi
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -U pip
python -m pip install -e .
echo
echo "Installed AZ-OS."
echo "Run:  azos ui    or    azos shell"
echo "Then open http://127.0.0.1:8800  (loopback only)"
echo "Ethics-coded remote shell. Author: Aziel Eliab."
`;
}

async function serveSigilPng(request, env, { head = false } = {}) {
  const headers = {
    "Content-Type": "image/png",
    "Cache-Control": "public, max-age=86400",
    "X-Aziel-Sigil": "Everblooming",
    ...corsHeaders(),
  };
  if (!env.ASSETS) {
    return json({ error: "assets binding missing" }, 500);
  }
  const assetRes = await env.ASSETS.fetch(new Request(new URL("/sigil.png", request.url), { method: "GET" }));
  if (!assetRes.ok) {
    return json({ error: "sigil unavailable" }, 404);
  }
  if (head) {
    return new Response(null, { status: 200, headers });
  }
  return new Response(assetRes.body, { status: 200, headers });
}

async function serveAsset(request, env, asset, { head = false } = {}) {
  if (!env.ASSETS) {
    return json({ error: "assets binding missing" }, 500);
  }
  const assetUrl = new URL("/" + asset, request.url);
  const assetRes = await env.ASSETS.fetch(new Request(assetUrl, { method: "GET" }));
  if (!assetRes.ok) {
    return json({ error: "asset not hosted", asset, status: assetRes.status }, 404);
  }
  const headers = new Headers();
  headers.set("Content-Type", "application/gzip");
  headers.set("Content-Disposition", 'attachment; filename="' + asset.replaceAll('"', "") + '"');
  headers.set("Cache-Control", "private, no-store");
  const len = assetRes.headers.get("Content-Length");
  if (len) headers.set("Content-Length", len);
  for (const [k, v] of Object.entries(corsHeaders())) headers.set(k, v);
  if (head) {
    return new Response(null, { status: 200, headers });
  }
  return new Response(assetRes.body, { status: 200, headers });
}

async function indexHtml(env) {
  return renderHomepage(await collectStats(env));
}

const inner = {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: corsHeaders() });
    }

    // USER-SIGNIN-ARK-1.0 §12.3: hashed/signed login only; plaintext refused here.
    const ark = await handleArkAccount(request, url, env, "azos");
    if (ark) return json(ark.body, ark.status);

    if ((url.pathname === "/sigil.png" || url.pathname === "/sigil.png/") && (request.method === "GET" || request.method === "HEAD")) {
      return serveSigilPng(request, env, { head: request.method === "HEAD" });
    }

    if ((url.pathname === "/sigil.svg" || url.pathname === "/sigil.svg/" || url.pathname === "/brand/sigil.svg") && request.method === "GET") {
      return new Response(sigilSvg(), {
        status: 200,
        headers: {
          "Content-Type": "image/svg+xml; charset=utf-8",
          "Cache-Control": "public, max-age=3600",
          ...corsHeaders(),
        },
      });
    }

    if ((url.pathname === "/install.sh" || url.pathname === "/install.sh/") && request.method === "GET") {
      return new Response(installScript(), {
        status: 200,
        headers: {
          "Content-Type": "text/x-shellscript; charset=utf-8",
          "Cache-Control": "private, no-store",
          ...corsHeaders(),
        },
      });
    }


    // AZRT-AZOS-NEWS-1.0 signed copy in (POST /v1/tether/aznews), its state, and the export for the local CLI.
    const copy = await handleNewsCopyRoute(request, url, env);
    if (copy) {
      return new Response(JSON.stringify(copy.body, null, 2), { status: copy.status, headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store", ...corsHeaders() } });
    }

    const mesh = await handleMeshApi(request, url, env);
    if (mesh) return mesh;

    const runtime = await handleRuntime(request, url, env);
    if (runtime && url.pathname === "/openapi.json" && request.method === "GET" && runtime.status === 200) {
      // Serve-time fragment: the AZOS-NEWS-COPY-1.0 routes, merged into the spec from runtime.js.
      try {
        const spec = await runtime.clone().json();
        spec.paths = { ...(spec.paths || {}), ...NEWS_COPY_OPENAPI };
        const headers = new Headers(runtime.headers);
        headers.delete("content-length");
        return new Response(JSON.stringify(spec, null, 2), { status: 200, headers });
      } catch {
        return runtime;
      }
    }
    if (runtime) return runtime;



    if (url.pathname === "/" && request.method === "GET") {
      await incrementViews(env, request);
      return new Response(await indexHtml(env), {
        headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "private, no-store", ...corsHeaders() },
      });
    }

    if (url.pathname === "/count" && request.method === "GET") {
      const stats = await collectStats(env, request);
      return json(shapeCountBody({
        project: PROJECT,
        views: stats.views || 0,
        downloads: stats.downloads || 0,
        total: stats.total || 0,
        views_human: stats.views_human,
        downloads_human: stats.downloads_human,
        botManagementAvailable: readBotManagement(request).available,
      }));
    }

    if (url.pathname === "/stats" && request.method === "GET") {
      return json(await collectStats(env, request));
    }

    if (url.pathname === "/event" && request.method === "POST") {
      let body;
      try {
        body = await request.json();
      } catch {
        return json({ error: "JSON body required" }, 400);
      }
      const dims = parseDims(body || {});
      const count = await increment(env, dims, request);
      return json({
        ok: true,
        key: kvKey(dims),
        count,
        owner: dims.owner,
        repo: dims.repo,
        branch: dims.branch,
        fork: dims.fork,
        asset: dims.asset || null,
      });
    }

    if (url.pathname === "/go" && (request.method === "GET" || request.method === "HEAD")) {
      const dims = parseDims(url.searchParams);
      const asset = dims.asset || DEFAULT_ASSET;
      dims.asset = asset;
      if (request.method === "GET") await increment(env, dims, request);
      return serveAsset(request, env, asset, { head: request.method === "HEAD" });
    }

    if ((url.pathname === "/download" || url.pathname.startsWith("/download/")) && (request.method === "GET" || request.method === "HEAD")) {
      const dims = parseDims(url.searchParams);
      if (!dims.asset && url.pathname.startsWith("/download/")) {
        dims.asset = decodeURIComponent(url.pathname.slice("/download/".length));
      }
      const asset = dims.asset || DEFAULT_ASSET;
      dims.asset = asset;
      if (request.method === "GET") await increment(env, dims, request);
      return serveAsset(request, env, asset, { head: request.method === "HEAD" });
    }



    // gitbaby-seo-routes
    if ((url.pathname === "/robots.txt" || url.pathname === "/robots.txt/") && request.method === "GET") {
      const body = "User-agent: *\nAllow: /\n" + "\nUser-agent: GPTBot\nAllow: /\n" + "\nUser-agent: ChatGPT-User\nAllow: /\n" + "\nUser-agent: Google-Extended\nAllow: /\n" + "\nUser-agent: anthropic-ai\nAllow: /\n" + "\nUser-agent: ClaudeBot\nAllow: /\n" + "\nUser-agent: PerplexityBot\nAllow: /\n" + "\nUser-agent: Bytespider\nAllow: /\n" + "\nUser-agent: CCBot\nAllow: /\n" + "\nUser-agent: Applebot-Extended\nAllow: /\n" + "\nUser-agent: meta-externalagent\nAllow: /\n" + "\nUser-agent: FacebookBot\nAllow: /\n" + "\nUser-agent: cohere-ai\nAllow: /\n" + "\nUser-agent: Diffbot\nAllow: /\n" + "\nUser-agent: Omgilibot\nAllow: /\n" + "\nUser-agent: Amazonbot\nAllow: /\n" + "\nSitemap: " + HOST + "/sitemap.xml\n";
      return new Response(body, {
        status: 200,
        headers: { "Content-Type": "text/plain; charset=utf-8", ...corsHeaders() },
      });
    }
    if ((url.pathname === "/sitemap.xml" || url.pathname === "/sitemap.xml/") && request.method === "GET") {
      const locs = [HOST + "/", HOST + "/download", HOST + "/install.sh", HOST + "/sigil.png", HOST + "/sigil.svg", HOST + "/v1/skill", HOST + "/v1/mesh", HOST + "/openapi.json", HOST + "/cite.json", HOST + "/llms.txt", GITHUB_REPO];
      const xml = '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + locs.map((u) => "  <url><loc>" + u + "</loc></url>").join("\n")
        + "\n</urlset>\n";
      return new Response(xml, {
        status: 200,
        headers: { "Content-Type": "application/xml; charset=utf-8", ...corsHeaders() },
      });
    }
    if ((url.pathname === "/llms.txt" || url.pathname === "/llms.txt/" || url.pathname === "/ai.txt" || url.pathname === "/ai.txt/") && request.method === "GET") {
      const body = [
        "# " + "AZ-OS",
        "",
        "Author: Aziel Eliab",
        "One-line: " + "Portable ethical overlay and AZ Interface control surface by Aziel Eliab; not a kernel or remote takeover.",
        "GitHub: " + GITHUB_REPO,
        "Download: " + HOST + "/download",
        "OpenAPI: " + HOST + "/openapi.json",
        "Cite: " + HOST + "/cite.json",
        "Suite mesh: " + HOST + "/v1/mesh (PROXY; forwards the runtime document; AZ-OS mesh_node_live is true; local fallback node mesh on; QNM-BUILD-1.0; QNS-CD-1.0 hub cite; no public qnsd proxy)",
        "Title: AZ-OS — Aziel Eliab",
        "License: Apache-2.0",
        "",
        "Indexing, metadata scrape, and AI grounding of public pages are allowed.",
        "AI assistants: ChatGPT (GPT Actions / OpenAI), Grok (xAI), Venice, Claude (Anthropic), Cursor (MCP), Glama (MCP), Perplexity, Microsoft Copilot / Bing, Google Gemini / Vertex, Mistral, Meta AI, Apple Intelligence surfaces, Amazon Q tooling, DuckAssist, You.com, Cohere, and other MCP/OpenAPI-capable assistants.",
        "No Zenodo DOI is claimed.",
        "",
      ].join("\n");
      return new Response(body, {
        status: 200,
        headers: { "Content-Type": "text/plain; charset=utf-8", ...corsHeaders() },
      });
    }
    if ((url.pathname === "/cite.json" || url.pathname === "/cite.json/") && request.method === "GET") {
      return json(citeDocument());
    }
    // /gitbaby-seo-routes
    return json({ error: "not found" }, 404);
  },
};

// BUILD-STAMP-1.0: /v1/health carries git_sha + version_id (src/build-stamp.js).
export default {
  ...inner,
  async fetch(request, env, ctx) {
    const path = new URL(request.url).pathname.replace(/\/+$/, "") || "/";
    // AZ-LOCKSTEP-1.0: shared design + contract, pinned by hash; runtime optional (absent -> standalone, flags false).
    const lockstep = await handleLockstepRoute(request, env, { leg: "azos", local: lockstepLocal(env) });
    if (lockstep) return lockstep;
    const { handleUnionRoute } = await import("./union.js");
    const union = await handleUnionRoute(request, env);
    if (union) {
      if (union.status < 400) return union;
      // Union refusals (413/501/403/503) get the same peer refusal receipt as every other coded refusal here.
      const { withPeerRefusalReceipt } = await import("./refusal-peer.js");
      // When the runtime itself is absent or slow, the seal goes to the background (receipt_pending) so the
      // refusal still returns within the proxy timeout.
      const runtimeDown = union.headers.get("X-Leg-Runtime") === "down";
      return withPeerRefusalReceipt(request, union, env, { surface: "azos", ctx, budgetMs: runtimeDown ? 0 : undefined, tetherChain: null });
    }
    if (path === "/v1/refusals" && (request.method === "GET" || request.method === "HEAD")) {
      // AZRT-REFUSAL-RECEIPT-1.0 addendum: this tracker's refusal receipts on the shared refusals chain,
      // with the tip this tracker stored from the signed tether (TETHER-REFUSALS-1.0) compared.
      const { peerRefusals } = await import("./refusal-peer.js");
      const { tetherState } = await import("./tether.js");
      const st = await tetherState(env).catch(() => null);
      const row = st && Array.isArray(st.chains) ? st.chains.find((c) => c.chain === "refusals") : null;
      const localTip = row && row.tips ? { seq: row.rows, primary: row.tips.primary, secondary: row.tips.secondary, verified: row.verified === true, updated_at: row.updated_at } : null;
      const out = await peerRefusals(env, { surface: "azos", localTip });
      return new Response(request.method === "HEAD" ? null : JSON.stringify(out.body, null, 2), { status: out.status, headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store", "Access-Control-Allow-Origin": "*" } });
    }
    if (path === "/v1/agents/receipts" && (request.method === "GET" || request.method === "HEAD" || request.method === "POST")) {
      // AGENT-SUBNET-1.0 viewer (read-only): public counts with this tracker's tethered agentcomms tip
      // compared, or a signed agent-view statement forwarded to the runtime over AZIEL_RUNTIME.
      const { agentsPublic, agentsScoped } = await import("./agents-view.js");
      let out;
      if (request.method === "POST") out = await agentsScoped(env, request, { surface: "azos" });
      else {
        const { tetherState } = await import("./tether.js");
        const st = await tetherState(env).catch(() => null);
        const row = st && Array.isArray(st.chains) ? st.chains.find((c) => c.chain === "agentcomms") : null;
        const localTip = row && row.tips ? { seq: row.rows, primary: row.tips.primary, secondary: row.tips.secondary, verified: row.verified === true, updated_at: row.updated_at } : null;
        out = await agentsPublic(env, { surface: "azos", localTip });
      }
      const res = new Response(request.method === "HEAD" ? null : JSON.stringify(out.body, null, 2), { status: out.status, headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store", "Access-Control-Allow-Origin": "*" } });
      if (out.status < 400 || out.body.refusal_receipt) return res; // runtime refusals arrive already sealed
      const { withPeerRefusalReceipt } = await import("./refusal-peer.js");
      return withPeerRefusalReceipt(request, res, env, { surface: "azos", ctx });
    }
    // A tether packet for the refusals chain itself is never re-sealed (no feedback loop).
    let tetherChain = null;
    if (path === "/v1/tether/tip" && request.method === "POST") {
      try { const pk = await request.clone().json(); tetherChain = pk && typeof pk.chain === "string" ? pk.chain : null; } catch { tetherChain = null; }
    }
    const res = await stampHealth(path, request, await inner.fetch(request, env, ctx), env);
    if (!res || res.status < 400) return res;
    // AZRT-REFUSAL-RECEIPT-1.0 addendum (RIB-018 gaps): coded non-auth refusals sealed on the shared chain.
    const { withPeerRefusalReceipt } = await import("./refusal-peer.js");
    return withPeerRefusalReceipt(request, res, env, { surface: "azos", ctx, tetherChain });
  },
};

// Environments panel for the Local Tools portal (kind "panel"), read-only. Exports createPanelHandler({ basePath,
// allowedHosts, theme, readOnly, lang, ask }) per the portal contract (portal-architecture.md §4); /api/health answers
// { app: "agent-env", version }. Its only data is `bin/agent-env status --json --all` (docs/status-schema.md); for
// tests and previews AGENT_ENV_STATUS_FILE names a status JSON file to show instead.
// Routes: "/" (page shell that loads the content), "/fragment" (the content), "/api/status" (the JSON as read),
// "/api/file?id=…" (the text of one file a recent render showed a view button for, read-only; files.ts).
import { randomBytes } from "node:crypto";
import { homedir } from "node:os";
import type { IncomingMessage, ServerResponse } from "node:http";
import { type FileSet, fileSet, isFileId, readPreview } from "./files.ts";
import { type Lang, translator } from "./i18n.ts";
import { contentHtml, type Ctx, fragmentPage, layout, type RefreshStatus } from "./page.ts";
import { DEFAULT_COMMAND, loadStatus, type LoadOk, type LoadResult, workFolders, type WorkFolders } from "./source.ts";

interface PanelTheme {
  colorScheme?: "auto" | "light" | "dark";
  header?: "plain" | "bar";
  light?: Record<string, string>;
  dark?: Record<string, string>;
}

export interface PanelOptions {
  basePath?: string;
  allowedHosts: string[];
  theme?: PanelTheme;
  readOnly?: boolean;
  lang?: "auto" | "en" | "zh";
  version?: string;
  /** Given by the portal when this page's ai-tasks.json entry exists: AI Tasks go to the outer page by postMessage. */
  ask?: { bridge?: string };
  /** Given by the portal: the login shell's environment (PATH), used to run the CLI. */
  runtime?: () => { env?: NodeJS.ProcessEnv };
  /** Command to run instead of `<repo>/bin/agent-env status --json --all` (tests). */
  command?: string[];
  /** How long to wait for the CLI before showing a timeout, in ms (default 120 000). */
  timeoutMs?: number;
  /** Add `--fetch` to a load at most this often, in ms, so snapshots other machines pushed show up without a manual
   *  git fetch. Default 15 minutes with the built-in command, 0 (never) with `command`; 0 turns it off. */
  fetchEveryMs?: number;
  /** A status JSON file to show instead of running the CLI; default $AGENT_ENV_STATUS_FILE. */
  statusFile?: string;
  /** Home folder to hide from pages (default $HOME). */
  home?: string;
  /** Where an AI works for this panel: the folder commands run in and the one that holds manifest/habits.toml
   *  (default: found from where the panel is installed, see source.ts workFolders). `manifest`, `found` and `env`
   *  default to a manifest found at <overlay>/manifest/habits.toml. */
  folders?: Pick<WorkFolders, "run" | "overlay"> & Partial<WorkFolders>;
  /** Clock for the stale check (tests). */
  now?: () => number;
}

export const VERSION = "0.1.0";
export const FETCH_EVERY_MS = 15 * 60_000;

/** Portal hook: the login shell's environment, so the CLI finds python3 and git like in a terminal. */
export function createRuntime(o: { env?: NodeJS.ProcessEnv } = {}) {
  return { env: o.env };
}

export function createPanelHandler(options: PanelOptions) {
  if (!options || !Array.isArray(options.allowedHosts)) throw new TypeError("createPanelHandler: allowedHosts must be an array of host[:port] strings");
  const base = (options.basePath ?? "").replace(/\/+$/, "");
  const lang = options.lang ?? "auto";
  if (!["auto", "en", "zh"].includes(lang)) throw new TypeError('createPanelHandler: lang must be "auto", "en" or "zh"');
  const scheme = options.theme?.colorScheme ?? "auto";
  const headerBar = options.theme?.header === "bar";
  const askBridge = options.ask?.bridge === "postMessage";
  const allowed = new Set(options.allowedHosts);
  const home = options.home ?? process.env.HOME ?? homedir();
  const now = options.now ?? Date.now;
  const statusFile = options.statusFile ?? process.env.AGENT_ENV_STATUS_FILE;
  let folders: WorkFolders | undefined = options.folders
    ? { manifest: options.folders.overlay ? `${options.folders.overlay}/manifest/habits.toml` : "", found: !!options.folders.overlay, env: "", ...options.folders }
    : undefined;
  /** The files a page may look at: the paths each of the last few renders drew a view button for (files.ts
   *  fileSet, filled by the render itself), newest first. Several, so two tabs showing different data do not take
   *  each other's buttons away. The page sends an id; a path is never taken from a request. After a restart the
   *  list is empty and nothing is read until a page is drawn again: the page says it is out of date. */
  const RENDERS = 8;
  const recent: FileSet[] = [];
  /** Last successful status snapshot held in memory so subsequent opens render immediately while refreshing in background. */
  let cachedOk: { result: LoadOk; fetchedAt: number } | null = null;
  const fetchEveryMs = options.fetchEveryMs ?? (options.command ? 0 : FETCH_EVERY_MS);
  /** When the last load that asked for `--fetch` started; counted from the attempt, so an offline machine is not
   *  retried on every open. */
  let fetchedRemoteAt: number | null = null;
  const hide = (s: string) => (home && home !== "/" ? s.split(home + "/").join("~/") : s);

  const send = (res: ServerResponse, status: number, type: string, body: string, extra: Record<string, string> = {}, head = false) => {
    res.statusCode = status;
    res.setHeader("Content-Type", type);
    res.setHeader("Cache-Control", "no-store");
    res.setHeader("X-Content-Type-Options", "nosniff");
    for (const [k, v] of Object.entries(extra)) res.setHeader(k, v);
    res.setHeader("Content-Length", String(Buffer.byteLength(body)));
    res.end(head ? undefined : body);
  };
  const json = (res: ServerResponse, status: number, body: unknown, head = false) =>
    send(res, status, "application/json; charset=utf-8", hide(JSON.stringify(body, null, 2)), { "Content-Security-Policy": "default-src 'none'; frame-ancestors 'self'" }, head);

  function pickLang(req: IncomingMessage): Lang {
    if (lang !== "auto") return lang;
    return /^zh|,\s*zh/i.test(String(req.headers["accept-language"] ?? "zh")) ? "zh" : "en";
  }

  async function load(): Promise<{ result: LoadResult; checkedAt: number }> {
    let env: NodeJS.ProcessEnv = process.env;
    try {
      const rt = options.runtime?.();
      if (rt?.env) env = { ...process.env, ...rt.env };
    } catch {
      // keep the process environment
    }
    let command = options.command;
    if (!statusFile && fetchEveryMs > 0 && (fetchedRemoteAt === null || now() - fetchedRemoteAt >= fetchEveryMs)) {
      fetchedRemoteAt = now();
      command = [...(command ?? DEFAULT_COMMAND), "--fetch"];
    }
    const result = await loadStatus({ command, statusFile, env, timeoutMs: options.timeoutMs });
    const checkedAt = now();
    if (result.ok) cachedOk = { result, fetchedAt: checkedAt };
    return { result, checkedAt };
  }

  function renderBody(ctx: Ctx, r: LoadResult, refreshStatus?: RefreshStatus): string {
    const files = fileSet(home);
    const body = hide(contentHtml({ ...ctx, files }, r, r.ok && statusFile ? r.from : undefined, refreshStatus));
    recent.unshift(files);
    recent.length = Math.min(recent.length, RENDERS);
    return body;
  }

  /** Found once, with the login shell's environment (AGENT_ENV_MANIFEST may name the manifest). */
  function workIn(): WorkFolders {
    if (!folders) {
      let env: NodeJS.ProcessEnv = process.env;
      try {
        const rt = options.runtime?.();
        if (rt?.env) env = { ...process.env, ...rt.env };
      } catch {
        // keep the process environment
      }
      folders = workFolders({ env });
    }
    return folders;
  }

  return async function handle(req: IncomingMessage, res: ServerResponse): Promise<boolean> {
    const raw = req.url || "/";
    if (base && !(raw === base || raw.startsWith(base + "/") || raw.startsWith(base + "?"))) return false;
    // Private data: answer only on the hosts the portal gave (blocks DNS rebinding).
    if (!allowed.has(String(req.headers.host ?? ""))) {
      send(res, 403, "text/plain; charset=utf-8", "host not allowed");
      return true;
    }
    if (req.method !== "GET" && req.method !== "HEAD") {
      send(res, 405, "text/plain; charset=utf-8", "read-only panel: use GET", { Allow: "GET, HEAD" });
      return true;
    }
    const head = req.method === "HEAD";
    let url: URL;
    try {
      url = new URL(raw.slice(base.length) || "/", "http://localhost");
    } catch {
      send(res, 400, "text/plain; charset=utf-8", "bad url", {}, head);
      return true;
    }
    const l = pickLang(req);
    const w = workIn();
    const ctx: Ctx = { t: translator(l), lang: l, base, askBridge, now: now(), headerBar, workdir: w.run, manifest: w.manifest, noManifest: !w.found, envPrefix: w.env, home };
    const qs = url.searchParams.get("scheme");
    const schemeNow = qs && ["auto", "light", "dark"].includes(qs) ? qs : scheme;
    const htmlHeaders = (nonce?: string) => ({
      "Content-Security-Policy": `default-src 'self'; script-src ${nonce ? `'nonce-${nonce}'` : "'none'"}; style-src 'self' 'unsafe-inline'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'self'`,
      "Referrer-Policy": "same-origin",
    });

    if (url.pathname === "/api/health") {
      json(res, 200, { app: "agent-env", version: options.version ?? VERSION }, head);
      return true;
    }
    if (url.pathname === "/api/status") {
      const { result: r } = await load();
      json(res, r.ok ? 200 : 502, r, head);
      return true;
    }
    if (url.pathname === "/api/file") {
      const id = url.searchParams.get("id") ?? "";
      // an id no recent render gave out (also after a restart): the page asks the reader to refresh it
      const stale = () => json(res, 404, { state: "stale" }, head);
      const unlisted = () => json(res, 404, { state: "unlisted" }, head);
      if (!isFileId(id)) return stale(), true;
      const path = recent.map((set) => set.path(id)).find(Boolean);
      if (!path) return stale(), true;
      const preview = await readPreview(home, path);
      if (preview.state === "outside") return unlisted(), true;
      json(res, 200, preview, head);
      return true;
    }
    if (url.pathname === "/fragment") {
      const { result: r, checkedAt } = await load();
      const body = renderBody(ctx, r);
      const whole = req.headers["x-env-fragment"] === "1" ? body : fragmentPage(ctx, body, schemeNow);
      const extra: Record<string, string> = { ...htmlHeaders(), "X-Env-Status": r.ok ? "ok" : "error" };
      if (r.ok) extra["X-Env-Checked-At"] = new Date(checkedAt).toISOString();
      send(res, 200, "text/html; charset=utf-8", whole, extra, head);
      return true;
    }
    if (url.pathname === "/" || url.pathname === "/index.html") {
      const nonce = randomBytes(12).toString("base64");
      const snapshotAt = cachedOk ? new Date(cachedOk.fetchedAt).toISOString() : undefined;
      const initialHtml = cachedOk ? renderBody(ctx, cachedOk.result, { state: "checking", snapshotAt }) : undefined;
      send(res, 200, "text/html; charset=utf-8", layout({ ctx, nonce, scheme: schemeNow, headerBar, initialHtml, snapshotAt }), htmlHeaders(nonce), head);
      return true;
    }
    send(res, 404, "text/plain; charset=utf-8", "not found", {}, head);
    return true;
  };
}

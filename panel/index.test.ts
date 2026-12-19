import assert from "node:assert/strict";
import { chmodSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { createServer, request } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, test } from "node:test";
import vm from "node:vm";
import { createPanelHandler, type PanelOptions } from "./index.ts";

const NOW = Date.parse("2026-11-09T08:00:00Z");
const FIX = (name: string) => join(import.meta.dirname, "fixtures", `${name}.json`);
/** Where the AI is told to work: a made-up folder, so no test depends on where this checkout is. */
const WORK = { overlay: "/home/example-user/agent-home", run: "/home/example-user/agent-home" };
const unesc = (x: string) => x.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");
const servers: Array<{ close: () => void }> = [];
after(() => {
  for (const s of servers) s.close();
});

async function serve(opts: Omit<PanelOptions, "allowedHosts">) {
  let handler: ReturnType<typeof createPanelHandler>;
  const server = createServer((req, res) => {
    handler(req, res).then((handled) => {
      if (!handled) {
        res.statusCode = 404;
        res.end("outside basePath");
      }
    });
  });
  servers.push(server);
  await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
  const host = `127.0.0.1:${(server.address() as AddressInfo).port}`;
  handler = createPanelHandler({ allowedHosts: [host], lang: "en", now: () => NOW, folders: WORK, ...opts });
  const get = (path: string, o: { method?: string; host?: string; headers?: Record<string, string> } = {}) =>
    new Promise<{ status: number; headers: Record<string, string | string[] | undefined>; body: string }>((resolve, reject) => {
      const port = (server.address() as AddressInfo).port;
      const req = request({ host: "127.0.0.1", port, path, method: o.method ?? "GET", headers: { Host: o.host ?? host, ...o.headers } }, (res) => {
        let body = "";
        res.setEncoding("utf8");
        res.on("data", (c) => (body += c));
        res.on("end", () => resolve({ status: res.statusCode ?? 0, headers: res.headers, body }));
      });
      req.on("error", reject);
      req.end();
    });
  const fragment = async (path = "/fragment") => (await get(path, { headers: { "x-env-fragment": "1" } })).body;
  return { get, fragment };
}

const script = (body: string) => {
  const dir = mkdtempSync(join(tmpdir(), "env-panel-"));
  const file = join(dir, "agent-env");
  writeFileSync(file, `#!/bin/sh\n${body}\n`);
  chmodSync(file, 0o755);
  return file;
};

test("host check, read-only methods, health and CSP", async () => {
  const { get } = await serve({ statusFile: FIX("normal") });
  assert.equal((await get("/", { host: "evil.example:80" })).status, 403);
  const post = await get("/", { method: "POST" });
  assert.equal(post.status, 405);
  assert.equal(post.headers.allow, "GET, HEAD");
  assert.deepEqual(JSON.parse((await get("/api/health")).body), { app: "agent-env", version: "0.1.0" });
  const page = await get("/");
  assert.equal(page.status, 200);
  assert.match(String(page.headers["content-security-policy"]), /script-src 'nonce-[^']+'/);
  assert.match(page.body, /<html lang="en" data-lt-theme="auto">/);
  assert.match(page.body, /\/_shared\/local-tools\.css/);
  assert.match(page.body, /<noscript>/, "the shell links to the content when scripts are off");
});

test("basePath: requests outside it are left to the portal", async () => {
  const { get } = await serve({ statusFile: FIX("normal"), basePath: "/panel" });
  assert.equal((await get("/elsewhere")).body, "outside basePath");
  assert.equal((await get("/panel/api/health")).status, 200);
});

const FIX5 = (name: string) => FIX(`v5-${name}`);
const NOW5 = Date.parse("2026-11-09T10:00:00Z");
/** The things to do as rendered in one tab panel: [title, actor] per article. */
const rendered = (html: string, panel: string) => {
  const start = html.indexOf(`id="panel-${panel}"`);
  const end = html.indexOf('<section class="tabpanel"', start + 1);
  const part = html.slice(start, end < 0 ? undefined : end);
  return [...part.matchAll(/<article class="todo" data-todo="([^"]+)" data-actor="(\w+)">.*?<h3 class="todo-title">(.*?)<\/h3>/gs)].map((m) => `${m[2]} | ${m[3]}`);
};

test("normal: everything in order says so in every tab; no buttons to fix anything", async () => {
  const { fragment } = await serve({ statusFile: FIX("normal") });
  const html = await fragment();
  assert.match(html, /<header class="top"><h1>Environments<\/h1><p class="headline is-ok" role="status" data-count-total="0">.*?Everything is fine<\/span><\/p><div class="top-acts"><button[^>]*data-refresh>Refresh<\/button><\/div><\/header>/s);
  assert.match(html, /<p class="rest-ok">.*?last check today \d\d:\d\d/s);
  assert.match(html, /<footer class="foot"><p class="fresh"[^>]*><span class="fresh-label">Last report:<\/span><span class="" title="Last report [^"]+">mac today(?: \d\d:\d\d)?<\/span><span class="sep" aria-hidden="true">·<\/span><span class="" [^>]*>wsl today(?: \d\d:\d\d)?<\/span><\/p>/);
  assert.match(html, /data-tab="inbox">To&nbsp;do<\/button>/, "no count on the tab when there is nothing to do");
  assert.doesNotMatch(html, /<article class="todo"|data-ask|data-ask-all|batch-notes/);
  assert.match(html, /Preview data from/);
});

test("stale: the engine's env_stale issue is a thing to do, said once: the footer leaves it out, its card is marked", async () => {
  const { fragment } = await serve({ statusFile: FIX5("stale"), now: () => NOW5 });
  const html = await fragment();
  const foot = /<footer class="foot">(.*?)<\/footer>/s.exec(html)![1];
  assert.match(foot, /<span class="" [^>]*>mac today(?: \d\d:\d\d)?<\/span>/);
  assert.doesNotMatch(foot, /vps-helper/);
  assert.deepEqual(rendered(html, "inbox"), ["other_env | 云主机 vps-helper 已 9 天没上报"]);
  assert.match(html, /<article class="machine" data-env="vps-helper">.*?<span class="is-stale">Reported [^<]*\(9 days ago\)<\/span>/s);
});

test("drift: the overview's \"only problems\" figure counts things to do, the same number as the to-do tab", async () => {
  const { fragment } = await serve({ statusFile: FIX("drift") });
  const html = await fragment();
  const inbox = Number(/data-count-inbox="(\d+)"/.exec(html)![1]);
  const only = Number(/data-filter="problems" data-problems="(\d+)">Only the (\d+) problems</.exec(html)![1]);
  assert.ok(inbox > 0);
  assert.equal(only, inbox);
  // no copy button anywhere hands out a status write that skipped the read-only check
  for (const m of html.matchAll(/data-copy="([^"]*)"/g)) assert.doesNotMatch(m[1], /status[^\n]*--(commit|push)/, m[1]);
});

test("v5: three tabs, the same five things to do in each with the same title and actor, and agreeing counts", async () => {
  const { fragment } = await serve({ statusFile: FIX5("issues"), now: () => NOW5, ask: { bridge: "postMessage" } });
  const html = await fragment();
  // tabs: shared .lt-tabs, "to do" selected first, a sentence under each
  assert.match(html, /<nav class="lt-tabs" role="tablist"[^>]*><button type="button" class="lt-tab" role="tab" id="tab-inbox" aria-controls="panel-inbox" aria-selected="true"[^>]*>To&nbsp;do&nbsp;<span class="inbox-count num">5<\/span><\/button><button[^>]*id="tab-machines"[^>]*aria-selected="false"[^>]*>Machines<\/button><button[^>]*id="tab-matrix"[^>]*>Overview<\/button><button[^>]*id="tab-relation"[^>]*>Map<\/button><button[^>]*id="tab-plugins"[^>]*>Plugins<\/button><span class="view-ink" aria-hidden="true"><\/span><\/nav>/);
  assert.doesNotMatch(html, /view-lede|class="legend"|<aside/, "no sentence under the tabs, no legend bar, no glossary column");
  assert.match(html, /id="panel-machines" aria-labelledby="tab-machines" hidden>/);
  // the inbox, grouped by actor in order
  const inbox = rendered(html, "inbox");
  assert.deepEqual(inbox, [
    "ai | Codex 在「对外发送前先问你」规则测试里没守规则",
    "user | Grok Bot 的指路规则还没投递",
    "user | 云主机上的小 helper（Hermes）缺少规则文件 AGENTS.md",
    "other_env | WSL 没有上报状态",
    "notice | Claude Code 有 2 项规则测试没测成",
  ]);
  assert.deepEqual([...html.matchAll(/<section class="group" data-group="(\w+)">/g)].map((m) => m[1]), ["ai", "user", "other_env", "notice"]);
  // same set in the other two tabs
  const sorted = (x: string[]) => [...x].sort();
  assert.deepEqual(sorted(rendered(html, "machines")), sorted(inbox));
  assert.deepEqual(sorted(rendered(html, "matrix")), sorted(inbox));
  // the group label says who handles it once; the rows under it leave the actor icon out
  const inboxPart = html.slice(html.indexOf('id="panel-inbox"'), html.indexOf('id="panel-machines"'));
  assert.match(inboxPart, /<h2 class="group-h">AI 能修<span class="num"> · 1<\/span><\/h2>/);
  assert.doesNotMatch(inboxPart, /class="who /);
  // counts: headline, inbox, each card's "to do", the overview's total and "only problems"
  assert.match(html, /data-count-total="5"/);
  assert.match(html, /data-count-inbox="5" data-count-machines="5" data-count-matrix="5"/);
  const cards = [...html.matchAll(/<article class="machine" data-env="([^"]+)">(.*?)<\/article>(?=<article class="machine"|<\/div><\/section>)/gs)].map((m) => [m[1], [...m[2].matchAll(/<article class="todo"/g)].length]);
  assert.deepEqual(cards, [["mac", 2], ["grok-bot", 1], ["vps-helper", 1], ["wsl", 1]]);
  assert.match(html, /<article class="machine" data-env="grok-bot">.*?<span>cloud-hosted, checked live from mac<\/span>/s, "Grok Bot is checked from the Mac, not on a machine of its own");
  assert.match(html, /<p class="machine-state is-bad" data-count="2">2 to do<span class="muted"> · 6 agents fine<\/span>/);
  assert.match(html, /<p class="machine-state is-bad">Never reported: what its agents are doing is unknown<\/p>/);
  assert.match(html, /data-filter="problems" data-problems="5">Only the 5 problems</);
  // "fine" holds only agents with nothing wrong
  const okNames = /<span class="ok-names">(.*?)<\/span>/.exec(html)![1];
  assert.equal(okNames, "Grok · pi · Cursor · Hermes · WorkBuddy · sideby");
  // one glossary, in a drawer opened from the footer; the CLI's own names only inside a row's folded part
  assert.equal([...html.matchAll(/<dialog class="drawer" id="gloss"/g)].length, 1);
  assert.match(html, /<button type="button" class="lt-btn-link" data-gloss[^>]*>Glossary<\/button>/);
  assert.match(html, /不一致<span class="raw">drift<\/span><\/dt><dd>和清单期望的不一样，要修<\/dd>/);
  assert.match(html, /<div class="todo-more" id="in-1" hidden>.*?<p class="raw-line"><span>Internal name, for your AI<\/span><code><span class="tok">rules<\/span> <span class="tok">·<\/span> <span class="tok">指路规则<\/span> <span class="tok">·<\/span> <span class="tok">missing<\/span><\/code><\/p><\/div>/s);
  // every row: one main button, then "more"; nothing else outside the folded part
  for (const m of inboxPart.matchAll(/<div class="todo-acts">(.*?)<\/div><div class="todo-more"/gs)) assert.equal([...m[1].matchAll(/<button /g)].length, 2, m[1]);
  assert.deepEqual([...inboxPart.matchAll(/<article class="todo"[^>]*data-actor="(\w+)">.*?<div class="todo-acts"><button [^>]*>([^<]+)</gs)].map((m) => `${m[1]} ${m[2]}`), ["ai Let AI fix it", "user Let AI fix it", "user Let AI fix it", "other_env Copy for AI", "notice Let AI read the logs"]);
  // steps with copy, the confirm step shows the dry run only
  assert.match(html, /<li class="step is-confirm" id="in-2-s1">.*?look at the dry run, then confirm.*?<code><span class="tok">bin\/agent-env<\/span> <span class="tok">deliver<\/span> <span class="tok">--target<\/span> <span class="tok">vps-helper\/hermes<\/span> <span class="tok">--dry-run<\/span><\/code>/s);
  // the confirming --yes is never shown as a command; it only travels inside a fix quoted whole for an AI, which
  // ends with "show me first"
  assert.doesNotMatch(html.replace(/data-copy="[^"]*"/g, ""), /--yes/);
  for (const m of html.matchAll(/data-copy="([^"]*--yes[^"]*)"/g)) assert.match(unesc(m[1]), /^Please handle this problem: .*The panel's fix is: .*For any step that changes or uploads something, show me first and wait for my yes\.$/s);
  // what needs you leads with the AI button too; its steps are behind "more", with no "show steps" button of their own
  assert.doesNotMatch(html, /data-confirm=|Show steps/);
  assert.match(inboxPart, /<article class="todo" data-todo="grok-bot\/bot:rules:指路规则" data-actor="user">.*?<div class="todo-acts"><button type="button" class="lt-btn lt-btn-sm" data-ask="fix-drift"[^>]*>Let AI fix it<\/button><button [^>]*aria-controls="in-1" data-toggle="in-1"/s);
});

test("v5 AI buttons: one per thing to do, labelled by actor, carrying only that issue; no batch button for a single AI fix", async () => {
  const { fragment } = await serve({ statusFile: FIX5("issues"), now: () => NOW5, ask: { bridge: "postMessage" } });
  const html = await fragment();
  const inbox = html.slice(html.indexOf('id="panel-inbox"'), html.indexOf('id="panel-machines"'));
  const buttons = [...inbox.matchAll(/<article class="todo" data-todo="[^"]+" data-actor="(\w+)">.*?data-ask="([\w-]+)" data-fact="(fact-\d+)"[^>]*>([^<]+)</gs)].map((m) => `${m[1]} ${m[2]} ${m[4]}`);
  assert.deepEqual(buttons, ["ai fix-drift Let AI fix it", "user fix-drift Let AI fix it", "user fix-drift Let AI fix it", "other_env prepare-step Let AI prepare it", "notice check-logs Let AI read the logs"]);
  const tabs3 = html.slice(0, html.indexOf('id="panel-relation"'));
  assert.equal([...tabs3.matchAll(/data-ask="/g)].length, 15, "five things to do, a button each, in the first three tabs");
  const rel = html.slice(html.indexOf('id="panel-relation"'));
  assert.ok([...rel.matchAll(/data-ask="/g)].length > 0, "the relation pane offers the same AI buttons next to problem cells");
  const fact = JSON.parse(/<textarea id="fact-3" hidden readonly>(.*?)<\/textarea>/s.exec(html)![1].replace(/&quot;/g, '"').replace(/&amp;/g, "&").replace(/&#39;/g, "'").replace(/&lt;/g, "<").replace(/&gt;/g, ">"));
  assert.deepEqual(Object.keys(fact), ["id", "env", "target", "title_zh", "steps", "ai_task", "ref", "workdir"]);
  assert.equal(fact.workdir, WORK.run, "the AI is told which folder to work in");
  assert.equal(fact.target, "mac/codex");
  assert.doesNotMatch(html, /data-ask-all|batch-facts/, "one AI fix would only repeat its row's button");
});

/** v5-issues with a second problem AI can fix by itself, written to a temp file. */
const twoAiFixes = () => {
  const j = JSON.parse(readFileSync(FIX5("issues"), "utf8"));
  const ai = j.issues.find((x: { actor: string }) => x.actor === "ai");
  j.issues.push({ ...ai, id: `${ai.id}-2`, title_zh: "第二个 AI 能修的问题" });
  const file = join(mkdtempSync(join(tmpdir(), "env-panel-")), "status.json");
  writeFileSync(file, JSON.stringify(j));
  return file;
};

test("v5 batch button: shown from two AI fixes, each carried with its own context", async () => {
  const file = twoAiFixes();
  const html = await (await serve({ statusFile: file, now: () => NOW5, ask: { bridge: "postMessage" } })).fragment();
  assert.match(html, /<button type="button" class="lt-btn lt-btn-primary" data-ask-all="fix-drift" data-batch="2"[^>]*>Let AI fix all \(2\)</);
  const batch = JSON.parse(/<script type="application\/json" id="batch-facts">(.*?)<\/script>/s.exec(html)![1]);
  assert.deepEqual(batch.map((f: { value: string }) => JSON.parse(f.value).id), ["mac/codex:eval:external-send-asks", "mac/codex:eval:external-send-asks-2"]);
  const copy = await (await serve({ statusFile: file, now: () => NOW5 })).fragment();
  const all = /<button type="button" class="lt-btn" data-copy-from="batch-notes" data-copy-lead="([^"]*)" data-ai-copy data-batch="2"[^>]*>Copy all 2 for AI</.exec(copy);
  assert.ok(all, "without the portal the batch button copies everything for an AI");
  assert.match(unesc(all[1]), /^Fix the problems listed below.*\nWork in the folder \/home\/example-user\/agent-home; run every command there\.\nThis is what the Environments panel says:$/s);
  const zh = await (await serve({ statusFile: file, lang: "zh", now: () => NOW5, ask: { bridge: "postMessage" } })).fragment();
  assert.ok(zh.includes("全部让 AI 修复（2）"));
});

test("a confirm step speaks of a dry run only when an earlier step is one", async () => {
  const html = await (await serve({ statusFile: FIX5("real"), now: () => NOW5 })).fragment();
  const article = (id: string) => new RegExp(`<article class="todo" data-todo="${id}[^"]*".*?</article>`, "s").exec(html)![0];
  const local = article("grok-bot/bot");
  assert.match(local, /<li class="step is-confirm"[^>]*>.*?<span class="confirm-note">Run it only after you confirm<\/span>/s);
  assert.doesNotMatch(local.slice(local.indexOf('<ol class="steps">')), /dry run/);
  assert.match(article("vps-helper/hermes"), /<span class="confirm-note">look at the dry run, then confirm<\/span>/);
  const zh = await (await serve({ statusFile: FIX5("real"), lang: "zh", now: () => NOW5 })).fragment();
  assert.ok(zh.includes("等你确认后再运行") && zh.includes("先看演练再确认"));
});

test("footer: labelled, with the time for a report from today and the age for an older one", async () => {
  const j = JSON.parse(readFileSync(FIX("normal"), "utf8"));
  j.environments[0].generated_at = new Date(NOW - 5 * 60_000).toISOString();
  j.environments[1].generated_at = new Date(NOW - 50 * 3_600_000).toISOString();
  const file = join(mkdtempSync(join(tmpdir(), "env-panel-")), "status.json");
  writeFileSync(file, JSON.stringify(j));
  const fresh = async (lang: "en" | "zh") => /<p class="fresh"[^>]*>(.*?)<\/p>/s.exec(await (await serve({ statusFile: file, lang })).fragment())![1];
  assert.match(await fresh("en"), /^<span class="fresh-label">Last report:<\/span><span class="" title="Last report [^"]+">mac today \d\d:\d\d<\/span>.*>wsl 2 days ago<\/span>$/s);
  assert.match(await fresh("zh"), /^<span class="fresh-label">上次上报：<\/span><span[^>]*>mac 今天 \d\d:\d\d<\/span>.*>wsl 2 天前<\/span>$/s);
});

test("a machine whose single agent is fine says so without a count", async () => {
  const html = await (await serve({ statusFile: FIX5("ok"), now: () => NOW5 })).fragment();
  const card = /<article class="machine" data-env="vps-helper">.*?<\/article>/s.exec(html)![0];
  assert.match(card, /<span>Fine<\/span><\/span><span class="ok-names">/);
  assert.match(html, /<span>All 8 are fine<\/span>/);
  const zh = await (await serve({ statusFile: FIX5("ok"), lang: "zh", now: () => NOW5 })).fragment();
  assert.ok(zh.includes('<span>正常</span></span><span class="ok-names">'));
  assert.ok(!zh.includes("1 个都正常"));
});


test("v5 without the portal's AI bridge: every AI button copies the problem for an AI, led by the preset's request", async () => {
  const { fragment } = await serve({ statusFile: FIX5("issues"), now: () => NOW5 });
  const html = await fragment();
  assert.doesNotMatch(html, /data-ask/);
  const tabs3 = html.slice(0, html.indexOf('id="panel-relation"'));
  // four of the five things to do hand the AI the problem data; the one on another machine copies a sentence instead
  const leads = [...tabs3.matchAll(/data-copy-from="fact-\d+" data-copy-lead="([^"]*)" data-ai-copy[^>]*>Copy for AI</g)].map((m) => unesc(m[1]));
  assert.equal(leads.length, 12);
  assert.ok(leads.every((l) => l.includes("Work in the folder /home/example-user/agent-home; run every command there.") && l.endsWith("This is what the Environments panel says:")));
  assert.ok(leads.some((l) => l.startsWith("Fix the problems listed below")) && leads.some((l) => l.startsWith("Find out why the check below")), "the lead is the ai-tasks.json preset's own request");
  const other = [...tabs3.matchAll(/<article class="todo" data-todo="[^"]+" data-actor="other_env">.*?<div class="todo-acts"><button type="button" class="lt-btn lt-btn-sm" data-copy="([^"]*)" data-ai-copy[^>]*>Copy for AI</gs)].map((m) => unesc(m[1]));
  assert.equal(other.length, 3);
  // steps in order, each where its own `who` says; this old report marks the WSL steps as the person's
  assert.equal(other[0], [
    "Please handle this problem: WSL 没有上报状态. Do these steps in order, one after the other:",
    "1. This step is mine: First run the check and look at the result (read-only: nothing committed or pushed). Command: bin/agent-env status",
    "2. This step is mine: Once you have looked, confirm and run bin/agent-env status --commit --push (commits and pushes the status branch) (show me first and wait for my yes)",
    "3. On this machine, in the folder /home/example-user/agent-home: 回到这台 Mac 拉取各机器的上报（或点右上角「刷新」）. Run: bin/agent-env status --json --all --fetch",
    "The quoted text was written by the panel for me: “you” (“你”) in it means me, the person, not you, the AI. At a step that is mine, stop, tell me exactly what to do, and go on when I say it is done.",
  ].join("\n"));
  // a step's own button says it copies one step, and which
  const step = /<li class="step" id="in-\d+-s1">.*?data-copy="([^"]*)" data-ai-copy[^>]*>Copy this step for AI</s.exec(html);
  assert.ok(step);
  assert.match(unesc(step[1]), /^Please do step 2 of \d of “[^”]+”; if the earlier steps are not done yet, tell me first instead of doing this one\. /);
  assert.doesNotMatch(html, />Copy<|Copy command|Copy \d+ commands|Copy fix notes/, "no button copies a bare command");
  for (const m of html.matchAll(/data-copy="([^"]*)"/g)) assert.doesNotMatch(unesc(m[1]), /^bin\/agent-env/, "a copy button never starts with the raw command");
  assert.doesNotMatch(html, /data-batch=|batch-notes/);
});

test("v5: no batch button when nothing can go to AI on its own", async () => {
  const { fragment } = await serve({ statusFile: FIX5("remote-error"), now: () => NOW5, ask: { bridge: "postMessage" } });
  const html = await fragment();
  assert.doesNotMatch(html, /data-ask-all|batch-facts/);
  assert.match(html, /data-ask="prepare-step"/, "the machine-level thing to do still gets its own button");
  assert.match(html, /<p class="machine-state is-bad">Could not be read this time<\/p>/);
  assert.match(html, /1 not checked this time<\/span><\/span><span class="ok-names">Hermes</, "an agent on a machine that could not be checked is not listed as fine");
});

test("a report without issues: one \"update the engine\" thing to do, the same in every tab; the panel's glossary", async () => {
  const { fragment } = await serve({ statusFile: FIX("drift"), ask: { bridge: "postMessage" } });
  const html = await fragment();
  // the engine on this machine is old: one item for the whole report, not one per environment
  const expected = ["user | The report comes from an old engine and lists nothing to do"];
  assert.deepEqual(rendered(html, "inbox"), expected);
  assert.deepEqual(rendered(html, "machines"), expected);
  assert.deepEqual(rendered(html, "matrix"), expected);
  assert.match(html, /data-count-total="1"/);
  assert.match(html, /data-count-inbox="1" data-count-machines="1" data-count-matrix="1"/);
  // nothing guessed from the cells in the to-do tab: no per-habit rows, no fix commands lifted out of detail text
  // (the relation tab's detail pane does show each habit's own engine-written fix; that is not a to-do)
  const inbox = html.slice(html.indexOf('id="panel-inbox"'), html.indexOf('id="panel-machines"'));
  assert.ok(inbox.length > 0);
  assert.doesNotMatch(inbox, /mcp sync --target|data-ask="fix-drift"|data-ask-all/);
  assert.match(html, /<code><span class="tok">bin\/agent-env<\/span> <span class="tok">status<\/span> <span class="tok">--json<\/span> <span class="tok">--all<\/span> <span class="tok">--fetch<\/span><\/code><button[^>]*data-copy="Please do step 2 of 2 of [^"]*\. On this machine, in the folder \/home\/example-user\/agent-home: Check that the new report has a to-do list\. Run: bin\/agent-env status --json --all --fetch\."/, "the only command is the read-only check, copied as a sentence for an AI");
  assert.doesNotMatch(html, /status --commit|--push|--env /, "nothing sends the user to another machine or writes a status branch");
  assert.match(html, /Drift<span class="raw">drift<\/span><\/dt>/, "the panel's glossary when the report has none");
  const zh = await (await serve({ statusFile: FIX("drift"), lang: "zh" })).fragment();
  assert.match(zh, /不一致<span class="raw">drift<\/span><\/dt><dd>和清单期望的不一样，要修<\/dd>/);
  assert.ok(zh.includes("状态报告是旧版引擎生成的，列不出待办"));
});

test("portal header bar: the page title is kept for screen readers only", async () => {
  const { get } = await serve({ statusFile: FIX("normal"), theme: { header: "bar" } });
  assert.match((await get("/fragment", { headers: { "x-env-fragment": "1" } })).body, /<header class="top bar"><h1>/);
});

test("empty: no environments shows the next step", async () => {
  const { fragment } = await serve({ statusFile: FIX("empty") });
  const html = await fragment();
  assert.match(html, /No environments yet/);
  assert.match(html, /bin\/agent-env status --json --all/);
});

test("CLI missing: readable error, how to fix, no blank page", async () => {
  const { fragment, get } = await serve({ command: ["/nonexistent/bin/agent-env", "status", "--json", "--all"] });
  const html = await fragment();
  assert.match(html, /data-failure="missing"/);
  assert.match(html, /Could not load the status/);
  assert.match(html, /does not exist/);
  assert.match(html, /What to do/);
  assert.match(html, /The checking tool \(bin\/agent-env\) was not found, so this page cannot check anything\. Copy the sentence below to your AI/, "what is wrong, what it means, what to tell the AI");
  assert.match(html, /data-copy="Please find out why the Environments panel cannot load its status, and fix it\. The panel says: [^"]*does not exist \(in the folder \/home\/example-user\/agent-home, run [^"]*status --json --all\)\. For any step that changes or uploads something, show me first and wait for my yes\." data-ai-copy[^>]*>Copy for AI</);
  assert.equal((await get("/api/status")).status, 502);
});

test("CLI fails: stderr head is shown, at most 8 lines", async () => {
  const bin = script(`i=1; while [ $i -le 12 ]; do echo "trace line $i" >&2; i=$((i+1)); done; exit 3`);
  const { fragment } = await serve({ command: [bin, "status", "--json", "--all"] });
  const html = await fragment();
  assert.match(html, /data-failure="exit"/);
  assert.match(html, /exited with code 3/);
  assert.match(html, /trace line 8/);
  assert.doesNotMatch(html, /trace line 9/);
});

test("CLI prints something that is not JSON", async () => {
  const bin = script(`echo "Usage: agent-env doctor"`);
  const { fragment } = await serve({ command: [bin] });
  const html = await fragment();
  assert.match(html, /data-failure="not-json"/);
  assert.match(html, /Usage: agent-env doctor/);
});

test("CLI exits non-zero but prints the status: the status is shown", async () => {
  const bin = script(`cat '${FIX("drift")}'; exit 1`);
  const { fragment } = await serve({ command: [bin] });
  assert.match(await fragment(), /1 thing to handle/);
});

test("fetchEveryMs: --fetch on the first load, then at most once per period", async () => {
  const log = join(mkdtempSync(join(tmpdir(), "env-fetch-")), "args.log");
  const bin = script(`echo "$*" >> '${log}'; cat '${FIX("drift")}'`);
  let t = NOW;
  const { fragment } = await serve({ command: [bin, "status"], fetchEveryMs: 15 * 60_000, now: () => t });
  await fragment();
  t += 60_000;
  await fragment();
  t += 15 * 60_000;
  assert.match(await fragment(), /1 thing to handle/, "the page still renders the status");
  assert.deepEqual(readFileSync(log, "utf8").trim().split("\n"), ["status --fetch", "status", "status --fetch"]);
});

test("fetchEveryMs: a given command does not fetch unless asked, and 0 never fetches", async () => {
  const log = join(mkdtempSync(join(tmpdir(), "env-fetch-")), "args.log");
  const bin = script(`echo "$*" >> '${log}'; cat '${FIX("drift")}'`);
  await (await serve({ command: [bin, "status"] })).fragment();
  await (await serve({ command: [bin, "status"], fetchEveryMs: 0 })).fragment();
  assert.deepEqual(readFileSync(log, "utf8").trim().split("\n"), ["status", "status"]);
});

test("slow CLI (25 s) still answers under the default timeout", { timeout: 60_000 }, async () => {
  const bin = script(`sleep 25; cat '${FIX("drift")}'`);
  const { fragment } = await serve({ command: [bin] });
  assert.match(await fragment(), /1 thing to handle/);
});

test("timeoutMs is configurable: a CLI slower than it shows the timeout panel", async () => {
  const bin = script(`exec sleep 5`);
  const { fragment } = await serve({ command: [bin], timeoutMs: 300 });
  const html = await fragment();
  assert.match(html, /data-failure="timeout"/);
  assert.match(html, /no answer within/);
});

test("Chinese strings", async () => {
  const { fragment } = await serve({ statusFile: FIX5("issues"), lang: "zh", now: () => NOW5, ask: { bridge: "postMessage" } });
  const html = await fragment();
  for (const s of ["环境", "vps-helper 今天", "5 件事要处理", "AI 能修<span class=\"num\"> · 1", "待办", "按机器", "总览", "让 AI 修复", "让 AI 准备", "让 AI 查日志", "先看演练再确认", "待办&nbsp;<span class=\"inbox-count num\">5</span>", "上次上报：", "复制给 AI", "术语说明", "给 AI 看的名称", "谁来处理", "有问题 5", "其余 6 个正常", "还没上报过"]) assert.ok(html.includes(s), s);
  for (const s of ["全部让 AI 修复（1）", "去确认", "件待办：", "现在要做什么", "这些词是什么意思", "看步骤和命令", "看步骤", "共 5 件待办", "复制 2 条命令", "复制命令", "命令行里的原始叫法"]) assert.ok(!html.replace(/data-copy="[^"]*"/g, "").includes(s), `gone in v6: ${s}`);
  const ok = await serve({ statusFile: FIX5("ok"), lang: "zh", now: () => NOW5 });
  assert.match(await ok.fragment(), /一切正常/);
});

test("every Chinese key exists for every string the page uses", async () => {
  const { ZH } = await import("./i18n.ts");
  const src = (await import("node:fs")).readFileSync(join(import.meta.dirname, "page.ts"), "utf8");
  const used = [...src.matchAll(/\btr?\("([^"]+)"/g)].map((m) => m[1]);
  const missing = used.filter((k) => !(k in ZH));
  assert.deepEqual(missing, []);
});

test("switching views: the tab row carries the page's own underline, and the page script gets the scroll rule", async () => {
  const { get, fragment } = await serve({ statusFile: FIX5("issues"), now: () => NOW5 });
  assert.match(await fragment(), /<\/button><span class="view-ink" aria-hidden="true"><\/span><\/nav>/, "one bar after the tabs");
  const page = (await get("/")).body;
  assert.match(page, /window\.__scrollHold=function scrollHold\(/);
});

test("the panel reuses the portal's shared components instead of restyling them", async () => {
  const { CSS } = await import("./page.ts");
  const css = CSS.replace(/\/\*[\s\S]*?\*\//g, "");
  const selectors = [...css.matchAll(/([^{}]+)\{/g)].map((m) => m[1].trim()).filter((sel) => /\.lt-/.test(sel));
  assert.deepEqual(selectors, [], "restyle these through the shared /_shared/local-tools.css instead");
  assert.doesNotMatch(CSS, /^\s*\.(btn|counts|tabs?)\b/m, "use .lt-btn / .lt-chip / .lt-tabs, not a look-alike");
});

test("relation drift lines fall back to the shared warning color", async () => {
  const { CSS } = await import("./page.ts");
  const fallbacks = [...CSS.matchAll(/var\(--kit-warn-bar,\s*([^)]+)\)/g)].map((m) => m[1].trim().toLowerCase());
  assert.deepEqual(fallbacks, ["#d48806", "#d48806"]);
});

test("v7 relation tab: sources and machine boxes, four cells per agent, paths and raw names only in the detail pane or hover text", async () => {
  const { fragment } = await serve({ statusFile: FIX("v7-relations"), lang: "zh", now: () => NOW5, ask: { bridge: "postMessage" } });
  const html = await fragment();
  assert.match(html, /id="tab-relation"[^>]*>关系图<\/button><button[^>]*id="tab-plugins"[^>]*>插件<\/button><span class="view-ink" aria-hidden="true"><\/span><\/nav>/, "the fourth tab, after the overview; the plugins tab last");
  const start = html.indexOf('id="panel-relation"');
  const panel = html.slice(start, html.indexOf("</section></div><footer", start));
  assert.ok(start > 0 && panel.length > 0);
  // the graph and the tree, without the detail panes: no paths, file names or raw state words on screen
  const graph = panel.slice(0, panel.indexOf('<div class="rel-aside"')).replace(/<[^>]+>/g, " ");
  const tree = panel.slice(panel.indexOf('<div class="rel-tree">')).replace(/<div class="rt-detail"[\s\S]*?<\/div><\/li>/g, "").replace(/<[^>]+>/g, " ");
  for (const visible of [graph, tree]) for (const raw of ["~/", "AGENTS.md", "habits.toml", "missing", "drift", "synced", "company_skills", "manifest"]) assert.ok(!visible.includes(raw), `visible: ${raw}`);
  for (const s of ["来源", "机器", "共享规则", "公司技能", "清单登记", "机器自身", "小 helper 的云主机", "Hermes（小 bot）", "还没上报过", "有问题 2", "没上报，状态不明", "不单独核对：规则附带的文档"]) assert.ok(panel.includes(s), s);
  // no shared habit nodes; one line per source and machine
  assert.doesNotMatch(panel, /data-node="k:/);
  const all = panel.slice(panel.indexOf('data-graph="all"'), panel.indexOf('data-graph="problems"'));
  assert.equal([...all.matchAll(/<path [^>]*data-on="[^"]*"/g)].length, new Set([...all.matchAll(/<path class="[^"]*" d="([^"]+)"/g)].map((m) => m[1])).size, "no line drawn twice");
  assert.equal([...all.matchAll(/<div class="rbox[^"]*"/g)].length, 4, "one box per machine, Grok Bot its own");
  assert.match(all, /<div class="rbox is-unreported"/, "the machine that never reported: a dashed grey box");
  assert.doesNotMatch(all, /data-on="[^"]*" *\/><path[^>]*e:wsl|<path [^>]*data-on="[^"]*e:wsl/, "no line into it");
  // an agent: its name pins it, its four cells pin a kind; the problem cell shows its count
  assert.match(all, /<div class="rn n-agent s-missing is-alert"[^>]*data-node="a:grok-bot\/bot"[^>]*><button type="button" class="rn-name" data-focus="a:grok-bot\/bot" data-lt-plain>Grok Bot<\/button>(<button type="button" class="rc [^"]*" data-focus="ak:grok-bot\/bot\|(rules|skills|hooks|mcp)"[^>]*>.*?<\/button>){4}<\/div>/);
  assert.match(all, /data-focus="ak:grok-bot\/bot\|rules"[^>]*>.*?<span class="num">2<\/span><\/button>/);
  // detail pane: one block per kind, the kind with a problem open, the problem first; the source once per kind, its
  // path only in hover text and "copy path"; synced items folded into one line
  const pane = /<section class="rel-pane" data-pane="a:mac\/codex" data-default-kind="mcp" hidden>([\s\S]*?)<\/section>(?=<section class="rel-pane"|<\/div>)/.exec(panel)![1];
  assert.match(pane, /<button type="button" class="lt-seg-item rp-chip" data-focus="ak:mac\/codex\|mcp" data-keep data-chip="mcp" aria-pressed="true">/);
  assert.match(pane, /<span class="rp-chip is-empty"/, "a kind with nothing registered is not a button");
  assert.match(pane, /<section class="rp-kind" data-kind="mcp"><p class="rp-src">来自 <span class="rp-src-name" tabindex="0" data-tip="~\/coding\/agent-env\/manifest\/habits\.toml">清单登记<\/span><\/p><div class="fv" data-fv><p class="fv-acts"><button type="button" class="lt-btn-link" data-copy="~\/coding\/agent-env\/manifest\/habits\.toml" data-tip="~\/coding\/agent-env\/manifest\/habits\.toml">复制路径<\/button><button type="button" class="lt-btn-link" data-view="[0-9a-f]{16}" aria-expanded="false">查看内容<\/button><span class="fv-open" data-open-path="~\/coding\/agent-env\/manifest\/habits\.toml" data-open-name="habits\.toml" hidden><\/span><\/p><div class="fv-body" hidden><p class="fv-cap">~\/coding\/agent-env\/manifest\/habits\.toml<\/p><p class="fv-state" role="status"><\/p><p class="fv-intro" hidden>这个文件夹里有：<\/p><pre class="fv-text" tabindex="0" hidden><\/pre><\/div><\/div><ul class="rp-bad"><li><p class="rp-line"><span class="rp-name">figma<\/span>/);
  assert.match(pane, /<details class="rp-rest"><summary><span class="chev" aria-hidden="true"><\/span>1 项[^<]+<\/summary>.*?kimi-cu/s);
  assert.match(pane, /<section class="rp-kind" data-kind="rules" hidden>/, "other kinds wait behind their block");
  assert.ok(!pane.replace(/<p class="fv-cap">[^<]*<\/p>/g, "").replace(/<[^>]+>/g, " ").includes("~/"), "no path in the pane's text, but the caption of an opened preview");
  assert.match(pane, /data-goto="mac\/codex" data-goto-env="mac">去「按机器」里看</);
  assert.match(html, /<section class="m-agent" data-agent="grok-bot\/bot">/);
  assert.match(html, /<li data-agent="mac\/hermes">/);
  // the narrow tree holds the same machines and agents, each opening its details
  assert.deepEqual([...panel.matchAll(/class="rt-name" aria-expanded="false" aria-controls="(rt-\d+-\d+)"/g)].length, 6);
});

// ---- review round 1 (panel findings 15, 18, 19, 20) ----

const tmpStatus = (data: unknown) => {
  const file = join(mkdtempSync(join(tmpdir(), "env-panel-")), "status.json");
  writeFileSync(file, JSON.stringify(data));
  return file;
};
const machineCard = (html: string, env: string) => new RegExp(`<article class="machine" data-env="${env}">(.*?)</article>(?=<article class="machine"|</div></section>)`, "s").exec(html)![1];

test("finding 15: a cloud-hosted report is called live only when this run checked it", async () => {
  const data = JSON.parse(readFileSync(FIX("v7-relations"), "utf8"));
  const bot = data.environments.find((e: { env: string }) => e.env === "grok-bot");
  assert.deepEqual([bot.source, bot.checked_from], ["live", "mac"]);
  const live = machineCard(await (await serve({ statusFile: tmpStatus(data), lang: "zh", now: () => NOW })).fragment(), "grok-bot");
  assert.match(live, /<span>云端托管，在 mac 上实时检查<\/span>/);
  bot.source = "branch"; // the reviewer's input: read from a status branch, checked from the Mac some time ago
  const past = machineCard(await (await serve({ statusFile: tmpStatus(data), lang: "zh", now: () => NOW })).fragment(), "grok-bot");
  assert.match(past, /<span>云端托管，mac 上次上报的结果<\/span>/);
  assert.doesNotMatch(past, /实时体检/);
  const en = machineCard(await (await serve({ statusFile: tmpStatus(data), now: () => NOW })).fragment(), "grok-bot");
  assert.match(en, /<span>cloud-hosted, from the last report of mac<\/span>/);
  assert.doesNotMatch(en, /checked live/);
});

test("finding 18: two things to do behind one cell get two different buttons", async () => {
  for (const ask of [undefined, { bridge: "postMessage" } as const]) {
    const html = await (await serve({ statusFile: FIX("v7-relations"), lang: "zh", now: () => NOW, ...(ask ? { ask } : {}) })).fragment();
    const start = html.indexOf('id="panel-relation"');
    const panel = html.slice(start, html.indexOf("</section></div><footer", start));
    const groups = [...panel.matchAll(/<li class="rp-li[^"]*">(.*?)<\/li>/gs)].map((m) => [...m[1].matchAll(/<button type="button" class="lt-btn[^"]*"[^>]*>([^<]*)<\/button>/g)].map((b) => b[1]));
    const bot = groups.filter((g) => g.length === 2);
    assert.ok(bot.length >= 1, "the Grok Bot rules cell lists both of its things to do");
    for (const g of groups) assert.equal(new Set(g).size, g.length, `no two buttons with the same label side by side: ${g.join(" | ")}`);
    for (const g of bot) assert.deepEqual(g.map((label) => label.split("：")[1]), ["指路规则", "插件 demo-public（公开）"]);
    assert.ok(groups.some((g) => g.length === 1 && !g[0].includes("：")), "a cell with one thing to do keeps the plain label");
  }
});

test("findings 19 and 20: the Grok Bot fixture todo is what the engine emits, and names one command everywhere", async () => {
  for (const name of ["v5-issues", "v5-real", "v7-relations"]) {
    const html = await (await serve({ statusFile: FIX(name), lang: "zh", now: () => NOW })).fragment();
    assert.match(html, /Grok Bot 的指路规则还没投递/, name);
    assert.doesNotMatch(html, /Grok Bot的/, name);
    assert.doesNotMatch(html, /agent-env deliver --target grok-bot\/bot/, `${name}: steps and detail both say plugin pointer`);
    assert.match(html, /bin\/agent-env plugin pointer --target grok-bot\/bot/, name);
  }
});

test("finding G: a row's buttons, one or several, sit on their own wrapping line under the label", async () => {
  const { get, fragment } = await serve({ statusFile: FIX("v7-relations"), lang: "zh", now: () => NOW });
  const html = await fragment();
  const start = html.indexOf('id="panel-relation"');
  const panel = html.slice(start, html.indexOf("</section></div><footer", start));
  const rows = [...panel.matchAll(/<li class="rp-li">(.*?)<\/li>/gs)].map((m) => m[1]);
  const buttons = (body: string) => [...body.matchAll(/<button type="button" class="lt-btn[^"]*"/g)].length;
  assert.deepEqual(rows.map(buttons).sort(), [1, 2], "the Codex MCP row has one button, the Grok Bot rules row two");
  // the row label and its buttons are siblings: label first, then one container holding every button, so a row with
  // one button and a row with two are laid out the same way
  for (const body of rows) assert.match(body, /^<button type="button" class="rp-row" data-focus="[^"]+" data-lt-plain><span class="rp-row-l">.*?<\/span>.*?<\/button><div class="rp-li-acts">(<button type="button" class="lt-btn[^"]*"[^>]*>[^<]*<\/button>)+<\/div>$/s);
  assert.doesNotMatch(panel, /is-stack/);
  assert.match(rows.find((b) => buttons(b) === 2)!, /<span class="rp-row-l">.*?Grok Bot · 规则.*?<\/span>/s, "the label is the full text, not shortened");
  // the styles that make it wrap are shipped with the page
  const page = (await get("/")).body + html;
  assert.match(page, /\.rp-li \{ display: flex; flex-wrap: wrap;/);
  assert.match(page, /\.rp-li > \.rp-row \{ flex: 1 0 100%;/);
  assert.match(page, /\.rp-li-acts \{ display: flex; flex-wrap: wrap;[^}]*flex: 1 0 100%;/);
  assert.match(page, /\.rp-li-acts > \* \{ max-width: 100%; \}/);
});

test("AI first: a host upgrade is AI's to fix; what needs you leads with the AI button, never with \"show steps\"", async () => {
  const { fragment } = await serve({ statusFile: FIX("v8-ai-fix"), lang: "zh", now: () => NOW5, ask: { bridge: "postMessage" } });
  const html = await fragment();
  const inbox = html.slice(html.indexOf('id="panel-inbox"'), html.indexOf('id="panel-machines"'));
  // [group, title, main button's preset and label, number of buttons outside the folded part]
  const rows = [...inbox.matchAll(/<article class="todo" data-todo="[^"]+" data-actor="(\w+)">.*?<h3 class="todo-title">(.*?)<\/h3>.*?<div class="todo-acts"><button type="button" class="lt-btn lt-btn-sm" data-ask="([\w-]+)"[^>]*>([^<]+)<\/button>(.*?)<\/div><div class="todo-more"/gs)].map((m) => [m[1], m[2], m[3], m[4], [...m[5].matchAll(/<button /g)].length]);
  assert.deepEqual(rows, [
    ["ai", "Claude Code 升级到了 2.1.322（清单登记的是 2.1.319）", "fix-drift", "让 AI 修复", 1],
    ["ai", "Pi 升级到了 1.5.1（清单登记的是 1.5.0）", "fix-drift", "让 AI 修复", 1],
    ["user", "Grok Bot 的指路规则还没投递", "fix-drift", "让 AI 修复", 1],
    ["user", "Grok Bot 还没有读私有插件的 token", "prepare-step", "让 AI 准备", 1],
    ["user", "小 helper 的后台服务没在运行", "prepare-step", "让 AI 准备", 1],
  ]);
  assert.deepEqual([...inbox.matchAll(/<h2 class="group-h">([^<]+)<span class="num"> · (\d+)<\/span>/g)].map((m) => `${m[1]} ${m[2]}`), ["AI 能修 2", "要你处理 3"]);
  assert.doesNotMatch(html, /看步骤|data-confirm=/);
  assert.match(html, /data-ask-all="fix-drift" data-batch="2"[^>]*>全部让 AI 修复（2）</, "the batch takes the two host upgrades, not what needs you");
  // the AI task gets the engine's steps as they are: what AI checks, where it stops, which write waits for a yes
  const fact = (id: string) => {
    const key = new RegExp(`<article class="todo" data-todo="${id}"[^>]*>.*?data-fact="(fact-\\d+)"`, "s").exec(inbox)![1];
    return JSON.parse(new RegExp(`<textarea id="${key}" hidden readonly>(.*?)</textarea>`, "s").exec(html)![1].replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&"));
  };
  const upgrade = fact("mac/claude-code:host_version:claude-code");
  assert.equal(upgrade.ai_task, "fix");
  assert.deepEqual(upgrade.steps.map((x: { who: string; confirm: boolean }) => `${x.who}${x.confirm ? " confirm" : ""}`), ["ai", "ai", "ai", "ai confirm", "ai"]);
  assert.match(upgrade.steps[0].text_zh, /联网查 Claude Code 从 2\.1\.319 到 2\.1\.322 的发布说明和官方文档/);
  assert.match(upgrade.steps[2].text_zh, /^有变化就停在这一步/);
  assert.match(upgrade.steps[3].text_zh, /host_version\.recorded 改成 2\.1\.322$/);
  const pointer = fact("grok-bot/bot:rules:指路规则");
  assert.equal(pointer.ai_task, "fix");
  assert.deepEqual(pointer.steps.map((x: { who: string; command: string | null }) => `${x.who} ${x.command ?? "-"}`), [
    "ai bin/agent-env plugin build --all",
    "ai bin/agent-env plugin pointer --target grok-bot/bot",
    "user -",
    "ai bin/agent-env plugin pointer --target grok-bot/bot --record",
    "ai bin/agent-env doctor --env grok-bot",
  ]);
  assert.match(pointer.steps[0].text_zh, /^把插件生成到最新/, "the plugin records its repository: no precondition step");
  // the steps stay one click away, in the row's folded part
  assert.match(inbox, /<div class="todo-more" id="in-\d+" hidden><ol class="steps"><li class="step" id="in-\d+-s0">/);
  // without the portal's AI bridge the same rows lead with "copy for AI"
  const plain = await (await serve({ statusFile: FIX("v8-ai-fix"), lang: "zh", now: () => NOW5 })).fragment();
  const plainInbox = plain.slice(plain.indexOf('id="panel-inbox"'), plain.indexOf('id="panel-machines"'));
  assert.equal([...plainInbox.matchAll(/<div class="todo-acts"><button type="button" class="lt-btn lt-btn-sm" data-copy-from="fact-\d+"[^>]*>复制给 AI</g)].length, 5);
});

test("publish_from: what the publishing machine has to do shows on another machine with where to go, and nothing to copy or run", async () => {
  // v9-publish-from: the demo manifest (publish_from = "mac") as its WSL machine sees it, before the laptop built anything
  for (const ask of [undefined, { bridge: "postMessage" as const }]) {
    const { fragment } = await serve({ statusFile: FIX("v9-publish-from"), lang: "zh", ...(ask ? { ask } : {}) });
    const html = await fragment();
    const part = (id: string, next: string) => html.slice(html.indexOf(`id="panel-${id}"`), html.indexOf(`id="panel-${next}"`));
    const inbox = part("inbox", "machines");
    assert.deepEqual([...inbox.matchAll(/<h2 class="group-h">([^<]+)<span class="num"> · (\d+)<\/span>/g)].map((m) => `${m[1]} ${m[2]}`), ["去另一台机器 5"]);
    // [title, what stands in the place of the main button, who the step is for]
    const rows = [...inbox.matchAll(/<article class="todo" data-todo="[^"]+" data-actor="other_env">.*?<h3 class="todo-title">(.*?)<\/h3>.*?<div class="todo-acts">(<span class="todo-at">[^<]*<\/span>)<button type="button" class="lt-btn lt-btn-sm lt-btn-icon"[^>]*data-toggle="[^"]*" aria-label="更多：具体步骤" data-tip="更多：具体步骤">.*?<span class="step-who">(.*?)<\/span><span>(.*?)<\/span>/gs)].map((m) => m.slice(1, 5));
    const step = "到 Mac 上让 AI 处理：在那台电脑的环境面板里打开这条待办，按那里的步骤做。生成和发布插件只在 Mac 上做，这台电脑不做";
    assert.deepEqual(rows, ["Grok Bot 的指路规则还没投递", "Grok Bot 要拉的规则还没生成", "Claude Code 要拉的规则还没生成", "Claude Code 要拉的规则还没生成", "Claude Code 要拉的规则还没生成"].map(
      (title) => [title, '<span class="todo-at">到 Mac 上处理</span>', "你（在 Mac 上）", step]));
    assert.doesNotMatch(html, /你（在 grok-bot 上）/, "the machine to go to is the one that publishes, not the bot the thing is about");
    // the same five in every tab, and none of them with a command, a copy button or an AI button
    for (const [id, next] of [["inbox", "machines"], ["machines", "matrix"], ["matrix", "relation"]]) {
      const tab = part(id, next);
      assert.equal(tab.match(/class="todo-at"/g)?.length, 5, id);
      assert.doesNotMatch(tab, /data-copy=|data-ai-copy|data-ask=|data-ask-all|class="cmd"/, id);
    }
    // the relation tab's detail pane: the cell's own fix is a command for the laptop; it says where to go instead
    const relation = part("relation", "plugins");
    assert.match(relation, /<span class="rp-name">指路规则<\/span>.*?<p class="rp-why">没有投递记录[^<]*<\/p><p class="rp-fix">到 Mac 上处理<\/p><\/li>/s);
    assert.doesNotMatch(relation, /data-ai-copy|data-ask=|class="cmd"/);
    // on the whole page, in a sentence to copy or as shown code: the read-only check of the repositories is the only plugin command
    assert.doesNotMatch(html, /plugin (?:build|publish|pointer)|<span class="tok">plugin<\/span> <span class="tok">(?!repos<)/);
    assert.match(html, /<span class="tok">plugin<\/span> <span class="tok">repos<\/span> <span class="tok">--refresh<\/span>/);
  }
});

test("publish_from: the publishing machine's own page keeps every button and command (v8-plugins has no publisher)", async () => {
  const { fragment } = await serve({ statusFile: FIX("v8-plugins"), lang: "zh" });
  const html = await fragment();
  assert.doesNotMatch(html, /class="todo-at"|到 [^<"]* 上处理/);
});

test("one column for every view: no view widens the page, so the title, tabs, view bar and footer never move", async () => {
  const { CSS } = await import("./page.ts");
  assert.match(CSS, /^\s*\.wrap \{ max-width: 1240px; margin: 0 auto;/m);
  assert.equal([...CSS.matchAll(/(?<!\()max-width: \d+px/g)].filter((m) => m[0] !== "max-width: 1240px").length, 0, "no second column width");
  assert.doesNotMatch(CSS.replace(/\/\*[\s\S]*?\*\//g, ""), /\.wrap:has\(|margin-inline/);
  // the graph and its pane fit the column: 672 + 32 + at least 400 = 1104 = 1152 - 2 × 24, the width the pane drops below at
  assert.match(CSS, /\.rel-body \{ display: grid; grid-template-columns: 672px minmax\(400px, 1fr\); gap: 32px;/);
  assert.match(CSS, /@media \(max-width: 1151px\) \{\s*\.rel-body \{ grid-template-columns: 672px; \}/);
});

test("copy for AI on the page: steps on the right machine, writes ask first, a several-command fix stays whole", async () => {
  const copies = (html: string) => [...html.matchAll(/data-copy="([^"]*)" data-ai-copy/g)].map((m) => unesc(m[1]));
  const zh = await (await serve({ statusFile: FIX("v8-plugins"), lang: "zh" })).fragment();
  // the row about another machine: its steps there, the last one back here, and the step that reports is in it
  const wsl = copies(zh).find((c) => c.startsWith("帮我处理这个问题：WSL 还没上报状态。按下面的顺序做"));
  assert.ok(wsl);
  const lines = wsl.split("\n");
  assert.match(lines[1], /^1\. 在 wsl 这台机器上：.*运行：bin\/agent-env status$/);
  assert.match(lines[2], /^2\. 在 wsl 这台机器上：.*bin\/agent-env status --commit --push.*（先给我看，等我同意再做）$/);
  assert.equal(lines[3], "3. 在本机的 /home/example-user/agent-home 目录里：回到本机拉取最新状态。运行：bin/agent-env status --json --all --fetch");
  assert.doesNotMatch(wsl, /wsl 这台机器上[^\n]*--fetch/, "the fetch is not sent to the other machine");
  // the relation pane: a fix that names two commands gets one button with the whole fix, never one per command
  const rel = zh.slice(zh.indexOf('id="panel-relation"'), zh.indexOf('id="panel-plugins"'));
  const pointer = copies(rel).filter((c) => c.includes("plugin pointer --target grok-bot/bot"));
  assert.ok(pointer.length > 0);
  for (const c of pointer) {
    assert.match(c, /面板给的做法是：bin\/agent-env plugin pointer --target grok-bot\/bot 输出指路规则，由你在该 app 里存进它的 memory 并确认后，运行 bin\/agent-env plugin pointer --target grok-bot\/bot --record。/);
    assert.match(c, /其中的「你」指我本人，不是你这个 AI。会改动或上传东西的步骤，先给我看，等我同意再做。$/);
  }
  // every sentence with a command that is not read-only asks to be shown first
  for (const name of ["drift", "v5-issues", "v7-relations", "v8-ai-fix", "v8-plugins"]) {
    const html = await (await serve({ statusFile: FIX(name), lang: "zh" })).fragment();
    for (const c of copies(html)) {
      const writes = /bin\/agent-env (render [^）\n]*--write|mcp (--fix|sync)|plugin (publish|build|pointer)|status [^）\n]*--(commit|push))/.test(c);
      if (writes) assert.match(c, /先给我看|等我同意/, c);
    }
  }
  const drift = copies(await (await serve({ statusFile: FIX("drift"), lang: "zh" })).fragment());
  assert.ok(drift.some((c) => /运行 bin\/agent-env render --target mac\/codex --write）。会改动或上传东西的步骤，先给我看，等我同意再做。$/.test(c)));
});

test("no personal manifest found: the engine's folder is not called yours; the page, the sentences and the facts say so", async () => {
  const none = { overlay: "", run: "/home/example-user/agent-env", manifest: "", found: false, env: "" };
  const html = await (await serve({ statusFile: FIX("v8-plugins"), lang: "zh", folders: none })).fragment();
  assert.match(html, /<span class="no-manifest" data-no-manifest>没找到你的个人清单（manifest\/habits\.toml），页面不知道哪个文件夹是你的。[^<]*<button[^>]*data-copy="帮我找到我放 agent-env 个人清单（manifest\/habits\.toml）的文件夹，告诉我它在哪。[^"]*先不要改任何东西。" data-ai-copy/);
  const note = "注意：面板没找到我的个人清单（manifest/habits.toml），/home/example-user/agent-env 只是 agent-env 工具自己的目录。";
  const withCommand = [...html.matchAll(/data-copy="([^"]*)" data-ai-copy/g)].map((m) => unesc(m[1])).filter((c) => c.includes("本机的 /home/example-user/agent-env 目录里") || c.includes("在 /home/example-user/agent-env 目录里运行"));
  assert.ok(withCommand.length > 5);
  for (const c of withCommand) assert.ok(c.includes(note), c);
  for (const m of html.matchAll(/data-copy-lead="([^"]*)"/g)) assert.ok(unesc(m[1]).includes(note));
  assert.equal(JSON.parse(unesc(/<textarea id="fact-0" hidden readonly>(.*?)<\/textarea>/s.exec(html)![1])).manifest, null);
  assert.equal(JSON.parse(unesc(/<textarea id="fact-plugins" hidden readonly>(.*?)<\/textarea>/s.exec(html)![1])).manifest, null);
  // the failure page says it too
  const failed = await (await serve({ command: ["/nonexistent/agent-env", "status"], lang: "en", folders: none })).fragment();
  assert.match(failed, /<p class="no-manifest" data-no-manifest>No personal manifest \(manifest\/habits\.toml\) was found/);
  // found: nothing of this shows
  assert.doesNotMatch(await (await serve({ statusFile: FIX("v8-plugins"), lang: "zh" })).fragment(), /no-manifest|没找到我的个人清单/);
  // the manifest named by AGENT_ENV_MANIFEST: commands on this machine carry the variable, facts name it
  const named = { overlay: "/home/example-user/mine", run: "/home/example-user/agent-env", manifest: "/home/example-user/mine/h.toml", found: true, env: "AGENT_ENV_MANIFEST=/home/example-user/mine/h.toml" };
  const withEnv = await (await serve({ statusFile: FIX("v8-plugins"), lang: "zh", folders: named })).fragment();
  assert.match(withEnv, /data-copy="帮我重新查一下各个仓库是公开还是私有（在 \/home\/example-user\/agent-env 目录里运行 AGENT_ENV_MANIFEST=\/home\/example-user\/mine\/h\.toml bin\/agent-env plugin repos --refresh）。"/);
  const fact = JSON.parse(unesc(/<textarea id="fact-0" hidden readonly>(.*?)<\/textarea>/s.exec(withEnv)![1]));
  assert.equal(fact.command_prefix, "AGENT_ENV_MANIFEST=/home/example-user/mine/h.toml");
  assert.doesNotMatch(String(fact.env), /AGENT_ENV_MANIFEST/, "the fact's own env (the environment's name) is untouched");
  assert.equal(JSON.parse(unesc(/<textarea id="fact-plugins" hidden readonly>(.*?)<\/textarea>/s.exec(withEnv)![1])).manifest, "/home/example-user/mine/h.toml");
});

// ---- stale-while-revalidate: cached snapshot, background refresh, cold-start skeleton, failure retention ----

test("stale-while-revalidate server side: cold start shows structured skeleton, warm open renders snapshot immediately and keeps it when a later refresh fails", async () => {
  const dir = mkdtempSync(join(tmpdir(), "env-swr-"));
  const file = join(dir, "status.json");
  writeFileSync(file, readFileSync(FIX5("issues"), "utf8"));
  let clock = NOW5;
  const { get } = await serve({ statusFile: file, lang: "zh", now: () => clock });

  // 1. Cold start: no cached snapshot yet -> structured skeleton, never the old lone dashed loading box
  const cold = await get("/");
  assert.equal(cold.status, 200);
  assert.match(cold.body, /id="content" data-snapshot-source="cold"/);
  assert.match(cold.body, /data-skeleton/);
  assert.match(cold.body, /class="sk-tabs"/);
  assert.equal([...cold.body.matchAll(/<section class="sk-card">/g)].length, 3);
  assert.match(cold.body, /正在检查各台机器…/);
  assert.doesNotMatch(cold.body, /class="empty loading"/);

  // 2. First successful /fragment populates server snapshot cache and returns metadata headers
  const frag1 = await get("/fragment", { headers: { "x-env-fragment": "1" } });
  assert.equal(frag1.status, 200);
  assert.equal(frag1.headers["x-env-status"], "ok");
  assert.equal(frag1.headers["x-env-checked-at"], new Date(NOW5).toISOString());

  // 3. Subsequent GET / renders full machine cards immediately with non-blocking checking hint + snapshot time
  clock = NOW5 + 60_000;
  const warm = await get("/");
  assert.equal(warm.status, 200);
  assert.match(warm.body, /id="content" data-snapshot-source="server" data-snapshot-at="2026-11-09T10:00:00\.000Z"/);
  assert.doesNotMatch(warm.body, /<div class="skeleton"[^>]*data-skeleton><div class="sk-tabs"/);
  assert.match(warm.body, /<article class="machine" data-env="mac">/);
  assert.match(warm.body, /<span class="refresh-note is-checking" role="status" aria-live="polite" data-refresh-status="checking">.*?正在后台检查最新状态….*?上次快照 今天 \d\d:\d\d<\/span><\/span><button type="button" class="lt-btn lt-btn-sm lt-btn-ghost" data-refresh disabled>刷新<\/button>/s);

  // 4. A later /fragment failure reports X-Env-Status: error and does NOT wipe the cached server snapshot
  writeFileSync(file, "not valid json");
  const failed = await get("/fragment", { headers: { "x-env-fragment": "1" } });
  assert.equal(failed.status, 200);
  assert.equal(failed.headers["x-env-status"], "error");
  assert.equal(failed.headers["x-env-checked-at"], undefined);
  assert.match(failed.body, /data-failure="not-json"/);
  const stillWarm = await get("/");
  assert.match(stillWarm.body, /data-snapshot-source="server"/);
  assert.match(stillWarm.body, /<article class="machine" data-env="mac">/);
});

/** Minimal DOM harness to execute the real inline <script> produced by layout() inside node:vm. */
function runPageScript(
  pageHtml: string,
  opts: {
    storage?: Map<string, string>;
    fetchImpl: (url: string, init?: unknown) => Promise<{ ok: boolean; status: number; headers?: { get: (k: string) => string | null }; text: () => Promise<string> }>;
  },
) {
  const VOID = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"]);
  const toKebab = (s: string) => s.replace(/[A-Z]/g, (c) => "-" + c.toLowerCase());

  class FakeEl {
    tagName: string;
    attrs = new Map<string, string>();
    children: FakeEl[] = [];
    parentElement: FakeEl | null = null;
    style: Record<string, string> = {};
    listeners = new Map<string, Array<(e: unknown) => void>>();
    private _text = "";
    content?: FakeEl;

    constructor(tag: string) {
      this.tagName = tag.toUpperCase();
      if (this.tagName === "TEMPLATE") this.content = new FakeEl("#fragment");
    }
    get id() { return this.attrs.get("id") ?? ""; }
    set id(v: string) { this.attrs.set("id", v); }
    get className() { return this.attrs.get("class") ?? ""; }
    set className(v: string) { this.attrs.set("class", v); }
    get hidden() { return this.attrs.has("hidden"); }
    set hidden(v: boolean) { if (v) this.attrs.set("hidden", ""); else this.attrs.delete("hidden"); }
    get disabled() { return this.attrs.has("disabled"); }
    set disabled(v: boolean) { if (v) this.attrs.set("disabled", ""); else this.attrs.delete("disabled"); }
    get tabIndex() { return Number(this.attrs.get("tabindex") ?? 0); }
    set tabIndex(v: number) { this.attrs.set("tabindex", String(v)); }
    get offsetWidth() { return 0; }
    get firstElementChild() { return this.children.find((c) => c.tagName !== "#TEXT") ?? null; }
    get textContent(): string {
      return this.tagName === "#TEXT" ? this._text : this.children.map((c) => c.textContent).join("");
    }
    set textContent(v: string) {
      if (this.tagName === "#TEXT") {
        this._text = String(v ?? "");
      } else {
        this.children = [];
        const s = String(v ?? "");
        if (s) {
          const t = new FakeEl("#text");
          t._text = s;
          t.parentElement = this;
          this.children.push(t);
        }
      }
    }
    get classList() {
      const list = () => (this.className || "").split(/\s+/).filter(Boolean);
      return {
        contains: (c: string) => list().includes(c),
        add: (...cs: string[]) => {
          const s = new Set(list());
          for (const c of cs) if (c) s.add(c);
          this.className = [...s].join(" ");
        },
        remove: (...cs: string[]) => {
          this.className = list().filter((x) => !cs.includes(x)).join(" ");
        },
        toggle: (c: string, force?: boolean) => {
          const on = force ?? !list().includes(c);
          if (on) this.classList.add(c); else this.classList.remove(c);
          return on;
        },
      };
    }
    get dataset(): Record<string, string | undefined> {
      const self = this;
      return new Proxy({} as Record<string, string | undefined>, {
        get: (_, prop: string) => self.attrs.get(`data-${toKebab(prop)}`),
        set: (_, prop: string, val: string) => {
          self.attrs.set(`data-${toKebab(prop)}`, String(val));
          return true;
        },
        deleteProperty: (_, prop: string) => {
          self.attrs.delete(`data-${toKebab(prop)}`);
          return true;
        },
      });
    }
    setAttribute(k: string, v: string) { this.attrs.set(k.toLowerCase(), String(v)); }
    getAttribute(k: string) { return this.attrs.get(k.toLowerCase()) ?? null; }
    removeAttribute(k: string) { this.attrs.delete(k.toLowerCase()); }
    getBoundingClientRect() { return { left: 0, right: 80, top: 0, bottom: 32, width: 80, height: 32 }; }
    addEventListener(type: string, fn: (e: unknown) => void) {
      const arr = this.listeners.get(type) ?? [];
      arr.push(fn);
      this.listeners.set(type, arr);
    }
    dispatch(type: string, event: Record<string, unknown>) {
      for (const fn of this.listeners.get(type) ?? []) fn(event);
    }
    append(...nodes: FakeEl[]) {
      for (const n of nodes) {
        n.remove();
        n.parentElement = this;
        this.children.push(n);
      }
    }
    appendChild(n: FakeEl) {
      this.append(n);
      return n;
    }
    prepend(...nodes: FakeEl[]) {
      for (const n of nodes.reverse()) {
        n.remove();
        n.parentElement = this;
        this.children.unshift(n);
      }
    }
    insertBefore(node: FakeEl, ref: FakeEl | null) {
      node.remove();
      node.parentElement = this;
      const i = ref ? this.children.indexOf(ref) : -1;
      if (i < 0) this.children.push(node);
      else this.children.splice(i, 0, node);
      return node;
    }
    after(...nodes: FakeEl[]) {
      if (!this.parentElement) return;
      const siblings = this.parentElement.children;
      const i = siblings.indexOf(this);
      if (i < 0) return;
      let pos = i + 1;
      for (const n of nodes) {
        n.remove();
        n.parentElement = this.parentElement;
        siblings.splice(pos++, 0, n);
      }
    }
    replaceWith(node: FakeEl) {
      if (!this.parentElement) return;
      const siblings = this.parentElement.children;
      const i = siblings.indexOf(this);
      if (i < 0) return;
      node.remove();
      node.parentElement = this.parentElement;
      siblings[i] = node;
      this.parentElement = null;
    }
    remove() {
      if (!this.parentElement) return;
      const siblings = this.parentElement.children;
      const i = siblings.indexOf(this);
      if (i >= 0) siblings.splice(i, 1);
      this.parentElement = null;
    }
    contains(other: FakeEl | null): boolean {
      let cur = other;
      while (cur) {
        if (cur === this) return true;
        cur = cur.parentElement;
      }
      return false;
    }
    matches(sel: string): boolean {
      return sel.split(",").some((part) => this._matchChain(part.trim()));
    }
    private _matchChain(chain: string): boolean {
      const parts = chain.split(/\s*>\s*|\s+/).filter(Boolean);
      const isDirect = /\s*>\s*/.test(chain);
      if (!this._matchSimple(parts[parts.length - 1])) return false;
      if (parts.length === 1) return true;
      let cur = this.parentElement;
      let idx = parts.length - 2;
      while (cur && idx >= 0) {
        if (cur._matchSimple(parts[idx])) {
          idx--;
          cur = cur.parentElement;
        } else if (isDirect) {
          return false;
        } else {
          cur = cur.parentElement;
        }
      }
      return idx < 0;
    }
    private _matchSimple(s: string): boolean {
      // extract :not(...) clauses first
      let rest = s;
      const nots: string[] = [];
      rest = rest.replace(/:not\(([^)]+)\)/g, (_, inner: string) => {
        nots.push(inner);
        return "";
      });
      for (const n of nots) if (this._matchSimple(n)) return false;
      const tagM = /^[a-zA-Z][\w-]*/.exec(rest);
      if (tagM) {
        if (this.tagName !== tagM[0].toUpperCase()) return false;
        rest = rest.slice(tagM[0].length);
      }
      for (const m of rest.matchAll(/\.([\w-]+)/g)) if (!this.classList.contains(m[1])) return false;
      for (const m of rest.matchAll(/\[([\w-]+)(?:="([^"]*)")?\]/g)) {
        const val = this.attrs.get(m[1].toLowerCase());
        if (val === undefined) return false;
        if (m[2] !== undefined && val !== m[2]) return false;
      }
      return true;
    }
    closest(sel: string): FakeEl | null {
      let cur: FakeEl | null = this;
      while (cur) {
        if (cur.matches(sel)) return cur;
        cur = cur.parentElement;
      }
      return null;
    }
    querySelectorAll(sel: string): FakeEl[] {
      const out: FakeEl[] = [];
      const walk = (n: FakeEl) => {
        for (const c of n.children) {
          if (c.tagName === "#TEXT") continue;
          if (c.matches(sel)) out.push(c);
          walk(c);
        }
      };
      walk(this);
      return out;
    }
    querySelector(sel: string): FakeEl | null {
      return this.querySelectorAll(sel)[0] ?? null;
    }
    set innerHTML(html: string) {
      const target = this.tagName === "TEMPLATE" ? this.content! : this;
      target.children = [];
      target._text = "";
      parseInto(html, target);
    }
  }

  function parseInto(html: string, root: FakeEl) {
    const stack: FakeEl[] = [root];
    const re = /<!--[\s\S]*?-->|<\/([a-zA-Z][\w-]*)\s*>|<([a-zA-Z][\w-]*)((?:\s+[^<>]*?)?)\s*(\/?)>|([^<]+)/g;
    let m: RegExpExecArray | null;
    while ((m = re.exec(html))) {
      const top = stack[stack.length - 1];
      if (m[1]) {
        const closeTag = m[1].toUpperCase();
        for (let i = stack.length - 1; i >= 1; i--) {
          if (stack[i].tagName === closeTag) {
            stack.length = i;
            break;
          }
        }
      } else if (m[2]) {
        const tag = m[2].toLowerCase();
        const el = new FakeEl(tag);
        const attrSrc = m[3] ?? "";
        for (const am of attrSrc.matchAll(/([\w:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g)) {
          const val = am[2] ?? am[3] ?? am[4] ?? "";
          el.setAttribute(am[1], unesc(val));
        }
        top.append(el);
        const selfClose = m[4] === "/" || VOID.has(tag);
        if (!selfClose && tag !== "script" && tag !== "style") stack.push(el);
        if (tag === "script" && !selfClose) {
          const end = html.indexOf("</script>", re.lastIndex);
          if (end >= 0) {
            el.textContent = html.slice(re.lastIndex, end);
            re.lastIndex = end + "</script>".length;
          }
        }
      } else if (m[5]) {
        const text = unesc(m[5]);
        if (text) {
          const t = new FakeEl("#text");
          t.textContent = text;
          top.append(t);
        }
      }
    }
  }

  const contentMatch = /<div id="content"([^>]*)>([\s\S]*?)<\/div><\/main>/.exec(pageHtml);
  assert.ok(contentMatch, "page contains #content");
  const content = new FakeEl("div");
  content.id = "content";
  for (const am of contentMatch[1].matchAll(/([\w:-]+)(?:="([^"]*)")?/g)) content.setAttribute(am[1], unesc(am[2] ?? ""));
  content.innerHTML = contentMatch[2];

  const body = new FakeEl("body");
  body.append(content);
  const head = new FakeEl("head");
  const docEl = new FakeEl("html");
  (docEl as unknown as { clientHeight: number }).clientHeight = 900;

  const storeMap = opts.storage ?? new Map<string, string>();
  const localStorage = {
    getItem: (k: string) => storeMap.get(k) ?? null,
    setItem: (k: string, v: string) => void storeMap.set(k, String(v)),
    removeItem: (k: string) => void storeMap.delete(k),
  };

  const doc = {
    body,
    head,
    documentElement: docEl,
    currentScript: { nonce: "test-nonce" },
    createElement: (t: string) => new FakeEl(t),
    getElementById: (id: string) => {
      if (id === "content") return content;
      return content.querySelectorAll("*").find((x) => x.id === id) ?? body.querySelectorAll("*").find((x) => x.id === id) ?? null;
    },
    addEventListener: () => {},
  };
  // allow wildcard querySelectorAll("*") for getElementById lookup
  const origMatch = FakeEl.prototype.matches;
  FakeEl.prototype.matches = function (sel: string) {
    if (sel.trim() === "*") return true;
    return origMatch.call(this, sel);
  };

  const win: Record<string, unknown> = {
    document: doc,
    localStorage,
    fetch: opts.fetchImpl,
    location: { origin: "http://127.0.0.1" },
    scrollX: 0,
    scrollY: 0,
    innerWidth: 1280,
    innerHeight: 900,
    devicePixelRatio: 1,
    scrollTo: (x: number, y: number) => { win.scrollX = x; win.scrollY = y; },
    addEventListener: () => {},
    getComputedStyle: () => ({ paddingLeft: "12", position: "sticky" }),
    parent: { postMessage: () => {} },
    HTMLDialogElement: class {},
    CSS: { escape: (s: string) => s },
    navigator: {},
    setTimeout,
    clearTimeout,
    Date,
    Intl,
    JSON,
    URL,
    Error,
    Promise,
    WeakMap,
    Map,
    Set,
    Array,
    Object,
    String,
    Number,
    Boolean,
    Math,
    encodeURIComponent,
  };
  win.window = win;
  win.globalThis = win;

  const scriptMatch = /<script nonce="[^"]+">([\s\S]*?)<\/script>/.exec(pageHtml);
  assert.ok(scriptMatch, "page contains inline script");
  vm.runInNewContext(scriptMatch[1], vm.createContext(win));
  return { content, storage: storeMap, win };
}

test("stale-while-revalidate client flow: cold start shows skeleton then renders live content and caches snapshot", async () => {
  const { get, fragment } = await serve({ statusFile: FIX5("issues"), lang: "zh", now: () => NOW5 });
  const coldPage = (await get("/")).body;
  const freshHtml = await fragment();
  let resolveFetch!: (v: { ok: boolean; status: number; headers: { get: (k: string) => string | null }; text: () => Promise<string> }) => void;
  const fetchPromise = new Promise<{ ok: boolean; status: number; headers: { get: (k: string) => string | null }; text: () => Promise<string> }>((r) => (resolveFetch = r));
  const storage = new Map<string, string>();

  const { content } = runPageScript(coldPage, { storage, fetchImpl: () => fetchPromise });
  // Before fetch resolves: structured skeleton is shown (no lone dashed loading box)
  assert.ok(content.querySelector("[data-skeleton]"), "cold start keeps structured skeleton while fetching");
  assert.equal(content.querySelector(".empty.loading"), null);
  assert.equal(content.querySelector("[data-refresh]")?.disabled, true);

  // Resolve background fetch with fresh fragment
  const checkedAt = new Date(NOW5).toISOString();
  resolveFetch({
    ok: true,
    status: 200,
    headers: { get: (k) => (k.toLowerCase() === "x-env-status" ? "ok" : k.toLowerCase() === "x-env-checked-at" ? checkedAt : null) },
    text: async () => freshHtml,
  });
  await new Promise((r) => setTimeout(r, 20));

  assert.equal(content.querySelector("[data-skeleton]"), null, "skeleton replaced by live content");
  assert.ok(content.querySelector(".views"), "tabs and machine cards rendered");
  assert.equal(content.dataset.snapshotSource, "live");
  assert.equal(content.dataset.snapshotAt, checkedAt);
  const savedKey = [...storage.keys()].find((k) => k.startsWith("agent-env.panel.snapshot.v1:"));
  assert.ok(savedKey, "snapshot saved to localStorage");
  const saved = JSON.parse(storage.get(savedKey!)!);
  assert.equal(saved.v, 1);
  assert.equal(saved.savedAt, checkedAt);
  assert.ok(saved.html.includes("5 件事要处理"));
});

test("stale-while-revalidate client flow: localStorage snapshot renders immediately with non-blocking checking hint, then updates in place", async () => {
  const { get } = await serve({ statusFile: FIX5("issues"), lang: "zh", now: () => NOW5 });
  const coldPage = (await get("/")).body;
  const oldHtml = await (await serve({ statusFile: FIX5("issues"), lang: "zh", now: () => NOW5 })).fragment();
  const newHtml = await (await serve({ statusFile: FIX5("ok"), lang: "zh", now: () => NOW5 + 120_000 })).fragment();

  const snapshotKey = "agent-env.panel.snapshot.v1::zh:plain";
  const oldAt = new Date(NOW5).toISOString();
  const storage = new Map<string, string>([[snapshotKey, JSON.stringify({ v: 1, html: oldHtml, savedAt: oldAt })]]);

  let resolveFetch!: (v: { ok: boolean; status: number; headers: { get: (k: string) => string | null }; text: () => Promise<string> }) => void;
  const fetchPromise = new Promise<{ ok: boolean; status: number; headers: { get: (k: string) => string | null }; text: () => Promise<string> }>((r) => (resolveFetch = r));

  const { content } = runPageScript(coldPage, { storage, fetchImpl: () => fetchPromise });
  // Immediately upon boot (synchronously before fetch settles): cached snapshot is visible!
  assert.equal(content.querySelector("[data-skeleton]"), null, "no skeleton when localStorage snapshot exists");
  assert.equal(content.dataset.snapshotSource, "storage");
  assert.ok(content.querySelector('article[data-env="mac"]'), "cached machine cards rendered immediately");
  const statusEl = content.querySelector('[data-refresh-status="checking"]');
  assert.ok(statusEl, "non-blocking background checking hint next to Refresh");
  assert.match(statusEl.textContent, /正在后台检查最新状态…/);
  assert.match(statusEl.textContent, /上次快照/);
  assert.equal(content.querySelector("[data-refresh]")?.disabled, true);

  // Background refresh settles with updated data -> smooth in-place update
  const newAt = new Date(NOW5 + 120_000).toISOString();
  resolveFetch({
    ok: true,
    status: 200,
    headers: { get: (k) => (k.toLowerCase() === "x-env-status" ? "ok" : k.toLowerCase() === "x-env-checked-at" ? newAt : null) },
    text: async () => newHtml,
  });
  await new Promise((r) => setTimeout(r, 20));

  assert.equal(content.dataset.snapshotSource, "live");
  assert.equal(content.dataset.snapshotAt, newAt);
  assert.equal(content.querySelector("[data-refresh-status]"), null, "checking hint clears once fresh data arrives");
  assert.match(content.querySelector(".headline")?.textContent ?? "", /一切正常/);
  assert.equal(JSON.parse(storage.get(snapshotKey)!).savedAt, newAt, "localStorage updated with newest snapshot");
});

test("stale-while-revalidate client flow: refresh failure (CLI error fragment or network error) keeps snapshot visible and shows reason", async () => {
  const { get } = await serve({ statusFile: FIX5("issues"), lang: "zh", now: () => NOW5 });
  const coldPage = (await get("/")).body;
  const cachedHtml = await (await serve({ statusFile: FIX5("issues"), lang: "zh", now: () => NOW5 })).fragment();
  const failHtml = await (await serve({ command: ["/nonexistent/bin/agent-env", "status"], lang: "zh", now: () => NOW5 })).fragment();

  const snapshotKey = "agent-env.panel.snapshot.v1::zh:plain";
  const savedAt = new Date(NOW5).toISOString();

  // Case 1: /fragment returns HTTP 200 with X-Env-Status: error (e.g. CLI timeout or non-zero exit)
  const storage1 = new Map<string, string>([[snapshotKey, JSON.stringify({ v: 1, html: cachedHtml, savedAt })]]);
  const run1 = runPageScript(coldPage, {
    storage: storage1,
    fetchImpl: async () => ({
      ok: true,
      status: 200,
      headers: { get: (k) => (k.toLowerCase() === "x-env-status" ? "error" : null) },
      text: async () => failHtml,
    }),
  });
  await new Promise((r) => setTimeout(r, 20));
  assert.ok(run1.content.querySelector('article[data-env="mac"]'), "cached machine cards stay intact on CLI failure");
  const errBanner1 = run1.content.querySelector("[data-refresh-error]");
  assert.ok(errBanner1, "refresh error banner shown above snapshot");
  assert.match(errBanner1.textContent, /本次刷新失败，当前显示上次快照/);
  assert.match(errBanner1.textContent, /does not exist/);
  assert.equal(run1.content.querySelector('[data-refresh-status="error"]')?.textContent.includes("刷新失败"), true);
  assert.equal(run1.content.querySelector("[data-refresh]")?.disabled, false, "Refresh button re-enabled for retry");
  assert.equal(JSON.parse(storage1.get(snapshotKey)!).savedAt, savedAt, "cached snapshot in localStorage is preserved");

  // Dismiss button hides the failure banner while keeping the snapshot
  const dismissBtn = errBanner1.querySelector("[data-dismiss-error]");
  assert.ok(dismissBtn);
  run1.content.dispatch("click", { target: dismissBtn });
  assert.equal(run1.content.querySelector("[data-refresh-error]"), null);
  assert.ok(run1.content.querySelector('article[data-env="mac"]'));

  // Case 2: Network / HTTP 502 error rejects fetch -> keeps snapshot and shows error message
  const storage2 = new Map<string, string>([[snapshotKey, JSON.stringify({ v: 1, html: cachedHtml, savedAt })]]);
  const run2 = runPageScript(coldPage, {
    storage: storage2,
    fetchImpl: async () => {
      throw new Error("network offline");
    },
  });
  await new Promise((r) => setTimeout(r, 20));
  assert.ok(run2.content.querySelector('article[data-env="mac"]'), "cached machine cards stay intact on network failure");
  const errBanner2 = run2.content.querySelector("[data-refresh-error]");
  assert.ok(errBanner2);
  assert.match(errBanner2.textContent, /本次刷新失败，当前显示上次快照/);
  assert.match(errBanner2.textContent, /network offline/);
  assert.equal(run2.content.querySelector("[data-refresh]")?.disabled, false);

  // Case 3: Server-rendered snapshot (empty localStorage) renders immediately and refreshes in place to live
  const dir = mkdtempSync(join(tmpdir(), "env-swr-srv-"));
  const file = join(dir, "status.json");
  writeFileSync(file, readFileSync(FIX5("issues"), "utf8"));
  const srv = await serve({ statusFile: file, lang: "zh", now: () => NOW5 });
  await srv.fragment(); // warm server cache
  const warmPage = (await srv.get("/")).body;
  writeFileSync(file, readFileSync(FIX5("ok"), "utf8"));
  const updatedHtml = await srv.fragment();
  const updatedAt = new Date(NOW5 + 60_000).toISOString();
  let resolveWarm!: (v: { ok: boolean; status: number; headers: { get: (k: string) => string | null }; text: () => Promise<string> }) => void;
  const warmFetch = new Promise<{ ok: boolean; status: number; headers: { get: (k: string) => string | null }; text: () => Promise<string> }>((r) => (resolveWarm = r));
  const emptyStorage = new Map<string, string>();
  const run3 = runPageScript(warmPage, { storage: emptyStorage, fetchImpl: () => warmFetch });
  // Immediately visible from server snapshot even when localStorage is empty
  assert.equal(run3.content.dataset.snapshotSource, "server");
  assert.ok(run3.content.querySelector('article[data-env="mac"]'));
  assert.ok(run3.content.querySelector('[data-refresh-status="checking"]'));
  resolveWarm({
    ok: true,
    status: 200,
    headers: { get: (k) => (k.toLowerCase() === "x-env-status" ? "ok" : k.toLowerCase() === "x-env-checked-at" ? updatedAt : null) },
    text: async () => updatedHtml,
  });
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(run3.content.dataset.snapshotSource, "live");
  assert.match(run3.content.querySelector(".headline")?.textContent ?? "", /一切正常/);
  assert.equal(run3.content.querySelector("[data-refresh-status]"), null);
});

test("stale-while-revalidate styles obey shared token and motion constraints", async () => {
  const { CSS } = await import("./page.ts");
  const start = CSS.indexOf("/* stale-while-revalidate:");
  assert.ok(start > 0);
  const block = CSS.slice(start, CSS.indexOf("/* narrow:", start));
  assert.doesNotMatch(block, /#[0-9a-f]{3,8}\b|rgb\(|rgba\(|hsl\(|hsla\(/i, "no hardcoded colors in new styles");
  assert.doesNotMatch(block, /transition:\s*all\b/i, "no transition: all");
  assert.doesNotMatch(block, /\.lt-[\w-]+\s*\{/, "never restyle .lt-*");
  assert.doesNotMatch(block, /\.[\w-]+-(?:status|badge|pill|tag|chip)\b/, "avoid class names ending in status/badge/pill/tag/chip that trip portal own-button checks");
});

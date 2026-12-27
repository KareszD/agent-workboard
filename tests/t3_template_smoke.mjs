// Runtime-contract smoke for the optional T3 workflow template.
// No T3 install, provider, credentials, subprocess or live board is used.
// Run with Node 22+: node tests/t3_template_smoke.mjs
import assert from "node:assert/strict";
import { existsSync, mkdtempSync, mkdirSync, readFileSync, rmdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const here = fileURLToPath(new URL("../docs/integrations/t3/agent-workboard.ts", import.meta.url));
const template = readFileSync(here, "utf8");
const scratch = mkdtempSync(join(tmpdir(), "awb-t3-template-"));
const calls = [];
let stopped;
let reply = { outcome: "done", value: { summary: "Synthetic evidence", evidence: ["Check passed"], review_kind: "review", commit_sha: "abc1234" } };

globalThis.Schema = {
  Number: "number", String: "string",
  Struct: (fields) => fields, Array: (item) => [item], optional: (item) => ({ optional: item }),
  Literals: (items) => ({ literals: items }),
};
globalThis.Effect = { fn: (fn) => fn };
globalThis.T3 = {
  workflow: (name, options, body) => ({ name, options, body }),
  title: function* () {},
  tags: function* () {},
  stop: function* (reason) { stopped = reason; },
  agent: {
    try: function* (name, args) {
      calls.push({ name, args });
      return reply;
    },
  },
};

function handoff(card) {
  return { schema: 1, task_id: "T-1", brief_b64: Buffer.from(JSON.stringify(card)).toString("base64url") };
}
const card = { id: "T-1", title: "Test", description: "Synthetic exact brief", status: "in_progress", touches: ["src/test.py"],
  depends_on: ["T-2"], model_hint: "D1", lease_id: "SHOULD-NOT-PASS-LEASE", token: "SHOULD-NOT-PASS-TOKEN",
  notes: [{ actor: "A", body: "Synthetic comment", body_truncated: true }], notes_omitted: 7 };

async function load(src) {
  return (await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"))).default;
}
function execute(workflow, payload) {
  stopped = undefined;
  calls.length = 0;
  let step = workflow.body(payload).next();
  assert.equal(step.done, true, "Mock workflow must not emit external effects");
  return step.value;
}

try {
  const unset = await load(template);
  assert.equal(unset.name, "agent-workboard");
  assert.equal(unset.options.concurrency, 1);
  assert.deepEqual(unset.options.resumeAfter, []);
  assert.equal(execute(unset, handoff(card)), undefined);
  assert.match(stopped, /Configure the local Git checkout/);
  assert.equal(calls.length, 0, "Default template must never launch a provider");

  mkdirSync(join(scratch, ".git"));
  // Only test-local trusted config is substituted. No provider or shell runs.
  const configured = await load(template
    .replace('"EDIT_ABSOLUTE_GIT_CHECKOUT"', JSON.stringify(scratch))
    .replace('"EDIT_LOCAL_BASE_REF"', '"dev"')
    .replace('models: {', 'models: { D1: { instanceId: "local-route", model: "synthetic-model" },'));
  const result = execute(configured, handoff(card));
  assert.deepEqual(result, reply.value);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].name, "implement");
  const args = calls[0].args;
  assert.equal(args.project, scratch);
  assert.deepEqual(args.workspace, { type: "worktree", baseRef: "dev" });
  assert.equal(args.runtimeMode, "approval-required");
  assert.equal(args.timeout, "30 minutes");
  assert.deepEqual(args.model, { instanceId: "local-route", model: "synthetic-model" });
  assert.match(args.brief, /Synthetic exact brief/);
  assert.match(args.brief, /"notes_omitted":7/);
  assert.doesNotMatch(args.brief, /SHOULD-NOT-PASS/);
  assert.match(args.brief, /no push|do not push|pushing/i);

  execute(configured, handoff({ ...card, model_hint: "arbitrary-mapped-provider" }));
  assert.equal(calls.length, 1);
  assert.equal(Object.hasOwn(calls[0].args, "model"), false);

  for (const bad of ["/absolute", "C:/drive", "../escape", "src/../other", "src\\other", "src//empty",
                     "NUL/file", "src/trailing.", "src/ wild", "src/*.py", "src/control\u0001", "src/hidden\u200b"]) {
    assert.equal(execute(configured, handoff({ ...card, touches: [bad] })), undefined);
    assert.equal(calls.length, 0, "Invalid path reached mock worker");
  }
  for (const bad of [{ ...card, id: "T-9" }, { ...card, status: "done" }, { ...card, owner_hold: true },
                     { ...card, depends_on: ["invalid"] }, { ...card, title: "" + "a".repeat(241) }]) {
    assert.equal(execute(configured, handoff(bad)), undefined);
    assert.equal(calls.length, 0, "Malformed task reached mock worker");
  }
  for (const malformed of [{ ...handoff(card), schema: 2 }, { ...handoff(card), brief_b64: "not+base64" },
                           { ...handoff(card), brief_b64: "A".repeat(20001) }]) {
    assert.equal(execute(configured, malformed), undefined);
    assert.equal(calls.length, 0);
  }

  for (const invalid of [
    { outcome: "failed" },
    { outcome: "done", value: { summary: "", evidence: ["x"], review_kind: "review" } },
    { outcome: "done", value: { summary: "x", evidence: [], review_kind: "review" } },
    { outcome: "done", value: { summary: "x", evidence: ["x"], review_kind: "done" } },
    { outcome: "done", value: { summary: "x", evidence: ["x"], commit_sha: "invalid", review_kind: "review" } },
  ]) {
    reply = invalid;
    assert.equal(execute(configured, handoff(card)), undefined);
    assert.equal(calls.length, 1);
    assert.match(stopped, /valid evidence/);
  }
  console.log("T3 workflow template contract smoke passed (no provider launched).");
} finally {
  const marker = join(scratch, ".git");
  if (existsSync(marker)) rmdirSync(marker);
  rmdirSync(scratch);
}

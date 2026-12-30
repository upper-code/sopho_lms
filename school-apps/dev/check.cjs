// SPDX-FileCopyrightText: 2026 Egor Surov
// SPDX-License-Identifier: AGPL-3.0-or-later
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(__dirname + "/../template/scorm.js", "utf8");
const state = { schema: 1, appId: "test", finished: false, data: {} };

function lesson(raw = "", passed = false) {
  const calls = [];
  const API = {
    LMSInitialize: () => "true",
    LMSGetValue: key => key.endsWith("status") ? (passed ? "passed" : "") : raw,
    LMSSetValue(key, value) {
      calls.push([Date.now(), value]);
      return "true";
    },
    LMSCommit: () => "true",
  };
  const app = vm.runInNewContext(source + '\nschoolApp("test", () => true)',
    { window: { API }, performance, setTimeout });
  return { app, calls };
}

async function checkPlayer() {
  const html = fs.readFileSync(__dirname + "/player.html", "utf8");
  const frame = { contentWindow: {} };
  let stored;
  const context = {
    document: { querySelector: selector => selector === "iframe" ? frame : { textContent: "" } },
    localStorage: { getItem: () => JSON.stringify(stored), setItem: (_, value) => { stored = JSON.parse(value); } },
    performance, setTimeout, clearTimeout, openLesson: {}, clearLesson: {},
    dropSave: {}, dropPass: {}, slow: {}, delay: { value: 500 },
    fetch: async () => ({ text: async () => '<head lang="en"></head>' }),
  };
  await vm.runInNewContext(html.split("<script>\n")[1].split("</script>")[0], context);
  assert.ok(frame.srcdoc.startsWith('<head lang="en"><base'));
  const send = (key, value) => context.onmessage({
    source: frame.contentWindow, origin: "null", data: { source: "lms-scorm", key, value },
  });
  send("cmi.suspend_data", "sent");
  await new Promise(resolve => setTimeout(resolve, 350));
  send("cmi.suspend_data", "pending");
  send("cmi.core.lesson_status", "passed");
  await new Promise(resolve => setTimeout(resolve, 900));
  assert.deepEqual(stored, { "cmi.suspend_data": "sent", "cmi.core.lesson_status": "passed" });
}

async function check() {
  await checkPlayer();
  const { app, calls } = lesson();
  await app.start();
  await app.save(state);
  const first = app.save(state);
  const second = app.save({ ...state, extra: 7 });
  const done = app.pass();
  assert.equal(done, app.pass());
  await assert.rejects(app.save(state));
  await Promise.all([first, second, done]);
  assert.equal(calls.length, 3);
  assert.ok(calls[1][0] - calls[0][0] >= 990);
  assert.ok(calls[2][0] - calls[1][0] >= 590);
  assert.deepEqual(JSON.parse(calls[1][1]), { ...state, extra: 7, finished: true });
  assert.equal(calls[2][1], "passed");

  for (const raw of ["{", '{"schema":2}', JSON.stringify({ ...state, appId: "other" })]) {
    const run = lesson(raw);
    assert.ok((await run.app.start()).invalid);
    await assert.rejects(run.app.save(state));
    await assert.rejects(run.app.pass());
    assert.equal(run.calls.length, 0);
    await run.app.reset(state);
  }

  const full = { ...state, text: "" };
  full.text = "😀".repeat(64000 - JSON.stringify(full).length);
  const boundary = lesson();
  await boundary.app.start();
  await boundary.app.save(full);
  await assert.rejects(boundary.app.save({ ...full, text: full.text + "a" }));
  await assert.rejects(boundary.app.pass());
  assert.equal(boundary.calls.length, 1);
  await boundary.app.save(full);
  await boundary.app.pass();
  assert.equal([...boundary.calls[2][1]].length, 63999);
  assert.equal(boundary.calls[3][1], "passed");
  assert.equal([...boundary.calls[0][1]].length, 64000);

  const restored = lesson(calls[1][1]);
  await restored.app.start();
  await restored.app.pass();
  assert.equal(restored.calls.length, 2);
  const replay = lesson(calls[1][1], true);
  await replay.app.start();
  await replay.app.save(state);
  await replay.app.pass();
  await replay.app.save(state);
  await replay.app.pass();
  assert.deepEqual(replay.calls.map(([, raw]) => JSON.parse(raw).finished), [false, true, false, true]);

  const demo = fs.readFileSync(__dirname + "/../template/app.js", "utf8");
  for (const data of [{}, { answer: "5" }]) {
    const raw = JSON.stringify({ ...state, appId: "equal-shares", finished: true, data });
    const context = { document: { querySelector: () => ({}) }, window: { API: {
      LMSInitialize: () => "true",
      LMSGetValue: field => field.endsWith("status") ? "" : raw,
    } } };
    const activity = vm.runInNewContext(source + "\n" + demo + "\napp", context);
    assert.ok((await activity.start()).invalid);
    await assert.rejects(activity.save(state));
    await assert.rejects(activity.pass());
  }
  console.log("Bridge checks passed");
}
check().catch(error => {
  console.error(error);
  process.exitCode = 1;
});

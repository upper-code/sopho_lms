// SPDX-FileCopyrightText: 2026 Egor Surov
// SPDX-License-Identifier: AGPL-3.0-or-later
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const read = file => fs.readFileSync(__dirname + "/../examples/flashcards/" + file, "utf8");
const wrapper = read("scorm.js");
assert.equal(wrapper, read("../../template/scorm.js"));
assert.equal(wrapper, read("../quiz/scorm.js"));
const original = read("app.js");
const newer = original.replace("  show();", "  state.data.lastCard = card;\n  show();");
let progress = "";
async function open(source, action) {
  const elements = {};
  const API = {
    LMSInitialize: () => "true",
    LMSGetValue: key => key === "cmi.suspend_data" ? progress : "",
    LMSSetValue(key, value) {
      assert.equal(key, "cmi.suspend_data");
      progress = value;
      return "true";
    },
    LMSCommit: () => "true"
  };
  vm.runInNewContext(wrapper + "\n" + source, {
    window: { API }, performance, setTimeout,
    document: { querySelector: key => elements[key] ??= {} }
  });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(elements["#lesson"].hidden, false);
  if (action) {
    const previous = progress;
    elements[action].onclick();
    await new Promise(resolve => setTimeout(resolve, 25));
    assert.notEqual(progress, previous);
  }
  return elements.h2.textContent;
}

(async () => {
  await open(original, "#next");
  await open(newer, "#flip");
  assert.equal(JSON.parse(progress).data.lastCard, 1);
  await open(original, "#next");
  assert.equal(await open(newer), "Sea arch");
  assert.equal(JSON.parse(progress).data.lastCard, 1);
  console.log("Deck compatibility passed");
})();

// SPDX-FileCopyrightText: 2026 Egor Surov
// SPDX-License-Identifier: AGPL-3.0-or-later

function schoolApp(appId, validData) {
  const api = window.API;
  const status = "cmi.core.lesson_status";
  const key = "cmi.suspend_data";
  let latest, pending, completion, opening;
  let last = -Infinity;
  let blocked = true;
  let passed = false;
  let canRetry = false;
  let saveError;
  const record = value => value && typeof value === "object" && !Array.isArray(value);
  const valid = s => record(s) && s.schema === 1 && s.appId === appId &&
    typeof s.finished === "boolean" && record(s.data) && validData(s.data, s.finished);

  function encode(state, finished) {
    const raw = JSON.stringify({ ...state, finished });
    if (!valid(JSON.parse(raw))) throw Error("Invalid activity data.");
    if ([...raw].length > 64000) throw Error("Too much progress data. Shorten your answer.");
    return raw;
  }

  function send(field, value) {
    if (api.LMSSetValue(field, value) !== "true" || api.LMSCommit("") !== "true")
      throw Error("The player rejected progress. Reopen the lesson.");
  }

  function queue(raw) {
    latest = raw;
    if (!pending) {
      pending = new Promise((resolve, reject) => {
        setTimeout(() => {
          pending = null;
          last = performance.now();
          try {
            send(key, latest);
            resolve();
          } catch (error) {
            reject(error);
          }
        }, Math.max(0, last + 1000 - performance.now()));
      });
    }
    return pending;
  }

  async function finish() {
    await queue(encode(JSON.parse(latest), true));
    if (!passed) {
      await new Promise(resolve => setTimeout(resolve, 600));
      send(status, "passed");
    } else {
      canRetry = true;
    }
  }

  async function start() {
    if (!api || api.LMSInitialize("") !== "true") throw Error("Open this lesson in the player.");
    passed = api.LMSGetValue(status) === "passed";
    const raw = api.LMSGetValue(key);
    let state = null;
    if (raw !== "") {
      try {
        state = JSON.parse(raw);
        if (!valid(state)) throw Error();
      } catch {
        return { state: null, passed, invalid: true };
      }
    }
    blocked = false;
    latest = raw || encode({ schema: 1, appId, data: {} }, false);
    if (state?.finished && !passed) {
      completion = pass();
      await completion;
    }
    return { state, passed };
  }

  function pass() {
    if (blocked) return Promise.reject(Error("Reset unreadable progress first."));
    if (saveError) return Promise.reject(saveError);
    return completion ??= finish();
  }

  return {
    start: () => opening ??= start(),
    async save(state) {
      if (blocked || (completion && !canRetry)) throw Error("Reopen the lesson before continuing.");
      let raw;
      try {
        raw = encode(state, false);
      } catch (error) {
        saveError = error;
        throw error;
      }
      saveError = null;
      canRetry = false;
      completion = null;
      return queue(raw);
    },
    pass,
    async reset(state) {
      if (!opening || !blocked || (completion && !canRetry)) throw Error("Cannot reset now.");
      await queue(encode(state, false));
      blocked = false;
    },
  };
}

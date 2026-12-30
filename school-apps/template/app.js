// SPDX-FileCopyrightText: 2026 Egor Surov
// SPDX-License-Identifier: AGPL-3.0-or-later

const app = schoolApp("equal-shares", (data, finished) => {
  if (data.answer === undefined) return !finished;
  return typeof data.answer === "string" && data.answer.length <= 8 &&
    (!finished || data.answer.trim() === "4");
});
const form = document.querySelector("form");
const answer = document.querySelector("input");
const message = document.querySelector("p");
const again = document.querySelector("#again");
let state;
let passed;
let invalid;
let sending = false;

function error(reason) {
  message.textContent = reason.message;
}

function edit() {
  form.hidden = false;
  again.hidden = true;
  answer.value = state.data.answer ?? "";
  message.textContent = passed ? "Already passed. You can practice again." : "";
}

function save() {
  state.data.answer = answer.value;
  return app.save(state);
}

answer.oninput = () => {
  message.textContent = "";
  save().catch(error);
};

form.onsubmit = async event => {
  event.preventDefault();
  if (sending) return;
  if (answer.value.trim() !== "4") {
    message.textContent = "Try multiplying your answer by 6. Do you get 24?";
    return;
  }
  sending = true;
  form.hidden = true;
  message.textContent = "Please wait here while we send your result…";
  try {
    await save();
    await app.pass();
    message.textContent = "Correct! 4 × 6 = 24. " +
      (passed ? "Already passed." : "Result sent. Reopen the lesson to practice again.");
    again.hidden = !passed;
  } catch (reason) {
    error(reason);
  }
};

again.onclick = async () => {
  again.disabled = true;
  state.finished = false;
  state.data.answer = "";
  try {
    if (invalid) await app.reset(state);
    else await app.save(state);
    invalid = false;
    again.textContent = "Try again";
    sending = false;
    edit();
  } catch (reason) {
    error(reason);
  }
  again.disabled = false;
};

app.start().then(result => {
  ({ passed, invalid } = result);
  state = result.state ?? { schema: 1, appId: "equal-shares", finished: false, data: {} };
  if (invalid) {
    message.textContent = "We cannot read this attempt. Resetting replaces your previous answers.";
    again.textContent = "Reset progress";
    again.hidden = false;
  } else if (state.finished) {
    message.textContent = passed ? "Correct! 4 × 6 = 24. Lesson passed." :
      "Completion sent again. Reopen the lesson to continue.";
    again.hidden = !passed;
  } else edit();
}).catch(error);

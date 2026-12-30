// SPDX-FileCopyrightText: 2026 Egor Surov
// SPDX-License-Identifier: AGPL-3.0-or-later
const terms = ["Headland", "Bay", "Sea arch", "Stack"];
const questions = [
  ["Where would you put a lighthouse to mark land jutting into open water?", "Look for a point that projects out to sea."],
  ["Where could a canoe find shelter inside a curved shoreline?", "Find the water enclosed on three sides."],
  ["Your kayak glides under a natural bridge of coastal rock. What have you found?", "Waves carved a tunnel through the cliff."],
  ["The bridge collapses. Which feature stands alone beyond the cliff?", "Imagine a single stone tower in the sea."]
];
const appId = "coast-quiz";
const complete = answers => answers.length === questions.length &&
  answers.every((answer, index) => answer === index);
const app = schoolApp(appId, ({ answers = [] }, finished) =>
  Array.isArray(answers) && answers.length <= questions.length &&
  answers.every(answer => Number.isInteger(answer) && answer >= 0 && answer < terms.length) &&
  (!finished || complete(answers)));
const get = selector => document.querySelector(selector);
const message = get("p");
const again = get("#again");
let state, passed, invalid;

function show() {
  const answers = state.data.answers;
  const wrong = answers.findIndex((answer, index) => answer !== index);
  const index = wrong < 0 ? answers.length : wrong;
  get("#lesson").hidden = false;
  get("#choices").replaceChildren();
  get("#submit").hidden = !complete(answers);
  if (complete(answers)) {
    get("#count").textContent = "4 / 4 CORRECT";
    get("h2").textContent = "Ready to send";
    get("#detail").textContent = terms.join(" · ");
    message.textContent = "Choose Send result to finish.";
    return;
  }
  get("#count").textContent = "QUESTION " + (index + 1) + " / 4";
  get("h2").textContent = questions[index][0];
  get("#detail").textContent = "Choose one coastal feature.";
  message.textContent = wrong >= 0 ? questions[index][1] : passed ? "Already passed. Practice again." : "";
  terms.forEach((term, choice) => {
    const button = document.createElement("button");
    button.id = "a" + choice;
    button.textContent = term;
    button.setAttribute("aria-pressed", answers[index] === choice);
    button.onclick = () => {
      answers[index] = choice;
      show();
      if (choice === index) {
        get("h2").focus();
        message.textContent = "Correct! " + term + ". " + message.textContent;
      } else get("#a" + choice).focus();
      app.save(state).catch(error => message.textContent = error.message);
    };
    get("#choices").append(button);
  });
}

function result() {
  get("#lesson").hidden = true;
  message.textContent = "Four correct answers. " +
    (passed ? "Lesson passed." : "Result sent. Reopen to continue.");
  again.hidden = !passed;
}

get("#submit").onclick = async () => {
  if (get("#lesson").hidden) return;
  get("#lesson").hidden = true;
  message.textContent = "Please wait while we send your result…";
  try {
    await app.save(state);
    await app.pass();
    result();
  } catch (error) {
    message.textContent = error.message + " Reopen to continue.";
  }
};

again.onclick = async () => {
  again.disabled = true;
  state.finished = false;
  state.data.answers = [];
  try {
    if (invalid) await app.reset(state);
    else await app.save(state);
    invalid = false;
    again.hidden = true;
    again.textContent = "Try again";
    show();
    get("h2").focus();
  } catch (error) {
    message.textContent = error.message;
  }
  again.disabled = false;
};

app.start().then(opened => {
  ({ passed, invalid } = opened);
  state = opened.state ?? { schema: 1, appId, finished: false, data: {} };
  state.data.answers ??= [];
  if (invalid) {
    message.textContent = "Unreadable progress. Resetting replaces previous answers.";
    again.textContent = "Reset progress";
    again.hidden = false;
  } else if (state.finished && passed) result();
  else if (state.finished) message.textContent = "Result sent again. Reopen to continue.";
  else show();
}).catch(error => message.textContent = error.message);

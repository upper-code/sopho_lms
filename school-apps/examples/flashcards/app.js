// SPDX-FileCopyrightText: 2026 Egor Surov
// SPDX-License-Identifier: AGPL-3.0-or-later
const cards = [
  ["Headland", "A high point of land reaching out into the sea. Waves strike its exposed tip."],
  ["Bay", "A curve of water reaching into the land. Boats can shelter between its arms."],
  ["Sea arch", "An opening cut through rock by waves. A bridge of stone still spans the gap."],
  ["Stack", "A lone tower of rock offshore. It can form when the roof of an arch falls."]
];
const appId = "coast-flashcards";
const app = schoolApp(appId, ({ card, back }, finished) =>
  !finished && ((card === undefined && back === undefined) ||
    (Number.isInteger(card) && card >= 0 && card < cards.length && typeof back === "boolean")));
const get = selector => document.querySelector(selector);
const message = get("p");
let state;

function show() {
  const { card, back } = state.data;
  get("#lesson").hidden = false;
  get("#count").textContent = "CARD " + (card + 1) + " / " + cards.length;
  get("h2").textContent = cards[card][0];
  get("#detail").textContent = back ? cards[card][1] : "Can you picture this feature?";
  get("#flip").textContent = back ? "Hide meaning" : "Reveal meaning";
  get("#next").textContent = card === cards.length - 1 ? "Back to first card" : "Next card";
  message.textContent = "Free practice · No credit required";
}

function update(card, back) {
  Object.assign(state.data, { card, back });
  show();
  message.textContent = cards[card][0] + ". " + get("#detail").textContent;
  app.save(state).catch(error => message.textContent = error.message);
}

get("#flip").onclick = () => update(state.data.card, !state.data.back);
get("#next").onclick = () => update((state.data.card + 1) % cards.length, false);
app.start().then(({ invalid, state: saved }) => {
  state = saved ?? { schema: 1, appId, finished: false, data: {} };
  if (state.data.card === undefined) Object.assign(state.data, { card: 0, back: false });
  if (!invalid) return show();
  message.textContent = "Unreadable progress. Resetting replaces your deck position.";
  const reset = get("#again");
  reset.hidden = false;
  reset.textContent = "Reset progress";
  reset.onclick = async () => {
    reset.disabled = true;
    try {
      await app.reset(state);
      reset.hidden = true;
      show();
      get("h2").focus();
    } catch (error) {
      message.textContent = error.message;
      reset.disabled = false;
    }
  };
}).catch(error => message.textContent = error.message);

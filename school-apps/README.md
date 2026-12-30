# Make a practice lesson

Use **sopho_lms 0.1.0 with revision ae088d6 or later**. Open /sopho/source on your school site
and check the sopho_lms entry. Earlier builds share the version number. Ask the site owner to
confirm the revision if the page only lists the release.

1. Copy this whole folder. Use Python 3.10 or newer. Open a terminal here.
   With Node.js 18 or newer, run `node dev/check.cjs` to test the template and preview bridge.
   Expect `Bridge checks passed`. Test your copied activity separately in step 3.
2. Copy template to a new folder called baskets. Open this kit in your coding assistant
   and describe your learners, task, feedback and what counts as completion.
   For example, “In baskets, teach division with three questions. Resume at the current
   question. Pass after all three correct answers. Give a hint after each mistake.”
3. Run `python3 dev/player.py baskets --port 8080`. Open the printed address. Type an
   answer, wait two seconds and choose Reopen. Check progress and completion. Stop with Ctrl+C.
   The preview stores one learner in this browser per address, folder and launch path.
   Use Clear and reopen to start fresh. Only preview trusted packages.
4. Run `python3 build.py baskets baskets.zip`. Choose a fresh output name each time.
   Upload the ZIP in a SCORM package chapter. Check on a phone and as an enrolled learner.
   Keep the previous ZIP yourself. Replacement has no built-in rollback.

Use this for practice. The activity declares its own pass, so it is unsuitable for exams or
certificates. Everyone enrolled can inspect every file. Keep personal information out of
answers and never send input to outside services. Static checks can miss network calls.
The site normally allows 25 MB per ZIP. Aim below 10 MB.

The activity receives one progress string per learner and lesson. The teacher sees completion.
Only passed is sent as a status. Failed and incomplete do not restart the course.
Wait for sending to finish before leaving. The player gives no delivery receipt.
Slow requests and concurrent tabs can overwrite newer answers. Use one tab at a time.

## Saving the last answer

For the template question, a learner may type 4 before pressing Check answer.
The validator must accept that answer both before and after completion.

```js
const app = schoolApp("equal-shares", (data, finished) => {
  if (data.answer === undefined) return !finished;
  return typeof data.answer === "string" && data.answer.length <= 8 &&
    (!finished || data.answer.trim() === "4");
});
```

On a correct submission, call `await app.save(state)` and then `await app.pass()`.
The first call checks the answer with `finished: false`. The second checks the same
answer with `finished: true` and requires a correct result.

If the learner leaves between calls, `await app.start()` may return the correct
answer with `finished: false`. Restore it in the form and let the learner press
Check answer again. Test this by typing 4, waiting two seconds and choosing
Reopen before submitting. The answer should still be there.

## Take a class to the coast

Use examples/flashcards for optional vocabulary practice. Flip each card to see
how the feature forms or what it looks like. Next card wraps after Stack.
This deck never grants credit. Use examples/quiz in a separate chapter for
completion. Learners identify four features from field observations. Mistakes
show a clue and allow another choice. After four correct answers choose Send
result and wait for the result message.

### Copy a prompt

For Claude Code

> Read AGENTS.md and README.md. Copy examples/flashcards to garden for my
> 10-year-olds. Write four original English cards about seed dispersal with a
> short observation on each back. Keep practice optional. Give this activity
> its own stable ID and matching titles. Keep scorm.js intact. Check keyboard
> navigation and resumed card sides, then build garden.zip and report checks.

For Codex

> Read AGENTS.md and README.md. Copy examples/quiz to clouds. Teach four cloud
> types through original English weather observations for ages 12–14. Give
> a specific clue after each mistake and require all four correct for credit.
> Choose a new stable ID, update titles and keep scorm.js intact. Test resume,
> double submission and replay. Build clouds.zip and report checks.

### Teacher rehearsal

Build each folder separately with step 4, for example
`python3 build.py examples/quiz coast-v1.zip`. In the course editor add a
SCORM package chapter, upload its ZIP and save. Open the chapter as an enrolled
learner on a phone in portrait. Increase text size and check that every button
is reachable. Reveal Bay, wait for delivery and reopen the deck to see its
meaning. In the quiz try Bay first and read the clue. Choose Headland, Bay,
Sea arch and Stack in order. Reopen before sending and check that Send result
is available. Send once, wait and reopen to check credit. On the first
attempt, if the course saved `finished` but lost `passed`, reopen the quiz
once more to confirm credit and access Try again. If the course lost the
`finished` record, the learner will see Send result again. Send the result
again, wait and reopen to check credit.

Select Try again and check that credit carries over to the next attempt.
Confirm completion in the teacher view.

Keep both source folders and dated ZIPs. Replace the package in the same chapter
to update it. To roll back, upload the previous ZIP there and save. Keep appId,
launch path, schema and existing field meanings stable for compatible edits.
Add optional fields and preserve unfamiliar properties when saving. An older
version must be able to edit its own fields without erasing newer ones.

### Rehearse a compatible replacement

Run `node dev/compat.cjs` to check the deck with an in-memory player.
For a manual run, build the original deck as v1 and keep a source copy.
Start `python3 dev/player.py examples/flashcards --port 8080` and use the
same address throughout. Wait for each write to arrive before reopening.

1. In v1 move to Bay. For v1.1 add `state.data.lastCard = card;` immediately
   before `show();` inside update in app.js. Build a separate v1.1 ZIP.
2. Reopen in v1.1 and reveal Bay. Inspect the progress write for lastCard equal to 1.
3. Restore v1 source, reopen and choose Next card. Check the write contains
   card 2 and lastCard 1.
4. Restore v1.1 and reopen. Verify Sea arch and inspect the stored progress
   before clicking anything. Repeat with the two ZIPs in one test chapter.

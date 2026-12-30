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

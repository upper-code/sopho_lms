# Build a single practice lesson

Read README.md and explain the limits before coding. Work in a copy of template.
Use a unique stable appId, meaningful manifest titles and an unchanged launch path.
Include each asset in the resource. Keep the literal <head> opening tag for preview.
Use relative paths, local assets with redistribution rights and original content.
Never send learner input outside the lesson. No external services, analytics, secrets
or purchases. Check every file manually for network access. The builder uses a heuristic
that can flag prose or miss computed URLs. The sandbox still permits network requests.

An enrolled learner opens one activity inside one lesson. No identity, role, shared records,
score storage, camera, microphone or fullscreen. The frame has an opaque origin. Avoid
cookies, localStorage, parent access, module imports and fetch. Keep scripts classic,
load scorm.js first and allow inline bridge injection. Render input with textContent.
Use keyboard-accessible controls, visible feedback and a narrow mobile layout.

- Create schoolApp(id, (data, finished) => boolean). Accept empty data on first use. Validate restored values
  including proof of completion for finished attempts, ranges and consistency before showing results. Read old formats in the validator
  and migrate before editing. For future schema changes extend the wrapper's schema check
  to accept supported older versions. Preserve unknown fields at every level.
- Await start() once. An invalid result requires explicit consent before reset(freshState).
  Never automatically replace unreadable progress. A finished attempt without LMS credit
  triggers one automatic resend during start. Explain the wait and require reopening.
  With credit show the result and offer a new attempt by saving finished false.
  After each credited replay await pass() before saving a new attempt.
  Credit without a final answer allows another attempt immediately.
- Call save(state) on each meaningful change. Saves share the newest snapshot each second.
  After a rejected save, submit a corrected snapshot before pass().
  Handle errors visibly and stop completion if saving fails. Keep JSON small. The entire
  string including finished must fit 64,000 Unicode code points, a site extension beyond
  SCORM 1.2. Await pass() after the final save. Disable input and ask learners to wait.
  The wrapper sends finished progress and waits 600 ms before sending passed once if needed.
  The player stops accepting writes after that status. Never claim server persistence.

## Final answer and recovery

Use the validator example in README.md. Accept a complete correct answer with
`finished: false` because `save(state)` checks that snapshot first. Require proof
of success when `pass()` checks the same data with `finished: true`. For a quiz,
allow all questions answered while unfinished. Recompute correctness for completion.

```js
// Inside the async submit handler after checking the answer
await app.save(state);
await app.pass();
```

If start() returns a valid unfinished state with all answers correct, restore
the answers and enable submission again. Run both calls when the learner submits.
Keep this path available even when the LMS already granted credit.

## Checks

Run README commands and node dev/check.cjs (Node 18+). In preview type continuously for
several seconds and inspect the log for periodic writes. Submit twice rapidly. Reopen
after delivery. Lose next pass and reopen twice to check recovery. Lose next save on a
fresh attempt and check credit survives replay. Set delay to 2500 and reopen before
arrival. Delay one save by four extra seconds then change the answer after one second
to observe an older answer arrive last. Repeat with two tabs sharing the same URL.
Verify on the site as described in README.

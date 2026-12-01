# AGENTS.md

Instructions for AI agents, and the full reference for lean-review. Part A is for running
lean-review on a user's behalf, and ends with every flag and configuration key. Part B is for
changing this repository.
[README.md](https://github.com/felixpernegger/lean-review/blob/main/README.md) is the short
overview for humans, with a table of what each rubric checks.

---

# Part A: running lean-review for a user

lean-review reviews one GitHub pull request of a Lean 4 project. It runs several rubrics, each
judged by a reviewer CLI (`claude` or `codex`) on the user's own logged-in
subscription. It prints the review, and only with `--post` publishes it to the PR under the
user's GitHub account.

## Ground rules

1. **Never pass `--post` unless the user explicitly asked to publish.** Posting is visible to
   other people and appears under the user's name. When unsure, run without it and ask.
2. **Never supply or ask for API keys or tokens.** lean-review uses only the CLIs' own
   interactive logins. Keys are ignored.
3. **Ask before changing the user's system.** That includes installing tools, running
   `claude update`, upgrading codex and logging in. Logins need the human anyway, since they open
   a browser.
4. **Spend quota deliberately.** Each rubric uses one session of the user's subscription. Don't
   re-run full reviews in a loop. Use `--rubrics` for quick checks.
5. **Don't modify the target repository.** No commits, no `.lean-review.toml`, no comments, unless
   the user asks.
6. **When this file says "ask" but no human can answer,** take the cautious option: don't post,
   don't install, don't update. Follow an explicit instruction in the request, and report what you
   would have asked.

## Step 1: translate the request into arguments

| The user says… | Argument |
|---|---|
| a PR URL `https://github.com/OWNER/NAME/pull/N` | `N --repo OWNER/NAME` |
| "PR 42" while you are inside a clone of the target repo | `42` (`--repo` is inferred) |
| a subset of angles ("just check naming and docs") | `--rubrics naming,documentation` |
| "quick" or "cheap" | add `--no-mathlib`, and possibly a single rubric. That is fine for `naming`, `documentation`, `proof-quality`, `attribution` and `correctness`. Keep Mathlib (omit `--no-mathlib`) when `reuse` runs, because finding duplicates relies on grepping it. |
| "what's wrong with it", "is it ready to merge", "full review", "list all problems" | nothing extra in core mode, which runs every rubric. In scoreboard mode add `--no-halt`, since it otherwise stops at the first rubric that blocks |
| "stop at the first blocker", "save quota" | `--halt` |
| "post it", "publish", "leave a review on the PR" | `--post`, see step 5 |
| "post it **if** it finds problems", "only post if it isn't clean" | `--post-unless-approved` (core mode): one run that posts only when some rubric did not approve |
| "keep a running scoreboard", "update the review after my fixes" | `--mode scoreboard` |
| "use Claude only" / "use Codex" | `--reviewer claude` / `--reviewer codex` |
| a formal-conjectures PR (google-deepmind/formal-conjectures or a fork) | nothing extra: the profile is picked automatically (see below). `--profile formal-conjectures` forces it |
| "just check the statements", "is it misformalized?" (formal-conjectures) | `--rubrics faithfulness,variant-faithfulness` |
| "quick" or "cheap" on formal-conjectures | additionally `--full-checks 0`, which gives every statement the 2-session variant review instead of 3 sessions each |

Rubric names: `correctness`, `reuse`, `attribution`, `api-design`, `generality`, `placement`,
`naming`, `documentation`, `proof-quality`. A project may add its own. With no `--rubrics`, all
the project's rubrics run in that order.

**The formal-conjectures profile.**
- **Rubric set:** `faithfulness`, `variant-faithfulness`, `reuse`, `definitions`,
  `completeness`, `metadata`, `documentation`, `proof-quality`.
- **When it applies:**
  - Automatically, when the PR's base commit has `FormalConjecturesUtil/`.
  - Otherwise with `--profile formal-conjectures`, or a config's `profile`.
  - `--profile default` turns it off.
- **Per-statement rubrics:** `faithfulness` and `variant-faithfulness` run once per changed
  statement, or per batch of up to 6 statements, not once per PR.
- **Quota:**
  - `faithfulness` uses 3 sessions per main statement (up to `--full-checks`, default 6), and
    `variant-faithfulness` 2 per batch.
  - So a PR with many statements costs more than nine sessions.

## Step 2: preflight

Run each check as its own command, not chained with `&&` (an absent optional tool would make the
whole line fail), and act on the result:

| Check | Expected | If not |
|---|---|---|
| `python3 --version` | ≥ 3.11 | Ask the user to install a newer Python. |
| `gh auth status` | logged in | Ask the user to run `gh auth login`. Note the account name: posts appear under it. |
| `gh repo view OWNER/NAME --json name` | succeeds | The account cannot see the repository. Check the name, or ask the user. |
| `command -v claude`, then `claude --version` | ≥ 2.1.280 | Ask the user to run `claude update`, or to install Claude Code. Only the first path that `command -v claude` prints is used; others listed by `which -a claude` don't matter. |
| `command -v codex` | optional | Missing is fine if `claude` works. Its version can't be checked reliably (`codex --version` may print nothing), so don't gate on it. An outdated codex, or one whose plan lacks the model, is detected and dropped during the run, and the rubric goes to claude. Mention it to the user. |
| `command -v lean-review` | found | Use the `uvx` form below, or ask before `uv tool install …`. |
| `command -v uv` (then `command -v pipx` only if uv is missing) | one of them | Needed only if `lean-review` is not installed. |

You need at least one working reviewer CLI. Version checks don't prove the CLI is logged in. The
first real run does.

## Step 3: run it

Run without a posting flag (a dry run) unless the user's request already asked to publish; see
step 5.

If `lean-review` is installed:

```bash
lean-review N --repo OWNER/NAME [--rubrics …] [--no-mathlib] > review.md 2> progress.log
```

Without installing, put the `uvx` prefix in front. This does **not** count as installing: it adds
nothing to PATH and changes no configuration. uv only keeps a cached copy of the package in its
own cache directory (`uv cache dir`), so it is the right choice when the user doesn't want
software installed:

```bash
uvx --from git+https://github.com/felixpernegger/lean-review lean-review N --repo OWNER/NAME … > review.md 2> progress.log
```

- **Where to write.** Put `review.md` and `progress.log` in a scratch or temporary directory of
  your choice, not inside the user's repositories.
- **Time limits.** A single rubric takes 10–60 s, and all nine take a few minutes, plus the
  Mathlib download. If your shell tool allows a timeout of at least 30 minutes, run in the
  foreground with that timeout. If its maximum is shorter, run it in the background, so that
  the exit status is written to a file even when the run fails:

  ```bash
  ( lean-review N --repo OWNER/NAME … > review.md 2> progress.log; echo $? > exit.txt )
  ```

  Prefer your shell tool's own background option for this command. If you append `&` instead,
  the tool reports the command finished immediately, with exit 0, while lean-review is still
  running. Either way, **only `exit.txt` tells you the run is over and how it ended.** Wait until
  it exists, with your tool's wait or monitor feature, or a polling loop such as
  `until [ -f exit.txt ]; do sleep 15; done` (repeat it if your tool's timeout cuts it short). A full nine-rubric run can take 5–15 minutes. The tool never prompts for input.
- **Run from anywhere.** You don't need a clone unless you rely on `--repo` being inferred.
- **No leftovers.** Everything goes into a temporary directory that is deleted afterwards
  (`--keep` keeps it). Nothing needs cleaning up.

## Step 4: read the result

**Exit status:**

| status | meaning | what to do |
|---|---|---|
| 0 | The review completed. | Read `review.md`. A `blocked` or `changes requested` headline is a *successful* run that found problems. If `review.md` is empty, progress.log says `no selected rubric applies to this PR`: for example, only per-statement rubrics were asked for and the PR changes no statement. |
| 1 | A setup error or posting failure. | Read the `lean-review: …` line in `progress.log` and fix it (see the setup errors below). |
| 3 | No rubric produced a verdict. Nothing was posted. | Read the `no verdict:` lines in `progress.log`. |
| 4 | Some rubric produced no verdict and no other rubric requests changes or blocks, so the crash alone would decide the outcome. Nothing was posted, even with a posting flag. `review.md` is still written. | Read the last line of `progress.log` (`review withheld: …`), which names each crashed rubric and its no-verdict kind, and fix the cause (see the no-verdict kinds below). `--rubrics <names>` retries just those to see whether the crash recurs; to post, run the original command again, since a post covers only the rubrics of its own run. Do not report the `changes requested` headline in `review.md` as a finding. |

**progress.log (stderr)**:
- one `reviewing OWNER/NAME#N @ <sha> — mode …, reviewers …` header line. It lists the
  reviewers *available* to this run; each rubric uses one of them, so a listed reviewer may never
  be tried. Every run starts fresh, so a reviewer dropped in an earlier run is listed again.
- `fetching OWNER/NAME @ <sha>…`, then `fetching Mathlib source @ <rev>…` when Mathlib is used.
  It is not used with `--no-mathlib`, when the project's config sets `mathlib = false`, or when
  the base `lake-manifest.json` pins no Mathlib (which prints a `note:` line instead). **No
  `fetching Mathlib` line means Mathlib was not used**, so `reuse` and `naming` could not grep it.
  Mention this when those rubrics ran.
- with the formal-conjectures profile (or `sources = true`), `fetching sources: <label>, ……` lists
  the sources the PR cites that the runner downloads for the reviewers, and `note: could not fetch
  <label>: <reason>` names any that failed. `note: the PR cites no source lean-review can fetch`
  means reviewers had only the docstrings to go on. Mention failed or missing sources: verdicts on
  faithfulness, metadata and completeness then rest on the PR's own account of its source.
  `--no-sources` turns fetching off, and no `fetching sources` line appears.
- with the formal-conjectures profile:
  - `note: formal-conjectures layout detected; …` when it was picked automatically;
  - `[faithfulness] no changed main statement; skipped` when a per-statement rubric has nothing to
    review;
  - a `note: … beyond full_checks=…` line when there are too many main statements;
  - a per-statement rubric's lines name its statement or batch, e.g. `[faithfulness:erdos_406]`
    or `[variant-faithfulness:2]`. Before its verdict come `… stage literal-reading with <cli> →
    done (<s>)` and `… stage independent-formalization …` lines. `no output` there is not an
    error: the rubric then does that analysis itself.
- per rubric, `[rubric] reviewing with <cli>…`, then `[rubric] <cli>/<model> → <verdict> (<s>)`.
  `<verdict>` is `approve`, `request_changes`, `block`, or `error`, where `error` means that
  attempt produced no verdict.
- after an `error`, `[rubric]   no verdict: <kind> — <the CLI's own message>`. If the reviewer was
  unusable, a `dropping <cli> for the rest of this run` line follows, and the rubric is retried
  with another reviewer, which prints its own `reviewing with` line. Only the last line for a
  rubric is its result.
- when run through `uvx`, uv's build lines come first
- at the end, exactly one of:
  - `review withheld: the reviewer crashed on N rubric(s) (<kind>: <rubrics>; …) …`: exit status 4,
    nothing posted
  - `(dry run: nothing posted; pass --post to publish)`: no posting flag was given
  - `posted the review to OWNER/NAME#N as <login>: <url>`: posted (scoreboard mode: `posted the
    scoreboard to …: <url>`)
  - `every rubric approved; nothing posted (--post-unless-approved)`
  - `not posted: <login> already posted a lean-review review of this head: <url> …`: a review of
    this exact commit by the same account already exists, for example from an earlier or
    concurrent run. That is a success, and it fulfils a request to post: the review the user asked
    for is on the PR. Report the existing URL. Pass `--repost` only if the user explicitly wants a
    second copy.

**review.md (stdout), core mode:**
- A first line `<!--lean-review:review-->`: a hidden marker, ignore it.
- A headline `## lean-review — <overall>`, where `<overall>` is one of `approved`, `changes
  requested`, `blocked`, `pending` (some rubric has not run yet), `re-review pending`
  (scoreboard mode: approvals from an earlier commit still need re-checking) or `partial`. If a block stopped the run early, it says so: `(halted
  at a block; X and later not run)`.
- A table with one row per rubric: icon, rubric, verdict, confidence, importance, reviewer,
  one-paragraph summary. `confidence` (how sure the reviewer is of its verdict) and `importance`
  (how much the fix matters before merging; only with an adverse verdict) are `n/10`, or `—` when
  absent. A per-statement rubric has one row per statement or batch, e.g.
  `faithfulness · erdos_406`.
- Optionally `### Findings outside the diff`, one bullet per finding.
- One `--- inline path:line` block per finding that will be attached to a changed line.
- A `<sub>Reviewed head … · diff · lean-review <version></sub>` footer and a `Make AI reviews
  like this with lean-review.` credit line, followed by a hidden `<!--lean-review:meta …-->`
  line. The footer is for readers; ignore the meta line. Every posted body, including inline
  comments, threads and replies, ends with the same credit line.

**review.md, scoreboard mode:** the scoreboard, then `---` and one thread body per blocking
rubric.

**No-verdict kinds:**

| kind | cause | fix |
|---|---|---|
| `cli_outdated` | the CLI is too old for the model | Ask the user to update it (`claude update`, or reinstall codex). |
| `not_authenticated` | the CLI is logged out | Ask the user to log in (`claude`, then `/login`; or `codex login`). |
| `model_unavailable` | the plan cannot use the default model (claude: `claude-opus-5-5`; codex: `gpt-6.1-sol`) | lean-review can't list a plan's models. If another reviewer covered the rubric, nothing is needed. Otherwise use `--reviewer` to pick one that works, or ask the user which model their plan offers and pass `--claude-model …` / `--codex-model …`. |
| `quota_exhausted`, `rate_limited` | the subscription limit was hit | Wait, or use `--reviewer` to switch to another installed CLI. |
| `tool_denied` | the reviewer tried a tool outside the read-only set (Read, Grep, Glob), and the CLI refused it | Retry that rubric once with `--rubrics <name>`. If it recurs, tell the user. |
| `no_verdict`, `unknown_error`, `cli_error`, `unparseable_output`, `max_turns`, `execution_error` | the reviewer finished without the required verdict: it answered without one, the CLI failed without naming why, its output did not parse, or it stopped on its turn limit or an internal error | Retry that rubric once with `--rubrics <name>`. |

Outdated, logged-out, quota-exhausted and model-unavailable reviewers are dropped for the rest of
the run automatically. Their rubric goes to another installed reviewer.

**Setup errors (exit status 1):**

| message | fix |
|---|---|
| `no reviewer CLI found on PATH` | Ask the user to install and log into `claude` or `codex`. |
| `not inside a GitHub repository` | Pass `--repo OWNER/NAME`. |
| `could not read PR` | Check the number, and that `gh auth status` shows an account that can see the repository. |

## Step 5: report, then post only on request

1. Give the user the headline, each rubric's verdict with its confidence and importance, and the
   findings, including file and line.
   If a rubric approved with no findings, say so. If progress.log shows a reviewer was dropped,
   say which one and why, because the verdicts then come from the remaining reviewer only. Don't
   paste the hidden meta line.
2. **If the headline says `halted at a block`**, the rubrics after the blocking one never ran.
   Say so plainly: the PR is not ready to merge, and the list of problems is incomplete. If the
   user wants everything that is wrong, run again with `--no-halt`. A halt happens by default
   only in scoreboard mode, or when `--halt` was passed. Any headline without `(halted …)`,
   including `blocked`, means every requested rubric ran.
3. **Posting.**
   - **When the user asked to post in the original request,** one run is enough: `--post`, or
     `--post-unless-approved` when posting depends on the result ("post it if it finds
     problems"). The run prints the same review it posts, so a separate dry run would only spend
     quota and produce a slightly different text.
   - **When the user asks to post after seeing a dry run,** run the same command again with
     `--post`. The review is regenerated, and wording or borderline verdicts can differ from the
     dry run. Report what was actually posted, from the new output.
   - **The account.** Posts appear under the account `gh auth status` showed. A git user name that
     differs from the GitHub login is normal and is no reason to stop. Name the account in your
     report. Ask before posting only if you have a concrete reason to think the account belongs
     to someone other than the user.
4. **Report the URL** from the `posted …` (or `not posted: … already posted …`) line in
   progress.log. That line is the confirmation; no separate check is needed. Other people's
   reviews on the PR do not affect it.

## Scoreboard mode

- **Where state lives.** The board stores its state in hidden JSON in the user's own board
  comment.
- **Running it again.**
  - It re-reviews only rubrics that are not yet approved at the current head.
  - A rubric already judged adverse at this head is not re-run. Use `--rerun-all` to force it.
  - An approval carries over when a new commit leaves the patch unchanged, as after a rebase.
- **Contesting.** A human contests a finding by replying in that rubric's review thread. The next
  run re-reviews only that rubric and answers in the thread.
- **Threads.** A rubric's thread is resolved when it turns green. If it later finds problems
  again, a new thread is opened rather than editing the resolved one, which GitHub keeps collapsed.
  The same happens when GitHub marks a thread outdated.

## Configuring a project

Do this only if the user asks. All of it is optional: without a config, a project gets the
built-in rubrics, its repository name as the project name, and the Mathlib rev pinned in
`lake-manifest.json`.

Configuration is read from the PR's **base** commit, so it must be committed to the target
repo's default branch to take effect. For one run you can test it locally with
`--config path/to/.lean-review.toml`.

```toml
# .lean-review.toml
project     = "MyLib"
description = "a Lean 4 library of results on …"   # completes "review agents for MyLib, …"
source_root = "MyLib"          # where the project's own sources live (default: the repo name, if present)
namespace   = "MyLib"          # optional: enables the naming rubric's namespace rule
mode        = "core"           # or "scoreboard"
rubrics     = ["correctness", "reuse", "attribution", "api-design", "generality",
               "placement", "naming", "documentation", "proof-quality"]
mathlib     = true
sources     = false            # fetch cited sources from fixed math hosts (erdosproblems.com, arXiv, OEIS, Wikipedia, OQP, MathOverflow/Math.SE, Claymath, MathWorld, bbchallenge)
ci_check    = "build"          # if this check passed on the head, reviewers are told the build is green
profile     = ""               # optional: a built-in profile laid beneath this file, e.g. "formal-conjectures"
full_checks = 6                # profiles with per-statement rubrics: most statements reviewed in full
```

- `.lean-review/common.md` is appended to the shared protocol as project notes. Use it for house
  policy, such as a compatibility policy. Without one, reviewers follow Mathlib's deprecation
  practice.
- `.lean-review/rubrics/<name>.md` adds a rubric, or replaces the built-in one of that name. List
  new rubrics in `rubrics`. Placeholders such as `{{project}}` are filled from the configuration.

[`examples/tauceti/`](https://github.com/felixpernegger/lean-review/blob/main/examples/tauceti/)
is a complete example, with a stricter compatibility policy and a `quality-pass` rubric that
checks the author's report from Tau Ceti's PR template.

## All flags

| flag | effect |
|---|---|
| `--post` | post the review to the PR under the user's GitHub login, and print its URL |
| `--post-unless-approved` | core mode: post only if some rubric did not approve |
| `--repost` | core mode: post even if a review of this exact commit was already posted (skipped by default) |
| `--mode core\|scoreboard` | default from the config, else `core`. Core posts one PR review with event `COMMENT`: a verdict table, findings on a line of the diff as inline comments, the rest in the body, and no state kept between runs. For scoreboard see above |
| `--rubrics a,b` | run only these rubrics, in this order |
| `--profile NAME` | `formal-conjectures`, or `default` for none. Default: the config's, else `formal-conjectures` when the PR's base has `FormalConjecturesUtil/` |
| `--full-checks N` | formal-conjectures: how many main statements get the full three-session review (default 6); the rest get the cheaper variant review |
| `--reviewer claude,codex,custom` | restrict the reviewers. By default each rubric goes to one of the installed `claude` and `codex`, chosen at random. `custom` runs only when named here, and needs `--custom-cmd` |
| `--claude-model` | exact Claude model id; default `claude-opus-5-5` |
| `--codex-model` | exact Codex model id; default `gpt-6.1-sol` |
| `--custom-cmd CMD` | the command `--reviewer custom` runs: it gets the prompt on stdin, with the checkout as `cwd`, and prints the answer on stdout. See below |
| `--custom-model MODEL` | optional model id, passed to `--custom-cmd` as `LEAN_REVIEW_MODEL` |
| `--custom-env VAR1,VAR2` | names of environment variables to forward to `--custom-cmd`, on top of the clean-room environment. A variable lean-review sets itself (`PATH`, `HOME`, `LANG`, `CI`, `USER`, `LOGNAME`, `LEAN_REVIEW_*`) is refused |
| `--repo owner/name` | default: the repository the current directory is a clone of |
| `--no-mathlib` | don't fetch the Mathlib source. Faster, but `reuse` and `naming` can't grep it |
| `--mathlib-dir PATH` | use the local Mathlib checkout at `PATH` instead of fetching, when its `HEAD` is the revision pinned in the PR's base `lake-manifest.json`. Otherwise Mathlib is fetched from GitHub as usual |
| `--no-sources` | don't fetch the sources the PR cites |
| `--halt` / `--no-halt` | whether a `block` stops the remaining rubrics. Core mode runs them all by default; scoreboard mode stops, and a later run picks up the rest |
| `--rerun-all` | scoreboard mode: re-run every rubric, including those already approved at this head |
| `--config PATH` | use a local `.lean-review.toml` instead of the one on the PR's base branch |
| `--keep` | keep the temporary workspace, and print its path |
| `--work-dir PATH` | create the temporary workspace inside `PATH` instead of the system temp directory |
| `--json-out PATH` | also write the structured report as JSON to `PATH`: per-unit verdicts, scores, findings, blind-stage outputs, the changed declarations and the fetched sources |

lean-review runs the first `claude` or `codex` on PATH, and reads each login from where the CLI
keeps it (`$CLAUDE_CONFIG_DIR` or `$CODEX_HOME` when set, else `~/.claude` or `~/.codex`). Private
repositories work if the `gh` login can read them. Each reviewer's throwaway HOME is under
`~/.lean-review-rev/` and is removed when that reviewer finishes.

**A custom reviewer.** With `--reviewer custom --custom-cmd CMD`, lean-review runs `CMD` with
`cwd` set to the checkout (the blind copy during a blind stage), gives it the assembled prompt
on stdin and reads the answer from stdout. `CMD` gets the clean-room environment, the variables
listed in `--custom-env`, `LEAN_REVIEW_UNIT`, `LEAN_REVIEW_STAGE` (empty outside a blind stage),
and `LEAN_REVIEW_MODEL` when `--custom-model` is given. lean-review cannot sandbox `CMD`:
read-only tool access inside it is the operator's responsibility.

---

# Part B: working on this repository

The layout, commands, invariants that must not regress and style rules are in
[CLAUDE.md](https://github.com/felixpernegger/lean-review/blob/main/CLAUDE.md). They apply to
every agent, not only Claude. Read that file before changing code here.

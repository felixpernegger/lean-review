"""`lean-review`: review a Lean 4 PR with the reviewer CLIs you are logged into.

    lean-review 42                      # review PR #42 of the current directory's repo; print only
    lean-review 42 --repo owner/name --post
"""

import argparse, json, os, pathlib, shutil, subprocess, sys, tempfile

from . import config, engine, post, render, reviewers, state, statements, workspace
from .verdict import (crashes_deciding, has_new_contest, newest_reply_id, overall_label,
                      posts_review_thread, state_of)

PROVIDERS_DOWN_EXIT = 3
# Some rubric crashed and no adverse verdict at this head outweighs it: nothing is posted.
REVIEWER_CRASHED_EXIT = 4


def die(msg):
    print(f"lean-review: {msg}", file=sys.stderr)
    sys.exit(1)


def parse_args(argv):
    ap = argparse.ArgumentParser(prog="lean-review", description=__doc__.split("\n\n")[0])
    ap.add_argument("pr", type=int, help="pull request number")
    ap.add_argument("--repo", help="owner/name (default: the current directory's GitHub repo)")
    ap.add_argument("--config", help="local .lean-review.toml to use instead of the one on the "
                                     "PR's base branch")
    ap.add_argument("--mode", choices=config.MODES, help="core (one PR review; default) or "
                                                          "scoreboard (stateful board + threads)")
    ap.add_argument("--profile", choices=config.PROFILES,
                    help="built-in profile: formal-conjectures (statements of open conjectures; "
                         "auto-selected when the base has FormalConjecturesUtil/) or default")
    ap.add_argument("--rubrics", help="comma-separated rubrics to run (default: the config's)")
    ap.add_argument("--full-checks", type=int, metavar="N",
                    help="most main statements given the full per-statement review (default: "
                         "the profile's; the rest get the cheaper variant review)")
    ap.add_argument("--reviewer", help="comma-separated subset of claude,codex,custom "
                                       "(default: every installed one of claude,codex)")
    ap.add_argument("--claude-model", default=reviewers.DEFAULT_MODELS["claude"])
    ap.add_argument("--codex-model", default=reviewers.DEFAULT_MODELS["codex"])
    ap.add_argument("--custom-cmd", help="command for --reviewer custom (prompt on stdin, "
                                         "answer on stdout)")
    ap.add_argument("--custom-model", default=reviewers.DEFAULT_MODELS["custom"],
                    help="model id passed via LEAN_REVIEW_MODEL for --reviewer custom")
    ap.add_argument("--custom-env", help="comma-separated env var names to forward to "
                                         "--custom-cmd (in addition to the clean-room env)")
    ap.add_argument("--no-mathlib", action="store_true", help="skip the Mathlib source checkout")
    ap.add_argument("--mathlib-dir", metavar="PATH",
                    help="reuse local --mathlib-dir if it matches the "
                         "lake-manifest.json version in the PR's base commit")
    ap.add_argument("--no-sources", action="store_true",
                    help="do not fetch the sources the PR cites (on by default in the "
                         "formal-conjectures profile)")
    ap.add_argument("--work-dir", metavar="PATH",
                    help="create the temporary workspace inside PATH instead of the system temp dir")
    ap.add_argument("--json-out", metavar="PATH",
                    help="write the structured review report as JSON to PATH")
    halting = ap.add_mutually_exclusive_group()
    halting.add_argument("--halt", action="store_true",
                         help="stop at the first rubric that blocks (default in scoreboard mode)")
    halting.add_argument("--no-halt", action="store_true",
                         help="run every rubric even after one blocks (default in core mode)")
    ap.add_argument("--rerun-all", action="store_true",
                    help="scoreboard mode: re-run every rubric, including ones green at this head")
    posting = ap.add_mutually_exclusive_group()
    posting.add_argument("--post", action="store_true", help="publish to the PR as your gh login")
    posting.add_argument("--post-unless-approved", action="store_true",
                         help="core mode: publish only if some rubric did not approve")
    ap.add_argument("--repost", action="store_true",
                    help="core mode: post even if you already posted a review of this head")
    ap.add_argument("--keep", action="store_true", help="keep the temporary workspace")
    return ap.parse_args(argv)


def pick_providers(arg, *, custom_cmd=None, custom_env=None):
    wanted = [p.strip() for p in arg.split(",") if p.strip()] if arg else list(reviewers.AUTO_PROVIDERS)
    unknown = set(wanted) - set(reviewers.PROVIDERS)
    if unknown:
        die(f"unknown reviewer(s): {', '.join(sorted(unknown))}")
    if custom_cmd and "custom" not in wanted:
        die("--custom-cmd requires --reviewer custom")
    if custom_env and "custom" not in wanted:
        die("--custom-env requires --reviewer custom")
    if "custom" in wanted and not custom_cmd:
        die("--reviewer custom requires --custom-cmd")
    have = list(reviewers.available()) + (["custom"] if custom_cmd else [])
    chosen = [p for p in wanted if p in have]
    if not chosen:
        die("no reviewer CLI found on PATH: install and log into `claude` (Claude Code) or `codex`"
            " (or pass --reviewer custom --custom-cmd …)")
    missing = [p for p in wanted if p not in have]
    if arg and missing:
        die(f"requested reviewer(s) not on PATH: {', '.join(missing)}")
    return chosen


def write_json_report(path, payload):
    """Write `payload` atomically as UTF-8 JSON to `path`, creating parent directories."""
    target = pathlib.Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    # Write the json first to a tmp file and then rename it to target.
    # This prevents another process from reading a half-written, unparseable JSON
    # while the file is still being written.
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_config(a, repo, base):
    try:
        if a.config:
            cfg = config.load_local(a.config, a.profile,
                                    detect=lambda: config.detect_profile(repo, base))
        else:
            cfg = config.load_remote(repo, base, a.profile, detect=True)
        if cfg.profile_source == "detected":
            print(f"note: {cfg.profile} layout detected; using --profile {cfg.profile} (pass "
                  "--profile default to opt out)", file=sys.stderr)
        if a.full_checks is not None:
            cfg.full_checks = a.full_checks
        if a.mode:
            cfg.mode = a.mode
        if a.rubrics:
            cfg.rubrics = [r.strip() for r in a.rubrics.split(",") if r.strip()]
        if a.no_mathlib:
            cfg.mathlib = False
        if a.no_sources:
            cfg.sources = False
        cfg.project = cfg.project or repo.split("/")[1]
        config.validate(cfg)
        for r in cfg.rubrics:
            cfg.rubric_text(r)
    except config.ConfigError as e:
        die(str(e))
    return cfg


def should_halt(a, cfg):
    """Core mode is a one-off review, so it runs every rubric unless told otherwise. Scoreboard
    mode stops at a block by default: a later run picks up the rest once the block is fixed."""
    if a.halt or a.no_halt:
        return a.halt
    return cfg.mode == "scoreboard"


def select_scoreboard_queue(units, state_map, head, rerun_all):
    """Rubrics to run this invocation: everything not green at `head`, except an adverse verdict
    already judged at this exact head with no new author reply (re-running it would only
    reproduce it), plus every rubric with a new contest."""
    queue = []
    for r in units:
        cf = state_map.get(r)
        s = state_of(cf, head)
        if rerun_all or has_new_contest(cf):
            queue.append(r)
        elif s == "green":
            continue
        elif s in ("blocking_request", "blocking_block") and cf.get("reviewed_sha") == head:
            continue
        else:
            queue.append(r)
    return queue


def publish_scoreboard(units, ws, state_map, ran, contested, overall, board_id):
    me = post.current_login()
    if not me:
        die("could not determine your GitHub login (`gh auth status`)")
    failures = []
    roots = [c for c in (post.gh_paginate(f"/repos/{ws.repo}/pulls/{ws.pr}/comments?per_page=100")
                         or []) if c.get("in_reply_to_id") is None]
    threads = post.review_thread_states(ws.repo, ws.pr)
    fallback = ws.changed[0] if ws.changed else ""
    for r in units:
        cf = state_map.get(r)
        if not cf:
            continue
        s = state_of(cf, ws.head)
        thread = cf.get("thread") or {}
        if posts_review_thread(s) and r in ran and fallback:
            path = state.pick_anchor(cf, fallback, set(ws.changed))
            post.upsert_thread(ws.repo, ws.pr, ws.head, cf, render.render_thread(cf, ws), path, me,
                               roots, failures, threads)
        elif s == "green" and thread.get("comment_id") and not thread.get("resolved"):
            post.resolve_thread(ws.repo, ws.pr, thread["comment_id"], threads)
            thread["resolved"] = True
        if r in contested and cf.get("author_replies"):
            root = max(cf["author_replies"], key=lambda x: x["id"])["root_id"]
            post.reply_in_thread(ws.repo, ws.pr, root, render.render_contest_reply(cf, ws.head),
                                 failures)
    body = render.render_scoreboard(units, state_map, ws, overall, state.compact(state_map))
    board_id = post.upsert_scoreboard(ws.repo, ws.pr, body, board_id, me, failures)
    if not board_id:
        failures.append("scoreboard")
    return failures, board_id


def publish_core(a, repo, ws, body, comments, overall):
    """Post the core review if asked to. Returns whether anything was posted."""
    if not (a.post or a.post_unless_approved):
        return False
    if a.post_unless_approved and overall == "approved":
        print("\nevery rubric approved; nothing posted (--post-unless-approved)", file=sys.stderr)
        return False
    me = post.current_login()
    if not me:
        die("could not determine your GitHub login (`gh auth status`)")
    prior = None if a.repost else post.find_own_review(repo, a.pr, ws.head, me)
    if prior is not None:
        print(f"\nnot posted: {me} already posted a lean-review review of this head: {prior} "
              "(pass --repost to post another)", file=sys.stderr)
        return False
    resp = post.post_review(repo, a.pr, ws.head, body, comments, [])
    if resp is None:
        die("posting the review failed")
    print(f"\nposted the review to {repo}#{a.pr} as {me}: {resp.get('html_url', '')}",
          file=sys.stderr)
    return True


def main(argv=None):
    a = parse_args(argv)
    for tool in ("git", "gh"):
        if not shutil.which(tool):
            die(f"`{tool}` not found on PATH")
    providers = pick_providers(a.reviewer, custom_cmd=a.custom_cmd, custom_env=a.custom_env)
    models = {"claude": a.claude_model, "codex": a.codex_model, "custom": a.custom_model}
    customData = None
    if "custom" in providers:
        try:
            customData = reviewers.custom_reviewer(a.custom_cmd, a.custom_env)
        except ValueError as e:
            die(str(e))
    repo = a.repo
    if not repo:
        r = subprocess.run(["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
                           text=True, capture_output=True)
        repo = r.stdout.strip() if r.returncode == 0 else ""
        if not repo:
            die("not inside a GitHub repository; pass --repo owner/name")
    reviewers.sweep_rev_homes()

    work_parent = None
    if a.work_dir:
        try:
            wp = pathlib.Path(a.work_dir).expanduser()
            wp.mkdir(parents=True, exist_ok=True)
            work_parent = str(wp)
        except OSError as e:
            die(f"could not create --work-dir {a.work_dir}: {e}")
    work = pathlib.Path(tempfile.mkdtemp(prefix="lean-review-", dir=work_parent))
    try:
        try:
            head, base = workspace.pr_refs(repo, a.pr)
        except (RuntimeError, ValueError, KeyError) as e:
            die(f"could not read PR #{a.pr} of {repo}: {e}")
        cfg = load_config(a, repo, base)
        if (a.post_unless_approved or a.repost) and cfg.mode == "scoreboard":
            die("--post-unless-approved and --repost apply to core mode only")
        print(f"reviewing {repo}#{a.pr} @ {head[:12]} — mode {cfg.mode}, reviewers "
              f"{', '.join(providers)}", file=sys.stderr)
        try:
            ws = workspace.build(repo, a.pr, work, mathlib=cfg.mathlib, ci_check=cfg.ci_check,
                                 sources=cfg.sources, mathlib_dir=a.mathlib_dir)
        except RuntimeError as e:
            die(str(e))
        if not cfg.source_root:
            name = repo.split("/")[1]
            cfg.source_root = name if (ws.root / name).is_dir() else "."
        log = lambda msg: print(msg, file=sys.stderr)
        if cfg.expand:
            ws.changed_decls = statements.changed_declarations(ws.root, ws.diff_text, ws.changed)
        units, targets = statements.expand_units(cfg, ws.changed_decls, log)
        if not units:
            print("lean-review: no selected rubric applies to this PR; nothing to review",
                  file=sys.stderr)
            if a.json_out:
                try:
                    write_json_report(a.json_out,
                                      render.render_json_report([], {}, ws, cfg, "none", targets={}))
                except OSError as e:
                    die(f"could not write --json-out {a.json_out}: {e}")
            return 0
        if targets:
            workspace.build_blind(ws, ws.changed_decls)
        context = workspace.base_context(ws, cfg.source_root)
        version = state.rubrics_version(cfg)
        digest = state.patch_digest(ws.diff_text)

        board_id, state_map, replies, contested = None, {}, {}, set()
        queue = list(units)
        if cfg.mode == "scoreboard":
            me = post.current_login()
            comments = post.gh_paginate(f"/repos/{repo}/issues/{a.pr}/comments?per_page=100") or []
            board_id, state_map = state.load_board(comments, me)
            thread_replies = state.thread_replies(
                post.gh_paginate(f"/repos/{repo}/pulls/{a.pr}/comments?per_page=100") or [])
            for r, reps in thread_replies.items():
                if r in state_map:
                    state_map[r]["author_replies"] = reps
            contested = {r for r in units if has_new_contest(state_map.get(r))}
            replies = {r: max(state_map[r]["author_replies"], key=lambda x: x["id"])["body"]
                       for r in contested}
            carried = state.carry_forward(state_map, ws.head, digest, version)
            if carried:
                print(f"carried approvals (patch unchanged): {', '.join(carried)}", file=sys.stderr)
            queue = select_scoreboard_queue(units, state_map, ws.head, a.rerun_all)

        try:
            ran, halted = engine.run_queue(cfg, ws, queue, providers, models, state_map, context,
                                           digest=digest, version=version, replies=replies,
                                           halt=should_halt(a, cfg), targets=targets,
                                           custom=customData)
        except engine.ProvidersDown as e:
            print(f"lean-review: {e}; nothing posted", file=sys.stderr)
            return PROVIDERS_DOWN_EXIT
        if ran and all(state_map[r]["verdict"] == "error" for r in ran):
            print("lean-review: no rubric produced a verdict; nothing posted", file=sys.stderr)
            return PROVIDERS_DOWN_EXIT
        for r in contested & set(ran):
            state_map[r]["last_reply_seen"] = newest_reply_id(state_map[r])

        overall = overall_label([state_of(state_map.get(r), ws.head) for r in units], halted)
        withheld = crashes_deciding(units, state_map, ws.head)
        if a.json_out:
            try:
                write_json_report(a.json_out, render.render_json_report(
                    units, state_map, ws, cfg, overall, halted=halted, targets=targets))
            except OSError as e:
                die(f"could not write --json-out {a.json_out}: {e}")
        if cfg.mode == "core":
            body, comments = render.render_core_review(units, state_map, ws, overall)
            print(body)
            for c in comments:
                print(f"\n--- inline {c['path']}:{c['line']}\n{c['body']}")
            posted = False if withheld else publish_core(a, repo, ws, body, comments, overall)
        else:
            print(render.render_scoreboard(units, state_map, ws, overall, {}))
            for r in units:
                cf = state_map.get(r)
                if cf and posts_review_thread(state_of(cf, ws.head)):
                    print("\n---\n" + render.render_thread(cf, ws))
            posted = a.post and not withheld
            if posted:
                failures, board_id = publish_scoreboard(units, ws, state_map, ran, contested,
                                                        overall, board_id)
                if failures:
                    die("publication incomplete: " + ", ".join(failures))
                print(f"\nposted the scoreboard to {repo}#{a.pr}: "
                      f"https://github.com/{repo}/pull/{a.pr}#issuecomment-{board_id}",
                      file=sys.stderr)
            elif not ran and not withheld:
                print("\nnothing to re-run at this head", file=sys.stderr)
        if withheld:
            # Last line, so a driving agent reads the cause from the tail of the log.
            kinds = {}
            for r in withheld:
                kinds.setdefault(state_map[r].get("error_kind") or "unknown_error", []).append(r)
            detail = "; ".join(f"{k}: {', '.join(rs)}" for k, rs in sorted(kinds.items()))
            print(f"\nreview withheld: the reviewer crashed on {len(withheld)} rubric(s) ({detail}) "
                  "and no other rubric requests changes, so the outcome would be decided by "
                  "crashes; nothing posted. Re-run to retry them.", file=sys.stderr)
            return REVIEWER_CRASHED_EXIT
        if not posted and not (a.post or a.post_unless_approved):
            print("\n(dry run: nothing posted; pass --post to publish)", file=sys.stderr)
        return 0
    finally:
        if a.keep:
            print(f"workspace kept at {work}", file=sys.stderr)
        else:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())

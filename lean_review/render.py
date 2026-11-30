"""Markdown for everything lean-review posts: the core-mode PR review and its inline comments, and
the scoreboard-mode board, per-rubric threads and contest replies."""

import datetime, json, re

from . import __version__
from .statements import junk_hints, unit_label
from .verdict import newest_reply_id, score, state_of

REVIEW_MARKER = "<!--lean-review:review-->"
BOARD_MARKER = "<!--lean-review:scoreboard-->"
REPLY_MARKER = "<!--lean-review:reply-->"
# A rubric, or one unit of an expanding rubric (`rubric:target`, see statements.expand_units).
RUBRIC_MARKER_RE = re.compile(r"<!--lean-review:rubric:([a-z][a-z0-9-]*(?::[^\s<>]+?)?)-->")
META_RE = re.compile(r"<!--lean-review:meta (.*?)-->", re.S)
CREDIT = "<sub>Make AI reviews like this with [lean-review](https://github.com/felixpernegger/lean-review).</sub>"

ICON = {"green": "✅", "stale": "♻️", "blocking_request": "🟡", "blocking_block": "⛔",
        "error": "⚠️", "absent": "▫️"}
WORD = {"green": "approved", "stale": "approved on an earlier commit",
        "blocking_request": "changes requested", "blocking_block": "blocked",
        "error": "error (no verdict)", "absent": "not run"}


def sanitize(text, limit=2000):
    """Model-derived text is untrusted: strip HTML comments so a prompt-injected reviewer cannot
    forge a lean-review marker, drop control characters, and cap the length."""
    if not text:
        return ""
    t = re.sub(r"<!--.*?(-->|$)", "", str(text), flags=re.S)
    t = "".join(ch for ch in t if ch == "\n" or ord(ch) >= 32)
    return t[:limit]


def meta_block(**payload):
    """Hidden machine-readable state, the last line of a body. `<` and `>` are escaped inside the
    JSON so model text it carries can never close the HTML comment early."""
    s = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    return "<!--lean-review:meta " + s.replace("<", "\\u003c").replace(">", "\\u003e") + "-->"


def _cell(text):
    return sanitize(text or "", 400).replace("\n", " ").replace("|", "\\|")


def _judge(cf):
    return f"`{cf.get('provider')}/{cf.get('model') or 'default'}`" if cf.get("provider") else "—"


def _score(cf, key):
    """A case file's 1–10 score as `n/10`, or `—`. Re-validated here because a board written by an
    older version (or a hand-edited state) may carry anything."""
    n = score(cf.get(key))
    return f"{n}/10" if n is not None else "—"


def _scores(cf):
    return f"{_score(cf, 'confidence')} | {_score(cf, 'importance')}"


def _loc(f):
    return sanitize((f.get("file") or "") + (f":{f['line']}" if f.get("line") else ""), 300)


def _finding_line(f):
    loc = _loc(f)
    return (f"- {('`' + loc + '` — ') if loc else ''}{sanitize(f.get('issue', ''))}"
            + (f" _Fix:_ {sanitize(f['fix'])}" if f.get("fix") else ""))


def _footer(ws):
    sub = [f"Reviewed head `{ws.head[:7]}`"]
    if ws.merge_base:
        sub.append(f"[diff](https://github.com/{ws.repo}/compare/{ws.merge_base}...{ws.head})")
    sub.append(f"lean-review {__version__}")
    return f"<sub>{' · '.join(sub)}</sub>\n\n{CREDIT}"


def diff_right_lines(diff_text):
    """{path: lines on the new side that a review comment can anchor to}: added and context lines
    of each hunk, which is what GitHub accepts for `side: RIGHT`."""
    out, path, line = {}, None, None
    for raw in diff_text.splitlines():
        if raw.startswith("diff --git "):
            path, line = None, None
        elif raw.startswith("+++ "):
            target = raw[4:].strip()
            path = target[2:] if target.startswith("b/") else None
        elif raw.startswith("@@ ") and path:
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", raw)
            line = int(m.group(1)) if m else None
        elif path and line is not None:
            if raw.startswith("+") or raw.startswith(" "):
                out.setdefault(path, set()).add(line)
                line += 1
            elif raw.startswith("\\"):
                continue
            elif not raw.startswith("-"):
                line = None
    return out


def _as_line(value):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return 0
    return n if n > 0 else 0


def render_core_review(rubrics, state_map, ws, overall):
    """The core-mode PR review: `(body, inline_comments)`. Findings whose line lies in the diff
    become inline comments; the rest are listed in the body."""
    anchorable = diff_right_lines(ws.diff_text)
    lines = [REVIEW_MARKER, f"## lean-review — {overall}", "",
             "| | rubric | verdict | confidence | importance | reviewer | summary |",
             "|---|---|---|---|---|---|---|"]
    comments, unanchored = [], []
    for r in rubrics:
        cf = state_map.get(r) or {}
        s = state_of(cf, ws.head)
        label = _cell(unit_label(r))
        lines.append(f"| {ICON[s]} | {label} | {WORD[s]} | {_scores(cf)} | {_judge(cf)} | "
                     f"{_cell(cf.get('summary'))} |")
        for f in cf.get("findings") or []:
            path, n = f.get("file") or "", _as_line(f.get("line"))
            if n and n in anchorable.get(path, ()):
                body = [f"**{label}** — {sanitize(f.get('issue', ''))}"]
                if f.get("fix"):
                    body.append(f"**Fix:** {sanitize(f['fix'])}")
                if f.get("evidence"):
                    body.append(f"<sub>Evidence: {sanitize(f['evidence'], 600)}</sub>")
                body.append(CREDIT)
                comments.append({"path": path, "line": n, "side": "RIGHT",
                                 "body": "\n\n".join(body)})
            else:
                unanchored.append((label, f))
    if unanchored:
        lines += ["", "### Findings outside the diff"]
        for r, f in unanchored:
            lines.append(_finding_line(f).replace("- ", f"- **{r}**: ", 1))
    if comments:
        lines += ["", f"{len(comments)} finding(s) are attached inline."]
    lines += ["", _footer(ws), "",
              meta_block(kind="review", head_sha=ws.head,
                         states={r: state_of(state_map.get(r), ws.head) for r in rubrics})]
    return "\n".join(lines), comments


def render_thread(cf, ws):
    """A blocking rubric's review-thread root. The marker maps a reply back to the rubric."""
    emoji = {"block": "⛔", "request_changes": "🟡"}
    v = cf.get("verdict", "error")
    lines = [f"<!--lean-review:rubric:{cf['rubric']}-->",
             f"### {emoji.get(v, '•')} {_cell(unit_label(cf['rubric']))} — {v}  {_judge(cf)}",
             f"confidence {_score(cf, 'confidence')} · importance {_score(cf, 'importance')}", "",
             sanitize(cf.get("summary", "")), ""]
    lines += [_finding_line(f) for f in cf.get("findings") or []]
    lines += ["", "Reply in this thread to contest a finding; the next `lean-review --mode "
              "scoreboard` run re-reviews **only** this rubric and answers here. To fix it, push a "
              "commit.", "", _footer(ws)]
    return "\n".join(lines)


def render_contest_reply(cf, head_sha):
    rubric = cf.get("rubric", "")
    if state_of(cf, head_sha) == "green":
        verdict = f"this clears the finding ✅ (approved on `{head_sha[:7]}`)."
    else:
        why = _cell(cf.get("summary")) or "the prior finding still holds"
        verdict = f"the finding stands — {why}"
    return (f"{REPLY_MARKER}\n**Re: your reply on `{_cell(unit_label(rubric))}`:** re-reviewed "
            f"on `{head_sha[:7]}`; "
            f"{verdict}\n\n<sub>{_judge(cf)} · answers replies through comment "
            f"{newest_reply_id(cf)}.</sub>\n\n{CREDIT}")


def render_scoreboard(rubrics, state_map, ws, overall, persisted):
    """The scoreboard comment; `persisted` is the compact state carried to the next run."""
    lines = [BOARD_MARKER, f"## lean-review — {overall}", "",
             "Each rubric is judged by an independent review agent.", "",
             "| | rubric | state | confidence | importance | reviewer | summary |",
             "|---|---|---|---|---|---|---|"]
    for r in rubrics:
        cf = state_map.get(r) or {}
        s = state_of(cf, ws.head)
        state = WORD[s]
        if s == "green" and cf.get("carried_from_sha"):
            state += f" (carried from `{cf['carried_from_sha'][:7]}`, patch unchanged)"
        thread = (cf.get("thread") or {}).get("url")
        if thread and s in ("blocking_request", "blocking_block"):
            state = f"[{state}]({thread})"
        lines.append(f"| {ICON[s]} | {_cell(unit_label(r))} | {state} | {_scores(cf)} | {_judge(cf)} | "
                     f"{_cell(cf.get('summary'))} |")
    lines += ["", _footer(ws), "",
              meta_block(kind="scoreboard", head_sha=ws.head,
                         ts=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                         state=persisted)]
    return "\n".join(lines)


def render_json_report(units, state_map, ws, cfg, overall, *, halted=None, targets=None):
    """Structured machine-readable review report for `--json-out`."""
    results = {}
    for u in units:
        cf = state_map.get(u) or {}
        entry = {
            "rubric": u,
            "label": unit_label(u),
            "verdict": cf.get("verdict") or "pending",
            "confidence": score(cf.get("confidence")),
            "importance": None if cf.get("verdict") == "approve" else score(cf.get("importance")),
            "provider": cf.get("provider"),
            "model": cf.get("model"),
            "duration_s": cf.get("duration_s"),
            "attempts": cf.get("attempts"),
            "error_kind": cf.get("error_kind"),
            "summary": cf.get("summary") or "",
            "findings": cf.get("findings") or [],
        }
        if targets and u in targets:
            entry["targets"] = [d.name for d in targets[u]]
        if cf.get("stages"):
            entry["stages"] = cf["stages"]
        results[u] = entry
    return {
        "schema_version": 1,
        "version": __version__,
        "repo": ws.repo,
        "pr": ws.pr,
        "head_sha": ws.head,
        "base_sha": ws.base,
        "merge_base_sha": ws.merge_base,
        "profile": cfg.profile or "default",
        "mode": cfg.mode,
        "overall": overall,
        "halted_at": halted,
        "units": list(units),
        "changed_declarations": [
            {
                "name": d.name,
                "short": d.short,
                "kind": d.kind,
                "path": d.path,
                "start": d.start,
                "end": d.end,
                "role": d.role,
                "status": d.status,
                "category": d.category,
                "question": d.question,
                "junk_hints": junk_hints(d.code),
            }
            for d in (ws.changed_decls or [])
        ],
        "sources": [
            {
                "kind": s.kind,
                "ident": s.ident,
                "url": s.url,
                "cited": s.cited,
                "files": list(s.files),
                "error": s.error,
            }
            for s in (ws.sources or [])
        ] if ws.sources is not None else [],
        "results": results,
    }

import pytest

from lean_review import cli, reviewers
from lean_review.config import Config

H = "h" * 40


def test_scoreboard_queue():
    cfg = Config(rubrics=["green", "stale", "judged", "contested", "errored", "new"])
    sm = {"green": {"verdict": "approve", "approved_sha": H},
          "stale": {"verdict": "approve", "approved_sha": "old"},
          "judged": {"verdict": "request_changes", "reviewed_sha": H},
          "contested": {"verdict": "request_changes", "reviewed_sha": H,
                        "author_replies": [{"id": 9}], "last_reply_seen": 3},
          "errored": {"verdict": "error", "reviewed_sha": H}}
    assert cli.select_scoreboard_queue(cfg.rubrics, sm, H, False) == ["stale", "contested", "errored", "new"]
    assert cli.select_scoreboard_queue(cfg.rubrics, sm, H, True) == cfg.rubrics


def test_halt_defaults_by_mode():
    def args(*argv):
        return cli.parse_args(["1", *argv])
    assert cli.should_halt(args(), Config(mode="core")) is False
    assert cli.should_halt(args(), Config(mode="scoreboard")) is True
    assert cli.should_halt(args("--halt"), Config(mode="core")) is True
    assert cli.should_halt(args("--no-halt"), Config(mode="scoreboard")) is False
    with pytest.raises(SystemExit):
        args("--halt", "--no-halt")


def test_pick_providers(monkeypatch):
    monkeypatch.setattr(reviewers, "available", lambda: ["claude"])
    assert cli.pick_providers(None) == ["claude"]
    assert cli.pick_providers("claude") == ["claude"]
    with pytest.raises(SystemExit):
        cli.pick_providers("codex")
    with pytest.raises(SystemExit):
        cli.pick_providers("deepseek")


def test_publish_core_conditions(monkeypatch, ws):
    from lean_review import post
    calls = []
    monkeypatch.setattr(post, "current_login", lambda: "me")
    monkeypatch.setattr(post, "post_review", lambda *a: calls.append(a) or {"html_url": "u"})
    monkeypatch.setattr(post, "find_own_review", lambda *a: None)
    args = lambda *argv: cli.parse_args(["7", *argv])
    assert cli.publish_core(args(), "o/r", ws, "B", [], "blocked") is False            # dry run
    assert cli.publish_core(args("--post-unless-approved"), "o/r", ws, "B", [], "approved") is False
    assert cli.publish_core(args("--post-unless-approved"), "o/r", ws, "B", [], "blocked") is True
    monkeypatch.setattr(post, "find_own_review", lambda *a: "u-earlier")
    assert cli.publish_core(args("--post"), "o/r", ws, "B", [], "blocked") is False   # duplicate
    assert cli.publish_core(args("--post", "--repost"), "o/r", ws, "B", [], "blocked") is True
    assert len(calls) == 2
    with pytest.raises(SystemExit):
        args("--post", "--post-unless-approved")


def test_profile_flags_and_detection(monkeypatch, capsys):
    from lean_review import config
    listing = {"FormalConjecturesUtil": [{"name": "Linters", "type": "dir"}]}
    monkeypatch.setattr(config, "_gh_contents", lambda repo, path, ref: listing.get(path))
    cfg = cli.load_config(cli.parse_args(["1", "--full-checks", "2"]), "o/formal-conjectures", "b")
    assert cfg.profile == "formal-conjectures" and cfg.full_checks == 2 and cfg.sources
    cfg = cli.load_config(cli.parse_args(["1", "--no-sources"]), "o/formal-conjectures", "b")
    assert cfg.profile == "formal-conjectures" and not cfg.sources
    assert "formal-conjectures layout detected" in capsys.readouterr().err
    cfg = cli.load_config(cli.parse_args(["1", "--profile", "default"]), "o/formal-conjectures", "b")
    assert cfg.profile == "default" and cfg.rubrics[0] == "correctness"
    with pytest.raises(SystemExit):
        cli.parse_args(["1", "--profile", "nope"])
    with pytest.raises(SystemExit):
        cli.load_config(cli.parse_args(["1", "--full-checks", "-1"]), "o/r", "b")


def test_pick_providers_custom(monkeypatch):
    import sys
    monkeypatch.setattr(reviewers, "available", lambda: ["claude"])
    assert cli.pick_providers(None) == ["claude"]  # custom is never auto-drawn
    assert cli.pick_providers("custom", custom_cmd=f"{sys.executable} -c pass") == ["custom"]
    assert cli.pick_providers("claude,custom", custom_cmd=f"{sys.executable} -c pass",
                              custom_env="FOO") == ["claude", "custom"]
    with pytest.raises(SystemExit):
        cli.pick_providers("custom")                                   # missing --custom-cmd
    with pytest.raises(SystemExit):
        cli.pick_providers("claude", custom_cmd=f"{sys.executable} -c pass")  # custom not selected
    with pytest.raises(SystemExit):
        cli.pick_providers(None, custom_cmd=f"{sys.executable} -c pass")      # custom not selected
    with pytest.raises(SystemExit):
        cli.pick_providers("claude", custom_env="FOO")                 # --custom-env without custom
    with pytest.raises(SystemExit):
        cli.pick_providers(None, custom_env="FOO")                     # --custom-env without custom


def test_cli_main_rejects_unusable_custom_settings(monkeypatch, capsys):
    import shutil, sys
    real_which = shutil.which
    monkeypatch.setattr(cli.shutil, "which", lambda t: sys.executable if t in ("git", "gh") else real_which(t))
    ok = f"{sys.executable} -c pass"
    # Each one stops the run before anything is fetched or any reviewer is started.
    for flags, message in (
            (["--custom-cmd", "no-such-binary-xyz-999"], "executable not found"),
            (["--custom-cmd", ok, "--custom-env", "1BAD"], "invalid environment variable name"),
            (["--custom-cmd", ok, "--custom-env", "FOO,HOME"], "cannot forward HOME"),
            (["--custom-cmd", ok, "--custom-env", "LEAN_REVIEW_STAGE"], "cannot forward LEAN_REVIEW_STAGE"),
    ):
        with pytest.raises(SystemExit):
            cli.main(["1", "--repo", "o/r", "--reviewer", "custom", *flags])
        assert message in capsys.readouterr().err


def test_cli_main_custom_reviewer_json_out_and_work_dir(tmp_path, monkeypatch):
    import json, shutil, sys
    from lean_review import config, workspace
    from test_statements import ERDOS, new_file_diff

    real_which = shutil.which
    # A tiny real subprocess reviewer that verifies env isolation and echoes valid marker JSON.
    wrapper = tmp_path / "fake_rev.py"
    wrapper.write_text(
        "import json, os, sys\n"
        "prompt = sys.stdin.read()\n"
        "assert 'GH_TOKEN' not in os.environ and 'GITHUB_TOKEN' not in os.environ\n"
        "assert os.environ.get('CUSTOM_ALLOW_VAR') == 'ok-val'\n"
        "assert os.environ.get('LEAN_REVIEW_MODEL') == 'test-model'\n"
        "marker = prompt.split('marker alone on a line:\\n\\n')[1].split('\\n')[0]\n"
        "stage = os.environ.get('LEAN_REVIEW_STAGE', '')\n"
        "if stage == 'literal-reading':\n"
        "    out = {'readings': [{'name': 'Erdos406.erdos_406', 'reading': 'LITERAL'}]}\n"
        "elif stage == 'independent-formalization':\n"
        "    out = {'spec': {'goal': 'G'}, 'lean': 'theorem erdos_406 : True := by sorry'}\n"
        "else:\n"
        "    out = {'verdict': 'block', 'confidence': 9, 'importance': 10, 'summary': 'bad',\n"
        "           'findings': [{'file': 'FC/406.lean', 'line': 1, 'issue': 'i', 'fix': 'f', 'evidence': 'e'}]}\n"
        "print(marker)\n"
        "print(json.dumps(out))\n"
    )

    monkeypatch.setenv("GH_TOKEN", "secret-gh-token")
    monkeypatch.setenv("GITHUB_TOKEN", "secret-github-token")
    monkeypatch.setenv("CUSTOM_ALLOW_VAR", "ok-val")
    monkeypatch.setattr(reviewers, "REV_HOME_BASE", str(tmp_path / "rev"))
    monkeypatch.setattr(cli.shutil, "which", lambda t: sys.executable if t in ("git", "gh") else real_which(t))
    monkeypatch.setattr(workspace, "pr_refs", lambda r, p: ("a" * 40, "b" * 40))
    monkeypatch.setattr(config, "_gh_contents", lambda *a: None)

    work_dir = tmp_path / "custom-work"
    seen_work = []

    def fake_build(repo, pr, work, **kw):
        seen_work.append((work, kw.get("mathlib_dir")))
        code = work / "code"
        (code / "FC").mkdir(parents=True)
        (code / "FC" / "406.lean").write_text(ERDOS)
        return workspace.Workspace(
            repo=repo, pr=pr, head="a" * 40, base="b" * 40, merge_base="m" * 40,
            root=code, diff_text=new_file_diff("FC/406.lean", ERDOS), changed=["FC/406.lean"],
            title="Add 406", description="body", sources=[])

    monkeypatch.setattr(workspace, "build", fake_build)
    json_out = tmp_path / "nested" / "report.json"
    rc = cli.main([
        "406", "--repo", "o/formal-conjectures", "--profile", "formal-conjectures",
        "--rubrics", "faithfulness", "--no-mathlib", "--no-sources",
        "--mathlib-dir", str(tmp_path / "mlib"),
        "--work-dir", str(work_dir),
        "--reviewer", "custom",
        "--custom-cmd", f"{sys.executable} {wrapper}",
        "--custom-model", "test-model",
        "--custom-env", "CUSTOM_ALLOW_VAR",
        "--json-out", str(json_out),
    ])
    assert rc == 0
    assert seen_work[0][0].parent == work_dir
    assert seen_work[0][1] == str(tmp_path / "mlib")
    assert work_dir.is_dir() and not seen_work[0][0].exists()  # temp subdir cleaned up
    data = json.loads(json_out.read_text(encoding="utf-8"))
    assert data["schema_version"] == 1 and data["overall"] == "blocked"
    assert data["units"] == ["faithfulness:erdos_406"]
    res = data["results"]["faithfulness:erdos_406"]
    assert res["verdict"] == "block" and res["confidence"] == 9 and res["importance"] == 10
    assert res["stages"]["literal-reading"]["readings"][0]["reading"] == "LITERAL"
    assert "erdos_406" in res["stages"]["independent-formalization"]["lean"]


def test_cli_main_writes_empty_json_when_no_units(tmp_path, monkeypatch):
    import json, shutil, sys
    from lean_review import config, workspace

    real_which = shutil.which
    monkeypatch.setattr(cli.shutil, "which", lambda t: sys.executable if t in ("git", "gh") else real_which(t))
    monkeypatch.setattr(workspace, "pr_refs", lambda r, p: ("a" * 40, "b" * 40))
    monkeypatch.setattr(config, "_gh_contents", lambda *a: None)

    def fake_build(repo, pr, work, **kw):
        code = work / "code"
        code.mkdir(parents=True)
        (code / "README.md").write_text("docs only\n")
        return workspace.Workspace(
            repo=repo, pr=pr, head="a" * 40, base="b" * 40, merge_base="m" * 40,
            root=code, diff_text="", changed=["README.md"], title="Docs", description="")

    monkeypatch.setattr(workspace, "build", fake_build)
    json_out = tmp_path / "empty.json"
    rc = cli.main([
        "12", "--repo", "o/formal-conjectures", "--profile", "formal-conjectures",
        "--rubrics", "faithfulness", "--no-mathlib", "--no-sources",
        "--reviewer", "custom", "--custom-cmd", f"{sys.executable} -c pass",
        "--json-out", str(json_out),
    ])
    assert rc == 0
    data = json.loads(json_out.read_text(encoding="utf-8"))
    assert data["overall"] == "none" and data["units"] == [] and data["results"] == {}


@pytest.mark.parametrize("second,rc", [("error", 4), ("request_changes", 0)])
def test_cli_main_withholds_a_review_decided_by_crashes(tmp_path, monkeypatch, capsys, second, rc):
    import shutil, sys
    from lean_review import config, engine, workspace

    real_which = shutil.which
    monkeypatch.setattr(cli.shutil, "which", lambda t: sys.executable if t in ("git", "gh") else real_which(t))
    # The run needs an installed reviewer to start, and the machine that runs the tests may have none.
    monkeypatch.setattr(reviewers, "available", lambda: ["claude"])
    monkeypatch.setattr(workspace, "pr_refs", lambda r, p: ("a" * 40, "b" * 40))
    monkeypatch.setattr(config, "_gh_contents", lambda *a: None)

    def fake_build(repo, pr, work, **kw):
        code = work / "code"
        code.mkdir(parents=True)
        return workspace.Workspace(
            repo=repo, pr=pr, head="a" * 40, base="b" * 40, merge_base="m" * 40,
            root=code, diff_text="", changed=["A.lean"], title="t", description="")

    def fake_queue(cfg, ws, queue, providers, models, state_map, context, **kw):
        state_map["proof-quality"] = {"rubric": "proof-quality", "verdict": "approve",
                                      "approved_sha": ws.head, "reviewed_sha": ws.head}
        state_map["naming"] = {"rubric": "naming", "verdict": second, "reviewed_sha": ws.head,
                               "error_kind": "tool_denied" if second == "error" else None,
                               "summary": "s", "findings": []}
        return list(queue), None

    posted = []
    monkeypatch.setattr(workspace, "build", fake_build)
    monkeypatch.setattr(engine, "run_queue", fake_queue)
    monkeypatch.setattr(cli, "publish_core", lambda *a: posted.append(a) or True)
    assert cli.main(["3", "--repo", "o/r", "--rubrics", "proof-quality,naming", "--no-mathlib",
                     "--no-sources", "--post"]) == rc
    err = capsys.readouterr().err.strip().splitlines()
    if second == "error":
        assert not posted
        assert err[-1].startswith("review withheld: the reviewer crashed on 1 rubric(s) "
                                  "(tool_denied: naming)")
    else:
        assert posted

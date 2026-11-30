from lean_review import workspace
from lean_review.sources import SOURCES_DIR, Source


def test_short_pr_has_no_cut_notices(ws):
    workspace.stage_complete(ws)
    ctx = workspace.base_context(ws, "Lib")
    assert not (ws.root / workspace.COMPLETE_DIR).exists()
    assert "## Diff\n```diff\n" in ctx and "characters" not in ctx


def test_long_diff_and_description_are_staged_and_announced(ws, monkeypatch):
    monkeypatch.setattr(workspace, "DIFF_PROMPT_LIMIT", 50)
    monkeypatch.setattr(workspace, "DESC_LIMIT", 5)
    workspace.stage_complete(ws)
    assert (ws.root / ws.complete_diff).read_text() == ws.diff_text
    assert (ws.root / ws.complete_description).read_text() == "# Add foo\n\nbody"
    ctx = workspace.base_context(ws, "Lib")
    assert f"only the first 50 of {len(ws.diff_text)} characters" in ctx
    assert f"`./{workspace.COMPLETE_DIR}/diff.patch`" in ctx
    assert "Only the first 5 of its 15 characters" in ctx
    assert f"`./{workspace.COMPLETE_DIR}/description.md`" in ctx
    # The notice is the runner's text, before the author's description.
    assert ctx.index("Only the first 5") < ctx.index("\n\n# Add")


def test_a_pr_path_of_the_same_name_is_left_alone(ws, monkeypatch):
    monkeypatch.setattr(workspace, "DIFF_PROMPT_LIMIT", 50)
    monkeypatch.setattr(workspace, "DESC_LIMIT", 5)
    (ws.root / workspace.COMPLETE_DIR).write_text("the PR's own file")
    workspace.stage_complete(ws)
    assert (ws.root / workspace.COMPLETE_DIR).read_text() == "the PR's own file"
    ctx = workspace.base_context(ws, "Lib")
    assert "Read the changed files for the rest." in ctx
    assert "do not report anything in the description as missing because of the cut" in ctx


def test_blind_checkouts(tmp_path):
    from lean_review import statements
    from test_statements import ERDOS, new_file_diff
    code = tmp_path / "code"
    (code / "FC").mkdir(parents=True)
    (code / "FC" / "406.lean").write_text(ERDOS)
    (code / "Other.lean").write_text("-- untouched\n")
    (code / ".lake" / "packages" / "mathlib").mkdir(parents=True)
    (code / ".lake" / "packages" / "mathlib" / "M.lean").write_text("/-- doc -/ def m := 1\n")
    (code / workspace.COMPLETE_DIR).mkdir()
    (code / workspace.COMPLETE_DIR / "description.md").write_text("secret prose")
    (code / SOURCES_DIR).mkdir()
    (code / SOURCES_DIR / "erdos-406.txt").write_text("the source's own wording")
    diff = new_file_diff("FC/406.lean", ERDOS)
    ws = workspace.Workspace(repo="o/r", pr=1, head="h", base="b", merge_base="b", root=code,
                             diff_text=diff, changed=["FC/406.lean"])
    decls = statements.changed_declarations(code, diff, ws.changed)
    workspace.build_blind(ws, decls)
    read = (ws.blind_read / "FC" / "406.lean").read_text()
    assert "Nat.digits 3 n ⊆ [0, 1]" in read and "finitely many" not in read
    assert "erdosproblems" not in read and "Copyright" not in read
    form = (ws.blind_formalize / "FC" / "406.lean").read_text()
    assert "Nat.digits" not in form and "finitely many" not in form
    assert form.count(workspace.REMOVED) == 2 and "erdosproblems.com/406" in form
    for blind in (ws.blind_read, ws.blind_formalize):
        assert not (blind / workspace.COMPLETE_DIR).exists()
        assert not (blind / SOURCES_DIR).exists()
        assert (blind / "Other.lean").read_text() == "-- untouched\n"
        assert (blind / ".lake" / "packages" / "mathlib" / "M.lean").is_file()
    # The originals, which the copies hard-link, are untouched.
    assert (code / "FC" / "406.lean").read_text() == ERDOS
    assert (code / workspace.COMPLETE_DIR / "description.md").read_text() == "secret prose"


def test_sources_note_in_the_shared_context(ws):
    assert SOURCES_DIR not in workspace.base_context(ws, "Lib")      # not looked for
    ws.sources = []
    assert "cites no source the runner can fetch" in workspace.base_context(ws, "Lib")
    ws.sources = [Source("erdos", "1", "F.lean", error="HTTP Error 404")]
    assert "could not fetch any of the sources" in workspace.base_context(ws, "Lib")
    ws.sources.append(Source("oeis", "A000045", "F.lean", files=[f"{SOURCES_DIR}/oeis.txt"]))
    ctx = workspace.base_context(ws, "Lib")
    assert f"`{SOURCES_DIR}/INDEX.md` lists them. Some could not be fetched" in ctx
    # The runner's note comes before the author's description.
    assert ctx.index(SOURCES_DIR) < ctx.index("PR description")


def _init_git_repo(path):
    import subprocess
    path.mkdir(parents=True)
    for cmd in (["git", "init", "-q"],
                ["git", "config", "user.email", "t@example.com"],
                ["git", "config", "user.name", "Test"]):
        subprocess.run(cmd, cwd=path, check=True)
    (path / "Mathlib.lean").write_text("def x := 1\n")
    (path / ".lake" / "build").mkdir(parents=True)
    (path / ".lake" / "build" / "big.olean").write_text("binary")
    subprocess.run(["git", "add", "Mathlib.lean"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, text=True,
                          capture_output=True, check=True).stdout.strip()


def test_reuse_mathlib_matches_rev_and_skips_git_and_lake(tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    src = tmp_path / "local-mathlib"
    rev = _init_git_repo(src)
    (src / "escape.lean").symlink_to(outside)

    dest = tmp_path / "checkout" / "mathlib"
    reused, got = workspace.reuse_mathlib(src, rev, dest)
    assert reused is True and got == rev
    assert (dest / "Mathlib.lean").read_text() == "def x := 1\n"
    assert not (dest / ".git").exists()
    assert not (dest / ".lake").exists()
    assert not (dest / "escape.lean").exists()  # escaping symlink removed

    # Wrong rev or missing directory refuses reuse cleanly.
    dest2 = tmp_path / "checkout2" / "mathlib"
    assert workspace.reuse_mathlib(src, "0" * 40, dest2) == (False, rev)
    assert not dest2.exists()
    assert workspace.reuse_mathlib(tmp_path / "missing", rev, dest2) == (False, "")


def test_build_reuses_local_mathlib_and_falls_back_on_mismatch(tmp_path, monkeypatch, capsys):
    src = tmp_path / "local-mathlib"
    rev = _init_git_repo(src)
    checkouts = []

    def fake_checkout(repo, sha, dest, auth=None):
        checkouts.append((repo, sha))
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "A.lean").write_text("def a := 1\n")

    monkeypatch.setattr(workspace, "pr_refs", lambda r, p: ("h" * 40, "b" * 40))
    monkeypatch.setattr(workspace, "merge_base_sha", lambda r, b, h: "m" * 40)
    monkeypatch.setattr(workspace, "github_auth_env", lambda r: {})
    monkeypatch.setattr(workspace.pr_diff, "git_diff", lambda *a, **k: ["A.lean"])
    monkeypatch.setattr(workspace, "gh_json", lambda *a: {"title": "T", "body": "B"})
    monkeypatch.setattr(workspace, "checkout", fake_checkout)
    monkeypatch.setattr(workspace, "ci_ok", lambda *a: True)

    monkeypatch.setattr(workspace, "mathlib_rev", lambda r, b: rev)
    ws = workspace.build("o/r", 1, tmp_path / "w1", mathlib=True, mathlib_dir=src)
    assert ws.mathlib is True
    assert checkouts == [("o/r", "h" * 40)]
    assert (ws.root / workspace.MATHLIB_PATH / "Mathlib.lean").is_file()
    assert "reusing Mathlib source" in capsys.readouterr().err

    checkouts.clear()
    monkeypatch.setattr(workspace, "mathlib_rev", lambda r, b: "9" * 40)
    ws2 = workspace.build("o/r", 1, tmp_path / "w2", mathlib=True, mathlib_dir=src)
    assert ws2.mathlib is True
    assert checkouts == [("o/r", "h" * 40), ("leanprover-community/mathlib4", "9" * 40)]
    assert "fetching from GitHub" in capsys.readouterr().err

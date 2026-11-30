import json, os, pathlib, types

import pytest

from lean_review import reviewers
from lean_review.config import Config

# The real version probe, before conftest's autouse fixture replaces it.
REAL_TTL_CHECK = reviewers.claude_honours_cache_ttl


def claude_stream(result):
    """A claude stream-json stdout ending in the given `result` event."""
    return "\n".join([json.dumps({"type": "system", "subtype": "init"}),
                      json.dumps({"type": "result", **result})]) + "\n"


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".credentials.json").write_text("{}")
    (home / ".claude" / "CLAUDE.md").write_text("personal")
    (home / ".codex").mkdir()
    (home / ".codex" / "auth.json").write_text("{}")
    (home / ".codex" / "AGENTS.md").write_text("personal")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(reviewers, "REV_HOME_BASE", str(tmp_path / "rev"))
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.setenv(k, "secret")
    for k in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.delenv(k, raising=False)
    return home


@pytest.mark.parametrize("provider,cred,personal", [
    ("claude", ".claude/.credentials.json", ".claude/CLAUDE.md"),
    ("codex", ".codex/auth.json", ".codex/AGENTS.md"),
])
def test_clean_room(fake_home, provider, cred, personal):
    env, home = reviewers.reviewer_env(provider)
    try:
        assert env["HOME"] == home and home != str(fake_home)
        assert os.path.exists(os.path.join(home, cred))
        assert not os.path.exists(os.path.join(home, personal))
        assert not {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GH_TOKEN", "GITHUB_TOKEN"} & set(env)
    finally:
        reviewers.cleanup_rev_home(home)
    assert not os.path.exists(home)


def test_cleanup_refuses_foreign_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(reviewers, "REV_HOME_BASE", str(tmp_path / "rev"))
    victim = tmp_path / "rev-important"
    victim.mkdir()
    reviewers.cleanup_rev_home(str(victim))
    assert victim.exists()


FORBIDDEN = {"Bash", "Write", "Edit", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch", "Task"}


def test_claude_has_no_shell(monkeypatch):
    calls = []
    monkeypatch.setattr(reviewers, "sh", lambda cmd, **kw: calls.append(cmd) or
                        type("R", (), {"returncode": 0, "stdout": claude_stream({"result": "x"}), "stderr": ""})())
    out = reviewers.run_claude("p", ".", "m", {})
    cmd = calls[0]
    tools = cmd[cmd.index("--tools") + 1:cmd.index("--allowedTools")]
    assert set(tools) == set(reviewers.REVIEW_TOOLS) and not FORBIDDEN & set(tools)
    assert out["text"] == "x"


def test_codex_read_only(monkeypatch):
    calls = []
    stdout = '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}\n'
    monkeypatch.setattr(reviewers, "sh", lambda cmd, **kw: calls.append(cmd) or
                        type("R", (), {"returncode": 0, "stdout": stdout, "stderr": ""})())
    assert reviewers.run_codex("p", ".", "", {})["text"] == "done"   # "" = no -m
    cmd = calls[0]
    assert cmd[cmd.index("-s") + 1] == "read-only" and "-m" not in cmd


def test_error_kind_ignores_model_prose():
    talk = {"returncode": 0, "text": "the handler returns 401 when not logged in"}
    assert reviewers.error_kind(talk) == "no_verdict"
    # Even when the CLI reports failure, the model's own text is not a diagnosis.
    failed = {"returncode": 1, "is_error": True, "text": "Not logged in · Please run /login"}
    assert reviewers.error_kind(failed) == "unknown_error"
    down = {"returncode": 1, "error_message": "Not logged in · Please run /login"}
    assert reviewers.error_kind(down) == "not_authenticated"
    quota = {"is_error": True, "error_message": "You've hit your session limit"}
    assert reviewers.error_kind(quota) == "quota_exhausted"
    assert reviewers.error_kind({"is_error": True, "error_status": 429}) == "rate_limited"


def _fake_sh(monkeypatch, stdout, returncode=0):
    calls = []
    monkeypatch.setattr(reviewers, "sh", lambda cmd, **kw: calls.append(cmd) or
                        type("R", (), {"returncode": returncode, "stdout": stdout, "stderr": ""})())
    return calls


def test_claude_error_result_is_not_review_text(monkeypatch):
    msg = ("API Error: 400 Claude Code 2.1.81 does not support this model; version 2.1.280 "
           "or newer is required. Run 'claude update'")
    _fake_sh(monkeypatch, claude_stream({"is_error": True, "result": msg}), returncode=1)
    res = reviewers.run_claude("p", ".", "m", {})
    assert res["text"] == "" and res["error_message"] == msg
    assert reviewers.error_kind(res) == "cli_outdated"
    assert "newer is required" in reviewers.failure_summary(res)
    assert reviewers.failure_summary({"returncode": 0, "text": "model prose"}) == ""
    codex = {"returncode": 1, "error_message": '{"detail":"The model requires a newer version of Codex."}'}
    assert reviewers.error_kind(codex) == "cli_outdated"


def test_claude_stream_without_result(monkeypatch):
    stdout = ('{"type":"assistant","message":{"content":[{"type":"text","text":"401"}]}}\n'
              "Error: something the CLI printed\n")
    _fake_sh(monkeypatch, stdout, returncode=1)
    res = reviewers.run_claude("p", ".", "m", {})
    assert res["text"] == "" and "no result event" in res["parse_error"]
    assert res["error_message"] == "Error: something the CLI printed"
    assert "raw_stdout" not in res


def _run_claude_capture(monkeypatch, honours_ttl):
    seen = {}
    monkeypatch.setattr(reviewers, "sh", lambda argv, **kw: seen.update(argv=list(argv), **kw) or
                        types.SimpleNamespace(returncode=0, stdout=claude_stream({"result": "x"}),
                                              stderr=""))
    monkeypatch.setattr(reviewers, "claude_honours_cache_ttl", lambda: honours_ttl)
    p = reviewers.build_prompt(Config(project="P"), "naming", "CTX", "MARKER")
    reviewers.run_claude(p, ".", "m", {"HOME": "/h"})
    return p, seen


def test_claude_input_marks_the_shared_prefix(monkeypatch):
    p, seen = _run_claude_capture(monkeypatch, True)
    argv = seen["argv"]
    assert argv[argv.index("--input-format") + 1] == "stream-json"
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    msg = json.loads(seen["stdin_text"])
    assert msg["type"] == "user" and msg["message"]["role"] == "user"
    first, second = msg["message"]["content"]
    assert first == {"type": "text", "text": p.shared, "cache_control": {"type": "ephemeral"}}
    assert second == {"type": "text", "text": p.rubric}
    # The breakpoint above carries no ttl, so Claude Code's own must be 5m as well.
    assert seen["env"] == {"HOME": "/h", "CLAUDE_CODE_PROMPT_CACHE_TTL": "5m"}


def test_an_older_claude_gets_one_uncached_block(monkeypatch):
    # A CLI that ignores the TTL pin keeps 1h breakpoints, and the API rejects ours before them.
    p, seen = _run_claude_capture(monkeypatch, False)
    assert json.loads(seen["stdin_text"])["message"]["content"] == [{"type": "text", "text": str(p)}]
    msg = json.loads(reviewers.claude_input("just text"))
    assert msg["message"]["content"] == [{"type": "text", "text": "just text"}]


def test_claude_version_check(monkeypatch):
    for out, rc, want in (("2.1.321 (Claude Code)\n", 0, True), ("2.1.242 (Claude Code)", 0, True),
                          ("2.1.241 (Claude Code)", 0, False), ("", 1, False), ("garbage", 0, False)):
        monkeypatch.setattr(reviewers.subprocess, "run",
                            lambda *a, **k: types.SimpleNamespace(returncode=rc, stdout=out))
        REAL_TTL_CHECK.cache_clear()
        assert REAL_TTL_CHECK() is want, out

    def missing(*a, **k):
        raise FileNotFoundError("claude")
    monkeypatch.setattr(reviewers.subprocess, "run", missing)
    REAL_TTL_CHECK.cache_clear()
    assert REAL_TTL_CHECK() is False
    REAL_TTL_CHECK.cache_clear()


def test_claude_attempts_share_one_empty_home(fake_home):
    env, home = reviewers.reviewer_env("claude")
    (pathlib.Path(home) / "leftover").write_text("x")
    env2, home2 = reviewers.reviewer_env("claude")   # cleanup skipped: the next attempt wipes it
    try:
        assert home2 == home and not (pathlib.Path(home) / "leftover").exists()
        assert os.stat(home).st_mode & 0o777 == 0o700
    finally:
        reviewers.cleanup_rev_home(home)
    _, codex1 = reviewers.reviewer_env("codex")
    _, codex2 = reviewers.reviewer_env("codex")
    assert codex1 != codex2
    reviewers.cleanup_rev_home(codex1), reviewers.cleanup_rev_home(codex2)


def test_codex_turn_failed_is_a_failure(monkeypatch):
    stdout = ('{"type":"item.completed","item":{"type":"agent_message","text":"VERDICT {}"}}\n'
              '{"type":"turn.failed","error":{"message":"stream disconnected"}}\n')
    _fake_sh(monkeypatch, stdout)
    res = reviewers.run_codex("p", ".", "", {})
    assert res["is_error"] and reviewers.cli_reports_failure(res)
    assert reviewers.failure_summary(res) == "stream disconnected"


def test_codex_sandbox_keeps_path_and_private_tmpdir(fake_home):
    env, home = reviewers.reviewer_env("codex")
    try:
        tmp = env["TMPDIR"]
        assert os.path.isdir(tmp) and tmp.startswith(home + os.sep)
        assert os.stat(tmp).st_mode & 0o777 == 0o700
        args = reviewers.codex_shell_environment_args(env)
        assert args[:2] == ["-c", "shell_environment_policy.inherit=none"]
        assert f"shell_environment_policy.set.PATH={json.dumps(env['PATH'])}" in args
        assert f"shell_environment_policy.set.TMPDIR={json.dumps(tmp)}" in args
        assert {a.split("=", 1)[0].rsplit(".", 1)[1] for a in args if ".set." in a} == {"PATH", "TMPDIR"}
    finally:
        reviewers.cleanup_rev_home(home)


def test_error_kind_reads_structured_cli_facts():
    assert reviewers.error_kind({"error_subtype": "error_max_turns"}) == "max_turns"
    assert reviewers.error_kind({"is_error": True, "error_subtype": "error_during_execution"}) \
        == "execution_error"
    assert reviewers.error_kind({"returncode": 0, "parse_error": "no result event"}) \
        == "unparseable_output"
    assert reviewers.error_kind({"returncode": 0, "is_error": True}) == "cli_error"
    assert reviewers.error_kind({"returncode": 0, "error_subtype": "success"}) == "no_verdict"


def test_claude_result_keeps_its_subtype(monkeypatch):
    monkeypatch.setattr(reviewers, "sh", lambda cmd, **kw: type("R", (), {
        "returncode": 0, "stderr": "",
        "stdout": claude_stream({"subtype": "error_max_turns", "is_error": True, "result": ""})})())
    res = reviewers.run_claude("p", ".", "m", {})
    assert res["text"] == "" and reviewers.error_kind(res) == "max_turns"


@pytest.mark.parametrize("provider,var,cred", [
    ("claude", "CLAUDE_CONFIG_DIR", ".credentials.json"),
    ("codex", "CODEX_HOME", "auth.json"),
])
def test_credential_follows_the_configured_dir(fake_home, tmp_path, monkeypatch, provider, var, cred):
    configured = tmp_path / "elsewhere"
    configured.mkdir()
    (configured / cred).write_text('{"configured": true}')
    monkeypatch.setenv(var, str(configured))
    env, home = reviewers.reviewer_env(provider)
    try:
        clean = pathlib.Path(env[var])
        assert env["HOME"] == home and str(clean).startswith(home + os.sep)
        assert (clean / cred).read_text() == '{"configured": true}'
    finally:
        reviewers.cleanup_rev_home(home)


def test_missing_configured_credential_falls_back_to_the_real_login(fake_home, tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(empty))
    env, home = reviewers.reviewer_env("claude")
    try:
        assert env["HOME"] == str(fake_home) and env["CLAUDE_CONFIG_DIR"] == str(empty)
    finally:
        reviewers.cleanup_rev_home(home)


def test_custom_clean_room_takes_nothing_from_the_operator(fake_home, monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:11434")
    env, home = reviewers.reviewer_env("custom")
    try:
        assert env["HOME"] == home and home != str(fake_home)
        # Only what every clean room has: no API key, no GitHub token, nothing forwarded.
        assert set(env) <= {"PATH", "HOME", "LANG", "CI", "USER", "LOGNAME"}
    finally:
        reviewers.cleanup_rev_home(home)
    assert not os.path.exists(home)


def test_custom_reviewer_reads_only_the_allowlisted_variables(monkeypatch):
    import sys
    cmd = f"{sys.executable} -c pass"
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:11434")
    monkeypatch.setenv("OTHER_SECRET", "do-not-forward")
    monkeypatch.delenv("UNSET_ALLOWLISTED", raising=False)
    custom = reviewers.custom_reviewer(cmd, "OLLAMA_HOST, UNSET_ALLOWLISTED")
    assert os.path.isabs(custom.cmd[0]) and custom.cmd[1:] == ("-c", "pass")
    assert custom.env == {"OLLAMA_HOST": "http://127.0.0.1:11434"}   # set and allowlisted, only
    assert reviewers.custom_reviewer(cmd).env == {}
    # The values are read once: a later change to the environment does not reach the reviewer.
    monkeypatch.setenv("OLLAMA_HOST", "changed")
    assert custom.env == {"OLLAMA_HOST": "http://127.0.0.1:11434"}
    with pytest.raises(ValueError):
        reviewers.custom_reviewer("definitely-nonexistent-lean-review-bin-xyz")
    with pytest.raises(ValueError):
        reviewers.custom_reviewer(cmd, "HOME")


def test_parse_custom_cmd_and_env_validation(tmp_path, monkeypatch):
    script = tmp_path / "my-rev.sh"
    script.write_text("#!/bin/sh\necho ok\n")
    script.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    argv = reviewers.parse_custom_cmd("./my-rev.sh --flag value")
    assert argv == (str(script.resolve()), "--flag", "value")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert reviewers.parse_custom_cmd("~/my-rev.sh") == (str(script.resolve()),)
    for bad_cmd in ("", "   ", "definitely-nonexistent-lean-review-bin-xyz", "echo 'unterminated"):
        with pytest.raises(ValueError):
            reviewers.parse_custom_cmd(bad_cmd)
    assert reviewers.parse_custom_env("FOO, BAR, FOO, ") == ("FOO", "BAR")
    assert reviewers.parse_custom_env("") == ()
    for bad_env in ("1BAD", "A=B", "A-B"):
        with pytest.raises(ValueError):
            reviewers.parse_custom_env(bad_env)


def test_a_bare_custom_command_is_pinned_to_the_file_found_at_startup(tmp_path, monkeypatch):
    # The command runs with cwd set to the PR checkout. With a relative or an empty entry in PATH,
    # looking a bare name up from there would find a file of that name that the PR ships.
    bin_dir, operator, checkout = tmp_path / "bin", tmp_path / "operator", tmp_path / "checkout"
    for d, who in ((bin_dir, "the operator's"), (checkout, "the PR's")):
        d.mkdir()
        (d / "my-rev").write_text(f'#!/bin/sh\necho "{who}"\n')
        (d / "my-rev").chmod(0o755)
    operator.mkdir()
    monkeypatch.chdir(operator)
    for path in (f".{os.pathsep}{bin_dir}", f"{os.pathsep}{bin_dir}"):
        monkeypatch.setenv("PATH", path)
        argv = reviewers.parse_custom_cmd("my-rev --flag")
        assert argv == (str(bin_dir / "my-rev"), "--flag")
        out = reviewers.run_custom("PROMPT", str(checkout), "", {"PATH": path}, cmd=argv)
        assert out["returncode"] == 0 and out["text"] == "the operator's\n"


def test_custom_env_cannot_name_what_lean_review_sets():
    # Otherwise `--custom-env HOME` would swap the throwaway HOME for the operator's real one.
    for reserved in ("PATH", "HOME", "LANG", "CI", "USER", "LOGNAME",
                     "LEAN_REVIEW_MODEL", "LEAN_REVIEW_UNIT", "LEAN_REVIEW_STAGE",
                     "LEAN_REVIEW_ANYTHING", "FOO, HOME"):
        with pytest.raises(ValueError, match="sets it itself"):
            reviewers.parse_custom_env(reserved)
    # Only those names: one that merely starts or ends like them is an ordinary variable.
    assert reviewers.parse_custom_env("HOMEBREW_PREFIX,MY_PATH,LEAN_PATH") == (
        "HOMEBREW_PREFIX", "MY_PATH", "LEAN_PATH")


def test_run_custom_passes_stdin_cwd_and_env_through(monkeypatch):
    seen = {}
    monkeypatch.setattr(reviewers, "sh", lambda cmd, **kw: seen.update(cmd=list(cmd), **kw) or
                        types.SimpleNamespace(returncode=0, stdout="VERDICT", stderr=""))
    env = {"HOME": "/h", "LEAN_REVIEW_MODEL": "from-the-engine"}
    out = reviewers.run_custom("PROMPT", "/work", "ignored", env, cmd=("python3", "rev.py"))
    assert seen["cmd"] == ["python3", "rev.py"]
    assert seen["cwd"] == "/work" and seen["stdin_text"] == "PROMPT"
    assert seen["env"] == env                  # as given: the engine decides what is in it
    assert out == {"returncode": 0, "text": "VERDICT", "raw_stderr": ""}

    monkeypatch.setattr(reviewers, "sh", lambda cmd, **kw:
                        types.SimpleNamespace(returncode=1, stdout="oops", stderr="boom"))
    fail = reviewers.run_custom("PROMPT", "/work", "", {"HOME": "/h"}, cmd=("python3", "rev.py"))
    assert fail["returncode"] == 1 and fail["raw_stdout"] == "oops" and fail["raw_stderr"] == "boom"


def test_the_custom_command_is_never_module_state():
    assert set(reviewers.RUNNERS) == set(reviewers.PROVIDERS)       # every reviewer has a runner
    assert not hasattr(reviewers, "CUSTOM_CMD") and not hasattr(reviewers, "CUSTOM_ENV")
    with pytest.raises(TypeError):
        reviewers.RUNNERS["custom"]("PROMPT", "/work", "", {})      # the command is required


def test_an_executable_named_custom_is_not_an_installed_reviewer(monkeypatch):
    # `custom` names a reviewer, not a CLI: it is usable only through --custom-cmd.
    monkeypatch.setattr(reviewers.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert reviewers.available() == ["claude", "codex"]


def test_claude_counts_refused_tool_calls(monkeypatch):
    stream = "\n".join([json.dumps({"type": "system", "subtype": "permission_denied",
                                    "message": "Bash(rm -rf /)"}),
                        json.dumps({"type": "result", "subtype": "success", "result": "no marker",
                                    "permission_denials": [{"tool_name": "Bash"}, {"tool_name": "Edit"}]})])
    monkeypatch.setattr(reviewers, "sh", lambda cmd, **kw: type("R", (), {
        "returncode": 0, "stderr": "", "stdout": stream + "\n"})())
    res = reviewers.run_claude("p", ".", "m", {})
    assert res["denied_calls"] == 2 and reviewers.error_kind(res) == "tool_denied"
    assert "rm -rf" not in json.dumps(res)          # the refused command is never kept
    monkeypatch.setattr(reviewers, "sh", lambda cmd, **kw: type("R", (), {
        "returncode": 0, "stderr": "", "stdout": claude_stream({"subtype": "success", "result": "x"})})())
    assert "denied_calls" not in reviewers.run_claude("p", ".", "m", {})

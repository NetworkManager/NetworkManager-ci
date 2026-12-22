import analysis
import bot
import gitlab_mr


def test_parse_commands():
    assert bot.parse_command("help") == {"cmd": "help"}
    # spelling variants must parse as the direct command, not fall into
    # the model router (a live 'analyse <test>' once did)
    assert bot.parse_command("analyse bond_active-backup_primary_set") == {
        "cmd": "analyze",
        "test": "bond_active-backup_primary_set",
        "mr": False,
        "instruction": None,
        "again": False,
    }
    assert bot.parse_command("analyzuj ipv6_x")["cmd"] == "analyze"
    assert bot.parse_command("analyzujte ipv6_x")["cmd"] == "analyze"
    assert bot.parse_command("?") == {"cmd": "help"}
    assert bot.parse_command("list") == {"cmd": "list"}
    assert bot.parse_command("Status") == {"cmd": "list"}
    assert bot.parse_command("analyze ipv6_multiple_default_routes_nexthop") == {
        "cmd": "analyze",
        "test": "ipv6_multiple_default_routes_nexthop",
        "mr": False,
        "instruction": None,
        "again": False,
    }
    assert bot.parse_command(
        "analyze and do MR for both_side_NM_libreswan_cs_host4"
    ) == {
        "cmd": "analyze",
        "test": "both_side_NM_libreswan_cs_host4",
        "mr": True,
        "instruction": None,
        "again": False,
    }
    assert bot.parse_command(
        "analyze and create a merge request for `pptp_passwd_file`"
    ) == {
        "cmd": "analyze",
        "test": "pptp_passwd_file",
        "mr": True,
        "instruction": None,
        "again": False,
    }
    assert bot.parse_command("analyze t_x focus on the DHCP part") == {
        "cmd": "analyze",
        "test": "t_x",
        "mr": False,
        "instruction": "focus on the DHCP part",
        "again": False,
    }
    assert bot.parse_command("analyze this again")["again"] is True
    assert bot.parse_command("make MR this") == {"cmd": "mr", "test": None}
    assert bot.parse_command("make MR for t_x") == {"cmd": "mr", "test": "t_x"}
    assert bot.parse_command("open a merge request for t_x") == {
        "cmd": "mr",
        "test": "t_x",
    }
    assert bot.parse_command("release this") == {"cmd": "release", "test": None}
    assert bot.parse_command("release t_x") == {"cmd": "release", "test": "t_x"}
    assert bot.parse_command("repro t_x") == {
        "cmd": "repro",
        "test": "t_x",
        "mr": False,
        "again": False,
    }
    assert bot.parse_command("reproduce ipv6_x") == {
        "cmd": "repro",
        "test": "ipv6_x",
        "mr": False,
        "again": False,
    }
    assert bot.parse_command("repro this") == {
        "cmd": "repro",
        "test": None,
        "mr": False,
        "again": False,
    }
    assert bot.parse_command("repro this again")["again"] is True
    assert bot.parse_command("repro and do MR for t_x") == {
        "cmd": "repro",
        "test": "t_x",
        "mr": True,
        "again": False,
    }
    assert bot.parse_command("`t_x` is solved") == {"cmd": "suppress", "test": "t_x"}
    assert bot.parse_command("t_x is solved") == {"cmd": "suppress", "test": "t_x"}
    assert bot.parse_command("suppress t_x") == {"cmd": "suppress", "test": "t_x"}
    assert bot.parse_command("unsuppress t_x") == {"cmd": "unsuppress", "test": "t_x"}
    assert bot.parse_command("good morning everyone") is None
    assert bot.parse_command("") is None


def test_action_to_command():
    assert bot.action_to_command(
        {"action": "analyze", "test": "t_x", "want_mr": True, "instruction": "look"}
    ) == {"cmd": "analyze", "test": "t_x", "mr": True, "instruction": "look"}
    assert bot.action_to_command({"action": "suppress", "test": "t_x"}) == {
        "cmd": "suppress",
        "test": "t_x",
    }
    assert bot.action_to_command({"action": "unsuppress", "test": "t_x"}) == {
        "cmd": "unsuppress",
        "test": "t_x",
    }
    assert bot.action_to_command({"action": "list"}) == {"cmd": "list"}
    assert bot.action_to_command({"action": "answer", "reply": "hi"}) == {
        "cmd": "answer",
        "reply": "hi",
    }
    assert bot.action_to_command({"action": "nonsense"}) is None


def test_run_tool_allows_git_reads_and_blocks_the_rest(tmp_path):
    repo = tmp_path
    (repo / "mapper.yaml").write_text("t_x: something\n")
    import subprocess

    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-qm", "x"],
        check=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "HOME": str(repo),
        },
    )
    out = analysis.run_tool(["git", "log", "--oneline"], str(repo))
    assert "x" in out
    out = analysis.run_tool(
        ["git", "grep", "-n", "t_x", "--", "mapper.yaml"], str(repo)
    )
    assert "t_x" in out

    for bad in (
        ["git", "push"],
        ["git", "commit", "-m", "x"],
        ["git", "config", "user.name"],
        ["git", "checkout", "main"],
        ["sh", "-c", "echo hi"],
        ["git", "log", "--exec=touch", "/tmp/pwned"],
        ["git", "log", "--output=/tmp/pwned"],
        [],
    ):
        try:
            analysis.run_tool(bad, str(repo))
            assert False, f"{bad} should be rejected"
        except analysis.AnalysisError:
            pass


def test_read_file_lines_limits_and_escape(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "file.txt").write_text("a\nb\nc\nd\n")
    out = analysis.read_file_lines("sub/file.txt", str(tmp_path), 2, 3)
    assert "2: b" in out and "3: c" in out and "1: a" not in out
    assert "of 4" in out  # the agent learns the file size
    out = analysis.read_file_lines("sub/file.txt", str(tmp_path))
    assert "use from=5" not in out  # whole file shown
    try:
        analysis.read_file_lines("../outside.txt", str(tmp_path))
        assert False, "escape should be rejected"
    except analysis.AnalysisError:
        pass
    try:
        analysis.read_file_lines("missing.txt", str(tmp_path))
        assert False, "missing file should be rejected"
    except analysis.AnalysisError:
        pass


def test_parse_json_block():
    assert analysis.parse_json_block('blah {"a": 1} blah') == {"a": 1}
    assert analysis.parse_json_block("no json") is None
    assert analysis.parse_json_block("[1,2]") is None


class FakeChat:
    """Fake triage.Client returning queued answers."""

    def __init__(self, answers, repo):
        self.answers = list(answers)
        self.repo = repo
        self.received = []
        self.last_prompt_tokens = 45213

    def chat(self, model, system, user):
        self.received.append(user)
        item = self.answers.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_agent_loop_uses_tools_and_finishes(tmp_path):
    answers = [
        '{"tool": "git", "argv": ["git", "log", "--oneline"]}',
        '{"tool": "read", "path": "mapper.yaml", "from": 1, "to": 5}',
        '{"root_cause": "bad gate", "category": "backport_or_gate", '
        '"confidence": "medium", "summary": "fix the gate", "evidence": ["line"], '
        '"proposed_fix": null, "next_step": "check"}',
    ]
    client = FakeChat(answers, str(tmp_path))
    progress_log = []
    result = analysis.agent_loop(
        client,
        "sys",
        "facts",
        "m",
        progress=lambda n, text: progress_log.append((n, text)),
    )
    assert result["root_cause"] == "bad gate"
    # the model saw the tool output of its first call
    assert "TOOL OUTPUT:" in client.received[1]
    assert len(client.received) == 3
    # both tool calls were reported with their command and output
    # the interleaved _context_ size reports do not disturb the step log
    steps = [(n, x) for n, x in progress_log if not x.startswith("_context")]
    assert steps[0][0] == 1 and "git log --oneline" in steps[0][1]
    assert steps[1][0] == 2 and "read mapper.yaml" in steps[1][1]
    assert any(x.startswith("_context: ") for _, x in progress_log)


def test_agent_loop_rejects_unknown_tool(tmp_path):
    answers = [
        '{"tool": "rm", "argv": ["rm", "-rf"]}',
        '{"root_cause": "ok", "category": "unknown", "confidence": "low", '
        '"summary": "x", "evidence": [], "proposed_fix": null, "next_step": "x"}',
    ]
    client = FakeChat(answers, str(tmp_path))
    analysis.agent_loop(client, "sys", "facts", "m")
    assert "unknown tool" in client.received[1]


def test_dispatch_runs_short_commands_inline():
    """Short commands must go through execute, not recurse into dispatch."""
    seen = []

    class Args:
        state_dir = "/tmp"

    reply = seen.append
    bot.CURRENT["thread"] = None
    bot.dispatch({"cmd": "help"}, Args(), "http://hook", reply)
    assert seen and "Commands" in seen[0]


def test_busy_line_shows_the_last_step():
    import time as time_mod

    class FakeThread:
        def is_alive(self):
            return True

    bot.CURRENT["thread"] = FakeThread()
    bot.CURRENT["desc"] = "`analyze` t_x"
    bot.CURRENT["started"] = time_mod.time() - 300
    bot.CURRENT["last_progress"] = {
        "text": ":mag: `git log --oneline -5 -- features/x.feature` ```abc\n```",
        "ts": time_mod.time() - 60,
    }
    try:
        line = bot._busy_line()
        assert "is running (started 5 min ago)" in line
        assert "Last step (1 min ago)" in line
        # the raw git call is humanized for `status`
        assert "checking the git history of the test files" in line
        assert "```" not in line  # the code block is stripped
    finally:
        bot.CURRENT["thread"] = None
        bot.CURRENT["last_progress"] = None


def test_dispatch_runs_long_commands_via_execute():
    """Long commands start a thread that must call execute - not dispatch
    again (a self-referencing dispatch made every job reply 'Busy' to
    itself and die without doing anything)."""
    called = []
    original = bot.execute
    bot.execute = lambda cmd, args, webhook, reply: called.append(cmd)
    try:

        class Args:
            state_dir = "/tmp"

        bot.CURRENT["thread"] = None
        cmd = {"cmd": "repro", "test": "t_x"}
        bot.dispatch(cmd, Args(), "http://hook", lambda text: None)
        bot.CURRENT["thread"].join(timeout=5)
    finally:
        bot.execute = original
    assert called == [cmd]


def test_stop_command_parsing():
    assert bot.parse_command("stop") == {"cmd": "stop"}
    assert bot.parse_command("stop.") == {"cmd": "stop"}
    assert bot.parse_command("<@U0CTFGFTWH5> stop") == {"cmd": "stop"}
    assert bot.parse_command("<@U0CTFGFTWH5> repro this") == {
        "cmd": "repro",
        "test": None,
        "mr": False,
        "again": False,
    }
    assert bot.parse_command("any progress?") == {"cmd": "list"}
    assert bot.parse_command("progress") == {"cmd": "list"}
    assert bot.parse_command("status?") == {"cmd": "list"}
    assert bot.parse_command("status") == {"cmd": "list"}
    assert bot.parse_command("list?") == {"cmd": "list"}
    assert bot.parse_command("jak to jde") == {"cmd": "list"}
    assert bot.parse_command("stopping everything") is None


def test_agent_loop_stops_between_rounds(tmp_path):
    answers = [
        '{"root_cause": "done", "category": "unknown", "confidence": "low", '
        '"summary": "s", "evidence": [], "proposed_fix": null, "next_step": "n"}'
    ]
    client = FakeChat(answers, str(tmp_path))
    calls = []

    def stop():
        calls.append(1)
        return len(calls) > 0  # stop immediately

    try:
        analysis.agent_loop(client, "sys", "facts", "m", stop=stop)
        assert False, "should have stopped"
    except analysis.Stopped as exc:
        assert "stopped" in str(exc)


def test_agent_loop_forces_an_answer_when_out_of_rounds(monkeypatch, tmp_path):
    monkeypatch.setattr(analysis, "MAX_ROUNDS", 1)
    answers = [
        '{"tool": "git", "argv": ["git", "log"]}',
        '{"root_cause": "forced", "category": "unknown", "confidence": "low", '
        '"summary": "s", "evidence": [], "proposed_fix": null, "next_step": "n"}',
    ]
    client = FakeChat(answers, str(tmp_path))
    result = analysis.agent_loop(client, "sys", "facts", "m")
    assert result["root_cause"] == "forced"
    # the last call told the model to stop investigating
    assert "used all your rounds" in client.received[1]
    assert "TOOL OUTPUT:" in client.received[1]


def test_compact_messages_keeps_only_recent_outputs_full():
    messages = [{"role": "user", "content": "FACTS: x"}]
    for i in range(12):
        messages.append(
            {
                "role": "user",
                "content": f"TOOL OUTPUT:\n{'x' * 900} {i}\n\nContinue investigating.",
            }
        )
    out = analysis.compact_messages(messages)
    tool_msgs = [m for m in out if m["content"].startswith("TOOL OUTPUT:")]
    full = [m for m in tool_msgs if "truncated" not in m["content"]]
    trimmed = [m for m in tool_msgs if "truncated" in m["content"]]
    assert len(full) == analysis.FULL_TOOL_OUTPUTS
    assert len(trimmed) == 12 - analysis.FULL_TOOL_OUTPUTS
    assert all(len(m["content"]) < 600 for m in trimmed)
    assert out[0]["content"] == "FACTS: x"


def test_apply_edit():
    content = "one\ntwo\nthree\n"
    assert gitlab_mr.apply_edit(content, "two", "TWO") == "one\nTWO\nthree\n"
    for old in ("four", "e"):
        try:
            gitlab_mr.apply_edit(content, old, "x")
            assert False, f"{old!r} should fail"
        except gitlab_mr.GitlabError:
            pass


def test_sanitize_branch_name():
    name = gitlab_mr.sanitize_branch_name("both_side_NM_libreswan_cs_host4")
    assert name.startswith("vb/watcher/both_side_NM_libreswan_cs_host4-")
    assert "/" not in name[len("vb/watcher/") :]
    long = "x" * 100
    assert len(gitlab_mr.sanitize_branch_name(long)) <= len("vb/watcher/") + 60 + 9


def test_format_result_mentions_fix_and_mr_error():
    result = {
        "test": "t",
        "category": "test_bug",
        "confidence": "medium",
        "root_cause": "wrong expectation",
        "evidence": ["line 1"],
        "proposed_fix": {
            "file": "features/x.feature",
            "old_text": "old",
            "new_text": "new",
        },
        "next_step": "review",
        "mr_error": "no GitLab token",
    }
    text = analysis.format_result(result)
    assert "features/x.feature" in text and "old" in text and "new" in text
    assert "no GitLab token" in text


def test_findings_summary_for_router(tmp_path, monkeypatch):
    """The router context builder - crashed with NameError on its first
    live use ('prefix' was never defined); it had no coverage at all."""
    import detect as detect_mod

    class Record:
        project_name = "main-rhel10.x"

        def __init__(self):
            self.fails_in_window = 1
            self.window_builds = 27

    class Finding:
        def __init__(self, test, failing):
            self.test = test
            self.currently_failing = failing
            self.max_streak = 3
            self.records = [Record()]
            self.primary = Record()

    class Detection:
        def __init__(self, findings, suppressed):
            self.findings = findings
            self.suppressed_hidden = suppressed

    monkeypatch.setattr(bot.collect, "collect", lambda source: {"statuses": []})
    monkeypatch.setattr(
        detect_mod,
        "detect",
        lambda statuses, seen, suppressed: Detection(
            [
                Finding("bond_active-backup_primary_set", True),
                Finding("ipv6_multiple_default_routes_nexthop", False),
            ],
            ["stable_mem_consumption2"],
        ),
    )
    args = type(
        "Args",
        (),
        {"source": str(tmp_path), "verify_tls": True, "state_dir": str(tmp_path)},
    )()
    summary = bot.findings_summary_for_router(args)
    assert "bond_active-backup_primary_set" in summary
    assert "streak 3" in summary
    assert "recurring" in summary
    assert "stable_mem_consumption2" in summary

    # nothing failing -> the note, not a crash
    monkeypatch.setattr(
        detect_mod,
        "detect",
        lambda statuses, seen, suppressed: Detection([], []),
    )
    assert "nothing failing" in bot.findings_summary_for_router(args)


def test_report_tool_validates_url_and_options(tmp_path, monkeypatch):
    """The report tool runs the nmci-testing skill's parser on CI report
    urls only, with a read-only flag whitelist."""
    # not a CI url -> refused without even touching the script
    out = analysis.report_tool_run("http://example.com/evil.html", [])
    assert "ERROR" in out
    out = analysis.report_tool_run("not-a-url", ["--quick"])
    assert "ERROR" in out
    # the c10s project reports live on the centos CI host
    out = analysis.report_tool_run(
        "https://jenkins-networkmanager.apps.ocp.cloud.ci.centos.org/job/x/artifact/y.html",
        [],
    )
    assert "ERROR" in out  # missing script on this box, but the URL is allowed
    # write-capable / unknown flags are not whitelisted
    out = analysis.report_tool_run(
        "https://desktop-ci.spice.lab.eng.brq2.redhat.com/job/x/artifact/y.html",
        ["--save-nm", "/tmp/evil"],
    )
    assert "not allowed" in out
    out = analysis.report_tool_run(
        "https://desktop-ci.spice.lab.eng.brq2.redhat.com/job/x/artifact/y.html",
        ["--nonsense"],
    )
    assert "not allowed" in out
    # missing script -> clear error, not a crash
    monkeypatch.setattr(analysis, "SKILL_SCRIPT", str(tmp_path / "missing.py"))
    out = analysis.report_tool_run(
        "https://desktop-ci.spice.lab.eng.brq2.redhat.com/job/x/artifact/y.html",
        ["--quick"],
    )
    assert "not installed" in out


def test_report_tool_runs_the_skill_script(tmp_path, monkeypatch):
    script = tmp_path / "analyze_fail_report.py"
    script.write_text("#!/usr/bin/env python3\nprint('sections ok')\n")
    monkeypatch.setattr(analysis, "SKILL_SCRIPT", str(script))
    calls = []

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        calls.append(argv)
        import types

        return types.SimpleNamespace(stdout="sections ok", stderr="", returncode=0)

    monkeypatch.setattr(analysis.subprocess, "run", fake_run)
    out = analysis.report_tool_run(
        "https://desktop-ci.spice.lab.eng.brq2.redhat.com/job/x/artifact/y.html",
        ["--list-sections", "--nm-section-regex", "Status Before Scenario"],
    )
    assert out == "sections ok"
    assert calls == [
        [
            analysis.sys.executable,
            str(script),
            "https://desktop-ci.spice.lab.eng.brq2.redhat.com/job/x/artifact/y.html",
            "--list-sections",
            "--nm-section-regex",
            "Status Before Scenario",
        ]
    ]


def test_passing_run_comparison(tmp_path, monkeypatch):
    """The analysis gets the newest PASSING build's per-test report so the
    model can diff it against the failing runs (timing vs state)."""
    import types

    class B:
        def __init__(self, id, failures, status):
            self.id, self.failures, self.status = id, failures, status

    cache = types.SimpleNamespace(
        builds=[
            B(2876, {"ipv6_x": {}}, "SUCCESS"),  # failing for our test
            B(2875, {"other": {}}, "SUCCESS"),  # passing, newest
            B(2874, {}, "UNSTABLE"),  # passing too, older
        ]
    )

    class Info:
        artifact_urls = {
            2876: (
                "https://desktop-ci.spice.lab.eng.brq2.redhat.com/job/"
                "thing/2876/artifact/artifacts/"
                "FAIL_report_NetworkManager-ci_Test0040_ipv6_x.html"
            )
        }

    args = types.SimpleNamespace(verify_tls=False)
    fetched = []

    def fake_fetch(url, verify_tls=False, timeout=120):
        fetched.append(url)
        if url.endswith("/artifact/artifacts/"):
            return '<a href="report_NetworkManager-ci_Test0040_ipv6_x.html">x</a>'
        return "<html>report</html>"

    monkeypatch.setattr(analysis.report_fetch, "fetch_html", fake_fetch)

    class FakeExcerpt:
        nm_version = "1.59.3"
        commands = "(1) exit 0 in 2s: nmcli device show bond0"
        journal = "<info> bond activated"

    monkeypatch.setattr(
        analysis.report_fetch, "make_excerpt", lambda html: FakeExcerpt()
    )

    p = analysis._passing_run(cache, Info(), "ipv6_x", args)
    # the newest build where the test passed is 2875
    assert p["build"] == 2875
    assert "Test0040_ipv6_x.html" in p["url"]
    assert "2875" in p["url"]
    assert p["nm_version"] == "1.59.3"
    # the listing was fetched first, then the report itself
    assert fetched[0].endswith("2875/artifact/artifacts/")
    assert fetched[1].endswith("Test0040_ipv6_x.html")

    # no passing build at all -> None, not a crash
    only_failing = types.SimpleNamespace(builds=[B(2876, {"ipv6_x": {}}, "SUCCESS")])
    assert analysis._passing_run(only_failing, Info(), "ipv6_x", args) is None

    # a broken listing -> None, not a crash
    def broken_fetch(url, verify_tls=False, timeout=120):
        raise analysis.report_fetch.FetchError("boom")

    monkeypatch.setattr(analysis.report_fetch, "fetch_html", broken_fetch)
    assert analysis._passing_run(cache, Info(), "ipv6_x", args) is None


def test_action_to_command_verify():
    assert bot.action_to_command({"action": "verify", "test": "t_x"}) == {
        "cmd": "verify",
        "test": "t_x",
        "attempts": None,
    }


def test_status_in_a_thread_reports_only_that_test(tmp_path, monkeypatch):
    """`status` inside a test's thread must summarize that one test -
    finding, reserved machine, last repro, last analysis - not the
    global findings list."""
    import detect as detect_mod
    import state as state_mod

    class Record:
        project_name = "main-rhel10.x"

        def __init__(self):
            self.fails_in_window = 1
            self.window_builds = 28

    class Finding:
        def __init__(self, test):
            self.test = test
            self.currently_failing = True
            self.max_streak = 2
            self.records = [Record()]
            self.primary = Record()

    class Detection:
        def __init__(self, findings):
            self.findings = findings
            self.suppressed_hidden = []

    monkeypatch.setattr(bot.collect, "collect", lambda source: {})
    monkeypatch.setattr(
        detect_mod,
        "detect",
        lambda statuses, seen, suppressed: Detection([Finding("bond_x")]),
    )
    st = state_mod.State(str(tmp_path / "state.json"))
    st.keep_reserved(
        "bond_x",
        {
            "host": "10.30.85.62",
            "request_id": "uuid-1",
            "round": "stress",
        },
    )
    st.keep_repro(
        "bond_x",
        {
            "attempts": 3,
            "reproduced": True,
            "host": "10.30.85.62",
            "compose": "RHEL-10.2-updates-20261216.1",
            "round": "stress",
        },
    )
    st.keep_analysis(
        "bond_x",
        {
            "category": "flaky",
            "confidence": "medium",
            "proposed_fix": {"file": "f", "old_text": "a", "new_text": "b"},
        },
    )
    st.save()
    import repro

    # no token / TF unreachable: the state-unknown wording, no API call
    monkeypatch.setattr(repro, "read_token", lambda *a, **kw: None)
    text = bot.test_status_text("bond_x", str(tmp_path), str(tmp_path))
    assert "streak 2" in text
    assert "main-rhel10.x" in text
    assert "machine reserved" in text and "10.30.85.62" in text
    assert "REPRODUCED after 3" in text and "under load" in text
    assert "a fix proposed" in text
    assert "`verify bond_x`" in text

    # without a fix the verify hint must NOT appear - there is nothing
    # to verify and the notes carry the upstream direction instead
    st.keep_analysis(
        "bond_x",
        {
            "category": "flaky",
            "confidence": "medium",
            "proposed_fix": None,
        },
    )
    st.save()
    text = bot.test_status_text("bond_x", str(tmp_path), str(tmp_path))
    assert "verify bond_x" not in text
    assert "no fix proposed" in text
    assert "upstream direction" in text

    # the request still runs = the machine is still held
    monkeypatch.setattr(repro, "read_token", lambda *a, **kw: "token")
    monkeypatch.setattr(
        repro, "tf_status", lambda token, request_id: {"state": "running"}
    )
    text = bot.test_status_text("bond_x", str(tmp_path), str(tmp_path))
    assert "machine STILL reserved" in text
    assert "release this" in text

    # the request finished = the machine is gone; the stale entry
    # self-heals so `analyze`/`release` don't trip on it
    monkeypatch.setattr(
        repro, "tf_status", lambda token, request_id: {"state": "complete"}
    )
    text = bot.test_status_text("bond_x", str(tmp_path), str(tmp_path))
    assert "machine NO LONGER reserved" in text
    st2 = state_mod.State(str(tmp_path / "state.json"))
    assert st2.get_reserved("bond_x") is None

    # a test the bot knows nothing about: not a crash, a clear note
    text = bot.test_status_text("other_test", str(tmp_path), str(tmp_path))
    assert "not in the current findings" in text


def test_format_result_leads_with_the_failing_pattern():
    """The pattern (where exactly it fails) is the first thing the
    analysis states - before any cause hypothesis."""
    result = {
        "test": "bond_x",
        "category": "flaky",
        "confidence": "medium",
        "pattern": (
            "after bond re-up the MAC poll expects the primary eth1 MAC "
            "but keeps seeing eth4's (12:61:...) for the whole 2s window; "
            "passing runs never show the switch"
        ),
        "root_cause": "slave activation order race",
        "evidence": [],
        "proposed_fix": None,
        "next_step": "verify",
    }
    text = analysis.format_result(result)
    header = text.splitlines()[0]
    assert "Analysis of `bond_x`" in header
    # the pattern comes before the root cause
    assert text.index("Failing pattern:") < text.index("Root cause:")
    assert "12:61" in text
    # answers without a pattern still render (older stored analyses)
    del result["pattern"]
    assert "Root cause" in analysis.format_result(result)


def test_humanize_step():
    """The raw tool calls make no sense to a human at a glance - `status`
    shows plain actions instead."""
    assert (
        bot._humanize_step(":mag: `git log --oneline -25 -- features/x`")
        == "checking the git history of the test files"
    )
    assert bot._humanize_step(":mag: `git grep -n foo -- mapper.yaml`") == (
        "searching the repository"
    )
    assert (
        bot._humanize_step(
            ":mag: `read features/scenarios/bond.feature lines 1300-1320`\n```...```"
        )
        == "reading features/scenarios/bond.feature"
    )
    assert (
        bot._humanize_step(
            ":mag: report: https://desktop-ci.spice.lab.eng.brq2.redhat.com/job/x/2875/artifact/artifacts/FAIL_report.html "
            "--nm --nm-filter hw-addr\n```241: <debug> ...\n… (30 lines)```"
        )
        == "extracting NM journal sections from the nightly report"
    )
    assert (
        bot._humanize_step(":mag: report: https://x --list-sections\n```...```")
        == "listing the nightly report sections"
    )
    assert (
        bot._humanize_step(":mag: ssh: journalctl -u NetworkManager | tail -50")
        == "on the machine: journalctl -u NetworkManager | tail -50"
    )
    # plain phase messages pass through
    assert (
        bot._humanize_step(":mag: gathering evidence for `bond_x`…")
        == ":mag: gathering evidence for `bond_x`…"
    )


def test_repo_root_sandbox(tmp_path, monkeypatch):
    """git/read accept "repo": nmci|nm|kernel; unknown repos and missing
    clones must fail with a clear error, not an escape."""
    assert analysis.repo_root(None, "/nmci") == "/nmci"
    assert analysis.repo_root("nmci", "/nmci") == "/nmci"
    monkeypatch.setitem(analysis.SOURCE_REPOS, "nm", str(tmp_path))
    assert analysis.repo_root("nm", "/nmci") == str(tmp_path)
    monkeypatch.setitem(analysis.SOURCE_REPOS, "kernel", "/nonexistent")
    try:
        analysis.repo_root("kernel", "/nmci")
        assert False, "should raise"
    except analysis.AnalysisError as exc:
        assert "not available" in str(exc)
    try:
        analysis.repo_root("gibberish", "/nmci")
        assert False, "should raise"
    except analysis.AnalysisError as exc:
        assert "unknown repo" in str(exc)


def test_agent_loop_reads_component_sources(tmp_path, monkeypatch):
    """The analysis can read NM/kernel sources - the bond race analysis
    needed bond_main.c and nm-device-bond.c, none of which exist in the
    NMCI checkout."""
    import os
    import subprocess as sp

    nm = tmp_path / "sources" / "NetworkManager"
    (nm / "src/core/devices").mkdir(parents=True)
    sp.run(["git", "init", "-q", str(nm)], check=True)
    (nm / "src" / "core" / "devices" / "nm-device-bond.c").write_text(
        "static void\ndetach_port(NMDevice *device)\n{\n\t/* restore the MAC */\n}\n"
    )
    sp.run(
        ["git", "-C", str(nm), "commit", "-q", "-am", "x", "--allow-empty"],
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
    )
    monkeypatch.setitem(analysis.SOURCE_REPOS, "nm", str(nm))
    monkeypatch.setitem(analysis.SOURCE_REPOS, "kernel", "/nonexistent")

    answers = [
        '{"tool": "read", "repo": "nm", "path": "src/core/devices/nm-device-bond.c", "from": 1, "to": 10}',
        '{"tool": "read", "repo": "kernel", "path": "drivers/net/bonding/bond_main.c"}',
        '{"tool": "git", "repo": "nm", "argv": ["git", "log", "--oneline"]}',
        '{"root_cause": "ok", "category": "unknown", "confidence": "low", '
        '"summary": "x", "evidence": [], "proposed_fix": null, "next_step": "x"}',
    ]
    client = FakeChat(answers, str(tmp_path))
    analysis.agent_loop(client, "sys", "facts", "m")
    # the NM source was read through the repo param
    assert "detach_port" in client.received[1]
    # the missing kernel clone is a clear error, not a crash or an escape
    assert "not available" in client.received[2]
    # git ran in the nm repo (its own history, not the nmci checkout)
    assert "x" in client.received[3]


def test_agent_loop_ask_tool(tmp_path):
    """The analysis can pause and ask the developer - the reply lands in
    the conversation and the loop continues with it."""
    answers = [
        '{"tool": "ask", "question": "Dig into kernel sources? (~5 min)"}',
        '{"root_cause": "ok", "category": "unknown", "confidence": "low", '
        '"summary": "x", "evidence": [], "proposed_fix": null, "next_step": "x"}',
    ]
    client = FakeChat(answers, str(tmp_path))
    asked = []

    def ask_fn(question):
        asked.append(question)
        return "jo klidne, koukni i na primary_reselect"

    analysis.agent_loop(client, "sys", "facts", "m", ask_fn=ask_fn)
    assert asked == ["Dig into kernel sources? (~5 min)"]
    # the developer's reply was fed back into the conversation
    assert "jo klidne" in client.received[1]

    # without ask_fn the model is told to continue autonomously
    client2 = FakeChat(list(answers), str(tmp_path))
    analysis.agent_loop(client2, "sys", "facts", "m")
    assert "not available" in client2.received[1]


def test_ask_lifecycle_consume_and_timeout():
    """The bot side: a thread reply answers a pending ask (and is NOT
    parsed as a command), a non-thread message does not."""
    import threading

    bot.CURRENT["ask"] = {"event": threading.Event(), "answer": None}
    try:
        # a thread reply is consumed as the answer
        consumed = bot.consume_ask_reply(
            {"thread_ts": "1234.5", "ts": "1234.6", "text": " ano pokracuj"}
        )
        assert consumed is True
        assert bot.CURRENT["ask"]["answer"] == "ano pokracuj"
        assert bot.CURRENT["ask"]["event"].is_set()

        bot.CURRENT["ask"] = {"event": threading.Event(), "answer": None}
        # a top-level channel message must not answer the pending ask
        consumed = bot.consume_ask_reply({"ts": "9999.9", "text": "unrelated"})
        assert consumed is False
        assert not bot.CURRENT["ask"]["event"].is_set()

        # no pending ask -> not consumed
        bot.CURRENT["ask"] = None
        assert bot.consume_ask_reply({"thread_ts": "1", "text": "x"}) is False
    finally:
        bot.CURRENT["ask"] = None


def test_make_ask_fn_timeout(monkeypatch):
    """No developer answer within the timeout -> the default is YES and
    the analysis continues autonomously."""
    monkeypatch.setattr(bot.threading.Event, "wait", lambda self, t: False)
    monkeypatch.setattr(bot, "ASK_TIMEOUT", 0)
    replies = []
    ask = bot.make_ask_fn(replies.append, stop=lambda: False)
    out = ask("question?")
    assert "no reply" in out and "YES" in out
    assert replies == [":thinking_face: question?"]
    assert bot.CURRENT["ask"] is None


def test_context_size_reported_to_progress(tmp_path):
    """The conversation size is visible: agent_loop reports it after
    every model call so `status` can show ~45k tokens."""
    steps = []
    answers = [
        '{"root_cause": "ok", "category": "unknown", "confidence": "low", '
        '"summary": "x", "evidence": [], "proposed_fix": null, "next_step": "x"}',
    ]
    client = FakeChat(answers, str(tmp_path))
    analysis.agent_loop(
        client,
        "sys",
        "facts",
        "m",
        progress=lambda n, text: steps.append(text),
    )
    ctx = [s for s in steps if s.startswith("_context: ")]
    assert ctx == ["_context: 45213_"]


def test_reset_context_tool(tmp_path):
    """When the conversation grows bloated, the model can reset it and
    carry only a summary - the old tool outputs are dropped, the
    investigation continues from the FACTS + summary."""
    answers = [
        '{"tool": "git", "argv": ["git", "log", "--oneline"]}',
        '{"tool": "reset_context", "keep": "kernel chain verified: bond_enslave adopts the first port MAC; fix candidate in detach_port()"}',
        '{"root_cause": "ok", "category": "unknown", "confidence": "low", '
        '"summary": "x", "evidence": [], "proposed_fix": null, "next_step": "x"}',
    ]
    client = FakeChat(answers, str(tmp_path))
    steps = []
    analysis.agent_loop(
        client,
        "sys",
        "FACTS: the original facts",
        "m",
        progress=lambda n, text: steps.append(text),
    )
    # the round after the reset carries the summary, not the old outputs
    assert "PREVIOUS INVESTIGATION" in client.received[2]
    assert "bond_enslave adopts the first port MAC" in client.received[2]
    assert "FACTS: the original facts" in client.received[2]
    # the raw git output from round 1 did not survive the reset
    assert "TOOL OUTPUT" not in client.received[2]
    assert any("context reset" in s for s in steps)

    # reset without a summary is refused, nothing is lost
    answers[1] = '{"tool": "reset_context"}'
    client2 = FakeChat(list(answers), str(tmp_path))
    analysis.agent_loop(client2, "sys", "FACTS: the original facts", "m")
    assert "needs" in client2.received[2]  # the error, not a reset
    assert "TOOL OUTPUT" in client2.received[2]  # conversation intact


def test_notes_compound_between_analyses(tmp_path):
    """The analysis distillate lands in a per-test notes file and the
    NEXT analysis of the same test starts from it (in the facts), not
    from scratch - notes, not raw context."""
    result = {
        "test": "bond_x",
        "category": "flaky",
        "confidence": "medium",
        "pattern": "bond keeps eth4's MAC after re-up",
        "root_cause": "port-attach-order race",
        "evidence": ["bond_main.c bond_enslave adopts first port MAC"],
        "proposed_fix": None,
        "next_step": "NM detach_port() restore",
        "notes": "verified in bond_main.c:2040; ruled out active_slave "
        "changes - MAC adoption precedes active-slave selection",
    }
    path = analysis.save_notes("bond_x", result, str(tmp_path))
    assert path.endswith("notes/bond_x.md")
    saved = open(path).read()
    assert "bond_enslave adopts first port MAC" in saved
    assert "bond_main.c:2040" in saved

    # a second analysis appends, both entries stay
    result2 = dict(result, category="nm_regression", notes="fix drafted")
    analysis.save_notes("bond_x", result2, str(tmp_path))
    saved2 = open(path).read()
    assert saved2.count("## 20") == 2

    # and the next analysis of the test sees them in its evidence
    monkeypatch = None
    prev = analysis.previous_notes(str(tmp_path), "bond_x")
    assert "bond_main.c:2040" in prev
    assert "fix drafted" in prev

    # no notes yet -> None, not a crash
    assert analysis.previous_notes(str(tmp_path), "other_test") is None


def test_parse_notes_command():
    assert bot.parse_command("notes bond_active-backup_primary_set") == {
        "cmd": "notes",
        "test": "bond_active-backup_primary_set",
    }
    assert bot.action_to_command({"action": "notes", "test": "t_x"}) == {
        "cmd": "notes",
        "test": "t_x",
    }


def test_pulse_text(tmp_path):
    """The periodic 5-minute pulse: a micro summary of the running job -
    step, context size, the model's latest note (its TODO trail)."""
    import threading
    import time as _time

    bot.CURRENT.update(
        {
            "desc": "`analyze` bond_x",
            "started": _time.time() - 23 * 60,
            "last_progress": {
                "text": ":mag: read drivers/x.c",
                "ts": _time.time() - 2 * 60,
            },
            "last_context": 45213,
            "last_note": {
                "text": "overeno: MAC adoptace v bond_enslave",
                "ts": _time.time() - 3 * 60,
            },
        }
    )
    try:
        text = bot.pulse_text()
        assert "23 min" in text
        assert "reading drivers/x.c (2 min ago)" in text
        assert "context ~45k tokens" in text
        assert ":memo: overeno: MAC adoptace v bond_enslave (3 min ago)" in text
        # nothing running -> no pulse
        bot.CURRENT["desc"] = ""
        bot.CURRENT["last_progress"] = {}
        bot.CURRENT["last_context"] = None
        bot.CURRENT["last_note"] = {}
        assert bot.pulse_text() == ""
    finally:
        bot.CURRENT.update(
            {
                "desc": "",
                "started": None,
                "last_progress": {},
                "last_context": None,
                "last_note": None,
            }
        )


def test_agent_loop_notes_reported_to_progress(tmp_path):
    """The model may attach a human-readable note to a tool call - the
    pulse shows it as the TODO/next-step trail."""
    answers = [
        '{"tool": "git", "argv": ["git", "log"], "note": "kontroluju historii bond.feature"}',
        '{"root_cause": "ok", "category": "unknown", "confidence": "low", '
        '"summary": "x", "evidence": [], "proposed_fix": null, "next_step": "x"}',
    ]
    client = FakeChat(answers, str(tmp_path))
    progress = []
    analysis.agent_loop(
        client,
        "sys",
        "facts",
        "m",
        progress=lambda n, text: progress.append(text),
    )
    notes = [p for p in progress if p.startswith("_note: ")]
    assert notes == ["_note: kontroluju historii bond.feature_"]


def test_repro_offer_after_analysis(tmp_path, monkeypatch):
    """After an analysis the bot asks 'reproduce it?' - yes starts the
    repro instantly, no dismisses the offer."""
    import state as state_mod

    st = state_mod.State(str(tmp_path / "state.json"))
    args = type("Args", (), {"state_dir": str(tmp_path)})()

    monkeypatch.setattr(bot, "_st", lambda a: st)
    replies = []
    bot._offer_repro_after_analysis("simwifi_x", args, replies.append)
    assert any("reproduce" in r.lower() for r in replies)
    assert st.get_offer("simwifi_x")["kind"] == "repro"

    # yes in the thread -> repro command
    monkeypatch.setattr(bot.thread_decision, "__defaults__", ())
    decision = bot.thread_decision("yes", "simwifi_x", args)
    assert decision == {
        "cmd": "repro",
        "test": "simwifi_x",
        "mr": False,
        "again": False,
    }

    # no -> dismissed, quiet reply
    st.keep_offer("simwifi_x", "repro")
    decision = bot.thread_decision("no", "simwifi_x", args)
    assert decision["cmd"] == "answer"
    assert st.get_offer("simwifi_x") is None

    # an expired offer (older than 24h) does not trigger anything
    st.keep_offer("simwifi_x", "repro", now=1.0)
    assert bot.thread_decision("yes", "simwifi_x", args) is None


def test_action_to_command_normalizes_it(tmp_path):
    """The router echoing 'it' as the test name must normalize to '' so
    the thread context fills the real test (a live 'reproduce it'
    became test='it' and failed with 'test it was not found')."""
    assert bot.action_to_command({"action": "repro", "test": "it"}) == {
        "cmd": "repro",
        "test": "",
        "mr": False,
    }
    assert bot.action_to_command({"action": "analyze", "test": "this"}) == {
        "cmd": "analyze",
        "test": "",
        "mr": False,
        "instruction": None,
    }
    # real test names pass through untouched
    assert (
        bot.action_to_command({"action": "repro", "test": "bond_x"})["test"] == "bond_x"
    )


import json


def test_running_state_survives_for_restart_checks(tmp_path, monkeypatch):
    """A restart must not silently eat a running job: the job state
    lives on disk, and the bot announces the loss on startup."""
    running = tmp_path / "running.json"
    monkeypatch.setattr(bot, "RUNNING_FILE", str(running))

    bot._write_running("`repro` simwifi_x", "simwifi_x")
    info = json.load(open(running))
    assert info["desc"] == "`repro` simwifi_x"

    # the startup notice posts to the channel and clears the state
    sent = []
    monkeypatch.setattr(
        bot.notify, "send", lambda hook, text, thread_ts=None: sent.append(text)
    )
    bot._running_on_start(None, "hook")
    assert any("was running - that job was lost" in s for s in sent)
    assert "repro simwifi_x" in sent[0]
    assert json.load(open(running))["desc"] == ""

    # a clean state posts nothing
    bot._running_on_start(None, "hook")
    assert len(sent) == 1

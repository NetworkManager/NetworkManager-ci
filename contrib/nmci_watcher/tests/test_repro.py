import json

import bot
import repro


def bot_action(action):
    return bot.action_to_command(action)


def test_thread_decision(tmp_path, monkeypatch):
    import state

    st = state.State(str(tmp_path / "state.json"))
    st.keep_reserved("t_x", {"host": "192.0.2.44", "request_id": "abc"})
    st.save()
    args = type("Args", (), {"state_dir": str(tmp_path)})()

    assert bot.thread_decision("yes", "t_x", args) == {
        "cmd": "analyze",
        "test": "t_x",
        "mr": False,
        "instruction": None,
    }
    assert bot.thread_decision("go ahead!", "t_x", args)["cmd"] == "analyze"
    assert bot.thread_decision("nope", "t_x", args) == {
        "cmd": "release",
        "test": "t_x",
    }
    assert bot.thread_decision("ne", "t_x", args) == {"cmd": "release", "test": "t_x"}
    # no machine reserved -> no shortcut
    assert bot.thread_decision("yes", "t_other", args) is None
    assert bot.thread_decision("what is this", "t_x", args) is None


def test_action_to_command_mr():
    assert bot_action({"action": "mr", "test": "t_x"}) == {"cmd": "mr", "test": "t_x"}


def test_thread_decision_prefers_the_mr_offer(tmp_path):
    import state

    st = state.State(str(tmp_path / "state.json"))
    st.keep_analysis(
        "t_x",
        {"proposed_fix": {"file": "f", "old_text": "a", "new_text": "b"}},
    )
    st.keep_reserved("t_x", {"host": "192.0.2.44", "request_id": "abc"})
    st.save()
    args = type("Args", (), {"state_dir": str(tmp_path)})()
    # a fix is waiting: yes means make the MR, not analyze
    assert bot.thread_decision("yes", "t_x", args) == {"cmd": "mr", "test": "t_x"}
    # 'no' is not a release here either (the machine message still names it)
    assert bot.thread_decision("what is this", "t_x", args) is None


def test_make_mr_from_last_analysis(tmp_path, monkeypatch):
    import state

    st = state.State(str(tmp_path / "state.json"))
    st.keep_analysis(
        "t_x",
        {
            "proposed_fix": {"file": "f", "old_text": "a", "new_text": "b"},
            "summary": "fix it",
            "root_cause": "bad gate",
            "category": "backport_or_gate",
            "confidence": "medium",
            "evidence": [],
            "next_step": "review",
        },
    )
    st.save()
    args = type("Args", (), {"state_dir": str(tmp_path), "repo": "/tmp/repo"})

    import analysis as analysis_mod

    monkeypatch.setattr(
        analysis_mod, "create_merge_request", lambda test, result, args: "http://mr/1"
    )
    assert analysis_mod.make_mr_from_last_analysis("t_x", args) == "http://mr/1"
    # the stored analysis is kept (with the mr url) for the same-day reuse
    stored = state.State(str(tmp_path / "state.json")).get_analysis("t_x")
    assert stored["mr_url"] == "http://mr/1"
    try:
        analysis_mod.make_mr_from_last_analysis("t_x", args)
        assert False, "should raise"
    except analysis_mod.AnalysisError:
        pass


def test_action_to_command_release():
    assert bot_action({"action": "release", "test": "t_x"}) == {
        "cmd": "release",
        "test": "t_x",
    }


def test_action_to_command_repro():
    assert bot_action({"action": "repro", "test": "t_x"}) == {
        "cmd": "repro",
        "test": "t_x",
        "mr": False,
    }
    assert bot_action({"action": "repro", "test": "t_x", "want_mr": True}) == {
        "cmd": "repro",
        "test": "t_x",
        "mr": True,
    }


def test_job_params_from_beaker_xml(monkeypatch):
    xml = """
    <recipe>
      <distroRequires>
        <and><distro name op="=" value="RHEL-10.2-updates-20261216.1"/></and>
      </distroRequires>
      <task name="/desktop/ci/harness">
        <params>
          <param name="NM_COPR" value="https://copr-be.cloud.fedoraproject.org/results/networkmanager/NetworkManager-main-debug/centos-stream-10-x86_64/"/>
        </params>
      </task>
    </recipe>
    """

    def fake_run(argv, timeout=120, env=None):
        return 0, xml

    monkeypatch.setattr(repro, "run_cmd", fake_run)
    params = repro.job_params("1200657777")
    assert params["compose"] == "RHEL-10.2-updates-20261216.1"
    assert "NetworkManager-main-debug" in params["nm_copr"]


def test_find_latest_failure_walks_cache(tmp_path):
    import collect

    (tmp_path / "cache").mkdir()
    doc = {
        "py/tuple": [
            [
                {
                    "py/object": "__main__.Build",
                    "id": 2866,
                    "status": "UNSTABLE",
                    "description": "job https://beaker.engineering.redhat.com/jobs/1200657777 done",
                    "failures": {"ipv6_x": {}},
                },
                {
                    "py/object": "__main__.Build",
                    "id": 2867,
                    "status": "SUCCESS",
                    "failures": {},
                },
            ]
        ]
    }
    (tmp_path / "cache" / "p1-builds.json").write_text(json.dumps(doc))
    (tmp_path / "conf.js").write_text(
        'var projects = [\n  {\n    project:"p1",\n    name:"p-one",\n    os:"RedHat CI",\n  },\n];\n'
    )
    source = collect.Source(str(tmp_path))
    failure = repro.find_latest_failure("ipv6_x", source)
    assert failure == {
        "project": "p1",
        "project_name": "p-one",
        "build_id": 2866,
        "beaker_job": "1200657777",
    }


def test_tf_request_parses_uuid(monkeypatch, tmp_path):
    pub = tmp_path / "id_ed25519.pub"
    pub.write_text("ssh-ed25519 AAAAfake nmci-watcher\n")
    monkeypatch.setattr(repro, "BOT_KEY_PUB", str(pub))

    def fake_run(argv, timeout=120, env=None):
        assert "--reserve" in argv
        assert "--no-wait" in argv
        assert str(pub) in argv  # --ssh-public-key
        assert argv[argv.index("--plan") + 1] == "watcher-repro"
        # the plan reads the env vars on the guest (lowercase names,
        # values must not contain spaces - the CLI splits on them)
        assert "nmci_repro_test=ipv6_x" in argv
        assert "nmci_nm_copr=https://copr.example/x86_64/" in argv
        for item in argv:
            if item.startswith("nmci_"):
                assert " " not in item.split("=", 1)[1]
        return (
            0,
            "everything fine\nAPI request id: c1c1c1c1-2222-3333-4444-555555555555\n",
        )

    monkeypatch.setattr(repro, "run_cmd", fake_run)
    assert (
        repro.tf_request(
            "token",
            "RHEL-10.2-updates-20261216.1",
            "ipv6_x",
            nm_copr="https://copr.example/x86_64/",
        )
        == "c1c1c1c1-2222-3333-4444-555555555555"
    )


def test_tf_request_without_copr_passes_no_copr_env(monkeypatch, tmp_path):
    monkeypatch.setattr(repro, "BOT_KEY_PUB", "/nonexistent")

    def fake_run(argv, timeout=120, env=None):
        assert not [a for a in argv if a.startswith("nmci_nm_copr")]
        assert "nmci_repro_test=t_x" in argv
        return 0, "API request id: c1c1c1c1-2222-3333-4444-555555555555\n"

    monkeypatch.setattr(repro, "run_cmd", fake_run)
    assert repro.tf_request("token", "RHEL-10.2", "t_x") == (
        "c1c1c1c1-2222-3333-4444-555555555555"
    )


def test_tf_request_cancels_when_cli_fails_after_submit(monkeypatch):
    calls = []

    def fake_run(argv, timeout=120, env=None):
        calls.append(argv)
        return 1, "blah request id: c1c1c1c1-2222-3333-4444-555555555555 boom"

    monkeypatch.setattr(repro, "run_cmd", fake_run)
    try:
        repro.tf_request("token", "RHEL-10.2", "t_x")
        assert False, "should raise"
    except repro.ReproError as exc:
        assert "cancelled" in str(exc)
    # the second call was the cancel with the request id as an argument
    assert calls[1][-1] == "c1c1c1c1-2222-3333-4444-555555555555"


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


def test_tf_status_parses_state_host_and_stage(monkeypatch):
    import requests as requests_lib

    body = {
        "state": "running",
        "environments_provisioned": [{"guests": [{"hostname": "192.0.2.44"}]}],
        "run": {"stages": {"pipeline": [{"stage": "testing", "status": "running"}]}},
        "notes": [],
    }

    def fake_get(url, headers=None, timeout=None):
        assert url.endswith("/requests/abc")
        return FakeResponse(body)

    monkeypatch.setattr(requests_lib, "get", fake_get)
    status = repro.tf_status("token", "abc")
    assert status["state"] == "running"
    assert status["host"] == "192.0.2.44"
    assert status["stage"] == "pipeline/testing"


def test_tf_guest_from_log(monkeypatch):
    log = """
    [14:42] provisioning guest 10.30.85.62
    [14:53] duration deadline: 356400 seconds
    [14:53] execute task #2: default-1 on default-0
    """
    monkeypatch.setattr(repro, "tf_pipeline_log", lambda request_id: log)
    assert repro.tf_guest_from_log("abc") == "10.30.85.62"
    monkeypatch.setattr(repro, "tf_pipeline_log", lambda request_id: "nothing here")
    assert repro.tf_guest_from_log("abc") is None


def test_resolve_compose(monkeypatch):
    monkeypatch.setattr(
        repro,
        "tf_composes",
        lambda token: [
            "RHEL-10.2-updates-20261203.0",
            "RHEL-10.2-updates-20261212.1",
            "RHEL-10.2-updates-20261212.1-image-mode",
            "RHEL-10.2-rc-baseline",
            "RHEL-10.3-20261101.2",
        ],
    )
    # exact match wins
    assert (
        repro.resolve_compose("t", "RHEL-10.2-updates-20261212.1")
        == "RHEL-10.2-updates-20261212.1"
    )
    # nightly compose newer than anything in TF -> newest same-stream one
    assert (
        repro.resolve_compose("t", "RHEL-10.2-updates-20261216.1")
        == "RHEL-10.2-updates-20261212.1"
    )
    # plain compose falls back too
    assert (
        repro.resolve_compose("t", "RHEL-10.2-20261216.1")
        == "RHEL-10.2-updates-20261212.1"
    )
    # nothing remotely similar -> keep the original (the API error will say it)
    assert repro.resolve_compose("t", "RHEL-8.0-19900101.1") == "RHEL-8.0-19900101.1"


def test_read_token_from_file(tmp_path, monkeypatch):
    monkeypatch.delenv("TESTING_FARM_API_TOKEN", raising=False)
    path = tmp_path / "token"
    path.write_text("  abc123 \n")
    assert repro.read_token(str(path)) == "abc123"
    assert repro.read_token(str(tmp_path / "missing")) is None
    monkeypatch.setenv("TESTING_FARM_API_TOKEN", "envtok")
    assert repro.read_token() == "envtok"


# ---------------------------------------------------------------------------
# provisioning flow: everything below runs repro_test() end to end against
# fakes (no network, no real Testing Farm) - these guard the "can it always
# provision a machine" path: request argv, pipeline-log polling, verdict
# parsing, keep-reserved vs cancel, stop and failure handling
# ---------------------------------------------------------------------------

UUID = "c1c1c1c1-2222-3333-4444-555555555555"


class FakeTime:
    """time module stand-in: sleep() advances the clock and the log."""

    def __init__(self, initial="", chunks=()):
        self.t = 1000.0
        self.text = initial
        self.chunks = list(chunks)

    def time(self):
        return self.t

    def sleep(self, _seconds):
        self.t += repro.POLL_SECONDS
        if self.chunks:
            self.text += self.chunks.pop(0)


def _flow_patches(monkeypatch, ft, states=None, stop=None, kill_ssh=None):
    monkeypatch.setattr(repro, "time", ft)
    monkeypatch.setattr(repro, "read_token", lambda *a, **kw: "token")
    monkeypatch.setattr(
        repro,
        "find_latest_failure",
        lambda test, source: {
            "project": "p1",
            "project_name": "p-one",
            "build_id": 2866,
            "beaker_job": "1200657777",
        },
    )
    monkeypatch.setattr(
        repro,
        "job_params",
        lambda job: {
            "compose": "RHEL-10.2-updates-20261216.1",
            "nm_copr": "https://copr.example/x86_64/",
        },
    )
    monkeypatch.setattr(repro, "resolve_compose", lambda token, wanted: wanted)
    monkeypatch.setattr(repro, "tf_request", lambda *a, **kw: UUID)
    states = list(states or ["running"])

    def fake_status(token, request_id):
        state = states.pop(0) if len(states) > 1 else states[0]
        return {"state": state, "host": None, "stage": "", "output": "[]"}

    monkeypatch.setattr(repro, "tf_status", fake_status)
    monkeypatch.setattr(repro, "tf_pipeline_log", lambda request_id: ft.text)
    cancelled = []
    monkeypatch.setattr(
        repro, "tf_cancel", lambda token, request_id: cancelled.append(request_id)
    )
    if stop is not None:
        monkeypatch.setattr(repro, "_stop_flag", lambda: None)  # not used here
    if kill_ssh is not None:
        monkeypatch.setattr(repro, "_kill_loop_over_ssh", lambda host: kill_ssh)
    return cancelled


def _args(tmp_path):
    return type(
        "Args",
        (),
        {
            "source": str(tmp_path),
            "verify_tls": True,
            "state_dir": str(tmp_path),
            "repo": "/tmp/repo",
            "key_file": None,
        },
    )()


PROVISIONING_LOG = (
    "provisioning guest 10.30.85.62\n"
    "primary address: 10.30.85.62\n"
    "prepare task #1: packages on default-0\n"
)


def test_repro_test_reproduced(tmp_path, monkeypatch):
    ft = FakeTime(
        initial=PROVISIONING_LOG,
        chunks=[
            "SANITY_OK\nATTEMPT 1 passed\n",
            "REPRO_RESULT attempts=1 (0 means the first run already failed)\n",
        ],
    )
    cancelled = _flow_patches(monkeypatch, ft)
    messages = []
    result = repro.repro_test(
        "ipv6_x", _args(tmp_path), progress=messages.append, stop=lambda: False
    )
    assert result["reproduced"] is True
    assert result["attempts"] == 1
    assert result["host"] == "10.30.85.62"
    assert result["request_id"] == UUID
    # the attempt progress streamed into the thread
    assert any("ATTEMPT 1 passed" in m for m in messages)
    assert any("REPRODUCED" in m for m in messages)
    # machine stays reserved, request NOT cancelled
    assert cancelled == []
    import state

    st = state.State(str(tmp_path / "state.json"))
    reserved = st.get_reserved("ipv6_x")
    assert reserved["host"] == "10.30.85.62"
    assert reserved["request_id"] == UUID


def test_repro_test_not_reproduced_keeps_the_machine(tmp_path, monkeypatch):
    monkeypatch.setattr(repro, "time", FakeTime())
    monkeypatch.setattr(repro, "read_token", lambda *a, **kw: "token")
    monkeypatch.setattr(
        repro,
        "find_latest_failure",
        lambda test, source: {
            "project": "p1",
            "project_name": "p-one",
            "build_id": 2866,
            "beaker_job": "1200657777",
        },
    )
    monkeypatch.setattr(
        repro,
        "job_params",
        lambda job: {"compose": "RHEL-10.2-updates-20261216.1", "nm_copr": None},
    )
    monkeypatch.setattr(repro, "resolve_compose", lambda token, wanted: wanted)
    requests = []

    def fake_request(
        token,
        compose,
        test,
        nm_copr=None,
        arch="x86_64",
        max_attempts=None,
        stress=False,
    ):
        requests.append(stress)
        return f"req-{len(requests)}"

    monkeypatch.setattr(repro, "tf_request", fake_request)
    monkeypatch.setattr(
        repro,
        "tf_status",
        lambda token, request_id: {
            "state": "running",
            "host": None,
            "stage": "",
            "output": "[]",
        },
    )
    # idle round does not reproduce, stress round neither
    logs = {
        "req-1": PROVISIONING_LOG
        + "SANITY_OK\n"
        + "REPRO_RESULT attempts=2 reproduced=no round=clean\n",
        "req-2": PROVISIONING_LOG
        + "SANITY_OK\n"
        + "REPRO_RESULT attempts=2 reproduced=no round=stress\n",
    }
    monkeypatch.setattr(repro, "tf_pipeline_log", lambda request_id: logs[request_id])
    cancelled = []
    monkeypatch.setattr(
        repro, "tf_cancel", lambda token, request_id: cancelled.append(request_id)
    )
    messages = []
    result = repro.repro_test(
        "ipv6_x", _args(tmp_path), progress=messages.append, stop=lambda: False
    )
    assert result["reproduced"] is False
    assert result["round"] == "stress"
    # both rounds ran: idle first, then under load
    assert requests == [False, True]
    # the idle machine is released, the stress machine kept
    assert cancelled == ["req-1"]
    assert any("stays reserved" in m for m in messages)
    import state

    reserved = state.State(str(tmp_path / "state.json")).get_reserved("ipv6_x")
    assert reserved["host"] == "10.30.85.62"
    assert reserved["reproduced"] is False
    assert reserved["round"] == "stress"


def test_repro_test_sanity_failed_cancels(tmp_path, monkeypatch):
    ft = FakeTime(
        initial=PROVISIONING_LOG,
        chunks=["SANITY_FAILED: the testbed is broken, not the test\n"],
    )
    cancelled = _flow_patches(monkeypatch, ft)
    try:
        repro.repro_test("ipv6_x", _args(tmp_path), stop=lambda: False)
        assert False, "should raise"
    except repro.ReproError as exc:
        assert "testbed" in str(exc)
    assert cancelled == [UUID]


def test_repro_test_provisioning_error_cancels(tmp_path, monkeypatch):
    ft = FakeTime(initial="nothing useful yet\n")
    cancelled = _flow_patches(monkeypatch, ft, states=["error", "error"])
    try:
        repro.repro_test("ipv6_x", _args(tmp_path), stop=lambda: False)
        assert False, "should raise"
    except repro.ReproError as exc:
        assert "provisioning failed" in str(exc)
    assert cancelled == [UUID]


def test_repro_test_pipeline_died_mid_loop(tmp_path, monkeypatch):
    # the request flips to error while the loop runs but no verdict ever
    # appears: the 10 minute grace period passes and the request dies
    ft = FakeTime(initial=PROVISIONING_LOG + "SANITY_OK\n")
    cancelled = _flow_patches(monkeypatch, ft, states=["running", "error", "error"])
    try:
        repro.repro_test("ipv6_x", _args(tmp_path), stop=lambda: False)
        assert False, "should raise"
    except repro.ReproError as exc:
        assert "without a verdict" in str(exc)
        assert UUID in str(exc)  # artifacts link for the developer
    assert cancelled == [UUID]


def test_repro_test_stopped_during_provisioning(tmp_path, monkeypatch):
    ft = FakeTime(initial="nothing useful yet\n")
    cancelled = _flow_patches(monkeypatch, ft)
    try:
        repro.repro_test("ipv6_x", _args(tmp_path), stop=lambda: True)
        assert False, "should raise"
    except repro.analysis.Stopped as exc:
        assert "cancelled" in str(exc)
    assert cancelled == [UUID]


def test_repro_test_stopped_during_loop_keeps_machine(tmp_path, monkeypatch):
    calls = {"n": 0}

    def stop():
        calls["n"] += 1
        return calls["n"] > 1  # let the first cycle provision the guest

    ft = FakeTime(initial=PROVISIONING_LOG)
    cancelled = _flow_patches(monkeypatch, ft, kill_ssh=True)
    result = repro.repro_test("ipv6_x", _args(tmp_path), stop=stop)
    assert result["reproduced"] is True  # keeps the machine reserved
    assert result["conn_note"] and "stopped" in result["conn_note"]
    assert cancelled == []
    import state

    assert state.State(str(tmp_path / "state.json")).get_reserved("ipv6_x") is not None


def test_repro_test_verdict_from_result_line_fallback(tmp_path, monkeypatch):
    # the real TF runner streams no test output (-v): the verdict comes
    # from the guest-prefixed result line alone
    ft = FakeTime(
        initial=PROVISIONING_LOG,
        chunks=[
            "00:00:06 pass /default-0/repro-loop (on default-0) [1/1]\n",
        ],
    )
    cancelled = _flow_patches(monkeypatch, ft)
    result = repro.repro_test("ipv6_x", _args(tmp_path), stop=lambda: False)
    assert result["reproduced"] is True
    assert result["attempts"] is None
    assert result["conn_note"] and "artifacts" in result["conn_note"]


def test_parse_verdict_repro_error_marker():
    watch = repro.PipelineWatch("abc")
    watch.text = "REPRO_ERROR: nmci_repro_test is not set\n"
    verdict = repro.parse_verdict(watch)
    assert verdict["error"] and "nmci_repro_test" in verdict["error"]


def test_pipeline_watch_returns_only_new_bytes(monkeypatch):
    seq = iter(
        ["first part\n", "first part\nsecond part\n", "first part\nsecond part\n"]
    )
    monkeypatch.setattr(
        repro,
        "tf_pipeline_log",
        lambda request_id: next(seq, "first part\nsecond part\n"),
    )
    watch = repro.PipelineWatch("abc")
    assert watch.poll() == "first part\n"
    assert watch.poll() == "second part\n"
    assert watch.text == "first part\nsecond part\n"
    # nothing new -> empty poll
    assert watch.poll() == ""


def test_watcher_repro_plan_file_plumbs_the_verdict():
    import pathlib

    plan = (
        pathlib.Path(__file__).resolve().parents[3] / "plan" / "watcher-repro.fmf"
    ).read_text()
    # the loop is a discover shell test (TF injects its own discover
    # phase for --reserve; tests in the execute step cannot coexist)
    assert "name: repro-loop" in plan
    # the markers the bot parses (echoed string-split so the plan source
    # never contains the literal the parser looks for)
    assert 'echo "REPRO""_RESULT attempts=$a reproduced=$rep round=$round"' in plan
    # the stress retry round: load during the whole loop, stopped before
    # the verdict so ssh for `analyze` meets a responsive machine
    assert "stress-ng" in plan
    # the load mix: CPU + syscalls + memory + real disk writes
    assert "--hdd 2" in plan
    assert "STRESS_ROUND" in plan
    assert 'echo "SANITY""_FAILED: the testbed is broken, not the test"' in plan
    assert 'echo "SANITY""_OK"' in plan
    assert 'echo "REPRO""_ERROR: nmci_repro_test is not set"' in plan
    assert "$nmci_repro_test" in plan
    assert "$nmci_nm_copr" in plan
    # the bot key must stay committed (analyze needs it on the machine)
    assert (
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIF4ajG1xvM+GEkoCK2pgM98uGgQf9Vjzbf2Zz6XgSmDW"
        in plan
    )
    # the testbed steps copied from the nightly (plan/main.fmf)
    assert "prepare/vethsetup.sh check" in plan
    assert "prepare/envsetup.sh setup first_test_setup" in plan
    # the loop must fit the duration (12h = the TF pipeline limit, the
    # verify round runs up to 50 tests); the exit code is the fallback verdict
    assert "duration: 12h" in plan
    # the per-attempt reports are served on the guest (pbl)
    assert "setup_pbl.py" in plan
    assert "httpd" in plan
    assert "exit 1" in plan and "exit 0" in plan


def _tmt_root():
    import pathlib

    return pathlib.Path(__file__).resolve().parents[3]


def _run_tmt(args, cwd):
    import subprocess

    proc = subprocess.run(
        ["tmt", "run", "--dry"] + args,
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=300,
    )
    return proc.stdout + proc.stderr


def test_watcher_repro_plan_is_valid_tmt():
    # guards against plan drift that TF only reveals when it is too late
    # (a schema-invalid plan or a discover/execute conflict provisions
    # NOTHING - the exact failures the rework fixed)
    import shutil

    import pytest

    if shutil.which("tmt") is None:
        pytest.skip("tmt not installed")
    root = _tmt_root()
    if not (root / ".fmf" / "version").exists():
        # a partial deploy tree (e.g. rsynced to the stats host) has no
        # fmf metadata - plan validation only works in a full checkout
        pytest.skip("not a full NetworkManager-ci checkout")
    out = _run_tmt(["plans", "--filter", "name:^/plan/watcher-repro$"], root)
    # schema problems of OUR plan (the dcb plan has its own, unrelated warn)
    bad = [
        line
        for line in out.splitlines()
        if "not valid under any of the given schemas" in line
        and "watcher-repro" in line
    ]
    assert not bad, bad
    assert "Cannot append tests from execute" not in out
    assert "Use either 'discover' or 'execute'" not in out
    # the dry run must reach the provision step with our plan
    assert "/plan/watcher-repro" in out


def test_watcher_repro_plan_survives_the_tf_reserve_injection():
    # --reserve makes Testing Farm inject its own discover how:fmf phase
    # (the reserve-system test) at run time - the plan must still load
    # with it. This exact interaction is invisible to a plain dry run:
    # an execute-defined test + the injected phase made tmt refuse the
    # plan on the runner ("Use either 'discover' or 'execute'"), the
    # request then finished without provisioning any machine.
    import shutil

    import pytest

    if shutil.which("tmt") is None:
        pytest.skip("tmt not installed")
    root = _tmt_root()
    if not (root / ".fmf" / "version").exists():
        pytest.skip("not a full NetworkManager-ci checkout")
    out = _run_tmt(
        [
            "plans",
            "--filter",
            "name:^/plan/watcher-repro$",
            "discover",
            "--insert",
            "--how",
            "fmf",
            "--url",
            "https://gitlab.com/testing-farm/tests",
            "--ref",
            "main",
            "--test",
            "/testing-farm/reserve-system",
        ],
        root,
    )
    assert "Use either 'discover' or 'execute'" not in out
    assert "Cannot append tests from execute" not in out


def test_parse_verdict_ignores_the_script_source_in_the_log(monkeypatch):
    # real excerpt from a failed live run: the TF runner streams the
    # plan description, the request JSON and the rendered script source
    # (with escaped quotes/newlines) into the pipeline log - the verdict
    # must come only from the actual test output
    watch = repro.PipelineWatch("abc")
    watch.text = (
        "    shell test (/repro-loop, execute stays how: tmt): a streamed ssh\n"
        "      name: repro-loop\n"
        "        duration 3h\n"
        '        test: "cd \\"$TMT_TREE\\"\\nif [ -z \\"pass\\" ]; then\\n'
        '    echo \\"REPRO_ERROR: nmci_repro_test is not set\\"\\n'
        '        \\   echo \\"REPRO_RESULT attempts=1 reproduced=yes\\"\\n'
        "bot: 0 ->\\n# pass = the test failed = reproduced, 1 ->\\n"
        '    echo \\"SANITY_FAILED: the testbed is broken, not the test\\"\\n'
        "00:00:02 pass /repro-loop (on default-0) [1/1]\n"
    )
    monkeypatch.setattr(repro, "tf_pipeline_log", lambda request_id: watch.text)
    # no test output yet - nothing above may be parsed as a verdict
    assert repro.parse_verdict(watch) is None
    # the plan source after the de-literalization pass - still no match
    watch.text += '        echo "REPRO""_RESULT attempts=1 reproduced=yes"\n'
    assert repro.parse_verdict(watch) is None
    # a marker-streaming runner: stdout lines carry the full verdict
    watch.text += "stdout: REPRO_RESULT attempts=2 reproduced=no\n"
    verdict = repro.parse_verdict(watch)
    assert verdict["attempts"] == 2
    assert verdict["reproduced"] is False


def test_parse_verdict_from_the_guest_prefixed_result_line(monkeypatch):
    # the real TF runner is only -v: no test stdout ever streams, the
    # verdict comes from the result line alone - guest-prefixed test
    # name, no waiting for the tmt summary (the --reserve hold delays
    # it by the whole 2h reservation)
    watch = repro.PipelineWatch("abc")
    watch.text = (
        "    shell test (/repro-loop, execute stays how: tmt): a streamed ssh\n"
        "        duration deadline: 10800 seconds, at 21:06:26 2026-12-21 UTC\n"
        "            00:00:06 pass /default-0/repro-loop (on default-0) [1/1]\n"
    )
    monkeypatch.setattr(repro, "tf_pipeline_log", lambda request_id: watch.text)
    verdict = repro.parse_verdict(watch)
    assert verdict["attempts"] is None
    assert verdict["reproduced"] is True
    assert "artifacts" in verdict["detail"]
    # not reproduced = the fail result line
    watch.text = watch.text.replace("pass /default-0", "fail /default-0")
    verdict = repro.parse_verdict(watch)
    assert verdict["reproduced"] is False


def test_repro_test_retries_under_load_when_idle_does_not_reproduce(
    tmp_path, monkeypatch
):
    """Flaky failures are timing races and the nightly machines are never
    idle: a "not reproduced" on a clean machine triggers one retry with
    the machine under load."""
    monkeypatch.setattr(repro, "time", FakeTime())
    monkeypatch.setattr(repro, "read_token", lambda *a, **kw: "token")
    monkeypatch.setattr(
        repro,
        "find_latest_failure",
        lambda test, source: {
            "project": "p1",
            "project_name": "p-one",
            "build_id": 2866,
            "beaker_job": "1200657777",
        },
    )
    monkeypatch.setattr(
        repro,
        "job_params",
        lambda job: {"compose": "RHEL-10.2-updates-20261216.1", "nm_copr": None},
    )
    monkeypatch.setattr(repro, "resolve_compose", lambda token, wanted: wanted)
    requests = []

    def fake_request(
        token,
        compose,
        test,
        nm_copr=None,
        arch="x86_64",
        max_attempts=None,
        stress=False,
    ):
        requests.append(stress)
        return f"req-{len(requests)}"

    monkeypatch.setattr(repro, "tf_request", fake_request)
    monkeypatch.setattr(
        repro,
        "tf_status",
        lambda token, request_id: {
            "state": "running",
            "host": None,
            "stage": "",
            "output": "[]",
        },
    )
    logs = {
        "req-1": PROVISIONING_LOG
        + "SANITY_OK\n"
        + "REPRO_RESULT attempts=2 reproduced=no round=clean\n",
        "req-2": PROVISIONING_LOG
        + "SANITY_OK\n"
        + "REPRO_RESULT attempts=3 reproduced=yes round=stress\n",
    }
    monkeypatch.setattr(repro, "tf_pipeline_log", lambda request_id: logs[request_id])
    cancelled = []
    monkeypatch.setattr(
        repro, "tf_cancel", lambda token, request_id: cancelled.append(request_id)
    )
    messages = []
    result = repro.repro_test(
        "ipv6_x",
        _args(tmp_path),
        progress=messages.append,
        stop=lambda: False,
    )
    assert result["reproduced"] is True
    assert result["round"] == "stress"
    assert result["attempts"] == 3
    assert result["idle_attempts"] == 2
    assert "timing/scheduling race" in result["conn_note"]
    # first request idle (cancelled), second request with the stress env
    assert requests == [False, True]
    assert cancelled == ["req-1"]
    # the machine of the STRESS round is the one kept reserved
    import state

    reserved = state.State(str(tmp_path / "state.json")).get_reserved("ipv6_x")
    assert reserved["request_id"] == "req-2"
    assert reserved["round"] == "stress"
    assert any("under load" in m for m in messages)


def test_repro_test_no_retry_once_reproduced(tmp_path, monkeypatch):
    ft = FakeTime(
        initial=PROVISIONING_LOG,
        chunks=[
            "SANITY_OK\n",
            "REPRO_RESULT attempts=1 reproduced=yes round=clean\n",
        ],
    )
    cancelled = _flow_patches(monkeypatch, ft)
    requests = []

    def fake_request(
        token,
        compose,
        test,
        nm_copr=None,
        arch="x86_64",
        max_attempts=None,
        stress=False,
    ):
        requests.append(stress)
        return f"uuid-{len(requests)}"

    monkeypatch.setattr(repro, "tf_request", fake_request)
    result = repro.repro_test("ipv6_x", _args(tmp_path), stop=lambda: False)
    assert result["reproduced"] is True
    assert result.get("idle_attempts") is None
    # reproduced on the idle machine: no stress round, nothing cancelled
    assert requests == [False]
    assert cancelled == []


def test_verify_test_holds_and_releases(tmp_path, monkeypatch):
    """Verify = the test must PASS N times with the fix; the machine is
    always released and the verdict semantics are inverted."""
    import gitlab_mr

    monkeypatch.setattr(repro, "time", FakeTime())
    monkeypatch.setattr(repro, "read_token", lambda *a, **kw: "token")
    monkeypatch.setattr(
        repro,
        "find_latest_failure",
        lambda test, source: {
            "project": "p1",
            "project_name": "p-one",
            "build_id": 2866,
            "beaker_job": "1200657777",
        },
    )
    monkeypatch.setattr(
        repro,
        "job_params",
        lambda job: {"compose": "RHEL-10.2-updates-20261216.1", "nm_copr": None},
    )
    monkeypatch.setattr(repro, "resolve_compose", lambda token, wanted: wanted)
    monkeypatch.setattr(
        gitlab_mr, "create_verify_branch", lambda *a, **kw: "vb/verify/ipv6_x-20261222"
    )
    requests = []

    def fake_request(
        token,
        compose,
        test,
        nm_copr=None,
        arch="x86_64",
        max_attempts=None,
        stress=False,
        git_ref=None,
    ):
        requests.append(
            {"max_attempts": max_attempts, "stress": stress, "git_ref": git_ref}
        )
        return "req-1"

    monkeypatch.setattr(repro, "tf_request", fake_request)
    monkeypatch.setattr(
        repro,
        "tf_status",
        lambda token, request_id: {
            "state": "running",
            "host": None,
            "stage": "",
            "output": "[]",
        },
    )
    logs = {
        "req-1": PROVISIONING_LOG
        + "SANITY_OK\n"
        + "REPRO_RESULT attempts=50 reproduced=no round=clean\n"
    }
    monkeypatch.setattr(repro, "tf_pipeline_log", lambda request_id: logs[request_id])
    cancelled = []
    monkeypatch.setattr(
        repro, "tf_cancel", lambda token, request_id: cancelled.append(request_id)
    )
    result = repro.verify_test(
        "ipv6_x",
        _args(tmp_path),
        fix={"file": "f", "old_text": "a", "new_text": "b"},
        attempts=50,
        stop=lambda: False,
    )
    # all 50 runs passed -> the fix holds; inverted verdict semantics
    assert result["fix_holds"] is True
    assert result["reproduced"] is False
    assert result["branch"] == "vb/verify/ipv6_x-20261222"
    # the request carried the verify branch + the attempt count
    assert requests == [
        {
            "max_attempts": 50,
            "stress": False,
            "git_ref": "vb/verify/ipv6_x-20261222",
        }
    ]
    # verification is not an investigation: machine always released
    assert cancelled == ["req-1"]


def test_verify_test_failing_run_means_the_fix_does_not_hold(tmp_path, monkeypatch):
    import gitlab_mr

    monkeypatch.setattr(repro, "time", FakeTime())
    monkeypatch.setattr(repro, "read_token", lambda *a, **kw: "token")
    monkeypatch.setattr(
        repro,
        "find_latest_failure",
        lambda test, source: {
            "project": "p1",
            "project_name": "p-one",
            "build_id": 2866,
            "beaker_job": "1200657777",
        },
    )
    monkeypatch.setattr(
        repro,
        "job_params",
        lambda job: {"compose": "RHEL-10.2-updates-20261216.1", "nm_copr": None},
    )
    monkeypatch.setattr(repro, "resolve_compose", lambda token, wanted: wanted)
    monkeypatch.setattr(
        gitlab_mr, "create_verify_branch", lambda *a, **kw: "vb/verify/x"
    )
    monkeypatch.setattr(repro, "tf_request", lambda *a, **kw: "req-1")
    monkeypatch.setattr(
        repro,
        "tf_status",
        lambda token, request_id: {
            "state": "running",
            "host": None,
            "stage": "",
            "output": "[]",
        },
    )
    logs = {
        "req-1": PROVISIONING_LOG
        + "SANITY_OK\n"
        + "REPRO_RESULT attempts=7 reproduced=yes round=stress\n"
    }
    monkeypatch.setattr(repro, "tf_pipeline_log", lambda request_id: logs[request_id])
    monkeypatch.setattr(repro, "tf_cancel", lambda t, r: None)
    result = repro.verify_test(
        "ipv6_x",
        _args(tmp_path),
        fix={"file": "f", "old_text": "a", "new_text": "b"},
        stress=True,
        stop=lambda: False,
    )
    assert result["fix_holds"] is False
    assert result["reproduced"] is True
    assert result["attempts"] == 7


def test_parse_verify_command():
    assert bot.parse_command("verify ipv6_x") == {
        "cmd": "verify",
        "test": "ipv6_x",
        "attempts": None,
    }
    assert bot.parse_command("verify bond_active-backup_primary_set 20x") == {
        "cmd": "verify",
        "test": "bond_active-backup_primary_set",
        "attempts": 20,
    }
    # absurd counts fall through to the router
    assert bot.parse_command("verify ipv6_x 9999x") is None


def test_tf_request_dry_run_against_the_real_cli(tmp_path, monkeypatch):
    """The full argv must survive the real CLI parser: --dry-run makes
    testing-farm validate every option and print the request payload
    without submitting anything. A renamed or misspelled option (the
    live --security-group-rules incident) fails HERE, not in production."""
    import os as _os
    import re
    import shutil
    import subprocess
    import sys

    import pytest

    # prefer the same CLI the bot uses: the tf venv, then this venv
    # (tft-cli is in requirements.txt so CI has it too), then PATH
    candidates = [
        _os.path.expanduser("~/nmci-watch/tf-venv/bin/testing-farm"),
        _os.path.join(_os.path.dirname(sys.executable), "testing-farm"),
        shutil.which("testing-farm") or "",
    ]
    cli = next((c for c in candidates if _os.path.exists(c)), "")
    if not cli:
        pytest.skip("testing-farm CLI not installed")

    monkeypatch.setattr(repro, "BOT_KEY_PUB", str(tmp_path / "id.pub"))
    (tmp_path / "id.pub").write_text("ssh-ed25519 AAAAfake nmci-watcher\n")
    argv = repro.tf_request_argv(
        "RHEL-10.2-updates-20261212.1",
        "bond_x",
        nm_copr="https://copr.example/x86_64/",
        max_attempts=2,
        stress=True,
        git_ref="vb/verify/bond_x-20261222",
    )
    argv = [cli] + argv[1:]  # the builder resolved its own binary
    # --reserve demands a running ssh-agent even for --dry-run: start a
    # throwaway one for the duration of the call (the bot service does
    # the same in its ExecStartPre)
    agent = subprocess.run(
        ["ssh-agent", "-a", str(tmp_path / "agent.sock"), "-s"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    sock = re.search(r"SSH_AUTH_SOCK=(\S+);", agent.stdout)
    pid = re.search(r"echo (\d+)", agent.stdout)
    env = {
        "TESTING_FARM_API_TOKEN": "dry-run-token",
        "PATH": _os.environ.get("PATH", ""),
        "HOME": _os.environ.get("HOME", ""),
    }
    if sock:
        env["SSH_AUTH_SOCK"] = sock.group(1)
    try:
        # ...and at least one identity in it (--reserve checks)
        key = tmp_path / "id_dryrun"
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(key), "-q"],
            capture_output=True,
            timeout=30,
            check=True,
        )
        subprocess.run(
            ["ssh-add", str(key)],
            capture_output=True,
            timeout=30,
            check=True,
            env=env,
        )
        proc = subprocess.run(
            argv + ["--dry-run"],
            capture_output=True,
            text=True,
            timeout=180,
            env=env,
        )
    finally:
        if pid:
            try:
                subprocess.run(["kill", pid.group(1)], capture_output=True, timeout=10)
            except subprocess.TimeoutExpired:
                pass
    out = proc.stdout + proc.stderr
    # option names / value formats are all valid -> no usage error
    assert "No such option" not in out, out
    assert "Try 'testing-farm request --help'" not in out, out
    # the printed payload carries what the repro/verify loop needs
    assert "bond_x" in out
    assert "vb/verify/bond_x-20261222" in out


def test_tf_request_accepts_all_verify_kwargs(tmp_path, monkeypatch):
    """verify_test passes git_ref/stress/max_attempts to tf_request - the
    fakes in the verify tests cannot catch a signature drift, so the
    real function is called here with every kwarg."""
    monkeypatch.setattr(repro, "BOT_KEY_PUB", "/nonexistent")
    seen = {}

    def fake_run(argv, timeout=120, env=None):
        seen["argv"] = argv
        return 0, "API request id: c1c1c1c1-2222-3333-4444-555555555555\n"

    monkeypatch.setattr(repro, "run_cmd", fake_run)
    repro.tf_request(
        "token",
        "RHEL-10.2",
        "bond_x",
        nm_copr="https://copr.example/",
        max_attempts=50,
        stress=True,
        git_ref="vb/verify/bond_x-20261222",
    )
    argv = seen["argv"]
    assert "vb/verify/bond_x-20261222" in argv
    assert "nmci_repro_max_attempts=50" in argv
    assert "nmci_repro_stress=1" in argv
    assert "--security-group-rule-ingress" in argv

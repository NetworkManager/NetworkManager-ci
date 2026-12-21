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
        assert "kernel-options-post=net.ifnames=0 biosdevname=0" in argv
        assert str(pub) in argv  # --ssh-public-key
        # base64 so the cli never sees the spaces inside the key
        import base64 as b64

        expected = (
            "NMCI_WATCHER_PUBKEY_B64="
            + b64.b64encode("ssh-ed25519 AAAAfake nmci-watcher".encode()).decode()
        )
        assert expected in argv
        assert " " not in expected.split("=", 1)[1]
        return (
            0,
            "everything fine\nAPI request id: c1c1c1c1-2222-3333-4444-555555555555\n",
        )

    monkeypatch.setattr(repro, "run_cmd", fake_run)
    assert (
        repro.tf_request("token", "RHEL-10.2-updates-20261216.1")
        == "c1c1c1c1-2222-3333-4444-555555555555"
    )


def test_tf_request_cancels_when_cli_fails_after_submit(monkeypatch):
    calls = []

    def fake_run(argv, timeout=120, env=None):
        calls.append(argv)
        return 1, "blah request id: c1c1c1c1-2222-3333-4444-555555555555 boom"

    monkeypatch.setattr(repro, "run_cmd", fake_run)
    try:
        repro.tf_request("token", "RHEL-10.2")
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


def test_tf_guest_from_log_and_ready(monkeypatch):
    log = """
    [14:42] provisioning guest 10.30.85.62
    [14:53] duration deadline: 356400 seconds
    [14:53] execute task #2: default-1 on default-0
    [14:53] /default-1/testing-farm/reserve-system
    """
    monkeypatch.setattr(repro, "tf_pipeline_log", lambda request_id: log)
    assert repro.tf_guest_from_log("abc") == "10.30.85.62"
    assert repro.tf_machine_ready("abc") is True
    monkeypatch.setattr(repro, "tf_pipeline_log", lambda request_id: "nothing here")
    assert repro.tf_guest_from_log("abc") is None
    assert repro.tf_machine_ready("abc") is False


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

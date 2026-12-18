import json

import repro


def test_action_to_command_repro():
    assert bot_action({"action": "repro", "test": "t_x"}) == {
        "cmd": "repro",
        "test": "t_x",
    }


def bot_action(action):
    import bot

    return bot.action_to_command(action)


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


def test_tf_request_parses_uuid(monkeypatch):
    def fake_run(argv, timeout=120, env=None):
        assert "--reserve" in argv
        assert any("id_rsa.pub" in a for a in argv)
        return (
            0,
            "everything fine\nAPI request id: c1c1c1c1-2222-3333-4444-555555555555\n",
        )

    monkeypatch.setattr(repro, "run_cmd", fake_run)
    assert (
        repro.tf_request("token", "RHEL-10.2-updates-20261216.1")
        == "c1c1c1c1-2222-3333-4444-555555555555"
    )


def test_tf_status_parses_state_and_host(monkeypatch):
    def fake_run(argv, timeout=120, env=None):
        return 0, "state: running\nhostname: 10.30.84.44\n"

    monkeypatch.setattr(repro, "run_cmd", fake_run)
    status = repro.tf_status("token", "abc")
    assert status["state"] == "running"
    assert status["host"] == "10.30.84.44"


def test_read_token_from_file(tmp_path, monkeypatch):
    monkeypatch.delenv("TESTING_FARM_API_TOKEN", raising=False)
    path = tmp_path / "token"
    path.write_text("  abc123 \n")
    assert repro.read_token(str(path)) == "abc123"
    assert repro.read_token(str(tmp_path / "missing")) is None
    monkeypatch.setenv("TESTING_FARM_API_TOKEN", "envtok")
    assert repro.read_token() == "envtok"

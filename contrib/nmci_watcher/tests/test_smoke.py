import time

import notify
import repro
import smoke


def _args(tmp_path, **kw):
    defaults = {
        # explicit compose everywhere: auto-pick (pick_compose) is tested
        # on its own and must not hit the real Testing Farm API
        "compose": "RHEL-10.2-updates-20261212.1",
        "max_attempts": 2,
        "mode": "pass",
        "token_file": None,
        "slack_webhook": None,
        "no_slack": True,
    }
    defaults.update(kw)
    return type("Args", (), defaults)()


def test_pick_compose(monkeypatch):
    monkeypatch.setattr(
        repro,
        "tf_composes",
        lambda token: [
            "RHEL-10.4-ctc",
            "RHEL-10.2-updates-20261203.0",
            "RHEL-10.2-updates-20261212.1",
            "RHEL-10.2-updates-20261212.1-image-mode",
            "RHEL-10.2-rc-baseline",
            "RHEL-9.8-updates-20261101.2",
        ],
    )
    # updates streams win over newer pre-release streams (the nightlies
    # run on updates composes)
    assert smoke.pick_compose("t") == "RHEL-10.2-updates-20261212.1"
    monkeypatch.setattr(repro, "tf_composes", lambda token: ["CentOS-Stream-9"])
    try:
        smoke.pick_compose("t")
        assert False, "should raise"
    except repro.ReproError:
        pass


def test_smoke_ok(monkeypatch):
    monkeypatch.setattr(repro, "read_token", lambda *a, **kw: "token")
    requests = []

    def fake_request(
        token, compose, test, nm_copr=None, arch="x86_64", max_attempts=None
    ):
        requests.append((compose, test, max_attempts))
        return "uuid-1"

    monkeypatch.setattr(repro, "tf_request", fake_request)

    def fake_watch(
        token, request_id, test, failure, params, compose, progress=None, stop=None
    ):
        assert test == "pass"
        return {
            "test": "pass",
            "host": "10.30.85.62",
            "request_id": request_id,
            "attempts": 2,
            "reproduced": False,
            "conn_note": None,
            "output_tail": "tail",
        }

    monkeypatch.setattr(repro, "_watch_pipeline", fake_watch)
    monkeypatch.setattr(
        smoke, "probe_ssh", lambda host, progress=None: (True, "ssh OK")
    )
    cancelled = []
    monkeypatch.setattr(repro, "tf_cancel", lambda t, r: cancelled.append(r))
    ok, msg = smoke.smoke(_args(None, compose="RHEL-10.2-updates-20261216.1"))
    assert ok, msg
    # the request used the pass placeholder and the shortened loop
    assert requests == [("RHEL-10.2-updates-20261216.1", "pass", 2)]
    # the machine is always released, success or not
    assert cancelled == ["uuid-1"]
    assert "chain works end to end" in msg


def test_smoke_fails_when_pass_fails(monkeypatch):
    monkeypatch.setattr(repro, "read_token", lambda *a, **kw: "token")
    monkeypatch.setattr(repro, "tf_request", lambda *a, **kw: "uuid-1")

    def fake_watch(
        token, request_id, test, failure, params, compose, progress=None, stop=None
    ):
        return {
            "host": "10.30.85.62",
            "request_id": request_id,
            "attempts": 1,
            "reproduced": True,
            "conn_note": None,
            "output_tail": "tail",
        }

    monkeypatch.setattr(repro, "_watch_pipeline", fake_watch)
    monkeypatch.setattr(
        smoke, "probe_ssh", lambda host, progress=None: (True, "ssh OK")
    )
    cancelled = []
    monkeypatch.setattr(repro, "tf_cancel", lambda t, r: cancelled.append(r))
    ok, msg = smoke.smoke(_args(None))
    assert not ok
    # `pass` failing = broken testbed, not a working chain
    assert "testbed or the plan is broken" in msg
    assert cancelled == ["uuid-1"]


def test_smoke_fails_on_wrong_attempt_count(monkeypatch):
    monkeypatch.setattr(repro, "read_token", lambda *a, **kw: "token")
    monkeypatch.setattr(repro, "tf_request", lambda *a, **kw: "uuid-1")

    def fake_watch(
        token, request_id, test, failure, params, compose, progress=None, stop=None
    ):
        return {
            "host": "10.30.85.62",
            "request_id": request_id,
            "attempts": 3,
            "reproduced": False,
            "conn_note": None,
            "output_tail": "tail",
        }

    monkeypatch.setattr(repro, "_watch_pipeline", fake_watch)
    monkeypatch.setattr(
        smoke, "probe_ssh", lambda host, progress=None: (True, "ssh OK")
    )
    monkeypatch.setattr(repro, "tf_cancel", lambda t, r: None)
    ok, msg = smoke.smoke(_args(None, max_attempts=2))
    assert not ok
    assert "parsing is off" in msg


def test_smoke_fails_when_ssh_does_not_work(monkeypatch):
    monkeypatch.setattr(repro, "read_token", lambda *a, **kw: "token")
    monkeypatch.setattr(repro, "tf_request", lambda *a, **kw: "uuid-1")

    def fake_watch(
        token, request_id, test, failure, params, compose, progress=None, stop=None
    ):
        return {
            "host": "10.30.85.62",
            "request_id": request_id,
            "attempts": 2,
            "reproduced": False,
            "conn_note": None,
            "output_tail": "tail",
        }

    monkeypatch.setattr(repro, "_watch_pipeline", fake_watch)
    monkeypatch.setattr(
        smoke,
        "probe_ssh",
        lambda host, progress=None: (False, f"ssh to root@{host} failed 3x"),
    )
    monkeypatch.setattr(repro, "tf_cancel", lambda t, r: None)
    ok, msg = smoke.smoke(_args(None))
    assert not ok
    # a reserved machine the bot cannot ssh into breaks `analyze`
    assert "analyze" in msg


def test_smoke_exception_cancels_the_request(monkeypatch):
    monkeypatch.setattr(repro, "read_token", lambda *a, **kw: "token")
    monkeypatch.setattr(repro, "tf_request", lambda *a, **kw: "uuid-1")

    def fake_watch(*a, **kw):
        raise repro.ReproError("provisioning failed: no capacity")

    monkeypatch.setattr(repro, "_watch_pipeline", fake_watch)
    cancelled = []
    monkeypatch.setattr(repro, "tf_cancel", lambda t, r: cancelled.append(r))
    try:
        smoke.smoke(_args(None))
        assert False, "should raise"
    except repro.ReproError:
        pass
    assert cancelled == ["uuid-1"]


def test_probe_ssh_retries(monkeypatch):
    calls = {"n": 0}

    def fake_run(argv, timeout=45):
        calls["n"] += 1
        if calls["n"] < 3:
            return 1, "Permission denied"
        return 0, "alive\n"

    monkeypatch.setattr(repro, "run_cmd", fake_run)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    ok, note = smoke.probe_ssh("10.30.85.62")
    assert ok and "attempt 3" in note


def test_probe_ssh_no_host():
    ok, note = smoke.probe_ssh(None)
    assert not ok and "no guest ip" in note


def test_parse_verdict_with_explicit_reproduced_flag():
    watch = repro.PipelineWatch("abc")
    watch.text = "ATTEMPT 2 passed\n" "REPRO_RESULT attempts=2 reproduced=no\n"
    verdict = repro.parse_verdict(watch)
    assert verdict["attempts"] == 2
    assert verdict["reproduced"] is False
    watch.text = "REPRO_RESULT attempts=1 reproduced=yes\n"
    verdict = repro.parse_verdict(watch)
    assert verdict["attempts"] == 1
    assert verdict["reproduced"] is True


def test_smoke_fail_mode_ok(monkeypatch):
    """--mode fail: the deterministic failure must yield REPRODUCED."""
    monkeypatch.setattr(repro, "read_token", lambda *a, **kw: "token")
    requests = []

    def fake_request(
        token, compose, test, nm_copr=None, arch="x86_64", max_attempts=None
    ):
        requests.append(test)
        return "uuid-1"

    monkeypatch.setattr(repro, "tf_request", fake_request)

    def fake_watch(
        token, request_id, test, failure, params, compose, progress=None, stop=None
    ):
        assert test == smoke.SMOKE_FAIL_TEST
        return {
            "host": "10.30.85.62",
            "request_id": request_id,
            "attempts": 1,
            "reproduced": True,
            "conn_note": None,
            "output_tail": "tail",
        }

    monkeypatch.setattr(repro, "_watch_pipeline", fake_watch)
    monkeypatch.setattr(
        smoke, "probe_ssh", lambda host, progress=None: (True, "ssh OK")
    )
    # pipeline done + request still running = the --reserve hold works
    monkeypatch.setattr(
        repro, "tf_status", lambda token, request_id: {"state": "running"}
    )
    monkeypatch.setattr(repro, "tf_cancel", lambda t, r: None)
    ok, msg = smoke.smoke(_args(None, mode="fail"))
    assert ok, msg
    assert requests == [smoke.SMOKE_FAIL_TEST]
    assert "REPRODUCED path works" in msg


def test_smoke_fail_mode_fails_when_not_reserved(monkeypatch):
    """fail mode without the reservation hold is a broken REPRODUCED path."""
    monkeypatch.setattr(repro, "read_token", lambda *a, **kw: "token")
    monkeypatch.setattr(repro, "tf_request", lambda *a, **kw: "uuid-1")

    def fake_watch(
        token, request_id, test, failure, params, compose, progress=None, stop=None
    ):
        return {
            "host": "10.30.85.62",
            "request_id": request_id,
            "attempts": 1,
            "reproduced": True,
            "conn_note": None,
            "output_tail": "tail",
        }

    monkeypatch.setattr(repro, "_watch_pipeline", fake_watch)
    monkeypatch.setattr(
        smoke, "probe_ssh", lambda host, progress=None: (True, "ssh OK")
    )
    # request already finished = the machine was not held for `analyze`
    monkeypatch.setattr(
        repro, "tf_status", lambda token, request_id: {"state": "complete"}
    )
    monkeypatch.setattr(repro, "tf_cancel", lambda t, r: None)
    ok, msg = smoke.smoke(_args(None, mode="fail"))
    assert not ok
    assert "reserved" in msg


def test_smoke_pass_mode_fails_on_unexpected_reproduction(monkeypatch):
    monkeypatch.setattr(repro, "read_token", lambda *a, **kw: "token")
    monkeypatch.setattr(repro, "tf_request", lambda *a, **kw: "uuid-1")

    def fake_watch(
        token, request_id, test, failure, params, compose, progress=None, stop=None
    ):
        return {
            "host": "10.30.85.62",
            "request_id": request_id,
            "attempts": 1,
            "reproduced": True,
            "conn_note": None,
            "output_tail": "tail",
        }

    monkeypatch.setattr(repro, "_watch_pipeline", fake_watch)
    monkeypatch.setattr(
        smoke, "probe_ssh", lambda host, progress=None: (True, "ssh OK")
    )
    monkeypatch.setattr(repro, "tf_cancel", lambda t, r: None)
    ok, msg = smoke.smoke(_args(None, mode="pass"))
    assert not ok
    assert "testbed or the plan is broken" in msg

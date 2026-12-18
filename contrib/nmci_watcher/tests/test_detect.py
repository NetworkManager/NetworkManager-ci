import collect
import detect
import state


def record(
    project,
    kind,
    test,
    streak=1,
    permanent=False,
    stats=None,
    fails_in_window=0,
    window_builds=0,
    occurrences=None,
    builds_since_last_fail=0,
):
    return collect.FailureRecord(
        project=project,
        project_name=project,
        kind=kind,
        test=test,
        streak=streak,
        permanent=permanent,
        bugzilla=None,
        last_build_id=1,
        last_build_url="u",
        first_failed_build=1,
        report_url=None,
        stats=stats,
        fails_in_window=fails_in_window,
        window_builds=window_builds,
        occurrences=occurrences or [],
        builds_since_last_fail=builds_since_last_fail,
    )


def status(*records, suspect=None):
    proj = collect.Project(records[0].project, records[0].project, "x", records[0].kind)
    return collect.ProjectStatus(proj, None, list(records), suspect=suspect)


def test_priority_downstream_first_then_streak():
    statuses = [
        status(record("c9s", "centos", "t_centos", streak=5)),
        status(record("up", "upstream", "t_up", streak=3)),
        status(record("down", "downstream", "t_down", streak=1)),
        status(record("up2", "upstream", "t_up2", streak=1)),
    ]
    result = detect.detect(statuses, {})
    assert [f.test for f in result.findings] == ["t_down", "t_up", "t_up2", "t_centos"]


def test_flags():
    statuses = [
        status(record("a", "upstream", "t", streak=1)),
        status(
            record(
                "b", "downstream", "t", streak=3, stats=collect.TestStats(15, 0, 4, 11)
            )
        ),
    ]
    (finding,) = detect.detect(statuses, {}).findings
    assert finding.flags == {
        "new",
        "persistent",
        "never_passed",
        "multi_project",
        "downstream",
    }
    assert finding.primary.project == "b"


def test_intermittent_when_it_passes_otherwise():
    stats = collect.TestStats(27, 25, 2, 0)
    (finding,) = detect.detect(
        [status(record("a", "upstream", "t", stats=stats))], {}
    ).findings
    assert "intermittent" in finding.flags
    assert "never_passed" not in finding.flags


def test_recurring_failure_passing_now_is_reported():
    rec = record(
        "a",
        "upstream",
        "t_flaky",
        streak=0,
        stats=collect.TestStats(27, 24, 3, 0),
        fails_in_window=3,
        window_builds=27,
        occurrences=[295, 293, 290],
        builds_since_last_fail=2,
    )
    (finding,) = detect.detect([status(rec)], {}).findings
    assert "recurring" in finding.flags
    assert "intermittent" in finding.flags
    assert not finding.currently_failing


def test_old_recurring_failure_passing_now_is_skipped():
    rec = record(
        "a",
        "upstream",
        "t_old",
        streak=0,
        stats=collect.TestStats(27, 24, 3, 0),
        fails_in_window=3,
        window_builds=27,
        occurrences=[295, 293, 290],
        builds_since_last_fail=20,
    )
    assert detect.detect([status(rec)], {}).findings == []


def test_single_old_failure_passing_now_is_skipped():
    rec = record(
        "a",
        "upstream",
        "t_once",
        streak=0,
        stats=collect.TestStats(27, 26, 1, 0),
        fails_in_window=1,
        window_builds=27,
        occurrences=[290],
        builds_since_last_fail=3,
    )
    assert detect.detect([status(rec)], {}).findings == []


def test_suppressed_finding_is_hidden_until_it_breaks_the_streak():
    rec = record("a", "upstream", "t_annoying", streak=1, permanent=True)
    d = detect.detect([status(rec)], {}, suppressed={"t_annoying": {"by": "manual"}})
    assert d.findings == []
    assert d.suppressed_hidden == ["t_annoying"]
    # 3 failures in a row: the suppression no longer holds
    rec = record("a", "upstream", "t_annoying", streak=3, permanent=True)
    (finding,) = detect.detect(
        [status(rec)], {}, suppressed={"t_annoying": {"by": "manual"}}
    ).findings
    assert finding.test == "t_annoying"


def test_state_reserved_roundtrip(tmp_path):
    import state

    st = state.State(str(tmp_path / "state.json"))
    st.keep_reserved("t_x", {"host": "192.0.2.44", "request_id": "abc"})
    st.save()
    again = state.State(str(tmp_path / "state.json"))
    assert again.get_reserved("t_x")["host"] == "192.0.2.44"
    again.clear_reserved("t_x")
    again.save()
    assert state.State(str(tmp_path / "state.json")).get_reserved("t_x") is None


def test_state_suppress_roundtrip(tmp_path):
    st = state.State(str(tmp_path / "state.json"))
    st.suppress("t_x", reason="fixed upstream")
    st.save()
    again = state.State(str(tmp_path / "state.json"))
    assert again.suppressed["t_x"]["reason"] == "fixed upstream"
    again.unsuppress("t_x")
    again.save()
    assert state.State(str(tmp_path / "state.json")).suppressed == {}


def test_known_failure_is_not_new_and_resolved_is_reported():
    statuses = [status(record("a", "upstream", "t"))]
    seen = {"a|t": {}, "b|gone": {}}
    result = detect.detect(statuses, seen)
    assert "new" not in result.findings[0].flags
    assert result.resolved == ["b|gone"]


def test_suspects():
    st = status(record("a", "upstream", "t"), suspect="no test passed (pass=0)")
    assert detect.detect([st], {}).suspects == [st]


def test_state_roundtrip_and_purge(tmp_path):
    path = str(tmp_path / "sub" / "state.json")
    st = state.State(path)
    st.mark_seen(["a|t"], now=1000)
    st.put_triage("h", {"category": "flaky"}, now=1000)
    st.save()
    again = state.State(path)
    assert again.seen["a|t"]["first_seen"] == 1000
    assert again.get_triage("h")["category"] == "flaky"
    again.purge(now=1000 + 30 * 86400)
    assert again.seen == {} and again.triage == {}

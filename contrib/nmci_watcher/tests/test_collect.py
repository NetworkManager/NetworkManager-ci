import json
import os
import time

import collect
from conftest import CONF_JS, build, cache_doc, failure


def pd_cache():
    """Test t_pd fails in builds 295..292 and ran for the first time in 292."""
    f = failure(
        "t_pd",
        [{"py/id": 3}],
        permanent=True,
        urls={f"json://{i}": f"https://r/{i}.html" for i in (292, 293, 294, 295)},
    )
    shared = {"t_pd": {"py/id": 7}}
    builds = [
        build(296, "RUNNING", passed=0, skipped=0),
        build(295, "UNSTABLE", skipped=100, failures={"t_pd": f}),
        build(294, "UNSTABLE", skipped=100, failures=dict(shared)),
        build(293, "UNSTABLE", skipped=100, failures=dict(shared)),
        build(292, "UNSTABLE", skipped=100, failures=dict(shared)),
        build(289, "SUCCESS", skipped=101),
        build(288, "SUCCESS", skipped=101),
    ]
    return collect.parse_cache(cache_doc(builds))


def test_parse_projects_excludes_fedora_and_sets_kind():
    projects = collect.parse_projects(CONF_JS)
    assert [p.name for p in projects] == [
        "main-rhel10.x",
        "1.54.el9-rhel9.9",
        "1.54-c9s",
    ]
    assert [p.kind for p in projects] == ["upstream", "downstream", "centos"]


def test_references_do_not_break_streaks():
    cache = pd_cache()
    assert [b.id for b in cache.builds] == [296, 295, 294, 293, 292, 289, 288]
    project = collect.parse_projects(CONF_JS)[1]
    tests = collect.parse_tests(
        json.dumps(
            {
                "py/tuple": [
                    {"t_pd": {"num": 15, "num_pass": 0, "num_fail": 4, "num_skip": 11}}
                ]
            }
        )
    )
    status = collect.summarize(project, cache, tests)
    assert status.running == 1
    assert status.last.id == 295
    (rec,) = status.failures
    assert rec.test == "t_pd"
    assert rec.streak == 4
    assert rec.permanent
    assert rec.first_failed_build == 292
    assert rec.report_url == "https://r/295.html"
    assert rec.never_passed and not rec.intermittent
    assert rec.fails_in_window == 4
    assert rec.window_builds == 6
    assert rec.occurrences == [295, 294, 293, 292]
    assert rec.currently_failing


def test_recurring_failure_not_in_the_last_build():
    """t_flaky fails in 295, 293 and 290 but passes in the latest build 296."""
    f1 = failure("t_flaky", [{"py/id": 1}], urls={"json://295": "https://r/295.html"})
    f2 = failure("t_flaky", [{"py/id": 2}], urls={"json://293": "https://r/293.html"})
    f3 = failure("t_flaky", [{"py/id": 3}], urls={"json://290": "https://r/290.html"})
    builds = [
        build(296, "SUCCESS"),
        build(295, "UNSTABLE", failures={"t_flaky": f1}),
        build(294, "SUCCESS"),
        build(293, "UNSTABLE", failures={"t_flaky": f2}),
        build(291, "SUCCESS"),
        build(290, "UNSTABLE", failures={"t_flaky": f3}),
    ]
    project = collect.parse_projects(CONF_JS)[0]
    tests = collect.parse_tests(
        json.dumps(
            {
                "py/tuple": [
                    {"t_flaky": {"num": 7, "num_pass": 4, "num_fail": 3, "num_skip": 0}}
                ]
            }
        )
    )
    status = collect.summarize(project, collect.parse_cache(cache_doc(builds)), tests)
    (rec,) = status.failures
    assert rec.streak == 0
    assert not rec.currently_failing
    assert rec.intermittent
    assert rec.fails_in_window == 3
    assert rec.window_builds == 6
    assert rec.occurrences == [295, 293, 290]
    assert rec.builds_since_last_fail == 1
    assert rec.last_build_id == 295
    assert rec.report_url == "https://r/295.html"
    assert rec.first_failed_build == 290


def test_running_build_is_ignored_and_pass_zero_is_suspect():
    builds = [
        build(5, "RUNNING", passed=0),
        build(4, "UNSTABLE", passed=0, skipped=0, failures={"UNDEFINED": {"py/id": 1}}),
        build(3, "SUCCESS"),
    ]
    project = collect.parse_projects(CONF_JS)[0]
    status = collect.summarize(project, collect.parse_cache(cache_doc(builds)))
    assert status.failures == []
    assert "pass=0" in status.suspect and "UNDEFINED" in status.suspect


def test_single_failing_build_without_stats():
    builds = [build(1, "FAILURE", failures={"t": {"py/id": 1}})]
    project = collect.parse_projects(CONF_JS)[0]
    (rec,) = collect.summarize(project, collect.parse_cache(cache_doc(builds))).failures
    assert rec.streak == 1 and not rec.never_passed


def test_collect_from_directory_and_stale_cache(tmp_path):
    (tmp_path / "cache").mkdir()
    (tmp_path / "conf.js").write_text(CONF_JS)
    doc = cache_doc([build(1, "FAILURE", failures={"t": {"py/id": 1}})])
    for p in collect.parse_projects(CONF_JS):
        (tmp_path / "cache" / f"{p.project}.json").write_text(doc)
    old = tmp_path / "cache" / "NetworkManager-1.54-c9s.json"
    past = time.time() - 5 * 86400
    os.utime(old, (past, past))
    statuses = collect.collect(collect.Source(str(tmp_path)))
    by_name = {s.project.name: s for s in statuses}
    assert len(by_name["main-rhel10.x"].failures) == 1
    assert by_name["1.54-c9s"].failures == []
    assert "older" in by_name["1.54-c9s"].warning


def test_missing_cache_file_is_a_warning(tmp_path):
    (tmp_path / "cache").mkdir()
    (tmp_path / "conf.js").write_text(CONF_JS)
    statuses = collect.collect(collect.Source(str(tmp_path)))
    assert all("cannot read cache" in s.warning for s in statuses)

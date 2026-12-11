import datetime

import collect
import detect
import render
import testinfo

FEATURE = '''Feature: ipv6

    @RHEL-1
    @ver/rhel/9+=1.54.4.4
    @internal_DHCP
    @my_test
    Scenario: nmcli - ipv6 - something
    * Commentary
        """
        ISP gives only a prefix.
        NM must accept it.
        """
    * Do something

    @other_test
    Scenario: other
    * Do something else
'''


def test_find_scenarios(tmp_path):
    d = tmp_path / "features" / "scenarios"
    d.mkdir(parents=True)
    (d / "ipv6.feature").write_text(FEATURE)
    (sc,) = testinfo.find_scenarios(str(tmp_path), "my_test")
    assert sc["tags"] == [
        "@RHEL-1",
        "@ver/rhel/9+=1.54.4.4",
        "@internal_DHCP",
        "@my_test",
    ]
    assert sc["title"].startswith("Scenario: nmcli - ipv6")
    assert sc["commentary"] == "ISP gives only a prefix. NM must accept it."
    assert testinfo.find_scenarios(str(tmp_path), "missing") == []
    (other,) = testinfo.find_scenarios(str(tmp_path), "other_test")
    assert other["commentary"] == ""


def make_detection():
    rec = collect.FailureRecord(
        "p",
        "1.54.el9-rhel9.9",
        "downstream",
        "t_pd",
        4,
        True,
        None,
        295,
        "http://b/295",
        292,
        "http://r",
        collect.TestStats(15, 0, 4, 11),
    )
    proj = collect.Project("p", "1.54.el9-rhel9.9", "RedHat CI", "downstream")
    suspect = collect.ProjectStatus(proj, None, [], suspect="no test passed (pass=0)")
    return detect.Detection([detect.Finding("t_pd", [rec])], [suspect], ["x|gone"])


def test_render_with_and_without_model_result():
    det = make_detection()
    result = {
        "category": "backport_or_gate",
        "confidence": "medium",
        "summary": "fix missing",
        "evidence": [
            {"quote": "line", "source": "log"},
            {"quote": "bad", "source": None},
        ],
        "next_step": "check",
        "model": "m",
        "unverified_evidence": True,
    }
    now = datetime.datetime(2026, 12, 11, 12, 0)
    text = render.render(det, {"t_pd": result}, {}, ["w1"], now)
    assert "# NMCI watcher report 2026-12-11 12:00" in text
    assert "| `t_pd` | 1.54.el9-rhel9.9 | 4 | backport_or_gate (medium) |" in text
    assert "## Downstream nightly" in text
    assert "(not found)" in text and "not found in the log" in text
    assert "## Build or infrastructure suspects" in text
    assert "## No longer failing" in text and "- `gone` in x" in text
    assert "- w1" in text
    plain = render.render(det, {}, {"t_pd": "no report URL"}, [], now)
    assert "not analysed: no report URL" in plain

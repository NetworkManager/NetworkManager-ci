import collect
import detect
import pytest
import report_fetch
import triage


class Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


def ok(content):
    return Resp(200, {"choices": [{"message": {"content": content}}]})


class Session:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.models = []

    def post(self, url, headers, json, timeout):
        self.models.append(json["model"])
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def client(*responses):
    session = Session(*responses)
    return triage.Client("k", session=session, sleep=lambda s: None), session


def make_finding(stats=None):
    rec = collect.FailureRecord(
        project="p",
        project_name="1.54.el9-rhel9.9",
        kind="downstream",
        test="t_pd",
        streak=4,
        permanent=True,
        bugzilla=None,
        last_build_id=295,
        last_build_url="u",
        first_failed_build=292,
        report_url="r",
        stats=stats or collect.TestStats(15, 0, 4, 11),
    )
    return detect.Finding("t_pd", [rec])


def make_excerpt():
    return report_fetch.Excerpt(
        error_text="ASSERT FAILED: nmcli exited with 4",
        traceback_tail="",
        journal="<warn>  [1.0] dhcp6 (testX6): no address received in managed mode",
        nm_version="1.54.4-4.el9_9",
        device="testX6",
        hint="assertion failure",
    )


GOOD = (
    '{"category": "backport_or_gate", "confidence": "high", "summary": "s", '
    '"evidence": ["<warn>  [1.0] dhcp6 (testX6): no address received in managed mode"], '
    '"next_step": "check the changelog"}'
)


def test_parse_result_variants():
    assert triage.parse_result("no json here") is None
    assert triage.parse_result("{broken") is None
    fenced = triage.parse_result("```json\n" + GOOD + "\n```")
    assert fenced["category"] == "backport_or_gate"
    bad = triage.parse_result('{"category": "magic", "confidence": "sure"}')
    assert bad["category"] == "unknown" and bad["confidence"] == "low"
    assert bad["category_valid"] is False


def test_evidence_is_verified_against_facts_and_log():
    result = triage.parse_result(GOOD)
    result["evidence"] += ["history of this test: 15 builds", "invented line"]
    checked = triage.check_result(
        result,
        "history of this test: 15 builds",
        "<warn>  [1.0] dhcp6 (testX6):  no address received in managed mode",
    )
    sources = [c["source"] for c in checked["evidence"]]
    assert sources == ["log", "facts", None]
    assert checked["confidence"] == "low" and checked["unverified_evidence"]


def test_risky_advice_is_flagged():
    result = triage.parse_result(
        GOOD.replace("check the changelog", "increase the timeout to 60")
    )
    checked = triage.check_result(
        result, "", "<warn>  [1.0] dhcp6 (testX6): no address received in managed mode"
    )
    assert checked["risky_suggestion"]


def test_cache_key_ignores_numbers_but_not_the_test():
    f = make_finding()
    a = make_excerpt()
    b = make_excerpt()
    b.error_text = (
        "ASSERT FAILED: nmcli exited with 4 uuid 0f7c963a-b886-41cc-bfd8-375984bd153b"
    )
    a.error_text = (
        "ASSERT FAILED: nmcli exited with 4 uuid 11111111-2222-3333-4444-555555555555"
    )
    assert triage.cache_key(f, a) == triage.cache_key(f, b)
    f2 = make_finding()
    f2.test = "other"
    assert triage.cache_key(f, a) != triage.cache_key(f2, a)


def test_facts_mention_never_passed_and_version():
    facts = triage.build_facts(make_finding(), make_excerpt(), [])
    assert "never passed" in facts
    assert "1.54.4-4.el9_9" in facts
    assert "DOWNSTREAM" in facts


def test_client_retries_on_429_then_succeeds():
    c, session = client(Resp(429), Resp(503), ok("hello"))
    assert c.chat("m", "s", "u") == "hello"
    assert c.calls == 3


def test_client_gives_up_after_retries():
    c, _ = client(*[Resp(429)] * 4)
    with pytest.raises(triage.ModelError):
        c.chat("m", "s", "u")


def test_client_auth_error_is_not_retried():
    c, session = client(Resp(401))
    with pytest.raises(triage.ModelError):
        c.chat("m", "s", "u")
    assert c.calls == 1


def test_triage_full_flow_and_fallback_model():
    c, session = client(ok("not json"), ok("still not json"), ok(GOOD))
    result = triage.triage(c, make_finding(), make_excerpt(), [], ["m1", "m2"], "sys")
    assert result["model"] == "m2"
    assert result["category"] == "backport_or_gate"
    assert result["confidence"] == "high"
    assert session.models == ["m1", "m1", "m2"]


def test_triage_empty_content_then_unknown_when_all_fail():
    c, _ = client(ok(""), ok(""), Resp(401))
    result = triage.triage(c, make_finding(), make_excerpt(), [], ["m1", "m2"], "sys")
    assert result["category"] == "unknown" and result["model"] is None
    assert "m1" in result["summary"] and "m2" in result["summary"]

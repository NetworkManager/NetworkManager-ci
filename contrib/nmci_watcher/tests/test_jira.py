import jira


class Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


class Session:
    def __init__(self, routes):
        self.routes = routes
        self.urls = []

    def get(self, url, **kwargs):
        self.urls.append(url)
        for part, resp in self.routes.items():
            if part in url:
                return resp
        return Resp(404, {})


TICKET = {
    "fields": {
        "summary": "NM can't handle PD only networks",
        "status": {"name": "Release Pending"},
        "fixVersions": [{"name": "rhel-9.10"}],
        "versions": [{"name": "rhel-9.8"}],
        jira.FIELD_NVR: "NetworkManager-1.54.4-4.el9",
        jira.FIELD_ERRATA: "https://errata/1",
        jira.FIELD_LINKS: "[https://gitlab.freedesktop.org/NetworkManager/NetworkManager/-/merge_requests/2572|https://gitlab.freedesktop.org/NetworkManager/NetworkManager/-/merge_requests/2572]",
        "issuelinks": [
            {
                "type": {"name": "Work item split"},
                "outwardIssue": {
                    "key": "NMT-1",
                    "fields": {"status": {"name": "Testing"}},
                },
            }
        ],
    }
}
MR = {
    "state": "merged",
    "target_branch": "nm-1-54",
    "merged_at": "2026-10-28T10:00:00Z",
    "title": "core: dhcp6: support PD",
}


def test_ticket_keys_from_tags():
    scenarios = [
        {"tags": ["@RHEL-1", "@rhbz123", "@ver+=1.2", "@NMT-7", "@RHELDOCS-5"]},
        {"tags": ["@RHEL-1", "@RHEL-2", "@RHEL-3"]},
    ]
    assert jira.ticket_keys(scenarios) == ["RHEL-1", "NMT-7"]


def test_parse_nvr():
    n = jira.parse_nvr("NetworkManager-1.54.4-4.el9_9")
    assert n["version"] == (1, 54, 4) and n["release"] == 4 and n["dist"] == "el9_9"
    n = jira.parse_nvr("1.54.4-34146.copr.e3e53e8318.el9")
    assert n["release"] == 34146 and n["dist"] == "el9"
    assert jira.parse_nvr("NetworkManager-libreswan-1.2.28-1.el9")["version"] == (
        1,
        2,
        28,
    )
    assert jira.parse_nvr("garbage") is None


def test_compare_nvr_different_stream():
    text = jira.compare_nvr("1.54.4-4.el9_9", "NetworkManager-1.54.4-4.el9")
    assert "same version and release number" in text
    assert "different stream" in text


def test_compare_nvr_older_and_ok():
    assert "older" in jira.compare_nvr("1.54.3-9.el9", "NetworkManager-1.54.4-4.el9")
    assert "not older" in jira.compare_nvr(
        "1.54.4-5.el9", "NetworkManager-1.54.4-4.el9"
    )
    assert "different stream" in jira.compare_nvr(
        "1.54.5-1.el9_9", "NetworkManager-1.54.4-4.el9"
    )
    assert jira.compare_nvr("x", "y") is None


def test_context_facts_with_ticket_and_mr():
    session = Session(
        {
            "/rest/api/2/issue/RHEL-1": Resp(200, TICKET),
            "NetworkManager%2FNetworkManager/merge_requests/2572": Resp(200, MR),
        }
    )
    lines = jira.context_facts(["RHEL-1"], ("a", "b"), "1.54.4-4.el9_9", session)
    text = "\n".join(lines)
    assert (
        "Jira RHEL-1: NM can't handle PD only networks [status Release Pending]" in text
    )
    assert "fix version rhel-9.10" in text
    assert "fixed in build: NetworkManager-1.54.4-4.el9" in text
    assert "different stream" in text
    assert "linked Work item split: NMT-1 [Testing]" in text
    assert "NetworkManager!2572 merged on 2026-10-28 into nm-1-54" in text
    assert text.count("NetworkManager!2572") == 1


def test_context_facts_survives_errors():
    session = Session({"/rest/api/2/issue/RHEL-1": Resp(401, {})})
    assert jira.context_facts(["RHEL-1"], ("a", "b"), None, session) == []


def test_credentials(monkeypatch, tmp_path):
    monkeypatch.delenv("JIRA_EMAIL", raising=False)
    monkeypatch.delenv("JIRA_API_TOKEN", raising=False)
    assert jira.read_credentials(str(tmp_path / "none")) is None
    path = tmp_path / "jira"
    path.write_text("me@example.com\nsecret\n")
    assert jira.read_credentials(str(path)) == ("me@example.com", "secret")
    monkeypatch.setenv("JIRA_EMAIL", "env@example.com")
    monkeypatch.setenv("JIRA_API_TOKEN", "tok")
    assert jira.read_credentials(str(path)) == ("env@example.com", "tok")

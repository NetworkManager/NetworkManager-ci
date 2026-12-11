import gitlab

FEATURE = "features/scenarios/ipv6.feature"


def d(*lines):
    return "@@ -1,9 +1,9 @@\n" + "\n".join(lines)


TAGS_CHANGED = d(
    " ",
    "     @RHEL-1",
    "-    @ver/rhel/9+=1.54.4.4",
    "+    @rhelver+=9.10 @ver/rhel/9+=1.54.4.4",
    "     @internal_DHCP",
    "     @my_test",
    "     Scenario: nmcli - something",
    "     * Do something",
)
CONTEXT_ONLY_NEIGHBOUR = d(
    "     @my_test",
    "     Scenario: nmcli - something",
    "     * Do something",
    " ",
    "+    @new_test",
    "+    Scenario: nmcli - brand new",
    "+    * Do other",
)
STEP_CHANGED = d(
    "     @my_test",
    "     Scenario: nmcli - something",
    "-    * Do something",
    "+    * Do something else",
    " ",
    "     @other",
)
NEW_BEFORE = d(
    "+    @new_test",
    "+    Scenario: new",
    " ",
    "     @my_test",
    "     Scenario: nmcli - something",
    "     * Do something",
)


def test_touches_test_rules():
    assert gitlab.touches_test(FEATURE, TAGS_CHANGED, "my_test")
    assert gitlab.touches_test(FEATURE, STEP_CHANGED, "my_test")
    assert not gitlab.touches_test(FEATURE, CONTEXT_ONLY_NEIGHBOUR, "my_test")
    assert not gitlab.touches_test(FEATURE, NEW_BEFORE, "my_test")
    assert gitlab.touches_test(FEATURE, CONTEXT_ONLY_NEIGHBOUR, "new_test")
    assert not gitlab.touches_test(FEATURE, TAGS_CHANGED, "my_test_extra")


def test_mapper_and_other_files():
    mapper = d("     - other:", "+    - my_test:", "+        feature: ipv6")
    assert gitlab.touches_test("mapper.yaml", mapper, "my_test")
    assert not gitlab.touches_test("README.md", mapper, "my_test")
    assert not gitlab.touches_test("run/x.sh", "@@ -1 +1 @@\n+my_test", "my_test")


class Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


class Session:
    def __init__(self):
        self.urls = []

    def get(self, url, params=None, timeout=None):
        self.urls.append(url)
        if (
            url.endswith("/merge_requests")
            and params
            and params.get("state") == "merged"
        ):
            return Resp(
                200,
                [
                    {
                        "iid": 3,
                        "title": "ipv6: skip",
                        "author": {"username": "vb"},
                        "target_branch": "main",
                        "merged_at": "2026-12-11T14:50:24.960Z",
                    }
                ],
            )
        if url.endswith("/merge_requests/3/changes"):
            return Resp(200, {"changes": [{"new_path": FEATURE, "diff": STEP_CHANGED}]})
        if url.endswith("/merge_requests"):
            return Resp(
                200,
                [
                    {
                        "iid": 1,
                        "title": "unrelated",
                        "author": {"username": "a"},
                        "created_at": "2026-12-08T10:00:00Z",
                        "updated_at": "2026-12-09T10:00:00Z",
                    },
                    {
                        "iid": 2,
                        "title": "ipv6: skip the PD-only test",
                        "author": {"username": "bob"},
                        "created_at": "2026-12-08T16:59:16Z",
                        "updated_at": "2026-12-09T10:00:00Z",
                        "description": "RHEL 9.9\nlacks the backport",
                        "draft": True,
                    },
                ],
            )
        if url.endswith("/merge_requests/1/changes"):
            return Resp(
                200,
                {"changes": [{"new_path": FEATURE, "diff": CONTEXT_ONLY_NEIGHBOUR}]},
            )
        if url.endswith("/merge_requests/2/changes"):
            return Resp(200, {"changes": [{"new_path": FEATURE, "diff": TAGS_CHANGED}]})
        return Resp(404, {})


def test_finds_only_mrs_that_edit_the_test():
    session = Session()
    index = gitlab.OpenMrs(session)
    lines = [x for x in gitlab.context_lines("my_test", index) if "open merge" in x]
    assert len(lines) == 1
    assert "NetworkManager-ci!2 (draft) by bob" in lines[0]
    assert "RHEL 9.9 lacks the backport" in lines[0]


def test_lists_are_fetched_once_and_errors_are_harmless():
    session = Session()
    index = gitlab.OpenMrs(session)
    index.touching("a")
    index.touching("b")
    assert sum(u.endswith("/merge_requests") for u in session.urls) == 1

    class Broken:
        def get(self, *a, **k):
            return Resp(500, {})

    assert gitlab.OpenMrs(Broken()).touching("x") == []


def test_recently_merged_is_compared_with_the_latest_build():
    import datetime as dt

    index = gitlab.OpenMrs(Session())
    before = dt.datetime(2026, 12, 11, 11, 0, tzinfo=dt.timezone.utc)
    after = dt.datetime(2026, 12, 11, 16, 0, tzinfo=dt.timezone.utc)
    lines = gitlab.context_lines("my_test", index, before)
    merged = [x for x in lines if "recently merged" in x][0]
    assert "NetworkManager-ci!3 by vb into main on 2026-12-11 14:50 UTC" in merged
    assert "merged after the latest build" in merged
    lines = gitlab.context_lines("my_test", index, after)
    assert "already had it" in [x for x in lines if "recently merged" in x][0]
    assert any("open merge request" in x for x in lines)

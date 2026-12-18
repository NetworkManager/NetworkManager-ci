import json

import notify


class FakeSession:
    def __init__(self, status=200, text="ok"):
        self.posts = []
        self.status = status
        self.text = text

    def post(self, url, json=None, timeout=None):
        self.posts.append((url, json))
        return type("Resp", (), {"status_code": self.status, "text": self.text})()


def result(category="infra", confidence="medium", summary="Repo is gone. Bye."):
    return {
        "category": category,
        "confidence": confidence,
        "summary": summary,
        "evidence": [],
        "next_step": "check",
    }


def test_message_skipped_when_no_news():
    assert (
        notify.build_message("2026-12-18", {"failing": 3, "recurring": 1}, [], [], [])
        is None
    )


def test_message_new_changed_resolved():
    text = notify.build_message(
        "2026-12-18",
        {"failing": 3, "recurring": 1},
        [{"test": "t_a", "projects": ["1.54-c9s"], "result": result()}],
        [
            {
                "test": "t_b",
                "old_category": "flaky",
                "old_confidence": "low",
                "result": result("environment", "high"),
            }
        ],
        ["t_gone"],
        "http://report",
    )
    assert "*NMCI watcher 2026-12-18*" in text
    assert "3 failing, 1 recurring; 1 new, 1 changed, 1 resolved" in text
    assert "`t_a` (1.54-c9s) — *infra (medium)*: Repo is gone." in text
    assert "`t_b` — flaky (low) → *environment (high)*" in text
    assert "`t_gone`" in text
    assert "Full report: http://report" in text


def test_new_finding_without_result_and_unclassified_change():
    text = notify.build_message(
        "2026-12-18",
        {"failing": 1, "recurring": 0},
        [{"test": "t_x", "projects": ["p"], "result": None}],
        [
            {
                "test": "t_y",
                "old_category": None,
                "old_confidence": "low",
                "result": result(),
            }
        ],
        [],
        None,
    )
    assert "`t_x` (p) — not classified" in text
    assert "`t_y` — not classified → *infra (medium)*" in text
    assert "Full report" not in text


def test_send_posts_text_and_reports_errors():
    session = FakeSession()
    notify.send("http://hook", "hello", session=session)
    assert session.posts == [("http://hook", {"text": "hello"})]

    session = FakeSession(status=404, text="nope")
    try:
        notify.send("http://hook", "hello", session=session)
        assert False, "should raise"
    except notify.NotifyError as exc:
        assert "404" in str(exc)


def test_read_webhook_from_param_file_env_or_default(tmp_path, monkeypatch):
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert notify.read_webhook("http://hook") == "http://hook"
    path = tmp_path / "hook"
    path.write_text("http://from-file\n")
    assert notify.read_webhook(str(path)) == "http://from-file"
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "http://from-env")
    assert notify.read_webhook() == "http://from-env"
    monkeypatch.delenv("SLACK_WEBHOOK_URL")
    (tmp_path / ".config" / "nmci-watcher").mkdir(parents=True)
    (tmp_path / ".config" / "nmci-watcher" / "slack-webhook").write_text(
        "http://default-file"
    )
    assert notify.read_webhook() == "http://default-file"

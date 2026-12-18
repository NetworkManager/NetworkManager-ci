import json

import collect
import notify
import watcher
from conftest import CONF_JS, build, cache_doc, failure


def make_source(tmp_path):
    (tmp_path / "cache").mkdir(parents=True)
    (tmp_path / "conf.js").write_text(CONF_JS)
    f = failure("t_x", [{"py/id": 1}], urls={"json://1": "http://r/1"})
    doc = cache_doc([build(1, "FAILURE", failures={"t_x": f})])
    for p in collect.parse_projects(CONF_JS):
        (tmp_path / "cache" / f"{p.project}.json").write_text(doc)
    return tmp_path


BASE_ARGS = ["--no-llm", "--no-jira", "--no-gitlab", "--no-slack"]


def test_defaults_enable_all_context():
    args = watcher.parse_args([])
    assert not args.no_llm and not args.no_jira and not args.no_gitlab
    assert not args.no_slack


def test_main_without_model_writes_report_and_state(tmp_path, capsys):
    src = make_source(tmp_path / "stats")
    state_dir = tmp_path / "state"
    rc = watcher.main(["--source", str(src), "--state-dir", str(state_dir)] + BASE_ARGS)
    assert rc == 0
    report = (src / "watcher" / "latest.md").read_text()
    assert "`t_x`" in report and "not classified by a model" in report
    assert (state_dir / "state.json").exists()
    # the run log has one entry with the finding
    entry = json.loads((state_dir / "runs.jsonl").read_text().splitlines()[0])
    assert entry["failing"] == 1  # one finding, reported in three projects
    assert entry["notified"] is None
    assert entry["new"] == ["t_x"]
    assert entry["findings"][0]["test"] == "t_x"
    assert "new" in entry["findings"][0]["flags"]
    assert len(entry["findings"][0]["projects"]) == 3
    # second run: the failure is known now
    watcher.main(
        ["--source", str(src), "--state-dir", str(state_dir)] + BASE_ARGS + ["--stdout"]
    )
    assert "flags: new" not in capsys.readouterr().out


def test_main_stdout_writes_nothing(tmp_path, capsys):
    src = make_source(tmp_path / "stats")
    watcher.main(
        [
            "--source",
            str(src),
            "--state-dir",
            str(tmp_path / "st"),
            "--no-llm",
            "--stdout",
            "--no-slack",
        ]
    )
    assert "NMCI watcher report" in capsys.readouterr().out
    assert not (src / "watcher").exists()
    assert not (tmp_path / "st").exists()


def test_notification_only_when_there_is_news(tmp_path, monkeypatch):
    src = make_source(tmp_path / "stats")
    state_dir = tmp_path / "state"
    sent = []
    monkeypatch.setattr(
        notify, "send", lambda hook, text, session=None: sent.append(text)
    )
    args = [
        "--source",
        str(src),
        "--state-dir",
        str(state_dir),
        "--slack-webhook",
        "http://hook",
    ] + BASE_ARGS[:-1]
    # first run: the failure is new -> one notification
    watcher.main(args)
    (text,) = sent
    assert "`t_x`" in text and "1 new" in text
    # second run: nothing new -> no notification
    watcher.main(args)
    assert len(sent) == 1
    # and the run log recorded both runs
    lines = (state_dir / "runs.jsonl").read_text().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["notified"] is True
    assert json.loads(lines[1])["notified"] is False

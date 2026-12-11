import collect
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


def test_defaults_enable_all_context():
    args = watcher.parse_args([])
    assert not args.no_llm and not args.no_jira and not args.no_gitlab


def test_main_without_model_writes_report_and_state(tmp_path, capsys):
    src = make_source(tmp_path / "stats")
    state_dir = tmp_path / "state"
    rc = watcher.main(
        [
            "--source",
            str(src),
            "--state-dir",
            str(state_dir),
            "--no-llm",
            "--no-jira",
            "--no-gitlab",
        ]
    )
    assert rc == 0
    report = (src / "watcher" / "latest.md").read_text()
    assert "`t_x`" in report and "not classified by a model" in report
    assert (state_dir / "state.json").exists()
    # second run: the failure is known now
    watcher.main(
        [
            "--source",
            str(src),
            "--state-dir",
            str(state_dir),
            "--no-llm",
            "--no-jira",
            "--no-gitlab",
            "--stdout",
        ]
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
        ]
    )
    assert "NMCI watcher report" in capsys.readouterr().out
    assert not (src / "watcher").exists()
    assert not (tmp_path / "st").exists()

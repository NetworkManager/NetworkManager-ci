# NMCI watcher

Reads the nm_ci_stats cache, finds failing RHEL and CentOS Stream tests,
classifies them with a free EnMaaS model and writes a markdown report.
It only reads: it never runs tests, never pushes, never edits the repo.

Design, rules and operation: [docs/nmci-watcher.md](../../docs/nmci-watcher.md).

```
python3 -m venv ~/nmci-watch/venv
~/nmci-watch/venv/bin/pip install -r requirements.txt

# on the stats host (reads ~/public_html/nm_ci_stats, writes watcher/ next to it)
~/nmci-watch/venv/bin/python watcher.py

# from anywhere, print the report only
python3 watcher.py --source https://tools.lab.eng.brq2.redhat.com/~vbenes/nm_ci_stats \
    --stdout --key-file ~/.config/nmci-watcher/enmaas.key

# without the model (collect and detect only)
python3 watcher.py --no-llm --stdout
```

Tests: `pip install pytest && python3 -m pytest contrib/nmci_watcher/tests`
(they are not part of the GitLab CI unit test job, which runs `nmci` only).

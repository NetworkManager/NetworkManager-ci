# NMCI watcher

Robot that reads the nm_ci_stats results once a day, finds the failing RHEL and
CentOS Stream tests, classifies each failure with a free model and writes a
markdown report. Code: `contrib/nmci_watcher/`.

It only reads. It never runs tests, never pushes, never creates MRs or Jira
issues. The tests are used to verify merge requests, so they must stay strict:
the robot reports, a human decides.

## What it does

```
cache JSON -> collect -> detect -> fetch+trim report -> triage (model) -> markdown
```

1. **collect**: reads `conf.js` and `cache/<project>.json` (+ `-tests.json`)
   from the stats directory. Fedora projects are excluded. Cache files older
   than two days are ignored with a warning.
2. **detect** (no model): new and persistent failures, streak, the `permanent`
   flag, `never_passed` (0 passes and some skips in the history of the test, i.e.
   it has only just started to run), `intermittent`, the same test failing in
   several projects, builds with pass=0 or `UNDEFINED` (infra suspects).
   Order: downstream, upstream on RHEL, CentOS; then the longest streak.
3. **fetch and trim**: downloads the FAIL report (no login needed) and keeps the
   error message, the traceback tail and a filtered NetworkManager journal
   (warnings, errors and info lines about the failing device, no trace/debug).
4. **context** (read only, optional): the Jira tickets named in the tags of the
   scenario (`@RHEL-...`, `@NMT-...`): status, fix version, the build that has
   the fix, errata, linked issues, and the merge requests of the fix. The tested
   NVR is compared with the build that has the fix, including the dist tag
   (`el9` vs `el9_9` is a different stream, the fix is then not confirmed).
   Open merge requests of NetworkManager-ci that edit the test (its tags, steps
   or `mapper`) are listed, so the report points at work that is already going on.
   The date of the first failing build is added. Jira needs credentials (see
   below), GitLab is public. Without Jira credentials only the Jira part is skipped.
5. **triage**: one request per failing test to an EnMaaS model. The prompt is
   `prompts/triage.md`, the input are facts computed by code plus the trimmed
   log, plus tags and the Commentary of the scenario from `features/`.
   Categories: `nm_regression`, `backport_or_gate`, `test_bug`, `environment`,
   `infra`, `flaky`, `unknown`.
6. **checks on the answer**: every quoted evidence line must exist in the facts
   or the log, otherwise the confidence is set to low and the report says so.
   Advice that sounds like weakening the test (xfail, longer timeout, skip) is
   flagged. Results are cached for 7 days by test, kind and normalised error.
7. **report**: `YYYY-MM-DD.md` and `latest.md`, by default in
   `<stats dir>/watcher/`, so it is visible next to `stats.html`.

State is kept in `~/nmci-watch/state.json` (failures seen before, triage cache).

## Rules

- Read only. No `test_run.sh`, `run/runtest.sh`, `run/runfeature.sh`,
  `prepare/vethsetup.sh` or anything that changes networking.
- The model must never suggest weakening a test, adding xfail, raising a timeout
  or skipping a test to make it pass. It may name a wrong version gate as a
  possible cause to verify.
- Tests tagged `gate` and all downstream failures are report only, always.
- Secrets never go to logs, reports or prompts.
- A model answer is a hint. Low confidence and `unknown` are normal and are
  shown as such.

## Models (EnMaaS)

Endpoint `https://api.enmaas.devshift.net/v1` (OpenAI compatible).

- Only free ($0) models are used, so the monthly budget is not touched.
  Primary `rits/thinkingmachines/Inkling-2-Small`, fallback
  `rits/meta-models/Muse-Spark-Open-816B-A42B-NVFP4`.
- DeepSeek and GLM are not allowed (Chinese origin, forbidden by US government
  rules for our use). Claude and other paid models are not used.
- Both models spend tokens on reasoning before the answer, so `max_tokens` is
  3000. An empty `content` is treated as a failed attempt.
- Rate limits (`429 qos_rate_limited`) are retried with back-off (5, 20, 60 s).
- Keys are for individual use only. Service accounts for headless use are not
  available yet (expected end of 2026 or 2027 Q1). The robot runs under the
  personal user of its owner, never in the shared `nmt` user or in CI. Ask in
  #forum-enmaas whether a personal key in cron is fine until service accounts
  exist, and ask to be put on the waiting list.
- Jira: env `JIRA_EMAIL` and `JIRA_API_TOKEN`, or the file
  `~/.config/nmci-watcher/jira` (e-mail on the first line, token on the second,
  chmod 600). Use a scoped read-only Atlassian API token (`read:jira-work`),
  not a full token. `--no-jira` and `--no-gitlab` switch the context off.
- Key: env `ENMAAS_API_KEY` or `~/.config/nmci-watcher/enmaas.key` (chmod 600),
  `--key-file` overrides. A leaked key can be revoked at
  https://devservices.dpp.openshift.com/support/enmaas.

Measured on 2026-12-11 (3 failures): Inkling answers in about 6 s, returns valid
JSON and did not invent evidence. Results matched the manual analysis
(`backport_or_gate` for a new test that expects a fix missing in the package,
`environment` for the simulated wifi, `unknown` when the log is too thin).
This is a small sample. Watch the reports for wrong confident answers and switch
the primary model to Muse Spark if Inkling is not good enough.

## Running

```
python3 -m venv ~/nmci-watch/venv && ~/nmci-watch/venv/bin/pip install -r contrib/nmci_watcher/requirements.txt
~/nmci-watch/venv/bin/python contrib/nmci_watcher/watcher.py             # on the stats host
python3 contrib/nmci_watcher/watcher.py --source <stats URL> --stdout    # from anywhere
python3 contrib/nmci_watcher/watcher.py --no-llm --stdout                # no model
```

Options: `--only TEST` (repeatable), `--model` (repeatable), `--max-calls`,
`--state-dir`, `--out-dir`, `--verify-tls`.

### Scheduling on the stats host

Run it as the user that owns `~/public_html/nm_ci_stats` (tools.lab.eng.brq2,
RHEL 9.8, Python 3.9). The cache is rewritten every 25 minutes by `jdcron.sh`
(user crontab), so the watcher can run at any time. A daily run in the morning
covers the nightly jobs. Example systemd user units are in
`contrib/nmci_watcher/systemd/`:

```
mkdir -p ~/nmci-watch && python3 -m venv ~/nmci-watch/venv
git clone --depth 1 https://gitlab.freedesktop.org/NetworkManager/NetworkManager-ci.git ~/nmci-watch/features-repo
~/nmci-watch/venv/bin/pip install -r contrib/nmci_watcher/requirements.txt
cp contrib/nmci_watcher/systemd/nmci-watcher.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now nmci-watcher.timer
loginctl enable-linger $USER
```

The unit expects the code in `~/nmci-watch/repo/contrib/nmci_watcher` and a
shallow checkout in `~/nmci-watch/features-repo` (`--repo`, only read for the
test tags and Commentary), which is fast-forwarded before every run. Once the
code is merged, point `ExecStart` to `features-repo` as well. `/home` on that
host is nearly full: the venv needs about 45 MB, the shallow clone 17 MB.

## Data format

`cache/<project>.json` is written by jsonpickle: `{"py/tuple": [[Build, ...]]}`,
newest build first. Repeated objects are `{"py/id": N}` references, so the code
collects the full `Build` and `Failure` objects by walking the document instead
of resolving ids (resolving them wrongly gives too short streaks).

- Build: `id`, `url`, `status` (SUCCESS, UNSTABLE, FAILURE, RUNNING),
  `tests_passed/failed/skipped`, `failures` (test name to Failure).
- Failure: `name`, `permanent`, `bugzilla`, `artifact_urls` (`json://<build>` to
  the HTML report).
- `<project>-tests.json`: per test `num`, `num_pass`, `num_fail`, `num_skip`.
- `UNDEFINED` with pass=0 is only a suspect for an infra problem. The real
  marker is `"reason": "infrastructure"` in the Jenkins console log.

## Later (not implemented)

- Draft MRs for clear test bugs, never for `gate` tests, downstream failures or
  changes that weaken a test. Always `glab mr create --draft`, branch
  `bot/fix-<test>`, a project-scoped token without merge rights.
- Fixes may only be verified on a disposable Beaker machine, never on the stats host.
- Delivery to Slack or mail (the Slack MCP server is read only, a webhook is needed).
- Read only Jira lookup of the bug named in `next step` (which build has the fix).

## Tooling notes

- Slack read access in the assistant: MCP server `hrungnir-slack-dev`
  (`uv tool install --system-certs --force --upgrade --python 3.12
  "hrungnir @ git+https://gitlab.cee.redhat.com/hrungnir/hrungnir-mcp.git"`,
  Python 3.12, not 3.15). On `token_revoked` run `slack_oauth_clear` and then
  `slack_authenticate`.
- The Atlassian MCP entry should point to
  `https://mcp.atlassian.com/v2/mcp` (the `/v1/mcp` endpoint is deprecated).

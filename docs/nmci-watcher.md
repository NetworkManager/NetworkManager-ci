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
   The window is the whole cached build history, not only the latest build:
   a test that fails repeatedly with passes in between is reported as
   `recurring` (with the list of failing builds) even when it passes now, so
   the report shows where a failure occurs, not just whether it occurs today.
   A single old failure that passes now is not reported, and a recurring
   failure leaves the report once its last failure is more than 10 builds
   old (it then shows under "No longer failing" once, like any other).
   Order: downstream, upstream on RHEL, CentOS; then the longest streak.
3. **fetch and trim**: downloads the FAIL report (no login needed) and keeps the
   error message, the traceback (without the list of steps that follows it), the
   last commands that exited with a non-zero code (many failures have an empty
   assertion message and the cause is only a failed `ping6` or similar there) and
   a filtered NetworkManager journal (warnings, errors and info lines about the
   failing device, no trace/debug).
4. **context** (read only, optional): the Jira tickets named in the tags of the
   scenario (`@RHEL-...`, `@NMT-...`): status, fix version, the build that has
   the fix, errata, linked issues, and the merge requests of the fix. The tested
   NVR is compared with the build that has the fix, including the dist tag
   (`el9` vs `el9_9` is a different stream, the fix is then not confirmed).
   Open merge requests of NetworkManager-ci that edit the test (its tags, steps
   or `mapper`) are listed, so the report points at work that is already going on.
   The date of the first failing build is added. Jira needs credentials (see
   below), GitLab is public. Without Jira credentials only the Jira part is skipped.
5. **triage**: one request per failing or recurring test to an EnMaaS model.
   The prompt is `prompts/triage.md`, the input are facts computed by code
   (including the list of builds the test failed in, with passes in between)
   plus the trimmed log, tags and the Commentary of the scenario from
   `features/`. Categories: `nm_regression`, `backport_or_gate`, `test_bug`,
   `environment`, `infra`, `flaky`, `unknown`.
6. **checks on the answer**: every quoted evidence line must exist in the facts
   or the log, otherwise the confidence is set to low and the report says so.
   Advice that sounds like weakening the test (xfail, longer timeout, skip) is
   flagged. Results are cached for 7 days by test, kind and normalised error.
7. **report**: `YYYY-MM-DD.md` and `latest.md`, by default in
   `<stats dir>/watcher/`, so it is visible next to `stats.html`.
8. **run log**: `<state dir>/runs.jsonl`, one JSON line per run: every finding
   with flags, verdict, model and context lines (Jira, merge requests),
   errors, model calls, what was new/changed/resolved and whether it was
   notified. This is the memory of what the system did and reported.
9. **notification** (Slack): when there is news — a new finding, a changed
   verdict or a test that stopped failing — a short message goes to the
   `nmci-watcher` Slack channel through an incoming webhook. Quiet runs send
   nothing. If the notification fails or no webhook is configured, the news
   is kept and sent by the next run. The webhook URL comes from
   `--slack-webhook`, env `SLACK_WEBHOOK_URL` or
   `~/.config/nmci-watcher/slack-webhook` (chmod 600), never from the repo.
   `--no-slack` switches it off.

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

## Slack bot (command interface)

The `nmci-watcher-bot.service` daemon polls the `nmci-watcher` channel (bot
token with the `groups:history` scope, channel id in
`~/.config/nmci-watcher/slack-channel`) and executes commands written there.
Replies go through the incoming webhook, so no `chat:write` scope is needed.
One command runs at a time; `analyze` can take minutes.

- `analyze <test>` — deep analysis of one test (see below); free text after the
  test name is passed to the analysis agent as the developer's instruction
- `analyze and do MR for <test>` — analysis, plus a draft merge request when
  the fix belongs in the test
- `<test> is solved` / `suppress <test>` — hide the finding until the test
  fails `SUPPRESS_BREAK_STREAK` (3) builds in a row again; suppressed tests
  are listed in the report section "Suppressed"
- `unsuppress <test>` — show it again
- `list` / `status` — current findings with their verdicts
- `help`

Anything that is not a known command is given to the same model with the
current findings as context (`prompts/bot.md`): it decides the action
(analyze, suppress, unsuppress, list, or a free answer) and which test the
developer means, so plain language works too.

## Deep analysis

`analysis.py` goes beyond the one-shot triage: it is an agent loop over the
same model with read-only tools. The model gets the error text of up to three
recent occurrences (same error = systematic, different = flaky), the git
history of the scenario file and the mapper entry around the first failure,
and can run whitelisted git commands (`log`, `show`, `blame`, `diff`, `grep`,
`ls-files`) in the NetworkManager-ci checkout and read files from it
(`prompts/analysis.md`). Write commands are rejected, paths cannot escape the
repository, outputs are truncated.

It answers with a root cause and, when the fix belongs in the test, an exact
edit proposal (`old_text` → `new_text` in one file). With `analyze and do MR`,
`gitlab_mr.py` applies that edit on a new `vb/watcher/<test>-<date>` branch
through the GitLab API (token with the `api` scope in
`~/.config/nmci-watcher/gitlab-token`, no git credentials needed) and opens a
**draft** merge request to `main` with the analysis as the description. The
robot never merges. For `nm_regression` it proposes a Jira/upstream report
instead of a test edit.

## Repro on Testing Farm

`repro <test>` provisions a disposable machine with the same compose and
NetworkManager build as the failing nightly and runs the test in a loop
until it fails (up to 10 attempts). Since the rework the whole loop runs
INSIDE the Testing Farm pipeline (`plan/watcher-repro.fmf`): a streamed ssh
session cannot survive the envsetup network bounce (it renames the network
devices), the tmt connect provision can. The plan carries the same testbed
preparation as the nightly (packages, the NM build from the nightly's copr
repo, vethsetup, envsetup, plus the bot's public ssh key), tmt syncs the
repo tree to the guest as `$TMT_TREE` (no clone step) and the loop is a
discover shell test (`/repro-loop`) — tests in the execute step cannot
be combined with the discover phase Testing Farm injects for `--reserve`
(tmt 1.81: "Use either 'discover' or 'execute' step to define tests").
The script exit code encodes the verdict: `pass /repro-loop` = the test
failed = reproduced, `fail` = cap reached, `2` = broken testbed (sanity
`pass` run).

The bot only submits the request — `-e nmci_repro_test=<test>`, `-e
nmci_nm_copr=<url>` (lowercase names, no spaces in values; `when:`
conditions in tmt 1.81 do not see environment variables, so the copr check
lives in the script) — and offset-polls the raw pipeline log: the
`SANITY_OK`/`ATTEMPT n passed`/`REPRO_RESULT attempts=N` markers when the
runner streams test output, the `repro-loop` result line otherwise (both
paths are unit-tested, and the plan validation test simulates the TF
reserve injection, so a runner or plan change cannot silently break
provisioning). The TF runner invokes tmt with `-v` only — test stdout
does not stream, the guest-prefixed result line is the verdict (the
markers end up in the artifacts' testout.log); the reservation hold
runs INSIDE the pipeline (the reserve-system test sleeps the reserved
time before the tmt summary). The machine stays reserved on BOTH
verdicts -- after a reproduction `analyze` investigates the live failure
state, after a "not reproduced" it is a clean machine to poke around on;
it self-releases when the reservation expires and `release` frees it
early. Only error paths cancel the request. `stop` kills the loop over
ssh so the machine stays reserved, or cancels the request during
provisioning.

Every attempt's `report_*.html` is served on the machine itself
(`run/publish_behave_logs`, httpd on port 8080, opened via the request's
`--security-group-rules`): `http://<guest>:8080/` lists the per-attempt
reports with timestamps while the machine is reserved, and the on-machine
analysis is told to compare the failing attempt with the passing ones.

### Fix verification

`verify <test> [Nx]` closes the analysis loop: it takes the fix the last
analysis proposed, creates a throwaway `vb/verify/<test>-<date>` branch
from `vb/nmci-watcher` (so the TF request runs with the watcher plan AND
the fix), and runs the test N times (default 50, capped by the 12h plan
duration and the TF pipeline limit) on a fresh machine - under load when
the repro only reproduced under load. All runs passing means the fix
holds and the draft MR is ready for review; a failing run means it does
not, with the artifacts linked for a deeper `analyze`. The machine is
always released - verification is not an investigation.


## Models (EnMaaS)

Endpoint `https://api.enmaas.devshift.net/v1` (OpenAI compatible).

- Only free ($0) models are used, so the monthly budget is not touched.
  Primary `rits/zai-org/glm-5-3` with `reasoning_effort: high` (the API also
  accepts low/medium, which use fewer reasoning tokens; without the parameter
  the model reasons adaptively, with an even higher budget than high).
  Previously Inkling-2-Small (primary) and
  Muse Spark (fallback) were used; GLM 5.3 replaced them after the owner
  confirmed it is fine for this use (served in-house by EnMaaS, data does not
  leave the company). Earlier notes excluded GLM and DeepSeek over origin
  concerns; that decision was reversed by the owner. A fallback model can
  still be added with `--model`.
- No `max_tokens` limit is sent. The reasoning models burn the whole budget
  on reasoning and return an empty `content` (`finish_reason=length`), which
  is what broke the first evaluation run. An empty `content` is still treated
  as a failed attempt.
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

### Evaluation on past failures (2026-12-11)

`contrib/nmci_watcher/evaluate.py` replays failures from the history of the cache
as they looked on the day (streak from the builds up to that build, no Jira or
merge request context, no per-test statistics), asks every model, asks the first
model once more, and writes `eval.md` and `eval.json`. What happened to the
failure later (repeated, passed again) is stored next to the answers but never
given to the model.

First run, 20 failures (`--seed 1`), before the "failed commands" were added to
the excerpt:

| | Inkling-2-Small | Muse Spark | Inkling, second run |
|---|---|---|---|
| usable JSON | 85 % | 65 % | 80 % |
| quoted evidence found in the log | 100 % of the usable | 100 % of the usable | 100 % of the usable |
| risky advice | 0 % | 0 % | 10 % |
| category `unknown` | 55 % | 85 % | 55 % |
| confidence high | 0 % | 10 % | 0 % |

Same category twice (Inkling): 70 %. The two models agree in 55 %.

What it showed:
- **Empty answers are a token budget problem.** Both models spend the whole
  `max_tokens` (3000) on reasoning and stop with `finish_reason=length` and an
  empty `content`. Reproduced on the same case 3 times for each model. This is the
  reason for most of the "no valid JSON" results. Fix first (more tokens, or ask
  for short reasoning), then measure again.
- **No invented evidence** in any usable answer, and no advice to weaken a test
  except once (flagged by the check).
- **Many `unknown` answers were honest.** The excerpt had no information, for
  example an empty `ASSERT FAILED:` (the real failure was a `ping6` with 100 %
  packet loss in the Commands sections), a `NOBOOT` result of a dracut VM without
  console output, or an after-scenario hook that failed on "important AVCs"
  without the AVCs. The failed commands were added after this run, not measured yet.
- Muse Spark is worse than Inkling here (more empty answers, more `unknown`).
  Keep it as the fallback only.
- Inkling never answers with high confidence. That is fine, the report shows the
  confidence and the evidence.

Known causes, to label the evaluation set (`eval.json` rows are in
`~/.config/opencode/worklog/nmci-watcher-eval-2026-12-11/`):
- The `both_side_NM_libreswan_*` failures of that period were a bug in
  `brew_packages` that pulled ELN 1.60 packages, which have a different glibc
  dependency. That is a packaging/infra problem, not NetworkManager and not the
  test. The models said `infra`/`environment` for two of the three and `unknown`
  for the third.
- `ipv6_prefix_delegation_managed_pd_only` on RHEL 9.9: the gate `@ver/rhel/9+=1.54.4.4`
  also matched the `el9_9` stream, where the fix is not present (RHEL-210893 is
  fixed in `1.54.4-4.el9`, 9.10). Handled by NetworkManager-ci!2203.

Limits of this evaluation: 20 cases, one seed, no labels made by hand for most
of them, no Jira context. Repeat it after each change of the prompt, the excerpt
or the model, and keep the criteria: usable JSON at least 95 %, no invented
evidence, `unknown` at most 40 %, same category twice at least 85 %.

### Re-run with GLM 5.3 (2026-12-18)

Same replay (`--seed 1`) after switching to GLM 5.3 with no `max_tokens` limit.
The cache only still held 13 of the 20 cases, and 4 reports were not
downloadable from the test machine, so 9 cases are directly comparable
(results in `~/.config/opencode/worklog/nmci-eval-glm-2026-12-18/`):

| | Inkling-2-Small (11 Dec, 20 cases) | GLM 5.3 adaptive (18 Dec, 9 cases) |
|---|---|---|
| usable JSON | 85 % | 89 % (the only miss was a network timeout, every answer that arrived parsed) |
| category `unknown` | 55 % | 22 % / 33 % |
| invented evidence | 0 | 0 |
| risky advice | 0 | 0 |
| same category twice | 70 % | 67 % |
| confidence high | 0 % | 0 % (but the daily run, with Jira/MR context, gives `high`) |

The empty-answer problem is gone (`finish_reason=length` never appeared).
`flaky` vs `environment` flips caused most of the instability; the daily runs
show concrete causes (entitlement registration, QEMU QMP, nl80211 transient
errors) with `medium` to `high` confidence, which Inkling never gave.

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

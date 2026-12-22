# NMCI watcher

A triage and debugging robot for the NetworkManager CI (NMCI) nightly runs.
It watches the `nm_ci_stats` cache, classifies failures with an in-house
model, and can be driven from a Slack channel — including deep analysis,
reproducing a failure on a disposable machine, and proposing a fix as a
draft merge request.

Two systemd user services run it on the stats host (tools):

| service | what it does |
|---|---|
| `nmci-watcher.service` (timer, daily 07:30) | reads the cache, triages every failing/recurring test, writes the markdown report, posts news to Slack |
| `nmci-watcher-bot.service` (always on) | polls the Slack channel and executes commands |

Everything runs as the owner's user with their personal API tokens
(EnMaaS, Testing Farm, Slack, GitLab) — no Kerberos anywhere, no shared
accounts. The robot is read-only towards the CI: it never runs tests on
the CI machines, never merges, never pushes to `main`. Its merge requests
are always drafts, for a human to review.

## The Slack interface

Write to the `#nmci-watcher` channel (or reply in a thread the bot
created — `this` means the test of that thread). Commands are matched
exactly first; anything else is routed by the model. Czech or English,
short or long — both work.

| command | what happens |
|---|---|
| `list` / `status` | what is currently failing or recurring, with verdicts |
| `analyze <test>` | deep analysis: reports + git history (on the reserved machine with ssh, when one exists) → root cause + fix proposal |
| `analyze and do MR for <test>` | same, plus a draft merge request for the proposed fix |
| `repro <test>` | provisions a Testing Farm machine with the same compose and NM build as the failing nightly; the whole test loop runs IN the pipeline (`plan/watcher-repro.fmf`, the `repro-loop` test) and **the machine stays reserved** after the loop, reproduced or not (self-releases after the reservation time) |
| `release <test>` | frees the machine a repro left reserved |
| `make MR <test>` | draft MR from the fix the last analysis proposed |
| `verify <test> [Nx]` | runs the test N times (default 50) on a fresh machine with the fix applied (a throwaway `vb/verify/...` branch carries the plan AND the fix); all runs pass = the fix holds; **under load** when the repro reproduced under load; the machine is released afterwards |
| `<test> is solved` | hides the finding until it fails 3 builds in a row again |
| `unsuppress <test>` | shows a suppressed test again |
| `stop` | aborts what is running: analysis stops between rounds, provisioning is cancelled, the test loop is killed (the machine stays reserved) |
| `help` | the same table, from the bot |

Short replies decide about pending offers: after a repro, `yes`/`jo`
analyzes on the machine and `no`/`ne` releases it; after an analysis
proposed a fix, `yes` creates the MR. Same-day context: a repeated
`analyze`/`repro` within 24 h reports the stored result instead of
running again — say `analyze this again` / `repro this again` to force it.

## What a debugging session looks like

```
you:   repro ipv6_multiple_default_routes_nexthop
bot:   main-rhel10.x build #2866, Beaker job J:1200657777…
bot:   provisioning RHEL-10.2-updates-20261212.1 on Testing Farm…
bot:   pipeline/provisioning… / guest-setup… / running…
bot:   :rotating_light: REPRODUCED after 2 passing attempt(s) on 10.31.43.215
       The machine stays reserved — say `analyze this` or `release this`.
you:   yes
bot:   :microscope: analyzing on the reserved machine…
       :mag: ssh: journalctl -u NetworkManager | grep -i nexthop
       …(live progress, one line per investigation step)
bot:   *Analysis* — nm_regression (high): <root cause with evidence>
       Proposed fix in features/scenarios/ipv6.feature: …
       Say `make MR this` to open a draft merge request.
you:   make MR this
bot:   Draft merge request: https://gitlab.freedesktop.org/…/!/1234
you:   release this
bot:   :recycle: released 10.31.43.215
```

## Layout

```
contrib/nmci_watcher/
├── watcher.py      # daily run: collect → detect → triage → report → notify
├── bot.py          # Slack bot: polling, commands, router, jobs, stop
├── analysis.py     # agent loop (git/read tools) + MR creation
├── smoke.py         # weekly TF integration smoke test (real machine, `pass` loop)
├── repro.py        # Testing Farm provisioning + test loop + on-machine analysis
├── triage.py       # one-shot classification (daily triage), EnMaaS client
├── collect.py      # nm_ci_stats cache reader (jsonpickle walker)
├── detect.py       # findings: streaks, recurring, freshness gate, suppression
├── render.py       # markdown report
├── notify.py       # Slack webhook sender
├── gitlab_mr.py    # draft MR through the GitLab API (no git credentials)
├── state.py        # persistent state: seen, triage cache, reserved machines…
├── runlog.py       # append-only JSONL of every daily run
├── evaluate.py     # replay past failures and score models (eval.md)
├── prompts/        # triage.md, analysis.md, repro.md, bot.md
├── systemd/        # nmci-watcher.{service,timer}, bot, ssh-agent units
└── tests/          # pytest, everything above covered
```

Full design, model notes and the evaluation results: `docs/nmci-watcher.md`.

## Running

```bash
python3 -m venv ~/nmci-watch/venv
~/nmci-watch/venv/bin/pip install -r contrib/nmci_watcher/requirements.txt
~/nmci-watch/venv/bin/python -m pytest contrib/nmci_watcher/tests -q

# daily run / bot on the stats host
systemctl --user start nmci-watcher.service

# DEPLOYING CODE CHANGES: restart ONLY via the safe-restart script -
# a bare restart kills a running job (repro/analyze/verify) silently
bash systemd/bot-safe-restart.sh          # refuses while a job runs
cat ~/nmci-watch/running.json             # what is running, one glance
bash systemd/bot-safe-restart.sh --force  # restart anyway (job lost,
                                          # the bot announces it in Slack)

# weekly TF smoke test: provisions a REAL machine through the whole repro
# chain (pass placeholder, 2 attempts) and reports to Slack - catches TF
# API/plan/key drift before a real `repro` hits it
systemctl --user start nmci-watcher-smoke.service
systemctl --user start nmci-watcher-bot.service

# one-shot report from anywhere (read-only, no model with --no-llm)
python3 contrib/nmci_watcher/watcher.py --source <stats URL> --stdout --no-llm
```

## Credentials (all on the stats host, chmod 600)

| file | what | scope |
|---|---|---|
| `~/.config/nmci-watcher/enmaas.key` | EnMaaS API key | GLM 5.3 (free) for triage/analysis |
| `~/.config/nmci-watcher/testing-farm-token` | Testing Farm token | provisioning the repro machines |
| `~/.config/nmci-watcher/slack-webhook` | incoming webhook URL | bot replies |
| `~/.config/nmci-watcher/slack-bot-token` | bot token (`channels:history`) | reading commands |
| `~/.config/nmci-watcher/slack-channel` | the channel id | — |
| `~/.config/nmci-watcher/gitlab-token` | GitLab token (`api`) | draft MRs |
| `~/.config/nmci-watcher/id_ed25519{,.pub}` | dedicated ssh key pair | root on the repro guests (the public key is committed in `plan/watcher-repro.fmf`) |

The daily watcher also reads Jira credentials (`JIRA_EMAIL` +
`JIRA_API_TOKEN`, scoped read-only) for ticket context — optional.

## How repro works

The `repro` command does NOT stream the test loop over ssh anymore (the
envsetup renames the network devices and kills any long-lived
connection). The loop lives in `plan/watcher-repro.fmf`: the same
testbed preparation as the nightly (packages, the NM build from the
nightly's copr repo, vethsetup, envsetup), then the `repro-loop`
discover shell test runs the sanity pass and the test loop on the guest
(tmt syncs the repo tree as `$TMT_TREE`, no clone step). The test
cannot live in the execute step: Testing Farm injects its own discover
phase for `--reserve` and tmt 1.81 forbids mixing that with
execute-defined tests (the request then provisions nothing). The bot
only submits the request with `-e nmci_repro_test=<test>` (lowercase
names, no spaces in values) and offset-polls the raw pipeline log for
the verdict. The TF runner invokes tmt with `-v` only, so test stdout
does NOT stream: the verdict comes from the guest-prefixed result
line (`00:00:06 pass /default-0/repro-loop` — the script exit code
encodes it: pass = the test failed = reproduced); marker parsing stays
for runners that do stream. Both paths are covered by tests (including
a dry-run simulation of the TF reserve injection), so a runner or plan
change cannot silently break provisioning. When the idle machine does NOT
reproduce, the bot retries once with the machine under CPU/IO load
(stress-ng, plan env `nmci_repro_stress=1`) - flaky failures are timing
races and the nightly machines are never idle; a stress-round
reproduction is reported as such and `analyze` then hunts the race on
the live machine.

Every attempt's `report_*.html` is served on the machine itself
(`run/publish_behave_logs`, httpd on port 8080, opened in the TF
security group): `http://<guest>:8080/` lists the per-attempt reports
with timestamps while the machine is reserved. The bot's public key is installed by the plan itself,
so `analyze` can ssh into the machine that `--reserve` holds after a
reproduction.


## Safety rules

- The robot never runs tests on anything except a disposable machine it
  provisioned itself, and it always releases or cancels that machine.
- The analysis agent on the machine gets full root ssh — the machine is
  throwaway; the git/read tools on the checkout stay read-only.
- Merge requests are drafts, never merged; tests must stay strict — the
  bot flags any advice to weaken a test and refuses to propose it.
- `stop` always works: long jobs run in a background thread and check
  the stop flag between rounds.

#!/usr/bin/env python3
"""NMCI watcher: find failing RHEL/CentOS tests, triage them, write a report.

Read only: it never runs tests, never pushes and never changes the repo.
See docs/nmci-watcher.md.
"""

from __future__ import annotations

import argparse
import datetime
import logging
import os
import sys
import time
from typing import Dict, List

import collect
import detect
import gitlab
import jira
import notify
import render
import report_fetch
import runlog
import state as state_mod
import testinfo
import triage

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
log = logging.getLogger("nmci_watcher")


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--source",
        default=os.path.expanduser("~/public_html/nm_ci_stats"),
        help="nm_ci_stats directory or http(s) base URL (conf.js and cache/)",
    )
    p.add_argument("--state-dir", default=os.path.expanduser("~/nmci-watch"))
    p.add_argument(
        "--out-dir",
        help="where to write YYYY-MM-DD.md and latest.md "
        "(default: <source>/watcher if source is a directory)",
    )
    p.add_argument(
        "--no-llm", action="store_true", help="skip report download and model"
    )
    p.add_argument(
        "--stdout", action="store_true", help="print the report, write nothing"
    )
    p.add_argument("--key-file", help="EnMaaS key file (or env ENMAAS_API_KEY)")
    p.add_argument(
        "--model", action="append", help="model, repeatable (first is primary)"
    )
    p.add_argument("--max-calls", type=int, default=30, help="limit of model requests")
    p.add_argument("--only", action="append", help="analyse only this test, repeatable")
    p.add_argument(
        "--no-gitlab", action="store_true", help="do not look for open merge requests"
    )
    p.add_argument("--no-jira", action="store_true", help="skip the Jira context")
    p.add_argument(
        "--no-slack",
        action="store_true",
        help="do not send the Slack notification",
    )
    p.add_argument(
        "--slack-webhook",
        help="Slack webhook URL or a file with it "
        "(default: env SLACK_WEBHOOK_URL or ~/.config/nmci-watcher/slack-webhook)",
    )
    p.add_argument(
        "--report-url",
        help="public URL of latest.md, linked in the notification "
        "(default: the written report path)",
    )
    p.add_argument("--verify-tls", action="store_true")
    p.add_argument("--repo", default=REPO_ROOT, help="NetworkManager-ci checkout")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def analyse(args, detection, st, warnings) -> tuple:
    results: Dict[str, dict] = {}
    errors: Dict[str, str] = {}
    contexts: Dict[str, List[str]] = {}
    model_calls = 0
    open_mrs = None if args.no_gitlab else gitlab.OpenMrs()
    jira_auth = None if args.no_jira else jira.read_credentials()
    if not args.no_jira and not jira_auth:
        warnings.append("no Jira credentials, ticket context was not added")
    client = None
    if not args.no_llm:
        key = triage.read_key(args.key_file)
        if key:
            client = triage.Client(key)
        else:
            warnings.append("no EnMaaS key found, failures were not classified")
    models = args.model or triage.MODELS
    system = triage.load_system_prompt()
    for finding in detection.findings:
        if args.only and finding.test not in args.only:
            continue
        url = finding.primary.report_url
        if args.no_llm:
            continue
        if not url:
            errors[finding.test] = "no report URL in the cache"
            continue
        cached = st.excerpts.get(url)
        try:
            if cached:
                excerpt = report_fetch.Excerpt(**cached["data"])
            else:
                html = report_fetch.fetch_html(url, args.verify_tls)
                excerpt = report_fetch.make_excerpt(html)
                st.excerpts[url] = {"data": excerpt.to_dict(), "ts": _now()}
        except report_fetch.FetchError as exc:
            errors[finding.test] = str(exc)
            continue
        if client is None:
            continue
        scenarios = testinfo.find_scenarios(args.repo, finding.test)
        extra: List[str] = []
        if jira_auth:
            extra = jira.context_facts(
                jira.ticket_keys(scenarios), jira_auth, excerpt.nm_version
            )
        if open_mrs:
            extra += gitlab.context_lines(
                finding.test, open_mrs, finding.primary.last_build_at
            )
        if extra:
            contexts[finding.test] = extra
        key = triage.cache_key(finding, excerpt, "\n".join(extra))
        hit = st.get_triage(key)
        if hit:
            results[finding.test] = hit
            continue
        if client.calls >= args.max_calls:
            errors[finding.test] = "model call limit reached"
            continue
        result = triage.triage(
            client, finding, excerpt, scenarios, models, system, extra
        )
        results[finding.test] = result
        if result.get("model"):
            st.put_triage(key, result)
    model_calls = client.calls if client else 0
    return results, errors, contexts, model_calls


def _now() -> float:
    import time

    return time.time()


def write_report(text: str, out_dir: str) -> str:
    import datetime

    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{datetime.date.today():%Y-%m-%d}.md")
    for target in (path, os.path.join(out_dir, "latest.md")):
        with open(target, "w", encoding="utf-8") as f:
            f.write(text)
    return path


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    started = time.time()
    st = state_mod.State(os.path.join(args.state_dir, "state.json"))
    source = collect.Source(args.source, args.verify_tls)
    statuses = collect.collect(source)
    warnings: List[str] = [
        f"{s.project.name}: {s.warning}" for s in statuses if s.warning
    ]
    detection = detect.detect(statuses, st.seen, st.suppressed)
    failing = sum(1 for f in detection.findings if f.currently_failing)
    recurring = len(detection.findings) - failing
    log.info(
        "%d failing test(s), %d recurring in the cached history",
        failing,
        recurring,
    )
    # a suppressed test that breaks the streak comes back as news
    for f in detection.findings:
        if f.test in st.suppressed and f.max_streak >= detect.SUPPRESS_BREAK_STREAK:
            log.info(
                "suppression of %s lifted: failing %d builds in a row",
                f.test,
                f.max_streak,
            )
            st.unsuppress(f.test)
            st.forget_notified([f.test])
    results, errors, contexts, model_calls = analyse(args, detection, st, warnings)
    text = render.render(detection, results, errors, warnings, contexts=contexts)
    if args.stdout:
        print(text)
        return 0
    out_dir = args.out_dir
    if not out_dir and not source.is_http:
        out_dir = os.path.join(args.source, "watcher")
    if not out_dir:
        out_dir = os.path.join(args.state_dir, "reports")
    path = write_report(text, out_dir)
    log.info("report written to %s", path)

    # what is news for the notification: new findings, changed verdicts,
    # tests that stopped failing
    finding_tests = {f.test for f in detection.findings}
    new = []
    changed = []
    for f in detection.findings:
        res = results.get(f.test)
        prev = st.get_notified(f.test)
        if prev is None:
            new.append(
                {
                    "test": f.test,
                    "projects": sorted(r.project_name for r in f.records),
                    "result": res,
                }
            )
        elif res and (prev["category"], prev["confidence"]) != (
            res["category"],
            res["confidence"],
        ):
            changed.append(
                {
                    "test": f.test,
                    "old_category": prev["category"],
                    "old_confidence": prev["confidence"],
                    "result": res,
                }
            )
    resolved = sorted(t for t in st.notified if t not in finding_tests)

    notified = None
    notification_error = None
    if not (new or changed or resolved):
        notified = False
    else:
        webhook = None
        if not args.no_slack:
            webhook = args.slack_webhook or notify.read_webhook()
        if webhook:
            message = notify.build_message(
                f"{datetime.date.today():%Y-%m-%d}",
                {"failing": failing, "recurring": recurring},
                new,
                changed,
                resolved,
                args.report_url or path,
            )
            try:
                notify.send(webhook, message)
                notified = True
                log.info(
                    "notification sent: %d new, %d changed, %d resolved",
                    len(new),
                    len(changed),
                    len(resolved),
                )
            except notify.NotifyError as exc:
                notification_error = str(exc)
                warnings.append(f"notification failed: {exc}")
                log.warning("notification failed: %s", exc)
        else:
            log.info(
                "no Slack webhook configured, %d news item(s) not notified",
                len(new) + len(changed) + len(resolved),
            )

    # remember the verdicts that were reported; when the notification failed
    # (or no webhook is configured) keep the news for the next run instead
    if notified is not None:
        for f in detection.findings:
            st.mark_notified(f.test, results.get(f.test))
        # suppressed tests keep their notified verdict, so lifting the
        # suppression does not look like the test just stopped failing
        st.prune_notified(finding_tests | set(st.suppressed))

    runlog.append(
        os.path.join(args.state_dir, "runs.jsonl"),
        runlog.build_entry(
            started,
            detection,
            results,
            errors,
            contexts,
            warnings,
            model_calls,
            args.report_url or path,
            notified,
            notification_error,
            [x["test"] for x in new],
            [x["test"] for x in changed],
            resolved,
        ),
    )
    st.mark_seen(detect.record_key(r) for f in detection.findings for r in f.records)
    for key in detection.resolved:
        st.seen.pop(key, None)
    st.purge()
    st.save()
    return 0


if __name__ == "__main__":
    sys.exit(main())

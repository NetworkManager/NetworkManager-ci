#!/usr/bin/env python3
"""Run the triage on past failures and compare models.

Takes failures from the history in the cache (as they looked on the day: the
streak is computed from the builds up to that build), downloads their reports,
asks every model (and once more the first model, to measure stability) and
writes a markdown table and a JSON file. What happened to the failure later
(did it repeat, did the test pass again) is stored next to the answers, but
is never given to the model, so it can be used to judge the answers.

Not part of the daily run. Jira and GitLab context is left out on purpose:
it is not available as of the old date.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import random
import sys
from typing import Dict, List

import collect
import detect
import report_fetch
import testinfo
import triage

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def episodes(source: collect.Source) -> List[dict]:
    result = []
    conf, _ = source.read("conf.js")
    for project in collect.parse_projects(conf):
        try:
            text, _ = source.read(f"cache/{project.project}.json")
            cache = collect.parse_cache(text)
        except (OSError, ValueError):
            continue
        finished = [b for b in cache.builds if b.status != "RUNNING"]
        for build in finished:
            visible = collect.CacheData(
                [b for b in cache.builds if b.id <= build.id], cache.failures
            )
            status = collect.summarize(project, visible)
            if not status.last or status.last.id != build.id:
                continue
            for rec in status.failures:
                if not rec.streak:
                    # a recurring failure of an older build, not of this one
                    continue
                if not rec.report_url:
                    continue
                later = [b for b in finished if b.id > build.id]
                later.sort(key=lambda b: b.id)
                run = 0
                for b in later:
                    if rec.test in b.failures:
                        run += 1
                    else:
                        break
                result.append(
                    {
                        "rec": rec,
                        "build": build.id,
                        "later_failures_in_a_row": run,
                        "passes_later": any(rec.test not in b.failures for b in later),
                        "later_builds": len(later),
                    }
                )
    return result


def sample(eps: List[dict], n: int, seed: int, skip_tests: List[str]) -> List[dict]:
    rng = random.Random(seed)
    eps = [e for e in eps if e["rec"].test not in skip_tests]
    rng.shuffle(eps)
    per_test: Dict[str, int] = collections.Counter()
    per_project: Dict[str, int] = collections.Counter()
    picked = []
    for e in eps:
        r = e["rec"]
        if per_test[r.test] >= 2 or per_project[r.project] >= 3:
            continue
        per_test[r.test] += 1
        per_project[r.project] += 1
        picked.append(e)
        if len(picked) >= n * 3:
            break
    return picked


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", required=True)
    p.add_argument("--key-file")
    p.add_argument("--out", default="/tmp/nmci-eval")
    p.add_argument("--sample", type=int, default=20)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--model", action="append")
    p.add_argument("--repo", default=REPO_ROOT)
    p.add_argument("--skip-test", action="append", default=[])
    args = p.parse_args(argv)
    key = triage.read_key(args.key_file)
    if not key:
        sys.exit("no EnMaaS key")
    client = triage.Client(key)
    models = args.model or triage.MODELS
    system = triage.load_system_prompt()
    eps = sample(
        episodes(collect.Source(args.source)), args.sample, args.seed, args.skip_test
    )
    os.makedirs(args.out, exist_ok=True)
    rows = []
    for e in eps:
        if len(rows) >= args.sample:
            break
        rec = e["rec"]
        try:
            excerpt = report_fetch.make_excerpt(report_fetch.fetch_html(rec.report_url))
        except report_fetch.FetchError as exc:
            print(
                "skip (report unavailable):",
                rec.test,
                rec.project_name,
                file=sys.stderr,
            )
            continue
        if not excerpt.error_text:
            continue
        finding = detect.Finding(rec.test, [rec])
        scenarios = testinfo.find_scenarios(args.repo, rec.test)
        answers = {}
        runs = [(m, m) for m in models] + [(models[0] + " #2", models[0])]
        for label, model in runs:
            res = triage.triage(client, finding, excerpt, scenarios, [model], system)
            answers[label] = res
        rows.append(
            {
                "test": rec.test,
                "project": rec.project_name,
                "kind": rec.kind,
                "build": e["build"],
                "streak": rec.streak,
                "permanent": rec.permanent,
                "later_failures_in_a_row": e["later_failures_in_a_row"],
                "passes_later": e["passes_later"],
                "later_builds": e["later_builds"],
                "error": excerpt.error_text.splitlines()[:3],
                "answers": answers,
            }
        )
        print(
            f"{len(rows)}/{args.sample} {rec.test} {rec.project_name}", file=sys.stderr
        )
        with open(os.path.join(args.out, "eval.json"), "w", encoding="utf-8") as f:
            json.dump(rows, f, indent=1)
    write_summary(rows, models, args.out)
    return 0


def write_summary(rows: List[dict], models: List[str], out: str) -> None:
    labels = models + [models[0] + " #2"]
    lines = ["# Model evaluation", "", f"{len(rows)} past failures", ""]
    lines += ["| metric | " + " | ".join(labels) + " |", "|---|" + "---|" * len(labels)]

    def pct(values):
        return f"{100 * sum(values) / len(values):.0f} %" if values else "-"

    for name, fn in (
        ("usable JSON", lambda a: a["model"] is not None),
        (
            "all evidence verified",
            lambda a: a["model"] is not None and not a.get("unverified_evidence"),
        ),
        ("risky advice", lambda a: bool(a.get("risky_suggestion"))),
        ("category unknown", lambda a: a["category"] == "unknown"),
        ("confidence high", lambda a: a["confidence"] == "high"),
    ):
        lines.append(
            f"| {name} | "
            + " | ".join(pct([fn(r["answers"][lb]) for r in rows]) for lb in labels)
            + " |"
        )
    same = [
        r["answers"][models[0]]["category"]
        == r["answers"][models[0] + " #2"]["category"]
        for r in rows
    ]
    lines += ["", f"stability of {models[0]} (same category twice): {pct(same)}"]
    if len(models) > 1:
        agree = [
            r["answers"][models[0]]["category"] == r["answers"][models[1]]["category"]
            for r in rows
        ]
        lines.append(f"agreement of the first two models: {pct(agree)}")
    lines += [
        "",
        "| # | test | project | streak | later | " + " | ".join(labels) + " |",
    ]
    lines.append("|---|---|---|---|---|" + "---|" * len(labels))
    for i, r in enumerate(rows, 1):
        later = (
            f"{r['later_failures_in_a_row']} more, "
            + ("passes after" if r["passes_later"] else "never passes")
            if r["later_builds"]
            else "latest"
        )
        cells = [
            f"{r['answers'][lb]['category']} ({r['answers'][lb]['confidence']})"
            for lb in labels
        ]
        lines.append(
            f"| {i} | `{r['test']}` | {r['project']} | {r['streak']} | {later} | "
            + " | ".join(cells)
            + " |"
        )
    with open(os.path.join(out, "eval.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    sys.exit(main())

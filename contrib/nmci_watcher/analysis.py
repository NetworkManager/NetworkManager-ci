"""Deep analysis of one failing test: an agent loop with read-only tools.

Unlike the daily triage (one request, one category), the analysis lets the
model investigate: it can run read-only git commands in the NetworkManager-ci
checkout, read files and search the repo, and it gets the error text of every
recent occurrence of the failure (not only the latest one). It answers with a
root cause and, when the fix is in the tests, a concrete edit proposal.

The model never gets write access: the only executed commands are git log,
show, blame, grep, diff and ls-files, and file reads stay inside the repo.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from typing import List, Optional

import report_fetch
import testinfo
import triage

MAX_ROUNDS = 100
WRAP_UP_FROM = 80
FULL_TOOL_OUTPUTS = 5
TOOL_TIMEOUT = 30
# generous: the model is free and in-house, the only real limit is the
# model context window; this is a safety valve for pathological reads
# (a whole mapper.yaml) that would otherwise blow up the conversation
TOOL_OUTPUT_LIMIT = 30000


class Stopped(Exception):
    """The developer stopped the operation with the stop command."""


GIT_COMMANDS = ("log", "show", "blame", "diff", "grep", "ls-files")
GIT_FORBIDDEN = (
    "--exec",
    "--output",
    "--open-files-in-pager",
    "--ext-diff",
    "--textconv",
    "://",
)
PROMPT_FILE = os.path.join(os.path.dirname(__file__), "prompts", "analysis.md")


class AnalysisError(Exception):
    pass


# component source checkouts the agent can read besides the NMCI tree:
# shallow daily-refreshed clones on the stats host (see systemd units).
# "nmci" is the checkout the bot runs against (client.repo); the rest
# resolve to these paths and return a clear error when missing.
# the sources live on the dedicated 20G disk (/home/vbenes/tmp on the
# stats host) - the home partition is nearly full
SOURCE_REPOS = {
    "nm": os.path.expanduser("~/tmp/nmci-watch-sources/NetworkManager"),
    "kernel": os.path.expanduser("~/tmp/nmci-watch-sources/linux"),
}


def repo_root(name: Optional[str], fallback: str) -> str:
    """Resolve a tool call's "repo" to a filesystem root, sandboxed."""
    if name in (None, "", "nmci"):
        return fallback
    if name not in SOURCE_REPOS:
        raise AnalysisError(f"unknown repo {name!r}, use nmci (default), nm or kernel")
    path = SOURCE_REPOS[name]
    if not os.path.isdir(path):
        raise AnalysisError(
            f"the {name} source clone is not available on this host " f"({path})"
        )
    return path


def run_tool(argv: List[str], repo: str) -> str:
    """Run one whitelisted git command in the repo, read-only."""
    if not argv:
        raise AnalysisError("empty command")
    if argv[0] != "git":
        raise AnalysisError(f"unknown tool {argv[0]!r}, only git is allowed")
    argv = argv[:]
    for i, arg in enumerate(argv):
        if i and arg.startswith("-"):
            for bad in GIT_FORBIDDEN:
                if bad in arg:
                    raise AnalysisError(f"flag {arg!r} is not allowed")
    sub = argv[1] if len(argv) > 1 else ""
    if sub not in GIT_COMMANDS:
        raise AnalysisError(f"git {sub!r} is not allowed")
    if any(a in ("push", "commit", "config", "apply", "checkout") for a in argv[1:]):
        raise AnalysisError("write commands are not allowed")
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    try:
        proc = subprocess.run(
            argv,
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=TOOL_TIMEOUT,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return "(command timed out)"
    out = proc.stdout or proc.stderr or "(no output)"
    return out[:TOOL_OUTPUT_LIMIT] + (
        "\n(output truncated)" if len(out) > TOOL_OUTPUT_LIMIT else ""
    )


def read_file_lines(path: str, repo: str, start: int = 1, end: int = 200) -> str:
    """Read a limited range of one file inside the repo."""
    full = os.path.realpath(os.path.join(repo, path))
    root = os.path.realpath(repo)
    if not (full == root or full.startswith(root + os.sep)):
        raise AnalysisError("path escapes the repository")
    if not os.path.isfile(full):
        raise AnalysisError(f"{path} does not exist")
    with open(full, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    start = max(1, start)
    end = min(len(lines), end)
    total = len(lines)
    body = "".join(f"{i:>5}: {lines[i - 1]}" for i in range(start, end + 1))
    if len(body) > TOOL_OUTPUT_LIMIT:
        return (
            body[:TOOL_OUTPUT_LIMIT]
            + f"\n(output truncated at {TOOL_OUTPUT_LIMIT} chars"
            " - narrow the from/to range)"
        )
    more = f"; use from={end + 1} for the rest" if end < total else ""
    return body + f"\n(showing lines {start}-{end} of {total}{more})"


def parse_json_block(text: str) -> Optional[dict]:
    start = text.find("{")
    if start == -1:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _passing_run(cache, info, test: str, args) -> Optional[dict]:
    """The newest build where the test PASSED - the model compares it
    against the failing runs: what differed (timing, state, versions).

    Every build keeps a per-test report_*.html in its artifacts (even
    passing ones), so the same excerpt machinery applies.
    """
    try:
        passing = [
            b
            for b in cache.builds
            if test not in b.failures and b.status in ("SUCCESS", "UNSTABLE")
        ]
        passing.sort(key=lambda b: b.id, reverse=True)
        if not passing or not info.artifact_urls:
            return None
        # a failing report url carries the job base: .../job/<job>/<build>/artifact/artifacts/FAIL_report_...
        any_url = sorted(info.artifact_urls.values())[-1]
        base = re.sub(r"/\d+/artifact/artifacts/.*$", "", any_url)
        listing = report_fetch.fetch_html(
            f"{base}/{passing[0].id}/artifact/artifacts/", args.verify_tls
        )
        m = re.search(
            r'href="(report_NetworkManager-ci_Test\d+_' + re.escape(test) + r'\.html)"',
            listing,
        )
        if not m:
            return None
        url = f"{base}/{passing[0].id}/artifact/artifacts/{m.group(1)}"
        excerpt = report_fetch.make_excerpt(
            report_fetch.fetch_html(url, args.verify_tls)
        )
        return {
            "build": passing[0].id,
            "nm_version": excerpt.nm_version,
            "commands": excerpt.commands[:1200],
            "journal": excerpt.journal[:1500],
            "url": url,
        }
    except (report_fetch.FetchError, AttributeError, ValueError, OSError):
        return None


def gather_evidence(test: str, args) -> dict:
    """Everything the analysis starts from: occurrences, errors, git context."""
    import collect

    source = collect.Source(args.source, args.verify_tls)
    conf, _ = source.read("conf.js")
    evidence = {
        "test": test,
        "occurrences": [],
        "scenarios": [],
        "previous_notes": previous_notes(args.state_dir, test),
    }
    for project in collect.parse_projects(conf):
        try:
            text, _ = source.read(f"cache/{project.project}.json")
        except (OSError, ValueError):
            continue
        cache = collect.parse_cache(text)
        info = cache.failures.get(test)
        if info is None:
            continue
        failing = [
            b for b in cache.builds if test in b.failures and b.status != "RUNNING"
        ]
        failing.sort(key=lambda b: b.id, reverse=True)
        entry = {
            "project": project.name,
            "kind": project.kind,
            "failing_builds": [b.id for b in failing[:10]],
            "reports": {},
        }
        if info.artifact_urls:
            newest = sorted(info.artifact_urls.items(), reverse=True)[:3]
            for build_id, url in newest:
                try:
                    excerpt = report_fetch.make_excerpt(report_fetch.fetch_html(url))
                except report_fetch.FetchError:
                    continue
                entry["reports"][str(build_id)] = {
                    "error": excerpt.error_text[:1500],
                    "nm_version": excerpt.nm_version,
                    "traceback": excerpt.traceback_tail[:1500],
                    "commands": excerpt.commands[:1500],
                    "journal": excerpt.journal[:2000],
                    "url": url,
                }
        if failing:
            entry["other_failures"] = sorted(
                t for t in failing[0].failures if t != test
            )[:20]
        entry["passing"] = _passing_run(cache, info, test, args)
        evidence["occurrences"].append(entry)
    if not evidence["occurrences"]:
        raise AnalysisError(f"test {test} was not found failing in any cache")
    scenarios = testinfo.find_scenarios(args.repo, test)
    evidence["scenarios"] = [
        {
            "file": s["file"],
            "title": s["title"],
            "tags": s["tags"],
            "commentary": s["commentary"],
        }
        for s in scenarios
    ]
    return evidence


def initial_facts(evidence: dict, repo: str) -> List[str]:
    """Compact facts including the recent git history of the test files."""
    lines = [f"- test: {evidence['test']}"]
    files = sorted({s["file"] for s in evidence["scenarios"]})
    for occ in evidence["occurrences"]:
        reports = ", ".join(f"#{b}" for b in occ["failing_builds"][:6])
        lines.append(
            f"- project {occ['project']} ({occ['kind']}): failing builds {reports}"
        )
        errors = {r["error"].strip() for r in occ["reports"].values() if r["error"]}
        if len(errors) > 1:
            lines.append("  - the error text DIFFERS between the occurrences")
        elif errors:
            lines.append("  - the error text is the same in every occurrence")
        urls = [r["url"] for r in occ["reports"].values() if r.get("url")]
        if urls:
            lines.append("  - FAIL report urls (fetch with the report tool):")
            lines += ["    " + u for u in urls]
        if occ.get("other_failures"):
            lines.append(
                "  - OTHER tests failing in the newest failing build: "
                + ", ".join(occ["other_failures"])
            )
        p = occ.get("passing")
        if p:
            lines.append(
                f"  - PASSING run for comparison: build #{p['build']} "
                f"(report {p['url']})"
            )
            lines.append(
                "    Compare it with the failing runs: which step took "
                "longer, which state differed before the scenario, what "
                "the NM journal did differently. Fetch its sections with "
                "the report tool when the excerpt below is not enough."
            )
            lines.append(f"    passing NM version: {p['nm_version']}")
            if p["commands"]:
                lines.append("    passing failed/poll commands:")
                lines += ["      " + l for l in p["commands"].splitlines()[:10]]
        versions = sorted(
            {r["nm_version"] for r in occ["reports"].values() if r["nm_version"]}
        )
        if versions:
            lines.append(f"  - NetworkManager versions: {', '.join(versions)}")
    for s in evidence["scenarios"]:
        lines.append(
            f"- scenario {s['file']}: {s['title']} tags: {' '.join(s['tags'])}"
        )
        if s["commentary"]:
            lines.append(f"  - purpose: {s['commentary']}")
    if evidence.get("previous_notes"):
        lines.append(
            "PREVIOUS ANALYSIS NOTES for this test (from earlier"
            " investigations - build on them, do not re-verify what is"
            " already verified unless the evidence contradicts it):"
        )
        lines.append(evidence["previous_notes"])
    if files:
        git_argv = [
            "git",
            "log",
            "--oneline",
            "--date=short",
            "--pretty=format:%h %ad %an %s",
            "-25",
            "--",
        ] + files
        out = run_tool(git_argv, repo)
        if out.strip() and "does not exist" not in out and "fatal" not in out:
            lines.append("- recent commits touching the scenario files:")
            lines += ["  " + l for l in out.splitlines() if l.strip()]
        mapper = run_tool(
            ["git", "grep", "-n", evidence["test"], "--", "mapper.yaml"], repo
        )
        if mapper.strip() and "no matches" not in mapper:
            lines.append("- mapper entries:")
            lines += ["  " + l for l in mapper.splitlines()[:8]]
    return lines


def analysis_prompt() -> str:
    with open(PROMPT_FILE, encoding="utf-8") as f:
        return f.read()


def compact_messages(messages: List[dict]) -> List[dict]:
    """Keep only the last few tool outputs in full, trim the older ones.

    Without this a long investigation would grow past the model context.
    """
    tool_idx = [
        i for i, m in enumerate(messages) if m["content"].startswith("TOOL OUTPUT:")
    ]
    out = list(messages)
    for i in tool_idx[:-FULL_TOOL_OUTPUTS]:
        content = out[i]["content"]
        if len(content) > 400:
            out[i] = {
                "role": "user",
                "content": content[:400] + "\n(older tool output truncated)",
            }
    return out


# the nmci-testing skill from nmt-agentic-sdlc: battle-tested FAIL report
# parser (section listing/extraction, NM journal filtering, race detection
# via poll comparison). The analysis agent calls it through the "report"
# tool - read-only flags only, URLs limited to the CI hosts.
SKILL_SCRIPT = os.path.expanduser(
    "~/Workspace/gits/nmt-agentic-sdlc/.claude/skills/nmci-testing/"
    "scripts/analyze_fail_report.py"
)
REPORT_TOOL_FLAGS = {"--quick", "--list-sections", "--nm", "--commands"}
REPORT_TOOL_VALUE_FLAGS = (
    "--nm-filter",
    "--nm-context",
    "--nm-section-regex",
    "--poll",
)
REPORT_URL_RE = re.compile(
    r"^https?://[\w.-]*\.(redhat\.com|testing\.farm|centos\.org)(:\d+)?/"
)


def report_tool_run(url: str, options) -> str:
    if not isinstance(url, str) or not REPORT_URL_RE.match(url):
        return "ERROR: the report tool needs a FAIL report url on a CI host"
    if not os.path.exists(SKILL_SCRIPT):
        return (
            "ERROR: the nmci-testing skill scripts are not installed "
            f"(expected at {SKILL_SCRIPT})"
        )
    argv = [sys.executable, SKILL_SCRIPT, url]
    opts = [str(o) for o in options] if isinstance(options, list) else []
    i = 0
    while i < len(opts):
        opt = opts[i]
        if opt in REPORT_TOOL_FLAGS:
            argv.append(opt)
            i += 1
        elif opt in REPORT_TOOL_VALUE_FLAGS:
            if i + 1 >= len(opts):
                return f"ERROR: {opt} needs a value"
            argv += [opt, opts[i + 1]]
            i += 2
        else:
            return f"ERROR: report tool option {opt!r} is not allowed"
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        return "ERROR: the report tool timed out after 300s"
    out = (proc.stdout or "") + (proc.stderr or "")
    if len(out) > 30000:
        out = out[:30000] + f"\n... (cut, {len(out)} chars total)"
    return out.strip() or f"(no output, exit code {proc.returncode})"


def ssh_tool_run(host: str, command: str, timeout: int = 180) -> str:
    """Run one command as root on the disposable repro machine."""
    if not host:
        return "ERROR: no machine is available for the ssh tool"
    if not isinstance(command, str) or not command.strip():
        return 'ERROR: the ssh tool needs "command"'
    bot_key = os.path.expanduser("~/.config/nmci-watcher/id_ed25519")
    argv = [
        "ssh",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "ConnectTimeout=20",
        "-o",
        "LogLevel=ERROR",
    ]
    if os.path.exists(bot_key):
        argv += ["-i", bot_key, "-o", "IdentitiesOnly=yes"]
    argv += [f"root@{host}", command]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        out = (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        out = f"(ssh command timed out after {timeout}s)"
    return out[:TOOL_OUTPUT_LIMIT] + (
        "\n(output truncated)" if len(out) > TOOL_OUTPUT_LIMIT else ""
    )


def agent_loop(
    client: triage.Client,
    system: str,
    facts_text: str,
    model: str,
    progress=None,
    ssh_host: str = None,
    stop=None,
    ask_fn=None,
) -> dict:
    """Let the model investigate with read-only tools until it answers.

    progress(round_no, text) is called with every step the model takes.
    With ssh_host the model gets the ssh tool to run commands on the
    disposable repro machine. stop() returning True aborts between
    rounds with the Stopped exception. With ask_fn the model may ask
    the developer a question mid-analysis: ask_fn(question) posts it
    (e.g. to the Slack thread) and returns the developer's reply, or a
    timeout notice - the analysis then continues autonomously.
    """
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": facts_text},
    ]
    rounds_done = 0
    for round_no in range(MAX_ROUNDS):
        if stop and stop():
            raise Stopped(f"stopped after {rounds_done} investigation round(s)")
        rounds_done = round_no + 1
        prefix = ""
        if client.last_prompt_tokens:
            prefix += f"MODEL CONTEXT: {client.last_prompt_tokens} tokens.\n"
        if round_no >= WRAP_UP_FROM:
            prefix += (
                f"INVESTIGATION BUDGET: {MAX_ROUNDS - round_no} rounds left. "
                "Wrap up and give the final JSON answer now.\n\n"
            )
        text = client.chat(
            model,
            system="",
            user=prefix + "\n\n".join(m["content"] for m in compact_messages(messages)),
        )
        if progress and getattr(client, "last_prompt_tokens", None):
            # the conversation size, for `status` and the log
            progress(round_no + 1, f"_context: {client.last_prompt_tokens}_")
        answer = parse_json_block(text)
        if isinstance(answer, dict) and answer.get("note"):
            note = str(answer["note"])[:250]
            if progress:
                progress(round_no + 1, f"_note: {note}_")
        if answer is None:
            messages.append(
                {
                    "role": "user",
                    "content": f"Your answer was not valid JSON. Answer with one JSON object only. Got: {text[:300]}",
                }
            )
            continue
        if "tool" in answer:
            tool = answer["tool"]
            if tool == "git":
                argv = answer.get("argv")
                if not isinstance(argv, list) or not all(
                    isinstance(a, str) for a in argv
                ):
                    messages.append(
                        {
                            "role": "user",
                            "content": 'The git tool needs "argv": a list of strings starting with "git", e.g. ["git", "log", "-5", "--", "features/scenarios/ipv6.feature"]. Try again.',
                        }
                    )
                    continue
                try:
                    output = run_tool(argv, repo_root(answer.get("repo"), client.repo))
                except AnalysisError as exc:
                    output = f"ERROR: {exc}"
                shown = " ".join(argv) + (
                    f" [{answer.get('repo')}]" if answer.get("repo") else ""
                )
            elif tool == "read":
                path = answer.get("path")
                if not isinstance(path, str):
                    output = 'ERROR: the read tool needs "path"'
                else:
                    try:
                        output = read_file_lines(
                            path,
                            repo_root(answer.get("repo"), client.repo),
                            int(answer.get("from", 1)),
                            int(answer.get("to", 200)),
                        )
                    except (AnalysisError, ValueError) as exc:
                        output = f"ERROR: {exc}"
                shown = (
                    f"read {path} lines {answer.get('from', 1)}-{answer.get('to', 200)}"
                    + (f" [{answer.get('repo')}]" if answer.get("repo") else "")
                )
            elif tool == "ssh" and ssh_host:
                command = answer.get("command", "")
                output = ssh_tool_run(ssh_host, command)
                shown = f"ssh: {str(command)[:120]}"
            elif tool == "ssh":
                output = "ERROR: no ssh machine is available in this analysis"
                shown = str(tool)
            elif tool == "report":
                url = answer.get("url")
                options = answer.get("options", [])
                output = report_tool_run(url, options)
                shown = f"report: {url} {' '.join(str(o) for o in options or [])}"
            elif tool == "reset_context":
                keep = answer.get("keep")
                if not isinstance(keep, str) or not keep.strip():
                    output = (
                        'ERROR: the reset_context tool needs "keep": a '
                        "summary of the findings so far (you lose every "
                        "raw tool output, so keep what matters)"
                    )
                else:
                    messages[:] = [
                        {
                            "role": "user",
                            "content": facts_text
                            + "\n\nPREVIOUS INVESTIGATION (the context was"
                            " reset - this summary is all that remains of "
                            "it):\n" + keep,
                        }
                    ]
                    output = None  # nothing to append: the messages were replaced
                shown = "reset_context"
            elif tool == "ask":
                question = answer.get("question")
                if not ask_fn:
                    output = (
                        "ERROR: the ask tool is not available in this "
                        "analysis - continue autonomously"
                    )
                elif not isinstance(question, str) or not question.strip():
                    output = 'ERROR: the ask tool needs "question"'
                else:
                    output = f"DEVELOPER'S REPLY: {ask_fn(question)}"
                shown = f"ask: {str(question)[:120]}"
            else:
                output = (
                    f"ERROR: unknown tool {tool!r}, use git, read, report " "or ssh"
                )
                shown = str(tool)
            if output is None:
                # reset_context: the conversation was replaced, nothing
                # to append - go straight to the next round
                if progress:
                    progress(
                        round_no + 1,
                        ":recycle: context reset - continuing with the " "summary",
                    )
                continue
            if progress:
                # keep the thread lean: the call itself plus a hint of
                # the output; the model sees the whole output and quotes
                # what matters in its answer
                out_lines = output.splitlines()
                if len(out_lines) <= 2:
                    snippet = "\n".join(out_lines)[:300]
                    tail = ""
                else:
                    snippet = out_lines[0][:250]
                    tail = f"\n… ({len(out_lines)} lines, the model reads them all)"
                progress(round_no + 1, f":mag: `{shown}`\n```{snippet}" + tail)
            messages.append(
                {
                    "role": "user",
                    "content": f"TOOL OUTPUT:\n{output}\n\nContinue investigating, or give the final JSON answer.",
                }
            )
            continue
        if "root_cause" in answer:
            return answer
        messages.append(
            {
                "role": "user",
                "content": "The final answer must contain root_cause. Continue investigating with tools, then answer with the JSON object.",
            }
        )
    # all rounds used: force a final answer without any tool call, so the
    # investigation is not lost
    forced = (
        "You have used all your rounds. Answer NOW with the final JSON object "
        "only, no tool calls: root_cause, category, confidence, summary, "
        "evidence, proposed_fix (may be null), next_step."
    )
    text = client.chat(
        model,
        system="",
        user="\n\n".join(m["content"] for m in compact_messages(messages))
        + "\n\n"
        + forced,
    )
    answer = parse_json_block(text)
    if answer and "root_cause" in answer:
        return answer
    raise AnalysisError(f"no final answer after {MAX_ROUNDS} rounds")


def analyze_test(
    test: str,
    args,
    want_mr: bool = False,
    instruction: str = None,
    progress=None,
    stop=None,
    ask_fn=None,
) -> dict:
    """Full pipeline: evidence -> agent loop -> optional merge request.

    progress(text) is called with the human-visible steps;
    stop() returning True aborts between rounds with the Stopped exception.
    """
    key = triage.read_key(args.key_file)
    if not key:
        raise AnalysisError("no EnMaaS key found")
    if progress:
        progress(f":mag: gathering evidence for `{test}`…")
    evidence = gather_evidence(test, args)
    if progress:
        for occ in evidence["occurrences"]:
            reports = ", ".join(f"#{b}" for b in sorted(occ["reports"], reverse=True))
            builds = ", ".join(f"#{b}" for b in occ["failing_builds"][:6])
            progress(
                f":mag: *{occ['project']}*: failing builds {builds}"
                + (f", reports fetched: {reports}" if reports else "")
            )
    facts = initial_facts(evidence, args.repo)
    facts_text = (
        "FACTS:\n"
        + "\n".join(facts)
        + "\n\nREPORTS:\n"
        + json.dumps(evidence["occurrences"], indent=1, default=str)[:20000]
    )
    if instruction:
        facts_text += f"\n\nINSTRUCTION FROM THE DEVELOPER:\n{instruction}"
    client = triage.Client(key)
    client.repo = args.repo
    model = triage.MODELS[0]
    result = agent_loop(
        client,
        analysis_prompt(),
        facts_text,
        model,
        progress=lambda n, text: progress(f"{text}") if progress else None,
        stop=stop,
        ask_fn=ask_fn,
    )
    result["test"] = test
    result["mr_url"] = None
    if want_mr and result.get("proposed_fix"):
        try:
            result["mr_url"] = create_merge_request(test, result, args)
        except Exception as exc:  # noqa: BLE001 - report the failure, keep the analysis
            result["mr_error"] = f"{type(exc).__name__}: {exc}"
    return result


NOTES_DIR = "notes"


def notes_path(state_dir: str, test: str) -> str:
    import re as _re

    safe = _re.sub(r"[^\w.-]+", "-", test)[:100]
    return os.path.join(state_dir, NOTES_DIR, safe + ".md")


def save_notes(test: str, result: dict, state_dir: str) -> str:
    """Append the analysis distillate to the per-test notes file.

    Notes compound: future analyses of the same test load them into
    their facts, and a human can read them straight - the raw
    conversation context is never carried over.
    """
    import datetime

    path = notes_path(state_dir, test)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = [
        f"\n## {datetime.date.today()} - {result.get('category', 'unknown')}"
        f" ({result.get('confidence', 'low')})",
        f"- pattern: {result.get('pattern') or '(not stated)'}",
        f"- root cause: {result.get('root_cause', '?')}",
    ]
    for ev in (result.get("evidence") or [])[:6]:
        lines.append(f"- evidence: {ev}")
    fix = result.get("proposed_fix")
    if fix:
        lines.append(
            f"- fix candidate: {fix.get('file')} - {fix.get('new_text', '')[:200]}"
        )
    if result.get("next_step"):
        lines.append(f"- next step: {result['next_step']}")
    if result.get("notes"):
        lines.append(f"- notes: {result['notes']}")
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


def previous_notes(state_dir: str, test: str, cap: int = 4000) -> Optional[str]:
    """The accumulated notes for a test, newest visible, capped."""
    try:
        with open(notes_path(state_dir, test), encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None
    if len(text) <= cap:
        return text
    return "(older notes cut)\n" + text[-cap:]


def format_result(result: dict) -> str:
    lines = [
        f"*Analysis of `{result['test']}`* — {result.get('category', 'unknown')} "
        f"({result.get('confidence', 'low')})",
    ]
    if result.get("pattern"):
        lines.append(f"Failing pattern: {result['pattern']}")
    lines.append(f"Root cause: {result.get('root_cause', '?')}")
    for ev in result.get("evidence", [])[:6]:
        lines.append(f"• `{ev}`")
    fix = result.get("proposed_fix")
    if fix:
        lines.append(
            f"Proposed fix in `{fix.get('file')}`: change\n```\n{fix.get('old_text', '')}\n```\nto\n```\n{fix.get('new_text', '')}\n```"
        )
    if result.get("next_step"):
        lines.append(f"Next step: {result['next_step']}")
    if result.get("mr_error"):
        lines.append(f"Merge request failed: {result['mr_error']}")
    return "\n".join(lines)


def create_merge_request(test: str, result: dict, args) -> str:
    """Apply the proposed fix on a branch and open a draft merge request."""
    import gitlab_mr

    fix = result["proposed_fix"]
    return gitlab_mr.create_mr(
        test=test,
        file_path=fix["file"],
        old_text=fix["old_text"],
        new_text=fix["new_text"],
        title=result.get("summary") or result.get("root_cause", "")[:70],
        description=format_result(result),
        repo=args.repo,
    )


def make_mr_from_last_analysis(test: str, args) -> str:
    """Turn the fix proposed by the last stored analysis into a draft MR."""
    import state as state_mod

    st = state_mod.State(os.path.join(args.state_dir, "state.json"))
    result = st.get_analysis(test)
    if not result or not result.get("proposed_fix"):
        raise AnalysisError(
            f"no stored analysis with a proposed fix for `{test}` — run "
            f"`analyze {test}` first"
        )
    if result.get("mr_url"):
        raise AnalysisError(
            f"a merge request for `{test}` already exists: {result['mr_url']}"
        )
    url = create_merge_request(test, result, args)
    result["mr_url"] = url
    st.keep_analysis(test, result)
    st.save()
    return url

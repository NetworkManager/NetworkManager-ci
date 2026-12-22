"""Reproduce one failing NMCI test on a disposable Testing Farm machine.

No Kerberos is involved anywhere: Testing Farm authenticates with an API
token (``~/.config/nmci_watcher/testing-farm-token``), the Beaker job of the
failing nightly is only READ (``bkr job-results`` works anonymously) to copy
its compose and the NetworkManager copr repo, and the bot gets root ssh on
the guest for the on-machine analysis through the public key committed in
``plan/watcher-repro.fmf``.

The whole test loop runs INSIDE the Testing Farm pipeline
(``plan/watcher-repro.fmf``, ``execute: script``): a streamed ssh session
cannot survive the envsetup network bounce, the tmt connect provision can.
tmt syncs the repo tree to the guest as ``$TMT_TREE`` even without a
discover step, so no clone happens either. The bot submits the request with
``-e nmci_repro_test=<test>`` (and ``-e nmci_nm_copr=<url>`` when the
nightly used a copr; values must not contain spaces) and then offset-polls
the raw pipeline log: the script exit code decides the ``repro-loop`` result
line (``pass`` = the test failed = reproduced) and the SANITY_OK /
ATTEMPT / REPRO_RESULT markers carry the details. The machine is always
cancelled at the end unless the failure reproduced - then ``--reserve``
holds it for ``analyze``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from typing import Dict, List, Optional, Tuple

BEAKER_JOB_RE = re.compile(r"beaker\.engineering\.redhat\.com/jobs/(\d+)")
UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I
)

# gitlab.freedesktop.org is the only allowed URL for this repo on the TF
# 'redhat' ranch (repository allowlist, see docs.testing.farm.io); the GitHub
# mirror is rejected with "Repository URL is not allowed"
TF_GIT_URL = "https://gitlab.freedesktop.org/NetworkManager/NetworkManager-ci.git"
TF_GIT_REF = "vb/nmci-watcher"
TF_PLAN = "watcher-repro"
TF_API = "https://api.dev.testing-farm.io/v0.1"
MAX_ATTEMPTS = 10
# fix verification: 50 runs of the test with the fix applied; must fit
# the TF pipeline limit (720 min)
VERIFY_ATTEMPTS = 50
VERIFY_TIMEOUT = 12 * 60 * 60
# provisioning (until the pipeline reaches the guest) + prepare (packages,
# NM copr, vethsetup, envsetup) + the sanity pass
PROVISION_TIMEOUT = 90 * 60
# the test loop itself: up to MAX_ATTEMPTS runs of the test, must fit the
# 3h duration the plan sets for the inline execute script
LOOP_TIMEOUT = 3 * 60 * 60
TF_RESERVATION_MINUTES = 120
POLL_SECONDS = 60
ARTIFACTS_URL = "https://artifacts.redhat.testing.farm"
# dedicated key pair for the repro machines, generated on the host:
#   ssh-keygen -t ed25519 -f ~/.config/nmci-watcher/id_ed25519 -N "" -C nmci-watcher
BOT_KEY = os.path.expanduser("~/.config/nmci-watcher/id_ed25519")
BOT_KEY_PUB = BOT_KEY + ".pub"


import analysis


class ReproError(Exception):
    pass


def run_cmd(
    argv: List[str], timeout: int = 120, env: Dict[str, str] = None
) -> Tuple[int, str]:
    merged = dict(os.environ)
    if env:
        merged.update(env)
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, env=merged
        )
    except subprocess.TimeoutExpired:
        return 124, "(command timed out)"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def read_token(path: Optional[str] = None) -> Optional[str]:
    token = os.environ.get("TESTING_FARM_API_TOKEN")
    if token:
        return token.strip()
    path = path or os.path.expanduser("~/.config/nmci-watcher/testing-farm-token")
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read().strip()
        return text or None
    except OSError:
        return None


def find_latest_failure(test: str, source) -> Dict[str, str]:
    """Newest failing build of the test: build id, Beaker job, project name."""
    import collect

    conf, _ = source.read("conf.js")
    best = None
    for project in collect.parse_projects(conf):
        try:
            text, _ = source.read(f"cache/{project.project}-builds.json")
            doc = json.loads(text)
        except (OSError, ValueError):
            continue
        for obj in _walk(doc):
            if "py/object" not in obj or "id" not in obj:
                continue
            fails = obj.get("failures") or {}
            names = [k for k in fails if k != "py/id"]
            if test not in names:
                continue
            if best and obj["id"] <= best["build_id"]:
                continue
            description = " ".join(str(v) for v in _walk_values(obj, "description"))
            beaker = BEAKER_JOB_RE.search(description)
            best = {
                "project": project.project,
                "project_name": project.name,
                "build_id": obj["id"],
                "beaker_job": beaker.group(1) if beaker else None,
            }
    if not best:
        raise ReproError(f"test {test} was not found failing in any cache")
    return best


def _walk(obj):
    stack = [obj]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            yield item
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


def _walk_values(obj, key):
    for item in _walk(obj):
        if key in item:
            yield item[key]


def job_params(beaker_job_id: str) -> Dict[str, str]:
    """Compose and NM_COPR of the failing nightly, read anonymously."""
    rc, out = run_cmd(
        ["bkr", "job-results", "--prettyxml", f"J:{beaker_job_id}"], timeout=180
    )
    if rc != 0:
        raise ReproError(f"cannot read Beaker job {beaker_job_id}: {out.strip()[:200]}")
    params = {
        "compose": None,
        "nm_copr": None,
    }
    m = re.search(r"<distroRequires>.*?value=\"([^\"]+)\"", out, re.S)
    if m:
        params["compose"] = m.group(1)
    m = re.search(r'name="NM_COPR" value="([^"]+)"', out)
    if m:
        params["nm_copr"] = m.group(1).strip()
    if not params["compose"]:
        raise ReproError(f"no compose found in Beaker job {beaker_job_id}")
    return params


def tf_binary() -> str:
    """The newest testing-farm CLI available (tools ships an old one)."""
    import shutil

    for candidate in (
        os.path.expanduser("~/nmci-watch/tf-venv/bin/testing-farm"),
        os.path.expanduser("~/.local/bin/testing-farm"),
        shutil.which("testing-farm") or "/usr/bin/testing-farm",
    ):
        if candidate and os.path.exists(candidate):
            return candidate
    return "testing-farm"


def tf_env(token: str) -> Dict[str, str]:
    return {"TESTING_FARM_API_TOKEN": token}


def tf_request_argv(
    compose: str,
    test: str,
    nm_copr: Optional[str] = None,
    arch: str = "x86_64",
    max_attempts: Optional[int] = None,
    stress: bool = False,
    git_ref: str = TF_GIT_REF,
) -> List[str]:
    """The full `testing-farm request` argv, buildable without a network.

    The whole invocation is validated against the real CLI with
    --dry-run in the test suite: a renamed or misspelled option fails
    the tests, not a live repro.
    """
    argv = [
        tf_binary(),
        "request",
        # the plan publishes every attempt's report_*.html on the guest
        # (httpd :8080) - open the port so the developer and the bot can
        # browse the per-attempt reports while the machine is reserved
        "--security-group-rule-ingress",
        "tcp:0.0.0.0/0:8080",
        "--git-url",
        TF_GIT_URL,
        "--git-ref",
        git_ref,
        "--plan",
        TF_PLAN,
        "--compose",
        compose,
        "--arch",
        arch,
        "--reserve",
        "--duration",
        str(TF_RESERVATION_MINUTES),
        "--no-wait",
    ]
    if os.path.exists(BOT_KEY_PUB):
        argv += ["--ssh-public-key", BOT_KEY_PUB]
    # the plan runs the test loop in the pipeline; the env values are read
    # by the guest scripts (lowercase names - tmt lowercases the keys and
    # the values must not contain spaces, the CLI splits on them)
    argv += ["-e", f"nmci_repro_test={test}"]
    if nm_copr:
        argv += ["-e", f"nmci_nm_copr={nm_copr}"]
    if max_attempts:
        # the smoke test shortens the loop; the plan script echoes the
        # verdict into REPRO_RESULT so the parsing stays unambiguous
        argv += ["-e", f"nmci_repro_max_attempts={max_attempts}"]
    if stress:
        # the retry round: the loop runs with the machine under load
        argv += ["-e", "nmci_repro_stress=1"]
    return argv


def tf_request(
    token: str,
    compose: str,
    test: str,
    nm_copr: Optional[str] = None,
    arch: str = "x86_64",
    max_attempts: Optional[int] = None,
    stress: bool = False,
    git_ref: str = TF_GIT_REF,
) -> str:
    argv = tf_request_argv(
        compose,
        test,
        nm_copr=nm_copr,
        arch=arch,
        max_attempts=max_attempts,
        stress=stress,
        git_ref=git_ref,
    )
    rc, out = run_cmd(argv, timeout=600, env=tf_env(token))
    m = UUID_RE.search(out)
    if rc != 0 or not m:
        request_id = m.group(0) if m else None
        if request_id:
            # submitted but the CLI still failed: do not orphan the machine
            tf_cancel(token, request_id)
            raise ReproError(
                f"request {request_id} was submitted but the CLI failed "
                f"(cancelled): {out.strip()[:200]}"
            )
        raise ReproError(f"testing-farm request failed: {out.strip()[:400]}")
    return m.group(0)


def tf_status(token: str, request_id: str) -> Dict[str, str]:
    """State, guest hostname and the running stage, from the REST API."""
    import requests as requests_lib

    try:
        resp = requests_lib.get(
            f"{TF_API}/requests/{request_id}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
        )
        body = resp.json()
    except (requests_lib.RequestException, ValueError) as exc:
        return {"state": f"unknown ({exc})", "host": None, "stage": "", "output": ""}
    host = None
    for env in body.get("environments_provisioned") or []:
        for guest in env.get("guests") or []:
            host = guest.get("hostname") or host
    stage = ""
    stages = (body.get("run") or {}).get("stages") or {}
    for name, parts in stages.items():
        for part in parts:
            status = part.get("status")
            if status == "running":
                stage = f"{name}/{part.get('stage', '')}"
    return {
        "state": body.get("state", "unknown"),
        "host": host,
        "stage": stage,
        "output": json.dumps(body.get("notes") or [])[:200],
    }


def tf_pipeline_log(request_id: str) -> str:
    """The raw pipeline log; it contains the guest ip once provisioned."""
    import requests as requests_lib

    try:
        resp = requests_lib.get(
            f"{ARTIFACTS_URL}/{request_id}/pipeline.log", timeout=60
        )
        return resp.text if resp.status_code == 200 else ""
    except requests_lib.RequestException:
        return ""


def tf_guest_from_log(request_id: str) -> Optional[str]:
    """The guest ip: the most frequent lab address in the pipeline log.

    environments_provisioned stays empty while the machine is reserved,
    but tmt logs the guest address while provisioning it.
    """
    import collections

    text = tf_pipeline_log(request_id)
    if not text:
        return None
    ips = re.findall(r"\b10\.\d+\.\d+\.\d+\b", text)
    if not ips:
        return None
    return collections.Counter(ips).most_common(1)[0][0]


def tf_cancel(token: str, request_id: str) -> None:
    run_cmd([tf_binary(), "cancel", request_id], timeout=120, env=tf_env(token))


def tf_composes(token: str) -> List[str]:
    rc, out = run_cmd([tf_binary(), "composes"], timeout=180, env=tf_env(token))
    if rc != 0:
        raise ReproError(f"cannot list composes: {out.strip()[:200]}")
    return [
        line.strip() for line in out.splitlines() if line.strip().startswith("RHEL")
    ]


def resolve_compose(token: str, wanted: str) -> str:
    """The exact compose TF has, else the newest one of the same stream.

    The nightlies run on updates composes that are newer than what Testing
    Farm offers, so e.g. RHEL-10.2-updates-20261216.1 falls back to the
    newest RHEL-10.2-updates-* compose TF knows.
    """
    composes = tf_composes(token)
    if wanted in composes:
        return wanted
    base = re.sub(r"-\d{8}\.\d+$", "", wanted)
    candidates = [
        c
        for c in composes
        if c.startswith(base) and "-image-mode" not in c and "-rc-" not in c
    ]
    candidates.sort()
    if candidates:
        return candidates[-1]
    return wanted


def _ssh_base_argv(host: str) -> List[str]:
    """ssh argv with the dedicated bot key (only that identity is offered)."""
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
        # notice a dead connection within ~60s instead of hanging forever
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=4",
    ]
    if os.path.exists(BOT_KEY):
        argv += ["-i", BOT_KEY, "-o", "IdentitiesOnly=yes"]
    argv.append(f"root@{host}")
    return argv


VERDICT_RE = re.compile(
    r"REPRO_RESULT attempts=(\d+)(?:\s+reproduced=(yes|no))?(?:\s+round=(\w+))?"
)
# the result line carries a tmt duration stamp and the guest-prefixed
# test name ("00:00:06 pass /default-0/repro-loop") - the bare name also
# appears in the plan source and its comments, which the pipeline log
# streams verbatim. The TF runner is only -v (no test stdout streams),
# so this line is the PRIMARY verdict source, not a fallback.
RESULT_LINE_RE = re.compile(r"\d{2}:\d{2}:\d{2} (pass|fail) /\S*repro-loop\b")
# lines worth streaming into the Slack thread while the loop runs; the
# patterns are deliberately narrow - the log also contains the whole
# plan description and the rendered script text
INTERESTING_RE = re.compile(
    r"REPRO_RESULT attempts=|REPRO_ERROR: |SANITY_OK|SANITY_FAILED: "
    r"|ATTEMPT \d+ passed"
)


class PipelineWatch:
    """Offset-poll the raw pipeline log of one request.

    The log contains everything at TF's runner verbosity: the guest ip
    while provisioning, prepare step summaries and - when the runner
    streams test output - the SANITY_OK / ATTEMPT / REPRO_RESULT markers
    the plan script prints. When it does not, the repro-loop result
    line ("pass /repro-loop" = reproduced) and the reserve-system step are
    still there, the verdict is never dependent on live streaming.
    """

    def __init__(self, request_id: str):
        self.request_id = request_id
        self.offset = 0
        self.text = ""

    def poll(self) -> str:
        """Fetch the log once, return only the new bytes as text."""
        text = tf_pipeline_log(self.request_id)
        if len(text.encode()) <= self.offset:
            # the log is not append-only between polls in the worst
            # case (re-fetch from scratch) - only grows in practice
            return ""
        new = text.encode()[self.offset :].decode(errors="replace")
        self.offset = len(text.encode())
        self.text = text
        return new


def _output_lines(text: str):
    """Lines that can carry actual test output.

    The TF runner streams the whole plan into the pipeline log: the
    description, the request JSON and the rendered script source (long
    lines with escaped quotes and newlines). Markers must never be
    parsed out of those - the script echoes every marker it later
    prints. Two defenses work together: the plan echoes the markers
    string-split ("REPRO""_RESULT") so its source never contains the
    literal, and source-looking lines are dropped here.
    """
    for line in text.splitlines():
        if "\\n" in line or '\\"' in line:
            # escaped one-liners: the request JSON, the rendered script
            continue
        stripped = line.strip()
        if stripped.startswith(("echo ", "#", "test:", "script:")):
            continue
        yield line


def parse_verdict(watch: PipelineWatch) -> Optional[dict]:
    """The verdict from the log, or None while the loop still runs.

    The markers are authoritative; the repro-loop result line is the
    fallback for runners that do not stream test output. The exit codes
    of the plan script mean: 0 -> reproduced, 1 -> cap reached, 2 ->
    broken testbed, 3 -> the bot did not pass the test name.
    """
    text = "\n".join(_output_lines(watch.text))
    m = VERDICT_RE.search(text)
    if m:
        attempts = int(m.group(1))
        # "reproduced=yes/no" is printed by the plan script itself since
        # the cap is configurable (nmci_repro_max_attempts, the smoke test
        # shortens the loop); older logs carry only the attempts count
        if m.group(2):
            reproduced = m.group(2) == "yes"
        else:
            reproduced = attempts < MAX_ATTEMPTS
        return {
            "attempts": attempts,
            "reproduced": reproduced,
            "detail": None,
            "round": m.group(3),
        }
    if "REPRO_ERROR" in text:
        return {
            "attempts": None,
            "reproduced": False,
            "error": "the plan script did not get nmci_repro_test "
            "(bot bug, the request is cancelled)",
        }
    if "SANITY_FAILED" in text:
        return {
            "attempts": None,
            "reproduced": False,
            "error": "sanity run of 'pass' failed: the testbed on the "
            "machine is broken, this is not a reproduction",
        }
    m = RESULT_LINE_RE.search(text)
    if m:
        # the result line only exists once the test finished - no need
        # to wait for the tmt summary (the --reserve hold delays it by
        # the whole reservation). Test stdout does not stream at the
        # runner's -v verbosity, so the exit-code verdict is all the
        # log carries: pass = the test failed = reproduced, fail = cap
        # reached OR a broken testbed (the artifacts tell which).
        reproduced = m.group(1) == "pass"
        return {
            "attempts": None,
            "reproduced": reproduced,
            "detail": "verdict read from the repro-loop result line "
            "(the runner does not stream test output); details in the "
            f"artifacts {ARTIFACTS_URL}/{watch.request_id}/",
        }
    return None


def repro_test(test: str, args, progress=None, stop=None) -> dict:
    """Provision a machine, run the test loop in the pipeline, and report.

    The loop runs inside plan/watcher-repro (execute: script) - no ssh
    survives the envsetup network bounce, the tmt connect provision
    does. The bot only submits the request with the right environment
    and offset-polls the pipeline log for the verdict. The machine is kept
    reserved on BOTH verdicts (the reservation runs inside the pipeline
    anyway and self-releases after TF_RESERVATION_MINUTES): after a
    reproduction `analyze` investigates the live failure state, after a
    "not reproduced" it is a clean machine to poke around on. Only
    error paths (no machine, no verdict, stop during provisioning)
    cancel the request.
    stop() returning True aborts: during provisioning the Testing Farm
    request is cancelled, during the loop the loop is killed over ssh
    (the bot key is installed by the plan's prepare) so the machine
    stays reserved.
    """
    token = read_token()
    if not token:
        raise ReproError("no Testing Farm token found")
    if progress:
        progress(f":mag: finding the latest failing build of `{test}`…")
    source = _make_source(args)
    failure = find_latest_failure(test, source)
    if not failure["beaker_job"]:
        raise ReproError(
            f"build #{failure['build_id']} of {failure['project_name']} has no Beaker job id"
        )
    if progress:
        progress(
            f":mag: {failure['project_name']} build #{failure['build_id']}, "
            f"Beaker job J:{failure['beaker_job']} — reading its compose and NM repo"
        )
    params = job_params(failure["beaker_job"])
    compose = resolve_compose(token, params["compose"])
    if progress:
        note = (
            ""
            if compose == params["compose"]
            else f" (TF's newest of {params['compose']})"
        )
        progress(
            f":white_check_mark: provisioning {compose} x86_64 on Testing Farm{note} "
            "(no Kerberos, API token only) - the whole test loop now runs in "
            "the pipeline, this takes 30-90 minutes…"
        )
    request_id = tf_request(token, compose, test, nm_copr=params["nm_copr"])
    if progress:
        progress(f":clock1: request {request_id} submitted, waiting for the machine…")
    result = None
    try:
        result = _watch_pipeline(
            token,
            request_id,
            test,
            failure,
            params,
            compose,
            progress=progress,
            stop=stop,
        )
        # a failure that will not reproduce on an idle machine is exactly
        # the timing-race kind - and the nightly machines are never idle.
        # Retry once with the machine under CPU/IO load before giving up.
        if not result["reproduced"] and not (stop and stop()):
            if progress:
                progress(
                    f":hourglass: not reproduced on an idle machine - retrying "
                    f"under load (up to {MAX_ATTEMPTS} more attempts)…"
                )
            tf_cancel(token, request_id)
            if progress:
                progress(":recycle: idle machine released")
            request_id = tf_request(
                token, compose, test, nm_copr=params["nm_copr"], stress=True
            )
            idle_result = result
            result = _watch_pipeline(
                token,
                request_id,
                test,
                failure,
                params,
                compose,
                progress=progress,
                stop=stop,
            )
            result["idle_attempts"] = idle_result["attempts"]
            if result["reproduced"]:
                result["round"] = "stress"
                result["conn_note"] = (
                    "the failure only reproduces under load (CPU/IO stress, "
                    "after a clean idle round) - a timing/scheduling race"
                )
        if progress:
            if result["reproduced"]:
                count = (
                    f"{result['attempts']} passing attempt(s)"
                    if result["attempts"] is not None
                    else "an unknown number of attempts"
                )
                under = " under load" if result.get("round") == "stress" else ""
                progress(f":rotating_light: REPRODUCED{under} after {count}")
            else:
                progress(
                    f":tada: could NOT reproduce in {MAX_ATTEMPTS} attempts "
                    "(idle and under load)"
                )
            for note in (result.get("conn_note"), result.get("detail")):
                if note:
                    progress(f":warning: {note}")
        # the machine is kept reserved on BOTH verdicts: the reservation
        # runs inside the pipeline anyway (the reserve-system step holds
        # the guest for TF_RESERVATION_MINUTES) and a machine where the
        # test would not reproduce is exactly where one wants to poke
        # around. It self-releases when the reservation expires.
        if progress:
            progress(
                f":warning: the machine `{result['host']}` stays reserved "
                f"(~{TF_RESERVATION_MINUTES} min from the loop end) — say "
                "`analyze this` to investigate on it, or `release this` "
                "to free it now."
            )
            if result["host"]:
                progress(
                    f":page_facing_up: per-attempt reports: "
                    f"http://{result['host']}:8080/"
                )
        _keep_machine(args, result)
        return result
    finally:
        if not (result and result.get("request_id")):
            # no verdict / stopped during provisioning: nothing to keep
            tf_cancel(token, request_id)
            if progress:
                progress(":recycle: Testing Farm request cancelled, machine released")


def _watch_pipeline(
    token,
    request_id,
    test,
    failure,
    params,
    compose,
    progress=None,
    stop=None,
    timeout: int = LOOP_TIMEOUT,
) -> dict:
    """Poll the request until the loop in the pipeline delivers a verdict."""
    watch = PipelineWatch(request_id)
    deadline = time.time() + PROVISION_TIMEOUT
    host = None
    last_stage = ""
    finished_at = None
    while time.time() < deadline:
        if stop and stop():
            if host and _kill_loop_over_ssh(host):
                # the loop is killed, the plan script finishes on its
                # own and --reserve keeps the machine for inspection
                if progress:
                    progress(
                        ":octagonal_sign: stopped the test loop; the machine stays reserved"
                    )
                return {
                    "test": test,
                    "project": failure["project_name"],
                    "build": failure["build_id"],
                    "compose": params["compose"],
                    "host": host,
                    "request_id": request_id,
                    "attempts": None,
                    "reproduced": True,  # keeps the machine reserved
                    "conn_note": "stopped by the developer; the machine is "
                    "kept reserved with whatever state it is in",
                    "output_tail": watch.text[-3000:],
                }
            raise analysis.Stopped(
                "stopped during provisioning; the Testing Farm request " "was cancelled"
            )
        status = tf_status(token, request_id)
        if status["stage"] and status["stage"] != last_stage:
            last_stage = status["stage"]
            if progress:
                progress(f":hourglass: {status['stage']}…")
        new = watch.poll()
        if new:
            for line in new.splitlines():
                if progress and INTERESTING_RE.search(line):
                    progress(line.strip()[:300])
        if not host:
            host = tf_guest_from_log(request_id)
            if host:
                if progress:
                    progress(
                        f":computer: machine ready: `root@{host}` — the pipeline "
                        "is preparing the testbed (packages, NM build, veths)…"
                    )
                # provisioning + prepare are done, the loop phase (up to
                # MAX_ATTEMPTS test runs) gets its own deadline
                deadline = time.time() + timeout
        verdict = parse_verdict(watch)
        if verdict:
            if verdict.get("error"):
                raise ReproError(verdict["error"])
            return {
                "test": test,
                "project": failure["project_name"],
                "build": failure["build_id"],
                "compose": params["compose"],
                "host": host,
                "request_id": request_id,
                "attempts": verdict["attempts"],
                "reproduced": verdict["reproduced"],
                "round": verdict.get("round"),
                "conn_note": verdict.get("detail"),
                "output_tail": watch.text[-3000:],
            }
        if status["state"] in ("error", "failed") and not host:
            raise ReproError(
                f"provisioning failed: {status['output'] or status['state']}"
            )
        if status["state"] in ("error", "failed", "complete"):
            # a failing repro-loop (the "not reproduced" exit code) makes
            # TF flip the request to error - that is a normal verdict
            # path, not a crash. Give the log a grace period to catch up
            # (marker-less runners need the result line + reserve-system
            # which may lag the state flip), then give up.
            if finished_at is None:
                finished_at = time.time()
            elif time.time() - finished_at > 10 * 60:
                raise ReproError(
                    "the pipeline finished without a verdict "
                    f"({status['output'] or status['state']}) - the run most "
                    "likely broke the machine. Details in "
                    f"{ARTIFACTS_URL}/{request_id}/"
                )
        time.sleep(POLL_SECONDS)
    raise ReproError(
        "no verdict: the provisioning + test loop did not finish in time "
        f"(last stage: {last_stage or 'provisioning'})"
    )


def _kill_loop_over_ssh(host: str) -> bool:
    """Best-effort kill of the test loop so the machine stays reserved.

    Only used for the developer's `stop`: the plan script then finishes
    on its own and the --reserve step keeps the machine. Returns False
    when ssh does not work (the key may not be in place yet or the
    network is bouncing) - the caller cancels the request then.
    """
    if not host:
        return False
    rc, _ = run_cmd(
        _ssh_base_argv(host) + ["pkill -f runtest.sh; true"],
        timeout=60,
    )
    return rc == 0


def _make_source(args):
    import collect

    return collect.Source(args.source, args.verify_tls)


def _state(args):
    import state as state_mod

    return state_mod.State(os.path.join(args.state_dir, "state.json"))


def _keep_machine(args, result: dict) -> None:
    st = _state(args)
    st.keep_reserved(
        result["test"],
        {
            "host": result["host"],
            "request_id": result["request_id"],
            "compose": result["compose"],
            "project": result["project"],
            "build": result["build"],
            "attempts": result["attempts"],
            "reproduced": result["reproduced"],
            "round": result.get("round"),
        },
    )
    st.save()


def analyze_on_reserved(
    test: str, args, want_mr: bool = False, progress=None, stop=None, ask_fn=None
) -> dict:
    """Agent analysis on the machine a previous repro left reserved."""
    st = _state(args)
    info = st.get_reserved(test)
    if not info:
        raise ReproError(
            f"no reserved machine for `{test}` — it is only kept when the "
            "failure reproduces (`repro " + test + "`)"
        )
    token = read_token()
    if not token:
        raise ReproError("no Testing Farm token found")
    # a quick probe before burning model calls on a dead machine
    rc, _ = run_cmd(_ssh_base_argv(info["host"]) + ["echo alive"], timeout=45)
    if rc != 0:
        raise ReproError(
            f"the reserved machine `{info['host']}` is unreachable (the failing "
            "test most likely broke its connectivity) — say `release this` and "
            "re-run `repro this` if you need a fresh machine"
        )
    if progress:
        progress(
            f":microscope: analyzing on the reserved machine `{info['host']}` "
            "(ssh, journal, live state)…"
        )
    result = investigate_on_machine(
        test,
        info["host"],
        args,
        {
            "project": info.get("project", ""),
            "build": info.get("build", ""),
            "compose": info.get("compose", ""),
            "output_tail": "",
            "attempts": info.get("attempts", -1),
            "round": info.get("round"),
        },
        progress=progress,
        want_mr=want_mr,
        stop=stop,
        ask_fn=ask_fn,
    )
    if progress:
        progress(
            "The machine is still reserved — say `release this` when you are "
            "done with it."
        )
    return result


def release_machine(test: str, args, progress=None) -> str:
    """Free the machine a repro left reserved."""
    st = _state(args)
    info = st.get_reserved(test)
    if not info:
        return f"No reserved machine for `{test}`."
    token = read_token()
    if token:
        tf_cancel(token, info["request_id"])
    st.clear_reserved(test)
    st.save()
    if progress:
        progress(f":recycle: released {info['host']}")
    return f"Released `{info['host']}`."


INVESTIGATION_PROMPT_FILE = os.path.join(
    os.path.dirname(__file__), "prompts", "repro.md"
)


def investigate_on_machine(
    test: str,
    host: str,
    args,
    result: dict,
    progress=None,
    want_mr: bool = False,
    stop=None,
    ask_fn=None,
) -> dict:
    """Agent loop on the live machine after the failure was reproduced."""
    import analysis
    import triage

    key = triage.read_key(args.key_file)
    if not key:
        raise ReproError("no EnMaaS key found")
    if progress:
        progress(
            f":microscope: the failure is live on `{host}` — investigating "
            "on the machine (journal, routes, NM state)…"
        )
    nm_version = ""
    m = re.search(r"NetworkManager-[0-9][^\s]*", result.get("output_tail", ""))
    if m:
        nm_version = m.group(0)
    facts = [
        f"- test: {test}",
        f"- project: {result['project']}, build #{result['build']}",
        f"- compose: {result['compose']}",
        f"- the test loop failed after {result['attempts']} passing attempt(s)",
        f"- NetworkManager on the machine: {nm_version or 'unknown'}",
        "- the test ran from /root/NetworkManager-ci with ./test_run.sh",
        "- the machine is disposable and reserved for this investigation",
        "- EVERY attempt left a report in /tmp/report_*.html (fresh ones"
        " also copied to the httpd root): list /var/www/html or use"
        " curl on localhost:8080 for the per-attempt reports and"
        " compare the failing attempt with the passing ones",
    ]
    if result.get("round") == "stress":
        idle = result.get("idle_attempts")
        idle_note = f" (after {idle} clean idle attempts)" if idle is not None else ""
        facts.append(
            "- IMPORTANT: the failure reproduced ONLY under CPU/IO load"
            f"{idle_note} - this is a timing/scheduling race. Explain WHY "
            "from the journal and the NM logs: which operation missed its "
            "window, what the load delayed (activation, DHCP, carrier "
            "watch, DAD...), and whether the test's timeout is simply too "
            "tight for a loaded machine"
        )
    facts_text = "FACTS:\n" + "\n".join(facts)
    client = triage.Client(key)
    client.repo = args.repo
    with open(INVESTIGATION_PROMPT_FILE, encoding="utf-8") as f:
        system = f.read()
    answer = analysis.agent_loop(
        client,
        system,
        facts_text,
        triage.MODELS[0],
        progress=lambda n, text: progress(text) if progress else None,
        ssh_host=host,
        stop=stop,
        ask_fn=ask_fn,
    )
    answer["test"] = test
    if want_mr and answer.get("proposed_fix"):
        try:
            answer["mr_url"] = analysis.create_merge_request(test, answer, args)
        except Exception as exc:  # noqa: BLE001
            answer["mr_error"] = f"{type(exc).__name__}: {exc}"
    return answer


def verify_test(
    test: str,
    args,
    fix: dict,
    stress: bool = False,
    attempts: int = VERIFY_ATTEMPTS,
    compose_hint: Optional[str] = None,
    progress=None,
    stop=None,
) -> dict:
    """Verify a proposed fix: run the test `attempts` times on a fresh
    machine with the fix applied (the verify branch carries the watcher
    plan AND the fix). All runs passing = the fix holds; a failure means
    it does not. The machine is always released - verification is not
    an investigation."""
    import gitlab_mr

    token = read_token()
    if not token:
        raise ReproError("no Testing Farm token found")
    if progress:
        progress(
            ":scroll: creating the verification branch (vb/nmci-watcher + the fix)…"
        )
    branch = gitlab_mr.create_verify_branch(
        test, fix["file"], fix["old_text"], fix["new_text"]
    )
    if progress:
        progress(f":white_check_mark: verification branch `{branch}` created")
    source = _make_source(args)
    try:
        failure = find_latest_failure(test, source)
        params = job_params(failure["beaker_job"])
        compose = resolve_compose(token, params["compose"])
        copr = params["nm_copr"]
    except ReproError:
        # the failure may have healed since - verify on the compose the
        # repro used, or the newest RHEL-10 updates stream
        import smoke as _smoke

        compose = compose_hint or _smoke.pick_compose(token)
        params = {"compose": compose, "nm_copr": None}
        copr = None
        if progress:
            progress(
                f":warning: {test} is not failing in the cache anymore - "
                f"verifying on {compose}"
            )
    if progress:
        load_note = " under load" if stress else ""
        progress(
            f":wind_chime: provisioning {compose} - the test runs {attempts}x "
            f"with the fix{load_note} (can take hours, say `stop` to cancel)…"
        )
    request_id = tf_request(
        token,
        compose,
        test,
        nm_copr=copr,
        max_attempts=attempts,
        stress=stress,
        git_ref=branch,
    )
    try:
        result = _watch_pipeline(
            token,
            request_id,
            test,
            {"project_name": "verify", "build_id": 0},
            params,
            compose,
            progress=progress,
            stop=stop,
            timeout=VERIFY_TIMEOUT,
        )
        result["branch"] = branch
        result["stress"] = stress
        # inverted semantics: the loop caps out (all tests pass) = the
        # fix holds; the test failing = it does not
        result["fix_holds"] = not result["reproduced"]
        return result
    finally:
        tf_cancel(token, request_id)
        if progress:
            progress(":recycle: Testing Farm request cancelled, machine released")

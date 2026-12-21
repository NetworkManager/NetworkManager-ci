"""Reproduce one failing NMCI test on a disposable Testing Farm machine.

No Kerberos is involved anywhere: Testing Farm authenticates with an API
token (``~/.config/nmci_watcher/testing-farm-token``), the Beaker job of the
failing nightly is only READ (``bkr job-results`` works anonymously) to copy
its compose and the NetworkManager copr repo, and the bot gets root ssh on
the guest through ``--ssh-public-key``. The machine is always cancelled at
the end, also when the reproduction fails halfway.

Flow: find the latest failing build in the cache -> read its Beaker job
parameters (compose, NM_COPR) -> ``testing-farm request --reserve`` with
``plan/watcher-repro`` (provision-only plan) -> ssh in, install the NM
build the nightly used, clone NetworkManager-ci, run ``./test_run.sh <test>``
in a loop until it fails (or a cap) -> report -> cancel the request.
"""

from __future__ import annotations

import base64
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
NMCI_URL = "https://github.com/NetworkManager/NetworkManager-ci.git"
MAX_ATTEMPTS = 10
PROVISION_TIMEOUT = 45 * 60
TF_RESERVATION_MINUTES = 120
SSH_TIMEOUT = 60 * 60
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


def tf_request(token: str, compose: str, arch: str = "x86_64") -> str:
    argv = [
        tf_binary(),
        "request",
        "--git-url",
        TF_GIT_URL,
        "--git-ref",
        TF_GIT_REF,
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
        # the plan installs this key itself (NMCI_WATCHER_PUBKEY_B64,
        # base64 because the cli splits -e values on spaces); do not
        # depend on the reservation flow of the particular compose
        with open(BOT_KEY_PUB, encoding="utf-8") as f:
            pubkey = f.read().strip()
        argv += [
            "-e",
            "NMCI_WATCHER_PUBKEY_B64=" + base64.b64encode(pubkey.encode()).decode(),
        ]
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


def tf_machine_ready(request_id: str) -> bool:
    """True once the pipeline holds the machine in the reserved state.

    The reserve-system step is injected by --reserve and starts right
    after the plan's own test finished - at that point guest setup,
    envsetup and the test have all completed.
    """
    return "reserve-system" in tf_pipeline_log(request_id)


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


def run_loop_detached(host, script, progress=None, stop=None, timeout=SSH_TIMEOUT):
    """Start the test loop detached on the guest and poll its log.

    The envsetup renames the network devices, which bounces the very
    network the ssh session runs over - a single streamed session
    cannot survive it. The loop therefore runs under nohup on the
    guest and every poll is a fresh connection that simply retries
    after a bounce.
    """
    log = "/var/tmp/repro.log"
    start_cmd = (
        "cat > /var/tmp/repro.sh; chmod +x /var/tmp/repro.sh; "
        f"nohup bash /var/tmp/repro.sh > {log} 2>&1 & echo LOOP_STARTED"
    )
    _start_with_retries(host, start_cmd, script, progress=progress)
    if progress:
        progress(":hourglass: test loop started on the guest, polling…")
    interesting = re.compile(r"ATTEMPT|REPRO_|SANITY_|error:|Error|ASSERT FAILED|Traceback")
    deadline = time.time() + timeout
    offset = 0
    out = ""
    while time.time() < deadline:
        if stop and stop():
            _ssh_attempt(
                host,
                "pkill -f repro.sh; true",
                timeout=60,
                progress=None,
                stop=None,
            )
            out += "\nSTOPPED BY THE DEVELOPER\n"
            return 137, out
        time.sleep(POLL_SECONDS)
        poll_cmd = f"tail -c +{offset + 1} {log} 2>/dev/null; echo __POLL_DONE__"
        rc, new = _ssh_attempt(host, poll_cmd, timeout=120, progress=None, stop=None)
        if "__POLL_DONE__" not in new:
            # the poll failed (network still bouncing) - try again later
            continue
        new = new.split("__POLL_DONE__")[0]
        offset += len(new.encode())
        out += new
        for line in new.splitlines():
            if progress and interesting.search(line):
                progress(line.strip()[:300])
        if "REPRO_RESULT" in new:
            return 0, out
        if "REPRO_SCRIPT_STARTED" not in out:
            # the log rotated or the loop died instantly
            return rc, out
    return 124, out + "\n(polling deadline exceeded)"


def ssh_run(
    host: str,
    script: str,
    timeout: int = SSH_TIMEOUT,
    progress=None,
    stop=None,
):
    """Run a short script on the guest as root (one ssh session)."""
    return _ssh_attempt(host, "bash -s", timeout, progress, stop, stdin_data=script)


def _ssh_attempt(host, command, timeout, progress, stop, stdin_data=None):
    argv = _ssh_base_argv(host) + [command]
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert proc.stdin
    if stdin_data is not None:
        proc.stdin.write(stdin_data)
    proc.stdin.close()
    collected = []
    stopped = False
    for line in proc.stdout:
        collected.append(line)
        if progress and line.strip():
            progress(line.strip()[:300])
        if stop and stop():
            stopped = True
            proc.kill()
            collected.append("STOPPED BY THE DEVELOPER\n")
            break
        if len(collected) > 5000:
            collected = collected[-5000:]
    rc = proc.wait(timeout=timeout)
    if stopped:
        return 137, "".join(collected)
    return rc, "".join(collected)


def _start_with_retries(host, start_cmd, script, progress=None, attempts: int = 3):
    """Start the detached loop, retrying while the key may still install."""
    last = ""
    for attempt in range(1, attempts + 1):
        rc, out = _ssh_attempt(
            host,
            start_cmd,
            timeout=120,
            progress=None,
            stop=None,
            stdin_data=script,
        )
        if "LOOP_STARTED" in out:
            return out
        last = out
        if attempt < attempts and SSH_CONNECT_FAIL.search(out):
            if progress:
                progress(
                    f":warning: cannot ssh into {host} yet (attempt {attempt}), "
                    "the key may still be installing - retrying in 60s…"
                )
            time.sleep(60)
    fail = SSH_CONNECT_FAIL.search(last)
    raise ReproError(
        f"could not start the test loop on `{host}` ("
        + (fail.group(0) if fail else f"rc output: {last[-200:]!r}")
        + ")"
    )


GUEST_SCRIPT = """
echo REPRO_SCRIPT_STARTED
set -x
cat > /etc/yum.repos.d/nm-main.repo <<REPO
[nm-main]
name=NetworkManager main (debug)
baseurl={nm_copr}
enabled=1
gpgcheck=0
REPO
dnf -y upgrade NetworkManager NetworkManager-libnm
rpm -q NetworkManager
if [ ! -d /root/NetworkManager-ci ]; then
    git clone -q {nmci_url} /root/NetworkManager-ci
fi
cd /root/NetworkManager-ci

# sanity first: the pass placeholder builds and validates the whole
# testbed (veths, testeth0, dnsmasq); if it fails the machine cannot
# run any test and the real test would produce a fake reproduction
if ./test_run.sh pass; then
    echo "SANITY_OK"
else
    echo "SANITY_FAILED: the testbed is broken, not the test"
    journalctl -u NetworkManager --no-pager | tail -n 100
    exit 0
fi

a=0
while ./test_run.sh {test}; do
    a=$((a+1))
    echo "ATTEMPT $a passed"
    [ $a -ge {max_attempts} ] && break
done
echo "REPRO_RESULT attempts=$a (0 means the first run already failed)"
journalctl -u NetworkManager --no-pager | tail -n 150
"""


SSH_CONNECT_FAIL = re.compile(
    r"Permission denied|Connection refused|No route to host|"
    r"Connection timed out|Connection closed by remote host|Host key verification failed"
)


def repro_test(test: str, args, progress=None, stop=None) -> dict:
    """Provision a machine, run the test loop, and report.

    When the failure reproduces, the machine is left installed and
    reserved (with the failed state on it) and remembered in the state,
    so `analyze` can continue on it; otherwise it is released.
    stop() returning True aborts: during provisioning the Testing Farm
    request is cancelled, during the test loop the machine is kept.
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
            "(no Kerberos, API token only; takes 10-20 min)…"
        )
    request_id = tf_request(token, compose)
    if progress:
        progress(f":clock1: request {request_id} submitted, waiting for the machine…")
    host = None
    deadline = time.time() + PROVISION_TIMEOUT
    last_stage = ""
    result = None
    try:
        while time.time() < deadline:
            if stop and stop():
                tf_cancel(token, request_id)
                raise analysis.Stopped(
                    "stopped during provisioning; the Testing Farm request "
                    "was cancelled"
                )
            status = tf_status(token, request_id)
            if status["state"] in ("error", "failed"):
                raise ReproError(
                    f"provisioning failed: {status['output'] or status['state']}"
                )
            if status["stage"] and status["stage"] != last_stage:
                last_stage = status["stage"]
                if progress:
                    progress(f":hourglass: {status['stage']}…")
            # the guest ip only shows up in the pipeline log, and the
            # machine is usable once the reserve-system step holds it
            if not status["host"]:
                status["host"] = tf_guest_from_log(request_id)
            if status["host"] and tf_machine_ready(request_id):
                host = status["host"]
                break
            if status["state"] == "complete" and not status["host"]:
                raise ReproError(
                    "the request finished without a machine "
                    f"({status['output'] or 'no notes'})"
                )
            time.sleep(POLL_SECONDS)
        if not host:
            raise ReproError(
                f"no machine after {PROVISION_TIMEOUT // 60} min, "
                f"last status: {status['output'] or status['state']}"
            )
        if progress:
            progress(
                f":computer: machine ready: `root@{host}` — installing the NM build "
                f"the nightly used and running `{test}` (up to {MAX_ATTEMPTS} attempts)…"
            )
        rc, out = run_loop_detached(
            host,
            GUEST_SCRIPT.format(
                nm_copr=params["nm_copr"] or "",
                nmci_url=NMCI_URL,
                test=test,
                max_attempts=MAX_ATTEMPTS,
            ),
            progress=progress,
            stop=stop,
        )
        if "STOPPED BY THE DEVELOPER" in out:
            result = {
                "test": test,
                "project": failure["project_name"],
                "build": failure["build_id"],
                "compose": params["compose"],
                "host": host,
                "request_id": request_id,
                "attempts": None,
                "reproduced": True,
                "conn_note": "stopped by the developer; the machine is kept "
                "reserved with whatever state it is in",
                "output_tail": out[-3000:],
            }
            if progress:
                progress(":octagonal_sign: stopped; the machine stays reserved")
            _keep_machine(args, result)
            return result
        if "REPRO_SCRIPT_STARTED" not in out:
            # the script never ran: ssh could not log in at all (all
            # retries failed) - this is a setup failure, not a reproduction
            fail = SSH_CONNECT_FAIL.search(out)
            raise ReproError(
                f"could not ssh into the machine `{host}` ("
                + (fail.group(0) if fail else "connection failed")
                + ") - the Testing Farm request is cancelled. If this "
                "keeps happening, the key in the plan's "
                "NMCI_WATCHER_PUBKEY did not reach the guest."
            )
        m = re.search(r"REPRO_RESULT attempts=(\d+)", out)
        passed_attempts = len(re.findall(r"ATTEMPT \d+ passed", out))
        conn_note = None
        if m:
            attempts = int(m.group(1))
            reproduced = attempts < MAX_ATTEMPTS
        elif rc != 0 or passed_attempts > 0:
            # the loop only ends by itself when the test fails; losing the
            # connection mid-loop means the failing run broke the machine
            attempts = passed_attempts
            reproduced = True
            conn_note = (
                "the connection to the machine was lost during the test loop "
                f"({passed_attempts} attempt(s) had passed before that) — the "
                "failing run most likely took the machine's connectivity with "
                "it. The machine is kept reserved in its post-failure state."
            )
        else:
            attempts = None
            reproduced = False
            conn_note = "the run produced no result"
        result = {
            "test": test,
            "project": failure["project_name"],
            "build": failure["build_id"],
            "compose": params["compose"],
            "host": host,
            "request_id": request_id,
            "attempts": attempts,
            "reproduced": reproduced,
            "conn_note": conn_note,
            "output_tail": out[-3000:],
        }
        if progress:
            if result["reproduced"]:
                count = (
                    f"{attempts} passing attempt(s)"
                    if attempts is not None
                    else "an unknown number of attempts"
                )
                progress(f":rotating_light: REPRODUCED after {count} on {host}")
            else:
                progress(
                    f":tada: could NOT reproduce in {MAX_ATTEMPTS} attempts on {host}"
                )
            if conn_note:
                progress(f":warning: {conn_note}")
        if result["reproduced"]:
            progress(
                f":warning: the machine stays reserved — say `analyze this` "
                "to find the cause on it, or `release this` to free it."
            )
            _keep_machine(args, result)
        return result
    finally:
        if not (result and result.get("reproduced")):
            tf_cancel(token, request_id)
            if progress:
                progress(":recycle: Testing Farm request cancelled, machine released")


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
        },
    )
    st.save()


def analyze_on_reserved(
    test: str, args, want_mr: bool = False, progress=None, stop=None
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
        },
        progress=progress,
        want_mr=want_mr,
        stop=stop,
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
    ]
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
    )
    answer["test"] = test
    if want_mr and answer.get("proposed_fix"):
        try:
            answer["mr_url"] = analysis.create_merge_request(test, answer, args)
        except Exception as exc:  # noqa: BLE001
            answer["mr_error"] = f"{type(exc).__name__}: {exc}"
    return answer

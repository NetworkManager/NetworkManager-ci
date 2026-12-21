"""Weekly Testing Farm integration smoke test for the nmci watcher.

Provisions a REAL machine through the same path the ``repro`` command
uses (``plan/watcher-repro``) and runs the ``pass`` placeholder in the
test loop: when the whole chain works, ``pass`` passes
``--max-attempts`` times, the verdict is "not reproduced" and the
request is cancelled. Any other outcome - provisioning failure, broken
testbed (``pass`` failing!), verdict parsing failure, no ssh into the
reserved machine - is a failure and is reported to Slack.

This catches what unit tests cannot: plan schema drift, TF API changes,
runner verbosity changes breaking the verdict parsing, ssh key or
provisioning problems. It is the "can it always provision a machine"
guarantee, verified against the real Testing Farm, on a schedule.

Run by ``nmci-watcher-smoke.timer`` (weekly); see systemd/ in this
directory. Exit code 0 = the chain works, 1 = it does not.
"""

from __future__ import annotations

import argparse
import time
from typing import Optional, Tuple

import notify
import repro

# how many times the `pass` placeholder must pass before the smoke is
# satisfied; keep it small - every run costs a real machine for ~30 min
DEFAULT_MAX_ATTEMPTS = 2
SSH_PROBE_ATTEMPTS = 3
# the plan script runs a deterministic one-attempt failure for this test
# name: the REPRODUCED path (markers, exit code, reservation) can be
# integration-tested without a real bug and without the production bot
SMOKE_FAIL_TEST = "smoke-fail"


def pick_compose(token: str) -> str:
    """The newest RHEL-10 updates compose TF currently offers.

    The nightly projects the repro reproduces run on RHEL-10 updates
    streams, so the smoke uses the same; a compose nobody can provision
    (or a pre-release stream like ctc) would fail the smoke for the
    wrong reason.
    """
    composes = repro.tf_composes(token)
    candidates = [
        c
        for c in composes
        if c.startswith("RHEL-10")
        and "-image-mode" not in c
        and "-rc-" not in c
        and "rawhide" not in c
    ]
    # prefer the updates streams the nightlies actually run on
    updates = [c for c in candidates if "-updates" in c]
    candidates = updates or candidates
    if not candidates:
        raise repro.ReproError(f"no RHEL-10 compose available: {composes[:10]}")
    return sorted(candidates)[-1]


def probe_ssh(host: Optional[str], progress=None) -> Tuple[bool, str]:
    """Verify the bot key works on the guest (the `analyze` path).

    The machine is held by --reserve at this point, so the probe also
    proves the reservation flow. A few retries: lab networking can be
    flaky right after a test loop.
    """
    if not host:
        return False, "no guest ip in the pipeline log"
    for attempt in range(1, SSH_PROBE_ATTEMPTS + 1):
        rc, out = repro.run_cmd(repro._ssh_base_argv(host) + ["echo alive"], timeout=45)
        if rc == 0 and "alive" in out:
            return True, f"ssh to root@{host} OK (attempt {attempt})"
        if progress:
            progress(f":warning: ssh probe {attempt} failed: {out.strip()[:120]}")
        time.sleep(30)
    return False, f"ssh to root@{host} failed {SSH_PROBE_ATTEMPTS}x"


def smoke(args, progress=None) -> Tuple[bool, str]:
    """Run the whole chain once; returns (ok, report text)."""
    token = repro.read_token(args.token_file)
    if not token:
        raise repro.ReproError("no Testing Farm token found")
    compose = args.compose or pick_compose(token)
    # pass mode: `pass` must pass max_attempts times -> "not reproduced".
    # fail mode: the plan runs the deterministic smoke-fail script ->
    # "reproduced" after 1 attempt; also verifies the --reserve hold.
    fail_mode = args.mode == "fail"
    test = SMOKE_FAIL_TEST if fail_mode else "pass"
    started = time.time()

    minutes = lambda: int((time.time() - started) / 60)  # noqa: E731
    if progress:
        progress(
            f":wind_chime: TF smoke ({args.mode} mode): provisioning {compose} "
            f"for the `{test}` loop…"
        )
    request_id = repro.tf_request(token, compose, test, max_attempts=args.max_attempts)
    try:
        result = repro._watch_pipeline(
            token,
            request_id,
            test,
            {"project_name": "smoke", "build_id": 0},
            {"compose": compose},
            compose,
            progress=progress,
        )
        ssh_ok, ssh_note = probe_ssh(result["host"], progress=progress)
        artifacts = f"{repro.ARTIFACTS_URL}/{request_id}/"
        head = (
            f"TF smoke ({args.mode} mode) on {compose} ({minutes()} min), "
            f"request {request_id}"
        )
        expected_reproduced = fail_mode
        expected_attempts = 1 if fail_mode else args.max_attempts
        if result["reproduced"] != expected_reproduced:
            # pass mode: `pass` failing = broken testbed; fail mode: the
            # deterministic failure script did not run = plan drift
            return (
                False,
                f":rotating_light: {head}: got reproduced={result['reproduced']} "
                f"(attempts={result['attempts']}), expected {expected_reproduced} "
                "- the testbed or the plan is broken. "
                f"{ssh_note}. Details: {artifacts}",
            )
        if result["attempts"] is not None and (result["attempts"] != expected_attempts):
            return (
                False,
                f":rotating_light: {head}: the loop ran {result['attempts']}x, "
                f"expected {expected_attempts}x - the loop or the verdict "
                f"parsing is off. {ssh_note}. Details: {artifacts}",
            )
        if fail_mode:
            # the whole point of a reproduction is that --reserve holds
            # the machine for `analyze` afterwards: the pipeline is done
            # at this point, so a "running" request state = held machine
            status = repro.tf_status(token, request_id)
            if status["state"] != "running":
                return (
                    False,
                    f":rotating_light: {head}: verdict OK but the machine is NOT "
                    f"held in the reserved state (request {status['state']}) - "
                    "`analyze` would have nothing "
                    f"to work on. {ssh_note}. Details: {artifacts}",
                )
        if not ssh_ok:
            return (
                False,
                f":rotating_light: {head}: the loop and the verdict are OK "
                f"but {ssh_note} - `analyze` would not work on a reserved "
                f"machine. Details: {artifacts}",
            )
        attempts_note = (
            f"the loop reported attempts={result['attempts']}"
            if result["attempts"] is not None
            else "the verdict came from the repro-loop result line"
        )
        if fail_mode:
            return (
                True,
                f":white_check_mark: {head}: the REPRODUCED path works "
                f"({attempts_note}, machine held reserved), {ssh_note}.",
            )
        return (
            True,
            f":white_check_mark: {head}: `pass` passed as expected "
            f"({attempts_note}), {ssh_note}. The repro chain works end to end.",
        )
    finally:
        repro.tf_cancel(token, request_id)
        if progress:
            progress(":recycle: Testing Farm request cancelled, machine released")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--compose",
        help="compose to provision (default: newest RHEL-10 updates TF offers)",
    )
    parser.add_argument(
        "--mode",
        choices=("pass", "fail"),
        default="pass",
        help="pass: `pass` must pass N times (not reproduced); fail: the "
        "plan runs a deterministic failure (the REPRODUCED path)",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=DEFAULT_MAX_ATTEMPTS,
        help=f"times the pass placeholder must pass (default: {DEFAULT_MAX_ATTEMPTS})",
    )
    parser.add_argument(
        "--token-file",
        default=None,
        help="Testing Farm token file (default: ~/.config/nmci-watcher/testing-farm-token)",
    )
    parser.add_argument(
        "--slack-webhook",
        default=None,
        help="(default: env SLACK_WEBHOOK_URL or ~/.config/nmci-watcher/slack-webhook)",
    )
    parser.add_argument("--no-slack", action="store_true", help="print instead")
    args = parser.parse_args()

    ok = False
    try:
        report = smoke(args, progress=lambda text: print(text, flush=True))
        ok = report[0]
    except Exception as exc:  # noqa: BLE001
        report = (
            False,
            f":rotating_light: TF smoke did not finish: {type(exc).__name__}: {exc}",
        )
    print(report[1])
    webhook = None if args.no_slack else notify.read_webhook(args.slack_webhook)
    if webhook:
        try:
            notify.send(webhook, report[1])
        except notify.NotifyError as exc:
            print(f"slack notification failed: {exc}")
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()

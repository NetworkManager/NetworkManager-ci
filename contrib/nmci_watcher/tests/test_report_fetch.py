import base64
import gzip

import report_fetch

NM_LOG = "\n".join(
    [
        "<info>  [1.0] NetworkManager (version 1.54.4-4.el9_9) is starting...",
        "<trace> [2.0] platform: noisy trace line",
        "<debug> [3.0] dhcp6 (testX6): debug line",
        "<info>  [4.0] device (testX6): state change: disconnected -> prepare",
        "<info>  [5.0] device (eth3): state change: other device",
        "<warn>  [6.0] dhcp6 (testX6): no address received in managed mode",
        "<warn>  [7.0] dhcp6 (testX6): no address received in managed mode",
    ]
)


def make_html(message_extra=""):
    data = base64.b64encode(gzip.compress(NM_LOG.encode())).decode()
    return f"""<html><body>
<div>Summary</div>
<div>Error Message</div>
<div>ASSERT FAILED: `nmcli connection up id con_ipv6` exited with 4</div>
<div>Error: Connection activation failed: IP configuration could not be reserved</div>
<div>Hint: use 'journalctl -xe NM_CONNECTION=u + NM_DEVICE=testX6'</div>
{message_extra}
<div>Error Traceback</div>
<div>Traceback (most recent call last):</div>
<div>AssertionError: `nmcli connection up id con_ipv6` exited with 4</div>
<div>(59) Status After Scenario</div>
<div>other text that must not be included</div>
<div class="embed-button" id="embed_button_abc">(88) NM</div>
<pre id="embed_abc"><span>Download</span><span compressed="true" mime="text/plain" data="{data}"></span></pre>
</body></html>"""


def test_excerpt_error_journal_and_version():
    ex = report_fetch.make_excerpt(make_html())
    assert "exited with 4" in ex.error_text
    assert "must not be included" not in ex.error_text
    assert ex.traceback_tail.endswith("exited with 4")
    assert ex.device == "testX6"
    assert ex.nm_version == "1.54.4-4.el9_9"
    assert "no address received in managed mode" in ex.journal
    assert "state change: disconnected -> prepare" in ex.journal
    assert "noisy trace" not in ex.journal and "debug line" not in ex.journal
    assert "other device" not in ex.journal
    assert ex.journal.count("no address received") == 1
    assert ex.hint == "assertion failure"


def test_long_message_is_cut():
    extra = "".join(f"<div>line {i}</div>" for i in range(100))
    ex = report_fetch.make_excerpt(make_html(extra))
    lines = ex.error_text.splitlines()
    assert len(lines) <= report_fetch.MAX_MESSAGE_LINES + 1
    assert "... (cut) ..." in lines


def test_message_that_is_only_a_traceback():
    html = """<html><body><div>Error Message</div><div>Download</div>
<div>Traceback (most recent call last):</div><div>TimeoutExpired: timed out after 5 seconds</div>
<div>(59) Status After Scenario</div></body></html>"""
    ex = report_fetch.make_excerpt(html)
    assert "TimeoutExpired" in ex.error_text
    assert "Download" not in ex.error_text
    assert ex.hint == "timeout of a command or step"


def test_report_without_error_section():
    ex = report_fetch.make_excerpt("<html><body>PASS</body></html>")
    assert ex.error_text == "" and ex.journal == ""


def test_journal_cap_keeps_head_and_tail():
    log = "\n".join(f"<warn>  [{i}.0] problem number {i}" for i in range(500))
    text = report_fetch.journal_excerpt(log, None, cap=30)
    lines = text.splitlines()
    assert len(lines) == 31
    assert "problem number 0" in lines[0] and "problem number 499" in lines[-1]


COMMANDS = """--------------------------------------------------
(128) Command `ip route`
['ip', 'route'] returned 0 in 0.002s
STDOUT:
default via 1.2.3.4

--------------------------------------------------
(130) Command `ping6 -c 2 fd01:aaa1::1`
['ping6', '-c', '2', 'fd01:aaa1::1'] returned 1 in 11.018s
STDOUT:
PING fd01:aaa1::1 56 data bytes
2 packets transmitted, 0 received, 100% packet loss

--------------------------------------------------
"""


def html_with_commands_and_steps():
    data = base64.b64encode(gzip.compress(COMMANDS.encode())).decode()
    return f"""<html><body>
<div>Error Message</div><div>ASSERT FAILED:</div>
<div>Error Traceback</div>
<div>Traceback (most recent call last):</div>
<div>  File "features/steps/commands.py", line 1021, in ping6_domain</div>
<div>    assert rc == 0</div>
<div>AssertionError</div>
<div></div>
<div>SKIP</div><div>Then</div><div>Ping6</div><div>"fd01:aaa2::1"</div>
<div>PASS</div><div>After</div><div>scenario</div>
<div>(131) Status After Scenario</div>
<div class="embed-button" id="embed_button_c1">(130) Commands</div>
<pre id="embed_c1"><span compressed="true" mime="text/plain" data="{data}"></span></pre>
</body></html>"""


def test_failed_commands_are_added_and_step_list_is_not_in_the_traceback():
    ex = report_fetch.make_excerpt(html_with_commands_and_steps())
    assert "ping6 -c 2 fd01:aaa1::1" in ex.commands
    assert "exit 1 in 11.018s" in ex.commands
    assert "100% packet loss" in ex.commands
    assert "ip route" not in ex.commands
    assert "assert rc == 0" in ex.traceback_tail
    assert "Ping6" not in ex.traceback_tail and "SKIP" not in ex.traceback_tail


def test_old_cached_excerpt_without_commands_still_loads():
    data = report_fetch.make_excerpt(make_html()).to_dict()
    del data["commands"]
    assert report_fetch.Excerpt(**data).commands == ""

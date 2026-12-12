import io
import json
import re

import pytest
from rich.console import Console

from showrun.cast import CastTee, replay
from showrun.check import rehearse
from showrun.export import to_markdown, to_script
from showrun.keys import ScriptedKeys
from showrun.model import DemoError, parse_demo
from showrun.player import Player
from showrun.record import Recorder
from showrun.shell import Shell

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\r")


def plain(s):
    return ANSI.sub("", s)


def demo(yaml_text, **vars):
    return parse_demo(yaml_text, vars)


def play(d, keys=(), **kw):
    buf = io.StringIO()
    console = Console(file=buf, width=100, force_terminal=True, color_system="truecolor")
    p = Player(d, console=console, keys=ScriptedKeys(list(keys)), sleep=lambda s: None, **kw)
    fails = p.play()
    return plain(buf.getvalue()), p, fails


# ---------------------------------------------------------------- model
def test_shorthand_vars_and_validation():
    d = demo("vars: {name: world}\nsteps:\n  - echo hello {{name}}\n  - run: echo '{{ json . }}'\n", name="there")
    assert d.steps[0].run == "echo hello there"
    assert d.steps[1].run == "echo '{{ json . }}'"  # unknown names pass through


@pytest.mark.parametrize("bad", [
    "steps: [{hidden: true}]",
    "steps: [{run: ls, output: x}]",           # canned output needs execute: false
    "steps: [{run: ls, expect_exit: maybe}]",
    "steps: [{run: ls, highlight: '('}]",
    "steps: [{run: ls, bogus: 1}]",
    "- not a mapping",
])
def test_invalid(bad):
    with pytest.raises(DemoError):
        parse_demo(bad)


# ---------------------------------------------------------------- shell
def test_shell_state_persists_and_exit_codes():
    with Shell() as sh:
        sh.run("cd /tmp && export FOO=bar")
        assert sh.capture("pwd") == "/tmp"
        assert sh.capture("echo $FOO") == "bar"
        assert sh.run("(exit 3)").exit_code == 3
        r = sh.run("for i in 1 2 3; do echo line$i; done")
        assert plain(r.output).split() == ["line1", "line2", "line3"]


def test_shell_timeout_and_background():
    with Shell() as sh:
        r = sh.run("sleep 5", timeout=0.5)
        assert r.timed_out
        pid, log = sh.start_background("echo started; sleep 30")
        assert sh.wait_for(f"grep -q started {log}", timeout=5)
        assert not sh.wait_for("false", timeout=0.3, interval=0.1)


# ---------------------------------------------------------------- player
def test_play_hidden_visible_canned():
    d = demo("""
steps:
  - run: export SECRET=xyz
    hidden: true
  - say: watch this
    wait: false
  - run: echo "value=$SECRET"
  - run: kubectl get pods
    execute: false
    output: "web-1  Running"
""")
    out, p, fails = play(d)
    assert "export SECRET" not in out
    assert "# watch this" in out
    assert "value=xyz" in out
    assert "web-1  Running" in out
    assert fails == 0


def test_skip_back_goto():
    d = demo("steps:\n  - echo one\n  - echo two\n  - echo three\n  - echo four\n")
    # run 1, skip 2, back at 3 -> run 2, at 3 jump to step 4, run 4
    out, p, _ = play(d, ["enter", "s", "b", "enter", "g", "4", "enter", "enter"])
    assert out.count("\none\n") == 1
    assert "⏭ skipped" in out and out.count("\ntwo\n") == 1
    assert "\nthree\n" not in out
    assert "\nfour\n" in out


def test_highlight_and_expectations():
    d = demo("""
steps:
  - run: printf 'ok\\nERROR boom\\n'
    highlight: ERROR
    expect_output: nothing-like-this
  - run: (exit 2)
""")
    out, p, fails = play(d)
    assert "▶ ERROR boom" in out
    assert fails == 2  # a missed expect_output counts as a failure too
    assert any("output missing" in w for w in p.warnings)
    assert any("exit 2" in w for w in p.warnings)


def test_offline_uses_recorded_output():
    d = demo("steps:\n  - run: definitely-not-a-command\n    recorded_output: from the recording\n")
    out, _, fails = play(d, offline=True)
    assert "from the recording" in out and fails == 0


def test_typos_still_type_correct_command():
    import random
    d = demo("settings: {typo_rate: 0.3}\nsteps:\n  - echo abcdefghij\n")
    out, _, _ = play(d, rng=random.Random(1))
    assert "abcdefghij\n" in out


def test_notes_file(tmp_path):
    path = tmp_path / "n.json"
    d = demo("steps:\n  - run: echo a\n    notes: say hi\n  - echo b\n")
    play(d, notes_path=str(path))
    data = json.loads(path.read_text())
    assert data["state"] == "finished"


# ------------------------------------------------------- check / export
def test_rehearse_reports_failures():
    d = demo("""
steps:
  - echo fine
  - run: echo hello
    expect_output: goodbye
  - run: slow
    execute: false
    output: x
""")
    res = rehearse(d)
    assert [r.status for r in res] == ["ok", "fail", "skip"]


def test_export():
    d = demo("title: T\nsteps:\n  - {title: Part, say: Intro, run: ls}\n  - {run: secret, hidden: true}\n")
    md = to_markdown(d)
    assert "## Part" in md and "```bash\nls\n```" in md and "secret" not in md
    assert "secret" in to_script(d)


# ---------------------------------------------------------- record/cast
def test_recorder(tmp_path):
    path = tmp_path / "rec.yaml"
    rec = Recorder(str(path), console=Console(file=io.StringIO()))
    with Shell() as sh:
        for line in ["#say first", "echo hi", "#hide echo hidden", "false", "echo drop", "#undo", "#fake"]:
            rec.handle(line, sh, echo=lambda s: None)
    d = parse_demo(path.read_text())
    assert d.steps[0].say == "first" and d.steps[0].recorded_output == "hi\n"
    assert d.steps[1].hidden
    assert d.steps[2].expect_exit == 1
    assert len(d.steps) == 3


def test_cast_roundtrip(tmp_path):
    path = tmp_path / "s.cast"
    tee = CastTee(io.StringIO(), str(path), "t")
    tee.write("hello ")
    tee.marker("step")
    tee.write("world")
    tee.close()
    out = io.StringIO()
    replay(str(path), speed=100, stream=out, sleep=lambda s: None)
    assert out.getvalue() == "hello world"


def test_fallback_to_recording():
    d = demo("steps:\n  - run: exit-with-error-xyz\n    recorded_output: recorded ok\n")
    out, p, fails = play(d, fallback=True)
    assert "recorded run" in out and "recorded ok" in out and fails == 0


# --------------------------------------------------------------- render
def test_render_cast_headless(tmp_path):
    from showrun.render import render_cast

    out = tmp_path / "r.cast"
    d = demo("title: t\nsettings: {typing_speed: 0}\nsteps:\n  - echo rendered-ok\n  - run: date\n    execute: false\n    output: canned-day\n")
    r = render_cast(d, str(out), delay=0, width=80, height=20)
    assert r.failures == 0 and r.steps == 2
    lines = out.read_text().splitlines()
    assert json.loads(lines[0])["width"] == 80
    text = plain("".join(json.loads(l)[2] for l in lines[1:] if json.loads(l)[1] == "o"))
    assert "rendered-ok" in text and "canned-day" in text
    assert re.search(r"(?<!\r)\n", "".join(json.loads(l)[2] for l in lines[1:])) is None  # CRLF only


# ------------------------------------------------------------------ mcp
def test_mcp_tools(tmp_path):
    pytest.importorskip("mcp")
    from showrun import mcp_server as m

    assert m.validate_demo(yaml_text="steps: [echo hi]")["ok"]
    assert not m.validate_demo(yaml_text="steps: [{bogus: 1}]")["ok"]
    path = tmp_path / "d.yaml"
    assert m.write_demo(str(path), "steps:\n  - echo from-mcp\n")["ok"]
    assert not m.write_demo(str(path), "steps: [echo x]")["ok"]  # no silent overwrite
    res = m.check_demo(path=str(path))
    assert res["ok"] and res["results"][0]["status"] == "ok"
    assert "echo from-mcp" in m.export_demo(path=str(path), format="sh")
    cast = tmp_path / "d.cast"
    assert m.render_demo(str(cast), path=str(path), delay=0)["ok"]
    assert "from-mcp" in m.read_cast(str(cast))


# ---------------------------------------------------------------- flow primitives
def test_retry_until_output_matches():
    d = demo("""
steps:
  - run: n=$(( ${n:-0} + 1 )); echo "attempt $n"; [ $n -ge 3 ] && echo READY
    expect_output: READY
    retry: 30
    retry_every: 0.01
""")
    out, p, fails = play(d)
    assert fails == 0
    assert "attempt 3" in out and "attempt 1" not in out  # only the final attempt is shown
    r = rehearse(d)
    assert r[0].status == "ok" and "(attempt 3)" in r[0].label


def test_retry_gives_up():
    d = demo("steps:\n  - run: echo nope\n    expect_output: READY\n    retry: 0.2\n    retry_every: 0.05\n")
    r = rehearse(d)
    assert r[0].status == "fail" and "still failing" in r[0].detail


def test_capture_exports_for_later_steps():
    d = demo("""
steps:
  - run: printf 'Service ready\\nhttps://hello.example.test\\n'
    capture: URL
  - run: "printf 'id: abc-123 (live)\\\\n'"
    capture: {ID: 'id: (\\S+)'}
  - run: echo "url=$URL id=$ID"
    expect_output: url=https://hello.example.test id=abc-123
""")
    assert all(x.status == "ok" for x in rehearse(d))
    out, _, fails = play(d)
    assert fails == 0 and "url=https://hello.example.test id=abc-123" in out
    assert "↳ saved as $URL" in out and "↳ saved as $ID" in out


def test_capture_offline_uses_recorded_output():
    d = demo("""
steps:
  - run: some-live-command
    capture: URL
    recorded_output: https://recorded.example.test
  - run: echo "$URL" > /dev/null
    hidden: true
""")
    out, p, fails = play(d, offline=True)
    assert fails == 0 and "https://recorded.example.test" in out


def test_requires_blocks_everything(tmp_path):
    marker = tmp_path / "ran"
    d = demo(f"""
requires:
  - env: SHOWRUN_TEST_SURELY_UNSET
  - run: "false"
    message: the sandbox project isn't selected
setup: [touch {marker}-setup]
cleanup: [touch {marker}-cleanup]
steps: [touch {marker}-step]
""")
    r = rehearse(d)
    assert [x.status for x in r] == ["fail", "fail"]
    assert "$SHOWRUN_TEST_SURELY_UNSET must be set" in r[0].detail
    assert "sandbox project" in r[1].detail
    out, p, fails = play(d)
    assert fails == 1 and "nothing was run" in out
    assert not list(tmp_path.iterdir())  # not even cleanup ran


def test_offline_skips_requires_setup_cleanup_and_keep(tmp_path):
    d = demo(f"""
requires: ["false"]
setup: [touch {tmp_path}/setup]
cleanup: [touch {tmp_path}/cleanup]
steps:
  - run: touch {tmp_path}/step
    recorded_output: done
""")
    _, _, fails = play(d, offline=True)
    assert fails == 0 and not list(tmp_path.iterdir())
    d2 = demo(f"cleanup: [touch {tmp_path}/cleanup]\nsteps: [echo hi]\n")
    play(d2, keep=True)
    assert not (tmp_path / "cleanup").exists()
    play(d2)
    assert (tmp_path / "cleanup").exists()


def test_verify_runs_after_steps_live_only(tmp_path):
    d = demo(f"""
steps:
  - run: touch {tmp_path}/made
    recorded_output: ok
verify:
  - run: ls {tmp_path}
    expect_output: made
  - run: "true"
    expect_output: never-there
""")
    r = rehearse(d)
    assert [x.status for x in r] == ["ok", "ok", "fail"] and r[2].label.startswith("verify:")
    _, p, fails = play(d)
    assert fails == 1 and any("verify" in w for w in p.warnings)
    _, _, fails = play(d, offline=True)
    assert fails == 0


def test_cleanup_errors_are_ignored(tmp_path):
    d = demo(f"cleanup: ['exit-code-127-here', 'touch {tmp_path}/second']\nsteps: [echo hi]\n")
    rehearse(d)
    assert (tmp_path / "second").exists()


def test_redact_masks_live_and_recorded_output():
    d = demo("""
settings:
  redact:
    - 'tok-[a-z0-9]+'
steps:
  - run: echo "token is tok-abc123"
  - run: live-only
    execute: false
    output: "again tok-zzz9"
""")
    out, _, _ = play(d)
    assert "tok-abc123" not in out and "token is ****" in out
    assert "again ****" in out
    d2 = demo("settings: {redact: {'(user)=\\w+': '\\1=<you>'}}\nsteps: [echo user=anand]\n")
    out2, _, _ = play(d2)
    assert "user=<you>" in out2


def test_stop_on_failure_setting():
    d = demo("settings: {stop_on_failure: true}\nsteps: ['false', echo never]\n")
    r = rehearse(d)
    assert len(r) == 1 and r[0].status == "fail"


@pytest.mark.parametrize("bad", [
    "steps: [{run: ls, capture: '1bad'}]",
    "steps: [{run: ls, execute: false, output: x, retry: 5}]",
    "steps: [{say: hi, retry: 5}]",
    "requires: [{run: ls, env: X}]",
    "requires: [{env: [OK, '1bad']}]",
    "settings: {redact: ['(']}\nsteps: [ls]",
])
def test_invalid_primitives(bad):
    with pytest.raises(DemoError):
        parse_demo(bad)


def test_commands_that_reenable_echo_dont_leak_into_output():
    with Shell() as sh:
        sh.run("stty echo")
        r = sh.run("echo visible")
        assert r.output.strip() == "visible"
        assert "__SR_" not in r.output
        assert sh.run("(exit 3)").exit_code == 3


def test_requires_env_list(monkeypatch):
    monkeypatch.setenv("SR_A", "1")
    d = demo("requires: [{env: [SR_A, SR_SURELY_UNSET_B]}]\nsteps: [echo hi]\n")
    r = rehearse(d)
    assert r[0].status == "fail" and "$SR_A and $SR_SURELY_UNSET_B must be set" in r[0].detail
    monkeypatch.setenv("SR_SURELY_UNSET_B", "2")
    assert rehearse(demo("requires: [{env: [SR_A, SR_SURELY_UNSET_B]}]\nsteps: [echo hi]\n"))[0].status == "ok"

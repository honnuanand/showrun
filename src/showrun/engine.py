"""Running steps the same way everywhere: play, check, render and recorders.

Handles the parts of a step beyond "run this command": requirements, retrying until a step
passes, capturing output into shell variables and redacting output.
"""

from __future__ import annotations

import os
import re
import shlex
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

from .model import Demo, Settings, Step
from .shell import Result, Shell

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\r")


def strip_ansi(s: str) -> str:
    return _ANSI.sub("", s)


def redact(text: str, settings: Settings) -> str:
    for pat, rep in settings.redact_rules():
        text = re.sub(pat, rep, text)
    return text


def unmet_requirements(demo: Demo, sh: Shell) -> List[str]:
    """Check `requires`; returns a description of each one that doesn't hold."""
    unmet = []
    for req in demo.requires:
        if req.env:
            test = " && ".join(f'[ -n "${{{n}:-}}" ]' for n in req.env_names())
            ok = sh.run(test, timeout=10).exit_code == 0
        else:
            ok = sh.run(f"{{ {req.run}\n}} >/dev/null 2>&1", timeout=demo.settings.timeout or 60).exit_code == 0
        if not ok:
            unmet.append(req.describe())
    return unmet


@dataclass
class Outcome:
    result: Result
    problems: List[str] = field(default_factory=list)
    attempts: int = 1

    @property
    def ok(self) -> bool:
        return not self.problems


def judge(step: Step, res: Result, timeout: Optional[float]) -> List[str]:
    problems = []
    if res.timed_out:
        problems.append(f"timed out after {timeout}s")
    elif not step.exit_ok(res.exit_code):
        problems.append(f"exit {res.exit_code} (expected {step.expect_exit})")
    if step.expect_output and not re.search(step.expect_output, strip_ansi(res.output), re.M):
        problems.append(f"output missing /{step.expect_output}/")
    return problems


def run_step(
    sh: Shell,
    step: Step,
    default_timeout: Optional[float] = None,
    on_output: Optional[Callable[[str], None]] = None,
    on_retry: Optional[Callable[[int, float], None]] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Outcome:
    """Run *step* to completion: retries, then captures. Output streams to *on_output*
    (for retried steps only the final attempt's output, once it's known)."""
    timeout = step.timeout or default_timeout
    if not step.retry:
        res = sh.run(step.run, on_output=on_output, timeout=timeout)
        out = Outcome(res, judge(step, res, timeout))
    else:
        deadline = clock() + step.retry
        attempt = 0
        while True:
            attempt += 1
            res = sh.run(step.run, timeout=timeout)
            problems = judge(step, res, timeout)
            if not problems or res.interrupted or clock() + step.retry_every > deadline:
                break
            if on_retry:
                on_retry(attempt, max(0.0, deadline - clock()))
            sleep(step.retry_every)
        if problems and not res.interrupted:
            problems.append(f"still failing after {attempt} attempts over {step.retry:g}s")
        if on_output and res.output:
            on_output(res.output)
        out = Outcome(res, problems, attempt)
    if out.ok and step.capture:
        out.problems += capture(sh, step, out.result.output)
    return out


def capture_values(step: Step, output: str) -> dict:
    """The values *step*'s `capture` takes from *output* (names with no match are left out)."""
    text = strip_ansi(output).replace("\r\n", "\n")
    values = {}
    for name, pat in step.captures():
        if pat is None:
            lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
            if lines:
                values[name] = lines[-1]
            continue
        m = re.search(pat, text, re.M)
        if m:
            values[name] = m.group(1) if m.groups() else m.group(0)
    return values


def capture(sh: Shell, step: Step, output: str) -> List[str]:
    values = capture_values(step, output)
    for name, value in values.items():
        sh.run(f"export {name}={shlex.quote(value)}", timeout=10)
    return [f"capture {name}: nothing matched" for name, _ in step.captures() if name not in values]


def export_offline(step: Step, sh: Shell) -> None:
    """Offline runs don't execute steps; give later (hidden) steps the recorded values."""
    if step.capture and step.recorded_output:
        for name, value in capture_values(step, step.recorded_output).items():
            sh.run(f"export {name}={shlex.quote(value)}", timeout=10)


def keep_requested(keep: bool = False) -> bool:
    return keep or os.environ.get("SHOWRUN_KEEP", "").lower() in ("1", "yes", "true")

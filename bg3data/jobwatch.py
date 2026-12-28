"""Watch a background job until it really ends, one event per line on stdout (for the Monitor tool: each line is a notification).

  python -m bg3data.jobwatch gate | builds              the newest bg3_gate / background bg3_test_build run
  python -m bg3data.jobwatch run -- CMD ARG...          start CMD itself and stream all of its output (Toolkit publish, uploads)
  options before the job: --stall SECONDS (say so when nothing was written for that long), --poll SECONDS

Why one tool instead of a shell loop per job (all seen 2026-12-28): `pgrep -f NAME` also matches the watching shell itself; a finished
job the MCP server hasn't reaped stays a zombie that `kill -0` calls alive; a wrong pattern or a redirected log is silent, and
silence looks like "still running". So this always ends in one line starting with DONE, FAILED, DIED or NOT RUNNING, prints what
already happened when it starts late, and reports a quiet job as STALLED.
Exit code: 0 done, 1 the job failed, 2 it died without a result, 3 nothing to watch.
"""
import os
import queue
import re
import subprocess
import sys
import threading
import time

from . import sources

JOBS = {
    "gate": {"module": "bg3data.gate", "arg": "run", "log": os.path.join(sources.CACHE, "gate", "gate.log"),
             "good": r"GREEN: ", "bad": r"RED: ", "stall": 420},
    "builds": {"module": "bg3data.runbuilds", "arg": None, "log": os.path.join(sources.CACHE, "test_builds.log"),
               "good": r"all done ", "bad": None, "stall": 420},
}
# worth a notification: a step's result, a build starting or ending, anything that isn't plainly fine
EVENT = re.compile(r"^(started |static:|regen:|lint:|ingame:|plan:|build \S+ from |=== |GREEN: |RED: |all done |session loaded)"
                   r"|FAIL|WARN|ERROR|Error|Traceback|HUNG|UNTESTED|STUCK|crash|not deployed|refus|timed out", re.M)
PROBLEM = re.compile(r"\bFAIL|\bERROR|HUNG|Traceback")


def running(module, arg=None, proc="/proc"):
    """Pids of live `python -m <module> [arg]` processes. Compares the real argument list, so a shell whose command line merely
    mentions the module doesn't count, and neither does a zombie (finished, not yet reaped by its parent)."""
    out = []
    for p in os.listdir(proc):
        if not p.isdigit():
            continue
        try:
            argv = open(f"{proc}/{p}/cmdline", "rb").read().decode("utf-8", "replace").split("\0")
            state = open(f"{proc}/{p}/stat").read().rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            continue                        # gone while we looked
        if state in "ZX" or "python" not in os.path.basename(argv[0]):
            continue
        if argv[1:3] == ["-m", module] and (arg is None or argv[3:4] == [arg]):
            out.append(int(p))
    return out


def _last_run(log):
    """(offset of the newest "started ..." line, or None; file size)."""
    try:
        data = open(log, "rb").read()
    except OSError:
        return None, 0
    hits = [m.start() for m in re.finditer(rb"^started \d{4}-", data, re.M)]
    return (hits[-1] if hits else None), len(data)


def _err_tail(log, since):
    p = log + ".err"
    if os.path.exists(p) and os.path.getmtime(p) >= since:
        return " | ".join(l.strip() for l in open(p, encoding="utf-8", errors="replace").read().splitlines()[-4:] if l.strip())
    return ""


def watch_log(job, say, stall=None, poll=1.0, alive=None, new_run_wait=60):
    """Follow the job's newest run in its log. Returns the exit code."""
    j = JOBS[job] if isinstance(job, str) else job
    alive = alive or (lambda: bool(running(j["module"], j["arg"])))
    stall = stall or j["stall"]
    end = lambda line: "good" if re.match(j["good"], line) else "bad" if j["bad"] and re.match(j["bad"], line) else None
    began, t0 = time.time() - 5, time.time()
    live = alive()
    # just launched: its "started" line may not be there yet, and the log still ends with the previous run's result
    while True:
        start, _ = _last_run(j["log"])
        old = start is not None and any(end(l) for l in open(j["log"], "rb").read()[start:].decode("utf-8", "replace").splitlines())
        if start is not None and not old or not live or time.time() - t0 > new_run_wait:
            break
        time.sleep(min(poll, 1))
        live = alive()
    if start is None:
        say(f"NOT RUNNING: {j['log']} has no run")
        return 3
    pos, buf, result, trouble, quiet, last = start, b"", None, 0, 0, time.time()
    while True:
        up = alive()                        # asked BEFORE reading, so lines written just before the exit are still read
        with open(j["log"], "rb") as fh:
            fh.seek(pos)
            new = fh.read()
        pos += len(new)
        buf += new
        if not up and buf and not buf.endswith(b"\n"):
            buf += b"\n"
        *lines, buf = buf.split(b"\n")
        for raw in lines:
            line = raw.decode("utf-8", "replace").rstrip()
            trouble += bool(PROBLEM.search(line))
            if EVENT.search(line):
                say(line.strip()[:300])
            result = (end(line), line.strip()) if end(line) else result
        if new:
            last, quiet = time.time(), 0
        # a gate restores the mod list after its result line: wait for the exit, but not for ever
        if result and (not up or time.time() - last > 60):
            bad = result[0] == "bad" or (j["bad"] is None and trouble)
            say(f"{'FAILED' if bad else 'DONE'}: {result[1][:300]}" + (f" ({trouble} problem line(s))" if trouble else ""))
            return 1 if bad else 0
        if not up:
            say(f"DIED without a result{'; ' + e if (e := _err_tail(j['log'], began)) else ''} - last lines are in {j['log']}")
            return 2
        if time.time() - last > stall * (quiet + 1):
            quiet += 1
            say(f"STALLED? nothing written for {int(time.time() - last)}s, the process is still alive")
        time.sleep(poll)


def watch_cmd(cmd, say, stall=120):
    """Run cmd, pass on every output line (stderr too), say when it goes quiet, end with its result."""
    t0 = time.time()
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         env={**os.environ, "PYTHONUNBUFFERED": "1"})
    q = queue.Queue()

    def pump():
        for raw in p.stdout:
            q.put(raw.decode("utf-8", "replace").rstrip())
    threading.Thread(target=pump, daemon=True).start()
    last, quiet, err = time.time(), 0, False
    while True:
        try:
            line = q.get(timeout=0.5)
            last, quiet = time.time(), 0
            err = err or bool(re.match(r'\s*"error":|Traceback|error:', line))
            if line.strip():
                say(line[:500])
            continue
        except queue.Empty:
            pass
        if p.poll() is not None:            # and the queue is empty: a grandchild holding the pipe can't keep us here
            bad = p.returncode != 0 or err
            say(f"{'FAILED' if bad else 'DONE'}: exit {p.returncode} after {time.time() - t0:.0f}s")
            return 1 if bad else 0
        if time.time() - last > stall * (quiet + 1):
            quiet += 1
            say(f"STALLED? no output for {int(time.time() - last)}s, still running")


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="python -m bg3data.jobwatch")
    ap.add_argument("--stall", type=float)
    ap.add_argument("--poll", type=float, default=1.0)
    ap.add_argument("job", choices=[*JOBS, "run"])
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    say = lambda s: print(s, flush=True)
    if a.job == "run":
        cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
        if not cmd:
            ap.error("run needs a command: run -- CMD ARG...")
        return watch_cmd(cmd, say, a.stall or 120)
    return watch_log(a.job, say, a.stall, a.poll)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

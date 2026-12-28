"""bg3data.jobwatch against every way a watcher missed its event on 2026-12-28 (~20 s, no game needed)."""
import os
import subprocess
import sys
import tempfile
import threading
import time

from bg3data import jobwatch as watch

D = tempfile.mkdtemp()
FAKE = os.path.join(D, "fakejob.py")
open(FAKE, "w").write("""import sys, time
log, plan = sys.argv[2], sys.argv[3]
time.sleep(float(sys.argv[4]) if len(sys.argv) > 4 else 0)
for step in plan.split('|'):
    if step.startswith('sleep '): time.sleep(float(step[6:])); continue
    if step == 'crash': raise SystemExit(7)
    with open(log, 'a') as f: f.write(step + '\\n')
""")
OLD = "started 2026-12-28 10:00:00: gate x\nstatic: ok\nRED: old run\n"
S = "started 2026-12-28 11:00:00: gate x|static: ok|"


def job(name, plan, old="", delay=0, stall=60, reap=False, wait_first=0):
    log = os.path.join(D, name + ".log")
    open(log, "w").write(old)
    # reap=False: the child stays a ZOMBIE after it exits, as under the MCP server
    p = subprocess.Popen([sys.executable, "-m", "fakejob", "run", log, plan, str(delay)], cwd=D)
    out = []
    j = {"module": "fakejob", "arg": "run", "log": log, "good": "GREEN: ", "bad": "RED: ", "stall": stall}
    time.sleep(wait_first)
    res = []
    t = threading.Thread(target=lambda: res.append(watch.watch_log(j, out.append, poll=0.2)), daemon=True)
    t0 = time.time()
    t.start()
    t.join(25)
    assert res, f"{name}: the watcher never ended: {out}"
    took = time.time() - t0
    zombie = open(f"/proc/{p.pid}/stat").read().rsplit(")", 1)[1].split()[0] == "Z"
    p.wait()
    return res[0], out, took, zombie


if __name__ == "__main__":
    code, out, took, zombie = job("zombie", S + "sleep 1|GREEN: ok|restored")
    assert zombie and code == 0 and out[-1].startswith("DONE: GREEN") and took < 6, (code, out, took, zombie)
    code, out, *_ = job("red", S + "lint: 1 problem(s)|      UNTESTED A: B|RED: lint findings")
    assert code == 1 and any("UNTESTED" in o for o in out) and out[-1].startswith("FAILED: RED"), out
    code, out, *_ = job("died", S + "sleep 1|crash")
    assert code == 2 and out[-1].startswith("DIED"), out
    code, out, *_ = job("late", S + "GREEN: ok", wait_first=2)
    assert code == 0 and out[0].startswith("started") and out[-1].startswith("DONE"), out
    code, out, *_ = job("previous-run", S + "GREEN: new", old=OLD, delay=2)
    assert code == 0 and not any("old run" in o for o in out), out
    code, out, *_ = job("stall", S + "sleep 3|GREEN: ok", stall=1)
    assert code == 0 and any(o.startswith("STALLED?") for o in out), out
    # a shell that only mentions the job is not the job
    sh = subprocess.Popen(["bash", "-c", "sleep 8; : python3 -m bg3data.fakegate run"])
    assert watch.running("bg3data.fakegate", "run") == []
    sh.kill()
    out = []
    assert watch.watch_cmd([sys.executable, "-c", "import time,sys; print('a'); time.sleep(2); print('b', file=sys.stderr)"], out.append, 1) == 0
    assert out[0] == "a" and "b" in out and any("STALLED?" in o for o in out) and out[-1].startswith("DONE"), out
    assert watch.watch_cmd([sys.executable, "-c", "print('{'); print(' \"error\": \"signed out\"')"], out.append) == 1
    assert watch.watch_cmd([sys.executable, "-c", "raise SystemExit(3)"], out.append) == 1
    t0 = time.time()
    assert watch.watch_cmd(["bash", "-c", "sleep 30 & echo hi"], out.append) == 0 and time.time() - t0 < 5, "a grandchild kept it waiting"
    print("jobwatch: PASS")

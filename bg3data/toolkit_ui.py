"""Drive the Larian Toolkit (Glasses.exe) for packaging and mod.io publishing (2026-10-07).

  python -m bg3data.toolkit_ui state
  python -m bg3data.toolkit_ui projects
  python -m bg3data.toolkit_ui open LAYER                 launch the Toolkit if needed and open the layer's project
  python -m bg3data.toolkit_ui publish-local LAYER        Project Settings -> Publish Local: the Toolkit packs the pak into Mods/
  python -m bg3data.toolkit_ui publish LAYER [--apply]    Project Settings -> Publish (mod.io); dry run without --apply

How (found 2026-10-07 on Toolkit 4.1.1.6931813): the project picker (RadioButton rows, AutomationId m_OpenButton) and the
menus (Project > Project Settings...) are WPF and driven through UI Automation. The Project Settings window renders its own
controls (no UIA children), so its buttons are clicked at offsets from the window's bottom edge (its UIA rectangle) and the
outcome is checked from outside: Publish Local writes <Mods>/<Folder>.pak (its mtime), Publish opens the browser on the mod's
mod.io File Manager page (a new window with "mod.io" in its title). A screenshot of the Settings window is saved each step.
The version comes from the mod's meta.lsx (bg3data.release prepare stamps it) - nothing is typed into the Toolkit. Packing
REWRITES meta.lsx (verified 2026-10-07): dependency MD5s / versions / names refreshed, and with Auto-increment ticked the mod's
own build number +1 per Publish Local / Publish. Both commands report that diff (meta_changed) - commit it after a real
publish, revert it after a test.
Publishing is outward-facing: it needs apply=True and a GREEN gate on the mod's HEAD.
"""
import json
import os
import subprocess
import sys
import time

from . import platform, sources

PS = os.path.join(os.path.dirname(__file__), "ps", "toolkitui.ps1")
STEAM_APP = "2934770"            # Baldur's Gate 3 Toolkit
SETTINGS = "Project Settings"
# Project Settings buttons as (x from the left edge, y from the bottom edge) of the window, measured on an 820x815 window
BUTTONS = {"publish_local": (64, 28), "publish": (164, 28), "cancel": ("r", 164, 28), "save": ("r", 60, 28)}


def _ps(cmd, timeout=120, **kw):
    args = ["powershell.exe" if platform.IS_WSL else "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", platform.to_win(PS), "-Cmd", cmd]
    for k, v in kw.items():
        args += [f"-{k[0].upper()}{k[1:]}", str(v)]
    try:
        r = platform.run_win(args, timeout=timeout, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        # a Toolkit that is busy (hashing the mod, 2026-10-19: 11.8 GB, UI Automation calls hang) never answers: fail, don't hang
        return {"error": f"the UI helper '{cmd}' got no answer in {timeout}s - the Toolkit UI is busy or frozen"}
    out = (r.stdout or "").strip().splitlines()
    try:
        return json.loads(out[-1]) if out else {"error": (r.stderr or "no output").strip()[:300]}
    except json.JSONDecodeError:
        return {"error": ("\n".join(out) or r.stderr or "")[-300:]}


def _shot_path(tag):
    d = os.path.join(sources.CACHE, "toolkit")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"{time.strftime('%Y%m%d-%H%M%S')}-{tag}.png")


def screenshot(tag="screen", window=None):
    p = _shot_path(tag)
    r = _ps("shot", timeout=40, out=platform.to_win(p), title=window or "")
    return p if r.get("ok") else None


def state():
    return _ps("state", timeout=30)


def _glasses_stats():
    """CPU seconds / memory of the Toolkit process from the OS (no UI Automation, so it works while the UI is frozen)."""
    cmd = "$p=Get-Process Glasses -ErrorAction SilentlyContinue|Select-Object -First 1; if($p){'{0:N0}s CPU, {1:N0} MB, responding={2}' -f $p.CPU,($p.WorkingSet64/1MB),$p.Responding}else{'not running'}"
    try:
        r = platform.run_win(["powershell.exe" if platform.IS_WSL else "powershell", "-NoProfile", "-Command", cmd], timeout=20)
        return (r.stdout or "").strip() or "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def _wait(pred, timeout, step=3.0):
    t = time.time()
    while time.time() - t < timeout:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return None


def launch(timeout=240):
    """Start the Toolkit through Steam if it isn't running; wait for the project picker or an open project."""
    st = state()
    if st.get("running"):
        return st
    platform.run_win(["cmd.exe" if platform.IS_WSL else "cmd", "/c", "start", "", f"steam://rungameid/{STEAM_APP}"], timeout=30)
    st = _wait(lambda: (lambda s: s if s.get("running") and (s.get("picker") or " - " in (s.get("title") or "")) else None)(state()),
               timeout)
    return st or {"error": f"the Toolkit didn't come up in {timeout}s"}


def project_name(layer):
    from . import deploy
    _, _, info, _ = deploy.mod_info(layer)
    return info["Name"], info["Folder"]


def open_project(layer, timeout=420):
    """The layer's project open in the Toolkit (its meta.lsx Name is the picker row and the window title)."""
    name, _ = project_name(layer)
    st = launch()
    if st.get("error"):
        return st
    if f" - {name} - " in (st.get("title") or ""):
        dismiss_level_browser()
        return {"ok": True, "project": name, "already": True}
    if not st.get("picker"):
        return {"error": f"another project is open ({st.get('title')}) - close the Toolkit first"}
    r = _ps("open", project=name)
    if r.get("error"):
        return r
    st = _wait(lambda: (lambda s: s if f" - {name} - " in (s.get("title") or "") else None)(state()), timeout, 5)
    if not st:
        return {"error": f"{name} didn't finish opening in {timeout}s"}
    time.sleep(3)                       # the level browser pops up just after the title changes
    dismiss_level_browser()
    return {"ok": True, "project": name}


def dismiss_level_browser(timeout=15):
    """Cancel the "Select your level" browser the Toolkit shows after a project opens: it sits over the editor and
    Project Settings' Publish never reaches mod.io while it is up (2026-10-14 by hand, automated 2026-10-19)."""
    st = state()
    rect = st.get("levels")
    if not rect:
        return {"ok": True, "levels": False}
    x, y = _button(rect, "cancel")      # same bottom-right layout as Project Settings: Cancel, then Select
    _ps("click", x=x, y=y)
    gone = _wait(lambda: not state().get("levels"), timeout, 1.5)
    return {"ok": True, "levels": "dismissed"} if gone else {"error": "the level browser didn't close after Cancel"}


def open_settings(timeout=30):
    dismiss_level_browser()
    st = state()
    if st.get("settings"):
        return st["settings"]
    r = _ps("menu", menu="Project", item="Project Settings...")
    if r.get("error"):
        return r
    rect = _wait(lambda: state().get("settings"), timeout, 1.5)
    return rect or {"error": "the Project Settings window didn't open"}


def _button(rect, which):
    b = BUTTONS[which]
    if b[0] == "r":
        return rect["x"] + rect["w"] - b[1], rect["y"] + rect["h"] - b[2]
    return rect["x"] + b[0], rect["y"] + rect["h"] - b[1]


def _step(msg):
    """Progress on stderr (stdout is the JSON result): `python -m bg3data.jobwatch run -- ... publish` passes it on as it happens."""
    print(f"{time.strftime('%H:%M:%S')} {msg}", file=sys.stderr, flush=True)


def publish_local(layer, timeout=180):
    """Project Settings -> Publish Local; returns the pak the Toolkit wrote (checked by its mtime), with a screenshot."""
    from . import deploy
    name, folder = project_name(layer)
    r = open_project(layer)
    if r.get("error"):
        return r
    rect = open_settings()
    if "error" in rect:
        return rect
    cfg = sources.load_config()
    _, mods_dir, _ = deploy._paths(cfg)
    _step("packing (Publish Local)")
    pak = os.path.join(mods_dir, folder + ".pak")
    before = os.path.getmtime(pak) if os.path.exists(pak) else 0
    x, y = _button(rect, "publish_local")
    c = _ps("click", x=x, y=y, title=SETTINGS)
    if c.get("error"):                  # fail now, not after `timeout`: nothing was clicked
        return {"error": f"Publish Local not clicked: {c['error']}", "screenshot": screenshot("publish-local", SETTINGS)}
    ok = _wait(lambda: os.path.exists(pak) and os.path.getmtime(pak) > before, timeout, 2)
    # the Toolkit opens Explorer on the Mods folder a few seconds AFTER writing the pak; it lands over Project Settings'
    # buttons and takes the focus, so wait for it and close it
    if ok:
        _wait(lambda: _ps("closeexplorer", timeout=20, location="Mods").get("closed"), 20, 1.5)
    shot = screenshot("publish-local", SETTINGS)
    if not ok:
        return {"error": f"no new {folder}.pak in {mods_dir} after {timeout}s", "screenshot": shot}
    return {"ok": True, "pak": pak, "bytes": os.path.getsize(pak), "screenshot": shot, "meta_changed": _meta_diff(layer)}


def _meta_diff(layer):
    from . import deploy, gate
    _, m, _, _ = deploy.mod_info(layer)
    return gate._git(m["path"], "diff", "--stat", "--", "Mods", "Projects", check=False).strip() or None


def _gate_green(layer):
    from . import gate, deploy
    _, m, _, _ = deploy.mod_info(layer)
    head = gate._git(m["path"], "rev-parse", "HEAD").strip()
    r = gate.load_state(layer).get("runs", {}).get(head)
    return head, bool(r and r.get("ok")), (r or {}).get("desc", "not gated")


def signed_out(shot):
    """True when Project Settings shows "Authenticate" (no mod.io sign-in) instead of "Logout" in its top right button: Publish then
    stays greyed out after Publish Local and the click does nothing (2026-12-28). The window has no readable control names, so this
    looks at the picture: "Authenticate" is wide enough to put light text at the button's left end, "Logout" is not."""
    from PIL import Image
    im = Image.open(shot).convert("L")
    x0, y0 = im.width - 98, 50          # the button is anchored to the right edge
    if im.size[0] < 800 or not all(60 < im.getpixel((x, y)) < 130 for x in range(x0 - 8, im.width - 20, 6) for y in (45, 72)):
        return False                    # not the button: a progress bar ("Building Mod Hash") or another window is over it
    return sum(im.getpixel((x, y)) > 170 for x in range(x0, x0 + 13) for y in range(y0, y0 + 18)) >= 5


def publish(layer, apply=False, timeout=300):
    """Project Settings -> Publish (mod.io). Dry run unless apply=True: opens the project and the settings, saves a screenshot
    of what would be published, and stops. With apply: needs a GREEN gate on HEAD, clicks Publish, and waits for the browser to
    open on mod.io (the Toolkit's own sign that the upload finished)."""
    name, _ = project_name(layer)
    head, green, desc = _gate_green(layer)
    if apply and not green:
        return {"error": f"the gate isn't GREEN on {layer} HEAD {head[:10]} ({desc}) - not publishing"}
    # meta.lsx ModuleInfo PublishHandle is the mod.io mod the Toolkit uploads to; 0 makes it create a NEW mod (2026-10-19:
    # a revert of the Toolkit's meta.lsx rewrite reset it and v1.0.2 went to a duplicate page). It must match layers.json.
    from . import deploy
    _, m, info, _ = deploy.mod_info(layer)
    want = str((m.get("modio") or {}).get("mod") or "")
    have = info.get("PublishHandle", "0")
    if apply and want and have != want:
        return {"error": f"meta.lsx PublishHandle is {have}, but layers.json says the mod.io mod is {want} - the Toolkit would "
                         f"upload to {'a NEW mod' if have in ('', '0') else 'mod ' + have}; set PublishHandle to {want} and commit it"}
    _step("opening the project in the Toolkit (up to ~3 min)")
    r = open_project(layer)
    _step("project open; opening Project Settings")
    if r.get("error"):
        return r
    rect = open_settings()
    if "error" in rect:
        return rect
    shot = screenshot("publish-settings", SETTINGS)
    if not apply:
        return {"dry_run": True, "project": name, "gate": f"{'GREEN' if green else 'not green'} at {head[:10]} ({desc})",
                "screenshot": shot, "note": "check name, description, version and thumbnail in the screenshot; apply=True publishes"}
    if shot and signed_out(shot):
        return {"error": "the Toolkit is signed out of mod.io: the user has to click Authenticate in Project Settings and sign in, "
                         "then run this again (nothing was packed or uploaded)", "screenshot": shot}
    # Publish stays disabled until the project was packed in this session (seen 2026-10-07): Publish Local first
    pl = publish_local(layer)
    if pl.get("error"):
        return {"error": "Publish Local (needed before Publish) failed: " + pl["error"], "screenshot": pl.get("screenshot")}
    rect = open_settings()
    if "error" in rect:
        return rect
    before = {w["name"] for w in _ps("windows", timeout=25).get("windows", [])}
    x, y = _button(rect, "publish")
    c = _ps("click", x=x, y=y, title=SETTINGS)
    if c.get("error"):                  # fail now, not after `timeout`: nothing was clicked
        return {"error": f"Publish not clicked: {c['error']}", "screenshot": screenshot("publish-after"), "meta_changed": _meta_diff(layer)}
    _step("packed; Publish clicked, uploading to mod.io")
    seen = _wait(lambda: [w["name"] for w in _ps("windows", timeout=25).get("windows", [])
                          if w["name"] not in before and "mod.io" in w["name"].lower()], timeout, 5)
    stats = _glasses_stats()
    after = screenshot("publish-after")
    if not seen:
        return {"error": f"no mod.io browser window within {timeout}s (Toolkit: {stats}) - check the Toolkit's Message Log; "
                         "a frozen UI with high CPU/memory means it is still hashing the mod, otherwise Publish was never accepted",
                "screenshot": after, "meta_changed": _meta_diff(layer)}
    return {"ok": True, "project": name, "browser": seen[0], "screenshot": after, "meta_changed": _meta_diff(layer),
            "next": "on mod.io: wait for the scan, fill the profile if new, then Go live"}


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="python -m bg3data.toolkit_ui")
    ap.add_argument("cmd", choices=["state", "projects", "open", "publish-local", "publish", "screenshot"])
    ap.add_argument("layer", nargs="?")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "state":
        r = state()
    elif a.cmd == "projects":
        r = _ps("projects")
    elif a.cmd == "screenshot":
        r = {"screenshot": screenshot("screen")}
    elif a.cmd == "open":
        r = open_project(a.layer)
    elif a.cmd == "publish-local":
        r = publish_local(a.layer)
    else:
        r = publish(a.layer, apply=a.apply)
    print(json.dumps(r, indent=1))


if __name__ == "__main__":
    main(sys.argv[1:])

"""Generic in-game testing for any mod layer: harness install, level-up by XP, progression checks,
data-driven test cases (TOML) staged as real encounters, and human-readable test scripts.

Fidelity is explicit. A scripted cast (Osi.UseSpell) never pays costs and skips turn flow, so only a
player cast from the hotbar can verify slots/resources; every verdict says which kind of run it was.
Test suites live in each mod repo (default `<mod path>/tests/bg3/*.toml`, or `tests` in layers.json).
"""
import fnmatch
import glob
import hashlib
import json
import math
import os
import re
import subprocess
import time
import tomllib

from . import parse, se, sources, timing

HERE = os.path.dirname(__file__)
HARNESS = os.path.join(HERE, "lua", "harness.lua")
STATE_FILE = os.path.join(sources.CACHE, "test_state.json")

TEMPLATES = {  # verified base-game creatures; any template GUID also works
    "wolf": ("9beee5c9-279e-49d8-a4a8-18f9ee0b1519", "Wolf"),
    "boar": ("be71d66c-5328-490f-b962-4fdb7ca2647f", "Boar"),
    "bear": ("ca66e982-91f6-4b60-8ebc-d4c4f2568f0c", "Bear"),
    "skeleton": ("6c06cda2-6e13-4663-a6f6-c4bb7564c10f", "Skeleton"),
    "zombie": ("c2a2c269-ede8-4887-99f1-e0c044cc0c75", "Zombie"),
}
# origin companions a case can borrow as a real party member (spawn entry `companion = "shadowheart"`): an NPC spawn dies at
# 0 HP, a party member goes Downed - features reacting to an ally dropping need one (2026-10-06)
COMPANIONS = {
    "shadowheart": "3ed74f06-3c60-42dc-83f6-f034cb47c679",
    "astarion": "c7c13742-bacd-460a-8f65-f864fe41f255",
    "gale": "ad9af97d-75da-406a-ae13-7071c563f604",
    "laezel": "58a69333-40bf-8358-1d17-fff240d7fb12",
    "wyll": "c774d764-4a17-48dc-b470-32ace9ce447d",
    "karlach": "2c76687d-93a2-477b-8b18-8a14b549304c",
}
FACTIONS = {
    "hostile": "64321d50-d516-b1b2-cfac-2eb773de1ff6",
    "friendly": "80182081-6bb1-95f1-c40f-4c3cea368269",
    "neutral": "a66b2d45-1b6c-082d-8a01-c6d975ead314",
}
MODES = ("ai", "auto", "player", "script", "ui")
SCRIPT_SPELL_SOURCES = {"Osiris"}  # spells added by script (Osi.AddSpell): not class-sourced
GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


# ------------------------------------------------------------------ config
def game_cfg():
    """Launch/lifecycle settings: layers.json "game" overrides, otherwise discovered for this machine."""
    from . import platform
    cfg = sources.load_config()
    g = dict(cfg.get("game") or {})
    install = os.path.dirname(cfg["base"]["game_data"])
    store = cfg["base"].get("_store") or ("steam" if "steamapps" in install.lower() else "direct")
    g.setdefault("launcher", "auto")
    if g["launcher"] == "auto":
        g["launcher"] = "steam" if store == "steam" and platform.steam_dir() else "direct"
    sd = platform.steam_dir()
    g["steam_exe"] = platform.to_native(g["steam_exe"]) if g.get("steam_exe") else (os.path.join(sd, "steam.exe") if sd else None)
    g["game_exe"] = platform.to_native(g["game_exe"]) if g.get("game_exe") else platform.game_exe(install)
    g.setdefault("app_id", platform.STEAM_APP_ID)
    g.setdefault("launch_args", ["--skip-launcher", "-continueGame"])
    g.setdefault("test_layer", "apotheosis")   # the layer whose Vortex dev profile a plain restart (no deploy) puts the game on
    g.setdefault("require_dev_profile", True)  # no launch unless Vortex is on the dev profile (vortex.dev_profile), fitted
    g.setdefault("test_leader", "Tavizard")   # the harness's characters are led by this name (the user's own campaigns aren't)
    ld = platform.larian_dir(cfg)
    g["savegames"] = platform.to_native(g["savegames"]) if g.get("savegames") else \
        os.path.join(ld or "", "PlayerProfiles", g.get("profile", "Public"), "Savegames", "Story")
    g.setdefault("processes", ["bg3.exe", "bg3_dx11.exe"])
    g["larian_dir"] = ld
    return cfg, g


def clear_mod_crash_check(g, log):
    """The game keeps <larian dir>/ModCrashSanityCheck while it loads mods and deletes it once loaded. Found at the
    next launch (the game was killed or quit mid-load), it starts in no-mods safe mode - remove it before launching."""
    d = os.path.join(g.get("larian_dir") or "", "ModCrashSanityCheck")
    if g.get("larian_dir") and os.path.isdir(d):
        import shutil
        shutil.rmtree(d, ignore_errors=True)
        log.append("cleared ModCrashSanityCheck (would have started in no-mods safe mode)")


def mod_entry(layer):
    cfg = sources.load_config()
    for m in cfg["mods"]:
        if m["name"] == layer:
            return m
    raise ValueError(f"unknown mod layer {layer!r} (see bg3_layers)")


# ------------------------------------------------------------------ harness
def _harness_source():
    src = open(HARNESS, encoding="utf-8").read()
    version = hashlib.sha1(src.encode()).hexdigest()[:12]
    return src.replace("__VERSION__", version), version


_HARNESS_SEEN = {"key": None, "at": 0.0}


def ensure_harness():
    """Install (or upgrade) the harness in the running game. The check costs a console round trip, so a
    confirmed (game process, version) is trusted for 60 s; a failing call (e.g. after a Lua reset) re-checks."""
    src, version = _harness_source()
    proc = se.game_process()
    key = (proc[0] if proc else None, version)
    if _HARNESS_SEEN["key"] == key and time.time() - _HARNESS_SEEN["at"] < 60:
        return version
    r = se.eval_lua(f"return BG3T and BG3T.version or ''", "server", timeout=15)
    if r["ok"] and r["result"] == version:
        _HARNESS_SEEN.update(key=key, at=time.time())
        return version
    cfg = sources.load_config()
    folder = os.path.join(cfg["base"]["game_data"], "Public", "BG3DataTest")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "harness.lua"), "w", encoding="utf-8", newline="\n") as f:
        f.write(src)
    r = se.eval_lua('local s=Ext.IO.LoadFile("Public/BG3DataTest/harness.lua","data"); '
                    'if not s then return "harness file not readable" end; local f,e=load(s); '
                    'if not f then return "compile: "..tostring(e) end; local r=f(); '
                    'return {r=r, errors=BG3T and BG3T.listen_errors}', "server", timeout=20)
    if not r["ok"] or not isinstance(r["result"], dict):
        raise RuntimeError(f"harness install failed: {r['result']}")
    _HARNESS_SEEN.update(key=key, at=time.time())
    errs = r["result"].get("errors") or []
    if errs:
        raise RuntimeError("harness installed but some Osiris listeners failed: " + "; ".join(map(str, errs)))
    return version


def lua(code, timeout=20):
    """Eval with the harness guaranteed present; raise on Lua errors."""
    ensure_harness()
    r = se.eval_lua(code, "server", timeout=timeout)
    if not r["ok"] and "BG3T" in str(r["result"]):  # harness gone (Lua reset): reinstall once and retry
        _HARNESS_SEEN["key"] = None
        ensure_harness()
        r = se.eval_lua(code, "server", timeout=timeout)
    if not r["ok"]:
        raise RuntimeError(f"in-game error: {r['result']}")
    return r["result"]


def host_state():
    # Ext.StaticData lookups occasionally come back empty for a tick: retry until class names resolve
    for _ in range(3):
        st = lua("return BG3T.snapshot(BG3T.host(), true)", timeout=30)
        cl = st.get("classes") or []
        if cl and all(c.get("class") for c in cl) and st.get("spells"):
            return st
        timing.wait(1.0)
    raise RuntimeError(f"host class data didn't resolve: {st.get('classes')}")


# ------------------------------------------------------------------ XP / levels
def xp_table(store, active):
    """{level: XP needed to go from level to level+1}, later layers overriding earlier ones."""
    cfg = store.cfg
    files = [p for _, p in sources.base_files(cfg, "stats") if os.path.basename(p).lower() == "xpdata.txt"]
    for m in cfg["mods"]:
        if m["name"] in active:
            files += [p for p in sources.mod_files(cfg, m, "stats") if os.path.basename(p).lower() == "xpdata.txt"]
    table, max_level = {}, None
    for f in files:
        for k, v in re.findall(r'key\s+"(\w+)"\s*,\s*"(\d+)"', parse.read_text(f)):
            if k.startswith("Level") and k[5:].isdigit():
                table[int(k[5:])] = int(v)
            elif k == "MaxXPLevel":
                max_level = int(v)
    return table, max_level


def grant_levels(store, active, levels=1, st=None):
    st = st or host_state()
    table, max_level = xp_table(store, active)
    level, xp = st["level"], st.get("xp") or 0
    target = level + levels
    if max_level and target > max_level:
        raise ValueError(f"XPData caps at level {max_level} for layers {active}")
    need = sum(table.get(l, 0) for l in range(1, target))
    amount = need - xp
    if amount <= 0:
        return {"level": level, "xp": xp, "granted": 0, "target": target, "note": "already has enough XP - level up in the UI"}
    lua(f"Osi.AddExplorationExperience(BG3T.host(), {amount}); return true")
    after = None
    for _ in range(12):  # poll instead of a fixed 1.5 s (2026-10-06: build overhead)
        time.sleep(timing.get("build.xp_poll_s"))
        after = lua("local e=Ext.Entity.Get(BG3T.host()); return e.Experience.TotalExperience")
        if isinstance(after, (int, float)) and after >= need:
            break
    return {"level": level, "xp": xp, "granted": amount, "xp_after": after, "target": target, "needed_total": need}


def _boost_resources(boosts):
    """'ActionResource(SpellSlot,1,1);...' -> [(name, level, amount)]"""
    return [(n, int(l), float(a)) for n, a, l in re.findall(r"ActionResource\(\s*(\w+)\s*,\s*([\d.]+)\s*,\s*(\d+)\s*\)", boosts or "")]


def _list_spells(store, active, uuid):
    """The list's spells as the game loads them, merged lists (MergedInto) included."""
    return store.runtime_list_spells(uuid, active)


_COND_BOOST = re.compile(r"(?:IF\((.*?)\):)?ActionResource\(\s*(\w+)\s*,\s*([\d.]+)\s*,\s*(\d+)\s*\)")
_ABILITY_GT = re.compile(r"^\s*AbilityGreaterThan\(\s*'?(\w+)'?\s*,\s*(\d+)\s*(?:,\s*context\.Source\s*)?\)\s*$")


def _resource_boosts(boosts, abilities):
    """'ActionResource(...);IF(cond):ActionResource(...)' -> [(name, level, amount, active)]: active is True for an unconditional
    boost or a condition evaluated true, False when evaluated false, None when the condition can't be evaluated offline
    (only AbilityGreaterThan('X',N) is - against the host's real scores)."""
    out = []
    for part in (boosts or "").split(";"):
        m = _COND_BOOST.search(part.strip())
        if not m:
            continue
        cond, name, amt, lvl = m.groups()
        state = True
        if cond:
            g = _ABILITY_GT.match(cond)
            state = (abilities.get(g.group(1), 0) > int(g.group(2))) if (g and abilities) else None
        out.append((name, int(lvl), float(amt), state))
    return out


def level_check(store, active, st=None):
    """Compare the host with what its class/subclass progressions grant up to its current level. st: a host_state() already
    taken (a build reuses one snapshot per level for every check)."""
    st = st or host_state()
    have_p = set(st["passives"])
    have_s = {s["id"]: s["source"] for s in st["spells"]}
    # the spellbook can hold a spell as a numbered variant: Pact Magic upcasts (Zone_Fear_4 for a Warlock whose slots are level 4)
    # and container children (Shout_WildResurgence_1) - count the base id as present too (seen 2026-10-04 on Warlock / Druid)
    for sid, src in list(have_s.items()):
        m = re.match(r"^(.*)_\d+$", sid)
        if m:
            have_s.setdefault(m.group(1), src)
    lines, fails, warns = [], 0, 0
    lines.append(f"host level {st['level']}  (region {st['region']}, XP {st.get('xp')})")
    if any(s.startswith("TUT_SUMMON_BLOCK") for s in st["statuses"]):
        lines.append("  note: tutorial region (TUT_SUMMON_BLOCK) - summon spells can't be tested here")
    classes = st["classes"]
    res, res_src, race_res = {}, {}, {}      # resources summed over every class, subclass and race: they share one pool
    multi_caster = len(classes) > 1 and sum(1 for c in classes if _caster_mod(store, active, c) > 0) > 0
    for ci, c in enumerate(classes):
        tables = [(c["class"], c["class_table"])] + ([(c["subclass"], c["subclass_table"])] if c.get("subclass") else [])
        lines.append(f"{c['class']} {c['level']}" + (f" / {c['subclass']}" if c.get("subclass") else " (no subclass yet)"))
        added, removed, spell_lists, choices = {}, {}, [], []
        for name, table in tables:
            seen_nodes = set()
            for lvl, pname, _, src, a in store.progression(table, active):
                if lvl > c["level"]:
                    continue
                # the base game ships some nodes twice (Shared and SharedDev, identical but for the UUID; e.g. BattleMaster L3)
                # and the game applies one: an exact duplicate is counted once
                sig = json.dumps({k: v for k, v in a.items() if k != "UUID"}, sort_keys=True)
                if sig in seen_nodes:
                    continue
                seen_nodes.add(sig)
                # the first class uses the normal nodes; a class taken later uses its IsMulticlass node at level 1 instead
                is_multi = str(a.get("IsMulticlass", "")).lower() == "true"
                if name == c["class"] and lvl == 1 and is_multi != (ci > 0):
                    continue
                if is_multi and not (name == c["class"] and lvl == 1):
                    continue
                for p in filter(None, (a.get("PassivesAdded") or "").split(";")):
                    added[p] = (lvl, src)
                for p in filter(None, (a.get("PassivesRemoved") or "").split(";")):
                    removed[p] = max(removed.get(p, 0), lvl)
                for rname, rlvl, amt in _boost_resources(a.get("Boosts")):
                    if rname == "SpellSlot" and multi_caster:
                        continue      # a multiclassed caster's slots come from the multiclass table (below)
                    res[(rname, rlvl)] = res.get((rname, rlvl), 0) + amt
                    res_src.setdefault((rname, rlvl), {}).setdefault(c["class"], 0)
                    res_src[(rname, rlvl)][c["class"]] += amt
                # ActionResourceOverride(R, amount, level) SETS the max (Pact Magic: slots move up a level and the old level is
                # overridden to 0); nodes are walked in level order, so it replaces what was summed so far
                for rname, amt, rlvl in re.findall(r"ActionResourceOverride\(\s*(\w+)\s*,\s*([\d.]+)\s*,\s*(\d+)\s*\)", a.get("Boosts") or ""):
                    key = (rname, int(rlvl))
                    res[key] = float(amt)
                    res_src[key] = {f"{c['class']} (override at L{lvl})": float(amt)}
                for sel in re.findall(r"(\w+)\(([^)]*)\)", a.get("Selectors") or ""):
                    kind, args = sel[0], [x.strip() for x in sel[1].split(",")]
                    if kind == "AddSpells" and args and args[0]:
                        spell_lists.append((lvl, args[0], src))
                    elif kind.startswith("Select") and lvl == c["level"]:
                        choices.append(f"{kind}({', '.join(args[:2])}) [{src}]")
        if ci == 0:                   # race / subrace progressions go by character level; listed with the first class
            for race in st.get("races") or []:
                for lvl, pname, _, src, a in store.progression(race["table"], active):
                    if lvl > st["level"]:
                        continue
                    for p in filter(None, (a.get("PassivesAdded") or "").split(";")):
                        added[p] = (lvl, f"{src}, {race['name']}")
                    for p in filter(None, (a.get("PassivesRemoved") or "").split(";")):
                        removed[p] = max(removed.get(p, 0), lvl)
                    for rname, rlvl, amt in _boost_resources(a.get("Boosts")):
                        res[(rname, rlvl)] = res.get((rname, rlvl), 0) + amt
                        race_res.setdefault((rname, rlvl), []).append((f"{race['name']} L{lvl}", amt))
                    for sel in re.findall(r"AddSpells\(([^),]*)", a.get("Selectors") or ""):
                        if sel.strip():
                            spell_lists.append((lvl, sel.strip(), f"{src}, {race['name']}"))
        # nodes apply in level order: a passive removed and added again later (Apotheosis moves features to their 2024 level,
        # e.g. SongVictory removed at 12, added at 14) is expected; one added and removed later is not
        for p in [p for p in removed if p in added and added[p][0] > removed[p]]:
            del removed[p]
        for p, (lvl, src) in sorted(added.items(), key=lambda t: t[1][0]):
            if p in removed:
                continue
            ok = p in have_p
            fails += not ok
            if not ok or lvl == c["level"]:
                lines.append(f"  {'PASS' if ok else 'FAIL'} passive {p} (L{lvl}, {src})")
        for p in sorted(removed):
            if p in have_p:
                fails += 1
                lines.append(f"  FAIL passive {p} should have been removed (PassivesRemoved at L{removed[p]})")
        for lvl, uuid, src in spell_lists:
            spells = _list_spells(store, active, uuid)
            if spells is None:
                warns += 1
                lines.append(f"  WARN AddSpells list {uuid} (L{lvl}) not in index")
                continue
            for sp in spells:
                ok = sp in have_s
                if not ok:   # a container can sit in the spellbook as its children (Target_TruePolymorph_Sheep, ...)
                    r_ = store.resolve(sp, active)
                    kids = [x for x in ((r_ or {}).get("fields", {}).get("ContainerSpells", ("",))[0] or "").split(";") if x]
                    hit = next((k for k in kids if k in have_s), None)
                    if hit:
                        ok = True
                        have_s[sp] = have_s[hit] + f" (as {hit})"
                known = not ok and UPSTREAM_ANSWERED.get(f"{c.get('subclass')}:{sp}")
                if known:   # answered upstream as intended (e.g. Oathbreaker's level 1 spell under dnd55e's level 3 subclasses)
                    lines.append(f"  info spell {sp} (L{lvl} AddSpells, {src}) not granted - {known}")
                    continue
                fails += not ok
                if not ok or lvl == c["level"]:
                    lines.append(f"  {'PASS' if ok else 'FAIL'} spell {sp} (L{lvl} AddSpells, {src})" + (f" source={have_s[sp]}" if ok else ""))
        for ch in choices:
            lines.append(f"  info this level's choice: {ch}")

    # a multiclassed caster's slots: the multiclass spellcaster table at the combined caster level (each class's level times its
    # MulticlassSpellCasterModifier, rounded down per class)
    if multi_caster:
        cl = sum(int(c["level"] * _caster_mod(store, active, c)) for c in classes)
        for i, n in enumerate(MULTICLASS_SLOTS.get(min(cl, 20), [])):
            res[("SpellSlot", i + 1)] = res.get(("SpellSlot", i + 1), 0) + n
            res_src.setdefault(("SpellSlot", i + 1), {})[f"multiclass table (caster level {cl})"] = n

    # resource boosts from the host's passives (class-granted ones like ArcaneWard_Resource too, origin feats, race,
    # background...); conditional ones are evaluated when they test an ability score, otherwise they widen the range
    lines.append("Resources (shared by all classes)" if len(classes) > 1 else "Resources")
    other, maybe, by_ability = {}, {}, {}
    for p in have_p:
        r = store.resolve(p, active)
        boosts = (r or {}).get("fields", {}).get("Boosts", ("", ""))[0]
        for (rname, rlvl, amt, on), part in zip(_resource_boosts(boosts, st.get("abilities") or {}),
                                               [x for x in (boosts or "").split(";") if _COND_BOOST.search(x.strip())]):
            if on is True:
                other.setdefault((rname, rlvl), []).append((p, amt))
                if part.strip().startswith("IF("):
                    by_ability[(rname, rlvl)] = by_ability.get((rname, rlvl), 0) + amt
            elif on is None:
                maybe.setdefault((rname, rlvl), []).append((p, amt))
    for (rname, rlvl), amt in sorted(res.items()):
        got = (st["resources"].get(rname) or {}).get(str(rlvl))
        mx = got[1] if got else 0
        extra = other.get((rname, rlvl), [])
        unsure = maybe.get((rname, rlvl), [])
        total = amt + sum(a for _, a in extra)
        hi = total + sum(a for _, a in unsure)
        base = ", ".join(f"{k} {v:g}" for k, v in (res_src.get((rname, rlvl)) or {}).items()) or "progression 0"
        parts = [f"+{a:g} {n}" for n, a in race_res.get((rname, rlvl), [])] + [f"+{a:g} {p}" for p, a in _group(extra)]
        why = ", ".join(parts)
        if unsure:
            why += (", " if why else "") + f"up to +{hi - total:g} conditional ({', '.join(sorted({p for p, _ in unsure}))})"
        if total <= mx <= hi:
            if parts or unsure or len(res_src.get((rname, rlvl)) or {}) > 1 or multi_caster and rname == "SpellSlot":
                lines.append(f"  PASS resource {rname}[{rlvl}] max {mx:g} = {base}" + (f" {why}" if why else ""))
        elif total - by_ability.get((rname, rlvl), 0) <= mx < total:
            # short only by boosts that hang on an ability score: the game evaluates those conditions when they're applied,
            # so after an ability change (an ASI this session) the max can lag until they're re-evaluated
            lines.append(f"  NOTE resource {rname}[{rlvl}] max {mx:g}, {total:g} by the current ability scores ({base}"
                         + (f" {why}" if why else "") + ") - the game hasn't re-evaluated the ability-conditional boosts yet "
                         "(seen after an ASI in the same session)")
        else:
            warns += 1
            lines.append(f"  WARN resource {rname}[{rlvl}] max {mx:g}, expected {total:g}" + (f"-{hi:g}" if hi != total else "")
                         + f" ({base}" + (f" {why}" if why else "") + ")")
    # PHB 2024: one Hit Point Die per class level, of the class's size. The data check above can't settle this one when the dice
    # come from conditional boosts (a range), and identical boosts from one passive counted once in game (Wizard 14 had 13 d6,
    # 2026-10-13) - so check the rule itself. ">=": extra pools of the same size (Sangromancer's Full-Blooded d12) are fine.
    need = {}
    for c in classes:
        die = HIT_DIE.get(c["class"])
        if die:
            need[die] = need.get(die, 0) + c["level"]
    for die, n in sorted(need.items()):
        got = (st["resources"].get(f"HitPointDice{die:02d}") or {}).get("0")
        mx = got[1] if got else 0
        ok = mx >= n
        fails += not ok
        lines.append(f"  {'PASS' if ok else 'FAIL'} Hit Point Dice d{die}: max {mx:g}, the class levels need {n} (PHB 2024: one per level)")
    lines.insert(0, f"LEVEL CHECK: {'ALL PASS' if not fails else f'{fails} FAIL'}" + (f", {warns} warning(s)" if warns else ""))
    return "\n".join(lines)


HIT_DIE = {"Barbarian": 12, "Fighter": 10, "Paladin": 10, "Ranger": 10, "Bard": 8, "Cleric": 8, "Druid": 8, "Monk": 8, "Rogue": 8,
           "Warlock": 8, "Sorcerer": 6, "Wizard": 6}   # PHB 2024 (the twelve base classes; dnd55e's own classes carry their own tables)


# Multiclass spellcaster table (PHB): caster level -> slots of levels 1..9. The engine adds these to a multiclassed caster, through
# the later class's IsMulticlass node (verified in game: Wizard 8 / Cleric 1 = caster level 9 = 4/3/3/3/1).
MULTICLASS_SLOTS = {1: [2], 2: [3], 3: [4, 2], 4: [4, 3], 5: [4, 3, 2], 6: [4, 3, 3], 7: [4, 3, 3, 1], 8: [4, 3, 3, 2],
                    9: [4, 3, 3, 3, 1], 10: [4, 3, 3, 3, 2], 11: [4, 3, 3, 3, 2, 1], 12: [4, 3, 3, 3, 2, 1],
                    13: [4, 3, 3, 3, 2, 1, 1], 14: [4, 3, 3, 3, 2, 1, 1], 15: [4, 3, 3, 3, 2, 1, 1, 1],
                    16: [4, 3, 3, 3, 2, 1, 1, 1], 17: [4, 3, 3, 3, 2, 1, 1, 1, 1], 18: [4, 3, 3, 3, 3, 1, 1, 1, 1],
                    19: [4, 3, 3, 3, 3, 2, 1, 1, 1], 20: [4, 3, 3, 3, 3, 2, 2, 1, 1]}


def _caster_mod(store, active, c):
    """A class entry's MulticlassSpellcasterModifier (1 full caster, 0.5 half, 0.333 third via the subclass, 0 none)."""
    mod = 0.0
    for name in (c.get("class"), c.get("subclass")):
        row = store.static("ClassDescription", name, active) if name else None
        try:
            mod = max(mod, float((row[2] if row else {}).get("MulticlassSpellcasterModifier") or 0))
        except (TypeError, ValueError):
            pass
    return mod


def _group(pairs):
    """[(name, amt), ...] -> summed per name, first-seen order (a passive with several active boosts reads +3, not +1 +1 +1)."""
    out = {}
    for n, a in pairs:
        out[n] = out.get(n, 0) + a
    return list(out.items())


# ------------------------------------------------------------------ suites
def suite_dirs(layer):
    m = mod_entry(layer)
    root = m["path"] if not m["path"].lower().endswith(".pak") else None
    if m.get("tests"):
        return [m["tests"] if os.path.isabs(m["tests"]) else os.path.join(root or "", m["tests"])]
    return [os.path.join(root, "tests", "bg3")] if root else []


def load_cases(layer):
    cases = []
    for d in suite_dirs(layer):
        for f in sorted(glob.glob(os.path.join(d, "*.toml"))):
            with open(f, "rb") as fh:
                doc = tomllib.load(fh)
            suite = doc.get("suite", {})
            for c in doc.get("case", []):
                c = {**{k: v for k, v in suite.items() if k in ("class", "subclass", "mode")}, **c}
                c["_file"] = os.path.relpath(f, d)
                c["_suite"] = suite.get("name") or os.path.splitext(os.path.basename(f))[0]
                cases.append(c)
    return cases


def load_class_tables(layer):
    """[[class_table]] entries of a layer's suite TOMLs: class name -> {prepared: [per level 1..20], replace: bool}."""
    out = {}
    for d in suite_dirs(layer):
        for f in sorted(glob.glob(os.path.join(d, "*.toml"))):
            with open(f, "rb") as fh:
                for e in tomllib.load(fh).get("class_table", []):
                    out[e["class"]] = e
    return out


def load_builds(layer):
    builds = []
    for d in suite_dirs(layer):
        for f in sorted(glob.glob(os.path.join(d, "*.toml"))):
            with open(f, "rb") as fh:
                doc = tomllib.load(fh)
            suite = doc.get("suite", {})
            for b in doc.get("build", []):
                b = {**{k: v for k, v in suite.items() if k in ("class",)}, **b}
                b.setdefault("levels", [1, 20])
                builds.append(b)
    return builds


def find_build(layer, build_id):
    for b in load_builds(layer):
        if b["id"] == build_id:
            return b
    raise ValueError(f"no build {build_id!r} in {suite_dirs(layer)}")


def assign_cases(cases, builds):
    """{build id: [cases]}. A case goes to its `build`, else a build of its `subclass`, else (class-wide)
    to the builds covering its level in turn, so shared tests are spread across runs instead of repeated."""
    out = {b["id"]: [] for b in builds}
    turn = {}
    for c in cases:
        cls = (c.get("class") or "").lower()
        mine = [b for b in builds if (b.get("class") or "").lower() == cls]
        if c.get("build"):
            if c["build"] in out:
                out[c["build"]].append(c)
            continue
        if c.get("subclass"):
            hit = [b for b in builds if b.get("subclass") == c["subclass"]]
            if hit:
                out[hit[0]["id"]].append(c)
            continue
        lvl = c.get("level", 1)
        cover = [b for b in mine if b["levels"][0] <= lvl <= b["levels"][1]]
        if cover:
            k = (cls, lvl)
            b = cover[turn.get(k, 0) % len(cover)]
            turn[k] = turn.get(k, 0) + 1
            out[b["id"]].append(c)
    return out


def find_case(layer, case_id):
    for c in load_cases(layer):
        if c.get("id") == case_id:
            return c
    raise ValueError(f"no test case {case_id!r} in {suite_dirs(layer)}")


BOOST_CALL = re.compile(r"(?:^|;)\s*(?:IF\((?:[^()]|\([^()]*(?:\([^()]*\))*[^()]*\))*\)\s*:\s*)?([A-Za-z]+)\s*\(")


# boost functor -> the BoostType the BoostsContainer files it under, where they differ (verified in game 2026-11-29: the
# enum has no Disadvantage; Disadvantage(AttackRoll) and Disadvantage(AllAbilities) add two "Advantage" boosts)
BOOST_TYPE_OF = {"Disadvantage": "Advantage"}


def status_boost_types(store, active, status):
    """Boost types a status grants (its Boosts field, IF() conditions stripped): the names the BoostsContainer uses."""
    r = store.resolve(status, active)
    text = ((r or {}).get("fields", {}).get("Boosts") or ("",))[0] or ""
    return list(dict.fromkeys(BOOST_TYPE_OF.get(n, n) for n in BOOST_CALL.findall(text)))


EXPECT_KEYS = {"target", "dead", "hp_change", "hp", "status_present", "status_absent", "status_applied", "status_applied_any",
               "status_removed", "resource", "level", "change", "cast", "acted_first", "damage_type", "note", "max_hp_change",
               "roll", "pass", "consecutive_turns", "count", "took_turn",
               "status_applied_count", "cast_count", "saves", "cast_only", "interrupt_used",
               "amount_change", "max_change", "amount", "max", "resource", "level", "skill", "ability", "damage_count", "temp_hp", "temp_hp_change", "hits", "log",
               "summon", "moved", "status_boosts", "boosts_present", "boosts_absent", "damage_type_absent"}
ROLL_TYPES = {"SavingThrow", "SkillCheck", "RawAbility"}


def validate(store, active, c):
    """Problems that would make a case unrunnable, checked against the index."""
    errs = []
    for k in ("id", "title"):
        if not c.get(k):
            errs.append(f"missing `{k}`")
    if any(not isinstance(cs, dict) for cs in c.get("casts", [])):
        return errs + ['casts: every entry must be a table, e.g. { spell = "Target_X", target = "A" }']
    aliases = ({"host"} | {s.get("as") for s in c.get("spawn", [])}
               | {cs["summon_as"] for cs in c.get("casts", []) if cs.get("summon_as")})
    if c.get("mode") == "ai":
        if not c.get("caster") or c.get("caster") == "host":
            errs.append("mode ai needs `caster` = a spawn alias (the host is player-controlled)")
        for sp in [c.get("spell")] + list(c.get("ai_keep", [])):
            sf = spell_facts(store, active, sp) if sp else None
            if sf and not sf["ai_can_use"]:
                errs.append(f"{sp} has AIFlags CanNotUse - the AI never casts it; use mode script + real_rolls")
            if sf and sf["requirements"]:
                errs.append(f"{sp} has RequirementConditions ({sf['requirements'][:60]}) - the AI may never meet them")
        sf = spell_facts(store, active, c["spell"]) if c.get("spell") else None
        for e in c.get("expect", []):
            sv = e.get("saves") or {}
            if sf and sv.get("spell_only") and sv.get("ability") and sv["ability"] not in sf["save_abilities"]:
                errs.append(f"{c['spell']}'s own roll isn't a {sv['ability']} save ({sf['roll'] or 'no SpellRoll'}) - "
                            f"spell_only saves will never be recorded; see bg3_save_spells")
    # clicks = how many target clicks (an int); a list of aliases passed validation and crashed the ui cast (2026-11-19)
    if "clicks" in c and (isinstance(c["clicks"], bool) or not isinstance(c["clicks"], int) or c["clicks"] < 1):
        errs.append(f"clicks = {c['clicks']!r}: the number of target clicks (an integer >= 1), not targets")
    for who in [c.get("caster")] + [cs.get("by") for cs in c.get("casts", [])]:
        if who and who not in aliases:
            errs.append(f"caster `{who}` isn't host or a spawn alias")
    if c.get("rest") is not None:
        if c["rest"] != "short":
            errs.append(f"rest = {c['rest']!r}: only \"short\" is supported (a long rest is the camp flow)")
        if any(sp.get("faction", "hostile") == "hostile" for sp in c.get("spawn", [])):
            errs.append("rest = short with a hostile spawn: the game won't rest in combat")
    if c.get("console") and not c.get("expect_log"):
        errs.append("console case needs `expect_log` (the log line that means PASS)")
    if c.get("spell") and not store.resolve(c["spell"], active):
        errs.append(f"spell {c['spell']} not found in layers {active}")
    if c.get("target") and c["target"] not in aliases | {"ground"}:
        errs.append(f"target {c['target']!r} is not host or a spawn alias")
    for s in c.get("spawn", []):
        t = s.get("template", "")
        if s.get("companion"):
            if s["companion"] not in COMPANIONS and not GUID.match(s["companion"]):
                errs.append(f"spawn {s.get('as')}: companion {s['companion']!r} is not one of {', '.join(COMPANIONS)} or a GUID")
            continue
        if t not in TEMPLATES and not GUID.match(t):
            errs.append(f"spawn {s.get('as')}: template {t!r} is not an alias ({', '.join(TEMPLATES)}) or GUID")
        if s.get("faction", "hostile") not in FACTIONS and not GUID.match(s.get("faction", "")):
            errs.append(f"spawn {s.get('as')}: unknown faction {s.get('faction')!r}")
    for e in c.get("expect", []):
        bad = set(e) - EXPECT_KEYS
        if bad:
            errs.append(f"expect: unknown keys {sorted(bad)}")
        if e.get("target", "host") not in aliases:
            errs.append(f"expect target {e.get('target')!r} unknown")
    for cs in c.get("casts", []):
        if not cs.get("spell") or not store.resolve(cs["spell"], active):
            errs.append(f"casts: spell {cs.get('spell')!r} not found")
        if cs.get("target", "host") not in aliases | {"ground"}:
            errs.append(f"casts: target {cs.get('target')!r} unknown")
    tags = set()
    for r in c.get("rolls", []):
        tags.add(r.get("as"))
        if r.get("type") not in ROLL_TYPES:
            errs.append(f"rolls {r.get('as')}: type must be one of {sorted(ROLL_TYPES)}")
        if not r.get("id") or not isinstance(r.get("dc"), int):
            errs.append(f"rolls {r.get('as')}: needs id (ability or skill) and an integer dc")
    for e in c.get("expect", []):
        if "roll" in e and e["roll"] not in tags:
            errs.append(f"expect roll {e['roll']!r} isn't a rolls alias")
        for st in e.get("status_boosts", []):
            if not store.resolve(st, active):
                errs.append(f"status_boosts {st} not found")
            elif not status_boost_types(store, active, st):
                errs.append(f"status_boosts {st} has no Boosts to check")
    for st in c.get("setup", []):
        for s in ([st.get("status")] if st.get("status") else []):
            if not store.resolve(s, active):
                errs.append(f"setup status {s} not found")
    return errs


def _hp_range(c, who):
    for e in c.get("expect", []):
        if e.get("target", "host") == who and isinstance(e.get("hp_change"), list):
            return e["hp_change"]
    return None


def _case_keys():
    """Every top-level case key the harness reads: c.get("k") / c["k"] / "k" in c in this module and drafting."""
    src = open(__file__, encoding="utf-8").read()
    try:
        src += open(os.path.join(os.path.dirname(__file__), "drafting.py"), encoding="utf-8").read()
    except OSError:
        pass
    keys = set(re.findall(r"""\bc\.get\(["'](\w+)["']""", src)) | set(re.findall(r"""\bc\[["'](\w+)["']\]""", src))
    keys |= set(re.findall(r"""["'](\w+)["'] in c\b""", src))
    return keys | {"id", "title", "notes", "level", "class"}


def design_warnings(store, active, c, cases=None):
    """Test-design mistakes that still run but measure the wrong thing (each one cost a rerun on 2026-10-02)."""
    w = []
    known = _case_keys()
    for k in sorted(set(c) - known):  # e.g. a case-level `wait` (only console cases read it) did nothing (2026-10-03)
        w.append(f"case key `{k}` is never read by the harness - it does nothing (typo, or a key that belongs elsewhere)")
    if "wait" in c and not c.get("console"):
        w.append("case-level `wait` only applies to console cases - pass wait to bg3_test_run instead")
    # a melee cast with hostile spawns whose reactions are free: their Opportunity Attack on the approach can swallow
    # the cast (Bigby's Hand, Masterful Hex - three reruns on 2026-10-03)
    if c.get("spell") and c.get("target", "host") != "host":
        r = store.resolve(c["spell"], active)
        f = (r or {}).get("fields", {})
        melee = "IsMelee" in (f.get("SpellFlags", ("",))[0] or "") or "Melee" in (f.get("SpellRoll", ("",))[0] or "")
        blocked = {st.get("target") for st in c.get("setup", []) if "ReactionActionPoint" in (st.get("boost") or "")}
        hostile = {sp.get("as") for sp in c.get("spawn", []) if sp.get("faction") == "hostile" and not sp.get("companion")}
        free = [a for a in sorted(hostile) if a not in blocked and a != c.get("caster")]
        if melee and free and c.get("caster", "host") not in hostile:
            w.append(f"melee cast with hostile spawn(s) {', '.join(free)} able to react: an Opportunity Attack can interrupt "
                     "the approach - add { boost = \"ActionResourceBlock(ReactionActionPoint)\" } to them unless that's the point")
    set_up = {st.get("status") for st in c.get("setup", []) if st.get("status")}
    for e in c.get("expect", []):
        for s in e.get("status_removed", []):
            if s not in set_up:
                w.append(f"status_removed {s}: it must be present BEFORE the cast (set it up), otherwise this fails "
                         "even when the effect works - use status_absent for 'gone at the end'")
    for cs in c.get("casts", []):
        if cs.get("spell") == c.get("spell") and cs.get("target", "host") == c.get("target", "host"):
            w.append(f"casts repeats the main spell {cs['spell']}: `casts` run BEFORE `spell`, so the main cast "
                     "runs again last - make the step you check the main `spell`")
    if cases and c["id"].endswith("-control"):
        main = cases.get(c["id"][:-len("-control")])
        if main:
            for who in {e.get("target", "host") for e in c.get("expect", [])}:
                a, b = _hp_range(main, who), _hp_range(c, who)
                if a and b and max(a[0], b[0]) <= min(a[1], b[1]):
                    w.append(f"hp_change ranges of {main['id']} {a} and this control {b} overlap: one roll can't "
                             "tell the effect from no effect - add a flat bonus/penalty so they separate")
    return w


def needs_ranged_weapon(store, active, c):
    for sp in [c.get("spell")] + [cs.get("spell") for cs in c.get("casts", []) if cs.get("by", "host") == "host"]:
        if c.get("caster", "host") != "host" and sp == c.get("spell"):
            continue
        f = spell_facts(store, active, sp) if sp else None
        if f and "RangedWeaponAttack" in (f["roll"] or ""):
            return True
    return False


def list_cases(store, active, layer, cls=None, level=None):
    out = []
    every = {c["id"]: c for c in load_cases(layer)}
    for c in load_cases(layer):
        if cls and (c.get("class") or "").lower() != cls.lower():
            continue
        if level is not None and c.get("level") != level:
            continue
        errs = validate(store, active, c)
        warns = design_warnings(store, active, c, every)
        out.append(f"{c['id']}  L{c.get('level', '?')} {c.get('class', '')}  [{c.get('mode', 'auto')}] {c.get('title', '')}"
                   + ("" if not errs else "\n    INVALID: " + "; ".join(errs))
                   + "".join(f"\n    WARN: {x}" for x in warns))
    return "\n".join(out) or f"no cases (suite folders: {suite_dirs(layer)})"


# ------------------------------------------------------------------ staging / verifying
def _save_state(d):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    json.dump(d, open(STATE_FILE, "w"))


def _load_state():
    try:
        return json.load(open(STATE_FILE))
    except (OSError, ValueError):
        return None


def _name(store, active, stat):
    r = store.resolve(stat, active)
    return (store.display_name(r["fields"], active) if r else None) or stat


def stage(store, active, layer, case_id):
    c = find_case(layer, case_id)
    errs = validate(store, active, c)
    if errs:
        raise ValueError("case is invalid: " + "; ".join(errs))
    mode = c.get("mode", "auto")
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    from . import gameui
    closed, dlg = gameui.dismiss_dialog()  # a modal message box would swallow the scripted cast and the Enter keys
    pre = lua("return BG3T.precheck()", timeout=30) or {}  # cleanup + snapshot + statuses in one round trip
    st = pre.get("snapshot") or {}
    if not (st.get("classes") and all(x.get("class") for x in st["classes"]) and st.get("spells")):
        st = host_state()  # class names occasionally resolve a tick late: the retrying path
    notes, blockers = [], []
    if dlg:
        txt = " | ".join(dlg.get("texts") or [])[:300] or "(no text read)"
        if closed:
            notes.append(f"dismissed a blocking message box before the test ({dlg['uuid']}: {txt})")
        else:
            blockers.append(f"a message box with {dlg['actions']} actions is open ({dlg['uuid']}: {txt}) - answer it in game")
    notes += [f"test design: {x}" for x in design_warnings(store, active, c, {x["id"]: x for x in load_cases(layer)})]
    if needs_ranged_weapon(store, active, c):  # a ranged weapon attack needs one in hand (equipped by hand 3x on 2026-10-02)
        r_ = lua("local h=BG3T.host() if Osi.GetEquippedItem(h,'Ranged Main Weapon') then return 'has' end "
                 "Osi.TemplateAddTo('a5d843ab-c3af-4e60-a925-bb2e15828938', h, 1, 0) return 'added'", timeout=10)
        if r_ == "added":
            timing.wait(1.0)
            lua("local h=BG3T.host() local i=Osi.GetItemByTemplateInInventory('a5d843ab-c3af-4e60-a925-bb2e15828938', h) "
                "if i then Osi.Equip(h,i) end return true", timeout=10)
            timing.wait(1.0)
            notes.append("equipped a hand crossbow on the host (the case makes a ranged weapon attack)")
    cl = next((x for x in st["classes"] if not c.get("class") or x["class"] == c["class"]), None)
    if c.get("class") and not cl:
        blockers.append(f"host has no {c['class']} levels")
    elif cl and c.get("level") and cl["level"] < c["level"]:
        blockers.append(f"host is {cl['class']} {cl['level']}; case needs level {c['level']}")
    elif cl and c.get("level") and cl["level"] > c["level"]:
        notes.append(f"host is {cl['class']} {cl['level']} (case written for {c['level']})")
    # cases name subclasses by progression table (AberrantSorcery), the host by ClassDescription (Aberrant): accept either
    if c.get("subclass") and not any(x.get("subclass") in (c["subclass"], subclass_ui_name(store, active, x["class"], c["subclass"]))
                                     for x in st["classes"]):
        blockers.append(f"host lacks subclass {c['subclass']}")
    if c.get("spell") and c.get("caster", "host") == "host":
        known = {s["id"]: s["source"] for s in st["spells"]}
        src = known.get(c["spell"])
        root = str(((store.resolve(c["spell"], active) or {}).get("fields") or {}).get("RootSpellID", ("",))[0])
        if src is None and root and root in known:  # an upcast variant (X_7) is cast through its known root X
            src = known[root]
            notes.append(f"{c['spell']} is an upcast of known {root}")
        granter = None  # a setup status/passive whose UnlockSpell grants the spell (e.g. a feature's unlock status)
        for s in c.get("setup", []):
            name = s.get("status") or s.get("passive")
            r = store.resolve(name, active) if name else None
            boosts = str(((r or {}).get("fields") or {}).get("Boosts", ("",))[0]) or str(s.get("boost") or "")
            name = name or "boost"
            if f"UnlockSpell({c['spell']}" in boosts.replace(" ", ""):
                granter = name
        if src is None and granter:
            notes.append(f"{c['spell']} is granted by setup {granter} (UnlockSpell)")
        elif src is None and mode != "script":
            blockers.append(f"host doesn't know {c['spell']} - learn it through level-up / the class spell list")
        elif src in SCRIPT_SPELL_SOURCES and mode != "script":
            blockers.append(f"{c['spell']} was added by script (source {src}): it won't pay costs - learn it via level-up")
        elif src:
            notes.append(f"{c['spell']} known, source {src}")
    if st["in_combat"]:
        # a combat a previous case left behind (its spawns are gone, e.g. after the host went down) - leave it when no
        # live hostile creature is within 30 m; a real fight stays a blocker (2026-10-03)
        left = lua("""local h = BG3T.host() local hx, hy, hz = Osi.GetPosition(h)
for _, e in ipairs(Ext.Entity.GetAllEntitiesWithComponent("ServerCharacter")) do
  local ok, g = pcall(function() return e.Uuid.EntityUuid end)
  if ok and g and Osi.IsDead(g) == 0 and Osi.IsEnemy(h, g) == 1 and Osi.IsInCombat(g) == 1 then
    local x, y, z = Osi.GetPosition(g)
    if x and math.sqrt((x-hx)^2 + (z-hz)^2) < 30 then return false end
  end
end
Osi.LeaveCombat(h) return true""")
        if left:
            timing.wait(2)
        if not left or (lua("return Osi.IsInCombat(BG3T.host())") == 1):
            blockers.append("host is already in combat - finish or reload first")
        else:
            notes.append("left a leftover combat (no live enemy within 30 m)")
    if blockers:
        return {"ok": False, "blockers": blockers, "notes": notes}
    if mode == "ui" and c.get("spell"):  # a known-but-unprepared spell is prepared in the spellbook now: the game refuses it in combat
        from . import uicast
        try:
            undo_, msg_ = uicast.ensure_on_hotbar(c["spell"], c.get("unprepare"))
        except RuntimeError as e_:
            return {"ok": False, "blockers": [f"ui: {e_}"], "notes": notes}
        _UI_UNDO[:] = undo_
        if msg_:
            notes.append("ui: " + msg_)

    pre_statuses = pre.get("statuses") or []  # anything not here at the end was added by the run
    spawns = c.get("spawn", [])
    hostile = any((not s.get("companion") and s.get("faction", "hostile") == "hostile") for s in spawns)
    combat = c.get("combat", hostile)
    first = combat and c.get("initiative", "host_first") == "host_first"
    floor = int(c.get("safety_floor", 35))
    # Order matters: a hostile spawn starts combat (and rolls initiative) the moment it appears. So the
    # recorder, safety watch and initiative boost go first, creatures spawn NEUTRAL, get their setup, and
    # only then switch to their real faction and enter combat.
    code = [f"BG3T.safety.floor={floor}; BG3T.safety.enabled={'true' if c.get('safety', True) else 'false'}; "
            "local since=BG3T.seq; BG3T.recording=true; local r={}; local why={}"]
    if first:
        code.append("BG3T.grant(BG3T.host(), 'Initiative(50)')")
    for i, s in enumerate(spawns):
        tpl = TEMPLATES.get(s.get("template", ""), (s.get("template", ""), None))[0]
        dist = float(s.get("distance", 8))
        # fanned out around the host's facing, 0.6 rad (~34 deg) apart; `spread` (degrees) packs them tighter, e.g. a
        # group inside an area spell's cone or radius
        ang = (i - (len(spawns) - 1) / 2) * math.radians(float(c.get("spread", math.degrees(0.6))))
        dx, dz = dist * math.cos(ang), dist * math.sin(ang)
        a_ = se._lua_string(s["as"])
        if s.get("companion"):  # a real party member, borrowed for the case
            g_ = COMPANIONS.get(s["companion"], s["companion"])
            code.append(f"r[{a_}],why[{a_}]=BG3T.borrow({a_},{se._lua_string(g_)},{dx:.2f},{dz:.2f})")
            continue
        code.append(f"r[{a_}]=BG3T.spawn({a_},{se._lua_string(tpl)},{se._lua_string(FACTIONS['neutral'])},{dx:.2f},{dz:.2f})")
        if s.get("hp") is not None:
            code.append(f"if r[{a_}] then local m=Osi.GetMaxHitpoints(r[{a_}]); "
                        f"if {int(s['hp'])}>m then BG3T.grant(r[{a_}],'IncreaseMaxHP('..({int(s['hp'])}-m)..')') end end")
    for st_ in c.get("setup", []):
        if st_.get("passive"):
            code.append(f"BG3T.addPassive({_who(st_)}, {se._lua_string(st_['passive'])})")
        if st_.get("max_hp") and st_.get("target", "host") == "host":
            code.append(f"BG3T.grant(BG3T.host(), 'IncreaseMaxHP({int(st_['max_hp'])})')")
    code.append("return {r=r, since=since, why=why}")
    res = lua("; ".join(code), timeout=30)
    spawned, since = res.get("r") or {}, res["since"]
    missing = [s["as"] for s in spawns if not (spawned or {}).get(s["as"])]
    if missing:
        lua("BG3T.cleanup(); return true")
        why = res.get("why") if isinstance(res.get("why"), dict) else {}
        raise RuntimeError(f"spawn failed for {missing}" + "".join(f"; {a}: {why[a]}" for a in missing if why.get(a)))
    timing.wait(0.4)  # boosts (initiative, max HP) apply on the next tick (a frame; was 1.2 s)
    # a spawn in water/fire/grease carries the surface's statuses into the case (Wet halves Fire damage): move it clear
    if spawns and c.get("dry_spawns", True):
        for try_ in range(1, 13):
            wet = lua("return BG3T.spawnsInSurface()", timeout=10) or []
            if not wet:
                break
            for a_ in wet:
                lua(f"return BG3T.moveSpawn({se._lua_string(a_)}, {try_})", timeout=10)
            timing.wait(0.5)
        else:
            raise RuntimeError(f"spawns stand in a surface after 12 moves: {wet}; stage the case somewhere drier")
    post, late = [], []
    for s in spawns:
        if s.get("hp") is not None:
            post.append(f"BG3T.setHp(BG3T.spawns[{se._lua_string(s['as'])}], {int(s['hp'])})")
    if c.get("refill", True):  # first, so setup steps (e.g. a resource set to 0) aren't undone by the top-up
        post.append("BG3T.refill(BG3T.host()); BG3T.clearCooldowns(BG3T.host())")
    for st_ in c.get("setup", []):
        if "remove_status" in st_:  # exact names, or a prefix ending in * (e.g. ARCANE_WARD*)
            for name in ([st_["remove_status"]] if isinstance(st_["remove_status"], str) else st_["remove_status"]):
                post.append(f"BG3T.removeStatuses({_who(st_)}, {se._lua_string(name)})")
        if st_.get("max_hp") and st_.get("target", "host") != "host":
            post.append(f"BG3T.grant({_who(st_)}, 'IncreaseMaxHP({int(st_['max_hp'])})')")
        if "hp" in st_:
            post.append(f"BG3T.setHp({_who(st_)}, {st_['hp'] if isinstance(st_['hp'], int) else repr('full')})")
        if "resource" in st_ and "amount" in st_:  # e.g. { target = "host", resource = "SpellSlot", level = 1, amount = 0 }
            late.append((st_, f"return BG3T.setResource({_who(st_)}, {se._lua_string(st_['resource'])}, {int(st_.get('level', 0))}, {float(st_['amount'])})"))
        if st_.get("status"):
            by_ = f", {_who({'target': st_['by']})}" if st_.get("by") else ""
            post.append(f"BG3T.apply({_who(st_)}, {se._lua_string(st_['status'])}, {int(st_.get('turns', 10))}{by_})")
        if st_.get("boost"):
            post.append(f"BG3T.grant({_who(st_)}, {se._lua_string(st_['boost'])})")
        if st_.get("toggle_off"):  # a toggled passive switched off for the case, back on at cleanup
            post.append(f"BG3T.toggleOff({_who(st_)}, {se._lua_string(st_['toggle_off'])})")
        if st_.get("toggle_on"):  # a toggled passive switched on for the case (after a tick: setup may add it), back at cleanup
            late.append((dict(st_, resource=f"toggle {st_['toggle_on']}"), f"return BG3T.toggleOn({_who(st_)}, {se._lua_string(st_['toggle_on'])})"))
        if st_.get("lua"):  # server Lua run at setup (BG3T.host() etc.), e.g. a mod's test hook: { lua = "Mods.X.Y.SetUses(BG3T.host(), 1)" }
            post.append(f"local ok_, err_ = pcall(function() {st_['lua']} end); if not ok_ then error('setup lua: ' .. tostring(err_)) end")
        if st_.get("dead"):  # e.g. a corpse for revive spells
            post.append(f"pcall(Osi.Die, {_who(st_)}, 0, 'NULL_00000000-0000-0000-0000-000000000000', 0, 1)")
    # a case that deliberately starts you at low HP mustn't trip the safety watch by itself
    post.append("local h=BG3T.host(); local p=Osi.GetHitpoints(h)*100/math.max(1,Osi.GetMaxHitpoints(h)); "
                "if p<=BG3T.safety.floor then BG3T.safety.floor=math.max(1,math.floor(p)-1) end")
    for s in spawns:
        fac = FACTIONS.get(s.get("faction", "hostile"), s.get("faction"))
        if fac != FACTIONS["neutral"] and not s.get("companion"):
            post.append(f"pcall(Osi.SetFaction, BG3T.spawns[{se._lua_string(s['as'])}], {se._lua_string(fac)})")
    if combat and combat != "after_setup":
        post.append("BG3T.enterCombat()")
    post.append("return true")
    lua("; ".join(post), timeout=30)
    # resources set after a tick: one granted by a setup boost (ActionResource(...)) only exists from the next tick
    for st_, code_ in late:
        n_ = 0
        for _ in range(6):
            timing.wait(0.25)
            n_ = lua(code_, timeout=10) or 0
            if n_:
                break
        if not n_:
            raise RuntimeError(f"setup: {st_.get('target', 'host')} has no {st_['resource']}"
                               + ("" if st_["resource"].startswith("toggle ") else " resource to set"))
    # your own reactions off unless the case names the ones it measures (`reactions = ["Fate"]`, or ["*"]): a
    # Shield / Arcane or Projected Ward / opportunity attack changes the rolls a case checks (Last Stand's bite was
    # eaten by Projected Ward, 2026-10-02). AI mode keeps them all on unless the case lists some.
    keep = c.get("reactions", ["*"] if mode == "ai" else [])
    timing.wait(0.6)  # a freshly added passive's interrupt appears a moment later
    if mode != "ui":  # ui mode keeps the game's own preferences (Ask): the prompts are answered with clicks
        lua(f"return BG3T.setReactions(BG3T.host(), {{{', '.join(se._lua_string(k) for k in keep)}}})", timeout=15)
    timing.wait(0.2)
    before = lua("return BG3T.world()", timeout=30)
    if combat == "after_setup":  # the fight starts after the snapshot, so "when you roll Initiative" effects count
        lua("BG3T.enterCombat(); return true")
    first_turn = None
    if combat:
        for _ in range(12):
            r_ = se.eval_lua(f"return BG3T.drain({since})", "server", timeout=10)
            evs = (r_["result"] if r_["ok"] else None) or []
            turns = [e for e in evs if e.get("kind") == "TurnStarted"]
            if turns:
                first_turn = turns[0]
                break
            timing.wait(0.5)
    try:  # where the SE log stood when the case began: `log` expectations read only what came after
        log_at = [se.current_log(), os.path.getsize(se.current_log())]
    except (OSError, TypeError, RuntimeError):
        log_at = None
    state = {"layer": layer, "case": c["id"], "mode": mode, "combat": combat, "since": since, "before": before, "pre_statuses": pre_statuses,
             "log_at": log_at,
             "first_turn": first_turn, "staged_at": time.time()}
    _save_state(state)
    if c.get("grant_passive"):  # the case's action is gaining a feature (e.g. a boon's max HP increase)
        lua(f"BG3T.addPassive(BG3T.host(), {se._lua_string(c['grant_passive'])}); return true")
    for i, cs in enumerate(c.get("casts", [])):  # a scripted sequence before the case's own spell (any mode)
        if i:  # event-driven: the previous cast resolved (old fixed `wait` is now only the cap)
            prev = c["casts"][i - 1]["spell"]
            _wait_casts(since, prev, sum(1 for x in c["casts"][:i] if x["spell"] == prev), float(c["casts"][i - 1].get("wait", 2)) + 4)
            _settle(since, quiet=0.5, cap=3)
        tgt = cs.get("target", "host")
        by = "BG3T.host()" if cs.get("by", "host") == "host" else f"BG3T.spawns[{se._lua_string(cs['by'])}]"
        if tgt == "ground":  # e.g. a Darkness cloud on the host's spot: distance = 0
            lua(f"BG3T.castAt({by}, {se._lua_string(cs['spell'])}, {float(cs.get('distance', 0))}); return true")
            if cs.get("summon_as"):  # the creature this cast summons becomes a spawn alias (caster/target/by)
                _wait_casts(since, cs["spell"], 1, float(cs.get("wait", 2)) + 4)
                g = None
                for _ in range(10):  # the summon appears a moment after the cast resolves
                    g = lua(f"return BG3T.adoptSummon({se._lua_string(cs['summon_as'])}, {se._lua_string(cs.get('summon_stats', ''))})")
                    if g:
                        break
                    timing.wait(0.5)
                notes.append(f"summon_as {cs['summon_as']}: " + (f"adopted {g}" if g else "NO summon appeared"))
                if g and cs.get("near"):  # next to that spawn (within melee reach)
                    lua(f"BG3T.placeNear(BG3T.spawns[{se._lua_string(cs['summon_as'])}], BG3T.spawns[{se._lua_string(cs['near'])}], "
                        f"{float(cs.get('near_distance', 1.2))}); return true")
                    timing.wait(0.5)
            continue
        tgt = "BG3T.host()" if tgt == "host" else f"BG3T.spawns[{se._lua_string(tgt)}]"
        lua(f"BG3T.cast({by}, {se._lua_string(cs['spell'])}, {tgt}, {'true' if cs.get('real_rolls') else 'false'}); return true")
    if c.get("casts"):
        last = c["casts"][-1]["spell"]
        _wait_casts(since, last, sum(1 for x in c["casts"] if x["spell"] == last), float(c.get("casts_wait", 2)) + 4)
        _settle(since, quiet=0.5, cap=3)
    for r in c.get("rolls", []):  # passive rolls after setup (any mode), tallied by the harness
        lua(f"BG3T.roll({se._lua_string(r['as'])}, {se._lua_string(r['type'])}, {se._lua_string(r['id'])}, "
            f"{int(r['dc'])}, {int(r.get('n', 20))}); return true")
    if mode == "ai":
        cst = f"BG3T.spawns[{se._lua_string(c['caster'])}]"
        keep = [c["spell"]] + list(c.get("ai_keep", []))
        native = lua(f"local g = {cst} local out = {{}} for _, s in ipairs({{{', '.join(se._lua_string(s) for s in keep)}}}) do out[s] = Osi.HasSpell(g, s) == 1 end return out") or {}
        added = [s for s in keep if not native.get(s)]
        if added:  # reactions/interrupts never fire on script-added spells (2026-10-02): say so up front
            notes.append(f"WARNING: {', '.join(added)} not native to {c['caster']} - added by script, so player/NPC "
                         "reactions and interrupts on its rolls will NOT fire; use a template that knows it (bg3_save_spells)")
        locked = lua(f"return BG3T.aiOnly({cst}, {{{', '.join(se._lua_string(s) for s in keep)}}})")
        notes.append(f"{c['caster']}: {locked} other spells on cooldown (re-applied each of its turns); AI keeps {', '.join(keep)}")
        if c.get("clear_between"):
            tgt = "BG3T.host()" if c.get("target", "host") == "host" else f"BG3T.spawns[{se._lua_string(c['target'])}]"
            lua(f"table.insert(BG3T.aiClear, {{ caster = {cst}, target = {tgt}, statuses = {{{', '.join(se._lua_string(s) for s in c['clear_between'])}}} }}); return true")
        if c.get("focus"):  # game window in front (player-side decisions; made no difference for #22 on 2026-10-02)
            from . import gameui as _g
            notes.append("game window focused" if _g.focus_game() else "couldn't focus the game window")
        if c.get("auto_reactions", True):  # reactions of the target/host on auto (Enabled, no Ask), after a tick
            timing.wait(0.6)  # a freshly added passive's interrupt preference appears a moment later
            for who in {"host", c.get("target", "host")} - {"host"}:  # the host's were set at staging (`reactions`)
                lua(f"return BG3T.autoReactions(BG3T.spawns[{se._lua_string(who)}])")
        if c.get("sanctuary", True):  # keep the enemy AI off the host so it uses the spell on the target
            lua("Osi.ApplyStatus(BG3T.host(), 'SANCTUARY', 600, 1, BG3T.host()); return true")
        timing.wait(1.5)
        c = dict(c, end_turns=int(c.get("ai_rounds", 8)))
    if mode in ("auto", "script") and c.get("spell"):
        if c.get("target") == "ground":
            lua(f"BG3T.castAt(BG3T.host(), {se._lua_string(c['spell'])}, {float(c.get('distance', 3))}); return true")
        else:
            tgt = "BG3T.host()" if c.get("target", "host") == "host" else f"BG3T.spawns[{se._lua_string(c['target'])}]"
            # caster = "A": a spawn casts the case's spell (e.g. an enemy's save effect against the host)
            who = "BG3T.host()" if c.get("caster", "host") == "host" else f"BG3T.spawns[{se._lua_string(c['caster'])}]"
            rolled = "true" if c.get("real_rolls") else "false"
            # repeat = N casts the spell N times, `repeat_wait` seconds apart (e.g. an Extra Attack chain)
            for i in range(max(1, int(c.get("repeat", 1)))):
                if i:  # event-driven: wait for the previous cast (repeat_wait is the cap), then let effects land
                    _wait_casts(since, c["spell"], i, float(c.get("repeat_wait", 3)) + 4)
                    _settle(since, quiet=0.5, cap=3)
                for st_ in c.get("clear_between", []):  # e.g. PRONE, so every cast can land it again
                    lua(f"local g = {tgt} if Osi.HasActiveStatus(g, {se._lua_string(st_)}) == 1 then Osi.RemoveStatus(g, {se._lua_string(st_)}) end return true")
                lua(f"BG3T.cast({who}, {se._lua_string(c['spell'])}, {tgt}, {rolled}); return true")
    if mode == "ui" and c.get("spell"):  # through the hotbar with real clicks (bg3data/uicast.py): reachability, real costs, prompts
        from . import uicast
        t_ = c.get("target", "host")
        ground = None
        if t_ == "ground":  # the spot `distance` m along world X from the host (as castAt), or under spawn `at`
            who_ = f"BG3T.spawns[{se._lua_string(c['at'])}]" if c.get("at") else "BG3T.host()"
            dx_ = 0 if c.get("at") else float(c.get("distance", 3))
            ground = lua(f"local x, y, z = Osi.GetPosition({who_}) return {{x + {dx_}, y, z}}")
        if combat and not gameui.wait_host_turn(timeout=30):
            return {"ok": False, "error": "ui: the host's turn never came", "notes": notes}
        tg = None if ground else "self" if t_ == "host" else (lua(f"return BG3T.spawns[{se._lua_string(t_)}]") or "")[-36:]
        for i in range(max(1, int(c.get("repeat", 1)))):
            ur = uicast.cast(c["spell"], target=tg, level=c.get("slot_level"), clicks=c.get("clicks"),
                             reactions={k: True for k in c.get("reactions", [])}, snapshot=False, ground=ground)
            notes.append("ui: " + ("; ".join(ur.get("steps", [])) + (f"; prompts {ur['prompts']}" if ur.get("prompts") else "")
                                   + f"; {ur['seconds']}s" if ur.get("ok") else "FAILED - " + ur.get("error", "")))
            if not ur.get("ok"):
                return {"ok": False, "error": "ui cast: " + ur.get("error", ""), "notes": notes, "ui": ur}
    if c.get("rest"):  # rest = "short": a real short rest through the HUD (OnShortRest passives, e.g. Red Renewal)
        ok_, why_ = gameui.short_rest()
        notes.append(f"rest short: {why_}")
        if not ok_:
            return {"ok": False, "error": f"rest = short failed: {why_}", "notes": notes}
    if c.get("end_turns"):  # end the host's turn N times through the HUD (turn-order features, enemy turns)
        pass  # gameui is imported at the top of stage()
        need = int(c.get("ai_samples", 0)) if mode == "ai" else 0
        for k in range(int(c["end_turns"])):
            if not gameui.end_host_turn():
                notes.append("end_turns: the host's turn never came back")
                break
            if need:  # ai early stop: enough matching saves recorded
                got = _ai_samples(c, since)
                if got is not None and got >= need:
                    notes.append(f"ai: stopped after {k + 1} rounds ({got} samples >= ai_samples {need})")
                    break
    return {"ok": True, "case": c, "notes": notes, "combat": combat, "first_turn": first_turn,
            "spell_name": _name(store, active, c["spell"]) if c.get("spell") else None, "before": before}


def _events(since):
    return lua(f"return BG3T.drain({since})", timeout=20) or []


def _count_casts(evs, spell):
    return sum(1 for x in evs if x.get("kind") == "CastedSpell" and x.get("spell") == spell)


def _progress(since, spell=""):
    return lua(f"return BG3T.progress({since}, {se._lua_string(spell or '')})", timeout=20) or {}


def _wait_casts(since, spell, n, timeout):
    """Event-driven wait for the n-th CastedSpell of `spell` since `since` (one small call per poll)."""
    end = time.time() + timeout
    while time.time() < end:
        if (_progress(since, spell).get("casts") or 0) >= n:
            return True
        timing.wait(0.1)
    return False


def _settle(since, quiet=0.8, cap=6.0):
    """Wait until no new events arrive for `quiet` seconds (effects after a cast: projectiles, statuses), capped."""
    end, last, t_last = time.time() + cap, -1, time.time()
    while time.time() < end:
        n = _progress(since).get("n") or 0
        if n != last:
            last, t_last = n, time.time()
        elif time.time() - t_last >= quiet:
            return True
        timing.wait(0.1)
    return False


def _ai_samples(c, since):
    """Matching saves recorded so far for the case's first `saves` expectation (ai early stop)."""
    sv = next((e["saves"] for e in c.get("expect", []) if e.get("saves")), None)
    if not sv:
        return None
    tgt = c.get("target", "host") if not sv.get("target") else sv["target"]
    evs = _events(since)
    who = lua("return BG3T.host()") if tgt == "host" else lua(f"return BG3T.spawns[{se._lua_string(tgt)}]")
    return sum(1 for x in evs if x.get("kind") == "Save" and x.get("who") == who
               and (not sv.get("ability") or x.get("ability") == sv["ability"]) and (not sv.get("spell_only") or x.get("spellcast")))


# ------------------------------------------------------------------ spell pre-checks (lessons of 2026-10-02)
_SAVE_RE = re.compile(r"SavingThrow\(\s*Ability\.(\w+)")


# what the AI actually did with a spell in mode ai (in game) - shown by spell_check / save_spells
AI_OBSERVED = {
    "Target_StrengthDrain_Shadow": "2026-10-02: Shadow_A (749b1e7d-...) casts it natively; reactions fire on its saves",
    "Target_DEN_Entangle_Staff": "2026-10-02: cast ~1 turn in 3; the target's saves came from the vine surface, not the cast",
    "Target_LOW_Poltergeist_Shove": "2026-10-02: never cast in 10 AI rounds",
    "Target_Bite_Wolf": "2026-10-02: cast every turn; its Strength saves come from the wolf's trip-on-hit passive",
}


def spell_facts(store, active, spell):
    """What a test needs to know about a spell before using it, from stats alone."""
    r = store.resolve(spell, active)
    if not r:
        return None
    f = {k: str(v[0]) for k, v in (r.get("fields") or {}).items()}
    roll = f.get("SpellRoll", "")
    return {
        "name": spell, "type": f.get("SpellType", ""), "roll": roll,
        "save_abilities": sorted(set(_SAVE_RE.findall(roll))),          # saves that are the spell's OWN roll
        "attack": "Attack(" in roll,
        "ai_can_use": "CanNotUse" not in f.get("AIFlags", ""),
        "requirements": f.get("RequirementConditions", ""),
        "target_conditions": f.get("TargetConditions", ""),
        "area": f.get("AreaRadius", "") or f.get("ExplodeRadius", ""),
        "costs": f.get("UseCosts", ""), "cooldown": f.get("Cooldown", ""),
        "other_saves": sorted(set(_SAVE_RE.findall(" ".join(f.get(k, "") for k in ("SpellSuccess", "SpellProperties", "SpellFail"))))),
    }


def spell_check(store, active, spell):
    """Readable pre-check: AI usability, where saves come from, and what will trip a test."""
    s = spell_facts(store, active, spell)
    if not s:
        return f"{spell}: not in the index"
    out = [f"{spell} ({s['type']})", f"  SpellRoll: {s['roll'] or '(none)'}"]
    if s["save_abilities"]:
        out.append(f"  own-roll save: {', '.join(s['save_abilities'])} - a real cast raises OnPostRoll interrupts for it")
    elif s["attack"]:
        out.append("  attack roll, no own save (any save on hit comes from a passive/status - interrupts never see it)")
    else:
        out.append("  no roll of its own")
    if s["other_saves"]:
        out.append(f"  saves inside its effects (status/surface ticks, not the spell's roll): {', '.join(s['other_saves'])}")
    out.append(f"  AI can cast it: {'yes' if s['ai_can_use'] else 'NO (AIFlags CanNotUse) - mode ai never sees it; use script + real_rolls'}")
    for k, label in (("requirements", "RequirementConditions"), ("target_conditions", "TargetConditions"), ("area", "area"),
                     ("costs", "UseCosts"), ("cooldown", "Cooldown")):
        if s[k]:
            out.append(f"  {label}: {s[k]}")
    if s["area"]:
        out.append("  area/surface spell: in game its saves can come from the surface or status it leaves, not the cast")
    if spell in AI_OBSERVED:
        out.append(f"  seen in mode ai: {AI_OBSERVED[spell]}")
    if "SpellSlot" in s["costs"]:
        out.append("  needs a spell slot: an NPC caster may have none (grant ActionResource(SpellSlot,...) in setup)")
    return "\n".join(out)


def save_spells(store, active, ability, limit=40):
    """AI-castable spells whose OWN roll is a saving throw of `ability` (the ones that exercise save interrupts),
    single-target first, no RequirementConditions, no spell slot."""
    rows = store.search_stats(f"SavingThrow(Ability.{ability}", active, type_="SpellData", field="SpellRoll", limit=1000)
    good = []
    for r in rows:
        n = r if isinstance(r, str) else (r.get("name") if isinstance(r, dict) else r[0])
        s = spell_facts(store, active, n)
        if not s or not s["ai_can_use"] or s["requirements"] or "SpellSlot" in s["costs"]:
            continue
        good.append(((s["type"] != "Target", bool(s["area"])), n, s))
    good.sort(key=lambda x: (x[0], x[1]))
    lines = [f"AI-castable spells with an own-roll {ability} save (no requirements, no slot): {len(good)}"]
    for _, n, s in good[:limit]:
        seen = f"  [seen: {AI_OBSERVED[n][12:60]}]" if n in AI_OBSERVED else ""
        natives = [r[1] for r in (store.references(n, active, limit=12) or []) if r[0] == "templates"][:3]
        seen += f"  native to: {', '.join(natives)}" if natives else "  (no template knows it natively)"
        lines.append(f"  {n:50s} {s['type']:10s} target: {s['target_conditions'][:50]}{'  AREA ' + s['area'] if s['area'] else ''}{seen}")
    return "\n".join(lines)


def _who(st_):
    t = st_.get("target", "host")
    return "BG3T.host()" if t == "host" else f"BG3T.spawns[{se._lua_string(t)}]"


def verify(store, active, cleanup=True, wait=2.0):
    state = _load_state()
    if not state:
        raise ValueError("nothing staged (run bg3_test_stage first)")
    c = find_case(state["layer"], state["case"])
    # event-driven: the case's casts resolved, then events went quiet for 0.8 s (`wait` stays the cap, so slow
    # projectiles/summons still get their time; fast cases finish in about a second instead of a fixed 4 s)
    if state["mode"] in ("auto", "script") and c.get("spell"):
        _wait_casts(state["since"], c["spell"], max(1, int(c.get("repeat", 1))), max(wait, 1) + 4)
        q = float(c.get("settle", 0.8))  # a case whose effect lands late (a queued free attack) sets `settle`
        _settle(state["since"], quiet=q, cap=max(wait, 1.5, q + 4))
    elif state["mode"] == "ai":
        _settle(state["since"], quiet=0.8, cap=3)
    else:
        timing.wait(max(0.0, min(wait, 30)))
    want = [e["summon"] for e in c.get("expect", []) if e.get("summon")]
    if want:  # a summon can arrive seconds after the case's own cast (a script casting the summon): wait for it
        need = max(sx.get("count", [1, 1])[0] for sx in want)
        pre = {x.get("guid") for x in (state["before"].get("_summons") or [])}
        t0 = time.time()
        while time.time() - t0 < 8 and need > 0:
            cur = lua("local o = {} for _, x in ipairs(BG3T.summons(BG3T.host())) do o[#o + 1] = x.guid end return o") or []
            if sum(1 for g in cur if g not in pre) >= need:
                timing.wait(0.5)  # its statuses land a moment later
                break
            timing.wait(0.4)
    after = lua("return BG3T.world()", timeout=30)
    events = lua(f"return BG3T.drain({state['since']})", timeout=30) or []
    before = state["before"]
    for k, v in after.items():  # aliases that appeared during the case (summon_as): their guid, no baseline
        if k not in before and isinstance(v, dict) and v.get("guid"):
            before[k] = {"guid": v["guid"]}
    mode = state["mode"]
    player = mode in ("player", "ui")  # both really cast: the engine charges the costs
    costs = None if player or not c.get("spell") else _use_costs(c["spell"])
    host = (before.get("host") or {}).get("guid")
    results = []

    def ent(snap, alias):
        return (snap or {}).get(alias) or {}

    def row(ok, text):
        results.append(("PASS" if ok is True else "FAIL" if ok is False else "SKIP", text))

    casts = [e for e in events if e.get("kind") == "CastedSpell" and e.get("who") == host]
    for e in c.get("expect", []):
        alias = e.get("target", "host")
        b, a = ent(before, alias), ent(after, alias)
        guid = b.get("guid")
        label = alias if alias != "host" else "you"
        if "dead" in e:
            row(a.get("dead") == e["dead"], f"{label} {'died' if e['dead'] else 'survived'} (dead={a.get('dead')})")
        if "hp_change" in e:
            lo, hi = e["hp_change"]
            d = (a.get("hp") or 0) - (b.get("hp") or 0)
            crit = not (lo <= d <= hi) and any(x.get("kind") == "Hit" and x.get("who") == guid and "Critical" in (x.get("flags") or [])
                                               for x in events)
            row(lo <= d <= hi, f"{label} HP change {d:+d} within [{lo}, {hi}] ({b.get('hp')} -> {a.get('hp')})"
                + (" - a CRITICAL hit landed (dice doubled): give the target the boost CriticalHit(AttackTarget,Success,Never)"
                   " in setup, or widen the range" if crit else "")
                + (" - the attack MISSED (no Hit recorded: a natural 1 misses whatever the bonus) - re-run"
                   if not (lo <= d <= hi) and d == 0 and any(x.get("kind") == "SpellOnTarget" and x.get("target") == guid for x in events)
                   and not any(x.get("kind") == "Hit" and x.get("who") == guid for x in events) else ""))
        if "max_hp_change" in e:
            d = (a.get("max_hp") or 0) - (b.get("max_hp") or 0)
            row(d == e["max_hp_change"], f"{label} max HP {b.get('max_hp')} -> {a.get('max_hp')} (change {d:+d}, expected {e['max_hp_change']:+d})")
        if "hp" in e:
            want = a.get("max_hp") if e["hp"] == "full" else e["hp"]
            row(a.get("hp") == want, f"{label} HP {a.get('hp')}/{a.get('max_hp')} == {e['hp']}")
        for s in e.get("status_present", []):
            row(s in (a.get("statuses") or []), f"{label} has {s}")
        for s in e.get("status_absent", []):
            row(s not in (a.get("statuses") or []), f"{label} doesn't have {s}")
        for s in e.get("status_applied", []):
            hit = any(x.get("kind") == "StatusApplied" and x.get("who") == guid and x.get("status") == s for x in events)
            row(hit, f"{s} applied to {label}")
        have_boosts = a.get("boosts")
        for bt in e.get("boosts_present", []):
            row(None if have_boosts is None else bt in have_boosts, f"{label} has an active {bt} boost"
                + (" (no boost snapshot)" if have_boosts is None else ""))
        for bt in e.get("boosts_absent", []):
            row(None if have_boosts is None else bt not in have_boosts, f"{label} has no active {bt} boost")
        for st in e.get("status_boosts", []):  # the status's own Boosts are live on the target (2026-11-29: a status landed
            # while its boost did the wrong thing - Feeblemind's Ability(Intelligence,1,20) is +1, not "set to 1")
            if st not in (a.get("statuses") or []):
                row(None, f"{label}: {st} is gone at the end of the run - its boosts can't be read")
                continue
            want = status_boost_types(store, active, st)
            if have_boosts is None:
                row(None, f"{label}: no boost snapshot for {st}")
            for bt in want:
                row(bt in (have_boosts or {}), f"{label}: {st} boost {bt} is active")
        if e.get("cast_count"):  # {spell (default the case's), by = alias, count = [lo, hi]}
            cc = e["cast_count"]
            sp = cc.get("spell", c.get("spell"))
            bg = ent(before, cc.get("by", "host")).get("guid") if cc.get("by", "host") != "host" else host
            n = sum(1 for x in events if x.get("kind") == "CastedSpell" and x.get("spell") == sp and x.get("who") == bg)
            lo, hi = cc.get("count", [1, 10 ** 6])
            row(lo <= n <= hi, f"{cc.get('by', 'host')} cast {sp} {n} times, expected [{lo}, {hi}]")
        if "amount" in e and e.get("resource"):
            # the pool's amount at the end (when the change happens before the "before" snapshot, e.g. at combat start)
            lvl = str(e.get("level", 0))
            av = ((a.get("resources") or {}).get(e["resource"]) or {}).get(lvl) or [0, 0]
            row(av[0] == e["amount"], f"{label} {e['resource']}[{lvl}] amount {av[0]:g} == {e['amount']}")
        if "max" in e and e.get("resource"):  # the pool's maximum at the end (uses a passive or level grants, e.g. Master of Runes)
            lvl = str(e.get("level", 0))
            av = ((a.get("resources") or {}).get(e["resource"]) or {}).get(lvl) or [0, 0]
            row(av[1] == e["max"], f"{label} {e['resource']}[{lvl}] max {av[1]:g} == {e['max']}")
        if "amount_change" in e or "max_change" in e:  # the character's pool before/after (not a spell's cost)
            lvl = str(e.get("level", 0))
            bv = ((b.get("resources") or {}).get(e["resource"]) or {}).get(lvl) or [0, 0]
            av = ((a.get("resources") or {}).get(e["resource"]) or {}).get(lvl) or [0, 0]
            if "amount_change" in e:
                want = e["amount_change"]; d = av[0] - bv[0]
                ok = (want[0] <= d <= want[1]) if isinstance(want, list) else d == want
                row(ok, f"{label} {e['resource']}[{lvl}] amount {bv[0]:g} -> {av[0]:g} (change {d:+g}, expected {want})")
            if "max_change" in e:
                d = av[1] - bv[1]
                row(d == e["max_change"], f"{label} {e['resource']}[{lvl}] max {bv[1]:g} -> {av[1]:g} (change {d:+g}, expected {e['max_change']:+})")
        for key in ("skill", "ability"):  # { skill = "Athletics", change = 2 } / { ability = "Strength", change = 1 }
            if e.get(key):
                plural = "abilities" if key == "ability" else "skills"
                bv = ((b.get(plural) or {}).get(e[key]))
                av = ((a.get(plural) or {}).get(e[key]))
                ok = bv is not None and av is not None and av - bv == e.get("change", 0)
                row(ok, f"{label} {e[key]} {bv} -> {av} (expected change {e.get('change', 0):+})")
        for key in ("temp_hp", "temp_hp_change"):  # Temporary Hit Points after the run / gained during it
            if key in e:
                lo, hi = e[key]
                v = (a.get("temp_hp") or 0) - ((b.get("temp_hp") or 0) if key == "temp_hp_change" else 0)
                row(lo <= v <= hi, f"{label} temporary HP {'change ' if key == 'temp_hp_change' else ''}{v} within [{lo}, {hi}] "
                    f"({b.get('temp_hp')} -> {a.get('temp_hp')})")
        if e.get("damage_count"):  # {count = [lo, hi], by = alias}: separate hits that damaged `target`
            dc = e["damage_count"]
            src = ent(before, dc["by"]).get("guid") if dc.get("by") and dc["by"] != "host" else (host if dc.get("by") == "host" else None)
            dmg = [x for x in events if x.get("kind") == "Damage" and x.get("who") == guid and (src is None or x.get("by") == src)
                   and (x.get("amount") or 0) > 0]
            # damage from a status (OnApply/OnTick functors) raises no AttackedBy, so no Damage event - only a Hit
            # (Faithful Hound's bite, 2026-10-03): count Hits with an amount that no Damage event matches in time
            hits_ = [x for x in events if x.get("kind") == "Hit" and x.get("who") == guid and (src is None or x.get("by") == src)
                     and (x.get("amount") or 0) > 0
                     and not any(abs((d.get("ms") or 0) - (x.get("ms") or 0)) < 150 for d in dmg)]
            n = len(dmg) + len(hits_)
            lo, hi = dc.get("count", [1, 10 ** 6])
            row(lo <= n <= hi, f"{label} damaged {n} times{' by ' + dc['by'] if dc.get('by') else ''}, expected [{lo}, {hi}]")
        if "moved" in e:  # [lo, hi] metres between the target's position before and after (pushes, pulls, teleports)
            lo, hi = e["moved"]
            p0, p1 = b.get("pos"), a.get("pos")
            if p0 and p1:
                dm = math.dist(p0, p1)
                row(lo <= dm <= hi, f"{label} moved {dm:.1f} m, expected [{lo}, {hi}]")
            else:
                row(False, f"{label} position unknown (before {p0}, after {p1})")
        if e.get("summon"):  # {stats = "X" (or template = substring), count = [lo, hi], ac, max_hp, level,
            #                  status_present = [...], passives = [...], spells = [...]}: creatures the host summoned
            sx = e["summon"]
            pre = {x.get("guid") for x in (before.get("_summons") or [])}
            new = [x for x in (after.get("_summons") or []) if x.get("guid") not in pre
                   and (not sx.get("stats") or x.get("stats") == sx["stats"])
                   and (not sx.get("template") or sx["template"] in (x.get("template") or ""))]
            what = sx.get("stats") or sx.get("template") or "a creature"
            lo, hi = sx.get("count", [1, 1])
            row(lo <= len(new) <= hi, f"summoned {len(new)} x {what}, expected [{lo}, {hi}]"
                + ("" if new or not after.get("_summons") else " (summons now: " + ", ".join(
                    str(x.get("stats")) for x in after["_summons"]) + ")"))
            for x in new[:1]:
                for k in ("ac", "max_hp", "level"):
                    if k in sx:
                        row(x.get(k) == sx[k], f"{what} {k} {x.get(k)} == {sx[k]}")
                for k in ("status_present", "passives", "spells"):
                    have = x.get("statuses" if k == "status_present" else k) or []
                    for v in sx.get(k, []):
                        row(v in have, f"{what} has {v}")
        if e.get("log"):  # a log line written during the case (Lua-driven features): substring or /regex/
            pat = e["log"]
            text = ""
            if state.get("log_at"):
                try:
                    text = se._read_from(state["log_at"][0], state["log_at"][1])
                except OSError:
                    text = ""
            hit = re.search(pat[1:-1], text) if pat.startswith("/") and pat.endswith("/") else (pat in text)
            row(bool(hit), f"log line {pat!r} written during the case")
        if e.get("hits"):  # {by = alias, flag = "AttackAdvantage", count = [lo, hi], absent = false}: hits on `target`
            hx = e["hits"]
            src = host if hx.get("by") == "host" else (ent(before, hx["by"]).get("guid") if hx.get("by") else None)
            hl = [x for x in events if x.get("kind") == "Hit" and x.get("who") == guid and (src is None or x.get("by") == src)]
            fl = hx.get("flag")
            with_flag = [x for x in hl if not fl or fl in (x.get("flags") or [])]
            lo, hi = hx.get("count", [1, 10 ** 6])
            n = len(hl) - len(with_flag) if hx.get("absent") else len(with_flag)
            what = (f"without {fl}" if hx.get("absent") else f"with {fl}") if fl else ""
            row(lo <= n <= hi, f"{label}: {n} hit(s){' by ' + hx['by'] if hx.get('by') else ''} {what}, expected [{lo}, {hi}] "
                               f"(flags seen: {sorted({f for x in hl for f in (x.get('flags') or [])})})")
        if e.get("cast_only"):  # alias: every spell that spawn cast during the run was the case's spell (or ai_keep)
            bg = ent(before, e["cast_only"]).get("guid")
            allowed = {c.get("spell")} | set(c.get("ai_keep", []))
            # reactions the engine triggers (opportunity attacks) aren't the AI's choice
            other = sorted({x.get("spell") for x in events if x.get("kind") == "CastedSpell" and x.get("who") == bg
                            and "OpportunityAttack" not in str(x.get("spell"))} - allowed)
            row(not other, f"{e['cast_only']} cast only {', '.join(sorted(allowed))}" + (f" (also cast: {', '.join(other)})" if other else ""))
        if e.get("saves"):  # {ability, by = alias (source), n = [lo, hi], failed = [lo, hi]} for `target`
            sv = e["saves"]
            src = ent(before, sv["by"]).get("guid") if sv.get("by") and sv["by"] != "host" else (host if sv.get("by") == "host" else None)
            rows_ = [x for x in events if x.get("kind") == "Save" and x.get("who") == guid
                     and (not sv.get("ability") or x.get("ability") == sv["ability"]) and (src is None or x.get("by") == src)
                     and (not sv.get("spell_only") or x.get("spellcast"))]
            nf = sum(1 for x in rows_ if not x.get("saved"))
            if "min_total" in sv:  # exact per-roll floor check: every save's total is at least min_total
                low = [x for x in rows_ if x.get("total", 0) < sv["min_total"]]
                row(not low and rows_ != [], f"{label}: every {sv.get('ability', '')} save total >= {sv['min_total']}"
                    + (f" - below: {', '.join(str(x.get('natural')) + '->' + str(x.get('total')) for x in low)}" if low else f" ({len(rows_)} saves)"))
            lo, hi = sv.get("n", [1, 10 ** 6]); flo, fhi = sv.get("failed", [0, 10 ** 6])
            detail = ", ".join(f"{x.get('natural')}->{x.get('total')} vs {x.get('dc')}{'' if x.get('spellcast') else ' (not a spell roll)'}" for x in rows_[:10])
            if "disadvantage" in sv:  # every matching save rolled with (or without) Disadvantage
                bad = [x for x in rows_ if bool(x.get("disadvantage")) != bool(sv["disadvantage"])]
                row(not bad and rows_ != [], f"{label}: {len(rows_) - len(bad)}/{len(rows_)} saves with Disadvantage={sv['disadvantage']}")
            if sv.get("effect_status"):  # save events show the dice BEFORE interrupts: count what actually landed
                landed = sum(1 for x in events if x.get("kind") == "StatusApplied" and x.get("who") == guid and x.get("status") == sv["effect_status"])
                row(landed <= nf and (landed == 0 if sv.get("rescued") else True) and nf - landed >= sv.get("rescued_min", 0),
                    f"{label}: {sv['effect_status']} landed {landed} times for {nf} failed rolls (rescued by interrupts: {nf - landed})")
            row(lo <= len(rows_) <= hi and flo <= nf <= fhi,
                f"{label}: {len(rows_)} {sv.get('ability', '')} saves{' vs ' + sv['by'] if sv.get('by') else ''}, {nf} failed "
                f"(expected n [{lo}, {hi}], failed [{flo}, {fhi}]) [{detail}]")
        if e.get("interrupt_used"):  # {name, count = [lo, hi]}: also reports how often it was considered
            iu = e["interrupt_used"]
            used = sum(1 for x in events if x.get("kind") == "InterruptUsed" and x.get("interrupt") == iu["name"])
            seen = sum(1 for x in events if x.get("kind") == "InterruptConsidered" and x.get("interrupt") == iu["name"])
            lo, hi = iu.get("count", [1, 10 ** 6])
            row(lo <= used <= hi, f"{iu['name']} used {used} times, expected [{lo}, {hi}] (considered {seen} times)")
        if e.get("status_applied_count"):  # {status, count = [lo, hi]}: how many times it landed during the run
            sc = e["status_applied_count"]
            n = sum(1 for x in events if x.get("kind") == "StatusApplied" and x.get("who") == guid and x.get("status") == sc["status"])
            lo, hi = sc.get("count", [1, 10 ** 6])
            row(lo <= n <= hi, f"{sc['status']} applied to {label} {n} times, expected [{lo}, {hi}]")
        if e.get("status_applied_any"):
            seen = sorted({x.get("status") for x in events if x.get("kind") == "StatusApplied" and x.get("who") == guid} & set(e["status_applied_any"]))
            row(bool(seen), f"any of {', '.join(e['status_applied_any'])} applied to {label}" + (f" (got {', '.join(seen)})" if seen else ""))
        for s in e.get("status_removed", []):
            was = s in (b.get("statuses") or [])
            row(was and s not in (a.get("statuses") or []), f"{s} removed from {label}" + ("" if was else " (it wasn't present before!)"))
        if "resource" in e and "amount_change" not in e and "max_change" not in e and "amount" not in e and "max" not in e:  # spell-cost check
            lvl = str(e.get("level", 0))
            bv = ((b.get("resources") or {}).get(e["resource"]) or {}).get(lvl)
            av = ((a.get("resources") or {}).get(e["resource"]) or {}).get(lvl)
            if not player:
                want = -e.get("change", -1)
                charged = sum(a_ for n_, lv_, a_ in (costs or []) if _cost_matches(n_, e["resource"]) and str(lv_) == lvl)
                has = want <= 0 or (bv is not None and bv[0] >= want)  # an x0 (free) cost needs none of it
                row(charged == want and has, f"[data] {c.get('spell')} UseCosts charge {e['resource']}[{lvl}] x{charged:g} "
                    f"(expected x{want}); you had {bv[0] if bv else 'none'}{'' if has else ' - not enough to cast'}")
            elif bv is None or av is None:
                row(False, f"{label} has no {e['resource']}[{lvl}] resource")
            else:
                d = av[0] - bv[0]
                row(d == e.get("change", -1), f"{e['resource']}[{lvl}] {bv[0]:g} -> {av[0]:g} (change {d:+g}, expected {e.get('change', -1):+d})")
        if e.get("cast"):
            spell = c.get("spell") if e["cast"] is True else e["cast"]
            # an upcast is cast as its own entry, <spell>_<slot level> (Projectile_MagicMissile_2: a real hotbar upcast, 2026-10-29)
            hit = [x.get("spell") for x in casts if x.get("spell") == spell or re.fullmatch(re.escape(spell) + r"_\d", x.get("spell") or "")]
            row(bool(hit), f"cast event for {spell} from you" + (f" (as {hit[0]})" if hit and hit[0] != spell else "")
                + ("" if casts else " (no cast seen)"))
        if e.get("acted_first"):
            ft = state.get("first_turn")
            row(bool(ft) and ft.get("who") == host, f"you acted first in initiative" + ("" if ft else " (no turn recorded)"))
        if e.get("consecutive_turns") or e.get("took_turn"):
            # turns started after the case's cast, in order (aliases; None = an untracked creature)
            i0 = next((i for i, x in enumerate(events) if x.get("kind") == "CastedSpell" and x.get("who") == host
                       and x.get("spell") == c.get("spell")), None)
            # creatures' turns only: one started while incapacitated is skipped by the engine; items' turns are scenery
            seq = [x.get("tracked") or f"other:{x.get('name') or x.get('who')}" for x in events[(i0 or 0):]
                   if x.get("kind") == "TurnStarted" and not x.get("incap") and not x.get("item")]
            if e.get("consecutive_turns"):
                n = 0
                while n < len(seq) and seq[n] == e["consecutive_turns"]:
                    n += 1
                lo, hi = e.get("count", [1, 10 ** 6])
                row(i0 is not None and lo <= n <= hi, f"{e['consecutive_turns']} took {n} turns in a row after the cast, "
                    f"expected [{lo}, {hi}] (order: {seq[:12]})")
            if e.get("took_turn"):
                row(e["took_turn"] in seq, f"{e['took_turn']} took a turn after the cast")
        if e.get("damage_type"):
            hits = [x for x in events if x.get("kind") == "Damage" and x.get("who") == guid]
            row(any(x.get("type") == e["damage_type"] for x in hits), f"{label} took {e['damage_type']} damage (seen: {sorted({x.get('type') for x in hits}) or 'none'})")
        if e.get("damage_type_absent"):  # e.g. an extra-damage rider that must follow the weapon's type (#90)
            hits = [x for x in events if x.get("kind") == "Damage" and x.get("who") == guid]
            row(hits and not any(x.get("type") == e["damage_type_absent"] for x in hits),
                f"{label} took no {e['damage_type_absent']} damage (seen: {sorted({x.get('type') for x in hits}) or 'none'})")
    if any("roll" in e for e in c.get("expect", [])):
        tallies = lua("return BG3T.rolls", timeout=30) or {}
        for e in c.get("expect", []):
            if "roll" in e:
                t_ = tallies.get(e["roll"]) or {}
                lo, hi = e.get("pass", [0, 10 ** 6])
                got, n = t_.get("pass", 0), t_.get("n", 0)
                done = got + t_.get("fail", 0)
                row(lo <= got <= hi and done == n, f"roll {e['roll']}: {got}/{n} passed, expected [{lo}, {hi}]"
                    + ("" if done == n else f" (only {done} results came back)"))
    safety = [x for x in events if x.get("kind") == "SAFETY"]
    where = " in real combat (initiative)" if state["combat"] else " out of combat"
    if mode == "ui":
        fid = "UI cast (hotbar + real clicks)" + where
    elif player:
        fid = "player cast" + where
    elif mode == "ai":
        fid = f"AI cast by {c.get('caster')} on its own turns - real rolls and interrupts"
    elif mode == "auto":
        fid = "scripted cast" + where + "; costs checked against the loaded UseCosts, not charged"
    else:
        fid = "SCRIPTED cast - " + ("saves rolled for real" if c.get("real_rolls") else "effects only, saves not rolled")
    npass = sum(1 for r in results if r[0] == "PASS")
    nfail = sum(1 for r in results if r[0] == "FAIL")
    verdict = "FAIL" if nfail else ("PASS" if npass else "NO CHECKS")
    if safety:
        verdict = "ABORTED (safety watch)" if not nfail else verdict
    lines = [f"{c['id']}: {verdict}  [{fid}]", f"  {c.get('title', '')}"]
    lines += [f"  {s} {t}" for s, t in results]
    if safety:
        lines.append(f"  SAFETY: party HP fell below {lua('return BG3T.safety.floor')}% - spawns killed, you were healed")
    if player and not casts and c.get("spell"):
        lines.append("  note: no cast from you was recorded - did the spell go off?")
    ev = [f"{x['kind']}" + (f" {x.get('spell') or x.get('status') or x.get('type') or ''}" if x['kind'] != 'TurnStarted' else f" {x.get('tracked') or 'other'}")
          + (f" {x.get('amount')}" if x.get('amount') else "") for x in events][:30]
    if ev:
        lines.append("  events: " + ", ".join(ev))
    if cleanup:
        # statuses the test run left on you (e.g. a scripted Mage Armour) must not end up in a save
        pre = state.get("pre_statuses") or ent(before, "host").get("statuses") or []
        # never strip downed/dying states: removing DOWNED leaves the host alive at 0 HP with no way back (2026-10-02)
        gained = [x for x in (ent(after, "host").get("statuses") or []) if x not in pre
                  and "DOWNED" not in x and "DYING" not in x and x not in ("UNCONSCIOUS", "KNOCKED_OUT")]
        if gained:
            lua("local h=BG3T.host(); " + " ".join(f"pcall(Osi.RemoveStatus,h,{se._lua_string(x)});" for x in gained) + " return true")
            lines.append(f"  removed from you: {', '.join(gained)}")
        rep = lua("return BG3T.cleanup()")
        # back on your feet: a run that downed the host (e.g. a Last Stand test) ends with them up at full HP
        lua("return BG3T.revive(BG3T.host())")
        lines.append(f"  cleanup: {rep.get('spawns', 0)} spawns, {rep.get('grants', 0)} boosts, {rep.get('statuses', 0)} statuses, {rep.get('passives', 0)} passives, {rep.get('cooldowns', 0)} cooldowns"
                     + (f", {rep['summons']} summons" if rep.get('summons') else "") + " removed")
        try:
            os.remove(STATE_FILE)
        except OSError:
            pass
    return "\n".join(lines)


def _use_costs(spell):
    """[(resource, level, amount)] from the spell's UseCosts as the running game loaded them."""
    raw = lua(f"local s=Ext.Stats.Get({se._lua_string(spell)}); return s and tostring(s.UseCosts) or ''") or ""
    out = []
    for part in filter(None, (p.strip() for p in raw.split(";"))):
        f = part.split(":")
        if f[0] == "SpellSlotsGroup" and len(f) >= 4:   # SpellSlotsGroup:group:amount:level
            out.append(("SpellSlotsGroup", int(f[3]), float(f[2])))
        elif len(f) >= 2:                               # Name:amount[:level]
            out.append((f[0], int(f[2]) if len(f) > 2 else 0, float(f[1])))
    return out


def _cost_matches(cost_name, resource):
    # SpellSlotsGroup is paid from SpellSlot or WarlockSpellSlot of that level
    return cost_name == resource or (cost_name == "SpellSlotsGroup" and resource in ("SpellSlot", "WarlockSpellSlot"))


def run_console(c):
    """A mod's own test command (e.g. '!apofeature X'): pass when `expect_log` appears in its output."""
    lines = se.command(c["console"], wait=float(c.get("wait", 8)))
    text = "\n".join(lines)
    ok = c["expect_log"] in text
    bad = c.get("fail_log") and c["fail_log"] in text
    verdict = "PASS" if ok and not bad else "FAIL"
    tail = [l for l in lines if l.strip() and "Switching to" not in l][-6:]
    return f"{c['id']}: {verdict}  [mod console command: {c['console']}]\n  {c.get('title', '')}\n" + "\n".join(f"  | {l}" for l in tail)


_UI_UNDO = []   # spellbook changes a ui case made while staging, undone once the fight is over


def _restore_ui():
    if not _UI_UNDO:
        return
    from . import uicast
    for _ in range(40):   # preparing is refused in combat: wait for the cleanup to end it
        if lua("return Osi.IsInCombat(Osi.GetHostCharacter())") != 1:
            break
        timing.wait(0.25)
    uicast.restore(list(_UI_UNDO))
    _UI_UNDO.clear()


def run(store, active, layer, case_id, wait=4.0):
    """Stage + (scripted) cast + verify in one go for auto/script cases; console cases run their command.
    `retries` re-runs a failed case (for save-based effects the target can resist)."""
    c = find_case(layer, case_id)
    if c.get("console"):
        return run_console(c)
    if c.get("mode", "auto") == "player":
        raise ValueError(f"{case_id} is a player-mode case: use bg3_test_stage, cast from the hotbar, then bg3_test_verify")
    out = ""
    for attempt in range(1 + int(c.get("retries", 0))):
        r = stage(store, active, layer, case_id)
        if not r["ok"]:
            if "blockers" in r:
                _restore_ui()
                return f"{case_id}: NOT RUN - " + "; ".join(r["blockers"])
            rep = cleanup()   # failed mid-case (e.g. a ui cast that couldn't aim): don't leave the fight running
            _restore_ui()
            return f"{case_id}: FAIL - {r.get('error')}\n  " + "\n  ".join(r.get("notes", [])) + f"\n  cleanup: {rep}"
        out = verify(store, active, cleanup=True, wait=wait)
        _restore_ui()
        if ": PASS" in out.split("\n")[0]:
            return out + (f"\n  (passed on attempt {attempt + 1})" if attempt else "")
    return out


def spell_handle(store, active, spell):
    """A spell's DisplayName handle ("hsp...", without ";version"), as the level-up screen's view model names it."""
    r = store.resolve(spell, active)
    v = ((r or {}).get("fields", {}).get("DisplayName") or ("",))[0]
    return v.split(";")[0] if v else None


def subclass_ui_name(store, active, cls, sub):
    """The level-up screen's IDString for a build's subclass. Builds and cases name subclasses by progression table
    (AberrantSorcery, ScionThree, NobleGenies), the screen by ClassDescription (Aberrant, DeadThree, NobleGenie); names clash
    across classes (Barbarian's WildMagicPath), so match the ClassDescription whose parent is `cls` and whose table is `sub`."""
    tables = {t for (t,) in store.db.execute("SELECT DISTINCT table_uuid FROM prog WHERE name=?", [sub])}
    parent = None
    rows = store.db.execute("SELECT uuid, name, attrs FROM staticdata WHERE kind='ClassDescription'").fetchall()
    for u, n, at in rows:
        if n == cls and not json.loads(at).get("ParentGuid"):
            parent = u
    hits = [n for u, n, at in rows if json.loads(at).get("ProgressionTableUUID") in tables
            and (parent is None or json.loads(at).get("ParentGuid") == parent)]
    return hits[0] if hits else sub


def checkpoint_every():
    """A build saves "<build id> L<n>" every N levels, so a re-test can start near the level it needs (timing setting
    build.checkpoint_every, default 5; 0 = no checkpoints)."""
    return int(timing.get("build.checkpoint_every"))


class _Log(list):
    """The report lines, also handed to `progress` as they come (the background log shows a build while it runs)."""
    def __init__(self, progress=None):
        super().__init__()
        self.progress = progress

    def append(self, x):
        super().append(x)
        if self.progress:
            self.progress(x)

    def extend(self, xs):
        for x in xs:
            self.append(x)
        return self

    __iadd__ = extend


# Extra checkpoint levels besides every checkpoint_every(): 18, the last level before the capstones (19 Epic Boon, 20), so a
# change to levels 19-20 re-tests two levels instead of five (added 2026-10-06).
EXTRA_CHECKPOINTS = (18,)


def is_checkpoint(level):
    ce = checkpoint_every()
    return bool(ce) and (level % ce == 0 or level in EXTRA_CHECKPOINTS)


def checkpoint_name(build_id, level):
    return f"{build_id} L{level}"


def _offer_lists(store, active, tables, L):
    """{(screen key, i): (list uuid, selector id, list name)} for the level's SelectSpells, in the order the level-up screen
    lists them: NotSubSpellSelectors from the class table, SubSpellSelectors from the subclass table (1-based)."""
    out = {}
    for key, table in (("NotSubSpellSelectors", tables.get("class")), ("SubSpellSelectors", tables.get("sub"))):
        if not table:
            continue
        i = 0
        for a in _level_nodes(store, active, table, L):
            for args in re.findall(r"SelectSpells\(([^)]*)\)", a.get("Selectors") or ""):
                p = [x.strip() for x in args.split(",")]
                i += 1
                row = store.spell_list(p[0], active)   # (node, uuid, name, source, attrs) or None
                name = row[2] if row else None
                out[(key, i)] = (p[0], p[3] if len(p) > 3 and p[3] else None, name)
    return out


def _level_nodes(store, active, table, L):
    """The attrs of a progression table's nodes at level L (first-class nodes; exact duplicates counted once)."""
    out, seen = [], set()
    for lvl, _n, _t, _src, a in store.progression(table, active):
        if lvl != L or str(a.get("IsMulticlass", "")).lower() == "true":
            continue
        sig = json.dumps({k: v for k, v in a.items() if k != "UUID"}, sort_keys=True)
        if sig not in seen:
            seen.add(sig)
            out.append(a)
    return out


def _selectors(nodes):
    return [(k, [x.strip() for x in args.split(",")]) for a in nodes for k, args in re.findall(r"(\w+)\(([^)]*)\)", a.get("Selectors") or "")]


def screen_vs_data(store, active, tables, L, screen):
    """The level-up screen's choice rows against the level's progression selectors: one passive choice per SelectPassives with
    its pick count, one spell choice per SelectSpells, the feat row exactly where a node has AllowImprovement. tables: {"class":
    uuid, "sub": uuid or None}. The rules lint (bg3_lint_rules) ties the selectors to the books; this ties the screen to them."""
    if not screen:
        return ["WARN level-up screen choices not read (view model didn't answer)"]
    bad, feat = [], False
    for side, table in tables.items():
        if not table:
            continue
        nodes = _level_nodes(store, active, table, L)
        feat |= any(str(a.get("AllowImprovement", "")).lower() == "true" for a in nodes)
        sel = _selectors(nodes)
        # ReplacePassives (base Swarmkeeper 4-12: swap the swarm) shows as a passive choice row like SelectPassives (seen 2026-10-06)
        want_p = sorted(int(float(a[1] or 0)) for k, a in sel if k in ("SelectPassives", "ReplacePassives"))
        # a replace-only pick (SelectSpells(list,0,1): Bard 6) shows no spell row (seen 2026-10-06), so it may be absent
        want_s = sum(1 for k, a in sel if k == "SelectSpells" and int(float(a[1] or 0)) > 0)
        want_s_max = sum(1 for k, a in sel if k == "SelectSpells")
        got = screen.get(side) or {}
        got_p = sorted(int(x) for x in got.get("passives") or [])
        got_s = len(got.get("spells") or [])
        label = "subclass" if side == "sub" else "class"
        if got_p != want_p:
            bad.append(f"FAIL screen: {label} passive choices pick {got_p}, the level's selectors give {want_p}")
        if not want_s <= got_s <= want_s_max:
            bad.append(f"FAIL screen: {got_s} {label} spell choice(s), the level's selectors give "
                       f"{want_s}{'' if want_s == want_s_max else f'-{want_s_max}'}")
        empty = [n for n in got.get("spells") or [] if not n]
        if empty:
            bad.append(f"FAIL screen: a {label} spell choice offers no spells")
    if bool(screen.get("feat")) != feat:
        bad.append(f"FAIL screen: feat row {'shown' if screen.get('feat') else 'missing'}, the level's nodes "
                   f"{'allow' if feat else 'have no'} AllowImprovement")
    return bad


def _list_passives(store, active, uuid):
    """A passive list as the game loads it: its own passives plus every list merged into it (MergedInto, transitively) -
    dnd55e's Warlock invocation lists are cumulative this way ("invocations 12" holds only Devouring Blade on file)."""
    w, p = store._where(active)
    latest = {}
    for u, at in store.db.execute(f"SELECT uuid, attrs FROM lists WHERE {w} ORDER BY rank", p):
        latest[u] = json.loads(at)
    out, todo, seen = [], [uuid], {uuid}
    while todo:
        tgt = todo.pop()
        out += [x for x in re.split(r"[;,]", (latest.get(tgt) or {}).get("Passives", "")) if x]
        for u, at in latest.items():
            if at.get("MergedInto") == tgt and u not in seen:
                seen.add(u)
                todo.append(u)
    return out


def story_passives(active):
    """Passives a layer's own Osiris goals add to the party (AddPassive in Story/RawFiles/Goals), at any time - e.g. dnd55e 4.16
    re-adds MulticlassSpellSlotFix after every level-up, which no progression node explains (2026-12-28)."""
    out = set()
    for layer in active:
        for f in glob.glob(os.path.join(sources.CACHE, "mods", str(layer), "Mods", "*", "Story", "RawFiles", "Goals", "*.txt")):
            with open(f, encoding="utf-8", errors="replace") as fh:
                out.update(re.findall(r'\bAddPassive\([^,)]*,\s*"([^"]+)"', fh.read()))
    return out


def passive_delta(store, active, before, after, tables, L, char_level, races, extra_ok=(), statuses=()):
    """Passives gained and lost in one level-up, against what the level grants: a gained passive must be added by a class /
    subclass node at L or a race node at the character level, or come from a choice on this level's screen (a SelectPassives list,
    a feat when the level allows one); a lost one must be removed by a node (2026-10-06: the user saw level-ups no test would flag -
    level_check only confirms what the data adds is there, never that nothing else came with it). A passive an active status
    grants (StatusData Passives, e.g. base HUNTERSMARK_TECHNICAL_BEE -> HuntersMark_Swarmkeeper_Bee, Swarmkeeper 3) is explained
    by that status; statuses = the host's status ids after the level-up."""
    gained, lost = set(after) - set(before), set(before) - set(after)
    added, removed, chosen, feat = set(), set(), set(), False
    nodes = [a for t in tables.values() if t for a in _level_nodes(store, active, t, L)]
    nodes += [a for r in races or [] for a in _level_nodes(store, active, r["table"], char_level)]
    for a in nodes:
        added.update(p for p in (a.get("PassivesAdded") or "").split(";") if p)
        removed.update(p for p in (a.get("PassivesRemoved") or "").split(";") if p)
        feat |= str(a.get("AllowImprovement", "")).lower() == "true"
    for k, a in _selectors(nodes):
        if k in ("SelectPassives", "ReplacePassives"):
            chosen.update(_list_passives(store, active, a[0]))
        if k == "ReplacePassives":  # the swapped-out pick is lost
            removed.update(_list_passives(store, active, a[0]))
    if feat:
        w, p = store._where(active)
        for (at,) in store.db.execute(f"SELECT attrs FROM staticdata WHERE kind='Feat' AND {w}", p):
            chosen.update(x for x in (json.loads(at).get("PassivesAdded") or "").split(";") if x)
    for st in set(statuses or ()):
        r = store.resolve(st, active)
        if r and r.get("type") == "StatusData":
            chosen.update(x.strip() for x in str((r["fields"].get("Passives") or ("",))[0]).split(";") if x.strip())
    from .rulescheck import TECHNICAL
    bad = []
    for x in sorted(gained - added - chosen):
        if TECHNICAL.match(x) or any(fnmatch.fnmatch(x, pat) for pat in extra_ok):
            continue
        bad.append(f"FAIL gained passive {x}: no class/subclass/race node at this level adds it and no choice offered it")
    for x in sorted(lost - removed):
        if not any(fnmatch.fnmatch(x, pat) for pat in extra_ok):
            bad.append(f"FAIL lost passive {x}: no node at this level removes it")
    return bad


def _newest_harness_folder(title):
    """The newest harness save folder (<test_leader>-<id>__<title>) with exactly this title, by file time (save fixes keep it)."""
    _, g = game_cfg()
    root, leader = g["savegames"], g["test_leader"]
    best = None
    for d in os.listdir(root):
        if d.startswith(leader + "-") and d.split("__", 1)[-1].lower() == title.lower():
            lsv = [f for f in os.listdir(os.path.join(root, d)) if f.endswith(".lsv")]
            if lsv:
                t = os.path.getmtime(os.path.join(root, d, lsv[0]))
                if not best or t > best[0]:
                    best = (t, d)
    return best[1] if best else None


def load_harness_save(title, log=None):
    """gameui.load_save for a harness save, newest of its title - with its mod list made current first. A save made before a mod
    update raises a Mod Verification box with a version section, which the box gate rightly refuses (every 2026-10-06 checkpoint
    after the dnd55e update, 2026-10-13); syncing a HARNESS save's mod list is safe but needs the game closed, so: close, sync,
    relaunch into it through the guarded restart. Returns (seconds, host level) or (None, reason)."""
    from . import gameui, saves, sources
    log = log if log is not None else []
    folder = _newest_harness_folder(title)
    if not folder:
        return None, f"no harness save titled {title!r}"
    # a save made before a mod update raises a box with a version section; the box gate accepts it for a harness save (safety.
    # HARNESS_SECTIONS, 2026-10-13), so load it directly. Only if that fails does the old close / sync / relaunch run.
    res = gameui.load_save(name=title, newest=True)
    if res[0] is not None:
        return res
    cfg = sources.load_config()
    try:
        plan = saves.fix_mods(cfg, folder, (), True, False)
    except Exception as e:  # noqa: BLE001
        plan = f"couldn't read its mod list ({e})"
    serious = [l for l in plan.splitlines()[1:] if re.search(r": (Folder|Version64) ", l)]
    if not serious:
        return res
    log.append(f"{title}: mod list out of date - closing the game to sync it:\n    " + "\n    ".join(plan.splitlines()[1:-1]))
    _restart(None, launch=False)
    log.append("    " + saves.fix_mods(cfg, folder, (), True, True).splitlines()[-1])
    out = restart(None, True, 480, title)
    lv = gameui.host_level()
    if lv is None or f"main menu: loaded {title!r}" not in out:
        return None, "relaunch after the sync didn't load it:\n" + out
    return 0.0, lv


def run_build(store, active, layer, build_id, to_level=None, wait=4.0, start_level=None, progress=None):
    """Level the host through a build's plan with the automatic level-up driver - its subclass and the spells its tests need -
    validating every level (level +1, subclass, wanted spells, level_check) and running that level's automated tests. Starts at
    the host's current level (load the build's start save first). Stops at the first failure. Returns the report text.
    Every checkpoint_every()-th level is saved as "<build id> L<n>". start_level: the first level to (re)take - the newest checkpoint
    below it is loaded instead of the start save (only valid if nothing at or below that checkpoint changed since it was made)."""
    from . import gameui
    b = find_build(layer, build_id)
    lo, hi = b["levels"]
    hi = min(hi, to_level or hi)
    ch = {}
    plan(store, active, layer, build_id, write=False, choices=ch)
    lv = gameui.host_level()
    if lv is None:
        return "no host level (is a game loaded?)"
    parent = find_build(layer, b["from"]) if b.get("from") else None
    cl = gameui.class_levels() or {}
    resumed = None
    notes_ = []                         # save loads (a stale save synced, a checkpoint that didn't load) - head the build's report
    if start_level:
        for k in sorted((k for k in range(max(lo, 1), start_level) if is_checkpoint(k)), reverse=True):
            if lv == k and cl == {b["class"]: k}:
                resumed = f"host already at checkpoint level {k}"
                break
            tt, info = load_harness_save(checkpoint_name(build_id, k), notes_)
            if tt is None:
                notes_.append(f"checkpoint {checkpoint_name(build_id, k)!r} not loaded: {info}")
            if tt is not None:
                lv, cl = info, gameui.class_levels() or {}
                if lv != k or cl.get(b["class"]) != k:
                    return f"loaded checkpoint {checkpoint_name(build_id, k)!r} but the host is {cl} level {lv}"
                resumed = f"loaded checkpoint {checkpoint_name(build_id, k)!r}"
                break
    # reload the start save unless the host is exactly where this build starts (same class, level lo - 1): a previous build of
    # the same class leaves a level 20 character behind (that skipped whole builds once)
    if resumed:
        pass
    elif parent and parent.get("save_as") and (lv != lo - 1 or cl != {b["class"]: lo - 1}):
        # not this build's character: load its start save by name (made with bg3_new_character)
        t, info = load_harness_save(parent["save_as"], notes_)
        if t is None:
            return "\n".join(notes_ + [f"host is {cl} level {lv}; couldn't load the start save {parent['save_as']!r}: {info}"])
        lv, cl = info, gameui.class_levels() or {}
        if lv != lo - 1 or cl != {b["class"]: lo - 1}:  # a wrong save once passed as "level 20 -> 20" (2026-10-05)
            return f"loaded the start save {parent['save_as']!r} but the host is {cl} level {lv}, not {b['class']} {lo - 1}"
    if lv < lo - 1:
        return f"host is level {lv}; build {build_id} starts at level {lo} - load its start save first"
    cases_by_level = {}
    for c in assign_cases(load_cases(layer), load_builds(layer)).get(build_id, []):
        cases_by_level.setdefault(c.get("level"), []).append(c)
    out = _Log(progress)
    out.extend(notes_)               # extend, not +=: list.__iadd__ skips _Log.append (the live progress log)
    out.append(f"build {build_id}: level {lv} -> {hi}" + (f" ({resumed})" if resumed else ""))
    t_all = time.time()
    st_prev = None
    for L in range(lv + 1, hi + 1):
        if st_prev is None:
            st_prev = host_state()
        g = grant_levels(store, active, 1, st_prev)
        if not g.get("granted") and g.get("level", 0) >= L:
            out.append(f"L{L}: already reached")
            st_prev = None
            continue
        time.sleep(timing.get("build.pre_levelup_s"))  # was 3 s; the level-up screen opener waits for the screen itself
        if lua("return Osi.IsInCombat(Osi.GetHostCharacter())") == 1 and end_combat()["in_combat"]:
            out.append(f"L{L}: host is in combat - a level-up can't open; stopping")
            break
        want = ch.get(L, {})
        spells = {sp: spell_handle(store, active, sp) for sp in want.get("spells", [])}
        sub = want.get("subclass") if b.get("subclass") else None
        # Oathbreaker is never offered on the level-up screen: pick the build's `oathbreaker_from` oath, then switch through the
        # game's own Oathbreaker respec (what breaking an oath leads to) before this level's checks
        via = b.get("oathbreaker_from") if sub == "Oathbreaker" else None
        p_before = st_prev["passives"]
        r = gameui.levelup_auto(subclass=subclass_ui_name(store, active, b["class"], via or sub) if sub else None, spells=spells or None)
        if not r.get("ok"):
            out.append(f"L{L}: LEVEL-UP FAILED - {r.get('error')} | {r.get('log')}")
            break
        if via:
            ok, msg = gameui.respec_oathbreaker()
            r.setdefault("log", []).append(f"subclass Oathbreaker (via {via} + Oathbreaker respec): {msg}")
            if not ok:
                out.append(f"L{L}: OATHBREAKER RESPEC FAILED - {msg}")
                break
        st1 = host_state()  # one snapshot per level: level_check, the passive delta, and the next level's "before"
        st_prev = st1
        chk = level_check(store, active, st1)
        bad = [l.strip() for l in chk.splitlines() if l.strip().startswith(("FAIL", "WARN"))]
        # the screen against the level's selectors, and nothing gained or lost that the level doesn't explain
        me = next((c for c in st1["classes"] if c["class"] == b["class"]), None)
        if me:
            tables = {"class": me["class_table"], "sub": me.get("subclass_table")}
            bad += screen_vs_data(store, active, tables, me["level"], r.get("screen"))
            bad += passive_delta(store, active, p_before, st1["passives"], tables, me["level"], st1["level"], st1.get("races"),
                                 [*(b.get("known_passives") or ()), *story_passives(active)], st1.get("statuses") or ())
        # what the level-up screen offered: a spell choice that skips levels the character can cast (Apotheosis Sorcerer 13
        # offered only level 7 - found by the user in game 2026-10-05, no check caught it)
        top = lua("local m = 0 for u, es in pairs(Ext.Entity.Get(Osi.GetHostCharacter()).ActionResources.Resources) do "
                  "local def = Ext.StaticData.Get(u, 'ActionResource') if def and (def.Name == 'SpellSlot' or def.Name == 'WarlockSpellSlot') "
                  "then for _, e in ipairs(es) do if e.MaxAmount > 0 and e.ResourceId > m then m = e.ResourceId end end end end return m")
        lists = _offer_lists(store, active, tables, me["level"]) if me else {}
        bad += [f"{x[:4]} level-up {x[5:]}" for x in gameui.offer_gaps(r.get("offers"), int(top) if isinstance(top, (int, float)) else 0, lists)]
        # a build's known_fails (e.g. an upstream bug already reported) are shown but don't stop the run
        known = [k for k in (b.get("known_fails") or [])]
        bad = [("KNOWN " + l[5:] if l.startswith("FAIL") and any(k in l for k in known) else l) for l in bad]
        line = f"L{L}: ok {r.get('total_s')}s (open {r.get('open_s')}s), {chk.splitlines()[0]}"
        if want:
            line += " | " + ", ".join(x for x in r["log"] if x.startswith(("subclass", "wanted")))
        out.append(line)
        out += [f"    {x}" for x in bad]
        if any(x.startswith("FAIL") for x in bad):
            break
        if any(c.get("mode", "auto") != "player" for c in cases_by_level.get(L, [])):
            st_prev = None  # the tests change the character: the next level takes a fresh snapshot
            rep = run_level(store, active, layer, None, L, wait, build_id)
            out.append("    tests: " + rep.splitlines()[0])
            out += [f"      {x}" for x in rep.splitlines()[1:] if x.strip() and ("FAIL" in x or "NOT RUN" in x or "ERROR" in x)]
            # leave no test behind: harness spawns, and any combat a mod-side test started (a level-up can't open in combat)
            try:
                cleanup()
            except Exception:
                pass
            ec = end_combat()
            if ec["killed"]:
                out.append(f"    ended a combat the tests left behind ({ec['killed']} hostiles)")
            if ec["in_combat"]:
                out.append("    host is still in combat after the tests - stopping (a level-up can't open in combat)")
                break
        if is_checkpoint(L):   # a checkpoint for later re-tests (start_level)
            try:
                ok_, info_ = gameui.save_game(checkpoint_name(build_id, L))
                out.append(f"    checkpoint {checkpoint_name(build_id, L)!r} " + ("saved" if ok_ else f"NOT saved: {info_}"))
            except Exception as e:
                out.append(f"    checkpoint {checkpoint_name(build_id, L)!r} not saved: {e}")
    # final_cases: case-id patterns (fnmatch) run once the build has reached its top level - script-mode suites that grant
    # their feature to any host (Gunslinger / Illrigger 13-20), run on a real character of the class
    # cases assigned to this build with no `level` run here too (2026-10-07: they sat in a None bucket nothing ran, and the
    # Bigby build "passed" without testing anything)
    unleveled = [c["id"] for c in cases_by_level.get(None, [])]
    only = [x for x in os.environ.get("BG3_ONLY_CASES", "").split(",") if x]   # dev: iterate on a few cases without all of them
    if only:
        unleveled = [c for c in unleveled if c in only]
    if (b.get("final_cases") or unleveled) and (gameui.host_level() or 0) >= hi:
        import fnmatch
        ids = [c["id"] for c in load_cases(layer) if any(fnmatch.fnmatch(c["id"], pat) for pat in b.get("final_cases") or ())
               and (not only or c["id"] in only)]
        ids += [cid for cid in unleveled if cid not in ids]
        passed, failed = 0, []
        for cid in ids:
            rep = run(store, active, layer, cid, wait)
            if rep.splitlines() and ": PASS" in rep.splitlines()[0]:
                passed += 1
            else:
                failed.append(rep.splitlines()[0] if rep.splitlines() else cid)
            try:
                cleanup()
            except Exception:
                pass
            end_combat()
        out.append(f"    final cases: {passed}/{len(ids)} passed")
        out += [f"      {x}" for x in failed]
    out.append(f"done in {time.time() - t_all:.0f}s")
    return "\n".join(out)


def run_level(store, active, layer, cls, level, wait=4.0, build=None):
    if build:
        b = find_build(layer, build)
        cls = b["class"]
        cases = [c for c in assign_cases(load_cases(layer), load_builds(layer)).get(build, []) if c.get("level") == level]
    else:
        cases = [c for c in load_cases(layer) if (c.get("class") or "").lower() == (cls or "").lower() and c.get("level") == level]
    if not cases:
        return f"no {cls} level {level} cases" + (f" for build {build}" if build else "")
    out, manual = [], []
    for c in cases:
        if c.get("mode", "auto") == "player":
            manual.append(c["id"])
            continue
        try:
            out.append(run(store, active, layer, c["id"], wait))
        except (RuntimeError, ValueError, TimeoutError) as e:
            out.append(f"{c['id']}: ERROR {e}")
            try:
                cleanup()
            except (RuntimeError, TimeoutError):
                pass
    passed = sum(1 for o in out if o.split("\n")[0].endswith("]") and ": PASS" in o.split("\n")[0])
    head = f"{cls} level {level}: {passed}/{len(out)} automated cases passed" + (f"; player-mode (run by hand): {', '.join(manual)}" if manual else "")
    return head + "\n\n" + "\n\n".join(out)


END_COMBAT = """
local h = Osi.GetHostCharacter()
local n = 0
for _, e in ipairs(Ext.Entity.GetAllEntitiesWithComponent("ServerCharacter")) do
  local ok, u = pcall(function() return e.Uuid.EntityUuid end)
  -- in combat with us, or a hostile a test left standing right next to the host (a 300 HP feature-test wolf that hasn't
  -- started a fight yet will start one at the next level-up)
  local near = false
  pcall(function()
    local hx, hy, hz = Osi.GetPosition(h)
    local x, y, z = Osi.GetPosition(u)
    near = math.abs(x - hx) < 12 and math.abs(z - hz) < 12
  end)
  if ok and u and u ~= h and Osi.IsDead(u) == 0 and (Osi.IsInCombat(u) == 1 or near) and Osi.IsEnemy(u, h) == 1 and Osi.IsPartyMember(u, 1) == 0 then
    Osi.Die(u, 0, "NULL_00000000-0000-0000-0000-000000000000", 0, 0)
    n = n + 1
  end
end
return {killed = n, host_in_combat = Osi.IsInCombat(h)}
"""


def end_combat(wait=8.0):
    """End a combat a test left behind (e.g. a mod console test that spawned hostiles and didn't remove them): kills the hostile,
    non-party characters in combat, then waits for the host to leave combat. A level-up can't open during combat."""
    r = lua(END_COMBAT) or {}
    t = time.time()
    while time.time() - t < wait:
        st = lua("return Osi.IsInCombat(Osi.GetHostCharacter())")
        if st == 0:
            break
        timing.wait(1.0)
    return {"killed": r.get("killed", 0), "in_combat": lua("return Osi.IsInCombat(Osi.GetHostCharacter())") == 1}


def cleanup():
    rep = lua("return BG3T.cleanup()")
    try:
        os.remove(STATE_FILE)
    except OSError:
        pass
    return rep


# ------------------------------------------------------------------ progression lint
GUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def container_gaps(store, active, layer):
    """(container, group, tested?) for every behaviour group of children of the containers `layer` defines or fills
    (containers.groups). A case covers a child through `spell`, a `casts` entry, or `covers = [...]` (the alike children
    a drafted case stands for). Children that carry an inherited list (SpellContainerID set) and upcast copies
    (RootSpellID) are skipped - they are checked through their root."""
    from . import containers as C
    tested = set()
    for c in load_cases(layer):
        tested.add(c.get("spell"))
        tested |= {x.get("spell") for x in c.get("casts", [])}
        tested |= set(c.get("covers", []))
    w, p = store._where(active)
    ours = {n for (n,) in store.db.execute("SELECT DISTINCT name FROM stats WHERE layer=? AND type='SpellData'", [layer])}
    names = [n for (n,) in store.db.execute(f"SELECT DISTINCT name FROM stats WHERE {w} AND type='SpellData' AND data LIKE '%ContainerSpells%'", p)]
    out = []
    for n in sorted(set(names)):
        r = store.resolve(n, active)
        f = {k: v[0] for k, v in (r or {"fields": {}})["fields"].items()}
        if not f.get("ContainerSpells") or f.get("SpellContainerID") or f.get("RootSpellID") not in (None, "", n):
            continue
        kids = C.kids(store, active, n)
        # a container the layer only extends (it overrides another layer's, e.g. appends children to dnd55e's
        # Target_UnleashingASpirit) needs cases for the layer's own children, not the dependency's (2026-11-11)
        extended = n in ours and store.db.execute(
            f"SELECT 1 FROM stats WHERE {w} AND name=? AND layer<>? LIMIT 1", p + [n, layer]).fetchone() is not None
        mine = set(kids) if n in ours and not extended else {k for k in kids if k in ours}
        for g in (C.groups(store, active, n) if mine else []):
            if mine & set(g):
                out.append((n, g, bool(tested & set(g))))
    return out


def lint_container_tests(store, active, layer):
    """Container test coverage (2026-10-05): every spell container with children from `layer` (or defined there) needs a
    case per behaviour group of its children - children that differ only by damage type or the spell/status they name
    share one (containers.groups). See container_gaps."""
    gaps = container_gaps(store, active, layer)
    rows = [f"  UNTESTED {n}: {g[0]}" + (f" (+{len(g) - 1} alike: {', '.join(g[1:4])}{'...' if len(g) > 4 else ''})" if len(g) > 1 else "")
            for n, g, ok in gaps if not ok]
    head = f"container test coverage for {layer}: {len(gaps)} child group(s), {len(rows)} untested"
    return head + (" - clean" if not rows else "\n" + "\n".join(rows))


def lint_progressions(store, active, layer):
    """Static checks on the progression nodes a layer defines: invalid node UUIDs (the game drops the
    node), selectors pointing at lists no layer defines, several nodes for the same table+level from
    different layers (both load: choices and feats are granted twice), and nodes whose Name belongs to another
    table (the feature lands on the wrong class/subclass)."""
    w, p = store._where(active)
    rows = store.db.execute(f"SELECT layer, name, level, table_uuid, uuid, attrs FROM prog WHERE {w} ORDER BY rank", p).fetchall()
    mine = [r for r in rows if r[0] == layer]
    out = []
    bad = [r for r in mine if r[4] and not GUID_RE.match(r[4])]
    if bad:
        out.append(f"INVALID node UUIDs ({len(bad)}) - the game doesn't load these nodes:")
        out += [f"  {r[1]} L{r[2]}: {r[4]}" for r in bad]
    dangling = []
    for r in mine:
        a = json.loads(r[5])
        for kind, args in re.findall(r"(\w+)\(([^)]*)\)", a.get("Selectors") or ""):
            lst = args.split(",")[0].strip()
            if kind in ("SelectSpells", "AddSpells", "SelectPassives") and GUID_RE.match(lst) and not store.spell_list(lst, active):
                dangling.append(f"  {r[1]} L{r[2]}: {kind}({lst}) - list not defined in {'+'.join(active)}")
    if dangling:
        out.append(f"DANGLING list references ({len(dangling)}):")
        out += sorted(set(dangling))
    by = {}
    for r in rows:
        a = json.loads(r[5])
        if str(a.get("IsMulticlass", "")).lower() == "true":
            continue
        by.setdefault((r[3], r[2]), []).append(r)
    def grants_choice(x):
        at = json.loads(x[5])
        return at.get("AllowImprovement") == "true" or bool(at.get("Selectors"))

    # only stacked CHOICES/feats are harmful: an extra node that just adds passives is a normal way to extend
    dup = []
    for k, v in by.items():
        latest = {}
        for x in v:  # same node UUID in several layers = one node (last layer wins)
            latest[x[4]] = x
        nodes = list(latest.values())
        if len(nodes) > 1 and any(x[0] == layer for x in nodes) and sum(grants_choice(x) for x in nodes) > 1:
            dup.append((k, nodes))
    # a node with the same UUID as a lower layer's REPLACES it: whatever the lower node granted and this one doesn't list is gone
    # (Apotheosis' Barbarian/Cleric 12 overrides dropped dnd55e's Hit Point Die, 2026-10-13)
    lower, dropped = {}, []
    for r in rows:
        if r[0] != layer and r[4]:
            lower[r[4]] = r
    for r in mine:
        b = lower.get(r[4])
        if not b:
            continue
        a_new, a_old = json.loads(r[5]), json.loads(b[5])
        for k in ("Boosts", "PassivesAdded", "PassivesRemoved", "Selectors"):
            new_items = [x for x in (a_new.get(k) or "").split(";") if x]
            lost = [x for x in (a_old.get(k) or "").split(";") if x and x not in new_items]
            if lost:
                dropped.append(f"  {r[1]} L{r[2]} {k}: drops {b[0]}'s {', '.join(lost)}")
        if str(a_old.get("AllowImprovement", "")).lower() == "true" and str(a_new.get("AllowImprovement", "")).lower() != "true":
            dropped.append(f"  {r[1]} L{r[2]}: drops {b[0]}'s AllowImprovement (feat)")
    if dropped:
        out.append(f"OVERRIDES that drop the lower layer's grants ({len(dropped)}) - an override replaces the whole node; list them again:")
        out += dropped
    # ActionResource boosts on resources nobody defines do nothing (Apotheosis had RageCharge / Indomitable_Charge /
    # ActionSurge for months: found by a resource audit 2026-10-03)
    known = {n for (n,) in store.db.execute(f"SELECT name FROM staticdata WHERE kind LIKE 'ActionResource%' AND {w}", p)}
    dead = []
    for r in mine:
        for res in re.findall(r"ActionResource\((\w+)\s*,", json.loads(r[5]).get("Boosts") or ""):
            if res not in known:
                dead.append(f"  {r[1]} L{r[2]} ({r[4]}): ActionResource({res},...) - no layer defines {res}")
    if dead:
        out.append(f"UNKNOWN RESOURCES ({len(dead)}) - these boosts do nothing:")
        out += dead
    # a node whose Name belongs to another table: the feature lands on the wrong class/subclass (Apotheosis had the
    # barbarian's Controlled Surge on the Sorcerer Wild Magic table until 2026-10-03)
    names_of, tables_of = {}, {}
    for r in rows:
        if r[0] != layer:
            names_of.setdefault(r[3], set()).add(r[1])
            tables_of.setdefault(r[1], set()).add(r[3])
    wrong = []
    for r in mine:
        others = names_of.get(r[3])
        if others and r[1] not in others and tables_of.get(r[1]):
            wrong.append(f"  {r[1]} L{r[2]} ({r[4]}): table {r[3]} is {'/'.join(sorted(others))}'s; {r[1]} uses {', '.join(sorted(tables_of[r[1]]))}")
    if wrong:
        out.append(f"WRONG TABLE ({len(wrong)}) - the node's Name belongs to a different table:")
        out += wrong
    # spell list entries that don't exist in any layer show up in game as blank, unusable entries (Apotheosis' Arcana Mastery
    # list named Platinum Shield and Tenser's Transformation, which nothing implements; 2026-10-04)
    ghost = []
    for u, n, at in store.db.execute("SELECT uuid, name, attrs FROM lists WHERE layer=?", (layer,)):
        for sp in [x for x in (json.loads(at).get("Spells") or "").split(";") if x]:
            if not store.resolve(sp, active):
                ghost.append(f"  list {n} ({u}): '{sp}' doesn't exist in any layer")
    if ghost:
        out.append(f"MISSING LIST ENTRIES ({len(ghost)}) - shown in game as blank entries:")
        out += ghost
    # a table reaching a new spell-slot level with no spell grant at that level, while its other new slot levels have one: the
    # spells of that level can never be learned/prepared (Apotheosis' Druid 17 had the 9th-level slot and no list, 2026-10-04)
    # merged like the game: one node per UUID, the highest layer wins (rows are in rank order)
    merged = {}
    for r in rows:
        merged[r[4] or id(r)] = r
    by_table = {}
    for r in merged.values():
        by_table.setdefault(r[3], {}).setdefault(r[2], []).append(r)
    sub_tables = {}
    _cds = {u: json.loads(at) for u, at in store.db.execute(f"SELECT uuid, attrs FROM staticdata WHERE kind='ClassDescription' AND {w}", p)}
    for u, at in _cds.items():
        par = _cds.get(at.get("ParentGuid") or "")
        if par and par.get("ProgressionTableUUID") and at.get("ProgressionTableUUID"):
            sub_tables.setdefault(par["ProgressionTableUUID"], set()).add(at["ProgressionTableUUID"])
    noslotspells = []
    for t, levels in by_table.items():
        seen_max, new_levels = 0, []
        for L in sorted(levels):
            mx = max([int(x) for n in levels[L] for x in re.findall(r"ActionResource\((?:SpellSlot|WarlockSpellSlot)\s*,\s*[\d.]+\s*,\s*(\d+)\)",
                                                                      json.loads(n[5]).get("Boosts") or "")] or [0])
            if mx > seen_max:
                if seen_max:
                    # the class's subclass tables count too: dnd55e's Bard learns its 7th-9th level spells through the College
                    # tables (Magical Secrets design, bg3dnd #219; verified in game 2026-10-04)
                    pool = levels[L] + [n for st in sub_tables.get(t, ()) for n in by_table.get(st, {}).get(L, [])]
                    has = any(re.search(r"(Add|Select)Spells\(", json.loads(n[5]).get("Selectors") or "") for n in pool)
                    new_levels.append((L, mx, has, any(n[0] == layer for n in levels[L])))
                seen_max = mx
        with_spells = sum(1 for x in new_levels if x[2])
        for L, mx, has, ours in new_levels:
            if not has and ours and with_spells >= 2:
                noslotspells.append(f"  {levels[L][0][1]} L{L}: first level-{mx} slot, but no AddSpells/SelectSpells at that level "
                                    f"({with_spells} other new slot levels have one)")
    # a SelectSpells offering only spells above every slot level the class has at that point, without the slot-free form
    # (...,None,AlwaysPrepared,UntilRest like dnd55e's Mystic Arcanum): every option is unavailable and the level-up can't be
    # finished (Apotheosis' Warlock 13/15/17 Mystic Arcanum blocked every Warlock at 12; found in game 2026-10-04)
    unpickable = []
    for t, levels in by_table.items():
        top = 0
        for L in sorted(levels):
            for n in levels[L]:
                at = json.loads(n[5])
                for x in re.findall(r"ActionResource\((?:SpellSlot|WarlockSpellSlot)\s*,\s*[\d.]+\s*,\s*(\d+)\)", at.get("Boosts") or ""):
                    top = max(top, int(x))
            for n in levels[L]:
                if n[0] != layer:
                    continue
                for args in re.findall(r"SelectSpells\(([^)]*)\)", json.loads(n[5]).get("Selectors") or ""):
                    a = [x.strip() for x in args.split(",")]
                    if len(a) > 5 and a[5] == "None":
                        continue          # slot-free (its own resource / once per rest)
                    spells = _list_spells(store, active, a[0]) or []
                    lv = []
                    for sp in spells:
                        r_ = store.resolve(sp, active)
                        try:
                            lv.append(int((r_ or {}).get("fields", {}).get("Level", ("0",))[0]))
                        except ValueError:
                            pass
                    if top and lv and min(lv) > top:
                        unpickable.append(f"  {n[1]} L{L}: SelectSpells({a[0][:8]}..) offers level {min(lv)}-{max(lv)} spells, but the class's "
                                          f"highest slot is level {top} - every option is unavailable and the level-up can't be finished "
                                          "(slot-free form: ...,None,AlwaysPrepared,UntilRest)")
    # a spell choice on a slot-based class that offers only some of the spell levels the class can cast. The level-up screen
    # offers the selector's list as loaded - its own spells plus every list MergedInto it (dnd55e's cumulative lists) - so a
    # level-7-only list means no level 1-6 spells (Apotheosis' Sorcerer 13-17, seen by the user in game 2026-10-05). Feature
    # lists (AlwaysPrepared, slot-free, cantrips) are exempt.
    def _lv_of(sp):
        r_ = store.resolve(sp, active)
        try:
            return int((r_ or {}).get("fields", {}).get("Level", ("0",))[0])
        except ValueError:
            return 0
    narrow = []
    for t_, levels in by_table.items():
        top = 0
        for L in sorted(levels):
            for n in levels[L]:
                for x in re.findall(r"ActionResource\((?:SpellSlot|WarlockSpellSlot)\s*,\s*[\d.]+\s*,\s*(\d+)\)", json.loads(n[5]).get("Boosts") or ""):
                    top = max(top, int(x))
            for n in levels[L]:
                if n[0] != layer or not top:
                    continue
                for args in re.findall(r"SelectSpells\(([^)]*)\)", json.loads(n[5]).get("Selectors") or ""):
                    a = [x.strip() for x in args.split(",")]
                    if "AlwaysPrepared" in a[3:] or (len(a) > 5 and a[5] == "None") or any("Cantrip" in x for x in a[3:]):
                        continue
                    lv = {_lv_of(sp) for sp in (_list_spells(store, active, a[0]) or [])} - {0}
                    if lv and min(lv) <= top and not set(range(1, top + 1)) <= lv:
                        missing = sorted(set(range(1, top + 1)) - lv)
                        narrow.append(f"  {n[1]} L{L}: SelectSpells({a[0][:8]}..) offers spell levels {sorted(lv)}, the class casts 1-{top}: "
                                      f"level {', '.join(map(str, missing))} spells can't be learned here")
    if narrow:
        out.append(f"NARROW SPELL CHOICES ({len(narrow)}) - lists as the game loads them (MergedInto included):")
        out += narrow
    # spells learned per level against the class table (layer suite TOML [[class_table]]: class, prepared = [20 numbers],
    # replace = true when PHB lets you swap one spell every level). Counted on the class table only, at the levels this layer
    # has nodes for (Apotheosis' Sorcerer 14 gave a spell the PHB doesn't and 18-20 none; Warlock 13-19 none - 2026-10-05)
    tables = load_class_tables(layer)
    if tables:
        cls_table = {at.get("ProgressionTableUUID"): nm for nm, at in
                     ((nm, json.loads(at)) for nm, at in store.db.execute(f"SELECT name, attrs FROM staticdata WHERE kind='ClassDescription' AND {w}", p))
                     if not at.get("ParentGuid")}
        counts = []
        for t_, nm in cls_table.items():
            spec = tables.get(nm)
            if not spec or t_ not in by_table:
                continue
            prep = spec["prepared"]
            for L in sorted(by_table[t_]):
                if not any(n[0] == layer for n in by_table[t_][L]) or L < 2 or L > len(prep):
                    continue
                learn, swap = 0, 0
                for n in by_table[t_][L]:
                    for args in re.findall(r"SelectSpells\(([^)]*)\)", json.loads(n[5]).get("Selectors") or ""):
                        a = [x.strip() for x in args.split(",")]
                        if "AlwaysPrepared" in a[3:] or (len(a) > 5 and a[5] == "None") or any("Cantrip" in x for x in a[3:]):
                            continue
                        if not ({_lv_of(sp) for sp in (_list_spells(store, active, a[0]) or [])} - {0}):
                            continue
                        learn += int(a[1] or 0) if len(a) > 1 else 0
                        swap += int(a[2] or 0) if len(a) > 2 else 0
                want = prep[L - 1] - prep[L - 2]
                if learn != want:
                    counts.append(f"  {nm} L{L}: learns {learn} spell(s), the class table adds {want} ({prep[L - 2]} -> {prep[L - 1]})")
                if spec.get("replace") and swap < 1:
                    counts.append(f"  {nm} L{L}: no spell replacement (the class can replace one spell every level)")
        for nm in sorted(set(tables) - set(cls_table.values())):
            counts.append(f"  [[class_table]] {nm}: no class of that name in {'+'.join(active)}")
        if counts:
            out.append(f"SPELLS PER LEVEL ({len(counts)}) - against the suite's [[class_table]]:")
            out += counts
    if unpickable:
        out.append(f"UNPICKABLE SPELL CHOICES ({len(unpickable)}):")
        out += unpickable
    if noslotspells:
        out.append(f"NEW SLOT LEVEL WITHOUT SPELLS ({len(noslotspells)}) - that level's spells can't be learned or prepared:")
        out += noslotspells
    # subclass nodes below the level the class offers its subclass: the game applies a subclass's nodes from the level it's
    # chosen, so lower ones never land (dnd55e War Domain L1/L2 - Guided Strike never granted - seen in game 2026-10-04)
    cd = {u: (n, json.loads(at)) for u, n, at in store.db.execute(f"SELECT uuid, name, attrs FROM staticdata WHERE kind='ClassDescription' AND {w}", p)}
    table_cd = {at.get("ProgressionTableUUID"): (u, n, at) for u, (n, at) in cd.items()}
    pick_level, pick_owner = {}, {}
    for t, levels in by_table.items():
        for L in sorted(levels):
            picks = [n for n in levels[L] if json.loads(n[5]).get("_SubClasses") and str(json.loads(n[5]).get("IsMulticlass", "")).lower() != "true"]
            if picks:
                pick_level[t], pick_owner[t] = L, {n[0] for n in picks}
                break
    early, dismissed = [], []
    for t, levels in by_table.items():
        me = table_cd.get(t)
        if not me or not me[2].get("ParentGuid"):
            continue
        parent = cd.get(me[2]["ParentGuid"])
        ptable = parent[1].get("ProgressionTableUUID") if parent else None
        pl = pick_level.get(ptable)
        if not pl:
            continue
        # this layer is responsible when it owns the early node, or when it moved the subclass choice above an older layer's nodes
        moved_here = layer in pick_owner.get(ptable, set())

        def feats(nodes):
            ps, sp = set(), set()
            for n in nodes:
                at = json.loads(n[5])
                ps |= {x for x in (at.get("PassivesAdded") or "").split(";") if x}
                for u in re.findall(r"(?:Add|Select)Spells\(([0-9a-f-]+)", at.get("Selectors") or ""):
                    sp |= set(_list_spells(store, active, u) or [u])
            return ps, sp
        later_p, later_s = feats([n for L2, ns in levels.items() if L2 >= pl for n in ns])
        for L in sorted(levels):
            if L >= pl:
                continue
            for n in levels[L]:
                if not (n[0] == layer or moved_here):
                    continue
                ps, sp = feats([n])
                lost = sorted(ps - later_p) + sorted(sp - later_s)
                gone = [x for x in lost if f"{me[1]}:{x}" in UPSTREAM_ANSWERED]
                for x in gone:
                    dismissed.append(f"  {me[1]} L{L}: {x} - {UPSTREAM_ANSWERED[me[1] + ':' + x]}")
                lost = [x for x in lost if x not in gone]
                # granted later under another id with the same name (a 2014 spell became a 2024 passive) is moved, not lost:
                # bg3dnd #1556 - War Domain's old level 2 Shout_GuidedStrike, the "Guided Strike" passive at 3
                later_names = {_dname(store, active, x) for x in later_p | later_s} - {""}
                lost = [x for x in lost if _dname(store, active, x) not in later_names]
                if lost:   # features granted again at or above the pick level were moved, not lost
                    early.append(f"  {me[1]} L{L} [{n[0]}] (subclass chosen at L{pl}): never applied, not granted later - {', '.join(lost)[:160]}")
    if early:
        out.append(f"SUBCLASS NODES BELOW THE SUBCLASS LEVEL ({len(early)}) - the game never applies them:")
        out += early
    if dismissed:
        out.append(f"(already answered upstream, not counted: {len(dismissed)})")
        out += dismissed
    # a passive pick's heading on the level-up screen comes from the ProgressionDescription with its SelectorId (the third
    # SelectPassives argument); with none (or no id) the screen shows the generic "Class Passives" - Apotheosis level 19
    # showed two such rows until 2026-10-06
    named = {n for (n,) in store.db.execute(f"SELECT name FROM staticdata WHERE kind='ProgressionDescription' AND {w}", p) if n}
    unnamed = {}
    for r in mine:
        for args in re.findall(r"SelectPassives\(([^)]*)\)", json.loads(r[5]).get("Selectors") or ""):
            a = [x.strip() for x in args.split(",")]
            sid = a[2] if len(a) > 2 and a[2] else None
            if sid not in named:
                unnamed.setdefault(sid or "(no selector id)", []).append(f"{r[1]} L{r[2]}")
    heading = [f"  {sid}: {', '.join(sorted(set(where))[:6])}{'...' if len(set(where)) > 6 else ''}" for sid, where in sorted(unnamed.items())]
    if heading:
        out.append(f"UNNAMED passive picks ({len(heading)}): no ProgressionDescription for the SelectorId - the level-up screen says "
                   f"\"Class Passives\" (add one in Progressions/ProgressionDescriptions.lsx):")
        out += heading
    if dup:
        out.append(f"STACKED choices ({len(dup)}): several nodes for one table+level each grant choices/feats - all load, so they're offered twice:")
        for (t, l), v in sorted(dup, key=lambda d: (d[1][0][1], d[0][1])):
            out.append(f"  {v[0][1]} L{l}: " + "; ".join(f"{x[0]} {x[4]}" + (" [AllowImprovement]" if json.loads(x[5]).get("AllowImprovement") == "true" else "")
                                                      + (" [Selectors]" if json.loads(x[5]).get("Selectors") else "") for x in v))
    return "\n".join([f"progression lint for {layer}: " + ("clean" if not out else f"{len(bad)} invalid UUIDs, {len(set(dangling))} dangling lists, {len(dup)} stacked-choice levels, {len(wrong)} wrong tables, {len(dead)} unknown resources, {len(noslotspells)} slot levels without spells, {len(early)} early subclass nodes, {len(unpickable)} unpickable spell choices, {len(ghost)} missing list entries, {len(heading)} unnamed passive picks")] + out)


# Lint findings the dnd55e author already answered as intended, so they aren't reported as problems again:
# "<table>:<lost feature>" -> reason with the issue.
def _dname(store, active, name):
    r = store.resolve(name, active)
    return (store.display_name(r["fields"], active) if r else "").strip().lower()


UPSTREAM_ANSWERED = {
    "WarDomain:Shout_GuidedStrike": "not lost: the 2024 Guided Strike is the level 3 passive and its interrupts (bg3dnd #1556)",
    "Oathbreaker:Target_SpitefulSuffering": "by design: the owner removed every Paladin subclass level-1 feature (bg3dnd #307)",
}


# ------------------------------------------------------------------ build plans
MAIN_ABILITY = {"wizard": "Intelligence", "artificer": "Intelligence", "sorcerer": "Charisma", "warlock": "Charisma",
                "bard": "Charisma", "paladin": "Charisma", "cleric": "Wisdom", "druid": "Wisdom", "ranger": "Wisdom",
                "monk": "Wisdom", "fighter": "Strength", "barbarian": "Strength", "rogue": "Dexterity"}


def _class_names(uuids, store=None, active=None):
    """ClassDescription UUID -> (Name, display name): from the index (static data), else the running game."""
    if not uuids:
        return {}
    if store is not None:
        out = {}
        for u in uuids:
            r = store.static("ClassDescription", u, active)
            if r:
                dn = r[2].get("DisplayName") or ""
                row = store.loca(dn, active) if dn else None  # (text, source, version)
                out[u] = (r[2].get("Name"), row[0] if row else r[2].get("Name"))
        if len(out) == len(uuids):
            return out
    try:
        lst = "{" + ",".join(se._lua_string(u) for u in uuids) + "}"
        r = se.eval_lua(f"local o={{}}; for _,u in ipairs({lst}) do local c=Ext.StaticData.Get(u,'ClassDescription'); "
                        "if c then o[u]={c.Name, Ext.Loca.GetTranslatedString(c.DisplayName.Handle.Handle)} end end; return o",
                        "server", timeout=15)
        return {k: tuple(v) for k, v in (r["result"] or {}).items()} if r["ok"] else {}
    except (RuntimeError, TimeoutError):
        return {}


def _nodes(store, active, table_name, level):
    return [n for n in store.progression(table_name, active, level) if str(n[4].get("IsMulticlass", "")).lower() != "true"]


def plan(store, active, layer, build_id, write=True, _picked_only=False, choices=None):
    """Exact level-up choices per level for a build, driven by the tests assigned to it. choices: a dict to fill with the
    machine-readable part, {level: {"subclass": id, "spells": [ids the tests need]}} (fillers are left to the driver)."""
    b = find_build(layer, build_id)
    cls, sub = b["class"], b.get("subclass")
    lo, hi = b["levels"]
    ability = b.get("ability") or MAIN_ABILITY.get(cls.lower(), "your main ability")
    cases = assign_cases(load_cases(layer), load_builds(layer)).get(build_id, [])
    # spells the tests need, learned no later than their test level (auto-granted ones excluded below)
    need = {}
    for c in sorted(cases, key=lambda c: c.get("level", 0)):
        if c.get("spell") and c.get("mode", "auto") != "script":
            need.setdefault(c["spell"], c.get("level", 0))
    for L, pins in (b.get("spells") or {}).items():
        for sp in pins:
            need.setdefault(sp, int(L))
    granted, picked, warnings = set(), {}, []
    if b.get("from"):  # spells the parent build already picked aren't offered again
        picked.update(plan(store, active, layer, b["from"], write=False, _picked_only=True))
    sub_uuid_names = {}
    md = [f"# Test plan: {b.get('title') or build_id}", "",
          f"Build `{build_id}`: {cls}" + (f" / {sub}" if sub else "") + f", levels {lo}-{hi}. "
          f"Generated {time.strftime('%Y-%m-%d %H:%M %Z')} (layers: {', '.join(active)}).", ""]
    if b.get("from"):
        md += [f"**Start:** load your save from build `{b['from']}`" + (f" (\"{find_build(layer, b['from']).get('save_as')}\")" if find_build(layer, b['from']).get('save_as') else "") + ".", ""]
    md += ["**Each level:** say **\"level up\"** -> make exactly the choices below -> say **\"leveled\"**. I run the level "
           "check and this level's automated tests. Save after each level (never while a test is staged).", ""]
    # levels below the plan's range still grant spells: track them so they aren't picked twice
    max_slot = 0  # highest spell-slot level so far: filler picks stay castable
    for L in range(1, hi + 1):
        nodes = _nodes(store, active, cls, L) + (_nodes(store, active, sub, L) if sub else [])
        for n_ in nodes:
            for rname, rlvl, _amt in _boost_resources(n_[4].get("Boosts")):
                if rname in ("SpellSlot", "WarlockSpellSlot"):
                    max_slot = max(max_slot, rlvl)
        body = []
        if len({n[3] for n in nodes if n[2]}) > 1 and len([n for n in nodes if n[1] == cls]) > 1:
            body.append(f"- note: {len([n for n in nodes if n[1] == cls])} {cls} progression nodes at this level "
                        f"({', '.join(sorted({n[3] for n in nodes if n[1] == cls}))}); the level-up screen may ask twice")
        for lvl, pname, table, src, a in nodes:
            if a.get("_SubClasses") and L >= lo:
                if choices is not None and sub:
                    choices.setdefault(L, {})["subclass"] = sub
                ids = [x for x in a["_SubClasses"].split(";") if x]
                sub_uuid_names = _class_names(ids, store, active)
                disp = next((v[1] for v in sub_uuid_names.values() if v[0] == sub), sub) if sub else None
                body.append(f"- **Subclass: {disp}**" + (f" (`{sub}`)" if sub and disp != sub else "") if sub else
                            f"- Subclass: not chosen in this build (stop before level {L}, or pick any)")
            for kind, args in re.findall(r"(\w+)\(([^)]*)\)", a.get("Selectors") or ""):
                args = [x.strip() for x in args.split(",")]
                if kind == "AddSpells" and args[0]:
                    granted |= set(_list_spells(store, active, args[0]) or [])
                    continue
                if L < lo:
                    if kind == "SelectSpells":  # earlier builds' picks aren't known; nothing to plan
                        pass
                    continue
                if kind == "SelectSpells":
                    n = int(float(args[1])) if len(args) > 1 and args[1] else 1
                    def castable(x):
                        r_ = store.resolve(x, active)
                        try:
                            return int(r_["fields"].get("Level", ("0",))[0]) <= max_slot if r_ else False
                        except ValueError:
                            return True
                    # the screen offers only spells the character has slots for (a slot-free choice, ...,None,..., offers its
                    # own level): with MergedInto resolved, Lore College 6's Magical Secrets list holds level 7-9 spells too
                    slot_free = len(args) > 5 and args[5] == "None"
                    pool = [x for x in (_list_spells(store, active, args[0]) or [])
                            if x not in picked and x not in granted and (slot_free or castable(x))]
                    if _list_spells(store, active, args[0]) is None:
                        body.append(f"- Spells ({args[3] if len(args) > 3 else 'list'}, pick {args[1]}): **list {args[0]} doesn't exist in any layer** - the screen will offer nothing")
                        warnings.append(f"L{L}: SelectSpells list {args[0]} is not defined anywhere")
                        continue
                    lvl_names = {x: _name(store, active, x) for x in pool}
                    lvls = sorted({str(store.resolve(x, active)["fields"].get("Level", ("?",))[0]) for x in pool if store.resolve(x, active)})
                    spell_lvl = lvls[0] if len(lvls) == 1 else (f"{lvls[0]}-{lvls[-1]}" if lvls else "?")
                    req = [x for x in sorted(need, key=need.get) if x in pool][:n]
                    later = set(need)
                    filler = [x for x in sorted(pool, key=lambda x: lvl_names[x]) if x not in req and x not in later and castable(x)][: n - len(req)]
                    for x in req + filler:
                        picked[x] = L
                    if choices is not None and req and L >= lo:
                        choices.setdefault(L, {}).setdefault("spells", []).extend(req)
                    items = [f"**{lvl_names[x]}** (tested at L{need[x]})" for x in req] + [f"{lvl_names[x]} (filler)" for x in filler]
                    what = "cantrips" if spell_lvl == "0" else f"level {spell_lvl} spells"
                    extra = f", {args[3]}" if len(args) > 3 and args[3] else ""
                    body.append(f"- Spells ({what}{extra}, pick {n}): " + ", ".join(items))
                elif kind == "SelectPassives":
                    n = int(float(args[1])) if len(args) > 1 and args[1] else 1
                    row = store.spell_list(args[0], active)
                    if not row:
                        body.append(f"- Choose {n} ({args[2] if len(args) > 2 else 'passive'}): **list {args[0]} doesn't exist in any layer** - nothing to choose")
                        warnings.append(f"L{L}: SelectPassives list {args[0]} is not defined anywhere")
                        continue
                    opts = [x for x in re.split(r"[;,]", json.loads(row[4]).get("Passives", "")) if x]
                    want = [x for x in (b.get("passives") or {}).get(str(L), []) if x in opts] or opts[:n]
                    body.append(f"- Choose {n} ({args[2] if len(args) > 2 else 'passive'}): " + ", ".join(f"**{_name(store, active, x)}**" for x in want)
                                + (f" (options: {len(opts)})" if opts else ""))
                elif kind in ("SelectSkills", "SelectSkillsExpertise", "SelectAbilityBonus", "SelectAbilities", "SelectEquipment"):
                    body.append(f"- {kind.replace('Select', '')}: any (doesn't affect tests)")
                else:
                    body.append(f"- {kind}({', '.join(args[:2])}): any")
            if a.get("AllowImprovement") == "true" and L >= lo:
                body.append(f"- Feat: **{(b.get('feats') or {}).get(str(L), f'Ability Score Improvement, +2 {ability}')}**")
        if L < lo:
            continue
        if _picked_only:
            continue
        here = [c for c in cases if c.get("level") == L]
        md += [f"## Level {L}", ""]
        md += ["Level-up screen:" if L > 1 else "Character creation:"] + (body or ["- no choices"]) + [""]
        if here:
            auto = [c for c in here if c.get("mode", "auto") != "player"]
            man = [c for c in here if c.get("mode", "auto") == "player"]
            if auto:
                md += [f"Automated tests (`bg3_test_run_level(build=\"{build_id}\", level={L})`), nothing for you to do:"]
                md += [f"- `{c['id']}` {c.get('title', '')}" for c in auto] + [""]
            for c in man:
                md += [f"Your spot check `{c['id']}`: {c.get('title', '')}",
                       f"1. Say **\"stage {c['id']}\"**; I set it up (you act first).",
                       f"2. Cast **{_name(store, active, c['spell'])}** from the class spell bar at "
                       f"{'yourself' if c.get('target', 'host') == 'host' else _spawn_label(c, c['target'])}." + (f" {c['instructions']}" if c.get("instructions") else ""),
                       "3. Say **\"verify\"**.", ""]
        if b.get("save_as") and L == hi:
            md += [f"**Save now as \"{b['save_as']}\"**: other builds start from it.", ""]
    if _picked_only:
        return picked
    for sp, L in need.items():
        if sp not in picked and sp not in granted:
            warnings.append(f"{sp} (tested at L{L}) is never offered by a spell choice in this build")
        elif picked.get(sp, 0) > L:
            warnings.append(f"{sp} is picked at L{picked[sp]} but tested at L{L}")
    if warnings:
        md += ["## Plan warnings", ""] + [f"- {w}" for w in warnings] + [""]
    text = "\n".join(md)
    path = None
    if write:
        d = os.path.join(mod_entry(layer)["path"], "docs", "test-scripts")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"plan-{build_id}.md")
        open(path, "w", encoding="utf-8").write(text)
    return text, path


# ------------------------------------------------------------------ human test scripts
def _verb(who, third, base):
    return base if who == "you" else third


def _expect_text(store, active, c, e):
    who = "you" if e.get("target", "host") == "host" else _spawn_label(c, e["target"])
    v = lambda third, base: f"{who} {_verb(who, third, base)}"
    out = []
    if "dead" in e:
        out.append(v("dies", "die") if e["dead"] else v("survives", "survive"))
    if "hp_change" in e:
        lo, hi = e["hp_change"]
        out.append(f"{v('loses', 'lose')} {abs(hi)}-{abs(lo)} HP" if hi <= 0 else f"{v('gains', 'gain')} {lo}-{hi} HP" if lo >= 0 else f"{who} HP changes by {lo}..{hi}")
    if e.get("hp") == "full":
        out.append(f"{v('ends', 'end')} at full HP")
    for k, verb in (("status_present", ("has", "have")), ("status_absent", ("no longer has", "no longer have")),
                    ("status_applied", ("gains", "gain")), ("status_removed", ("loses", "lose"))):
        for s in e.get(k, []):
            out.append(f"{v(*verb)} {_name(store, active, s)}")
    if "resource" in e:
        lvl = e.get("level", 0)
        out.append(f"one {e['resource']}" + (f" (level {lvl})" if lvl else "") + f" is spent" if e.get("change", -1) == -1 else f"{e['resource']} changes by {e.get('change')}")
    if e.get("acted_first"):
        out.append("you act first in initiative")
    if e.get("consecutive_turns"):
        lo, hi = e.get("count", [1, 10 ** 6])
        out.append(f"{e['consecutive_turns']} takes {lo}-{hi} turns in a row")
    if e.get("took_turn"):
        out.append(f"{e['took_turn']} gets a turn again")
    for st in e.get("status_boosts", []):
        out.append(f"{_name(store, active, st)}'s boosts ({', '.join(status_boost_types(store, active, st))}) are active on {who}")
    for bt in e.get("boosts_present", []):
        out.append(f"{who} has an active {bt} boost")
    if e.get("damage_type_absent"):
        out.append(f"{who} takes no {e['damage_type_absent']} damage")
    if e.get("damage_type"):
        out.append(f"{v('takes', 'take')} {e['damage_type']} damage")
    if e.get("note"):
        out.append(e["note"])
    return out


def _spawn_label(c, alias):
    for s in c.get("spawn", []):
        if s.get("as") == alias:
            if s.get("companion"):
                return f"the {str(s['companion']).capitalize()} ({alias}, your party)"
            base = TEMPLATES.get(s["template"], (None, s["template"]))[1]
            return f"the {base} ({alias}{', ' + str(s['hp']) + ' HP' if s.get('hp') else ''})"
    return alias


def script(store, active, layer, cls=None, level=None, write=True):
    cases = [c for c in load_cases(layer) if (not cls or (c.get("class") or "").lower() == cls.lower())
             and (level is None or c.get("level") == level)]
    if not cases:
        return f"no cases for class={cls} level={level} in {suite_dirs(layer)}", None
    by_level = {}
    for c in cases:
        by_level.setdefault(c.get("level", 0), []).append(c)
    title = f"{cls or 'All classes'} test script" + (f" - level {level}" if level is not None else "")
    md = [f"# {title}", "",
          f"Generated {time.strftime('%Y-%m-%d %H:%M %Z')} from `{', '.join(suite_dirs(layer))}` (layers: {', '.join(active)}).",
          "Say the words in **bold quotes** to me; I run the tools. Never save while a test is staged.", ""]
    for lvl in sorted(by_level):
        md += [f"## Level {lvl}", ""]
        if lvl > 1:
            md += ["### Level up", "",
                   f"1. Say **\"level up\"**. I grant exactly enough XP for level {lvl} (`bg3_level_up`).",
                   "2. Open the level-up screen and make your choices (the check lists them).",
                   "3. Say **\"leveled\"**. I run `bg3_level_check`: every feature, spell and resource this level should grant.", ""]
        else:
            md += ["Say **\"level check\"** first: I confirm your level 1 features and spells (`bg3_level_check`).", ""]
        for i, c in enumerate(by_level[lvl], 1):
            spell = _name(store, active, c["spell"]) if c.get("spell") else None
            mode = c.get("mode", "auto")
            md += [f"### {lvl}.{i} {c.get('title', c['id'])}", "", f"Case `{c['id']}` - " + {"player": "you cast it from the hotbar (verifies the engine charging costs)",
                                    "auto": "automated: I set up, cast and check it; costs checked against the loaded data",
                                    "script": "I cast it by script (effects only)"}[mode] + ".", ""]
            steps = [f"Say **\"stage {c['id']}\"**. I set up:"]
            setup = []
            for s in c.get("spawn", []):
                if s.get("companion"):
                    setup.append(f"{_spawn_label(c, s['as'])[4:]} joins you, about {s.get('distance', 8)} m away")
                    continue
                setup.append(f"{'a hostile' if s.get('faction', 'hostile') == 'hostile' else 'a ' + s.get('faction')} "
                             f"{_spawn_label(c, s['as'])[4:]} about {s.get('distance', 8)} m away")
            for st_ in c.get("setup", []):
                who = "your" if st_.get("target", "host") == "host" else _spawn_label(c, st_["target"]) + "'s"
                if "hp" in st_:
                    setup.append(f"{who} HP set to {st_['hp']}")
                if st_.get("status"):
                    setup.append(f"{_name(store, active, st_['status'])} on {'you' if who == 'your' else who[:-2]}")
                if st_.get("boost"):
                    setup.append(f"test boost `{st_['boost']}`")
            hostile = any((not s.get("companion") and s.get("faction", "hostile") == "hostile") for s in c.get("spawn", []))
            combat = c.get("combat", hostile)
            if combat:
                setup.append("combat starts; a temporary Initiative +50 makes you act first")
            steps += [f"   - {x}" for x in setup] or ["   - nothing extra"]
            if mode == "player" and spell:
                tgt = "yourself" if c.get("target", "host") == "host" else _spawn_label(c, c["target"])
                if c.get("prep"):
                    steps.append(f"Before casting: {c['prep']}")
                steps.append(f"{'On your turn, cast' if combat else 'Cast'} **{spell}** from your class spell bar at **{tgt}**. Use the hotbar, not the console.")
                if c.get("instructions"):
                    steps.append(c["instructions"])
                steps.append("Wait for the spell to resolve." + (" Don't end your turn." if combat else ""))
            else:
                steps = [f"Say **\"run {c['id']}\"** (or **\"run level {lvl}\"** for all of them). I set up:"] + steps[1:]
                steps.append("Watch: I cast it for you, check the results and clean up.")
            if mode == "player":
                steps.append("Say **\"verify\"**. I check the results, then remove every spawn and test boost.")
            md += [f"{n}. {s}" if not s.startswith("   ") else s for n, s in _number(steps)]
            exp = [t for e in c.get("expect", []) for t in _expect_text(store, active, c, e)]
            if exp:
                md += ["", "What you should see:"] + [f"- {t}" for t in exp]
            if c.get("notes"):
                md += ["", f"Notes: {c['notes']}"]
            md.append("")
    text = "\n".join(md)
    path = None
    if write:
        m = mod_entry(layer)
        d = os.path.join(m["path"], "docs", "test-scripts")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"{(cls or 'all').replace(' ', '_')}{'' if level is None else f'_L{level}'}.md")
        open(path, "w", encoding="utf-8").write(text)
    return text, path


def _number(steps):
    n = 0
    for s in steps:
        if s.startswith("   "):
            yield None, s
        else:
            n += 1
            yield n, s


# ------------------------------------------------------------------ game lifecycle
def _tasklist():
    from . import platform
    return platform.tasklist()


def kill_game(graceful=True):
    """Stop the game: a clean Quit through its own UI first (a killed load makes the next launch start in a
    no-mods safe mode), taskkill if that doesn't work (hung game, no Script Extender)."""
    _, g = game_cfg()
    killed = []
    running = [p for p in g["processes"] if p.lower() in _tasklist()]
    if graceful and running:
        from . import gameui, platform
        if not platform.not_responding() and gameui.quit_game(g["processes"], _tasklist):
            return [p + " (quit cleanly)" for p in running]
    for p in g["processes"]:
        if p.lower() in _tasklist():
            from . import platform
            platform.run_win(["taskkill.exe", "/IM", p, "/F"], timeout=30)
            killed.append(p)
    for _ in range(30):
        if not any(p.lower() in _tasklist() for p in g["processes"]):
            break
        timing.wait(1)
    return killed


def _unstick_menu(log, relaunched, menu_only=False, load_title=None):
    """The game is up but no save is loaded: dismiss the splash, continue from the main menu, and get out of the
    no-mods safe mode (clean quit + relaunch, once) that follows a killed or hung load."""
    from . import deploy, gameui, sources as src
    ui = gameui.screen(timeout=4)
    if not ui:
        return None
    if "SplashScreen" in ui:
        _unstick_menu.splash = getattr(_unstick_menu, "splash", 0) + 1
        if _unstick_menu.splash > 5 and not relaunched:  # the key isn't landing (~40 s of presses): clean quit + relaunch, once
            log.append("splash screen: still up after 5 presses - quitting cleanly to relaunch")
            _unstick_menu.splash = 0
            _, g = game_cfg()
            if gameui.quit_game(g["processes"], _tasklist):
                return "relaunch"
            kill_game(graceful=False)  # the splash may not take the menu's Quit; safe mode after this is handled
            log.append("splash screen: no clean quit available - killed the game")
            return "relaunch_killed"
        ok = gameui.press_key()
        log.append("splash screen: pressed Enter" + ("" if ok else " (no game window found)"))
        return "key"
    _unstick_menu.splash = 0
    if "MainMenu" in ui and "Dialog_box" not in ui:
        loaded = set(gameui.loaded_modules() or [])
        want = {}
        for m in src.load_config()["mods"]:
            try:
                want[m["name"]] = deploy.mod_info(m["name"])[2]["UUID"]
            except (ValueError, OSError):
                pass
        iso = {r["uuid"] for r in (deploy.isolation_state() or {}).get("removed", [])}   # taken out on purpose by a test run
        try:  # only mods the profile enables can be expected: a retired / undeployed layer (no pak, not in modsettings) isn't "missing"
            ms = deploy._paths(src.load_config())[2]
            enabled = {u.lower() for u, _ in deploy._nodes(open(ms, encoding="utf-8").read())}
        except (OSError, RuntimeError):
            enabled = None
        missing = [n for n, u in want.items() if u and u not in loaded and u not in iso
                   and (enabled is None or u.lower() in enabled)]
        if missing and loaded:
            if relaunched:
                msg = f"main menu without mods {', '.join(missing)} again - check the in-game mod manager"
                if not log or log[-1] != msg:  # polled every few seconds: say it once
                    log.append(msg)
                return None
            log.append(f"main menu in no-mods safe mode (not loaded: {', '.join(missing)}): quitting cleanly to relaunch")
            _, g = game_cfg()
            return "relaunch" if gameui.quit_game(g["processes"], _tasklist) else None
        if menu_only:                      # a new game (bg3data.newgame) starts from the menu with every mod loaded
            return "menu"
        if load_title:   # never Continue into a save that isn't the harness's (see continue_guard)
            took, lv = gameui.load_save(name=load_title, from_menu=True, newest=True)
            log.append(f"main menu: loaded {load_title!r} ({took}s, host level {lv})" if took else f"main menu: loading {load_title!r} failed: {lv}")
            # a failed guarded load is final: retrying re-opens the Load screen every few seconds for nothing (19 times, 2026-10-12)
            return "continue" if took else "load_failed"
        gameui.main_menu_command("ContinueGameCommand")
        log.append("main menu: pressed Continue")
        return "continue"
    if "Dialog_box" in ui:
        closed, info = gameui.dismiss_dialog()
        what = (info or {}).get("texts") or []
        msg = f"message box {(info or {}).get('uuid')}: {' | '.join(what)[:300] or '(no text read)'}"
        log.append(("dismissed " if closed else "left open (needs your answer: %s actions) " % (info or {}).get("actions")) + msg)
    return None


def continue_guard(want=None):
    """(newest save folder, its leader, title to load from the main menu or None). -continueGame loads the game's NEWEST save
    (SaveTime, not file time) - on 2026-10-12 that was the user's own Honour Mode campaign (leader Gregor, 280 mods), which a
    restart then tried to load. Unless the newest save is led by the harness character (`game.test_leader`), or no particular
    save is wanted, the restart loads a harness save by title through the main menu instead: `want` (a title or part of one),
    else the newest harness save."""
    from . import saves
    cfg, g = game_cfg()
    order = saves.game_order(cfg, limit=60)
    if not order:
        return None, None, None
    leader = g["test_leader"]
    title = lambda folder: folder.split("__", 1)[-1]
    if want:
        hits = [d for d, _p, _t, who in order if who == leader and want.lower() in title(d).lower()]
        exact = [d for d in hits if title(d).lower() == want.lower()]
        if not hits:   # an older harness save (a build's start save) is past the newest 60: match the folder names instead -
            # harness folders are "<leader>-<id>__<title>"; the Load screen selection verifies the save itself (gameui.select_save)
            names = [d for d in os.listdir(g["savegames"]) if d.startswith(leader + "-") and "__" in d]
            hits = [d for d in names if want.lower() in title(d).lower()]
            exact = [d for d in hits if title(d).lower() == want.lower()]
        pick = (exact or hits)[:1]
        return order[0][0], order[0][3], title(pick[0]) if pick else None
    if order[0][3] == leader:
        return order[0][0], leader, None
    first = next((d for d, _p, _t, who in order if who == leader), None)
    return order[0][0], order[0][3], title(first) if first else None


def newest_save():
    _, g = game_cfg()
    saves = [d for d in glob.glob(os.path.join(g["savegames"], "*")) if os.path.isdir(d)]
    if not saves:
        return None
    s = max(saves, key=os.path.getmtime)
    return os.path.basename(s), sources.iso(os.path.getmtime(s))


_RESTART_LOCK = globals().get("_RESTART_LOCK") or __import__("threading").Lock()  # kept across hot reloads


def _clear_dialogs(log, seconds=0.0, timeout=12, t0=None):
    """Dismiss acknowledge-only message boxes for `seconds` (they can show up a few seconds after the host exists),
    logging each one's text; a box with a choice is reported and left."""
    from . import gameui
    end = time.time() + seconds
    seen = set()
    while True:
        try:
            closed, info = gameui.dismiss_dialog(timeout=timeout)
        except (RuntimeError, TimeoutError):
            closed, info = True, None
        if info:
            msg = f"{info.get('uuid')}: {' | '.join(info.get('texts') or [])[:300] or '(no text read)'}"
            if msg not in seen:
                seen.add(msg)
                when = f" at {time.time() - t0:.0f}s" if t0 else ""
                log.append(("dismissed message box" + when + " " if closed else f"message box left open{when} (needs your answer, {info.get('actions')} actions) ") + msg)
        if time.time() >= end or (info and closed):  # nothing left to clear: don't wait out the grace period
            return
        timing.wait(1)


def missing_dependencies():
    """[(mod layer, dependency name)] for published dependencies of the configured folder layers that have no pak in
    the user Mods folder (matched by Folder name, a mod manager's symlink, or the in-game manager's short name)."""
    from . import deploy, deps, sources
    cfg = sources.load_config()
    try:
        _, mods_dir, _ = deploy._paths(cfg)
        paks = [f.lower() for f in os.listdir(mods_dir) if f.lower().endswith(".pak")]
    except (RuntimeError, OSError):
        return []
    out = []
    for m in cfg["mods"]:
        if m["path"].lower().endswith(".pak"):
            continue
        try:
            _, _, _, declared = deploy.mod_info(m["name"])
        except (ValueError, OSError):
            continue
        for d in declared:
            folder, uuid = (d.get("Folder") or "").lower(), (d.get("UUID") or "").lower()
            if deps.BUILTIN.match(d.get("Folder", "")) or not folder:
                continue
            short = folder.split("_")[0] + "_" + uuid[:8]  # in-game manager: dnd2024_897914ef-...-8irn.pak
            if not any(p == folder + ".pak" or p.startswith(short) for p in paks):
                out.append((m["name"], d.get("Name") or d.get("Folder")))
    return out


def restart(deploy_layer=None, launch=True, timeout=300, save=None):
    # one restart at a time: a second one (e.g. after the first was backgrounded by the client) kills the game the
    # first is waiting on and both misreport (seen 2026-10-02)
    if not _RESTART_LOCK.acquire(blocking=False):
        return "another bg3_game_restart is still running in this server - wait for it (or stop it) first"
    try:
        return _restart(deploy_layer, launch, timeout, save)
    finally:
        _RESTART_LOCK.release()


def _restart(deploy_layer=None, launch=True, timeout=300, save=None):
    log = []
    killed = kill_game()
    log.append("killed: " + (", ".join(killed) or "game wasn't running"))
    if deploy_layer:
        from . import deploy, platform
        m = mod_entry(deploy_layer)
        cmd = m.get("deploy")
        if cmd:  # the mod's own deploy command (run in its folder)
            r = subprocess.run(platform.shell_command(cmd), cwd=m["path"], capture_output=True, text=True, timeout=600)
            tail = (r.stdout + r.stderr).strip().splitlines()[-8:]
            log.append(f"deploy ({cmd}) exit {r.returncode}:\n    " + "\n    ".join(tail))
            if r.returncode != 0:
                return "\n".join(log + ["deploy failed - not launching"])
        else:  # built in: pack, deploy, enable
            lines, ok = deploy.deploy(deploy_layer)
            log += [f"deploy: {l}" for l in lines]
            if not ok:
                return "\n".join(log + ["deploy failed - not launching"])
    if not deploy_layer and launch:
        # a plain restart must still run on the dev profile: on 2026-10-12 one loaded the harness save with the play profile's
        # cosmetic mods (the Mod Verification box listed 23 "new" mods). bg3_deploy fits it already; this covers restarts.
        from . import vortex
        _, g0 = game_cfg()
        fit = vortex.fit_dev_profile(g0["test_layer"])
        log += [f"profile: {l}" for l in fit]
        if g0["require_dev_profile"] and fit and any("not applied" in l or "not switched" in l for l in fit):
            return "\n".join(log + ["NOT LAUNCHED: Vortex isn't on the fitted dev profile (game.require_dev_profile) - start Vortex "
                                     "or run bg3_vortex_profile"])
    if not launch:
        return "\n".join(log)
    absent = missing_dependencies()
    if absent:  # the game would drop the mod at the main menu (seen 2026-10-03: dnd55e mid-update in Vortex)
        return "\n".join(log + [f"NOT LAUNCHED: {mod} needs {dep}, which isn't installed in the user Mods folder - the "
                                 f"game would drop {mod} from the load order. Install/deploy it first (mod manager)."
                                 for mod, dep in absent])
    newest, leader, load_title = continue_guard(save)
    log.append(f"newest save (what -continueGame would load): {newest} (led by {leader})" if newest else "no saves found")
    if save and not load_title:
        return "\n".join(log + [f"NOT LAUNCHED: no harness save (led by the test character) matches {save!r}"])
    if load_title:
        log.append(f"not continuing into it: loading the harness save {load_title!r} from the main menu instead"
                   + (" (the newest save isn't a harness save - the user's own campaign)" if not save else ""))
    from . import platform, safety
    _, g = game_cfg()
    if load_title:
        g["launch_args"] = [a for a in g["launch_args"] if a != "-continueGame"]
    args = " ".join(g["launch_args"])
    try:   # the safety layer is not optional: no vault + baseline + watchdog, no launch (bg3data/safety.py)
        n_files = safety.begin_session(log=lambda m: log.append(m))
        safety.start_watchdog()
        log.append(f"safety: {n_files} files of the user's own campaigns vaulted and baselined; watchdog armed")
    except Exception as e:  # noqa: BLE001
        safety.stop_watchdog()
        return "\n".join(log + [f"NOT LAUNCHED: the safety layer failed ({type(e).__name__}: {e}) - the game doesn't start without it"])
    clear_mod_crash_check(g, log)
    if g["launcher"] == "steam" and g.get("steam_exe"):
        platform.launch_detached(g["steam_exe"], ["-applaunch", str(g["app_id"])] + g["launch_args"])
        log.append(f"launched via Steam -applaunch {g['app_id']} {args}")
    elif g.get("game_exe"):
        platform.launch_detached(g["game_exe"], g["launch_args"])
        log.append(f"launched {g['game_exe']} {args}")
    else:
        return "\n".join(log + ["no launcher: set game.launcher / game.game_exe in layers.json"])
    from . import gameui
    t0 = time.time()
    last_ui, relaunched, hung_since = 0, False, None
    _unstick_menu.splash = 0
    enters = 0
    while time.time() - t0 < timeout:
        timing.wait(1)
        # The load-time warning (GameMsgID [ForceUpdate]) is modal from the moment the save starts loading, but the Script
        # Extender can't see the UI for most of the load (it shows up in SE only with the HUD, ~60 s in). A posted Enter
        # needs no visibility and closes it in about a second, so press it until the host exists - unless the main menu
        # is involved (a safe-mode relaunch, where Enter would press the focused button).
        # never in the guarded path (load_title): the main menu's focused button is Continue, which loads the newest save - the user's
        # own campaign when it is the newest; this used to be avoided only by accident (a log line containing "main menu")
        if time.time() - t0 > 25 and not load_title and not any("main menu" in l for l in log):
            if gameui.press_key():
                enters += 1
        try:
            r = se.eval_lua("return Osi.GetHostCharacter() and Osi.GetRegion(Osi.GetHostCharacter()) or ''", "server", timeout=2 if enters else 8)
            if r["ok"] and r["result"]:
                log.append(f"session loaded after {time.time() - t0:.0f}s: host in {r['result']}"
                           + (f" ({enters} Enter presses while loading)" if enters else ""))
                who = safety.host_identity()
                if who and who.strip().lower() in {d.lower() for d in safety.protected_leaders()}:
                    kill_game(graceful=False)
                    safety.stop_watchdog()
                    return "\n".join(log + [f"ABORTED: the loaded host is {who!r}, the leader of a protected campaign. The game was killed "
                                            "before it could save anything; the vaulted copy and the baseline say whether any file changed "
                                            "(bg3_safety_check)."])
                log.append(f"safety: host {who!r}" if who else "safety: host name unreadable (the watchdog keeps checking)")
                _clear_dialogs(log, 3, timeout=3, t0=t0)  # anything still open, e.g. a box that needs a real answer
                return "\n".join(log)
        except (RuntimeError, TimeoutError):
            pass
        if time.time() - t0 < 20:
            continue
        # no session yet: see what the game shows. Check early and often: the first launch after quitting a loaded
        # game always comes up in no-mods safe mode (5/5 restarts on 2026-10-01, with or without a deploy; a quit
        # from the main menu doesn't do this), so the relaunch below is the normal path, not a rare fallback.
        if time.time() - t0 > 10 and time.time() - last_ui > 8:
            last_ui = time.time()
            # a load that hangs (seen 2026-10-02: a bad stats build froze at LoadModule, CPU flat) never recovers:
            # report it after ~60 s of Not Responding instead of waiting out the whole timeout
            hung_since = (hung_since or time.time()) if platform.not_responding() else None
            if hung_since and time.time() - hung_since > 60:
                log.append(f"HUNG: the game window has been Not Responding for {time.time() - hung_since:.0f}s "
                           f"({time.time() - t0:.0f}s after launch), a hung module/save load. Suspect the last deploy "
                           "(stats/.khn/Lua); bisect it. The game was left running - restart kills it.")
                return "\n".join(log)
            if time.time() - t0 > 40 and gameui.unfreeze_console():
                log.append("a text selection in the Script Extender console had frozen the game: ended it")
            note = _unstick_menu(log, relaunched, load_title=load_title)
            if note == "load_failed":
                log.append("stopped: the harness save wasn't loaded and nothing was pressed; the game is at the main menu")
                return "\n".join(log)
            if note in ("relaunch", "relaunch_killed"):
                relaunched = note == "relaunch"  # after a kill, the safe-mode relaunch must still be allowed
                clear_mod_crash_check(g, log)
                if g["launcher"] == "steam" and g.get("steam_exe"):
                    platform.launch_detached(g["steam_exe"], ["-applaunch", str(g["app_id"])] + g["launch_args"])
                elif g.get("game_exe"):
                    platform.launch_detached(g["game_exe"], g["launch_args"])
                log.append("relaunched after a clean quit")
                t0 = time.time()
    state = ""
    hung = platform.not_responding()
    if hung:
        state = (f" The game window is NOT RESPONDING ({', '.join(hung)}): it hung while loading. Suspect the last "
                 "deploy (a new .khn/stats/Lua file); bisect by removing the change and restarting.")
    else:
        try:
            name, lines = se.log_tail(None, 40)
            if any("Cannot queue server commands in game state Uninitialized" in l for l in lines):
                state = (" No server session yet (main menu, or a load still running): -continueGame didn't load the "
                         "save, often because a dialog is waiting (e.g. the save was made with a different mod build). "
                         "Accept it or load the save by hand.")
        except RuntimeError:
            pass
    log.append(f"not loaded within {timeout}s.{state or ' Check the game window (main menu? crash?)'}")
    if not any(p.lower() in _tasklist() for p in g["processes"]):
        safety.stop_watchdog()           # nothing to watch: a watchdog left behind could act on the user's own game later
    return "\n".join(log)

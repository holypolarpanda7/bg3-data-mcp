"""Spell mechanics against the RULES (2026-11-29): a mod's spells checked against facts extracted from the books -
which saving throw, whether it is a spell attack, the damage dice - not against the mod's own description.

Found by a player report (PTA Befuddlement 2026-11-22): the spell used a ranged spell attack for 4d6 where the PHB 2024 has an
Intelligence save for 10d12, and the case that tested it only checked that its status landed.

Rules file: <suite>/rules/spells.json  {"spells": {"Name": {"level": 8, "saves": ["Intelligence"], "attack": false,
            "damage": ["10d12 Psychic"], "entries": ["Target_X"]}}}   (PTA: Scripts/extract_rules_spells.py writes it)

Findings (kind, then the spell entry - allow deliberate ones in <suite>/lint_allow.toml with kind + name + reason):
  SAVE      the entry rolls a save the rules don't name for this spell (e.g. Constitution where the rules say Strength)
  NOSAVE    the rules call for a save and nothing in the entry (or its container children / applied statuses) rolls one
  ATTACK    the entry makes a spell attack the rules don't have
  NOATTACK  the rules make a spell attack and the entry doesn't
  DICE      the rules' first damage roll (dice and type) appears nowhere in the entry's damage
  NOEFFECT  a spell of the layer's own making (its whole `using` chain is the layer's) with no effect field at all, that no other
            entry inherits from and no Script Extender Lua of the layer names: casting it does nothing (PTA's Prismatic Wall and
            Gate, 2026-11-29). Dependency-rooted spells are skipped: the engine or the dependency's scripts can carry their effect
            (base Dispel Magic, dnd55e Extract Iron).
"""
import glob
import json
import os
import re

from . import testing
from .lint import _lint_allow

ABIL = re.compile(r"SavingThrow\(\s*Ability\.(\w+)")
APPLY = re.compile(r"ApplyStatus\(\s*(?:[A-Z_]+\s*,\s*)?([A-Z][A-Z0-9_]+)")
DEAL = re.compile(r"DealDamage\(\s*\(?\s*(\d+d\d+)[^,]*,\s*(\w+)")
TEXT_FIELDS = ("RemoveConditions", "OnApplyConditions", "OnRemoveFunctors", "SpellRoll", "SpellSuccess", "SpellFail", "SpellProperties", "TooltipDamageList", "OnApplyRoll", "OnApplySuccess",
               "OnApplyFail", "OnApplyFunctors", "TickFunctors", "OnTickRoll", "OnTickSuccess", "OnTickFail", "AuraStatuses",
               "Boosts", "ExplodeRadius", "SurfaceStatus")


def load(layer):
    for d in testing.suite_dirs(layer):
        p = os.path.join(d, "rules", "spells.json")
        if os.path.exists(p):
            with open(p, encoding="utf-8") as fh:
                return json.load(fh).get("spells", {})
    return None


def _fields(store, active, name):
    r = store.resolve(name, active)
    return {k: (v[0] or "") for k, v in (r or {}).get("fields", {}).items()} if r else None, (r or {}).get("chain") or []


def _gather(store, active, entry):
    """Text of the entry, its container children and the statuses they apply (two levels: auras apply statuses too)."""
    texts, roll, seen, todo = [], [], set(), [entry]
    while todo:
        n = todo.pop()
        if n in seen or len(seen) > 40:
            continue
        seen.add(n)
        f, _ = _fields(store, active, n)
        if not f:
            continue
        t = " ".join(str(f.get(k, "")) for k in TEXT_FIELDS)
        texts.append(t)
        if f.get("SpellType") or f.get("SpellRoll"):
            roll.append(str(f.get("SpellRoll", "")))
            texts.append(str(f.get("SpellRoll", "")))
        todo += [c for c in str(f.get("ContainerSpells", "")).split(";") if c]
        todo += APPLY.findall(t)
        todo += re.findall(r"UnlockSpell\(\s*(\w+)", t)   # follow-up spells a status grants (Sanguine Fusillade's darts)
        todo += [s for s in re.findall(r"\b([A-Z][A-Z0-9_]{3,})\b", str(f.get("AuraStatuses", "")))]
    return " ".join(texts), " ".join(roll)


def _parents(store, active, entries):
    """Entries another listed entry inherits from (the legacy Feeblemind behind Befuddlement): check the child only."""
    out = set()
    for e in entries:
        r = store.resolve(e, active) or {}
        for p in (r.get("chain") or [])[1:]:  # "Name @ layer (file) using Parent"
            out.add(str(p).split(" @ ")[0].strip())
    return out


EFFECT_FIELDS = ("SpellProperties", "SpellSuccess", "SpellFail", "ContainerSpells", "InterruptPrototype", "OriginSpellProperties",
                 "ItemWall", "SurfaceType", "TeleportSelf", "TeleportSurface", "ThrowableTargetConditions", "ProjectileTargetFunctors")


def _layer_lua(layer):
    try:
        root = testing.mod_entry(layer)["path"]
    except Exception:
        return ""
    if root.lower().endswith(".pak"):
        return ""
    return " ".join(open(f, encoding="utf-8", errors="ignore").read()
                    for f in glob.glob(os.path.join(root, "Mods", "*", "ScriptExtender", "**", "*.lua"), recursive=True))


def no_effect(store, active, layer):
    w, p = store._where([layer])
    names = [n for (n,) in store.db.execute(f"SELECT DISTINCT name FROM stats WHERE type='SpellData' AND {w}", p)]
    parents = {u for (u,) in store.db.execute("SELECT DISTINCT using_ FROM stats WHERE using_ IS NOT NULL AND using_ != ''")}
    lua = _layer_lua(layer)
    out = []
    for n in sorted(names):
        r = store.resolve(n, active)
        if not r or n in parents:
            continue
        if any(f" @ {layer} " not in c for c in r.get("chain") or []):
            continue
        f = r["fields"]
        if any((f.get(k, ("",))[0] or "").strip() for k in EFFECT_FIELDS):
            continue
        if re.search(r"\b" + re.escape(n) + r"\b", lua):
            continue
        out.append(("NOEFFECT", n, r.get("file", ""), "no SpellProperties/SpellSuccess/ContainerSpells/... and no Lua names it: casting it does nothing"))
    return out


def check(store, active, layer):
    rules = load(layer)
    if rules is None:
        return None, []
    issues = []
    for name, r in sorted(rules.items()):
        entries = r.get("entries") or []
        skip = _parents(store, active, entries) if len(entries) > 1 else set()
        for e in entries:
            if e in skip:
                continue
            text, roll = _gather(store, active, e)
            if not text:
                continue
            saves = set(ABIL.findall(text))
            attack = "Attack(AttackType." in roll
            want = set(r.get("saves") or [])
            if want:
                bad = sorted(saves - want)
                if bad:
                    issues.append(("SAVE", e, name, f"rolls {', '.join(bad)} save(s); the rules name {', '.join(r['saves'])}"))
                elif not saves and not attack:
                    issues.append(("NOSAVE", e, name, f"the rules call for a {' / '.join(r['saves'])} save; no SavingThrow() in the entry, its children or statuses"))
            if attack and not r.get("attack") and not want:
                issues.append(("ATTACK", e, name, f"makes a spell attack ({roll.strip()[:60]}); the rules have none"))
            elif attack and not r.get("attack") and want:
                issues.append(("ATTACK", e, name, f"makes a spell attack; the rules call for a {' / '.join(r['saves'])} save instead"))
            if r.get("attack") and not attack:
                issues.append(("NOATTACK", e, name, "the rules make a spell attack; the entry doesn't"))
            if r.get("damage"):
                dice = {f"{d} {t}" for d, t in DEAL.findall(text)}
                first = r["damage"][0]
                if first not in dice:
                    issues.append(("DICE", e, name, f"rules damage {first}; the entry deals {', '.join(sorted(dice)) or 'none'}"))
    return rules, issues


def lint_spell_rules(store, active, layer, limit=200):
    rules, issues = check(store, active, layer)
    issues = list(issues) + no_effect(store, active, layer)
    if rules is None and not issues:
        return f"spell rules lint for {layer}: no rules file (<suite>/rules/spells.json), no spell without an effect - clean"
    rules = rules or {}
    allowed, keep, allow = [], [], _lint_allow(layer)
    import fnmatch
    for it in issues:
        hit = next((a for a in allow if a.get("kind") == it[0] and fnmatch.fnmatch(it[1], a.get("name", ""))), None)
        (allowed if hit else keep).append(it + (hit["reason"],) if hit else it)
    n = sum(len(r.get("entries") or []) for r in rules.values())
    lines = [f"spell rules lint for {layer}: {len(rules)} rules spells, {n} entries, {len(keep)} issue(s)" + ("" if keep else " - clean"),
             "  SAVE = save the rules don't name; NOSAVE = rules save never rolled; ATTACK/NOATTACK = spell attack mismatch; "
             "DICE = the rules' first damage roll is missing; NOEFFECT = a spell that does nothing"]
    lines += [f"  {k:8} {e} ({nm}): {msg}" for k, e, nm, msg in keep[:limit]]
    if allowed:
        lines.append(f"  allowed by lint_allow.toml ({len(allowed)}, not counted):")
        lines += [f"    {k:8} {e} ({nm}): {why}" for k, e, nm, _, why in allowed]
    return "\n".join(lines)

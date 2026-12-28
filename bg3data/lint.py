"""Static stats lint: catch the values the engine silently drops, before the game ever loads them.

The game accepts any text in a stats file and quietly ignores what it doesn't understand (an invalid
Cooldown means no cooldown, an unknown StatsFunctorContext means the passive never fires). There's no
schema to check against, so the vocabulary is learned from everything the OTHER layers use (the base game
plus any mod layers below): a value no shipped content ever uses is very likely a typo or an invented name.

Checks for every entry a layer defines:
  - enum fields (Cooldown, StatsFunctorContext, RemoveEvents, SpellFlags, TickType, ...): unknown values
  - functors / conditions / boosts (any `Name(` in an expression field): unknown names (functions defined in any
    active layer's Scripts/thoth/helpers/*.khn count as known)
  - references: statuses in ApplyStatus/RemoveStatus/DownedStatus, UnlockSpell/UnlockInterrupt, using,
    ContainerSpells, SpellContainerID: must exist in the active layers
  - resources in UseCosts/Cost/HitCosts and ActionResource(...): must be used or defined somewhere
"""
import glob
import json
import os
import re

from . import sources

ENUM_FIELDS = {
    "Cooldown", "StatsFunctorContext", "RemoveEvents", "SpellFlags", "StatusPropertyFlags", "TickType", "DeathType",
    "InterruptContext", "InterruptContextScope", "InterruptDefaultValue", "Container", "SpellType", "StatusType",
    "VerbalIntent", "SpellSchool", "SpellStyleGroup", "HitAnimationType", "Sheathing", "SpellAnimationIntentType",
    "StatusGroups", "WeaponTypes", "SpellActionType", "AIFlags", "EnableContext", "ProjectileType",
    "SpellSoundMagnitude", "CastTextEvent", "PreviewCursor",
}
# "Properties" is an enum of flags on passives but a functor list on interrupts
PASSIVE_PROPERTIES = {"PassiveData"}
EXPR_FIELDS_SUFFIX = ("Conditions", "Condition")
EXPR_FIELDS = {
    "SpellProperties", "SpellSuccess", "SpellFail", "StatsFunctors", "OnApplyFunctors", "OnRemoveFunctors",
    "OnTickFunctors", "OnApplySuccess", "OnApplyFail", "OnSuccess", "OnRollsFailed", "OnTickSuccess", "OnTickFail",
    "Boosts", "SpellRoll", "TooltipDamageList", "TooltipAttackSave", "Roll", "Success", "Failure", "OnTickRoll",
    "ToggleOnFunctors", "ToggleOffFunctors", "SuccessProperties", "FailProperties",
}
# The engine's functor names (Ext.Enums.StatsFunctorId, SE v20 / game 2026-10-02): always valid in functor fields
ENGINE_FUNCTORS = set("""AdjustRoll ApplyEquipmentStatus ApplyStatus BreakConcentration CameraWait Counterspell CreateConeSurface
CreateExplosion CreateSurface CreateWall CreateZone CustomDescription DealDamage DisarmAndStealWeapon DisarmWeapon DoTeleport
Douse Drop ExecuteWeaponFunctors Extender FireProjectile Force GainTemporaryHitPoints Kill MaximizeRoll ModifySpellCameraFocus
Pickup RegainHitPoints RegainTemporaryHitPoints RemoveAuraByChildStatus RemoveStatus RemoveStatusByLevel RemoveUniqueStatus
ResetCombatTurn ResetCooldowns RestoreResource Resurrect Sabotage SetAdvantage SetDamageResistance SetDisadvantage SetReroll
SetRoll SetStatusDuration ShortRest Spawn SpawnExtraProjectiles SpawnInInventory Stabilize Summon SummonInInventory SurfaceChange
SurfaceClearLayer SwapPlaces SwitchDeathType TeleportSource TriggerRandomCast TutorialEvent Unlock Unsummon UseActionResource
UseAttack UseSpell""".split())
TOOLTIP_FIELDS = {"DescriptionParams", "ExtraDescriptionParams", "ShortDescriptionParams", "TooltipStatusApply",
                  "TooltipDamageList"}
KEYWORDS = {"IF", "NOT", "AND", "OR", "TARGET", "SELF", "GROUND", "SWAP", "AI_ONLY", "AI_IGNORE", "CAST", "CASTER"}
TARGET_ARGS = {"SELF", "SWAP", "TARGET", "SOURCE", "OBSERVER_OBSERVER", "OBSERVER_SOURCE", "OBSERVER_TARGET",
               "CASTER", "OWNER", "GROUND", "AI_ONLY", "AI_IGNORE"}
CALL = re.compile(r"(?<![\w.])([A-Z][A-Za-z0-9_]*)\s*\(")
STATUS_REF = re.compile(r"\b(ApplyStatus|RemoveStatus|DownedStatus|StatusImmunity|RemoveUniqueStatus|ApplyEquipmentStatus)\(([^)]*)\)")
UNLOCK_REF = re.compile(r"\b(UnlockSpell|UnlockInterrupt)\(\s*([A-Za-z0-9_]+)")  # UnlockSpellVariant takes conditions, not a spell
RES_COST = re.compile(r"([A-Za-z][A-Za-z0-9_]*):\d")
RES_BOOST = re.compile(r"\bActionResource(?:Override|Multiplier|Block|ReplenishTypeOverride)?\(\s*([A-Za-z][A-Za-z0-9_]*)")


def _fields(data):
    try:
        return json.loads(data)
    except ValueError:
        return {}


def _enum_values(field, value, typ):
    if field == "Properties" and typ not in PASSIVE_PROPERTIES:
        return []
    return [v.strip() for v in re.split(r"[;,]", value or "") if v.strip()]


def _is_expr(field, typ):
    return field in EXPR_FIELDS or field.endswith(EXPR_FIELDS_SUFFIX) or (field == "Properties" and typ == "InterruptData")


def _resource_names(cfg, mods):
    """Action resource names defined by mod layers' ActionResourceDefinitions (the base game's are learned from use)."""
    names = set()
    for m in cfg["mods"]:
        if m["name"] not in mods or m["path"].lower().endswith(".pak"):
            continue
        for f in glob.glob(os.path.join(m["path"], "Public", "*", "ActionResourceDefinitions", "*.lsx")):
            names |= set(re.findall(r'id="Name" type="FixedString" value="([^"]+)"', open(f, encoding="utf-8").read()))
    return names


def _atlas_icons(store, layer):
    """Icon names this layer's own texture atlases define (Public/<mod>/GUI/*.lsx UV lists)."""
    names = set()
    for m in store.cfg["mods"]:
        if m["name"] != layer or m["path"].lower().endswith(".pak"):
            continue
        for f in glob.glob(os.path.join(m["path"], "Public", "*", "**", "*.lsx"), recursive=True):
            try:
                t = open(f, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            if "IconUV" in t or "TextureAtlas" in t:
                names |= set(re.findall(r'id="MapKey" type="FixedString" value="([^"]+)"', t))
    return names


def vocabulary(store, active, layer):
    """Everything the layers other than `layer` use: enum values per field, callable names, resources, entry names."""
    others = [l for l in active if l != layer]
    w, p = store._where(others)
    enums, calls, resources, fields, desc_calls = {}, set(), set(), {}, set()
    for typ, data in store.db.execute(f"SELECT type, data FROM stats WHERE {w}", p):
        for k, v in _fields(data).items():
            fields.setdefault(typ, set()).add(k)
            if not isinstance(v, str):
                continue
            if k == "Icon":
                enums.setdefault("Icon", set()).add(v)
            if k in ENUM_FIELDS or (k == "Properties" and typ in PASSIVE_PROPERTIES):
                enums.setdefault(k, set()).update(_enum_values(k, v, typ))
            if k in TOOLTIP_FIELDS:  # tooltip macros (GainTemporaryHitPoints...) the engine never runs as functors
                desc_calls.update(CALL.findall(v))
            elif _is_expr(k, typ):
                calls.update(CALL.findall(v))
                desc_calls.update(CALL.findall(v))
            if k in ("UseCosts", "Cost", "HitCosts", "DualWieldingUseCosts", "RitualCosts"):
                resources.update(RES_COST.findall(v))
            resources.update(RES_BOOST.findall(v))
    resources |= _resource_names(store.cfg, active)
    # functions defined in any active layer's .khn helpers (including this layer's own) are callable
    wk, pk = store._where(active)
    calls |= {n for (n,) in store.db.execute(f"SELECT DISTINCT name FROM staticdata WHERE kind='KhnFunction' AND {wk}", pk) if n}
    wr, pr = store._where(active)
    resources |= {n for (n,) in store.db.execute(f"SELECT DISTINCT name FROM staticdata WHERE kind='ActionResourceDefinition' AND {wr}", pr) if n}
    wa, pa = store._where(active)
    names = {}
    for n, t in store.db.execute(f"SELECT DISTINCT name, type FROM stats WHERE {wa}", pa):
        names.setdefault(n, set()).add(t)
    return enums, calls | ENGINE_FUNCTORS, resources, names, fields, desc_calls - calls - ENGINE_FUNCTORS


ARITY = re.compile(r"\b([A-Z][A-Za-z0-9_]*)\(\s*(\))?")


def honour_overrides():
    """{entry: {field: value}} of the Honour ruleset modules (Honour, HonourX). The index leaves them out, but the game loads them
    between the base game and the mods: a mod entry `using` its own name inherits what they changed."""
    out = {}
    for f in sorted(glob.glob(os.path.join(sources.CACHE, "base", "*", "Public", "Honour*", "Stats", "Generated", "Data", "*.txt"))):
        cur = None
        for line in open(f, encoding="utf-8-sig", errors="replace"):
            m = re.match(r'\s*new entry "([^"]+)"', line)
            if m:
                cur = out.setdefault(m[1], {})
                continue
            m = re.match(r'\s*data "([^"]+)" "(.*)"', line)
            if m and cur is not None:
                cur[m[1]] = m[2]
    return out


def _honour_blanked(store, active, layer, rows):
    """(name, file, field, owner layer) where the Honour ruleset blanks a field that a mod entry inherits: the layer's own entries, and
    passives of the mods below it that the layer doesn't repair (#100: Lifedrinker's StatsFunctorContext, 2026-12-28)."""
    base_only = [l for l in active if l == "base"]
    mods = [l for l in active if l != "base"]
    own = {r[0] for r in rows}
    for name, fields in sorted(honour_overrides().items()):
        blank = [k for k, v in fields.items() if not v]
        if not blank:
            continue
        defs = [(l, f, u, json.loads(d)) for l, f, u, d in store.db.execute(
            "SELECT layer, file, using_, data FROM stats WHERE name=? AND layer!='base' ORDER BY rank", (name,)) if l in mods]
        if not defs or (name not in own and (store.resolve(name, active) or {}).get("type") != "PassiveData"):
            continue
        start = max((i for i, d in enumerate(defs) if d[2] != name), default=0)   # a full redefinition cuts the inheritance
        if defs[start][2] != name:
            continue
        base = (store.resolve(name, base_only) or {}).get("fields") or {}
        for k in blank:
            if not any(k in d[3] for d in defs) and (base.get(k) or ("",))[0]:
                yield name, defs[-1][1], k, defs[-1][0]


def lint_stats(store, active, layer, limit=200):
    enums, calls, resources, names, known_fields, desc_only = vocabulary(store, active, layer)
    rows = store.db.execute("SELECT name, type, file, using_, data FROM stats WHERE layer=? ORDER BY file, name", (layer,)).fetchall()
    issues = []
    own_icons = _atlas_icons(store, layer)
    from . import icons as _icons
    game_icons = _icons.load()  # every icon the game has, from the last bg3_icon_check (empty: never ran)

    def add(kind, name, file, msg):
        issues.append((kind, name, os.path.basename(file or ""), msg))

    loca_handles = {h for (h,) in store.db.execute("SELECT handle FROM loca")}

    # KHN condition functions declared with NO parameters (IsDamageTypeCold() reads the event's damage): Lua silently ignores an
    # argument, so IsDamageTypeCold(context.Target) can't test the target - the author probably meant something else (2026-10-04)
    zero_param = {n for n, at in store.db.execute("SELECT name, attrs FROM staticdata WHERE kind='KhnFunction'")
                  if not (json.loads(at or "{}").get("args") or "").strip()}

    for name, file, k, owner in _honour_blanked(store, active, layer, rows):
        add("HONOUR", name, file, f"the Honour ruleset blanks {k} and {owner}'s entry inherits that (`using` itself, {k} not set): "
                                  f"set {k} explicitly")
    for name, typ, file, using, data in rows:
        f = _fields(data)
        # an upcast version without RootSpellID isn't tied to its base spell: inside a container the hotbar offers only the base level
        # (#103: Spirit Shroud's _4.._9; confirmed in game 2026-12-28)
        up = re.match(r"(.+)_([2-9])$", name) if typ == "SpellData" else None
        if up and up[1] in names:
            rf = (store.resolve(name, active) or {}).get("fields") or {}
            bf = (store.resolve(up[1], active) or {}).get("fields") or {}
            if bf.get("SpellContainerID", ("",))[0] and rf.get("PowerLevel", ("",))[0] == up[2] and not rf.get("RootSpellID", ("",))[0] \
                    and "SpellSlot" in rf.get("UseCosts", ("",))[0]:   # not a class feature's level-2 form (Transmuter's Stone)
                add("ROOT", name, file, f"upcast version of {up[1]} without RootSpellID: a container child can't be upcast from the hotbar")
        # several projectiles / explosions of one cast resolve in the same tick, before a marker status exists: every one passes the
        # check (#98 Meteor Swarm dealt its damage per meteor; 2026-12-28)
        if typ == "SpellData":
            for fld in ("SpellSuccess", "SpellFail"):
                v = f.get(fld) or ""
                for st in re.findall(r"IF\(not HasStatus\('(\w+)'[^:]*\):DealDamage", v):
                    if f"ApplyStatus({st}," in v.replace(" ", ""):
                        add("ONCE", name, file, f"{fld} limits damage with HasStatus('{st}') set by the same cast: hits that land in one tick all "
                                                "pass - put the damage in a status with StackType Ignore")
        # a permanent status without StackId, applied again on every rest/turn, is added next to the old one each time (PTA's Boon of
        # Truesight: the base game's TRUESIGHT has none, a dozen icons after a few rests; Nexus 2026-12-13)
        if typ == "PassiveData" and re.search(r"OnLongRest|OnShortRest|OnTurn|OnCombatStarted", f.get("StatsFunctorContext") or ""):
            for cond, st in re.findall(r"(IF\([^;]*?\):)?ApplyStatus\((?:SELF,\s*)?(\w+),[^;]*?-1\)", f.get("StatsFunctors") or ""):
                sf = (store.resolve(st, active) or {}).get("fields") or {}
                if sf and not sf.get("StackId", ("",))[0] and f"HasStatus('{st}'" not in cond and f"RemoveStatus(SELF,{st})" not in f["StatsFunctors"]:
                    add("RESTACK", name, file, f"applies {st} again on every {f['StatsFunctorContext']}, but {st} has no StackId: copies pile up")
        for m in re.finditer(r"UnlockSpellVariant\([^;]*?\b(Spell(?:Power)?LevelEqual\w*)", f.get("Boosts") or ""):
            add("VARIANT", name, file, f"{m[1]} in an UnlockSpellVariant condition never passes (it reads the hit, a variant has none): "
                                       "use IsSpellLevel(n) (probed in game 2026-12-28)")
        if using and using != name and using not in names:
            add("REF", name, file, f"using '{using}' doesn't exist")
        cs = f.get("ContainerSpells") if typ == "SpellData" else None
        if isinstance(cs, str) and cs:
            kids = [x for x in cs.split(";") if x.strip()]
            if len(kids) > 42 or len(cs) > 1900:  # 44 spells / ~2080 chars hung the game at LoadModule (2026-10-02)
                add("SIZE", name, file, f"ContainerSpells has {len(kids)} spells / {len(cs)} chars: 44 / ~2080 hung the game "
                                        "at load (43 / 2030 loaded; shipped max 42 / ~1000) - split the container")
        # any one field over 4 KB: a 4826-char StatsFunctors (PTA's Brutal Strike 13+17 in one passive) hung the save load at 93-94%
        # in LoadModule; split into 1846 + 2428 it loaded (2026-10-28). The base game's longest field is 4052 chars.
        for fld, v in f.items():
            if isinstance(v, str) and len(v) > 4096:
                add("SIZE", name, file, f"{fld} is {len(v)} chars: over 4096 hung the save load (a 4826-char StatsFunctors, "
                                        "2026-10-28; the base game's longest is 4052) - split it across entries")
        # name/description handles with no text in any layer: blank names and tooltips in game (ten Apotheosis 13+ features pointed
        # at placeholder handles, e.g. hg5h6i7j8..., while their written text sat under other handles; 2026-10-04)
        for fld in ("DisplayName", "Description"):
            hv = f.get(fld)
            if isinstance(hv, str) and hv.startswith("h") and hv.split(";")[0] not in loca_handles:
                add("TEXT", name, file, f"{fld} handle '{hv.split(';')[0]}' has no text in any layer - blank in game")
        # an explicit TARGET in a context passive's StatsFunctors doesn't reach the event's target (Frozen Haunt's
        # ApplyStatus(TARGET,CHILLED,..) never landed; ApplyStatus(CHILLED,..) does - verified in game 2026-10-04). None of the
        # ~400 base/dnd55e OnDamage/OnAttack/OnDamaged/OnCast passives use it.
        if f.get("StatsFunctorContext") and "(TARGET," in (f.get("StatsFunctors") or "").replace(" ", ""):
            add("TARGET", name, file, "StatsFunctors use an explicit TARGET in a context passive - it doesn't reach the event's target "
                                      "(drop it: ApplyStatus(STATUS,100,N) applies to the target)")
        for k, v in f.items():
            if typ in known_fields and k not in known_fields[typ]:
                add("FIELD", name, file, f"'{k}' isn't a field any other layer uses on {typ} (the engine ignores unknown fields)")
            if not isinstance(v, str) or not v:
                continue
            if k == "Icon":
                if game_icons and v not in game_icons and v not in own_icons:
                    add("ICON", name, file, f"Icon '{v}' doesn't exist in game (bg3_icon_check) - it shows blank")
                elif not game_icons and v not in enums.get("Icon", set()) and v not in own_icons:
                    add("ICON", name, file, f"Icon '{v}' is unverified: nothing else uses it - run bg3_icon_check with the game up")
                continue
            if k in enums and (k != "Properties" or typ in PASSIVE_PROPERTIES):
                for val in _enum_values(k, v, typ):
                    if val not in enums[k] and not (k == "StatusGroups" and val.startswith("SG_")):
                        add("ENUM", name, file, f"{k} '{val}' isn't used by any other layer (the engine may drop it)")
            if _is_expr(k, typ):
                for c in sorted(set(CALL.findall(v)) - calls - KEYWORDS - (desc_only if k in TOOLTIP_FIELDS else set())):
                    if c in desc_only:  # a name only tooltips use (DescriptionParams macros), not an engine functor
                        add("CALL", name, file, f"{k}: '{c}(' only appears in tooltips (DescriptionParams) elsewhere - not a functor/boost any layer uses")
                    else:
                        add("CALL", name, file, f"{k}: '{c}(' isn't used by any other layer")
                for fn, empty in ARITY.findall(v):
                    if not empty and fn in zero_param:
                        add("ARGS", name, file, f"{k}: '{fn}(...)' is given an argument, but it's declared with no parameters "
                                                f"(CommonConditions.khn) - the argument is ignored")
                for fn, args in STATUS_REF.findall(v):
                    for a in [x.strip() for x in args.split(",")]:
                        if re.fullmatch(r"[A-Z][A-Z0-9_]+", a) and a not in TARGET_ARGS:
                            if a not in names and not a.startswith("SG_"):
                                add("REF", name, file, f"{fn}: status '{a}' doesn't exist")
                            break
                for fn, ref in UNLOCK_REF.findall(v):
                    if ref not in names:
                        add("REF", name, file, f"{fn}: '{ref}' doesn't exist")
                for r in RES_BOOST.findall(v):
                    if r not in resources:
                        add("RES", name, file, f"ActionResource '{r}' isn't defined or used anywhere")
            if k in ("UseCosts", "Cost", "HitCosts"):
                for r in RES_COST.findall(v):
                    if r not in resources:
                        add("RES", name, file, f"{k}: resource '{r}' isn't defined or used anywhere")
            if k in ("ContainerSpells",):
                for ref in [x for x in v.split(";") if x]:
                    if ref not in names:
                        add("REF", name, file, f"ContainerSpells: '{ref}' doesn't exist")
            if k in ("SpellContainerID", "RootSpellID", "ConcentrationSpellID") and v not in names:
                add("REF", name, file, f"{k} '{v}' doesn't exist")
    # SavingThrow(Ability,DC,OnFail::Functor) is not a functor the engine knows: the rider never runs (Bigby's Frigid
    # Retaliation / Stone Throw, found in game 2026-10-07). Write ApplyStatus(...,,,,not SavingThrow(Ability,DC)) instead.
    for name, typ, file, using, data in rows:
        if "OnFail::" in data or "OnSuccess::" in data:
            add("CALL", name, file, "SavingThrow(...,OnFail::...) isn't engine syntax - the rider never runs; put the save "
                                    "in the functor's condition: ApplyStatus(X,100,1,,,,not SavingThrow(Ability.Y,DC))")
    # a spell without SpellAnimation (own or inherited) never finishes a normal cast (verified in game
    # 2026-09-30). Exempt: containers (not cast themselves), nameless editor separators, and spells only
    # cast immediately by an interrupt/functor (UseSpell(...,X,true,true,true) skips the animation).
    wa, pa = store._where(active)
    immediate = set()
    for (d,) in store.db.execute(f"SELECT data FROM stats WHERE {wa} AND data LIKE '%UseSpell(%'", pa):
        immediate.update(re.findall(r"UseSpell\([^,()]*,\s*([A-Za-z0-9_]+)\s*,\s*true", d))
    for name, typ, file, using, data in rows:
        if typ != "SpellData" or name in immediate:
            continue
        r = store.resolve(name, active)
        fl = r["fields"] if r else {}
        if not fl or fl.get("ContainerSpells", ("",))[0] or not fl.get("DisplayName", ("",))[0]:
            continue
        flags_, props_ = fl.get("SpellFlags", ("",))[0] or "", fl.get("SpellProperties", ("",))[0] or ""
        # a container flag on a spell that is neither a container (ContainerSpells is empty, checked above) nor a container's
        # child: the hotbar view model makes it IsContainer with 0 SpellVariants - an empty spell menu, uncastable. Verified in
        # game 2026-10-28 (PTA #60 Spell Mastery Magic Missile; Holy Aura / Storm of Vengeance on the Spirit Guardians chassis
        # with ContainerSpells blanked). Reaction spells (InterruptPrototype) carry the flag in the base game (Shout_Shield_Wizard).
        if ("IsLinkedSpellContainer" in flags_ and not (fl.get("SpellContainerID", ("",))[0] or "")
                and not (fl.get("InterruptPrototype", ("",))[0] or "")):
            add("SPELL", name, file, "IsLinkedSpellContainer on a spell with no ContainerSpells and no SpellContainerID: the hotbar "
                                     "shows an empty spell menu and it can't be cast - drop the flag (set SpellFlags without it)")
        # a spell slot spent from an area spell's functors is spent per creature hit (and per covered area with GROUND:) -
        # Bigby's rune spells took 3 slots for one Fog Cloud (found in game 2026-10-07); spend it OnCast or in UseCosts
        area = (fl.get("SpellType", ("",))[0] in ("Zone", "Cone", "Wall") or any((fl.get(k, ("",))[0] or "0") not in ("", "0")
                for k in ("AreaRadius", "ExplodeRadius")))
        # verified 2026-10-07: GROUND: runs once on a point-targeted spell (Bladesong Climax, Fog Cloud) but per covered area
        # on a Zone/Cone (Burning Hands, Thunderwave: 3 slots); without GROUND: it runs per creature hit
        zone = fl.get("SpellType", ("",))[0] in ("Zone", "Cone", "Wall")
        slot_parts = [x.strip() for k in ("SpellProperties", "SpellSuccess", "SpellFail")
                      for x in re.split(r";(?![^(]*\))", fl.get(k, ("",))[0] or "")
                      if re.search(r"UseActionResource\((?:SELF,)?\s*SpellSlot", x)]
        if area and any(zone or not x.startswith("GROUND:") for x in slot_parts):
            add("SPELL", name, file, "area spell spends a spell slot in its functors: that runs per creature hit, not once per "
                                     "cast (use UseCosts or an OnCast passive)")
        # an ExplodeRadius gives the point creature targets (the blast): Bladesong Climax's un-prefixed ally heal does run
        # (verified in game 2026-10-07: HEAL + BLADESONGFINISHER_ALLY applied)
        explodes = (fl.get("ExplodeRadius", ("",))[0] or "0") not in ("", "0")
        if "CannotTargetCharacter" in flags_ and "CannotTargetItems" in flags_ and "GROUND:" in props_ and not explodes:
            # a point-targeted spell: functors without GROUND: have no target and never run (Faithful Hound's caster
            # status, verified 2026-10-03; base writes GROUND:ApplyStatus(SELF,...), e.g. Projectile_Jump_Laezel)
            for part in [x.strip() for x in re.split(r";(?![^\[]*\])", props_) if x.strip()]:
                if not re.match(r"(GROUND|AI_ONLY|AI_IGNORE)(:|$)", part) and not part.startswith("Cast"):
                    add("SPELL", name, file, f"point-targeted spell: '{part[:60]}' has no GROUND: prefix, so it never runs")
        if "ImmediateCast" in (fl.get("SpellFlags", ("",))[0] or "") and "Summon(" in (fl.get("SpellProperties", ("",))[0] or ""):
            add("SPELL", name, file, "ImmediateCast spell with a Summon: the creature never appears (verified 2026-10-03) - drop "
                                     "ImmediateCast and give it a SpellAnimation")
            continue
        if "ImmediateCast" in (fl.get("SpellFlags", ("",))[0] or ""):
            # verified in game 2026-09-30: an ImmediateCast shout with an AreaRadius only resolves on the caster,
            # never on the creatures in its area (base game: only two helper spells combine them)
            if (fl.get("SpellType", ("",))[0] == "Shout" and (fl.get("AreaRadius", ("",))[0] or "0") not in ("", "0")
                    and not (fl.get("TargetConditions", ("",))[0] or "").strip().startswith("Self()")):
                add("SPELL", name, file, "ImmediateCast shout with an AreaRadius: the area never resolves (drop ImmediateCast)")
            continue  # immediate casts skip the animation (verified in game: Shout_SpellMastery resolves)
        if not fl.get("SpellAnimation", ("",))[0]:
            add("SPELL", name, file, "no SpellAnimation (own or inherited): a normal cast never resolves")
    # pickers: a spell whose ContainerSpells come from its `using` parent opens THAT spell's variant picker when cast from the
    # hotbar (Storm of Vengeance on the Spirit Guardians chassis offered Radiant/Necrotic Spirit Guardians - seen by the user
    # 2026-10-04; scripted casts never open a picker, so the cast tests missed it). Base game children blank it
    # (ContainerSpells ""); a container child (its own SpellContainerID set) is fine. Also: a level-N upcast container listing
    # the children of another level although level-N children exist casts the wrong level.
    for name, typ, file, using, data in rows:
        if typ != "SpellData":
            continue
        f = _fields(data)
        r = store.resolve(name, active)
        fl = r["fields"] if r else {}
        cs, cs_src = fl.get("ContainerSpells", ("", None))
        if not cs:
            continue
        kids = [x for x in cs.split(";") if x.strip()]
        if "ContainerSpells" not in f and not fl.get("SpellContainerID", ("",))[0]:
            back = [k for k in kids if (store.resolve(k, active) or {"fields": {}})["fields"].get("SpellContainerID", ("",))[0] == name]
            if not back:
                add("PICKER", name, file, f"inherits ContainerSpells from its parent ({cs_src}): casting it opens that picker "
                                          f"({', '.join(kids[:3])}{'...' if len(kids) > 3 else ''}) - set ContainerSpells \"\" (and "
                                          "SpellContainerID \"\") unless it is meant to be a picker with its own children")
        m = re.match(r"(.*)_([2-9])$", name)
        if m and not fl.get("SpellContainerID", ("",))[0]:  # a real picker, not a child carrying an inherited list
            lvl = m.group(2)
            wrong = [k for k in kids if not k.endswith("_" + lvl) and f"{re.sub(r'_[2-9]$', '', k)}_{lvl}" in names]
            if wrong:
                add("PICKER", name, file, f"level {lvl} container lists {', '.join(wrong[:3])} although _{lvl} versions exist - "
                                          "the picker casts the wrong level")
    # functors that can't reach a creature (2026-10-05, found by an in-game test): GROUND: puts healing, revival or a status
    # on the ground point, never on the creatures in the area (Wish's Mass Heal / Resurrect / Blessing did nothing).
    ground = re.compile(r"(?<![A-Z_])GROUND:\s*(?:IF\([^:]*\):\s*)?(RegainHitPoints|Resurrect|ApplyStatus\((?!\s*(?:SELF|SOURCE|TARGET|OBSERVER_\w+)\s*,))")
    for name, typ, file, using, data in rows:
        if typ != "SpellData":
            continue
        r = store.resolve(name, active)
        fl = r["fields"] if r else {}
        props = " ".join(str(fl.get(k, ("",))[0] or "") for k in ("SpellProperties", "SpellSuccess", "SpellFail"))
        tc = str(fl.get("TargetConditions", ("",))[0] or "")
        # an unprefixed CreateExplosion on a ground-targeted spell went off 2-4 times per cast (Warping Implosion, seen in
        # game 2026-10-06): prefix it (GROUND: at the point, as the base game's Hellcrawler) or trigger it from a status
        if (fl.get("SpellType", ("",))[0] == "Target" and "not Character()" in tc
                and re.search(r"(?:^|;)\s*CreateExplosion\(", str(fl.get("SpellProperties", ("",))[0] or ""))):
            add("SPELL", name, file, "unprefixed CreateExplosion on a ground-targeted spell goes off several times - use GROUND: "
                                     "(explodes at the point) or a status's OnApplyFunctors (explodes on its bearer)")
        for m in ground.findall(props):
            if m != "ApplyStatus(" or re.search(r"Ally\(|Enemy\(|Character\(|Dead\(", tc):
                add("SPELL", name, file, f"GROUND:{m.rstrip('(')} acts on the ground point, never on the creatures in the area - drop GROUND:")
    # an interrupt waiting for DOWNED through OnStatusApplied never fires (Life Beyond Death, seen in game 2026-10-06 for the
    # caster and for a party member): react OnCastHit to the target's HP after the hit (as dnd55e's Bloodthirst), and handle the
    # Downed character itself in script (it gets no reaction prompt)
    for name, typ, file, using, data in rows:
        if typ != "InterruptData":
            continue
        r = store.resolve(name, active)
        fl = r["fields"] if r else {}
        if ("OnStatusApplied" in str(fl.get("InterruptContext", ("",))[0] or "")
                and re.search(r"HasStatus\('DOWNED'", str(fl.get("Conditions", ("",))[0] or ""))):
            add("CALL", name, file, "OnStatusApplied interrupt on DOWNED never fires - use OnCastHit with HasHPLessThan(1,context.Target)")
    # root templates: what the layer's own templates reference, and templates its stats summon (2026-10-02: a
    # template skill that doesn't exist is silently missing from the creature's hotbar)
    import json as _json
    tw, tp = store._where(active)
    known_tpl = {r[0] for r in store.db.execute(f"SELECT mapkey FROM templates WHERE {tw}", tp)}
    for mk, tname, parent, src, attrs in store.db.execute(
            "SELECT mapkey, name, parent, source, attrs FROM templates WHERE layer=?", (layer,)).fetchall():
        a = _json.loads(attrs or "{}")
        label = tname or mk
        if parent and parent not in known_tpl:
            add("TPL", label, src, f"ParentTemplateId '{parent}' doesn't exist")
        if a.get("Stats") and a["Stats"] not in names:
            add("TPL", label, src, f"Stats '{a['Stats']}' doesn't exist")
        for sp in [x for x in (a.get("_SkillList") or "").split(";") if x]:
            if sp not in names:
                add("TPL", label, src, f"SkillList spell '{sp}' doesn't exist")
        for st in [x for x in (a.get("_StatusList") or "").split(";") if x]:
            if st not in names:
                add("TPL", label, src, f"StatusList status '{st}' doesn't exist")
    for name, typ, file, using, data in rows:
        for g in re.findall(r"\b(?:Summon|SpawnInInventory|Spawn)\(\s*([0-9a-f]{8}-[0-9a-f-]{27})", data or ""):
            if g not in known_tpl:
                add("REF", name, file, f"template '{g}' (Summon/Spawn) doesn't exist")
    # Feat prerequisites: the engine parses Feats.lsx Requirements at load and only understands the requirement functions the
    # game's own feats use (FeatRequirementProficiency / FeatRequirementAbilityGreaterEqual). Anything else - e.g.
    # CharacterLevelGreaterThan(18) - is silently ignored and the feat is takeable at any level (verified in game 2026-10-06
    # with probe feats; editing the Requirements string at runtime through SE has no effect either - but writing the parsed
    # Feat.FeatRequirements list does: the level-up screen reads it live).
    fw, fp = store._where([l for l in active if l != layer])
    known_req, known_prof = set(), set()
    for (at,) in store.db.execute(f"SELECT attrs FROM staticdata WHERE kind='Feat' AND {fw}", fp):
        for fn, args in re.findall(r"(\w+)\(([^)]*)\)", json.loads(at).get("Requirements") or ""):
            known_req.add(fn)
            if fn == "FeatRequirementProficiency":
                known_prof.add(args.strip(" '\""))
    for (d,) in store.db.execute(f"SELECT data FROM stats WHERE {fw} AND data LIKE '%Proficiency(%'", fp):
        known_prof |= set(re.findall(r"\bProficiency\((\w+)\)", d))
    for fname, at in store.db.execute("SELECT name, attrs FROM staticdata WHERE kind='Feat' AND layer=?", (layer,)):
        req = json.loads(at).get("Requirements") or ""
        for fn, args in re.findall(r"(\w+)\(([^)]*)\)", req):
            if known_req and fn not in known_req:
                add("FEAT", fname, "Feats.lsx", f"Requirements {fn}(...) isn't a feat requirement the engine understands "
                                                f"({', '.join(sorted(known_req))}) - it's ignored and the feat is takeable at any level; to gate "
                                                f"it, have Script Extender write Feat.FeatRequirements at runtime (the parsed list is live)")
            elif fn == "FeatRequirementProficiency" and known_prof and args.strip(" '\"") not in known_prof:
                add("FEAT", fname, "Feats.lsx", f"FeatRequirementProficiency({args}) - no proficiency of that name in any other layer")
    # deliberate exceptions: <suite>/lint_allow.toml [[allow]] kind / name (fnmatch) / reason - still listed, not counted
    # Khonsu scripts (Scripts/thoth/**/*.khn): the game CRASHES while loading modules for a .khn with `//` comment lines or LF line
    # endings; dnd55e's own files have CRLF and no comments, and the same file written that way loads (bisected 2026-10-12)
    try:
        mod = next((m for m in sources.load_config()["mods"] if m["name"] == layer), None)
        root = sources.mod_root(sources.load_config(), mod) if mod and not mod["path"].lower().endswith(".pak") else None
    except Exception:
        root = None
    for kf in sorted(glob.glob(os.path.join(root, "Mods", "*", "Scripts", "thoth", "**", "*.khn"), recursive=True)) if root else []:
        raw = open(kf, "rb").read()
        rel = os.path.relpath(kf, root).replace("\\", "/")
        if re.search(rb"(?m)^\s*//|/\*", raw):
            add("KHN", os.path.basename(kf), rel, "comments in a .khn crash the game while it loads modules (dnd55e's files have none)")
        if raw.count(b"\n") != raw.count(b"\r\n"):
            add("KHN", os.path.basename(kf), rel, "LF line endings: write CRLF like dnd55e's .khn files (an LF file crashed the game at module load); "
                                                    "protect it in .gitattributes with `-text`")
    allowed, allow = [], _lint_allow(layer)
    if allow:
        import fnmatch
        keep = []
        for it in issues:
            hit = next((a for a in allow if a.get("kind") == it[0] and fnmatch.fnmatch(it[1], a.get("name", ""))), None)
            (allowed if hit else keep).append(it + ((hit or {}).get("reason", ""),) if hit else it)
        issues = keep
    by_kind = {}
    for kind, *_ in issues:
        by_kind[kind] = by_kind.get(kind, 0) + 1
    head = (f"stats lint for {layer}: {len(rows)} entries, {len(issues)} issue(s)"
            + (" (" + ", ".join(f"{v} {k}" for k, v in sorted(by_kind.items())) + ")" if issues else " - clean")
            + f"; vocabulary from {'+'.join(l for l in active if l != layer)}")
    lines = [head, "  ENUM/CALL/FIELD = value, name or field no other layer uses (likely silently dropped); REF = missing entry; RES = unknown resource; SPELL = spell that can't resolve (or whose area can't); SIZE = container too big to load; ICON = icon nothing else uses; TEXT = name/description handle with no text; TPL = root template reference that doesn't exist; FEAT = feat prerequisite the engine ignores or can't match; PICKER = a spell that opens another spell's variant picker (or a wrong-level one); KHN = a .khn that would crash the game at load; HONOUR = field blanked by the Honour ruleset; ROOT = upcast version not tied to its base; ONCE = once-per-cast check that can't work; VARIANT = spell-variant condition that never passes; RESTACK = permanent status without StackId re-applied on every rest/turn"]
    lines += [f"  {kind:4} {name} [{file}]: {msg}" for kind, name, file, msg in issues[:limit]]
    if len(issues) > limit:
        lines.append(f"  ... {len(issues) - limit} more")
    if allowed:
        reasons = {}
        for kind, name, _, _, why in allowed:
            reasons.setdefault((kind, why), []).append(name)
        lines.append(f"  allowed by lint_allow.toml ({len(allowed)}, not counted):")
        lines += [f"    {k} x{len(v)} ({', '.join(v[:3])}{'...' if len(v) > 3 else ''}): {why}" for (k, why), v in reasons.items()]
    return "\n".join(lines)


def _lint_allow(layer):
    """[[allow]] entries from <suite>/lint_allow.toml of the layer's test suites (each needs kind, name and a reason)."""
    import tomllib
    from . import testing
    out = []
    try:
        dirs = testing.suite_dirs(layer)
    except Exception:
        return out
    for d in dirs:
        p = os.path.join(d, "lint_allow.toml")
        if os.path.exists(p):
            with open(p, "rb") as fh:
                out += [a for a in tomllib.load(fh).get("allow", []) if a.get("kind") and a.get("name") and a.get("reason")]
    return out

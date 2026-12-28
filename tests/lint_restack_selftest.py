"""RESTACK lint: PTA 1.0.13's Boon of Truesight entry is flagged, the fixed one isn't. Rolls its probe row back."""
import json

from bg3data import lint, server


def flagged(store, active, functors):
    store.db.execute("SAVEPOINT probe")
    try:
        raw = store.db.execute("SELECT data FROM stats WHERE layer='apotheosis' AND name='EpicBoon_Truesight'").fetchone()[0]
        d = json.loads(raw)
        old = lint._fields(raw)["StatsFunctors"]
        new = json.dumps(d).replace(json.dumps(old)[1:-1], functors)
        assert functors in new
        store.db.execute("UPDATE stats SET data=? WHERE layer='apotheosis' AND name='EpicBoon_Truesight'", (new,))
        return any("RESTACK" in x and "EpicBoon_Truesight" in x for x in str(lint.lint_stats(store, active, "apotheosis", 2000)).split("\n"))
    finally:
        store.db.execute("ROLLBACK TO probe")
        store.db.execute("RELEASE probe")


if __name__ == "__main__":
    s, a = server._testing_store(["dnd55e", "apotheosis"])
    assert flagged(s, a, "ApplyStatus(SELF,TRUESIGHT,100,-1)"), "the shipped bug isn't caught"
    assert not flagged(s, a, "RemoveStatus(SELF,TRUESIGHT);ApplyStatus(SELF,EPIC_TRUESIGHT,100,-1)"), "the fix is flagged"
    print("lint_restack: PASS")

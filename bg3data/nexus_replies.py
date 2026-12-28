"""Read and answer the comments and bug reports on a layer's Nexus page, through the signed-in automation Edge (nexus_web open).

  python -m bg3data.nexus_replies list LAYER                      comments and bug reports, with ids and whether they are answered
  python -m bg3data.nexus_replies reply LAYER FILE.json [--apply] {"posts": {"<comment id>": "text"},
                                                                   "bugs": {"<bug id>": {"text": "...", "status": "Fixed"}}}
Dry run unless --apply. Something already answered with the same text is skipped, so a run can be repeated after a failure.
Page facts (2026-12-28): each bug needs a fresh page (opening one right after another leaves no editor); a posted bug reply also
adds a hidden "edit" copy of its text; a "security verification" page shows no Log in button either, so look for that button only once the tab's rows are there.
"""
import json
import sys
import time

from . import nexus_web


def _open(b, nx, tab, row):
    b.js(f"location.href='https://www.nexusmods.com/baldursgate3/mods/{nx['mod']}?tab={tab}'; 1")
    time.sleep(1.5)
    for _ in range(20):
        try:
            if b.js(f"document.readyState==='complete' && location.href.includes('tab={tab}') && document.querySelectorAll('{row}').length"):
                break
        except RuntimeError:
            pass                            # the page is changing under the script
        time.sleep(1)
    else:
        raise RuntimeError(f"the {tab} tab didn't load - look at the Edge window (security verification?)")
    time.sleep(1)
    # only meaningful now that the tab's own rows are there
    if b.js("[...document.querySelectorAll('a,button')].some(e=>/^log ?in$/i.test(e.innerText.trim()))"):
        raise RuntimeError("not signed in to Nexus in the automation Edge window - the user has to log in there")


def comments(b):
    return json.loads(b.js("""JSON.stringify([...document.querySelectorAll('li.comment')].map(e=>({id:e.id.replace('comment-',''),
        parent:((e.parentElement.closest('li.comment')||{}).id||'').replace('comment-',''),
        name:(e.querySelector('.comment-name')||{innerText:''}).innerText.trim().split('\\n')[0],
        text:(e.querySelector('.comment-content-text')||{innerText:''}).innerText.trim()})))"""))


def bugs(b):
    return json.loads(b.js("""JSON.stringify([...document.querySelectorAll('tr.mod-issue-row')].map(e=>({id:e.dataset.issueId,
        title:(e.querySelector('.issue-title')||e).innerText.trim(),
        status:(e.querySelector('[id^=issueStatus_]')||{innerText:''}).innerText.trim()})))"""))


def _wait(cond, seconds):
    for _ in range(int(seconds * 2)):
        if cond():
            return True
        time.sleep(0.5)
    return False


def _fill(b, form, post, text):
    sel = f"#{form} .wysibb-text-editor"
    if not _wait(lambda: b.js(f"!!document.querySelector('{sel}')"), 12):
        return "the editor didn't open"
    b.js(f"(()=>{{document.querySelector('{sel}').innerText={json.dumps(text)}; $('#{post}').sync(); return 1}})()")
    v = b.js(f"$('#{post}').val()") or ""
    return None if v[:40] == text[:40] else f"the editor kept {v[:40]!r}"


def _post(b, cid, text, apply):
    rows = comments(b)
    c = next((r for r in rows if r["id"] == cid), None)
    if not c:
        return "no such comment on the first page"
    there = lambda: any(r["parent"] == cid and text[:60] in r["text"] for r in comments(b))
    if there():
        return f"{c['name']}: already answered"
    if not apply:
        return f"{c['name']}: would reply to {c['text'][:70]!r}"
    b.js(f"loadWYSIBBFor('add',{int(cid)}); 1")
    err = _fill(b, f"add-comment-form-{cid}", f"add-comment-post-{cid}", text)
    if err:
        return f"{c['name']}: FAILED, {err}"
    b.js(f"document.querySelector('#submit-add-comment-{cid}').click(); 1")
    return f"{c['name']}: " + ("posted" if _wait(there, 16) else "FAILED? the reply didn't appear - look before posting again")


def _bug(b, nx, bid, text, status, apply):
    _open(b, nx, "bugs", "tr.mod-issue-row")
    row = next((r for r in bugs(b) if r["id"] == bid), None)
    if not row:
        return "no such bug"
    b.js(f"loadIssueReplies({int(bid)}); 1")
    if not _wait(lambda: b.js(f"!!document.querySelector('#add-bug-reply-form-{bid} .wysibb-text-editor')"), 12):
        return f"{row['title'][:50]}: FAILED, the report didn't open"
    time.sleep(1.5)
    there = lambda: b.js("[...document.querySelectorAll('[id^=bug-reply-tile-] .comment-content')]"
                         f".some(c=>c.className==='comment-content'&&c.textContent.includes({json.dumps(text[:60])}))")
    done = []
    if there():
        done.append("already answered")
    elif not apply:
        done.append("would reply")
    else:
        err = _fill(b, f"add-bug-reply-form-{bid}", f"add-bug-reply-post-{bid}", text)
        if err:
            return f"{row['title'][:50]}: FAILED, {err}"
        b.js(f"$('#submit-add-bug-reply-form-{bid}').trigger('click'); 1")
        if not _wait(there, 14):
            return f"{row['title'][:50]}: FAILED? the reply didn't appear - look before posting again"
        done.append("posted")
    if status and row["status"] != status:
        if apply:
            b.js(f"(()=>{{const s=document.querySelector('#changeissuestatus_{bid}'); const o=[...s.options].find(o=>o.text.trim()==={json.dumps(status)});"
                 "if(!o) throw new Error('no such status'); $(s).val(o.value).trigger('change'); return 1})()")
            time.sleep(4)                   # it saves in the background: leaving the page at once lost it
            _open(b, nx, "bugs", "tr.mod-issue-row")
            now = next(r["status"] for r in bugs(b) if r["id"] == bid)
            done.append(f"status {now}" if now == status else f"FAILED, status is still {now}")
        else:
            done.append(f"would set {row['status']} -> {status}")
    return f"{row['title'][:50]}: {', '.join(done)}"


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="python -m bg3data.nexus_replies")
    ap.add_argument("cmd", choices=["list", "reply"])
    ap.add_argument("layer")
    ap.add_argument("file", nargs="?")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    nx = nexus_web._nexus_entry(a.layer)
    plan = json.load(open(a.file, encoding="utf-8")) if a.cmd == "reply" else {}
    b, failed = nexus_web.Browser(), False
    try:
        b.ensure_tab()
        if a.cmd == "list" or plan.get("posts"):
            _open(b, nx, "posts", "li.comment")
        if a.cmd == "list":
            rows = comments(b)
            for r in rows:
                n = sum(x["parent"] == r["id"] for x in rows)
                print(f"{'  ' if r['parent'] else ''}{r['id']} {r['name']}{'' if r['parent'] else f' ({n} replies)'}: {' '.join(r['text'].split())[:160]}", flush=True)
            _open(b, nx, "bugs", "tr.mod-issue-row")
            for r in bugs(b):
                print(f"bug {r['id']} [{r['status']}] {r['title']}")
            return 0
        jobs = [(k, lambda k=k, t=t: _post(b, k, t, a.apply)) for k, t in plan.get("posts", {}).items()]
        jobs += [(k, lambda k=k, v=v: _bug(b, nx, k, v["text"], v.get("status"), a.apply)) for k, v in plan.get("bugs", {}).items()]
        for k, job in jobs:
            r = job()
            failed = failed or "FAILED" in r or r.startswith("no such")
            print(k, r, flush=True)
    finally:
        b.close()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

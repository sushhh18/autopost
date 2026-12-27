"""Comment helper for the page (official Instagram API only, own account only).
1. New reel: posts the first comment (a question) once.
2. Someone comments the reel's keyword: sends them ONE private reply (DM), then a short public reply.
3. Someone replies anything to that DM ("Haan", "PDF", an emoji): sends them that reel's guide as a PDF attachment, once
   (Instagram allows this for 24 hours after their message). Writing "PDF" again gets it again.
A comment or chat that already has our answer is never touched again, so no state file is needed.
4. WATCH_MIN: after the first pass it stays that many minutes and looks again every minute, so new comments get a quick answer.
Env: IG_ACCESS_TOKEN, IG_USER_ID, WATCH_MIN, ONLY_IF_BUSY=1 (stay only if somebody was answered), DRY_RUN=1 (only report). Logs show counts only (the repo is public)."""
import json, os, random, re, sys, time
from datetime import datetime, timezone
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent.parent
API = os.environ.get("IG_API_BASE") or f"https://graph.instagram.com/{os.environ.get('GRAPH_VERSION') or 'v26.0'}"
TOKEN, IG_ID = os.environ["IG_ACCESS_TOKEN"], os.environ["IG_USER_ID"]
DRY = os.environ.get("DRY_RUN", "").lower() in ("1", "true")
PAGES = os.environ.get("PAGES_BASE", "").rstrip("/")
MAX_DM = 40                 # per run
COMMENT_DAYS = 6.5          # Instagram allows a private reply for 7 days
PAUSE = float(os.environ.get("PAUSE", "3"))
WATCH = float(os.environ.get("WATCH_MIN") or 0)
EVERY = float(os.environ.get("WATCH_EVERY", "60"))      # seconds between two looks
OWN, OUR_TEXTS = {str(IG_ID)}, set()
CHATS, MSGS = {}, {}        # chats and messages we already read in this run
DONE = set()                # answered in this run; Instagram can take a while to show our own replies


class IGError(Exception):
    pass


def call(method, path, body=None, **params):
    r = requests.request(method, f"{API}/{path}", params=params, json=body,
                         headers={"Authorization": f"Bearer {TOKEN}"}, timeout=40)
    try:
        d = r.json()
    except ValueError:
        raise IGError(f"HTTP {r.status_code}")
    if r.status_code >= 400 or "error" in d:
        e = d.get("error", {})
        raise IGError(f"code {e.get('code')}/{e.get('error_subcode')}: {e.get('message', '')[:160]}")
    return d


def age_days(ts):
    ts = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", ts.replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds() / 86400


def comments(media):
    out, after = [], None
    for _ in range(20):
        p = dict(fields="id,text,timestamp,username,replies.limit(50){id,username,text}", limit=50)
        if after:
            p["after"] = after
        d = call("GET", f"{media}/comments", **p)
        out += d.get("data", [])
        after = d.get("paging", {}).get("cursors", {}).get("after") if d.get("paging", {}).get("next") else None
        if not after:
            break
    return out


def answered_before(c, me, ours):
    """Is one of our replies already under this comment? Instagram often leaves the name out of the list, so the text counts too."""
    return any((q.get("username") or me).lower() == me or (q.get("text") or "").strip() in ours for q in c.get("replies", {}).get("data", []))


def wants(text, words):
    t = f" {re.sub(r'[^0-9a-z\u0900-\u097f]+', ' ', (text or '').lower())} "
    return any(f" {w.lower()} " in t for w in words)


def dm_text(r):
    """With pdf_base.txt in the repo the first DM carries the link itself: Meta lets us send only this one message to most people."""
    f = ROOT / "pdf_base.txt"
    base = f.read_text(encoding="utf-8").strip().rstrip("/") if f.exists() else ""
    if not base or not r.get("pdf"):
        return r["dm"]
    keep = [x for x in r["dm"].split("\n") if 'likh kar reply kar do' not in x]
    return "\n".join(keep).rstrip() + f"\n\n📄 Poori PDF yahan hai, free:\n{base}/{r['pdf'].split('/')[-1]}"


def say(line):
    print(line, flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(line + "\n\n")


def mine(m, me):
    """Did we write this message? Names are sometimes missing, so our own ids and our own texts count too."""
    f, t = m.get("from") or {}, (m.get("message") or "").strip()
    return (f.get("username") or "").lower() == me or str(f.get("id")) in OWN or (len(t) > 30 and any(t.startswith(x) for x in OUR_TEXTS))


def thread(cid, me):
    """The newest messages of one chat, oldest first; None if nothing changed since our last look.
    The list gives only ids, so every message is asked for by itself."""
    ids = sorted(call("GET", cid, fields="messages").get("messages", {}).get("data", []), key=lambda m: m.get("created_time", ""), reverse=True)
    time.sleep(0.4 if PAUSE else 0)
    if not ids or CHATS.get(cid) == ids[0]["id"]:
        return None
    out = []
    for m in ids[:8]:
        if m["id"] not in MSGS:
            MSGS[m["id"]] = call("GET", m["id"], fields="id,created_time,from,to,message")
            time.sleep(0.5 if PAUSE else 0)              # Instagram allows 2 of these a second
        out.append(MSGS[m["id"]])
        if len(out) == 1 and mine(out[0], me):           # we wrote last: no need to read the rest
            break
    CHATS[cid] = ids[0]["id"]
    return sorted(out, key=lambda m: m["created_time"])


def pdf_replies(rules, me, latest, quiet=False):
    """They wrote after our DM and we have not answered yet -> send that reel's guide."""
    pdfs = [r for r in rules.values() if r.get("pdf")]
    if not pdfs:
        return 0
    newest = max((n for n, r in rules.items() if r.get("pdf") and n in latest), key=lambda n: latest[n]["posted_at"], default=None)
    n, waiting = 0, 0
    convs = call("GET", "me/conversations", platform="instagram", limit=50, fields="id,updated_time").get("data", [])
    fresh = [c for c in convs if not c.get("updated_time") or age_days(c["updated_time"]) < 0.95]
    look, theirs = 0, 0
    for conv in fresh[:40]:
        try:
            ms = thread(conv["id"], me)
        except IGError as ex:
            print("  chat not readable:", ex)
            continue
        if ms is None:
            continue                                    # nothing new in this chat
        look += 1
        if not ms or mine(ms[-1], me):
            continue                                    # we wrote last: nothing is waiting
        theirs += 1
        tail = []
        while ms and not mine(ms[-1], me):
            tail.append(ms.pop())
        ask = next((m for m in tail if wants(m.get("message"), ["pdf", "पीडीएफ"])), None)
        # newest of our messages that is a reel DM, and what we wrote after it
        idx, rule = next(((i, r) for i in range(len(ms) - 1, -1, -1) for r in pdfs
                          if (ms[i].get("message") or "").startswith(r["dm"][:40])), (None, None))
        if rule is None:
            if not ask:
                continue                                # a normal chat, not ours to answer
            rule = rules[newest] if newest else pdfs[0]      # they wrote "PDF" on their own: newest reel's guide
        elif not ask:
            if "http" in (ms[idx].get("message") or "") or any(mine(m, me) for m in ms[idx + 1:]):
                continue                                # this guide was already sent
            ask = tail[0]
        if age_days(ask["created_time"]) > 0.95 or ask["id"] in DONE:
            continue
        waiting += 1
        if DRY:
            continue
        DONE.add(ask["id"])
        try:
            call("POST", f"{IG_ID}/messages", body={"recipient": {"id": ask["from"]["id"]}, "message": {
                "attachment": {"type": "file", "payload": {"url": f"{PAGES}/{rule['pdf']}"}}}})
            n += 1
        except IGError as ex:
            print(f"  PDF not sent, {age_days(ask['created_time']) * 1440:.0f} min after they wrote; sender name given: {bool((ask.get('from') or {}).get('username'))}; "
                  f"their messages: {len(tail)}, ours before: {len(ms)}; {ex}")
        time.sleep(PAUSE)
    if look or not quiet:                               # counts only, no names
        print(f"chats: {len(convs)} seen by the app, {len(fresh)} from today, {look} new, {theirs} waiting for us, {waiting} want a PDF")
    return n


def main(max_age=30, quiet=False):
    """One look at comments and chats. Returns how many answers went out."""
    rules = json.loads((ROOT / "comment_rules.json").read_text(encoding="utf-8"))
    for name, r in rules.items():
        if "dm" in r and len(dm_text(r).encode()) > 1000:
            sys.exit(f"{name}: DM text is over 1000 bytes")
    who = call("GET", "me", fields="id,user_id,username")
    me = who["username"].lower()
    OWN.update(str(who[k]) for k in ("id", "user_id") if who.get(k))
    OUR_TEXTS.update(r["dm"][:40] for r in rules.values() if "dm" in r)
    latest = {}
    for p in json.loads((ROOT / "posted.json").read_text(encoding="utf-8")):
        latest[p["item"]] = p
        fc = ROOT / "posted" / p["item"] / "first_comment.txt"      # news reels bring their own first comment
        if p["item"] not in rules and age_days(p["posted_at"]) < 1.5 and fc.exists():
            rules[p["item"]] = {"first_comment": fc.read_text(encoding="utf-8").strip()}
    sent, failed, seen = 0, 0, 0
    for name, r in rules.items():
        p = latest.get(name)
        if not p or not p.get("media_id") or age_days(p["posted_at"]) > max_age:
            continue
        cs = comments(p["media_id"])
        own = [c for c in cs if (c.get("username") or "").lower() == me]
        others = [c for c in cs if (c.get("username") or "").lower() != me]
        seen += len(others)
        try:                                            # does Instagram hide comments from the app? (happens while the app is not Live)
            total = call("GET", p["media_id"], fields="comments_count").get("comments_count", 0)
        except IGError:
            total = None
        shown = len(cs) + sum(len(c.get("replies", {}).get("data", [])) for c in cs)
        blind = total is None or (total > 0 and not cs)  # we cannot see what is there, so never add a comment of our own
        if not quiet:
            print(f"{name}: {len(others)} comments")
            if total and total > shown:
                say(f"DHYAN DO: reel pe {total} comments hain, app ko sirf {shown} dikhe. Meta app shayad abhi Live nahi hai.")
        if r.get("first_comment") and not own and age_days(p["posted_at"]) < 1.5 and name not in DONE and not blind:
            print("  first comment:", "would post" if DRY else "posting")
            if not DRY:
                DONE.add(name)
                call("POST", f"{p['media_id']}/comments", message=r["first_comment"])
        if "dm" not in r:
            continue
        ours = {t.strip() for t in r["reply_ok"] + [r["reply_fail"]]}
        done = {(c.get("username") or c["id"]).lower() for c in others if answered_before(c, me, ours)}
        todo = []
        for c in sorted(others, key=lambda c: c["timestamp"]):
            u = (c.get("username") or c["id"]).lower()
            if u in done or (name, u) in DONE or not wants(c.get("text"), r["words"]) or age_days(c["timestamp"]) > COMMENT_DAYS:
                continue
            done.add(u)
            todo.append(c)
        if todo or not quiet:
            print(f"  keyword: {len(todo)} waiting")
        if DRY:
            continue
        for c in todo:
            if sent + failed >= MAX_DM:
                break
            DONE.add((name, (c.get("username") or c["id"]).lower()))
            try:
                call("POST", f"{IG_ID}/messages", body={"recipient": {"comment_id": c["id"]}, "message": {"text": dm_text(r)}})
                ok = True
            except IGError as ex:
                ok = False
                if "/2534023" in str(ex):                # this comment already got its DM: stay quiet
                    print("  already answered earlier")
                    continue
                print("  DM not sent:", ex)
                if re.match(r"code (4|17|32|613|190|10|200|3)/", str(ex)):   # rate limit, token or permission: stop, retry next run
                    print("::warning::stopped, see the message above")
                    sys.exit(1)
            call("POST", f"{c['id']}/replies", message=random.choice(r["reply_ok"]) if ok else r["reply_fail"])
            sent, failed = sent + ok, failed + (not ok)
            time.sleep(PAUSE)
    if not quiet:
        say("Comment permission: OK")
    guides = 0
    try:
        guides = pdf_replies(rules, me, latest, quiet)
        if not quiet:
            say("DM permission: OK")
    except IGError as ex:
        say(f"DM permission: NAHI -> {ex}")
    if sent or failed or guides or not quiet:
        say(f"done: {seen} comments seen, {sent} DMs sent, {failed} not deliverable, {guides} PDFs sent")
    return sent + guides


def newest_age():
    try:
        return min(age_days(p["posted_at"]) for p in json.loads((ROOT / "posted.json").read_text(encoding="utf-8")))
    except (ValueError, OSError):
        return 99


def watch():
    """Stay a while: long when a reel is fresh, short otherwise. Every answer keeps us 10 more minutes (up to the limit)."""
    start = time.time()
    limit = start + WATCH * 60
    end = limit if newest_age() < 3 / 24 else min(limit, start + 10 * 60)
    total, bad = 0, 0
    while time.time() + EVERY <= end:
        time.sleep(EVERY)
        try:
            n = main(max_age=3, quiet=True)
            total, bad = total + n, 0
            if n:
                end = max(end, min(limit, time.time() + 600))
        except (IGError, requests.RequestException) as ex:
            bad += 1
            print("  look failed:", type(ex).__name__, ex if isinstance(ex, IGError) else "")
            if bad >= 5:
                raise
    say(f"watched {round((time.time() - start) / 60)} min, {total} more answers")


if __name__ == "__main__":
    try:
        answered = main()
        if WATCH and not DRY and (answered or not os.environ.get("ONLY_IF_BUSY")):
            watch()
    except IGError as ex:
        say(f"Check FAIL: {ex}")
        sys.exit(f"::error::Instagram: {ex}")

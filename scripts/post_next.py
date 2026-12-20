"""Publish the next approved reel from queue/ to Instagram.

Uses "Instagram API with Instagram Login" (graph.instagram.com) — no Facebook Page needed.
Flow: create REELS container (video_url) -> poll status -> media_publish -> move to posted/.

Env:
  IG_ACCESS_TOKEN   long-lived Instagram user token (GitHub secret)
  IG_USER_ID        your Instagram professional account id (GitHub secret)
  PAGES_BASE        public base URL where this repo is served, e.g. https://<user>.github.io/<repo>
  GRAPH_VERSION     optional, default v26.0
  DRY_RUN=1         optional: do everything except publish
"""
import json, os, pathlib, shutil, sys, time
from datetime import datetime, timezone
import requests

ROOT = pathlib.Path(__file__).resolve().parents[1]
QDIR = os.environ.get("QUEUE_DIR", "queue")          # "queue" = voice reels, "queue_short" = 15-sec 3D series
QUEUE, POSTED = ROOT / QDIR, ROOT / "posted"
LOG = ROOT / "posted.json"
VER = os.environ.get("GRAPH_VERSION", "v26.0")
API = f"https://graph.instagram.com/{VER}"
TOKEN = os.environ["IG_ACCESS_TOKEN"]
IG_ID = os.environ["IG_USER_ID"]
BASE = os.environ["PAGES_BASE"].rstrip("/")
DRY = os.environ.get("DRY_RUN") == "1"


def die(msg):
    print(f"::error::{msg}")
    sys.exit(1)


def call(method, path, _soft=False, _tries=1, **params):
    params["access_token"] = TOKEN
    for attempt in range(_tries):
        r = requests.request(method, f"{API}/{path}", data=params if method == "POST" else None,
                             params=params if method == "GET" else None, timeout=60)
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {"raw": r.text}
        if r.status_code < 400 and "error" not in body:
            return body
        err = body.get("error", body)
        msg = f"{method} {path} failed ({r.status_code}): {json.dumps(err)}"
        # code 1/2 or HTTP 5xx = Meta side, often temporary -> retry
        transient = r.status_code >= 500 or (isinstance(err, dict) and err.get("code") in (1, 2))
        if transient and attempt + 1 < _tries:
            print(f"  {msg} -> retry {attempt + 2}/{_tries} in 20s", flush=True); time.sleep(20); continue
        break
    if _soft:
        print(f"::warning::{msg} (sirf check tha, aage badh rahe hain)")
        return {}
    die(msg)


def next_item():
    items = sorted(p for p in QUEUE.iterdir() if p.is_dir() and (p / "reel.mp4").exists()) if QUEUE.exists() else []
    return items[0] if items else None


def wait_public(url, minutes=10):
    """GitHub Pages can take a minute or two to serve a freshly pushed file."""
    for _ in range(minutes * 4):
        r = requests.head(url, timeout=30, allow_redirects=True)
        if r.status_code == 200:
            return
        time.sleep(15)
    die(f"Video not publicly reachable: {url} (is GitHub Pages enabled?)")


def main():
    item = next_item()
    if not item:
        print("Queue empty — nothing to post today.")
        return
    caption = (item / "caption.txt").read_text(encoding="utf-8").strip() if (item / "caption.txt").exists() else ""
    if len(caption) > 2200:
        die("Caption longer than Instagram's 2200 char limit")
    import re as _re
    tags = _re.findall(r"(?<![\w&])#(?=\w*[A-Za-z])\w+", caption)  # "#2" jaisa number hashtag nahi hai
    if len(tags) > 5:
        die(f"{len(tags)} hashtags found. Instagram now allows max 5 per post (Dec 2025). Trim caption.txt")
    url = f"{BASE}/{QDIR}/{item.name}/reel.mp4"
    print(f"Next reel: {item.name}\nURL: {url}")
    wait_public(url)

    # sirf jaankari ke liye: fail ho to post mat roko
    limit = call("GET", f"{IG_ID}/content_publishing_limit", _soft=True, _tries=2, fields="quota_usage,config")
    if limit: print("Publishing quota:", json.dumps(limit.get("data", limit)))

    params = dict(media_type="REELS", video_url=url, caption=caption, share_to_feed="true")
    if (item / "cover.jpg").exists():
        params["cover_url"] = f"{BASE}/{QDIR}/{item.name}/cover.jpg"
        wait_public(params["cover_url"])
        print("Cover:", params["cover_url"])
    try:
        container = call("POST", f"{IG_ID}/media", _tries=3, **params)["id"]
    except SystemExit:
        if "cover_url" not in params:
            raise
        print("::warning::Instagram rejected cover_url, retrying without custom cover (first frame will be used)")
        params.pop("cover_url")
        container = call("POST", f"{IG_ID}/media", _tries=3, **params)["id"]
    print("Container:", container)

    # Instagram downloads + processes the video; poll until FINISHED
    for i in range(20):  # up to ~10 minutes
        time.sleep(30)
        status = call("GET", container, _tries=3, fields="status_code,status").get("status_code")
        print(f"  status[{i}]: {status}")
        if status == "FINISHED":
            break
        if status in ("ERROR", "EXPIRED"):
            die(f"Processing failed: {call('GET', container, fields='status')}")
    else:
        die("Timed out waiting for Instagram to process the video")

    if DRY:
        print("DRY_RUN=1 — container is ready but NOT published.")
        return

    media_id = call("POST", f"{IG_ID}/media_publish", creation_id=container)["id"]
    link = call("GET", media_id, fields="permalink").get("permalink", "")
    print(f"Published! {link}")

    POSTED.mkdir(exist_ok=True)
    shutil.move(str(item), str(POSTED / item.name))
    log = json.loads(LOG.read_text()) if LOG.exists() else []
    log.append({"item": item.name, "media_id": media_id, "permalink": link,
                "posted_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    LOG.write_text(json.dumps(log, indent=2) + "\n")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"posted={item.name}\npermalink={link}\n")


if __name__ == "__main__":
    main()

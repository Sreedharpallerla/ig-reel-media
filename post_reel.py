"""Instagram reel poster + small account tool. Works with both token types:
  - Unified Login / Facebook Login tokens (EAA...) -> graph.facebook.com
  - Instagram Login tokens (IGAA...)              -> graph.instagram.com
Override with IG_API_HOST in the env file if Meta changes this.

Credentials: .env holds shared values (IG_TOKEN, GITHUB_REPO); .env.<account> holds per-account values
(IG_USER_ID, CLIPS_DIR, optionally its own IG_TOKEN) and overrides .env.
Optional YT_CHANNEL=<name> in .env.<account> also uploads each posted clip to that YouTube channel (see youtube.py);
YT_MADE_FOR_KIDS=true declares the uploads as made for kids.
Optional ALSO_IG_USER_IDS=id1,id2 also posts each clip to those Instagram accounts (same token must cover them).
Optional GITHUB_RELEASE=owner/repo:tag pulls that release's clips into CLIPS_DIR each run and, only once
every clip in the release has posted to Instagram, deletes all of the release's files.

Usage: python post_reel.py --account NAME [command]
  post (default)      post the next clip from CLIPS_DIR (clipN.mp4 + clipN.txt caption + optional clipN.jpg cover)
  post --dry-run      show which clip would be posted, without posting
  check               read-only: profile, granted permissions, publishing quota
  posts               list recent posts
  insights MEDIA_ID   reel insights
  comments MEDIA_ID   list comments
  reply COMMENT_ID TEXT | hide COMMENT_ID | unhide COMMENT_ID | delete-comment COMMENT_ID

Instagram only fetches media from public URLs, so each clip is force-pushed alone to the `media`
branch of a public GitHub repo (orphan commit, so old clips don't pile up in history).
"""
import argparse, json, re, shutil, subprocess, sys, tempfile, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
VERSION = "v27.0"
BRANCH = "media"
TOKEN = ""  # set in main; scrubbed from anything logged or printed
API = ""
LOG = HERE / "post_log.csv"
POSTED_LIST = None  # set from POSTED_LIST in the env file; the cloud run keeps its memory of posted clips there


def read_env(path):
    env = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def scrub(s):
    return str(s).replace(TOKEN, "<token>") if TOKEN else str(s)


def log(clip, status, detail=""):
    new = not LOG.exists()
    detail = scrub(detail).replace('"', "'")
    with LOG.open("a", encoding="utf-8") as f:
        if new:
            f.write("time,clip,status,detail\n")
        f.write(f'{datetime.now():%Y-%m-%d %H:%M:%S},{clip},{status},"{detail}"\n')
    print(clip, status, detail)


def api(method, path, **params):
    """Graph call with the token in the Authorization header, never in the URL."""
    data = urllib.parse.urlencode(params)
    url = f"{API}/{path}" + (f"?{data}" if method != "POST" and data else "")
    req = urllib.request.Request(url, data=data.encode() if method == "POST" else None, method=method,
                                 headers={"Authorization": f"Bearer {TOKEN}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(scrub(f"{e.code} {e.read().decode(errors='replace')[:500]}")) from None


def natural_key(p):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", p.name)]


def next_clip(clips_dir):
    return next((m for m in sorted(clips_dir.glob("*.mp4"), key=natural_key) if caption_file(m)), None)


def caption_file(mp4):
    """clip.txt is the caption; clip.title is the fallback when there is no .txt."""
    return next((f for f in (mp4.with_suffix(".txt"), mp4.with_suffix(".title")) if f.exists()), None)


def git(cwd, *args):
    # Authenticate pushes with the GitHub CLI's login; no GitHub token stored here.
    cmd = ["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential", *args]
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"git {args[0]} failed: {r.stderr.strip()[:500]}")


def host(files, repo):
    """Force-push files as the only content of the media branch; return their raw URLs."""
    with tempfile.TemporaryDirectory() as d:
        git(d, "init", "-q", "-b", BRANCH)
        for f in files:
            shutil.copy2(f, d)
        git(d, "add", "-A")
        git(d, "-c", "user.name=post_reel", "-c", "user.email=post_reel@localhost", "commit", "-q", "-m", "media")
        git(d, "push", "-q", "-f", f"https://github.com/{repo}.git", f"HEAD:{BRANCH}")
    urls = [f"https://raw.githubusercontent.com/{repo}/{BRANCH}/{urllib.parse.quote(f.name)}" for f in files]
    for u in urls:  # wait until GitHub serves the new files
        for _ in range(30):
            try:
                urllib.request.urlopen(urllib.request.Request(u, method="HEAD"), timeout=20)
                break
            except urllib.error.URLError:
                time.sleep(5)
        else:
            raise RuntimeError(f"not reachable: {u}")
    return urls


def refresh_ig_token(token_file, stamp):
    """Instagram Login tokens last 60 days; refresh weekly. Unified Login token expiry is set in the
    Meta app configuration and isn't refreshable here."""
    global TOKEN
    if stamp.exists() and time.time() - stamp.stat().st_mtime < 7 * 86400:
        return
    try:
        new = api("GET", "refresh_access_token", grant_type="ig_refresh_token")["access_token"]
    except RuntimeError as e:
        log("-", "token_refresh_failed", e)
        return
    text = re.sub(r"(?m)^IG_TOKEN=.*$", lambda _: f"IG_TOKEN={new}", token_file.read_text(encoding="utf-8"))
    token_file.write_text(text, encoding="utf-8")
    TOKEN = new
    stamp.touch()


CLIP_EXTS = (".mp4", ".txt", ".jpg", ".title")


def gh(*args):
    r = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
    if r.returncode:
        raise RuntimeError(f"gh {args[0]} {args[1]} failed: {r.stderr.strip()[:300]}")
    return r.stdout


def release_assets(release):
    repo, tag = release.split(":")
    return repo, tag, [a["name"] for a in json.loads(gh("release", "view", tag, "-R", repo, "--json", "assets"))["assets"]]


def posted_stems(clips_dir):
    """Clips already posted: files in posted/ plus, in the cloud, the names in POSTED_LIST."""
    stems = {f.stem for f in (clips_dir / "posted").iterdir()} if (clips_dir / "posted").exists() else set()
    if POSTED_LIST and POSTED_LIST.exists():
        stems |= set(POSTED_LIST.read_text(encoding="utf-8").split())
    return stems


def sync_release(release, clips_dir):
    """Download release clips not yet queued, posted or failed into the queue."""
    repo, tag, names = release_assets(release)
    have = {f.name for d in (clips_dir, clips_dir / "failed") if d.exists() for f in d.iterdir()}
    done = posted_stems(clips_dir)
    missing = [n for n in names if n not in have and Path(n).stem not in done]
    if missing:
        gh("release", "download", tag, "-R", repo, "-D", str(clips_dir), *[a for n in missing for a in ("-p", n)])
        log("-", "synced", f"{len(missing)} files from {release}")


def cleanup_release(release, clips_dir):
    """Once every clip in the release has posted, delete all its files (local copies stay in posted/).
    A failed clip keeps the whole release in place."""
    repo, tag, names = release_assets(release)
    names = [n for n in names if Path(n).suffix in CLIP_EXTS]  # only clip files; any other asset (e.g. code) is never deleted
    posted = posted_stems(clips_dir)
    if not names or any(Path(n).stem not in posted for n in names):
        return
    for n in names:
        gh("release", "delete-asset", tag, n, "-R", repo, "-y")
    log("-", "release_emptied", f"all {len(names)} files posted; deleted from {release}")


def move(mp4, sub):
    dest = mp4.parent / sub
    dest.mkdir(exist_ok=True)
    for ext in CLIP_EXTS:
        f = mp4.with_suffix(ext)
        if f.exists():
            shutil.move(str(f), str(dest / f.name))


def wait_ready(container):
    """Poll a container until Instagram finishes processing; returns FINISHED, ERROR or EXPIRED."""
    for _ in range(30):  # up to ~10 minutes of processing
        time.sleep(20)
        code = api("GET", container, fields="status_code,status").get("status_code")
        if code in ("FINISHED", "ERROR", "EXPIRED"):
            return code
    raise RuntimeError("processing timed out")


def post(env, ig, dry_run):
    clips_dir = Path(env["CLIPS_DIR"])
    release = env.get("GITHUB_RELEASE")  # owner/repo:tag
    if release:  # download only; safe in a dry run too
        try:
            sync_release(release, clips_dir)
        except Exception as e:
            log("-", "sync_error", e)  # still post whatever is already queued
    mp4 = next_clip(clips_dir)
    if not mp4:
        log("-", "queue_empty")
        return
    caption = re.sub(r"(?mi)^license:.*\n?", "", caption_file(mp4).read_text(encoding="utf-8")).strip()
    cover = mp4.with_suffix(".jpg")
    files = [mp4] + ([cover] if cover.exists() else [])
    if dry_run:
        print(f"next: {mp4.name}\ncover: {cover.exists()}\ncaption:\n{caption}")
        return
    try:
        urls = host(files, env["GITHUB_REPO"])
        params = dict(media_type="REELS", video_url=urls[0], caption=caption, share_to_feed="true")
        if len(urls) > 1:
            params["cover_url"] = urls[1]
        container = api("POST", f"{ig}/media", **params)["id"]
        # Extra accounts get the same reel; their containers process alongside the main one.
        extra = {}
        for other in filter(None, (s.strip() for s in env.get("ALSO_IG_USER_IDS", "").split(","))):
            try:
                extra[other] = api("POST", f"{other}/media", **params)["id"]
            except RuntimeError as e:
                log(mp4.name, f"error@{other}", e)
        status = wait_ready(container)
        if status != "FINISHED":
            log(mp4.name, "rejected", status)
            move(mp4, "failed")  # Instagram rejected this clip; skip it so the queue keeps moving
            sys.exit(1)
        media_id = api("POST", f"{ig}/media_publish", creation_id=container)["id"]
    except Exception as e:
        log(mp4.name, "error", e)  # token/network/GitHub problem: leave the clip queued for the next run
        sys.exit(1)
    log(mp4.name, "posted", media_id)
    for other, cid in extra.items():  # failures on extra accounts are logged and never block the main one
        try:
            status = wait_ready(cid)
            if status != "FINISHED":
                raise RuntimeError(f"processing {status}")
            log(mp4.name, f"posted@{other}", api("POST", f"{other}/media_publish", creation_id=cid)["id"])
        except Exception as e:
            log(mp4.name, f"error@{other}", e)
    if env.get("YT_CHANNEL"):  # YouTube failures (quota, auth) are logged but never block Instagram
        try:
            import youtube
            vid = youtube.upload(env["YT_CHANNEL"], mp4, caption, env.get("YT_MADE_FOR_KIDS", "").lower() == "true")
            log(mp4.name, "youtube_posted", vid)
        except Exception as e:
            log(mp4.name, "youtube_error", e)
    move(mp4, "posted")
    if POSTED_LIST:
        with POSTED_LIST.open("a", encoding="utf-8") as f:
            f.write(mp4.stem + "\n")
    if release:
        try:
            cleanup_release(release, clips_dir)
        except Exception as e:
            log(mp4.name, "release_delete_error", e)


def show(obj):
    print(scrub(json.dumps(obj, indent=2, ensure_ascii=False)))


def main():
    global TOKEN, API, LOG, POSTED_LIST
    p = argparse.ArgumentParser()
    p.add_argument("--account", required=True, help="name of the .env.<account> file")
    p.add_argument("command", nargs="?", default="post")
    p.add_argument("args", nargs="*")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()

    acct_file = HERE / f".env.{a.account}"
    if not acct_file.exists():
        sys.exit(f"missing {acct_file.name}")
    acct = read_env(acct_file)
    env = {**read_env(HERE / ".env"), **acct}
    TOKEN, ig = env["IG_TOKEN"], env["IG_USER_ID"]
    instagram_login = TOKEN.startswith("IG")
    API = f"https://{env.get('IG_API_HOST') or ('graph.instagram.com' if instagram_login else 'graph.facebook.com')}/{VERSION}"
    LOG = HERE / f"post_log.{a.account}.csv"
    POSTED_LIST = HERE / env["POSTED_LIST"] if env.get("POSTED_LIST") else None
    if instagram_login and a.command == "post" and not a.dry_run:
        refresh_ig_token(acct_file if "IG_TOKEN" in acct else HERE / ".env", HERE / f".token_refreshed.{a.account}")

    c, x = a.command, a.args
    if c == "post":
        post(env, ig, a.dry_run)
    elif c == "check":
        show({"host": API, "profile": api("GET", ig, fields="id,username,media_count")})
        if not instagram_login:  # /me/permissions exists only on graph.facebook.com
            perms = api("GET", "me/permissions")["data"]
            show({"granted": [q["permission"] for q in perms if q["status"] == "granted"]})
        show({"publishing_limit": api("GET", f"{ig}/content_publishing_limit", fields="quota_usage,config")})
    elif c == "posts":
        show(api("GET", f"{ig}/media", fields="id,caption,media_product_type,timestamp,permalink,like_count,comments_count", limit=25))
    elif c == "insights":
        show(api("GET", f"{x[0]}/insights", metric="views,reach,likes,comments,shares,saved,total_interactions"))
    elif c == "comments":
        show(api("GET", f"{x[0]}/comments", fields="id,text,username,timestamp,hidden"))
    elif c == "reply":
        show(api("POST", f"{x[0]}/replies", message=" ".join(x[1:])))
    elif c in ("hide", "unhide"):
        show(api("POST", x[0], hide="true" if c == "hide" else "false"))
    elif c == "delete-comment":
        show(api("DELETE", x[0]))
    else:
        sys.exit(f"unknown command {c}")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:  # API errors: print Meta's message, not a traceback
        sys.exit(f"error: {e}")

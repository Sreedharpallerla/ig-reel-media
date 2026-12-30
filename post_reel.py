"""Instagram reel poster + small account tool. Works with both token types:
  - Unified Login / Facebook Login tokens (EAA...) -> graph.facebook.com
  - Instagram Login tokens (IGAA...)              -> graph.instagram.com
Override with IG_API_HOST in the env file if Meta changes this.

Credentials: .env holds shared values (IG_TOKEN, GITHUB_REPO); .env.<account> holds per-account values
(IG_USER_ID, CLIPS_DIR, optionally its own IG_TOKEN) and overrides .env.
Optional YT_CHANNEL=<name> in .env.<account> also uploads each posted clip to that YouTube channel, through Zernio if
it is in ZERNIO_YT below, else with its own Google login (see youtube.py);
YT_MADE_FOR_KIDS=true declares the uploads as made for kids.
Optional ALSO_IG_USER_IDS=id1,id2 also posts each clip to those Instagram accounts. They use IG_TOKEN unless
IG_TOKEN_<id>=... gives that account its own token (e.g. an Instagram Login IGAA token).
shortcut: an IG_TOKEN_<id> Instagram Login token is not auto-refreshed (60-day life); regenerate it before then.
Optional ZERNIO_ACCOUNTS=<ig id>:<zernio account id>,... posts to those accounts through Zernio (ZERNIO_API_KEY in .env).
Optional GITHUB_RELEASE=owner/repo:tag pulls that release's clips into CLIPS_DIR each run and permanently deletes
a clip's files from the release once it has posted to every destination (needs BACKLOG). A tag of review-* uses the
dated releases review-YYYY-MM-DD, newest first. SKIP_CAPTION=text leaves out clips whose caption file contains it.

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
ZERNIO_KEY = ""
ZERNIO_ACCOUNTS = {}  # IG account ID -> Zernio account ID, from ZERNIO_ACCOUNTS; these never use a Meta token
ZERNIO_YT = {"TheUnknownFeed2026": "6b2365f12edd2e5d01ca93b7"}  # YT_CHANNEL -> Zernio account ID; others use youtube.py
# In the caption's Source line. 1994 TV series (Marvel/Disney), no permission to repost: never posted anywhere.
# BLOCKED = "spider-mantheanimatedseries"
BACKLOG = None  # set from BACKLOG in the env file: missed posts to retry first


def read_env(path):
    env = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


ACCOUNT_TOKENS = {}  # IG account ID -> its own token, from IG_TOKEN_<id> lines; others use TOKEN


def scrub(s):
    s = str(s)
    for t in [TOKEN, ZERNIO_KEY, *ACCOUNT_TOKENS.values()]:
        if t:
            s = s.replace(t, "<token>")
    return s


def token_for(ig):
    return ACCOUNT_TOKENS.get(ig, TOKEN)


def api_base(token):
    """Instagram Login tokens (IG...) use graph.instagram.com; Unified/Facebook Login tokens graph.facebook.com."""
    if token == TOKEN:
        return API
    return f"https://{'graph.instagram.com' if token.startswith('IG') else 'graph.facebook.com'}/{VERSION}"


def log(clip, status, detail=""):
    new = not LOG.exists()
    detail = scrub(detail).replace('"', "'")
    with LOG.open("a", encoding="utf-8") as f:
        if new:
            f.write("time,clip,status,detail\n")
        f.write(f'{datetime.now():%Y-%m-%d %H:%M:%S},{clip},{status},"{detail}"\n')
    print(clip, status, detail)


def api(method, path, _token=None, **params):
    """Graph call with the token in the Authorization header, never in the URL.
    _token: another account's own token (default: the main TOKEN)."""
    token = _token or TOKEN
    data = urllib.parse.urlencode(params)
    url = f"{api_base(token)}/{path}" + (f"?{data}" if method != "POST" and data else "")
    req = urllib.request.Request(url, data=data.encode() if method == "POST" else None, method=method,
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(scrub(f"{e.code} {e.read().decode(errors='replace')[:500]}")) from None


def natural_key(p):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", p.name)]


def next_clip(clips_dir):
    return next((m for m in sorted(clips_dir.glob("*.mp4"), key=natural_key) if caption_file(m) and not is_blocked(m)), None)


def is_blocked(mp4):
    return BLOCKED in caption_file(mp4).read_text(encoding="utf-8").lower()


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


def releases(release, old=False):
    """Releases to take new clips from. owner/repo:review is that one; owner/repo:review-* is every dated
    review-YYYY-MM-DD, newest first. old=True adds the other kind, whose clips may still be in the backlog."""
    repo, tag = release.split(":")
    base, star = tag.removesuffix("-*"), tag.endswith("-*")
    if not star and not old:
        return [release]
    tags = [t["tagName"] for t in json.loads(gh("release", "list", "-R", repo, "-L", "200", "--json", "tagName"))]
    dated = sorted((t for t in tags if re.fullmatch(re.escape(base) + r"-\d{4}-\d\d-\d\d", t)), reverse=True)
    plain = [base] if base in tags else []
    return [f"{repo}:{t}" for t in ((dated + (plain if old else [])) if star else plain + dated)]


def release_assets(release):
    repo, tag = release.split(":")
    return repo, tag, [a["name"] for a in json.loads(gh("release", "view", tag, "-R", repo, "--json", "assets"))["assets"]]


def posted_stems(clips_dir):
    """Clips already posted: files in posted/ plus, in the cloud, the names in POSTED_LIST."""
    stems = {f.stem for f in (clips_dir / "posted").iterdir()} if (clips_dir / "posted").exists() else set()
    if POSTED_LIST and POSTED_LIST.exists():
        stems |= set(POSTED_LIST.read_text(encoding="utf-8").split())
    return stems


def sync_release(release, clips_dir, skip=""):
    """Download release clips not yet queued, posted or failed into the queue. Clips whose caption file contains
    `skip` are left out: captions come first, so their videos are never downloaded."""
    repo, tag, names = release_assets(release)
    have = {f.name for d in (clips_dir, clips_dir / "failed") if d.exists() for f in d.iterdir()}
    done = posted_stems(clips_dir)
    missing = [n for n in names if n not in have and Path(n).stem not in done]
    texts = [n for n in missing if n.endswith(".txt")]
    download = lambda files: files and gh("release", "download", tag, "-R", repo, "-D", str(clips_dir), *[a for n in files for a in ("-p", n)])
    download(texts)
    held = {f.stem for f in clips_dir.glob("*.txt")
            if is_blocked(f) or (skip and skip in f.read_text(encoding="utf-8"))}
    rest = [n for n in missing if n not in texts and Path(n).stem not in held]
    download(rest)
    if texts or rest:
        log("-", "synced", f"{len(texts) + len(rest)} files from {release}; {len(held)} clips left out")


def cleanup_release(release, clips_dir):
    """Permanently delete the release files of each clip that has reached every destination: recorded as posted
    and not waiting in the backlog. Unposted, failed and waiting clips stay, as does any non-clip file (e.g. code)."""
    if not (BACKLOG and BACKLOG.exists()):
        return  # without the backlog there is no record of what a destination missed
    repo, tag, names = release_assets(release)
    done = posted_stems(clips_dir) - {stem for _, stem in read_backlog()}
    names = [n for n in names if Path(n).suffix in CLIP_EXTS and Path(n).stem in done]
    for n in names:
        gh("release", "delete-asset", tag, n, "-R", repo, "-y")
    if names:
        log("-", "release_cleaned", f"{len(names)} files of {len({Path(n).stem for n in names})} fully posted clips deleted from {release}")


def try_cleanup(release, clips_dir):
    if release:
        try:
            for r in releases(release, old=True):
                cleanup_release(r, clips_dir)
        except Exception as e:
            log("-", "release_delete_error", e)  # retried after the next post


def move(mp4, sub):
    dest = mp4.parent / sub
    dest.mkdir(exist_ok=True)
    for ext in CLIP_EXTS:
        f = mp4.with_suffix(ext)
        if f.exists():
            shutil.move(str(f), str(dest / f.name))


def wait_ready(container, token=None):
    """Poll a container until Instagram finishes processing; returns FINISHED, ERROR or EXPIRED."""
    for _ in range(30):  # up to ~10 minutes of processing
        time.sleep(20)
        code = api("GET", container, _token=token, fields="status_code,status").get("status_code")
        if code in ("FINISHED", "ERROR", "EXPIRED"):
            return code
    raise RuntimeError("processing timed out")


def yt_upload(env, mp4, caption):
    if env["YT_CHANNEL"] in ZERNIO_YT:
        target = {"platform": "youtube", "accountId": ZERNIO_YT[env["YT_CHANNEL"]], "platformSpecificData": {
            "title": caption.splitlines()[0].strip()[:100] or mp4.stem, "visibility": "public",
            "madeForKids": env.get("YT_MADE_FOR_KIDS", "").lower() == "true"}}
        return zernio_publish(target, caption[:5000], host([mp4], env["GITHUB_REPO"])[0])
    import youtube
    return youtube.upload(env["YT_CHANNEL"], mp4, caption, env.get("YT_MADE_FOR_KIDS", "").lower() == "true")


def zernio(method, path, body=None):
    if not ZERNIO_KEY:
        raise RuntimeError("ZERNIO_API_KEY is not set")
    req = urllib.request.Request(f"https://zernio.com/api/v1/{path}", method=method,
                                 data=json.dumps(body).encode() if body else None,
                                 headers={"Authorization": f"Bearer {ZERNIO_KEY}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:  # publishNow publishes during the request
            return json.load(r)["post"]
    except urllib.error.HTTPError as e:
        text = e.read().decode(errors="replace")
        if e.code == 409:  # an earlier try got through (e.g. the connection dropped): use that post's result
            try:
                existing = json.loads(text)["details"]["existingPostId"]
            except (ValueError, KeyError, TypeError):
                existing = None
            if existing:
                return zernio("GET", f"posts/{existing}")
        raise RuntimeError(scrub(f"zernio {e.code} {text[:500]}")) from None


def zernio_reel(ig, params):
    """Publish an already hosted reel (reel_params) to an Instagram account connected in Zernio."""
    target = {"platform": "instagram", "accountId": ZERNIO_ACCOUNTS[ig], "platformSpecificData": {"shareToFeed": True}}
    if "cover_url" in params:
        target["platformSpecificData"]["instagramThumbnail"] = params["cover_url"]
    return zernio_publish(target, params["caption"], params["video_url"])


def zernio_publish(target, content, video_url):
    """Publish an already hosted video to one Zernio account and wait for the result; returns its URL."""
    post = zernio("POST", "posts", {"content": content, "publishNow": True, "platforms": [target],
                                    "mediaItems": [{"type": "video", "url": video_url}]})
    for _ in range(30):  # normally finished already; else wait, as the hosted file must stay up until then
        p = post["platforms"][0]
        if p.get("status") == "published":
            return p.get("platformPostUrl") or post["_id"]
        if p.get("status") in ("failed", "cancelled"):
            break
        time.sleep(20)
        post = zernio("GET", f"posts/{post['_id']}")
    raise RuntimeError(scrub(f"zernio {p.get('status')}: {p.get('errorCategory')} {p.get('errorMessage')}"))


def clip_caption(mp4):
    return re.sub(r"(?mi)^license:.*\n?", "", caption_file(mp4).read_text(encoding="utf-8")).strip()


def reel_params(mp4, repo):
    """Host the clip (and cover) publicly and return the Instagram container parameters."""
    cover = mp4.with_suffix(".jpg")
    urls = host([mp4] + ([cover] if cover.exists() else []), repo)
    params = dict(media_type="REELS", video_url=urls[0], caption=clip_caption(mp4), share_to_feed="true")
    if len(urls) > 1:
        params["cover_url"] = urls[1]
    return params


# Backlog: posts that missed one destination (YouTube limit, an unlinked Instagram account).
# Each line is "<target> <clip>", target = "youtube" or an Instagram account ID. Each run does one
# backlog item before any new clip, so missed posts catch up first.
def read_backlog():
    if not (BACKLOG and BACKLOG.exists()):
        return []
    return [tuple(l.split(None, 1)) for l in BACKLOG.read_text(encoding="utf-8").splitlines() if l.strip()]


def write_backlog(items):
    BACKLOG.write_text("".join(f"{t} {s}\n" for t, s in items), encoding="utf-8")


def add_backlog(target, stem):
    if BACKLOG and (target, stem) not in read_backlog():
        write_backlog(read_backlog() + [(target, stem)])


def fetch_clip(stem, clips_dir, release):
    """A posted clip's files: from posted/ on the laptop, else downloaded again from the release."""
    local = clips_dir / "posted" / f"{stem}.mp4"
    if local.exists():
        return local
    if not release:
        raise FileNotFoundError(f"{stem}: files not found")
    for r in releases(release, old=True):
        repo, tag, names = release_assets(r)
        wanted = [stem + e for e in CLIP_EXTS if stem + e in names]
        if f"{stem}.mp4" in wanted:
            break
    else:
        raise FileNotFoundError(f"{stem}: not in any release")
    dest = clips_dir / "backlog"
    dest.mkdir(parents=True, exist_ok=True)
    gh("release", "download", tag, "-R", repo, "-D", str(dest), "--clobber", *[a for n in wanted for a in ("-p", n)])
    return dest / f"{stem}.mp4"


def do_backlog(env, clips_dir, release):
    """Post one backlog item; a destination that fails is skipped for the rest of this run.
    A clip whose files are gone is only skipped itself, so the ones behind it still post."""
    items, blocked = read_backlog(), set()
    for target, stem in items:
        if target in blocked:
            continue
        try:
            if target in ZERNIO_ACCOUNTS:
                if not ZERNIO_KEY:
                    raise RuntimeError("ZERNIO_API_KEY is not set")
            elif target != "youtube":
                tok = token_for(target)
                api("GET", target, _token=tok, fields="id")  # cheap check that the account is reachable before downloading
            mp4 = fetch_clip(stem, clips_dir, release)
            if is_blocked(mp4):  # stays listed, so its release files are not deleted as fully posted
                log(mp4.name, f"blocked@{target}", "no permission to repost")
                continue
            if target == "youtube":
                log(mp4.name, "youtube_posted", yt_upload(env, mp4, clip_caption(mp4)))
            elif target in ZERNIO_ACCOUNTS:
                log(mp4.name, f"posted@{target}", zernio_reel(target, reel_params(mp4, env["GITHUB_REPO"])))
            else:
                cid = api("POST", f"{target}/media", _token=tok, **reel_params(mp4, env["GITHUB_REPO"]))["id"]
                status = wait_ready(cid, tok)
                if status != "FINISHED":
                    raise RuntimeError(f"processing {status}")
                log(mp4.name, f"posted@{target}", api("POST", f"{target}/media_publish", _token=tok, creation_id=cid)["id"])
        except Exception as e:
            log(f"{stem}.mp4", f"backlog_error@{target}", e)
            if not isinstance(e, FileNotFoundError):
                blocked.add(target)
            continue
        write_backlog([i for i in read_backlog() if i != (target, stem)])
        return True
    return False


def post(env, ig, dry_run):
    clips_dir = Path(env["CLIPS_DIR"])
    release = env.get("GITHUB_RELEASE")  # owner/repo:tag
    if release:  # download only; safe in a dry run too
        try:
            for r in releases(release):  # the newest release that still has clips to post
                sync_release(r, clips_dir, env.get("SKIP_CAPTION", ""))
                if next_clip(clips_dir):
                    break
        except Exception as e:
            log("-", "sync_error", e)  # still post whatever is already queued
    # hold_after.txt names the last clip allowed; everything after it, missed clips too, waits until it is removed or blank.
    hold = HERE / "hold_after.txt"
    last = hold.read_text(encoding="utf-8").strip() if hold.exists() else ""
    if last:
        up = next_clip(clips_dir)
        if last in posted_stems(clips_dir) or (up and natural_key(up) > natural_key(Path(last + ".mp4"))):
            log("-", "queue_empty", f"on hold after {last}")  # queue_empty also ends the cloud run
            return
    if dry_run and read_backlog():
        print(f"backlog first ({len(read_backlog())} items), next: {' '.join(read_backlog()[0])}")
    if not dry_run and do_backlog(env, clips_dir, release):
        try_cleanup(release, clips_dir)
        return
    mp4 = next_clip(clips_dir)
    if not mp4:
        log("-", "queue_empty")
        return
    caption = clip_caption(mp4)
    cover = mp4.with_suffix(".jpg")
    if dry_run:
        print(f"next: {mp4.name}\ncover: {cover.exists()}\ncaption:\n{caption}")
        return
    # All accounts are equal: post to every reachable one; any that misses goes on the backlog.
    # The clip stays queued only if no account at all could take it.
    accounts = [ig] + [s.strip() for s in env.get("ALSO_IG_USER_IDS", "").split(",") if s.strip() and s.strip() != ig]
    try:
        params = reel_params(mp4, env["GITHUB_REPO"])
    except Exception as e:
        log(mp4.name, "error", e)  # GitHub problem: leave the clip queued for the next run
        sys.exit(1)
    containers, missed, rejected = {}, [], 0
    for acct in accounts:
        if acct in ZERNIO_ACCOUNTS:
            continue
        try:
            containers[acct] = api("POST", f"{acct}/media", _token=token_for(acct), **params)["id"]
        except RuntimeError as e:
            log(mp4.name, f"error@{acct}", e)
            missed.append(acct)
    posted_any = False
    for acct, cid in containers.items():
        try:
            status = wait_ready(cid, token_for(acct))
            if status != "FINISHED":
                rejected += 1
                raise RuntimeError(f"processing {status}")
            media_id = api("POST", f"{acct}/media_publish", _token=token_for(acct), creation_id=cid)["id"]
            log(mp4.name, "posted" if acct == ig else f"posted@{acct}", media_id)
            posted_any = True
        except Exception as e:
            log(mp4.name, f"error@{acct}", e)
            missed.append(acct)
    for acct in (x for x in accounts if x in ZERNIO_ACCOUNTS):
        try:
            log(mp4.name, f"posted@{acct}", zernio_reel(acct, params))
            posted_any = True
        except Exception as e:
            log(mp4.name, f"error@{acct}", e)
            missed.append(acct)
    if not posted_any:
        if containers and rejected == len(containers):
            log(mp4.name, "rejected", "Instagram could not process this clip")
            move(mp4, "failed")  # skip it so the queue keeps moving
        else:
            log(mp4.name, "error", "no Instagram account could take it; stays queued")
        sys.exit(1)
    for acct in missed:
        add_backlog(acct, mp4.stem)
    if env.get("YT_CHANNEL"):  # YouTube failures (quota, auth) are logged but never block Instagram
        try:
            log(mp4.name, "youtube_posted", yt_upload(env, mp4, caption))
        except Exception as e:
            log(mp4.name, "youtube_error", e)
            add_backlog("youtube", mp4.stem)
    move(mp4, "posted")
    if POSTED_LIST:
        with POSTED_LIST.open("a", encoding="utf-8") as f:
            f.write(mp4.stem + "\n")
    try_cleanup(release, clips_dir)


def show(obj):
    print(scrub(json.dumps(obj, indent=2, ensure_ascii=False)))


def main():
    global TOKEN, API, LOG, POSTED_LIST, BACKLOG, ZERNIO_KEY
    p = argparse.ArgumentParser()
    p.add_argument("--account", required=True, help="name of the .env.<account> file")
    p.add_argument("command", nargs="?", default="post")
    p.add_argument("args", nargs="*")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--backlog-only", action="store_true")
    a = p.parse_args()

    acct_file = HERE / f".env.{a.account}"
    if not acct_file.exists():
        sys.exit(f"missing {acct_file.name}")
    acct = read_env(acct_file)
    env = {**read_env(HERE / ".env"), **acct}
    TOKEN, ig = env["IG_TOKEN"], env["IG_USER_ID"]
    ACCOUNT_TOKENS.update({k[len("IG_TOKEN_"):]: v for k, v in env.items() if k.startswith("IG_TOKEN_") and v})
    ZERNIO_KEY = env.get("ZERNIO_API_KEY", "")
    ZERNIO_ACCOUNTS.update(x.strip().split(":") for x in env.get("ZERNIO_ACCOUNTS", "").split(",") if x.strip())
    instagram_login = TOKEN.startswith("IG")
    API = f"https://{env.get('IG_API_HOST') or ('graph.instagram.com' if instagram_login else 'graph.facebook.com')}/{VERSION}"
    LOG = HERE / f"post_log.{a.account}.csv"
    POSTED_LIST = HERE / env["POSTED_LIST"] if env.get("POSTED_LIST") else None
    BACKLOG = HERE / env["BACKLOG"] if env.get("BACKLOG") else None
    if instagram_login and a.command == "post" and not a.dry_run:
        refresh_ig_token(acct_file if "IG_TOKEN" in acct else HERE / ".env", HERE / f".token_refreshed.{a.account}")

    c, x = a.command, a.args
        if c == "post":
            if a.backlog_only:
            print("Running backlog-only mode")

            if not BACKLOG or not BACKLOG.is_file():
                sys.exit("Backlog file missing. Stopping.")

            items = read_backlog()

            if a.dry_run:
                print(f"Pending backlog: {len(items)}")
                for target, stem in items:
                    print(f"{target} -> {stem}")
                return

            if items:
                success = do_backlog(
                    env,
                    Path(env["CLIPS_DIR"]),
                    env.get("GITHUB_RELEASE")
                )

                if not success:
                    sys.exit("Backlog retry failed. Stopping.")

            if not read_backlog():
                log("-", "queue_empty", "Backlog completed")

            return

        post(env, ig, a.dry_run)
    elif c == "check":
        show({"host": API, "profile": api("GET", ig, fields="id,username,media_count")})
        if not instagram_login:  # /me/permissions exists only on graph.facebook.com
            perms = api("GET", "me/permissions")["data"]
            show({"granted": [q["permission"] for q in perms if q["status"] == "granted"]})
        show({"publishing_limit": api("GET", f"{ig}/content_publishing_limit", fields="quota_usage,config")})
        if env.get("YT_CHANNEL") in ZERNIO_YT:
            show({"youtube": env["YT_CHANNEL"], "via": "zernio", "key_set": bool(ZERNIO_KEY)})
        for other in filter(None, (s.strip() for s in env.get("ALSO_IG_USER_IDS", "").split(","))):
            if other in ZERNIO_ACCOUNTS:
                show({"also": other, "via": "zernio", "key_set": bool(ZERNIO_KEY)})
                continue
            tok = token_for(other)
            try:
                show({"also": other, "own_token": other in ACCOUNT_TOKENS, "host": api_base(tok),
                      "profile": api("GET", other, _token=tok, fields="id,username"),
                      "publishing_limit": api("GET", f"{other}/content_publishing_limit", _token=tok, fields="quota_usage")})
            except RuntimeError as e:
                show({"also": other, "own_token": other in ACCOUNT_TOKENS, "error": str(e)})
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

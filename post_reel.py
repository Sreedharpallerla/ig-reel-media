"""Instagram reel poster + small account tool. Works with both token types:
  - Unified Login / Facebook Login tokens (EAA...) -> graph.facebook.com
  - Instagram Login tokens (IGAA...)              -> graph.instagram.com
Override with IG_API_HOST in the env file if Meta changes this.

Credentials: .env holds shared values (IG_TOKEN, GITHUB_REPO); .env.<account> holds per-account values
(IG_USER_ID, CLIPS_DIR, optionally its own IG_TOKEN) and overrides .env.
Optional YT_CHANNEL=<name> in .env.<account> also uploads each posted clip to that YouTube channel (see youtube.py);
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
BACKLOG = None  # set from BACKLOG in the env file: missed posts to retry first

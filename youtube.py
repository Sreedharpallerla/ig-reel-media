"""YouTube Shorts upload via the YouTube Data API (videos.insert, 100 uploads/day per Cloud project by default).

One-time per channel:  python youtube.py auth CHANNEL     (opens the browser; pick the channel's Google/Brand account)
Test without uploading: python youtube.py check CHANNEL
Needs client_secret.json (OAuth "Desktop app" client) next to this file; tokens go to yt_token.CHANNEL.json.
"""
import subprocess, sys
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

HERE = Path(__file__).resolve().parent
SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly"]


def token_file(channel):
    return HERE / f"yt_token.{channel}.json"


def creds(channel):
    f = token_file(channel)
    if not f.exists():
        raise RuntimeError(f"no {f.name}; run: python youtube.py auth {channel}")
    c = Credentials.from_authorized_user_file(str(f), SCOPES)
    if not c.valid:
        c.refresh(Request())
        f.write_text(c.to_json(), encoding="utf-8")
    return c


def upload(channel, video, caption, made_for_kids=False):
    """Upload video publicly; title = first caption line (YouTube max 100 chars). Returns the video id."""
    title = caption.splitlines()[0].strip()[:100] or video.stem
    body = {
        "snippet": {"title": title, "description": caption[:5000]},
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": made_for_kids},
    }
    yt = build("youtube", "v3", credentials=creds(channel), cache_discovery=False)
    req = yt.videos().insert(part="snippet,status", body=body, media_body=MediaFileUpload(str(video), resumable=True))
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    return resp["id"]


def main():
    cmd, channel = sys.argv[1], sys.argv[2]
    if cmd == "auth":
        from google_auth_oauthlib.flow import InstalledAppFlow
        c = InstalledAppFlow.from_client_secrets_file(str(HERE / "client_secret.json"), SCOPES).run_local_server(port=0)
        f = token_file(channel)
        f.write_text(c.to_json(), encoding="utf-8")
        subprocess.run(["icacls", str(f), "/inheritance:r", "/grant:r", f"{Path.home().name}:(M)"], capture_output=True)
        print(f"saved {f.name}")
    if cmd in ("auth", "check"):
        yt = build("youtube", "v3", credentials=creds(channel), cache_discovery=False)
        ch = yt.channels().list(part="snippet,statistics", mine=True).execute()["items"][0]
        print(f"channel: {ch['snippet']['title']} ({ch['id']}), videos: {ch['statistics'].get('videoCount')}")


if __name__ == "__main__":
    main()

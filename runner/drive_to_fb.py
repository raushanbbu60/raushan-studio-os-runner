from __future__ import annotations

import io
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from google.oauth2 import credentials as oauth_creds
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

from .repurpose_hook import run_repurpose_hook
from .video_processor import process_video_clean

ROOT_DIR = Path(__file__).resolve().parent.parent
LOG_PATH = ROOT_DIR / "state" / "upload_log.json"


def _load_upload_log() -> dict[str, Any]:
    if LOG_PATH.exists():
        try:
            return json.loads(LOG_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"date": "", "counts": {}, "history": []}


def _save_upload_log(log: dict[str, Any]) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _notify_telegram(msg: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": msg[:4000]},
            timeout=15,
        )
    except Exception:
        pass


def _build_drive_service(creds_raw: str) -> Any:
    info = json.loads(creds_raw)
    scopes = ["https://www.googleapis.com/auth/drive"]
    if info.get("type") == "service_account":
        creds = service_account.Credentials.from_service_account_info(info, scopes=scopes)
    else:
        creds = oauth_creds.Credentials(
            token=None,
            refresh_token=info["refresh_token"],
            token_uri=info.get("token_uri", "https://oauth2.googleapis.com/token"),
            client_id=info["client_id"],
            client_secret=info["client_secret"],
            scopes=scopes,
        )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _generate_caption_and_comment(filename: str, niche: str, language: str) -> dict[str, str]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    title_stem = Path(filename).stem.replace("_", " ").replace("-", " ")
    if api_key:
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=api_key)
            prompt = (
                f"Video title hint: '{title_stem}'\nNiche: {niche}\nLanguage: {language}\n"
                "Write a high-CTR Facebook video title, an engaging caption (1-2 punchy sentences), "
                "4 to 6 compliant hashtags, and 1 curiosity-driven pinned first comment.\n"
                'Return ONLY JSON: {"title":"...","caption":"...","hashtags":["#..."],"first_comment":"..."}'
            )
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0.4, response_mime_type="application/json"),
            )
            raw = (getattr(resp, "text", None) or "").strip()
            m = re.search(r"\{[\s\S]*\}", raw)
            if m:
                d = json.loads(m.group(0))
                tags = " ".join(str(x) for x in (d.get("hashtags") or [])[:6])
                return {
                    "title": str(d.get("title") or title_stem)[:100],
                    "description": f"{d.get('caption', title_stem)}\n\n{tags}".strip(),
                    "first_comment": str(d.get("first_comment") or "What part surprised you most?"),
                }
        except Exception as exc:
            print(f"[warn] Gemini caption fallback ({exc})", flush=True)

    return {
        "title": title_stem[:100] or "Must-Watch Breakdown",
        "description": f"{title_stem}\n\n#Engineering #Explained #Documentary #Tech",
        "first_comment": "Watch till the end — what detail stood out most to you?",
    }


def _upload_video_to_facebook(fb_page_id: str, token: str, video_path: Path, title: str, description: str) -> str:
    url = f"https://graph-video.facebook.com/v21.0/{fb_page_id}/videos"
    with video_path.open("rb") as fh:
        resp = requests.post(
            url,
            data={"access_token": token, "title": title, "description": description, "published": "true"},
            files={"source": (video_path.name, fh, "video/mp4")},
            timeout=600,
        )
    if not resp.ok:
        raise RuntimeError(f"FB upload error ({resp.status_code}): {resp.text[:300]}")
    vid_id = str((resp.json() or {}).get("id") or "").strip()
    if not vid_id:
        raise RuntimeError(f"FB upload succeeded without video id: {resp.text[:200]}")
    return vid_id


def _post_first_comment(video_id: str, token: str, comment_text: str) -> None:
    if not comment_text.strip():
        return
    try:
        r = requests.post(
            f"https://graph.facebook.com/v21.0/{video_id}/comments",
            data={"access_token": token, "message": comment_text.strip()},
            timeout=20,
        )
        if not r.ok:
            print(f"[warn] First-comment post failed ({r.status_code}): {r.text[:150]}", flush=True)
    except Exception as exc:
        print(f"[warn] First-comment error: {exc}", flush=True)


def _archive_drive_file(service: Any, file_id: str, old_parent: str, archive_folder_id: str) -> None:
    if not archive_folder_id:
        return
    service.files().update(
        fileId=file_id,
        addParents=archive_folder_id,
        removeParents=old_parent,
        fields="id, parents",
    ).execute()


def main() -> int:
    pages_raw = os.environ.get("FB_PAGES_JSON", "").strip()
    creds_raw = os.environ.get("GDRIVE_CREDENTIALS_JSON", "").strip()
    if not pages_raw or not creds_raw:
        print("Setup pending: Add FB_PAGES_JSON and GDRIVE_CREDENTIALS_JSON in GitHub Secrets when ready.", flush=True)
        return 0

    try:
        pages = json.loads(pages_raw)
    except Exception as exc:
        print(f"No active Facebook pages configured yet — invalid FB_PAGES_JSON ({exc}); skipping safely.", flush=True)
        return 0

    if not isinstance(pages, list):
        print("No active Facebook pages configured yet — skipping safely.", flush=True)
        return 0

    active_pages = [
        p
        for p in pages
        if isinstance(p, dict)
        and not p.get("paused")
        and p.get("fb_page_id")
        and p.get("fb_access_token")
        and p.get("drive_folder_id")
    ]
    if not active_pages:
        print("No active Facebook pages configured yet — skipping safely.", flush=True)
        return 0

    drive = _build_drive_service(creds_raw)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    log = _load_upload_log()
    if log.get("date") != today:
        log = {"date": today, "counts": {}, "history": log.get("history", [])[-100:]}

    for page in active_pages:
        pid = str(page.get("id") or page["fb_page_id"])
        limit = int(page.get("daily_limit") or 3)
        used = int(log["counts"].get(pid) or 0)
        if used >= limit:
            print(f"[skip] {pid}: reached daily_limit ({used}/{limit}).", flush=True)
            continue

        q = f"'{page['drive_folder_id']}' in parents and trashed = false and mimeType contains 'video/'"
        res = drive.files().list(q=q, orderBy="createdTime asc", pageSize=1, fields="files(id, name)").execute()
        files = res.get("files") or []
        if not files:
            print(f"[idle] {pid}: no queued MP4 in Drive folder.", flush=True)
            continue

        target = files[0]
        with tempfile.TemporaryDirectory(prefix="raushan_pub_") as td:
            raw_path = Path(td) / target["name"]
            clean_path = Path(td) / f"clean_{Path(target['name']).stem}.mp4"
            request = drive.files().get_media(fileId=target["id"])
            with raw_path.open("wb") as fh:
                downloader = MediaIoBaseDownload(fh, request)
                done = False
                while not done:
                    _, done = downloader.next_chunk()

            try:
                process_video_clean(raw_path, clean_path)
                meta = _generate_caption_and_comment(
                    target["name"],
                    str(page.get("niche") or "Engineering"),
                    str(page.get("language") or "English"),
                )
                fb_vid = _upload_video_to_facebook(
                    str(page["fb_page_id"]),
                    str(page["fb_access_token"]),
                    clean_path,
                    meta["title"],
                    meta["description"],
                )
                _post_first_comment(fb_vid, str(page["fb_access_token"]), meta["first_comment"])
                rep = run_repurpose_hook(page, clean_path, meta["title"], meta["description"])
                if rep:
                    print(f"[repurpose] {pid}: {rep}", flush=True)
                _archive_drive_file(
                    drive,
                    target["id"],
                    str(page["drive_folder_id"]),
                    str(page.get("archive_folder_id") or ""),
                )
                log["counts"][pid] = used + 1
                log["history"].append({"date": today, "page": pid, "file": target["name"], "fb_video_id": fb_vid})
                _save_upload_log(log)
                _notify_telegram(f"Published to {page.get('name', pid)}: {meta['title']} (FB ID: {fb_vid})")
                print(f"[ok] {pid}: published {target['name']} -> FB video {fb_vid}", flush=True)
            except Exception as exc:
                print(f"[error] {pid} ({target['name']}): {exc}", flush=True)
                _notify_telegram(f"Error on {pid} ({target['name']}): {exc}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import io
import json
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from google.oauth2 import credentials as oauth_creds
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

ROOT_DIR = Path(__file__).resolve().parent.parent
STATE_DIR = ROOT_DIR / "state"
HISTORY_PATH = STATE_DIR / "topic_history_90d.json"
PACK_PATH = STATE_DIR / "morning_mission_pack.json"
TREND_PATH = STATE_DIR / "trend_radar.json"


def _fetch_google_trends(geo: str) -> list[str]:
    titles: list[str] = []
    try:
        r = requests.get(
            f"https://trends.google.com/trending/rss?geo={geo}",
            headers={"User-Agent": "RAUSHAN-Studio-OS/2.4.1"},
            timeout=15,
        )
        if r.status_code == 200 and r.text.strip():
            root = ET.fromstring(r.text)
            for item in root.findall(".//item/title")[:15]:
                if item.text and item.text.strip():
                    titles.append(item.text.strip())
    except Exception:
        pass
    return titles


def _fetch_reddit_topics(subs: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    for sub in subs:
        try:
            r = requests.get(
                f"https://www.reddit.com/r/{sub}/hot.json?limit=8",
                headers={"User-Agent": "RAUSHANStudioOS/2.4.1 (research)"},
                timeout=12,
            )
            if r.status_code == 200:
                children = ((r.json().get("data") or {}).get("children")) or []
                for c in children:
                    t = str((c.get("data") or {}).get("title") or "").strip()
                    if t:
                        out.append(t)
        except Exception:
            pass
    return out[:20]


def _load_history() -> list[dict[str, str]]:
    if HISTORY_PATH.exists():
        try:
            d = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
            cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d")
            return [t for t in (d.get("topics") or []) if str(t.get("created_at") or "") >= cutoff]
        except Exception:
            pass
    return []


def _upload_json_to_drive(filename: str, payload: dict[str, Any]) -> None:
    creds_raw = os.environ.get("GDRIVE_CREDENTIALS_JSON", "").strip()
    if not creds_raw:
        return
    try:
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
        drive = build("drive", "v3", credentials=creds, cache_discovery=False)
        folder_id = os.environ.get("BRAND_ASSETS_FOLDER_ID", "").strip()
        if not folder_id:
            res = drive.files().list(
                q="name = 'Brand_Assets' and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
                pageSize=1,
                fields="files(id)",
            ).execute()
            files = res.get("files") or []
            folder_id = files[0]["id"] if files else ""
        if not folder_id:
            return
        media = MediaIoBaseUpload(io.BytesIO(json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")), mimetype="application/json")
        drive.files().create(body={"name": filename, "parents": [folder_id]}, media_body=media, fields="id").execute()
        print(f"[ok] Saved {filename} to Google Drive Brand_Assets ({folder_id}).", flush=True)
    except Exception as exc:
        print(f"[warn] Drive upload skipped ({filename}): {exc}", flush=True)


def main() -> int:
    us_trends = _fetch_google_trends("US")
    in_trends = _fetch_google_trends("IN")
    reddit = _fetch_reddit_topics(("engineering", "Damnthatsinteresting", "technology"))
    history = _load_history()
    blocked = [h.get("topic", "") for h in history[-50:]]

    trend_radar = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "us_trends": us_trends[:12],
        "in_trends": in_trends[:12],
        "reddit_signals": reddit[:12],
    }

    pack_items: list[dict[str, Any]] = []
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if api_key:
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=api_key)
            prompt = (
                "Generate 16 unique video mission prompts for RAUSHAN Studio OS (Pages 1-6 USA English engineering/science/restoration, Pages 7-9 Hindi).\n"
                f"Fresh US/IN Trends: {json.dumps([*us_trends[:8], *in_trends[:8], *reddit[:8]], ensure_ascii=False)}\n"
                f"90-Day Anti-Repeat Lock (NEVER reuse): {json.dumps(blocked, ensure_ascii=False)}\n"
                'Return ONLY JSON array of 16 objects: [{"page_id":"Page_1","language":"USA English","title":"...","prompt":"...","caption":"...","first_comment":"..."}]'
            )
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0.45, response_mime_type="application/json"),
            )
            raw = (getattr(resp, "text", None) or "").strip()
            m = re.search(r"\[[\s\S]*\]", raw)
            if m:
                parsed = json.loads(m.group(0))
                blocked_low = {b.lower().strip() for b in blocked}
                for idx, it in enumerate(parsed[:20]):
                    title = str(it.get("title") or "").strip()
                    if title and title.lower() not in blocked_low:
                        pack_items.append(
                            {
                                "id": f"nightly-{idx + 1}",
                                "page_id": str(it.get("page_id") or f"Page_{(idx % 9) + 1}"),
                                "language": str(it.get("language") or ("USA English" if idx % 9 < 6 else "Hindi")),
                                "title": title,
                                "prompt": str(it.get("prompt") or ""),
                                "caption": str(it.get("caption") or ""),
                                "first_comment": str(it.get("first_comment") or ""),
                            }
                        )
        except Exception as exc:
            print(f"[warn] Gemini Nightly Pack fallback ({exc})", flush=True)

    if not pack_items:
        for idx in range(1, 16):
            lang = "USA English" if idx % 9 <= 6 and idx % 9 != 0 else "Hindi"
            pid = f"Page_{((idx - 1) % 9) + 1}"
            seed = (us_trends[idx % len(us_trends)] if lang == "USA English" and us_trends else (in_trends[idx % len(in_trends)] if in_trends else f"Precision Engineering Case #{idx}"))
            pack_items.append(
                {
                    "id": f"nightly-{idx}",
                    "page_id": pid,
                    "language": lang,
                    "title": f"{seed} — Inside The Engineering Breakdown",
                    "prompt": f"Muse AI 2.0 cinematic documentary macro visualization of {seed}, dramatic studio key light, 16:9.",
                    "caption": f"Watch why {seed} shocked engineers on inspection.",
                    "first_comment": "What part of this breakdown stood out most to you?",
                }
            )

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for it in pack_items:
        history.append({"topic": it["title"], "page_id": it["page_id"], "created_at": today})

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    mission_pack = {"generated_at": trend_radar["generated_at"], "count": len(pack_items), "items": pack_items}
    HISTORY_PATH.write_text(json.dumps({"topics": history[-300:]}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    PACK_PATH.write_text(json.dumps(mission_pack, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    TREND_PATH.write_text(json.dumps(trend_radar, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    _upload_json_to_drive("morning_mission_pack.json", mission_pack)
    _upload_json_to_drive("trend_radar.json", trend_radar)
    print(f"[ok] Nightly Mission Pack complete: {len(pack_items)} unique prompts generated cleanly.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

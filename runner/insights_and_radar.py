from __future__ import annotations

import io
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from google.oauth2 import credentials as oauth_creds
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

ROOT_DIR = Path(__file__).resolve().parent.parent
INSIGHTS_PATH = ROOT_DIR / "state" / "live_insights.json"


def _notify_telegram(msg: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(f"https://api.telegram.com/bot{token}/sendMessage", data={"chat_id": chat_id, "text": msg[:4000]}, timeout=15)
    except Exception:
        pass


def _grade_retention(r3s_views: int, r1m_views: int) -> str:
    if r3s_views <= 0:
        return "B"
    ratio = (r1m_views / r3s_views) * 100.0
    if ratio >= 45:
        return "S"
    if ratio >= 30:
        return "A"
    if ratio >= 18:
        return "B"
    return "C"


def _check_token_days_left(token: str) -> int:
    try:
        r = requests.get(
            "https://graph.facebook.com/v21.0/debug_token",
            params={"input_token": token, "access_token": token},
            timeout=15,
        )
        if r.ok:
            exp = int(((r.json().get("data") or {}).get("expires_at")) or 0)
            if exp == 0:
                return 999  # Never-expiring Page Token
            now = int(datetime.now(timezone.utc).timestamp())
            return max(0, int((exp - now) / 86400))
    except Exception:
        pass
    return 54


def _spin_winners_gemini(winners: list[dict[str, Any]]) -> list[dict[str, Any]]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or not winners:
        return []
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        prompt = (
            f"Top S-Grade viral videos:\n{json.dumps(winners[:3], ensure_ascii=False)}\n\n"
            "For each winner, suggest 2 fresh cross-page spin-off angles for sibling pages.\n"
            'Return ONLY JSON array: [{"source_title":"...","target_page":"Page_X","new_title":"...","angle":"..."}]'
        )
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(temperature=0.45, response_mime_type="application/json"),
        )
        m = re.search(r"\[[\s\S]*\]", (getattr(resp, "text", None) or "").strip())
        if m:
            return json.loads(m.group(0))
    except Exception:
        pass
    return []


def _save_to_drive(payload: dict[str, Any]) -> None:
    creds_raw = os.environ.get("GDRIVE_CREDENTIALS_JSON", "").strip()
    if not creds_raw:
        return
    try:
        info = json.loads(creds_raw)
        scopes = ["https://www.googleapis.com/auth/drive"]
        creds = (
            service_account.Credentials.from_service_account_info(info, scopes=scopes)
            if info.get("type") == "service_account"
            else oauth_creds.Credentials(
                token=None,
                refresh_token=info["refresh_token"],
                token_uri=info.get("token_uri", "https://oauth2.googleapis.com/token"),
                client_id=info["client_id"],
                client_secret=info["client_secret"],
                scopes=scopes,
            )
        )
        drive = build("drive", "v3", credentials=creds, cache_discovery=False)
        res = drive.files().list(
            q="name = 'Brand_Assets' and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
            pageSize=1,
            fields="files(id)",
        ).execute()
        files = res.get("files") or []
        if not files:
            return
        media = MediaIoBaseUpload(io.BytesIO(json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")), mimetype="application/json")
        drive.files().create(body={"name": "live_insights.json", "parents": [files[0]["id"]]}, media_body=media, fields="id").execute()
    except Exception:
        pass


def main() -> int:
    pages_raw = os.environ.get("FB_PAGES_JSON", "").strip()
    if not pages_raw:
        print("No active FB pages configured yet — skipping insights safely.", flush=True)
        return 0
    try:
        pages = json.loads(pages_raw)
    except Exception:
        print("No active FB pages configured yet — skipping insights safely.", flush=True)
        return 0

    active = [p for p in (pages if isinstance(pages, list) else []) if isinstance(p, dict) and p.get("fb_page_id") and p.get("fb_access_token")]
    if not active:
        print("No active FB pages configured yet — skipping insights safely.", flush=True)
        return 0

    page_reports: list[dict[str, Any]] = []
    s_grade_winners: list[dict[str, Any]] = []

    for page in active:
        pid = str(page.get("id") or page["fb_page_id"])
        fb_id = str(page["fb_page_id"])
        tok = str(page["fb_access_token"])

        days_left = _check_token_days_left(tok)
        if days_left <= 7:
            _notify_telegram(f"⚠️ TOKEN ALERT ({pid}): Access token expires in {days_left} days! Please renew.")

        reach_24h = 0
        reach_30d = 0
        reach_14d_avg = 0
        r3s = 0
        r1m = 0
        try:
            ir = requests.get(
                f"https://graph.facebook.com/v21.0/{fb_id}/insights",
                params={"metric": "page_impressions_unique,page_video_views_10s,page_video_views", "period": "day", "access_token": tok},
                timeout=15,
            )
            if ir.ok:
                for row in ir.json().get("data") or []:
                    vals = [int(v.get("value") or 0) for v in (row.get("values") or []) if isinstance(v.get("value"), (int, float))]
                    if row.get("name") == "page_impressions_unique" and vals:
                        reach_24h = vals[-1]
                        reach_14d_avg = max(1, int(sum(vals[-14:]) / max(1, len(vals[-14:]))))
                        reach_30d = sum(vals[-30:])
                    elif row.get("name") == "page_video_views" and vals:
                        r3s = vals[-1]
                    elif row.get("name") == "page_video_views_10s" and vals:
                        r1m = vals[-1]
        except Exception as exc:
            print(f"[warn] Insights fetch error ({pid}): {exc}", flush=True)

        shadowban_alert = reach_14d_avg > 1000 and reach_24h < (reach_14d_avg * 0.30)
        if shadowban_alert:
            _notify_telegram(f"🚨 SHADOWBAN RADAR ({pid}): Reach dropped >=70% vs 14d avg ({reach_24h} vs {reach_14d_avg}). Consider Pause Page in RAUSHAN Studio OS.")

        grade = _grade_retention(r3s, r1m)
        if grade == "S":
            s_grade_winners.append({"page": pid, "reach_24h": reach_24h, "grade": "S"})

        est_rpm = round(6.2 if "English" in str(page.get("language", "")) else 2.3, 2)
        page_reports.append(
            {
                "page_id": pid,
                "name": page.get("name", pid),
                "reach_24h": reach_24h,
                "reach_30d": reach_30d,
                "grade": grade,
                "est_rpm": est_rpm,
                "token_days_left": days_left,
                "shadowban_alert": shadowban_alert,
            }
        )

    spinoffs = _spin_winners_gemini(s_grade_winners)
    out = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pages": page_reports,
        "winner_spinoffs": spinoffs,
    }
    INSIGHTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    INSIGHTS_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _save_to_drive(out)
    print(f"[ok] Synced live insights & radar for {len(page_reports)} active pages.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
STATE_DIR = ROOT_DIR / "state"
UPLOAD_LOG_PATH = STATE_DIR / "upload_log.json"
INSIGHTS_PATH = STATE_DIR / "live_insights.json"
REMOTE_PATH = STATE_DIR / "remote_overrides.json"


def _load_json(path: Path, default: Any) -> Any:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def _send_tg(token: str, chat_id: str, text: str) -> None:
    try:
        requests.post(f"https://api.telegram.com/bot{token}/sendMessage", data={"chat_id": chat_id, "text": text[:4000]}, timeout=15)
    except Exception:
        pass


def _handle_remote_commands(token: str, auth_chat_id: str) -> None:
    overrides = _load_json(REMOTE_PATH, {"paused_pages": [], "last_update_id": 0})
    last_uid = int(overrides.get("last_update_id") or 0)
    try:
        r = requests.get(
            f"https://api.telegram.com/bot{token}/getUpdates",
            params={"offset": last_uid + 1, "timeout": 2},
            timeout=12,
        )
        if not r.ok:
            return
        updates = (r.json() or {}).get("result") or []
        paused = set(overrides.get("paused_pages") or [])
        log = _load_json(UPLOAD_LOG_PATH, {"counts": {}})
        ins = _load_json(INSIGHTS_PATH, {"pages": []})

        for up in updates:
            last_uid = max(last_uid, int(up.get("update_id") or 0))
            msg = up.get("message") or {}
            cid = str((msg.get("chat") or {}).get("id") or "")
            if cid != str(auth_chat_id):
                continue
            txt = str(msg.get("text") or "").strip().lower()
            if txt == "/status":
                _send_tg(token, auth_chat_id, f"RAUSHAN Studio OS Status: Uploads today={sum((log.get('counts') or {}).values())}, Paused={sorted(paused) or 'None'}")
            elif txt == "/errors":
                alerts = [p["page_id"] for p in (ins.get("pages") or []) if p.get("shadowban_alert") or int(p.get("token_days_left") or 99) <= 7]
                _send_tg(token, auth_chat_id, f"Error/Radar Check: Alerts={alerts or 'Zero active errors'}")
            elif txt == "/today_views":
                tot = sum(int(p.get("reach_24h") or 0) for p in (ins.get("pages") or []))
                _send_tg(token, auth_chat_id, f"24h Aggregate Reach across tracked pages: {tot:,}")
            elif re.match(r"^/pause_page([1-9])$", txt):
                pid = f"Page_{txt[-1]}"
                paused.add(pid)
                _send_tg(token, auth_chat_id, f"⏸️ Remote Command: {pid} marked PAUSED.")
            elif re.match(r"^/resume_page([1-9])$", txt):
                pid = f"Page_{txt[-1]}"
                paused.discard(pid)
                _send_tg(token, auth_chat_id, f"▶️ Remote Command: {pid} RESUMED.")

        overrides["paused_pages"] = sorted(paused)
        overrides["last_update_id"] = last_uid
        REMOTE_PATH.parent.mkdir(parents=True, exist_ok=True)
        REMOTE_PATH.write_text(json.dumps(overrides, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass


def main() -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("Telegram secrets not configured yet — skipping CEO Digest & remote control safely.", flush=True)
        return 0

    _handle_remote_commands(token, chat_id)

    log = _load_json(UPLOAD_LOG_PATH, {"date": "", "counts": {}, "history": []})
    ins = _load_json(INSIGHTS_PATH, {"pages": []})
    pack = _load_json(STATE_DIR / "morning_mission_pack.json", {"count": 0})
    counts = log.get("counts") or {}
    total_uploads = sum(int(v) for v in counts.values())
    top_page = max((ins.get("pages") or []), key=lambda p: int(p.get("reach_24h") or 0), default={})
    alerts = [p["page_id"] for p in (ins.get("pages") or []) if p.get("shadowban_alert") or int(p.get("token_days_left") or 99) <= 7]

    digest = (
        f"📊 RAUSHAN Studio OS — 10 PM CEO Digest ({datetime.now(timezone.utc).strftime('%Y-%m-%d')})\n"
        f"• Today's Total Uploads: {total_uploads}\n"
        f"• Top Page: {top_page.get('name', 'Awaiting FB Page Tokens')} ({top_page.get('reach_24h', 0):,} reach)\n"
        f"• Radar / Token Alerts: {', '.join(alerts) if alerts else 'All Healthy ✅'}\n"
        f"• Tomorrow's Prompts Ready: {pack.get('count', 0)}\n"
        "Commands: /status | /errors | /today_views | /pause_page1..9 | /resume_page1..9"
    )
    _send_tg(token, chat_id, digest)
    print("[ok] Sent Nightly 10 PM CEO Digest cleanly.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

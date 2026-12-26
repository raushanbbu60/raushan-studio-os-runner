from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def run_repurpose_hook(page: dict[str, Any], video_path: Path, title: str, caption: str) -> dict[str, str]:
    """Optional multi-platform repurpose hook (YouTube Shorts & Instagram Reels). Gracefully skips if tokens absent."""
    results: dict[str, str] = {}
    if page.get("repurpose_yt_shorts"):
        yt_creds = os.environ.get("YT_CREDENTIALS_JSON", "").strip()
        if not yt_creds:
            results["yt_shorts"] = "skipped (YT_CREDENTIALS_JSON not set)"
        else:
            results["yt_shorts"] = f"queued ({video_path.name}: {title[:40]})"

    if page.get("repurpose_ig_reels"):
        ig_token = str(page.get("ig_access_token") or os.environ.get("IG_ACCESS_TOKEN") or "").strip()
        if not ig_token:
            results["ig_reels"] = "skipped (IG_ACCESS_TOKEN not set)"
        else:
            results["ig_reels"] = f"queued ({caption[:40]})"

    return results

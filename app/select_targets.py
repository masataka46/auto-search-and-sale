"""2) キャンペーン条件に基づく送信先の選定。"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta

from .config import Settings
from .crawler import PREFERRED_LOCAL_PARTS
from .db import is_suppressed, now

log = logging.getLogger(__name__)


def _choose_email(conn: sqlite3.Connection, company_id: int, allow_personal: bool) -> str | None:
    rows = conn.execute(
        "SELECT email, kind FROM emails WHERE company_id=? AND kind != 'role_excluded'", (company_id,)
    ).fetchall()
    cands = []
    for r in rows:
        if is_suppressed(conn, r["email"]):
            continue
        if r["kind"] == "personal" and not allow_personal:
            continue
        local = r["email"].split("@")[0]
        rank = next((i for i, p in enumerate(PREFERRED_LOCAL_PARTS) if local.startswith(p)), 50)
        if r["kind"] == "personal":
            rank += 100
        cands.append((rank, r["email"]))
    return min(cands)[1] if cands else None


def _match_any(text: str, words: list[str]) -> bool:
    return not words or any(w.lower() in text.lower() for w in words)


def ensure_campaign(conn: sqlite3.Connection, name: str, cfg: dict) -> int:
    conn.execute(
        "INSERT INTO campaigns(name, config_json, created_at) VALUES(?,?,?) "
        "ON CONFLICT(name) DO UPDATE SET config_json=excluded.config_json",
        (name, json.dumps(cfg, ensure_ascii=False), now()),
    )
    conn.commit()
    return conn.execute("SELECT id FROM campaigns WHERE name=?", (name,)).fetchone()["id"]


def run_select(settings: Settings, conn: sqlite3.Connection, campaign: str,
               limit: int | None = None, preview: bool = False) -> list[dict]:
    cfg = settings.campaigns.get(campaign)
    if cfg is None:
        raise SystemExit(f"キャンペーン {campaign} が config.yaml にありません")
    cond = cfg.get("conditions", {}) or {}
    max_targets = limit or int(cond.get("max_targets", 30))
    min_score = int(cond.get("min_fit_score", 0))
    cooldown_days = int(cond.get("exclude_contacted_within_days", 180))
    cutoff = (datetime.now() - timedelta(days=cooldown_days)).isoformat(timespec="seconds")

    campaign_id = ensure_campaign(conn, campaign, cfg)

    rows = conn.execute(
        """SELECT * FROM companies
           WHERE crawl_status='ok' AND opt_out_notice=0
             AND COALESCE(fit_score, 0) >= ?
           ORDER BY fit_score DESC, id ASC""",
        (min_score,),
    ).fetchall()

    picked: list[dict] = []
    for c in rows:
        if len(picked) >= max_targets:
            break
        # 同一キャンペーンで既に選定済み
        if conn.execute("SELECT 1 FROM targets WHERE campaign_id=? AND company_id=?",
                        (campaign_id, c["id"])).fetchone():
            continue
        # 他キャンペーンも含め、最近送った企業は除外
        if conn.execute("SELECT 1 FROM targets WHERE company_id=? AND status='sent' AND sent_at>=?",
                        (c["id"], cutoff)).fetchone():
            continue
        haystack = " ".join(str(c[k] or "") for k in ("name", "industry", "summary", "tags", "address"))
        if not _match_any(c["industry"] or "", cond.get("industries_any", [])):
            continue
        if cond.get("prefectures_any") and (c["prefecture"] or "") not in cond["prefectures_any"]:
            continue
        if not _match_any(haystack, cond.get("keywords_any", [])):
            continue
        if any(w.lower() in haystack.lower() for w in cond.get("exclude_keywords", [])):
            continue
        if c["domain"] in (cond.get("exclude_domains") or []):
            continue
        email = _choose_email(conn, c["id"], bool(cond.get("allow_personal_address", False)))
        if not email:
            continue
        picked.append({"company_id": c["id"], "name": c["name"], "domain": c["domain"],
                       "email": email, "fit_score": c["fit_score"], "industry": c["industry"]})

    if not preview:
        ts = now()
        for p in picked:
            conn.execute(
                "INSERT OR IGNORE INTO targets(campaign_id, company_id, email, status, created_at) "
                "VALUES(?,?,?,'selected',?)",
                (campaign_id, p["company_id"], p["email"], ts),
            )
        conn.commit()
    return picked

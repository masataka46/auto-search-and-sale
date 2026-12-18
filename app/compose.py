"""3) LLM による個別メール文面の作成。

本文は LLM が作成し、送信者情報・配信停止の案内（特定電子メール法の表示義務）は
プログラム側で必ず付与する（LLM に任せない）。
"""
from __future__ import annotations

import logging
import sqlite3

from .config import Settings
from .db import now
from .llm import LLM, LlmError

log = logging.getLogger(__name__)

EMAIL_SCHEMA = {
    "type": "object",
    "properties": {
        "subject": {"type": "string", "description": "件名（30字程度まで）"},
        "body": {"type": "string", "description": "宛名から結びの挨拶まで。署名は含めない"},
    },
    "required": ["subject", "body"],
    "additionalProperties": False,
}


def build_footer(settings: Settings) -> str:
    s = settings.sender
    lines = ["", "――――――――――――――――――――", s.get("company_name", "")]
    if s.get("person"):
        lines.append(s["person"])
    if s.get("address"):
        lines.append(s["address"])
    if s.get("phone"):
        lines.append(f"TEL: {s['phone']}")
    if s.get("contact_email"):
        lines.append(f"Mail: {s['contact_email']}")
    if s.get("website"):
        lines.append(s["website"])
    lines.append("――――――――――――――――――――")
    lines.append(s.get("notice", "").strip())
    lines.append(s.get("unsubscribe_text", "").strip())
    return "\n".join(l for l in lines if l is not None)


def compose_one(settings: Settings, llm: LLM, company: sqlite3.Row, campaign_cfg: dict) -> dict:
    s = settings.sender
    system = f"""あなたは {s.get('company_name', '')} の営業担当として、初めて連絡する企業に送る営業メールを書きます。

# 守ること
- 日本語のビジネスメール。プレーンテキスト。本文 {campaign_cfg.get('body_length', '350〜550字')} 程度
- 宛名は「{{会社名}} ご担当者様」。個人名は書かない
- 相手企業の事業内容に具体的に触れ、どの業務でどう役立ちそうかを 1〜2 点に絞って提案する
- 自社の情報は下記『自社プロフィール』に書かれた事実だけを使う。実績・数値・取引先を誇張・創作しない
- 面識や過去のやり取りがあるかのような書き方、「突然のご連絡失礼いたします」以外の過度な前置き、
  煽り表現（今だけ・必ず等）は避ける
- 最後に、オンラインでの 30 分程度の情報交換など、軽い次の一歩を提案する
- 署名・会社情報・配信停止の案内は自動で付けるので、本文に書かない
- 件名は具体的にし、【】や絵文字の多用、「重要」などの誤解を招く語は使わない

# 自社プロフィール
{settings.company_profile_text()}
"""
    user = f"""# 送信先企業
会社名: {company['name'] or company['domain']}
業種: {company['industry'] or ''}
所在地: {company['prefecture'] or ''} {company['address'] or ''}
事業概要: {company['summary'] or ''}
キーワード: {company['tags'] or ''}
提案の切り口（事前分析）: {company['fit_reason'] or ''}
サイト: {company['website']}

# このキャンペーンの方針
{campaign_cfg.get('email_instructions', '')}
"""
    return llm.json(system, user, EMAIL_SCHEMA, effort=campaign_cfg.get("llm_effort", "medium"))


def run_compose(settings: Settings, conn: sqlite3.Connection, campaign: str,
                limit: int | None = None, redo: bool = False) -> int:
    cfg = settings.campaigns.get(campaign)
    if cfg is None:
        raise SystemExit(f"キャンペーン {campaign} が config.yaml にありません")
    llm = LLM(settings.llm)
    footer = build_footer(settings)
    statuses = ("selected", "drafted") if redo else ("selected",)
    q = f"""SELECT t.id AS target_id, c.* FROM targets t
            JOIN campaigns k ON k.id=t.campaign_id
            JOIN companies c ON c.id=t.company_id
            WHERE k.name=? AND t.status IN ({','.join('?' * len(statuses))})
            ORDER BY t.id"""
    rows = conn.execute(q, (campaign, *statuses)).fetchall()
    if limit:
        rows = rows[:limit]
    auto_approve = not cfg.get("require_approval", True)
    n = 0
    for r in rows:
        try:
            mail = compose_one(settings, llm, r, cfg)
        except LlmError as e:
            log.warning("文面作成に失敗 %s: %s", r["domain"], e)
            conn.execute("UPDATE targets SET error=? WHERE id=?", (str(e), r["target_id"]))
            conn.commit()
            continue
        body = mail["body"].rstrip() + "\n" + footer + "\n"
        conn.execute(
            "UPDATE targets SET subject=?, body=?, status=?, drafted_at=?, error=NULL WHERE id=?",
            (mail["subject"].strip(), body, "approved" if auto_approve else "drafted", now(), r["target_id"]),
        )
        conn.commit()
        n += 1
        log.info("  作成: %s  件名: %s", r["name"] or r["domain"], mail["subject"])
    return n

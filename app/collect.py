"""1) 潜在顧客の収集。

流れ:
  a. LLM（Claude + web_search）に検索テーマを渡し、候補企業の公式サイト URL を挙げさせる
  b. 各サイトを自前でクロールし、公表されているメールアドレスと「広告メールお断り」表示を確認
  c. LLM でページ本文から企業情報（業種・所在地・事業概要・自社との適合度）を抽出して DB に保存

メールアドレスは LLM の回答を使わず、必ず実ページから取得する（誤りの防止と、公表の根拠を残すため）。
"""
from __future__ import annotations

import json
import logging
import sqlite3

from .config import Settings
from .crawler import Crawler, CrawlResult, normalize_domain
from .db import now
from .llm import LLM, LlmError

log = logging.getLogger(__name__)

DISCOVERY_SCHEMA = {
    "type": "object",
    "properties": {
        "companies": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "website": {"type": "string", "description": "企業の公式サイトのトップページ URL"},
                    "reason": {"type": "string"},
                },
                "required": ["name", "website", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["companies"],
    "additionalProperties": False,
}

PROFILE_SCHEMA = {
    "type": "object",
    "properties": {
        "is_company_site": {"type": "boolean", "description": "法人・団体の公式サイトか"},
        "name": {"type": "string"},
        "industry": {"type": "string", "description": "業種（例: 製造業（化学）、建設業、医療機関、SIer）"},
        "prefecture": {"type": "string", "description": "本社所在地の都道府県。不明なら空文字"},
        "address": {"type": "string"},
        "employees": {"type": "string", "description": "従業員数の記載。不明なら空文字"},
        "summary": {"type": "string", "description": "事業内容の要約（150字以内）"},
        "tags": {"type": "array", "items": {"type": "string"}, "description": "事業・技術のキーワード 3〜8 個"},
        "fit_score": {"type": "integer", "description": "提案側サービスとの適合度 0-100"},
        "fit_reason": {"type": "string", "description": "適合度の理由と、提案できそうな具体的な切り口（150字以内）"},
    },
    "required": ["is_company_site", "name", "industry", "prefecture", "address", "employees",
                 "summary", "tags", "fit_score", "fit_reason"],
    "additionalProperties": False,
}


def _known_domains(conn: sqlite3.Connection, limit: int = 300) -> list[str]:
    rows = conn.execute("SELECT domain FROM companies ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [r["domain"] for r in rows]


def discover(settings: Settings, llm: LLM, conn: sqlite3.Connection, theme_name: str,
             theme: dict, count: int) -> list[dict]:
    """web 検索で候補企業を挙げる。"""
    known = _known_domains(conn)
    past = conn.execute(
        "SELECT query_note FROM search_runs WHERE theme=? ORDER BY id DESC LIMIT 5", (theme_name,)
    ).fetchall()
    past_notes = "\n".join(f"- {r['query_note']}" for r in past if r["query_note"])

    system = (
        "あなたは B2B 営業のリサーチ担当です。web 検索を使い、条件に合う日本の企業・団体の"
        "公式サイトを探します。実在が確認できた企業だけを挙げ、URL は検索結果で確認できた"
        "公式サイトのトップページにしてください。ポータルサイト・求人サイト・まとめ記事・"
        "SNS のURLは不可です。メールアドレスは調べなくてよいです。"
    )
    user = f"""次の条件に合う企業を {count} 社程度探してください。

# 探す企業の条件
{theme.get('description', '')}

# 検索のヒント（言い換えや地域・業種の組み合わせを工夫してよい）
{chr(10).join('- ' + q for q in theme.get('queries', []))}

# 前回までに使った検索の切り口（重複を避け、別の切り口で探す）
{past_notes or '（なし）'}

# 既にリストにあるドメイン（除外）
{', '.join(known) if known else '（なし）'}

最後に、次の形式の JSON だけを出力してください:
{{"companies": [{{"name": "...", "website": "https://...", "reason": "条件に合うと判断した根拠"}}]}}
"""
    data = llm.web_research_json(
        system, user, DISCOVERY_SCHEMA,
        max_searches=int(settings.collect.get("max_searches_per_theme", 8)),
        blocked_domains=settings.collect.get("blocked_domains") or None,
    )
    companies = data.get("companies", []) if isinstance(data, dict) else []
    conn.execute(
        "INSERT INTO search_runs(theme, query_note, found, run_at) VALUES(?,?,?,?)",
        (theme_name, "; ".join(c.get("name", "") for c in companies)[:500], len(companies), now()),
    )
    conn.commit()
    return companies


def extract_profile(settings: Settings, llm: LLM, crawl: CrawlResult) -> dict:
    pages = "\n\n".join(f"## {url}\n{text[:4000]}" for url, text in list(crawl.pages.items())[:5])
    system = (
        "企業サイトの本文から企業情報を抽出します。本文に書かれていないことは推測で埋めず空文字にしてください。"
        "fit_score は、下記『提案側の会社』のサービスを、この企業が必要としそうかの見込みを 0-100 で評価します"
        "（AI・データ活用の余地、文書業務の多さ、事業規模、既存の取り組みなどから判断。競合他社や個人は低く）。\n\n"
        f"# 提案側の会社\n{settings.company_profile_text()[:6000]}"
    )
    user = f"# 対象サイト: {crawl.website}\n\n{pages}"
    return llm.json(system, user, PROFILE_SCHEMA, light=True, effort="low")


def save_company(conn: sqlite3.Connection, crawl: CrawlResult, profile: dict | None,
                 theme_name: str, note: str) -> int:
    ts = now()
    p = profile or {}
    conn.execute(
        """INSERT INTO companies(domain, name, website, industry, prefecture, address, employees,
               summary, tags, fit_score, fit_reason, opt_out_notice, opt_out_evidence,
               source_theme, source_note, crawl_status, crawl_error, crawled_at, created_at, updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(domain) DO UPDATE SET
               name=COALESCE(excluded.name, name), website=excluded.website,
               industry=COALESCE(excluded.industry, industry), prefecture=COALESCE(excluded.prefecture, prefecture),
               address=COALESCE(excluded.address, address), employees=COALESCE(excluded.employees, employees),
               summary=COALESCE(excluded.summary, summary), tags=COALESCE(excluded.tags, tags),
               fit_score=COALESCE(excluded.fit_score, fit_score), fit_reason=COALESCE(excluded.fit_reason, fit_reason),
               opt_out_notice=excluded.opt_out_notice, opt_out_evidence=excluded.opt_out_evidence,
               crawl_status=excluded.crawl_status, crawl_error=excluded.crawl_error,
               crawled_at=excluded.crawled_at, updated_at=excluded.updated_at""",
        (
            crawl.domain, p.get("name") or None, crawl.website, p.get("industry") or None,
            p.get("prefecture") or None, p.get("address") or None, p.get("employees") or None,
            p.get("summary") or None, ",".join(p.get("tags", [])) or None,
            p.get("fit_score"), p.get("fit_reason") or None,
            int(crawl.opt_out_notice), crawl.opt_out_evidence, theme_name, note,
            crawl.status, crawl.error, ts, ts, ts,
        ),
    )
    company_id = conn.execute("SELECT id FROM companies WHERE domain=?", (crawl.domain,)).fetchone()["id"]
    for e in crawl.emails:
        conn.execute(
            "INSERT OR IGNORE INTO emails(company_id, email, source_url, kind, created_at) VALUES(?,?,?,?,?)",
            (company_id, e.email, e.source_url, e.kind, ts),
        )
    conn.commit()
    return company_id


def process_site(settings: Settings, llm: LLM, conn: sqlite3.Connection, crawler: Crawler,
                 website: str, theme_name: str, note: str = "", force: bool = False) -> str:
    domain = normalize_domain(website)
    if not domain:
        return "invalid"
    row = conn.execute("SELECT crawl_status FROM companies WHERE domain=?", (domain,)).fetchone()
    if row and not force and row["crawl_status"] != "pending":
        return "known"

    crawl = crawler.crawl(website)
    profile = None
    if crawl.pages:
        try:
            profile = extract_profile(settings, llm, crawl)
            if not profile.get("is_company_site", True):
                crawl.status = "not_company"
        except LlmError as e:
            log.warning("企業情報の抽出に失敗 %s: %s", website, e)
    save_company(conn, crawl, profile, theme_name, note)
    n_mail = sum(1 for e in crawl.emails if e.kind != "role_excluded")
    log.info("  %-40s status=%-10s emails=%d score=%s opt_out=%s",
             domain, crawl.status, n_mail, (profile or {}).get("fit_score"), crawl.opt_out_notice)
    return crawl.status


def run_collect(settings: Settings, conn: sqlite3.Connection, theme_names: list[str] | None = None,
                per_theme: int | None = None) -> dict[str, int]:
    llm = LLM(settings.llm)
    ccfg = settings.collect
    crawler = Crawler(delay_sec=float(ccfg.get("crawl_delay_sec", 2.0)),
                      max_pages=int(ccfg.get("max_pages_per_site", 6)))
    themes: dict = ccfg.get("themes", {}) or {}
    names = theme_names or [n for n, t in themes.items() if t.get("enabled", True)]
    count = per_theme or int(ccfg.get("companies_per_theme", 10))
    stats: dict[str, int] = {}

    for name in names:
        theme = themes.get(name)
        if not theme:
            log.error("テーマ %s が config.yaml にありません", name)
            continue
        log.info("[collect] テーマ: %s", name)
        try:
            candidates = discover(settings, llm, conn, name, theme, count)
        except LlmError as e:
            log.error("候補企業の検索に失敗: %s", e)
            continue
        log.info("  候補 %d 社", len(candidates))
        for c in candidates:
            status = process_site(settings, llm, conn, crawler, c.get("website", ""), name,
                                  note=json.dumps(c, ensure_ascii=False)[:500])
            stats[status] = stats.get(status, 0) + 1
    return stats


def import_urls(settings: Settings, conn: sqlite3.Connection, urls: list[str], label: str = "manual") -> dict[str, int]:
    """手元の URL リスト（展示会出展社一覧など）から取り込む。"""
    llm = LLM(settings.llm)
    ccfg = settings.collect
    crawler = Crawler(delay_sec=float(ccfg.get("crawl_delay_sec", 2.0)),
                      max_pages=int(ccfg.get("max_pages_per_site", 6)))
    stats: dict[str, int] = {}
    for url in urls:
        url = url.strip()
        if not url or url.startswith("#"):
            continue
        status = process_site(settings, llm, conn, crawler, url, label)
        stats[status] = stats.get(status, 0) + 1
    return stats

"""潜在顧客の収集と営業メール送信の CLI。

使い方の例:
  python main.py collect                         # 1) web から潜在顧客を収集
  python main.py select  manufacturing_llm       # 2) 条件で送信先を選定
  python main.py compose manufacturing_llm       # 3) LLM で文面作成
  python main.py drafts  manufacturing_llm --export drafts.csv
  python main.py approve manufacturing_llm --all
  python main.py send --dry-run                  # 4) 送信（まずは dry-run）
  python main.py send
  python main.py check-replies                   # 返信・配信停止・バウンスの反映
  python main.py daemon                          # 上記を定期実行
"""
from __future__ import annotations

import argparse
import csv
import logging
import sys
from pathlib import Path

from app.config import load_settings
from app.db import add_suppression, connect


def _setup_logging(verbose: bool) -> None:
    Path("data").mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(sys.stdout),
                  logging.FileHandler("data/app.log", encoding="utf-8")],
    )
    for noisy in ("httpx", "anthropic", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def cmd_collect(s, conn, a):
    from app.collect import run_collect
    print(run_collect(s, conn, a.theme, a.per_theme))


def cmd_import_urls(s, conn, a):
    from app.collect import import_urls
    urls = Path(a.file).read_text(encoding="utf-8").splitlines()
    print(import_urls(s, conn, urls, a.label))


def cmd_companies(s, conn, a):
    rows = conn.execute(
        """SELECT c.id, c.domain, c.name, c.industry, c.prefecture, c.fit_score, c.crawl_status,
                  c.opt_out_notice, (SELECT group_concat(email, ' ') FROM emails e
                                     WHERE e.company_id=c.id AND kind!='role_excluded') AS emails
           FROM companies c WHERE COALESCE(fit_score,0) >= ? ORDER BY fit_score DESC LIMIT ?""",
        (a.min_score, a.limit),
    ).fetchall()
    for r in rows:
        flag = " [広告メール拒否表示]" if r["opt_out_notice"] else ""
        print(f"{r['id']:>5} {r['fit_score'] or 0:>3} {r['crawl_status']:<10} {r['name'] or ''} "
              f"({r['domain']}) / {r['industry'] or ''} / {r['prefecture'] or ''} / {r['emails'] or '-'}{flag}")


def cmd_export_leads(s, conn, a):
    rows = conn.execute(
        """SELECT c.*, e.email, e.source_url, e.kind FROM companies c
           LEFT JOIN emails e ON e.company_id=c.id ORDER BY c.fit_score DESC"""
    ).fetchall()
    with open(a.file, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if rows:
            w.writerow(rows[0].keys())
        for r in rows:
            w.writerow(list(r))
    print(f"{len(rows)} 行を {a.file} に出力しました")


def cmd_select(s, conn, a):
    from app.select_targets import run_select
    picked = run_select(s, conn, a.campaign, a.limit, a.preview)
    for p in picked:
        print(f"{p['fit_score'] or 0:>3} {p['name'] or p['domain']} <{p['email']}> {p['industry'] or ''}")
    print(f"{'(プレビュー) ' if a.preview else ''}{len(picked)} 件を選定しました")


def cmd_compose(s, conn, a):
    from app.compose import run_compose
    n = run_compose(s, conn, a.campaign, a.limit, a.redo)
    print(f"{n} 件の文面を作成しました")


def cmd_drafts(s, conn, a):
    rows = conn.execute(
        """SELECT t.id, t.status, t.email, t.subject, t.body, c.name, c.domain FROM targets t
           JOIN campaigns k ON k.id=t.campaign_id JOIN companies c ON c.id=t.company_id
           WHERE k.name=? AND t.status=? ORDER BY t.id""",
        (a.campaign, a.status),
    ).fetchall()
    if a.export:
        with open(a.export, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["id", "status", "company", "domain", "email", "subject", "body"])
            for r in rows:
                w.writerow([r["id"], r["status"], r["name"], r["domain"], r["email"], r["subject"], r["body"]])
        print(f"{len(rows)} 件を {a.export} に出力しました")
        return
    for r in rows:
        print("=" * 70)
        print(f"[id={r['id']}] {r['name'] or r['domain']} <{r['email']}>")
        print(f"件名: {r['subject']}")
        if not a.brief:
            print("-" * 70)
            print(r["body"])
    print(f"\n{len(rows)} 件（status={a.status}）")


def _update_status(conn, campaign, ids, all_, from_status, to_status):
    q = ("UPDATE targets SET status=? WHERE status=? AND campaign_id=(SELECT id FROM campaigns WHERE name=?)")
    args = [to_status, from_status, campaign]
    if not all_:
        if not ids:
            raise SystemExit("--ids か --all を指定してください")
        q += f" AND id IN ({','.join('?' * len(ids))})"
        args += ids
    cur = conn.execute(q, args)
    conn.commit()
    return cur.rowcount


def cmd_approve(s, conn, a):
    n = _update_status(conn, a.campaign, a.ids, a.all, "drafted", "approved")
    print(f"{n} 件を承認しました（send で送信されます）")


def cmd_reject(s, conn, a):
    n = _update_status(conn, a.campaign, a.ids, a.all, a.from_status, "skipped")
    print(f"{n} 件を送信対象から外しました")


def cmd_send(s, conn, a):
    from app.sender import run_send
    n = run_send(s, conn, a.campaign, a.max, dry_run=True if a.dry_run else None,
                 respect_window=not a.ignore_window)
    print(f"{n} 件{'（dry-run）' if (a.dry_run or s.dry_run) else ''}を処理しました")


def cmd_test_mail(s, conn, a):
    from app.compose import build_footer
    from app.sender import build_message, send_raw
    if a.target_id:
        t = conn.execute("SELECT subject, body FROM targets WHERE id=?", (a.target_id,)).fetchone()
        if not t or not t["subject"]:
            raise SystemExit("指定 id の文面がありません")
        subject, body = "[テスト] " + t["subject"], t["body"]
    else:
        subject, body = "[テスト] 送信設定の確認", "送信テストです。\n" + build_footer(s)
    smtp = s.smtp()
    send_raw(s, build_message(smtp, s, a.to, subject, body))
    print(f"{a.to} にテストメールを送信しました")


def cmd_check_replies(s, conn, a):
    from app.replies import run_check_replies
    print(run_check_replies(s, conn, a.days))


def cmd_suppress(s, conn, a):
    for v in a.values:
        add_suppression(conn, v, a.reason)
    print(f"{len(a.values)} 件を配信停止リストに追加しました")


def cmd_stats(s, conn, a):
    print("== 企業 ==")
    for r in conn.execute("SELECT crawl_status, COUNT(*) n FROM companies GROUP BY crawl_status"):
        print(f"  {r['crawl_status']:<14} {r['n']}")
    print(f"  広告メール拒否表示あり: {conn.execute('SELECT COUNT(*) FROM companies WHERE opt_out_notice=1').fetchone()[0]}")
    n_mail = conn.execute("SELECT COUNT(*) FROM emails WHERE kind!='role_excluded'").fetchone()[0]
    print(f"  メールアドレス: {n_mail}")
    print("== キャンペーン ==")
    for r in conn.execute(
        """SELECT k.name, t.status, COUNT(*) n, SUM(t.replied) r FROM targets t
           JOIN campaigns k ON k.id=t.campaign_id GROUP BY k.name, t.status ORDER BY k.name"""
    ):
        print(f"  {r['name']:<24} {r['status']:<10} {r['n']:>5}  返信 {r['r'] or 0}")
    print(f"== 配信停止リスト: {conn.execute('SELECT COUNT(*) FROM suppression').fetchone()[0]} 件")


def cmd_daemon(s, conn, a):
    from app.scheduler import run_daemon
    conn.close()
    run_daemon(s)


def main() -> None:
    p = argparse.ArgumentParser(description="潜在顧客の収集と営業メール送信")
    p.add_argument("--config", help="config.yaml のパス")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("collect", help="web 検索で潜在顧客を収集")
    sp.add_argument("--theme", action="append", help="テーマ名（複数可。省略時は有効な全テーマ）")
    sp.add_argument("--per-theme", type=int, help="1 テーマあたりの候補企業数")
    sp.set_defaults(func=cmd_collect)

    sp = sub.add_parser("import-urls", help="URL リスト（1 行 1 URL）から取り込み")
    sp.add_argument("file")
    sp.add_argument("--label", default="manual")
    sp.set_defaults(func=cmd_import_urls)

    sp = sub.add_parser("companies", help="収集済み企業の一覧")
    sp.add_argument("--min-score", type=int, default=0)
    sp.add_argument("--limit", type=int, default=50)
    sp.set_defaults(func=cmd_companies)

    sp = sub.add_parser("export-leads", help="リストを CSV に出力")
    sp.add_argument("file")
    sp.set_defaults(func=cmd_export_leads)

    sp = sub.add_parser("select", help="キャンペーン条件で送信先を選定")
    sp.add_argument("campaign")
    sp.add_argument("--limit", type=int)
    sp.add_argument("--preview", action="store_true", help="DB に登録せず表示のみ")
    sp.set_defaults(func=cmd_select)

    sp = sub.add_parser("compose", help="LLM で文面を作成")
    sp.add_argument("campaign")
    sp.add_argument("--limit", type=int)
    sp.add_argument("--redo", action="store_true", help="作成済み（未承認）も作り直す")
    sp.set_defaults(func=cmd_compose)

    sp = sub.add_parser("drafts", help="文面の確認・CSV 出力")
    sp.add_argument("campaign")
    sp.add_argument("--status", default="drafted")
    sp.add_argument("--export")
    sp.add_argument("--brief", action="store_true", help="件名のみ表示")
    sp.set_defaults(func=cmd_drafts)

    for name, func, help_ in (("approve", cmd_approve, "文面を承認（送信対象にする）"),
                              ("reject", cmd_reject, "送信対象から外す")):
        sp = sub.add_parser(name, help=help_)
        sp.add_argument("campaign")
        sp.add_argument("--ids", type=int, nargs="*")
        sp.add_argument("--all", action="store_true")
        if name == "reject":
            sp.add_argument("--from-status", default="drafted")
        sp.set_defaults(func=func)

    sp = sub.add_parser("send", help="承認済みメールを送信")
    sp.add_argument("--campaign")
    sp.add_argument("--max", type=int, help="今回送る最大件数")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--ignore-window", action="store_true", help="送信時間帯の制限を無視")
    sp.set_defaults(func=cmd_send)

    sp = sub.add_parser("test-mail", help="自分宛てにテスト送信")
    sp.add_argument("--to", required=True)
    sp.add_argument("--target-id", type=int, help="作成済み文面を使う場合の targets.id")
    sp.set_defaults(func=cmd_test_mail)

    sp = sub.add_parser("check-replies", help="返信・配信停止・バウンスを反映")
    sp.add_argument("--days", type=int, default=14)
    sp.set_defaults(func=cmd_check_replies)

    sp = sub.add_parser("suppress", help="配信停止リストに追加（アドレス or @ドメイン）")
    sp.add_argument("values", nargs="+")
    sp.add_argument("--reason", default="manual")
    sp.set_defaults(func=cmd_suppress)

    sub.add_parser("stats", help="件数の集計").set_defaults(func=cmd_stats)
    sub.add_parser("daemon", help="定期実行（収集・返信確認・送信）").set_defaults(func=cmd_daemon)

    a = p.parse_args()
    _setup_logging(a.verbose)
    s = load_settings(a.config)
    conn = connect(s.db_path)
    try:
        a.func(s, conn, a)
    finally:
        try:
            conn.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()

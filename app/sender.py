"""4) メール送信（さくらのレンタルサーバー SMTP 想定）。

- 1 通ごとに interval_sec（既定 120 秒）以上あける
- 1 時間あたり・1 日あたりの上限を DB の送信履歴で数えて守る（プロセスを再起動しても有効）
- 送信時間帯（平日の営業時間など）を指定できる
- 送信直前に配信停止リスト・「広告メールお断り」表示を再確認する
"""
from __future__ import annotations

import imaplib
import logging
import smtplib
import sqlite3
import ssl
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from .config import Settings, SmtpSettings
from .db import is_suppressed, kv_get, kv_set, now

log = logging.getLogger(__name__)


class SendLimitReached(Exception):
    pass


def build_message(smtp: SmtpSettings, settings: Settings, to: str, subject: str, body: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((smtp.from_name, smtp.mail_from)) if smtp.from_name else smtp.mail_from
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    domain = smtp.mail_from.split("@")[-1]
    msg["Message-ID"] = make_msgid(domain=domain)
    if smtp.reply_to:
        msg["Reply-To"] = smtp.reply_to
    unsub = settings.sender.get("unsubscribe_mailto") or smtp.reply_to or smtp.mail_from
    msg["List-Unsubscribe"] = f"<mailto:{unsub}?subject=%E9%85%8D%E4%BF%A1%E5%81%9C%E6%AD%A2>"
    msg.set_content(body, charset="utf-8")
    return msg


def _smtp_connect(smtp: SmtpSettings) -> smtplib.SMTP:
    ctx = ssl.create_default_context()
    if smtp.security == "ssl":
        server: smtplib.SMTP = smtplib.SMTP_SSL(smtp.host, smtp.port, context=ctx, timeout=60)
    else:
        server = smtplib.SMTP(smtp.host, smtp.port, timeout=60)
        server.ehlo()
        server.starttls(context=ctx)
        server.ehlo()
    server.login(smtp.user, smtp.password)
    return server


def send_raw(settings: Settings, msg: EmailMessage) -> None:
    smtp = settings.smtp()
    recipients = [msg["To"]] + ([smtp.bcc] if smtp.bcc else [])
    with _smtp_connect(smtp) as server:
        server.send_message(msg, from_addr=smtp.mail_from, to_addrs=recipients)
    _save_to_sent(settings, msg)


def _save_to_sent(settings: Settings, msg: EmailMessage) -> None:
    """IMAP_SENT_FOLDER が設定されていれば、送信済みフォルダにコピーを保存する。"""
    try:
        imap = settings.imap()
    except RuntimeError:
        return
    if not imap.sent_folder:
        return
    try:
        with imaplib.IMAP4_SSL(imap.host, imap.port) as m:
            m.login(imap.user, imap.password)
            m.append(imap.sent_folder, "\\Seen", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
    except Exception as e:  # 保存失敗は送信自体の失敗にしない
        log.warning("送信済みフォルダへの保存に失敗: %s", e)


# ---------- 送信制限 ----------
def _count_since(conn: sqlite3.Connection, since: datetime) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS n FROM targets WHERE status='sent' AND sent_at>=?",
        (since.isoformat(timespec="seconds"),),
    ).fetchone()["n"]


def in_send_window(settings: Settings, at: datetime | None = None) -> bool:
    w = settings.sending.get("window") or {}
    if not w:
        return True
    at = at or datetime.now()
    if at.weekday() not in w.get("weekdays", [0, 1, 2, 3, 4]):
        return False
    start = w.get("start", "00:00")
    end = w.get("end", "23:59")
    hm = at.strftime("%H:%M")
    return start <= hm < end


def wait_seconds_until_allowed(settings: Settings, conn: sqlite3.Connection) -> float:
    """次の 1 通を送れるまでの秒数。上限到達時は SendLimitReached。"""
    cfg = settings.sending
    nowdt = datetime.now()
    if _count_since(conn, nowdt.replace(hour=0, minute=0, second=0, microsecond=0)) >= int(cfg.get("max_per_day", 100)):
        raise SendLimitReached("1 日の送信上限に達しました")
    if _count_since(conn, nowdt - timedelta(hours=1)) >= int(cfg.get("max_per_hour", 30)):
        raise SendLimitReached("1 時間の送信上限に達しました")
    last = kv_get(conn, "last_sent_at")
    if not last:
        return 0.0
    elapsed = (nowdt - datetime.fromisoformat(last)).total_seconds()
    return max(0.0, float(cfg.get("interval_sec", 120)) - elapsed)


# ---------- 送信本体 ----------
def _approved_targets(conn: sqlite3.Connection, campaign: str | None) -> list[sqlite3.Row]:
    q = """SELECT t.*, c.opt_out_notice, c.name AS company_name FROM targets t
           JOIN campaigns k ON k.id=t.campaign_id
           JOIN companies c ON c.id=t.company_id
           WHERE t.status='approved'"""
    args: list = []
    if campaign:
        q += " AND k.name=?"
        args.append(campaign)
    return conn.execute(q + " ORDER BY t.id", args).fetchall()


def send_one(settings: Settings, conn: sqlite3.Connection, t: sqlite3.Row, dry_run: bool) -> bool:
    if is_suppressed(conn, t["email"]) or t["opt_out_notice"]:
        conn.execute("UPDATE targets SET status='skipped', error='suppressed_or_opt_out' WHERE id=?", (t["id"],))
        conn.commit()
        return False
    # 同じアドレスに別キャンペーンで直近送っていないか（重複送信防止）
    dup = conn.execute(
        "SELECT 1 FROM targets WHERE lower(email)=lower(?) AND status='sent' AND sent_at>=?",
        (t["email"], (datetime.now() - timedelta(days=int(settings.sending.get("min_days_between_same_address", 30)))).isoformat()),
    ).fetchone()
    if dup:
        conn.execute("UPDATE targets SET status='skipped', error='recently_sent' WHERE id=?", (t["id"],))
        conn.commit()
        return False

    if dry_run:
        log.info("[DRY-RUN] To: %s / 件名: %s", t["email"], t["subject"])
        return True

    smtp = settings.smtp()
    msg = build_message(smtp, settings, t["email"], t["subject"], t["body"])
    try:
        send_raw(settings, msg)
    except smtplib.SMTPRecipientsRefused as e:
        conn.execute("UPDATE targets SET status='failed', error=? WHERE id=?", (str(e)[:500], t["id"]))
        conn.commit()
        log.warning("宛先拒否: %s", t["email"])
        return False
    except (smtplib.SMTPException, OSError) as e:
        # サーバー側の一時的な問題・制限の可能性。ステータスは approved のまま残し、呼び出し側で中断する
        conn.execute("UPDATE targets SET error=? WHERE id=?", (str(e)[:500], t["id"]))
        conn.commit()
        raise
    ts = now()
    conn.execute("UPDATE targets SET status='sent', sent_at=?, message_id=?, error=NULL WHERE id=?",
                 (ts, msg["Message-ID"], t["id"]))
    conn.commit()
    kv_set(conn, "last_sent_at", ts)
    log.info("送信: %s <%s>  %s", t["company_name"], t["email"], t["subject"])
    return True


def run_send(settings: Settings, conn: sqlite3.Connection, campaign: str | None = None,
             max_count: int | None = None, dry_run: bool | None = None,
             respect_window: bool = True, verbose: bool = True) -> int:
    """承認済みのメールを、制限を守りながら順に送る。送った件数を返す。"""
    dry = settings.dry_run if dry_run is None else dry_run
    info = log.info if verbose else log.debug
    sent = 0
    consecutive_errors = 0
    targets = _approved_targets(conn, campaign)
    if not targets:
        info("送信待ちのメールはありません")
        return 0
    for t in targets:
        if max_count is not None and sent >= max_count:
            break
        if respect_window and not in_send_window(settings):
            info("送信時間帯外のため停止します（config.yaml の sending.window）")
            break
        if not dry:
            try:
                wait = wait_seconds_until_allowed(settings, conn)
            except SendLimitReached as e:
                info("%s。続きは次回実行時に送信します", e)
                break
            if wait > 0:
                log.info("送信間隔調整のため %.0f 秒待機", wait)
                time.sleep(wait)
        try:
            if send_one(settings, conn, t, dry):
                sent += 1
            consecutive_errors = 0
        except (smtplib.SMTPException, OSError) as e:
            consecutive_errors += 1
            log.error("SMTP エラー（%d 回目）: %s", consecutive_errors, e)
            if consecutive_errors >= 3:
                log.error("連続エラーのため送信を中断します")
                break
            time.sleep(300)  # 制限に引っかかった可能性があるので長めに待つ
    return sent

"""返信・配信停止・バウンスの処理（IMAP）。

- 送信先からの返信を検出して targets.replied を立てる
- 本文・件名に「配信停止」等があれば配信停止リストに登録
- MAILER-DAEMON からのエラーメールは宛先を解析して配信停止（bounce）に登録
"""
from __future__ import annotations

import email
import imaplib
import logging
import re
import sqlite3
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from email.utils import parseaddr

from .config import Settings
from .crawler import EMAIL_RE
from .db import add_suppression, kv_get, kv_set

log = logging.getLogger(__name__)

UNSUB_RE = re.compile(r"配信停止|配信不要|送らないで|送信しないで|今後.{0,10}(不要|結構|お断り|ご遠慮)|unsubscribe|opt[\s-]?out", re.I)
BOUNCE_FROM_RE = re.compile(r"mailer-daemon|postmaster|mail delivery", re.I)


def _decode(v: str | None) -> str:
    if not v:
        return ""
    try:
        return str(make_header(decode_header(v)))
    except Exception:
        return v


def _body_text(msg: email.message.Message) -> str:
    parts = []
    for part in msg.walk() if msg.is_multipart() else [msg]:
        ctype = part.get_content_type()
        if ctype in ("text/plain", "message/delivery-status", "text/rfc822-headers") or (
            ctype == "text/html" and not parts
        ):
            payload = part.get_payload(decode=True)
            if payload is None and isinstance(part.get_payload(), list):
                payload = "\n".join(str(p) for p in part.get_payload()).encode()
            if payload:
                charset = part.get_content_charset() or "utf-8"
                try:
                    parts.append(payload.decode(charset, errors="replace"))
                except LookupError:
                    parts.append(payload.decode("utf-8", errors="replace"))
    return "\n".join(parts)


def _strip_quote(text: str) -> str:
    """引用部分（> で始まる行、元メール以下）を除いた返信本文。"""
    out = []
    for line in text.splitlines():
        if line.lstrip().startswith(">"):
            continue
        if re.match(r"^\s*(-{2,}\s*Original Message|On .* wrote:|.*年.*月.*日.*(書きました|wrote))", line):
            break
        out.append(line)
    return "\n".join(out)


def run_check_replies(settings: Settings, conn: sqlite3.Connection, days: int = 14) -> dict[str, int]:
    imap = settings.imap()
    stats = {"replies": 0, "unsubscribed": 0, "bounced": 0}
    since = (datetime.now() - timedelta(days=days)).strftime("%d-%b-%Y")
    last_uid = int(kv_get(conn, f"imap_last_uid:{imap.folder}", "0") or 0)
    max_uid = last_uid

    with imaplib.IMAP4_SSL(imap.host, imap.port) as m:
        m.login(imap.user, imap.password)
        m.select(imap.folder, readonly=True)
        typ, data = m.uid("search", None, f"(SINCE {since})")
        uids = [int(u) for u in (data[0].split() if data and data[0] else [])]
        for uid in uids:
            if uid <= last_uid:
                continue
            max_uid = max(max_uid, uid)
            typ, msg_data = m.uid("fetch", str(uid), "(BODY.PEEK[])")
            if not msg_data or not isinstance(msg_data[0], tuple):
                continue
            msg = email.message_from_bytes(msg_data[0][1])
            sender = parseaddr(_decode(msg.get("From")))[1].lower()
            subject = _decode(msg.get("Subject"))
            body = _body_text(msg)

            # バウンス
            if BOUNCE_FROM_RE.search(sender) or BOUNCE_FROM_RE.search(subject):
                for addr in set(a.lower() for a in EMAIL_RE.findall(body)):
                    row = conn.execute(
                        "SELECT id FROM targets WHERE lower(email)=? AND status='sent'", (addr,)
                    ).fetchone()
                    if row:
                        add_suppression(conn, addr, "bounce")
                        conn.execute("UPDATE targets SET status='failed', error='bounced' WHERE id=?", (row["id"],))
                        conn.commit()
                        stats["bounced"] += 1
                        log.info("バウンス: %s", addr)
                continue

            # 送信先からの返信か
            in_reply_to = (msg.get("In-Reply-To") or "") + " " + (msg.get("References") or "")
            row = None
            mids = re.findall(r"<[^>]+>", in_reply_to)
            if mids:
                row = conn.execute(
                    f"SELECT id, email FROM targets WHERE message_id IN ({','.join('?' * len(mids))})", mids
                ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT id, email FROM targets WHERE lower(email)=? AND status='sent' ORDER BY sent_at DESC",
                    (sender,),
                ).fetchone()
            if row is None:
                continue

            conn.execute("UPDATE targets SET replied=1 WHERE id=?", (row["id"],))
            conn.commit()
            stats["replies"] += 1
            reply_text = subject + "\n" + _strip_quote(body)
            if UNSUB_RE.search(reply_text):
                add_suppression(conn, row["email"], "unsubscribe_reply")
                if sender and sender != row["email"].lower():
                    add_suppression(conn, sender, "unsubscribe_reply")
                stats["unsubscribed"] += 1
                log.info("配信停止の依頼: %s", sender)
            else:
                log.info("返信あり: %s 件名: %s", sender, subject)

    kv_set(conn, f"imap_last_uid:{imap.folder}", str(max_uid))
    return stats

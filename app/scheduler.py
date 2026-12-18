"""常駐実行（daemon）。docker compose で動かす想定。

- 毎日 collect.time に収集 → auto_campaigns の選定・文面作成
- reply_check_every_min ごとに返信・配信停止を確認
- 送信時間帯は、承認済みメールを制限を守って 1 通ずつ送る
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from .collect import run_collect
from .compose import run_compose
from .config import Settings
from .db import connect, kv_get, kv_set
from .replies import run_check_replies
from .select_targets import run_select
from .sender import in_send_window, run_send

log = logging.getLogger(__name__)


def _daily_due(conn, key: str, hhmm: str) -> bool:
    today = datetime.now().strftime("%Y-%m-%d")
    return datetime.now().strftime("%H:%M") >= hhmm and kv_get(conn, key) != today


def run_daemon(settings: Settings) -> None:
    cfg = settings.scheduler
    log.info("daemon 開始（DRY_RUN=%s）", settings.dry_run)
    while True:
        conn = connect(settings.db_path)
        try:
            # 1) 収集 + 自動キャンペーン
            if cfg.get("collect_enabled", True) and _daily_due(conn, "daily_collect", cfg.get("collect_time", "03:00")):
                kv_set(conn, "daily_collect", datetime.now().strftime("%Y-%m-%d"))
                log.info("[daily] 収集を開始")
                log.info("[daily] 収集結果: %s", run_collect(settings, conn))
                for name in cfg.get("auto_campaigns", []) or []:
                    picked = run_select(settings, conn, name,
                                        limit=cfg.get("auto_select_per_day"))
                    n = run_compose(settings, conn, name)
                    log.info("[daily] キャンペーン %s: 選定 %d 件 / 文面作成 %d 件", name, len(picked), n)

            # 2) 返信チェック
            every = int(cfg.get("reply_check_every_min", 30))
            last = kv_get(conn, "last_reply_check")
            if every > 0 and (not last or datetime.now() - datetime.fromisoformat(last) >= timedelta(minutes=every)):
                kv_set(conn, "last_reply_check", datetime.now().isoformat(timespec="seconds"))
                try:
                    log.info("[replies] %s", run_check_replies(settings, conn))
                except Exception as e:
                    log.warning("返信チェックに失敗: %s", e)

            # 3) 送信（1 ループ 1 通。間隔待ちは run_send 内で行う）
            if cfg.get("send_enabled", True) and in_send_window(settings):
                run_send(settings, conn, max_count=1, verbose=False)
        except Exception:
            log.exception("daemon ループでエラー")
        finally:
            conn.close()
        time.sleep(30)

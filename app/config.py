"""設定の読み込み。

- 秘密情報（パスワード・APIキー）は環境変数（.env も可）から読む
- 業務設定（検索テーマ・キャンペーン条件・送信間隔など）は config.yaml から読む
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _env(name: str, default: str | None = None, required: bool = False) -> str | None:
    value = os.environ.get(name, default)
    if required and not value:
        raise RuntimeError(f"環境変数 {name} が設定されていません（.env.example を参照）")
    return value


def _env_bool(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class SmtpSettings:
    host: str
    port: int
    user: str
    password: str
    security: str  # "starttls" | "ssl"
    mail_from: str
    from_name: str
    bcc: str | None
    reply_to: str | None


@dataclass
class ImapSettings:
    host: str
    port: int
    user: str
    password: str
    folder: str
    sent_folder: str | None  # 送信済みを IMAP の送信済みフォルダに保存する場合


@dataclass
class LlmSettings:
    model: str
    model_light: str  # 抽出など軽い処理用（未指定なら model と同じ）
    fallbacks: bool   # サーバー側の refusal fallback を使うか


@dataclass
class Settings:
    db_path: Path
    dry_run: bool
    llm: LlmSettings
    yaml: dict[str, Any] = field(default_factory=dict)

    # ----- YAML 由来の便利アクセサ -----
    @property
    def sender(self) -> dict[str, Any]:
        return self.yaml.get("sender", {})

    @property
    def sending(self) -> dict[str, Any]:
        return self.yaml.get("sending", {})

    @property
    def collect(self) -> dict[str, Any]:
        return self.yaml.get("collect", {})

    @property
    def campaigns(self) -> dict[str, Any]:
        return self.yaml.get("campaigns", {}) or {}

    @property
    def scheduler(self) -> dict[str, Any]:
        return self.yaml.get("scheduler", {})

    def company_profile_text(self) -> str:
        p = ROOT / self.sender.get("profile_file", "web_farmer_profile.md")
        return p.read_text(encoding="utf-8") if p.exists() else ""

    # 秘密情報は使う時に読む（collect だけ実行する場合に SMTP 設定を要求しないため）
    def smtp(self) -> SmtpSettings:
        user = _env("SMTP_USER", required=True)
        return SmtpSettings(
            host=_env("SMTP_HOST", required=True),
            port=int(_env("SMTP_PORT", "587")),
            user=user,
            password=_env("SMTP_PASSWORD", required=True),
            security=_env("SMTP_SECURITY", "starttls").lower(),
            mail_from=_env("MAIL_FROM", user),
            from_name=_env("MAIL_FROM_NAME", self.sender.get("company_name", "")),
            bcc=_env("MAIL_BCC") or None,
            reply_to=_env("MAIL_REPLY_TO") or None,
        )

    def imap(self) -> ImapSettings:
        return ImapSettings(
            host=_env("IMAP_HOST", _env("SMTP_HOST"), required=True),
            port=int(_env("IMAP_PORT", "993")),
            user=_env("IMAP_USER", _env("SMTP_USER"), required=True),
            password=_env("IMAP_PASSWORD", _env("SMTP_PASSWORD"), required=True),
            folder=_env("IMAP_FOLDER", "INBOX"),
            sent_folder=_env("IMAP_SENT_FOLDER") or None,
        )


def load_settings(config_path: str | None = None) -> Settings:
    path = Path(config_path or _env("APP_CONFIG", str(ROOT / "config.yaml")))
    data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    model = _env("LLM_MODEL", "claude-opus-5-5")
    return Settings(
        db_path=Path(_env("DB_PATH", str(ROOT / "data" / "leads.db"))),
        dry_run=_env_bool("DRY_RUN", False),
        llm=LlmSettings(
            model=model,
            model_light=_env("LLM_MODEL_LIGHT", model),
            fallbacks=_env_bool("LLM_FALLBACKS", True),
        ),
        yaml=data or {},
    )

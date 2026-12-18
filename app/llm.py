"""Claude API（Anthropic SDK）呼び出しの薄いラッパー。

認証は SDK の標準解決順（ANTHROPIC_API_KEY など）に従う。
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

import anthropic

from .config import LlmSettings

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LlmError(RuntimeError):
    pass


def _extract_json(text: str) -> Any:
    """テキストから JSON を取り出す（```json ブロック / 最初の { から最後の } まで）。"""
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    candidate = m.group(1) if m else text
    candidate = candidate.strip()
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass
    for open_c, close_c in (("{", "}"), ("[", "]")):
        s, e = candidate.find(open_c), candidate.rfind(close_c)
        if s != -1 and e > s:
            try:
                return json.loads(candidate[s : e + 1])
            except json.JSONDecodeError:
                continue
    raise LlmError("LLM の応答から JSON を取り出せませんでした")


class LLM:
    def __init__(self, settings: LlmSettings):
        self.s = settings
        self.client = anthropic.Anthropic(max_retries=4)

    def _create(self, **kwargs):
        if self.s.fallbacks:
            return self.client.beta.messages.create(
                betas=[FALLBACK_BETA], fallbacks="default", **kwargs
            )
        return self.client.beta.messages.create(**kwargs)

    def _run(self, *, model: str, system: str, messages: list, effort: str,
             tools: list | None = None, fmt: dict | None = None,
             max_tokens: int = 16000):
        output_config: dict[str, Any] = {"effort": effort}
        if fmt:
            output_config["format"] = fmt
        kwargs: dict[str, Any] = dict(
            model=model, max_tokens=max_tokens, system=system,
            messages=messages, output_config=output_config,
        )
        if tools:
            kwargs["tools"] = tools

        resp = self._create(**kwargs)
        # サーバーツール（web_search）の反復上限に達した場合は再開する
        for _ in range(5):
            if resp.stop_reason != "pause_turn":
                break
            messages = messages + [{"role": "assistant", "content": resp.content}]
            kwargs["messages"] = messages
            if getattr(resp, "container", None):
                kwargs["container"] = resp.container.id
            resp = self._create(**kwargs)

        if resp.stop_reason == "refusal":
            raise LlmError(f"LLM がリクエストを拒否しました: {getattr(resp, 'stop_details', None)}")
        if resp.stop_reason == "max_tokens":
            raise LlmError("LLM の出力が max_tokens に達しました")
        if resp.stop_reason == "pause_turn":
            raise LlmError("web 検索が完了しませんでした（pause_turn が続いた）")
        return resp

    @staticmethod
    def _text(resp) -> str:
        return "\n".join(b.text for b in resp.content if b.type == "text")

    def json(self, system: str, user: str, schema: dict, *, light: bool = False,
             effort: str = "low") -> dict:
        """構造化出力（JSON スキーマ）で 1 回呼び出す。"""
        resp = self._run(
            model=self.s.model_light if light else self.s.model,
            system=system,
            messages=[{"role": "user", "content": user}],
            effort=effort,
            fmt={"type": "json_schema", "schema": schema},
        )
        return json.loads(self._text(resp))

    def web_research_json(self, system: str, user: str, schema: dict, *,
                          max_searches: int = 8, effort: str = "medium",
                          allowed_domains: list[str] | None = None,
                          blocked_domains: list[str] | None = None) -> dict:
        """Claude の web_search ツールで調査させ、結果を JSON で受け取る。

        web 検索の応答は自由文で受け取り、JSON として読めなければ
        2 回目の呼び出しで構造化出力に変換する。
        """
        tool: dict[str, Any] = {
            "type": "web_search_20260318",
            "name": "web_search",
            "max_uses": max_searches,
            "user_location": {"type": "approximate", "country": "JP", "timezone": "Asia/Tokyo"},
        }
        if allowed_domains:
            tool["allowed_domains"] = allowed_domains
        elif blocked_domains:
            tool["blocked_domains"] = blocked_domains

        resp = self._run(
            model=self.s.model, system=system,
            messages=[{"role": "user", "content": user}],
            effort=effort, tools=[tool],
        )
        text = self._text(resp)
        try:
            return _extract_json(text)
        except LlmError:
            log.info("web 検索結果を構造化出力で整形し直します")
            return self.json(
                "与えられた調査結果テキストを、指定の JSON スキーマに忠実に変換してください。"
                "テキストにない情報を作らないでください。",
                text, schema, light=True,
            )

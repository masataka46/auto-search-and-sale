"""企業サイトのクロールとメールアドレス抽出。

- robots.txt を尊重し、同一ドメイン内の少数ページ（トップ・会社概要・お問い合わせ等）のみ取得する
- メールアドレスは「実際にページ上に公表されているもの」だけを採用し、取得元 URL を記録する
- 「広告メール・営業メールお断り」等の表示を検出する
"""
from __future__ import annotations

import logging
import re
import time
import urllib.robotparser
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (compatible; CompanyInfoCollector/1.0)"
TIMEOUT = 15
MAX_BYTES = 2_000_000

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# 「info [at] example.co.jp」「info＠example.co.jp」のような表記
OBFUSCATED_RE = re.compile(
    r"([A-Za-z0-9._%+\-]+)\s*(?:\[at\]|\(at\)|＠|\s+at\s+|\[@\]|（at）)\s*"
    r"([A-Za-z0-9\-]+(?:\s*(?:\.|\[dot\]|\(dot\))\s*[A-Za-z0-9\-]+)+)",
    re.I,
)

# 連絡先が載っていそうなページ
LINK_HINTS = [
    "contact", "inquiry", "toiawase", "otoiawase", "company", "about", "corporate",
    "profile", "gaiyou", "gaiyo", "outline", "access",
    "お問い合わせ", "お問合せ", "問い合わせ", "会社概要", "会社案内", "企業情報", "企業概要", "アクセス",
]

# 特定電子メール法上、送信を拒否する旨の表示に該当しうる文言
OPT_OUT_PATTERNS = [
    r"(広告|宣伝|営業|勧誘|セールス|販売促進|特定電子)[^。\n]{0,20}(メール|電子メール)[^。\n]{0,20}(お断り|お断わり|ご遠慮|禁止|拒否|送らないで|送信しないで|受け付けて?おりません|受け付けません)",
    r"(メール|電子メール)[^。\n]{0,10}による[^。\n]{0,10}(営業|勧誘|広告|セールス)[^。\n]{0,20}(お断り|ご遠慮|禁止|受け付け)",
    r"(営業|勧誘|セールス)[^。\n]{0,10}(目的|のご連絡|のご案内)[^。\n]{0,30}(お断り|ご遠慮|禁止|受け付けて?おりません|対応いたしかねます)",
    r"未承諾広告",
]
OPT_OUT_RE = re.compile("|".join(OPT_OUT_PATTERNS))

# 送ってはいけない／送るべきでない役割アドレス
EXCLUDE_LOCAL_PARTS = re.compile(
    r"^(no-?reply|do-?not-?reply|mailer-daemon|postmaster|abuse|privacy|kojinjoho|"
    r"recruit|saiyo|saiyou|jinji|career|careers|job|jobs|ir|press|kouhou|webmaster|"
    r"admin|root|hostmaster|example)\b",
    re.I,
)
PREFERRED_LOCAL_PARTS = ["sales", "eigyo", "info", "contact", "inquiry", "toiawase", "otoiawase", "office", "support"]
IGNORE_DOMAINS = {"example.com", "example.co.jp", "example.jp", "sentry.io", "wixpress.com",
                  "domain.com", "email.com", "sample.com", "xxx.co.jp"}
IGNORE_TLDS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")


@dataclass
class FoundEmail:
    email: str
    source_url: str
    kind: str  # generic / personal / role_excluded


@dataclass
class CrawlResult:
    domain: str
    website: str
    pages: dict[str, str] = field(default_factory=dict)  # url -> 本文テキスト（短縮済み）
    emails: list[FoundEmail] = field(default_factory=list)
    opt_out_notice: bool = False
    opt_out_evidence: str | None = None
    status: str = "ok"
    error: str | None = None


def normalize_domain(url_or_domain: str) -> str:
    s = url_or_domain.strip()
    if "://" not in s:
        s = "http://" + s
    host = (urlparse(s).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _registrable(host: str) -> str:
    """ざっくりした登録ドメイン（co.jp 等の 2 段 TLD を考慮）。"""
    parts = host.lower().split(".")
    if len(parts) >= 3 and parts[-2] in {"co", "or", "ne", "ac", "go", "ed", "gr", "lg", "ad", "com", "net", "org"}:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


class Crawler:
    def __init__(self, delay_sec: float = 2.0, max_pages: int = 6):
        self.delay = delay_sec
        self.max_pages = max_pages
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "ja,en;q=0.8"})
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    # ---------- HTTP ----------
    def _allowed(self, url: str) -> bool:
        p = urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                r = self.session.get(base + "/robots.txt", timeout=TIMEOUT)
                if r.status_code == 200:
                    rp.parse(r.text.splitlines())
                else:
                    rp = None  # robots.txt なし = 制限なし
            except requests.RequestException:
                rp = None
            self._robots[base] = rp
        rp = self._robots[base]
        return True if rp is None else rp.can_fetch(USER_AGENT, url)

    def _get(self, url: str) -> tuple[str, str] | None:
        if not self._allowed(url):
            log.info("robots.txt により取得しません: %s", url)
            return None
        try:
            r = self.session.get(url, timeout=TIMEOUT, allow_redirects=True, stream=True)
            ctype = r.headers.get("Content-Type", "")
            if r.status_code != 200 or "html" not in ctype:
                return None
            content = r.raw.read(MAX_BYTES, decode_content=True)
            r.encoding = r.encoding if r.encoding and r.encoding.lower() != "iso-8859-1" else r.apparent_encoding
            try:
                html = content.decode(r.encoding or "utf-8", errors="replace")
            except LookupError:
                html = content.decode("utf-8", errors="replace")
            return r.url, html
        except requests.RequestException as e:
            log.debug("取得失敗 %s: %s", url, e)
            return None
        finally:
            time.sleep(self.delay)

    # ---------- 解析 ----------
    @staticmethod
    def _emails_from_html(html: str, soup: BeautifulSoup, text: str) -> set[str]:
        found: set[str] = set()
        for a in soup.select('a[href^="mailto:"]'):
            addr = a["href"][7:].split("?")[0].strip()
            found.update(EMAIL_RE.findall(addr))
        found.update(EMAIL_RE.findall(text))
        for user, dom in OBFUSCATED_RE.findall(text):
            dom = re.sub(r"\s*(\[dot\]|\(dot\))\s*", ".", dom, flags=re.I).replace(" ", "")
            found.add(f"{user}@{dom}")
        # Cloudflare のメール保護（data-cfemail）
        for el in soup.select("[data-cfemail]"):
            try:
                enc = el["data-cfemail"]
                key = int(enc[:2], 16)
                dec = "".join(chr(int(enc[i:i + 2], 16) ^ key) for i in range(2, len(enc), 2))
                found.update(EMAIL_RE.findall(dec))
            except (ValueError, KeyError):
                pass
        return found

    @staticmethod
    def classify(email: str, site_domain: str) -> str | None:
        email = email.strip().strip(".").lower()
        local, _, dom = email.partition("@")
        if not dom or dom in IGNORE_DOMAINS or dom.endswith(IGNORE_TLDS):
            return None
        if re.search(r"@\d+x\.", email):  # logo@2x.png など
            return None
        if EXCLUDE_LOCAL_PARTS.match(local):
            return "role_excluded"
        if _registrable(dom) != _registrable(site_domain):
            # サイトと別ドメインのアドレス（制作会社・フリーメール等）は個別扱い
            return "personal"
        if any(local.startswith(p) for p in PREFERRED_LOCAL_PARTS):
            return "generic"
        return "personal"

    def _candidate_links(self, base_url: str, soup: BeautifulSoup, domain: str) -> list[str]:
        scored: list[tuple[int, str]] = []
        for a in soup.find_all("a", href=True):
            href = urljoin(base_url, a["href"]).split("#")[0]
            if not href.startswith("http") or normalize_domain(href) != domain:
                continue
            label = (a.get_text(" ", strip=True) + " " + href).lower()
            score = sum(1 for h in LINK_HINTS if h in label)
            if score:
                scored.append((score, href))
        seen, out = set(), []
        for _, href in sorted(scored, key=lambda x: -x[0]):
            if href not in seen:
                seen.add(href)
                out.append(href)
        return out

    def crawl(self, website: str) -> CrawlResult:
        if "://" not in website:
            website = "https://" + website
        domain = normalize_domain(website)
        result = CrawlResult(domain=domain, website=website)

        first = self._get(website)
        if first is None and website.startswith("https://"):
            first = self._get("http://" + website[len("https://"):])
        if first is None:
            result.status = "robots_denied" if not self._allowed(website) else "error"
            result.error = "トップページを取得できませんでした"
            return result

        queue = [first]
        visited: set[str] = set()
        emails: dict[str, FoundEmail] = {}
        links: list[str] = []

        while queue or links:
            if queue:
                url, html = queue.pop(0)
            else:
                nxt = links.pop(0)
                if nxt in visited:
                    continue
                got = self._get(nxt)
                visited.add(nxt)
                if got is None:
                    continue
                url, html = got
            visited.add(url)

            soup = BeautifulSoup(html, "html.parser")
            for t in soup(["script", "style", "noscript", "svg"]):
                t.decompose()
            text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
            result.pages[url] = text[:6000]

            for e in self._emails_from_html(html, soup, text):
                kind = self.classify(e, domain)
                if kind and e.lower() not in emails:
                    emails[e.lower()] = FoundEmail(e.lower(), url, kind)

            if not result.opt_out_notice:
                m = OPT_OUT_RE.search(text)
                if m:
                    s = max(0, m.start() - 40)
                    result.opt_out_notice = True
                    result.opt_out_evidence = f"{url}: …{text[s:m.end() + 40]}…"

            if len(visited) == 1:
                links = self._candidate_links(url, soup, domain)
            if len(visited) >= self.max_pages:
                break

        result.emails = list(emails.values())
        if not any(e.kind != "role_excluded" for e in result.emails):
            result.status = "no_email"
        return result

#!/usr/bin/env python3
"""Deal Radar Public Cloud Run Proxy (stdlib-only, broker-backed).

Replaces cloudflare-worker/src/index.js without holding any static GITHUB_PAT.
Instead, POST /api/trigger-refresh authenticates to conductor-gh-broker using
a GCP IAM identity token from the Cloud Run metadata server and invokes
POST /v1/actions/dispatch.

Endpoints:
  GET  /api/health (also /health, /healthz)
  POST /api/trigger-refresh
  POST /api/translate-intent
  POST /api/fetch-link-meta
"""
from __future__ import annotations

from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import html
import ipaddress
import json
import math
import os
import re
import socket
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_ALLOWED_ORIGINS = (
    "https://techleek.github.io",
    "https://ericlee88.github.io",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
)
COOLDOWN_SECONDS = 15 * 60
FUZZY_IP_LIMIT_PER_HOUR = 10
MAX_BODY_BYTES = 64 * 1024
MAX_HTML_BYTES = 300_000


@dataclass(frozen=True)
class ProxyConfig:
    broker_url: str
    github_repo: str = "techleek/deal-radar-black-friday"
    github_workflow: str = "deploy-pages.yml"
    github_branch: str = "main"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    allowed_origins: tuple[str, ...] = DEFAULT_ALLOWED_ORIGINS
    cooldown_seconds: int = COOLDOWN_SECONDS
    fuzzy_ip_limit_per_hour: int = FUZZY_IP_LIMIT_PER_HOUR

    @classmethod
    def from_env(cls) -> ProxyConfig:
        broker_url = os.environ.get("BROKER_URL", "").strip().rstrip("/")
        if broker_url and not broker_url.startswith("https://"):
            raise ValueError("BROKER_URL must start with https://")
        raw_origins = os.environ.get("ALLOWED_ORIGINS", "").strip()
        if raw_origins:
            origins = tuple(o.strip().rstrip("/") for o in raw_origins.split(",") if o.strip())
        else:
            origins = DEFAULT_ALLOWED_ORIGINS
        return cls(
            broker_url=broker_url,
            github_repo=os.environ.get("GITHUB_REPO", "techleek/deal-radar-black-friday").strip(),
            github_workflow=os.environ.get("GITHUB_WORKFLOW", "deploy-pages.yml").strip(),
            github_branch=os.environ.get("GITHUB_BRANCH", "main").strip(),
            gemini_api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
            gemini_model=os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip(),
            allowed_origins=origins or DEFAULT_ALLOWED_ORIGINS,
        )


def fetch_gcp_identity_token(
    audience: str,
    *,
    urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
) -> str:
    env_tok = os.environ.get("BROKER_ID_TOKEN", "").strip()
    if env_tok:
        return env_tok
    aud = audience.strip().rstrip("/")
    url = (
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity"
        f"?audience={urllib.parse.quote(aud, safe='')}&format=full"
    )
    req = urllib.request.Request(url, headers={"Metadata-Flavor": "Google"}, method="GET")
    with urlopen_fn(req, timeout=5) as resp:
        tok = resp.read().decode("utf-8").strip()
    if not tok:
        raise RuntimeError("metadata server returned empty identity token")
    return tok


def is_private_or_blocked_host(
    hostname: str,
    *,
    getaddrinfo_fn: Callable[..., Any] = socket.getaddrinfo,
) -> bool:
    h = (hostname or "").strip().lower().strip("[]")
    if not h or h == "localhost" or h.endswith(".local") or h.endswith(".internal"):
        return True
    try:
        ip_obj = ipaddress.ip_address(h)
        return not ip_obj.is_global
    except ValueError:
        pass
    try:
        infos = getaddrinfo_fn(h, None, proto=socket.IPPROTO_TCP)
    except OSError:
        return True
    if not infos:
        return True
    for info in infos:
        addr = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(addr)
        except ValueError:
            return True
        if not ip_obj.is_global:
            return True
    return False


def extract_price_from_json_ld(obj: Any) -> float | None:
    if isinstance(obj, list):
        for item in obj:
            p = extract_price_from_json_ld(item)
            if p is not None:
                return p
        return None
    if not isinstance(obj, dict):
        return None
    if "@graph" in obj:
        p = extract_price_from_json_ld(obj["@graph"])
        if p is not None:
            return p
    raw_type = obj.get("@type", "")
    t = ",".join(str(x) for x in raw_type).lower() if isinstance(raw_type, list) else str(raw_type).lower()
    if "product" in t and "offers" in obj:
        p = extract_price_from_json_ld(obj["offers"])
        if p is not None:
            return p
    if "offer" in t or "price" in obj or "lowPrice" in obj:
        for key in ("price", "lowPrice"):
            raw = obj.get(key)
            if raw is None:
                continue
            cleaned = re.sub(r"[$,\s]", "", str(raw))
            try:
                num = float(cleaned)
            except ValueError:
                continue
            if math.isfinite(num) and num > 0:
                return round(num, 2)
        if "offers" in obj:
            return extract_price_from_json_ld(obj["offers"])
    return None


def parse_html_link_meta(page_html: str) -> tuple[str, float | None]:
    snippet = page_html[:MAX_HTML_BYTES]
    title = ""
    for pat in (
        r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:title["\']',
        r"<title[^>]*>([^<]+)</title>",
    ):
        m = re.search(pat, snippet, flags=re.IGNORECASE)
        if m and m.group(1):
            title = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()
            break

    price: float | None = None
    for m in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>([\s\S]*?)</script>',
        snippet,
        flags=re.IGNORECASE,
    ):
        try:
            p = extract_price_from_json_ld(json.loads(m.group(1)))
        except ValueError:
            continue
        if p is not None:
            price = p
            break

    if price is None:
        for pat in (
            r'property=["\'](?:og|product):price:amount["\'][^>]+content=["\']([0-9,]+(?:\.[0-9]{1,2})?)["\']',
            r'itemprop=["\']price["\'][^>]+content=["\']([0-9,]+(?:\.[0-9]{1,2})?)["\']',
        ):
            m = re.search(pat, snippet, flags=re.IGNORECASE)
            if m and m.group(1):
                try:
                    v = float(m.group(1).replace(",", ""))
                except ValueError:
                    continue
                if math.isfinite(v) and v > 0:
                    price = round(v, 2)
                    break

    return title, price


class DealRadarProxyApp:
    def __init__(
        self,
        cfg: ProxyConfig,
        *,
        now_fn: Callable[[], float] = time.time,
        id_token_fn: Callable[[str], str] | None = None,
        urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
        getaddrinfo_fn: Callable[..., Any] = socket.getaddrinfo,
    ) -> None:
        self.cfg = cfg
        self._now = now_fn
        self._urlopen = urlopen_fn
        self._getaddrinfo = getaddrinfo_fn
        self._id_token = id_token_fn or (lambda aud: fetch_gcp_identity_token(aud, urlopen_fn=self._urlopen))
        self._lock = threading.Lock()
        self._last_refresh_ts: float | None = None
        self._fuzzy_hits: dict[str, list[float]] = {}

    def cors_headers(self, origin: str) -> dict[str, str]:
        clean = (origin or "").strip().rstrip("/")
        allowed = clean if clean in self.cfg.allowed_origins else self.cfg.allowed_origins[0]
        return {
            "Access-Control-Allow-Origin": allowed,
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
            "Vary": "Origin",
        }

    def handle_request(
        self,
        *,
        method: str,
        path: str,
        raw_body: bytes,
        client_ip: str,
    ) -> tuple[int, dict[str, Any]]:
        norm_path = urllib.parse.urlsplit(path).path
        if method == "GET" and norm_path in ("/api/health", "/health", "/healthz"):
            return 200, {
                "ok": True,
                "refresh_enabled": bool(self.cfg.broker_url),
                "fuzzy_gemini_enabled": bool(self.cfg.gemini_api_key),
                "link_meta_enabled": True,
            }
        if method == "POST" and norm_path == "/api/trigger-refresh":
            return self._handle_trigger_refresh()
        if method == "POST" and norm_path == "/api/translate-intent":
            return self._handle_translate_intent(raw_body, client_ip)
        if method == "POST" and norm_path == "/api/fetch-link-meta":
            return self._handle_fetch_link_meta(raw_body)
        return 404, {"ok": False, "message": "Not found"}

    def _handle_trigger_refresh(self) -> tuple[int, dict[str, Any]]:
        if not self.cfg.broker_url:
            return 503, {"ok": False, "message": "Proxy missing BROKER_URL configuration."}

        now = self._now()
        with self._lock:
            if self._last_refresh_ts is not None:
                elapsed = now - self._last_refresh_ts
                if elapsed < self.cfg.cooldown_seconds:
                    remain_min = max(1, math.ceil((self.cfg.cooldown_seconds - elapsed) / 60.0))
                    return 202, {
                        "ok": True,
                        "already_running": True,
                        "message": f"Price refresh was triggered recently. Reload in ~{remain_min} min (15-min global cooldown).",
                    }

        try:
            id_token = self._id_token(self.cfg.broker_url)
        except Exception as exc:
            return 502, {"ok": False, "message": f"Failed minting GCP identity token: {str(exc)[:140]}"}

        payload = json.dumps(
            {
                "repo": self.cfg.github_repo,
                "workflow_id": self.cfg.github_workflow,
                "ref": self.cfg.github_branch,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self.cfg.broker_url}/v1/actions/dispatch",
            data=payload,
            headers={
                "Authorization": f"Bearer {id_token}",
                "Content-Type": "application/json",
                "User-Agent": "deal-radar-cloud-run-proxy",
            },
            method="POST",
        )
        try:
            with self._urlopen(req, timeout=15) as resp:
                status = getattr(resp, "status", 200)
                if status in (200, 202, 204):
                    with self._lock:
                        self._last_refresh_ts = self._now()
                    return 200, {
                        "ok": True,
                        "message": "Live Gemini price refresh triggered! New prices will publish in ~3-4 min.",
                    }
                return 502, {"ok": False, "message": f"Broker dispatch returned unexpected HTTP {status}."}
        except urllib.error.HTTPError as exc:
            err_text = exc.read().decode("utf-8", errors="replace")[:140]
            return 502, {"ok": False, "message": f"Broker dispatch failed (HTTP {exc.code}): {err_text}"}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return 502, {"ok": False, "message": f"Broker dispatch unreachable: {str(exc)[:140]}"}

    def _handle_translate_intent(self, raw_body: bytes, client_ip: str) -> tuple[int, dict[str, Any]]:
        if not self.cfg.gemini_api_key:
            return 501, {"ok": False, "message": "Fuzzy Gemini mode is not configured on this proxy."}

        now = self._now()
        cutoff = now - 3600.0
        with self._lock:
            hits = [ts for ts in self._fuzzy_hits.get(client_ip, []) if ts > cutoff]
            if len(hits) >= self.cfg.fuzzy_ip_limit_per_hour:
                self._fuzzy_hits[client_ip] = hits
                return 429, {
                    "ok": False,
                    "message": "Hourly fuzzy search limit reached. Try again later or paste an Amazon URL.",
                }

        try:
            body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except (UnicodeDecodeError, ValueError):
            body = {}
        raw_intent = str((body or {}).get("raw_intent") or "").strip()
        if not raw_intent:
            return 400, {"ok": False, "message": "raw_intent is required."}

        prompt = (
            "You are a Black Friday Amazon shopping analyst.\n"
            f'User intent: "{raw_intent}"\n'
            "Return ONLY a raw JSON object (no markdown) with 2 concrete candidate products to compare:\n"
            '{"title":"Short mission title","decision_framing":"1-sentence buying trade-off summary",'
            '"options":[{"branch_label":"Pick #1 | Best Overall","is_recommended_branch":true,'
            '"title":"Exact Product Name","asin_or_sku":"10-char B0... ASIN if certain, else empty string",'
            '"strike_price":0,"scout_notes":"1-sentence why this is a strong pick"}]}'
        )
        gem_url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{urllib.parse.quote(self.cfg.gemini_model, safe='')}:generateContent"
            f"?key={urllib.parse.quote(self.cfg.gemini_api_key, safe='')}"
        )
        gem_body = json.dumps(
            {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            gem_url,
            data=gem_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._urlopen(req, timeout=20) as resp:
                gem_json = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return 502, {"ok": False, "message": f"Gemini HTTP {exc.code}"}
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return 502, {"ok": False, "message": "Gemini request failed."}

        with self._lock:
            hits = [ts for ts in self._fuzzy_hits.get(client_ip, []) if ts > cutoff]
            hits.append(now)
            self._fuzzy_hits[client_ip] = hits

        try:
            text = gem_json["candidates"][0]["content"]["parts"][0]["text"]
            spec = json.loads(text)
        except (KeyError, IndexError, TypeError, ValueError):
            return 502, {"ok": False, "message": "Failed to parse Gemini JSON."}
        return 200, {"ok": True, "spec": spec}

    def _handle_fetch_link_meta(self, raw_body: bytes) -> tuple[int, dict[str, Any]]:
        try:
            body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except (UnicodeDecodeError, ValueError):
            body = {}
        raw_url = str((body or {}).get("url") or "").strip()
        parsed = urllib.parse.urlsplit(raw_url)
        if parsed.scheme != "https" or not parsed.hostname:
            return 400, {"ok": False, "message": "Only public HTTPS product URLs are supported."}
        if is_private_or_blocked_host(parsed.hostname, getaddrinfo_fn=self._getaddrinfo):
            return 400, {"ok": False, "message": "Only public HTTPS product URLs are supported."}

        req = urllib.request.Request(
            raw_url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
            },
            method="GET",
        )
        try:
            with self._urlopen(req, timeout=6) as resp:
                raw_html = resp.read(MAX_HTML_BYTES).decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            return 200, {"ok": False, "message": f"Retailer returned HTTP {exc.code}"}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return 200, {"ok": False, "message": f"Metadata fetch unavailable: {str(exc)[:100]}"}

        title, price = parse_html_link_meta(raw_html)
        return 200, {"ok": True, "title": title, "price": price}


def make_handler(app: DealRadarProxyApp) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, data: dict[str, Any], origin: str) -> None:
            raw = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in app.cors_headers(origin).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_OPTIONS(self) -> None:  # noqa: N802
            origin = self.headers.get("Origin", "")
            self.send_response(204)
            for k, v in app.cors_headers(origin).items():
                self.send_header(k, v)
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            origin = self.headers.get("Origin", "")
            status, body = app.handle_request(
                method="GET",
                path=self.path,
                raw_body=b"",
                client_ip=self._client_ip(),
            )
            self._send_json(status, body, origin)

        def do_POST(self) -> None:  # noqa: N802
            origin = self.headers.get("Origin", "")
            raw_len = self.headers.get("Content-Length")
            try:
                length = int(raw_len) if raw_len is not None else 0
            except ValueError:
                self._send_json(400, {"ok": False, "message": "Invalid Content-Length"}, origin)
                return
            if length < 0 or length > MAX_BODY_BYTES:
                self._send_json(413, {"ok": False, "message": "Request body too large"}, origin)
                return
            raw_body = self.rfile.read(length) if length > 0 else b""
            status, body = app.handle_request(
                method="POST",
                path=self.path,
                raw_body=raw_body,
                client_ip=self._client_ip(),
            )
            self._send_json(status, body, origin)

        def _client_ip(self) -> str:
            xff = self.headers.get("X-Forwarded-For", "").strip()
            if xff:
                return xff.split(",")[0].strip() or "unknown"
            return (self.client_address[0] if self.client_address else "") or "unknown"

        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"[deal-radar-proxy] {self.address_string()} - {fmt % args}", flush=True)

    return Handler


def main() -> None:
    cfg = ProxyConfig.from_env()
    app = DealRadarProxyApp(cfg)
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(app))
    print(f"Listening on 0.0.0.0:{port} (service=deal-radar-proxy)", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()

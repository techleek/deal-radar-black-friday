import io
import json
import unittest
import urllib.error

import app as proxy_app


class _FakeResp:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self, n: int = -1) -> bytes:
        return self._body if n < 0 else self._body[:n]

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


class DealRadarProxyTests(unittest.TestCase):
    def _make_app(self, *, now_box: list[float] | None = None, urlopen_fn=None, broker_url="https://broker.a.run.app"):
        t = now_box if now_box is not None else [1000.0]
        cfg = proxy_app.ProxyConfig(
            broker_url=broker_url,
            github_repo="techleek/deal-radar-black-friday",
            github_workflow="deploy-pages.yml",
            github_branch="main",
            gemini_api_key="test-gem-key",
        )
        return proxy_app.DealRadarProxyApp(
            cfg,
            now_fn=lambda: t[0],
            id_token_fn=lambda aud: f"id-tok-for-{aud}",
            urlopen_fn=urlopen_fn or (lambda req, timeout=15: _FakeResp(b'{"ok":true}', 200)),
            getaddrinfo_fn=lambda host, port, proto=0: [(2, 1, 6, "", ("93.184.216.34", 0))],
        )

    def test_health_reports_broker_and_gemini(self) -> None:
        app = self._make_app()
        status, body = app.handle_request(method="GET", path="/api/health", raw_body=b"", client_ip="1.2.3.4")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(body["refresh_enabled"])
        self.assertTrue(body["fuzzy_gemini_enabled"])

    def test_trigger_refresh_dispatches_via_broker_and_enforces_cooldown(self) -> None:
        calls = []

        def fake_urlopen(req, timeout=15):
            calls.append((req.full_url, dict(req.header_items()), json.loads(req.data.decode("utf-8"))))
            return _FakeResp(b'{"ok":true}', 200)

        now = [1000.0]
        app = self._make_app(now_box=now, urlopen_fn=fake_urlopen)

        status, body = app.handle_request(method="POST", path="/api/trigger-refresh", raw_body=b"", client_ip="1.2.3.4")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(len(calls), 1)
        url, headers, payload = calls[0]
        self.assertEqual(url, "https://broker.a.run.app/v1/actions/dispatch")
        self.assertEqual(headers["Authorization"], "Bearer id-tok-for-https://broker.a.run.app")
        self.assertEqual(
            payload,
            {"repo": "techleek/deal-radar-black-friday", "workflow_id": "deploy-pages.yml", "ref": "main"},
        )

        # Within 15-min cooldown -> 202 without hitting broker again
        now[0] += 60.0
        status2, body2 = app.handle_request(method="POST", path="/api/trigger-refresh", raw_body=b"", client_ip="1.2.3.4")
        self.assertEqual(status2, 202)
        self.assertTrue(body2["already_running"])
        self.assertEqual(len(calls), 1)

        # After cooldown -> dispatches again
        now[0] += 900.0
        status3, _ = app.handle_request(method="POST", path="/api/trigger-refresh", raw_body=b"", client_ip="1.2.3.4")
        self.assertEqual(status3, 200)
        self.assertEqual(len(calls), 2)

    def test_trigger_refresh_missing_broker_and_upstream_error(self) -> None:
        app_no_broker = self._make_app(broker_url="")
        status, _ = app_no_broker.handle_request(method="POST", path="/api/trigger-refresh", raw_body=b"", client_ip="1.2.3.4")
        self.assertEqual(status, 503)

        def fail_urlopen(req, timeout=15):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b"denied"))

        app_err = self._make_app(urlopen_fn=fail_urlopen)
        status2, body2 = app_err.handle_request(method="POST", path="/api/trigger-refresh", raw_body=b"", client_ip="1.2.3.4")
        self.assertEqual(status2, 502)
        self.assertIn("HTTP 403", body2["message"])

    def test_fetch_link_meta_blocks_private_hosts_and_parses_json_ld(self) -> None:
        app = self._make_app(
            urlopen_fn=lambda req, timeout=6: _FakeResp(
                b'<html><head><meta property="og:title" content="Test Headphones">'
                b'<script type="application/ld+json">{"@type":"Product","offers":{"price":"199.99"}}</script></head></html>'
            )
        )
        bad_status, _ = app.handle_request(
            method="POST",
            path="/api/fetch-link-meta",
            raw_body=json.dumps({"url": "https://127.0.0.1/secret"}).encode(),
            client_ip="1.2.3.4",
        )
        self.assertEqual(bad_status, 400)

        ok_status, body = app.handle_request(
            method="POST",
            path="/api/fetch-link-meta",
            raw_body=json.dumps({"url": "https://example.com/item"}).encode(),
            client_ip="1.2.3.4",
        )
        self.assertEqual(ok_status, 200)
        self.assertEqual(body["title"], "Test Headphones")
        self.assertEqual(body["price"], 199.99)

    def test_cors_headers(self) -> None:
        app = self._make_app()
        self.assertEqual(app.cors_headers("https://techleek.github.io")["Access-Control-Allow-Origin"], "https://techleek.github.io")
        self.assertEqual(app.cors_headers("https://evil.example")["Access-Control-Allow-Origin"], "https://techleek.github.io")


if __name__ == "__main__":
    unittest.main()

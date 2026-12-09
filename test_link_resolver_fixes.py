import asyncio
import types
import unittest
from unittest.mock import patch

import httpx
from telegram.constants import MessageEntityType

import link_resolver


class TestLinkResolverFixes(unittest.IsolatedAsyncioTestCase):
    def test_extract_all_urls_handles_utf16_emoji_offsets(self):
        text = (
            "🚨🚨🚨آخر يوم في خصم كوبون الموضة\n\n"
            "هنا: https://sal7.ly/Nt0Ia\n"
            "ملابس هنا: https://sal7.ly/OUjUt"
        )
        utf16 = text.encode("utf-16-le")

        def utf16_offset_len(substr: str) -> tuple[int, int]:
            sub_bytes = substr.encode("utf-16-le")
            byte_idx = utf16.index(sub_bytes)
            return byte_idx // 2, len(sub_bytes) // 2

        o1, l1 = utf16_offset_len("https://sal7.ly/Nt0Ia")
        o2, l2 = utf16_offset_len("https://sal7.ly/OUjUt")

        msg = types.SimpleNamespace(
            text=text,
            caption=None,
            entities=[
                types.SimpleNamespace(type=MessageEntityType.URL, offset=o1, length=l1, url=None),
                types.SimpleNamespace(type=MessageEntityType.URL, offset=o2, length=l2, url=None),
            ],
            caption_entities=None,
        )

        urls = link_resolver.extract_all_urls_from_message(msg)
        self.assertEqual(urls, ["https://sal7.ly/Nt0Ia", "https://sal7.ly/OUjUt"])

    def test_parse_playwright_proxy(self):
        self.assertIsNone(link_resolver._parse_playwright_proxy(None))
        self.assertIsNone(link_resolver._parse_playwright_proxy(""))
        self.assertEqual(
            link_resolver._parse_playwright_proxy("http://user:pass@proxy.example.com:8080"),
            {
                "server": "http://proxy.example.com:8080",
                "username": "user",
                "password": "pass",
            },
        )
        self.assertEqual(
            link_resolver._parse_playwright_proxy("socks5://127.0.0.1:1080"),
            {"server": "socks5://127.0.0.1:1080"},
        )

    def test_sal7ly_in_shortener_hosts(self):
        self.assertIn("sal7.ly", link_resolver._SHORTENER_HOSTS)
        self.assertIn("www.sal7.ly", link_resolver._SHORTENER_HOSTS)
        self.assertFalse(link_resolver.is_direct_amazon_url("https://sal7.ly/dqGx9"))

    async def test_init_http_client_uses_redirect_proxy_when_set(self):
        await link_resolver.close_http_client()
        captured_kwargs = {}

        class DummyClient:
            def __init__(self, **kwargs):
                captured_kwargs.update(kwargs)

            async def aclose(self):
                pass

        with (
            patch.object(link_resolver, "REDIRECT_PROXY_URL", "http://user:pass@1.2.3.4:8080"),
            patch.object(link_resolver.httpx, "AsyncClient", DummyClient),
        ):
            await link_resolver.init_http_client()
            self.assertEqual(captured_kwargs.get("proxy"), "http://user:pass@1.2.3.4:8080")
            headers = captured_kwargs.get("headers") or {}
            self.assertIn("User-Agent", headers)
            self.assertIn("Accept", headers)
            self.assertIn("Accept-Language", headers)
            await link_resolver.close_http_client()

    async def test_resolve_and_classify_records_http_status_on_302_redirect(self):
        await link_resolver.close_http_client()

        class DummyResponse:
            def __init__(self, status_code, headers=None, url=""):
                self.status_code = status_code
                self.headers = headers or {}
                self.url = url
                self.history = []
                self.text = ""

        class DummyClient:
            cookies = None

            async def head(self, url, follow_redirects=False):
                return DummyResponse(
                    302,
                    headers={"location": "https://www.amazon.eg/dp/B0D1D8FBJR?tag=sal7lyeg-21"},
                    url=url,
                )

            async def aclose(self):
                pass

        with patch.object(link_resolver, "_http_client", DummyClient()):
            res = await link_resolver.resolve_and_classify_url("https://sal7.ly/Nschj")

        self.assertEqual(res.destination_type, "product")
        self.assertEqual(res.asin, "B0D1D8FBJR")
        self.assertEqual(res.resolution_method, "http_head")
        self.assertEqual(res.http_status, 302)
        self.assertIsNone(res.error_reason)

    async def test_resolve_and_classify_403_diagnostics_and_single_browser_fallback(self):
        await link_resolver.close_http_client()
        browser_calls = 0

        class DummyResponse:
            def __init__(self, status_code, url=""):
                self.status_code = status_code
                self.headers = {}
                self.url = url
                self.history = []
                self.text = ""

        class DummyClient:
            cookies = None

            async def head(self, url, follow_redirects=False):
                return DummyResponse(403, url=url)

            async def get(self, url, follow_redirects=False):
                return DummyResponse(403, url=url)

            async def aclose(self):
                pass

        async def fake_browser_resolve(url, browser_mgr):
            nonlocal browser_calls
            browser_calls += 1
            return None

        dummy_browser = types.SimpleNamespace(_browser=object())
        with (
            patch.object(link_resolver, "_http_client", DummyClient()),
            patch.object(link_resolver, "_resolve_via_browser", side_effect=fake_browser_resolve),
        ):
            res = await link_resolver.resolve_and_classify_url(
                "https://sal7.ly/Nschj",
                browser=dummy_browser,
            )

        self.assertEqual(res.destination_type, "error")
        self.assertEqual(res.resolution_method, "failed")
        self.assertEqual(res.http_status, 403)
        self.assertIn("redirect_failed: HTTP 403", res.error_reason or "")
        self.assertEqual(browser_calls, 1)

    async def test_direct_amazon_url_skips_http_and_preserves_asin(self):
        res = await link_resolver.resolve_and_classify_url(
            "https://www.amazon.eg/dp/B0F6751X82?smid=A1ZVRGNO5AYLOV"
        )
        self.assertEqual(res.destination_type, "product")
        self.assertEqual(res.asin, "B0F6751X82")
        self.assertEqual(res.resolution_method, "direct")
        self.assertIsNone(res.http_status)

    async def test_cookies_preserved_within_redirect_chain_and_isolated_concurrently(self):
        await link_resolver.close_http_client()
        seen_cookies_on_hop2 = {}

        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/startA":
                return httpx.Response(
                    302,
                    headers={"Location": "/hopA2", "Set-Cookie": "session=alpha; Path=/"},
                )
            if path == "/startB":
                return httpx.Response(
                    302,
                    headers={"Location": "/hopB2", "Set-Cookie": "session=beta; Path=/"},
                )
            if path == "/hopA2":
                # Slow hop to ensure /startB + /hopB2 overlap concurrently
                await asyncio.sleep(0.05)
                cookie_hdr = request.headers.get("cookie", "")
                seen_cookies_on_hop2["A"] = cookie_hdr
                if "session=alpha" not in cookie_hdr:
                    return httpx.Response(403)
                return httpx.Response(
                    302,
                    headers={"Location": "https://www.amazon.eg/dp/B0AAAAAAAA"},
                )
            if path == "/hopB2":
                cookie_hdr = request.headers.get("cookie", "")
                seen_cookies_on_hop2["B"] = cookie_hdr
                if "session=beta" not in cookie_hdr:
                    return httpx.Response(403)
                return httpx.Response(
                    302,
                    headers={"Location": "https://www.amazon.eg/dp/B0BBBBBBBB"},
                )
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        client = httpx.AsyncClient(
            transport=transport,
            follow_redirects=True,
            cookies=link_resolver._ScopedCookies(),
        )
        try:
            with patch.object(link_resolver, "_http_client", client):
                res_a, res_b = await asyncio.gather(
                    link_resolver.resolve_and_classify_url("https://sal7.ly/startA"),
                    link_resolver.resolve_and_classify_url("https://amzn.to/startB"),
                )
        finally:
            await client.aclose()

        self.assertEqual(seen_cookies_on_hop2.get("A"), "session=alpha")
        self.assertEqual(seen_cookies_on_hop2.get("B"), "session=beta")
        self.assertEqual(res_a.destination_type, "product")
        self.assertEqual(res_a.asin, "B0AAAAAAAA")
        self.assertEqual(res_b.destination_type, "product")
        self.assertEqual(res_b.asin, "B0BBBBBBBB")

    async def test_multiple_direct_resolve_redirect_calls_in_same_task_are_isolated(self):
        await link_resolver.close_http_client()

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/one":
                return httpx.Response(302, headers={"Location": "https://www.amazon.eg/dp/B011111111"})
            if request.url.path == "/two":
                return httpx.Response(403)
            if request.url.path == "/three":
                return httpx.Response(302, headers={"Location": "https://www.amazon.eg/dp/B033333333"})
            return httpx.Response(404)

        client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            follow_redirects=True,
            cookies=link_resolver._ScopedCookies(),
        )
        try:
            with patch.object(link_resolver, "_http_client", client):
                r1 = await link_resolver.resolve_redirect("https://sal7.ly/one")
                with self.assertRaises(link_resolver.RedirectResolutionError):
                    await link_resolver.resolve_redirect("https://sal7.ly/two")
                r3 = await link_resolver.resolve_redirect("https://bit.ly/three")
        finally:
            await client.aclose()

        self.assertEqual(r1, "https://www.amazon.eg/dp/B011111111")
        self.assertEqual(r3, "https://www.amazon.eg/dp/B033333333")

    async def test_302_followed_by_timeout_does_not_report_stale_http_status(self):
        await link_resolver.close_http_client()

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "sal7.ly":
                return httpx.Response(302, headers={"Location": "https://bit.ly/next-hop"})
            raise httpx.ReadTimeout("simulated timeout on hop 2", request=request)

        client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            follow_redirects=True,
            cookies=link_resolver._ScopedCookies(),
        )
        try:
            with patch.object(link_resolver, "_http_client", client):
                res = await link_resolver.resolve_and_classify_url("https://sal7.ly/hop1")
        finally:
            await client.aclose()

        self.assertEqual(res.destination_type, "error")
        self.assertEqual(res.resolution_method, "failed")
        self.assertIsNone(res.http_status)
        self.assertIn("redirect_timeout", res.error_reason or "")

    async def test_concurrent_requests_keep_independent_status_and_method(self):
        await link_resolver.close_http_client()

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "sal7.ly":
                await asyncio.sleep(0.03)
                return httpx.Response(
                    302,
                    headers={"Location": "https://www.amazon.eg/dp/B0CCCCCCCC"},
                )
            if request.url.host == "3rrood.com":
                if request.method == "HEAD":
                    return httpx.Response(405)
                return httpx.Response(
                    301,
                    headers={"Location": "https://www.amazon.eg/dp/B0DDDDDDDD"},
                )
            if request.url.host == "bit.ly":
                return httpx.Response(403)
            return httpx.Response(404)

        client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            follow_redirects=True,
            cookies=link_resolver._ScopedCookies(),
        )
        try:
            with patch.object(link_resolver, "_http_client", client):
                res_sal7, res_3rrood, res_bitly = await asyncio.gather(
                    link_resolver.resolve_and_classify_url("https://sal7.ly/c1"),
                    link_resolver.resolve_and_classify_url("https://3rrood.com/c2"),
                    link_resolver.resolve_and_classify_url("https://bit.ly/c3"),
                )
        finally:
            await client.aclose()

        self.assertEqual(res_sal7.destination_type, "product")
        self.assertEqual(res_sal7.resolution_method, "http_head")
        self.assertEqual(res_sal7.http_status, 302)

        self.assertEqual(res_3rrood.destination_type, "product")
        self.assertEqual(res_3rrood.resolution_method, "http_get")
        self.assertEqual(res_3rrood.http_status, 301)

        self.assertEqual(res_bitly.destination_type, "error")
        self.assertEqual(res_bitly.resolution_method, "failed")
        self.assertEqual(res_bitly.http_status, 403)


if __name__ == "__main__":
    unittest.main()

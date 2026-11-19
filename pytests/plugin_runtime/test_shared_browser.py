from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio
import shutil

import pytest

from scripts import plugin_browser_login as login
from src.plugin_runtime.capabilities import browser
from src.plugin_runtime.runner.shared_browser import browser_session
from src.config.official_configs import PluginRuntimeRenderConfig
from src.services import html_render_service as render


def caller(owner):
    async def capability(name, timeout_ms, **args):
        assert name == "render.browser"
        return await browser.handle(owner, name, args)

    return SimpleNamespace(call_capability=capability)


@pytest.fixture
def service(monkeypatch):
    instance = render.HTMLRenderService()
    monkeypatch.setattr(render, "_html_render_service", instance)
    monkeypatch.setattr(browser, "_sessions", browser.BrowserSessions())
    monkeypatch.setattr(
        instance,
        "_get_render_config",
        lambda: SimpleNamespace(
            enabled=True,
            restart_after_render_count=0,
        ),
    )
    return instance


@pytest.mark.asyncio
async def test_queue_timeout_and_cancellation_do_not_create_extra_context(service):
    context = SimpleNamespace(route=AsyncMock(), close=AsyncMock())
    service.new_plugin_context = AsyncMock(return_value=context)
    async with browser_session(caller("first")):
        with pytest.raises(RuntimeError, match="TimeoutError"):
            async with browser_session(caller("second"), wait_ms=10):
                pytest.fail("timed-out task got a context")

        async def queued():
            async with browser_session(caller("third")):
                pytest.fail("cancelled task got a context")

        task = asyncio.create_task(queued())
        await asyncio.sleep(0)
        assert browser._sessions.waiting
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not browser._sessions.waiting
        service.new_plugin_context.assert_awaited_once()
    context.close.assert_awaited_once()
    assert not service.browser_slot.locked()


@pytest.mark.asyncio
async def test_lease_expires_releases_open_slot(service, monkeypatch):
    context = SimpleNamespace(route=AsyncMock(), close=AsyncMock())
    service.new_plugin_context = AsyncMock(return_value=context)
    monkeypatch.setattr(browser, "MAX_LEASE_SECONDS", 0.02)
    async with browser_session(caller("first")) as session:
        await browser._sessions.active.timer
        assert not service.browser_slot.locked()
        with pytest.raises(RuntimeError, match="PermissionError"):
            await session.new_page()
    context.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("google-chrome") is None, reason="local Chrome not installed")
async def test_real_chromium_context_isolation_and_render_serialization(service, monkeypatch, tmp_path):
    config = PluginRuntimeRenderConfig(executable_path=shutil.which("google-chrome"))
    monkeypatch.setattr(service, "_get_render_config", lambda: config)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    service._launch_browser = AsyncMock(wraps=service._launch_browser)
    try:
        async with browser_session(
            caller("bilibili"),
            cookies=[
                {"name": "sample", "value": "one", "url": "https://example.test"},
            ],
        ) as session:
            chromium = service._browser
            page = await session.new_page()
            foreign = await browser.handle(
                "modelscope",
                "render.browser",
                {
                    "action": "new_page",
                    "session_id": session._session_id,
                },
            )
            assert "PermissionError" in foreign["error"]
            await browser.handle(
                "modelscope",
                "render.browser",
                {
                    "action": "close",
                    "session_id": session._session_id,
                },
            )

            async def fixture_response(route):
                if "/feed?" in route.request.url:
                    await route.fulfill(json={"items": [42]})
                else:
                    await route.fulfill(
                        content_type="text/html",
                        body='<h1>Fixture</h1><script>fetch("/feed?uid=42")</script>',
                    )

            await browser._sessions.active.context.route("https://example.test/**", fixture_response)
            navigation, response = await page.goto_with_json_response(
                "https://example.test",
                host="example.test",
                paths=("/feed",),
                query={"uid": "42"},
                timeout=3000,
            )
            assert navigation.status == 200
            assert await response.json() == {"items": [42]}
            assert await page.evaluate("document.cookie") == "sample=one"
            assert await page.get_by_text("Fixture", exact=True).count() == 1
            assert (await page.locator("h1").first.screenshot(type="jpeg")).startswith(b"\xff\xd8\xff")
            render_task = asyncio.create_task(service.render_html_to_png(render.HtmlRenderRequest("<p>Card</p>")))
            await asyncio.sleep(0)
            assert not render_task.done()
            assert len(chromium.contexts) == 1

        assert (await render_task).mime_type == "image/png"
        async with browser_session(caller("modelscope")) as session:
            assert await browser._sessions.active.context.cookies() == []
            page = await session.new_page()
            await page.set_content("<article>Fresh</article><!--" + ("z" * (600 * 1024)) + "-->")
            assert await page.locator("article").inner_text() == "Fresh"
        assert chromium.contexts == []
        service._launch_browser.assert_awaited_once()
    finally:
        await service.reset_browser(restart_playwright=True)


def test_login_filters_cookie_domains_and_checks_identity(tmp_path: Path):
    entries = [
        {"domain": domain}
        for domain in (
            ".bilibili.com",
            "api.bilibili.com",
            "evilbilibili.com",
            "bilibili.com.evil.test",
        )
    ]
    assert login.select_cookies("bilibili", entries) == entries[:2]
    assert login.is_logged_in("bilibili", {"data": {"isLogin": True}})
    assert not login.is_logged_in("bilibili", {"data": {"isLogin": False}})
    assert not login.is_logged_in("modelscope", {"Code": 200, "Data": {}})
    assert login.is_logged_in("modelscope", {"Code": 200, "Data": {"user_id": "fixture"}})
    target = tmp_path / "cookies.json"
    target.write_bytes(b"old")
    login.write_local(target, b"[]")
    assert target.read_bytes() == b"[]"
    assert target.stat().st_mode & 0o077 == 0

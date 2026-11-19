"""Runner-side client for the manifest capability ``render.browser``."""

from contextlib import asynccontextmanager, suppress
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple
from uuid import uuid4

import base64
import json


@asynccontextmanager
async def browser_session(
    ctx: Any, *, cookies: Optional[List[Dict[str, Any]]] = None, wait_ms: int = 180_000, **options: Any
) -> AsyncIterator["BrowserSession"]:
    """Borrow one isolated context; queued work never launches an extra browser."""
    session = BrowserSession(ctx, uuid4().hex)
    try:
        await session.call("open", operation_ms=wait_ms, wait_ms=wait_ms, options=options, cookies=cookies or [])
        yield session
    finally:
        with suppress(Exception):
            await session.call("close")


class BrowserSession:
    def __init__(self, ctx: Any, session_id: str) -> None:
        self._ctx = ctx
        self._session_id = session_id
        self.request = BrowserRequest(self)

    async def call(self, action: str, *, operation_ms: int = 30_000, **args: Any) -> Any:
        result = await self._ctx.call_capability(
            "render.browser",
            timeout_ms=operation_ms + 5_000,
            action=action,
            session_id=self._session_id,
            operation_ms=operation_ms,
            **args,
        )
        if "error" in result:
            raise RuntimeError(result["error"])
        return result["value"]

    async def new_page(self) -> "BrowserPage":
        return BrowserPage(self, await self.call("new_page"))


class BrowserResponse:
    def __init__(self, result: Dict[str, Any]) -> None:
        self.status = result["status"]
        self.headers = result.get("headers", {})
        self._body = result["body"]

    async def body(self) -> bytes:
        return base64.b64decode(self._body)

    async def json(self) -> Any:
        return json.loads(await self.body())

    async def dispose(self) -> None:
        self._body = ""


class BrowserRequest:
    def __init__(self, session: BrowserSession) -> None:
        self._session = session

    async def get(self, url: str, *, timeout: int = 30_000, **options: Any) -> BrowserResponse:
        if options.get("max_redirects", 0) != 0:
            raise ValueError("共享浏览器请求不跟随重定向")
        return BrowserResponse(await self._session.call("api_get", operation_ms=timeout, url=url, options=options))


class BrowserPage:
    def __init__(self, session: BrowserSession, page_id: int) -> None:
        self._session = session
        self._id = page_id
        self.url = "about:blank"

    async def _call(self, action: str, timeout: int = 30_000, **args: Any) -> Any:
        return await self._session.call(action, operation_ms=timeout, page=self._id, **args)

    def _navigation(self, result: Optional[Dict[str, Any]]) -> Any:
        if result is None:
            return None
        self.url = result["url"]
        return SimpleNamespace(**result)

    async def goto(self, url: str, *, wait_until: str = "domcontentloaded", timeout: int = 30_000) -> Any:
        if wait_until != "domcontentloaded":
            raise ValueError("共享浏览器导航使用 domcontentloaded")
        return self._navigation(await self._call("goto", timeout, url=url))

    async def goto_with_json_response(
        self, url: str, *, host: str, paths: Tuple[str, ...], query: Dict[str, str], timeout: int
    ) -> Tuple[Any, BrowserResponse]:
        result = await self._call(
            "goto_with_json_response", timeout, url=url, match={"host": host, "paths": list(paths), "query": query}
        )
        return self._navigation(result["navigation"]), BrowserResponse(result)

    async def reload(self, *, wait_until: str = "domcontentloaded", timeout: int = 30_000) -> Any:
        return self._navigation(await self._call("reload", timeout, options={"wait_until": wait_until}))

    async def set_content(self, html: str, *, wait_until: str = "load", timeout: int = 30_000) -> None:
        chunk_length = 512 * 1024
        if len(html) <= chunk_length:
            await self._call("set_content", timeout, options={"html": html, "wait_until": wait_until})
            return
        for offset in range(0, len(html), chunk_length):
            await self._call("html_chunk", timeout, chunk=html[offset : offset + chunk_length])
        await self._call("set_content", timeout, options={"wait_until": wait_until})

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        return await self._call("evaluate", options={"expression": expression, "arg": arg})

    def locator(self, selector: str) -> "BrowserLocator":
        return BrowserLocator(self, [("selector", selector)])

    def get_by_text(self, text: str, *, exact: bool) -> "BrowserLocator":
        if not exact:
            raise ValueError("共享浏览器文本定位要求完全匹配")
        return BrowserLocator(self, [("text", text)])

    async def close(self) -> None:
        await self._call("close_page")


class BrowserLocator:
    def __init__(self, page: BrowserPage, steps: List[Tuple[str, str]]) -> None:
        self._page = page
        self._steps = steps

    @property
    def first(self) -> "BrowserLocator":
        return BrowserLocator(self._page, [*self._steps, ("first", "")])

    def locator(self, selector: str) -> "BrowserLocator":
        return BrowserLocator(self._page, [*self._steps, ("selector", selector)])

    async def _call(self, method: str, *, timeout: int = 30_000, **options: Any) -> Any:
        return await self._page._call("locator", timeout, method=method, options=options, locator=self._steps)

    async def wait_for(self, **options: Any) -> None:
        await self._call("wait_for", **options)

    async def scroll_into_view_if_needed(self, **options: Any) -> None:
        await self._call("scroll_into_view_if_needed", **options)

    async def bounding_box(self) -> Any:
        return await self._call("bounding_box")

    async def evaluate(self, expression: str) -> Any:
        return await self._call("evaluate", expression=expression)

    async def inner_text(self) -> str:
        return await self._call("inner_text")

    async def count(self) -> int:
        return await self._call("count")

    async def screenshot(self, **options: Any) -> bytes:
        return base64.b64decode(await self._call("screenshot", **options))

"""Bounded, plugin-owned sessions on the host's shared Chromium."""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import asyncio
import base64
import json


MAX_BYTES = 10 * 1024 * 1024
MAX_HTML = 44 * 1024 * 1024
MAX_WAIT_MS = 180_000
MAX_LEASE_SECONDS = 180
_PAGE_OPERATIONS = {
    "evaluate": ("expression", "arg"),
    "reload": ("wait_until",),
    "set_content": ("html", "wait_until"),
}
_LOCATOR_OPERATIONS = {
    "bounding_box": (),
    "count": (),
    "evaluate": ("expression", "arg"),
    "inner_text": (),
    "screenshot": ("type", "quality", "animations", "style"),
    "scroll_into_view_if_needed": (),
    "wait_for": ("state",),
}
_WITH_TIMEOUT = {
    "goto",
    "reload",
    "set_content",
    "bounding_box",
    "inner_text",
    "screenshot",
    "scroll_into_view_if_needed",
    "wait_for",
}
_CONTEXT_OPTIONS = {"user_agent", "locale", "timezone_id", "viewport"}
_ACTIONS = {
    *_PAGE_OPERATIONS,
    "open",
    "close",
    "new_page",
    "close_page",
    "api_get",
    "goto",
    "goto_with_json_response",
    "locator",
    "html_chunk",
}


def _url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("共享浏览器仅支持 HTTPS 页面")
    return value


async def _route(route: Any) -> None:
    scheme = urlsplit(route.request.url).scheme
    if scheme in {"https", "data", "blob", "about"}:
        await route.continue_()
    else:
        await route.abort()


async def _body(result: bytes) -> str:
    if len(result) > MAX_BYTES:
        raise ValueError("共享浏览器输出超过 10 MiB")
    if len(result) >= 1024 * 1024:
        return await asyncio.to_thread(_encode_body, result)
    return _encode_body(result)


def _encode_body(result: bytes) -> str:
    return base64.b64encode(result).decode("ascii")


def _response(response: Any, page: Any) -> Optional[Dict[str, Any]]:
    return {"status": response.status, "url": page.url} if response is not None else None


@dataclass
class Lease:
    owner: str
    session_id: str
    context: Any
    slot: asyncio.Lock
    expires: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pages: Dict[int, Any] = field(default_factory=dict)
    html: Dict[int, List[str]] = field(default_factory=dict)
    html_bytes: Dict[int, int] = field(default_factory=dict)
    next_page: int = 0
    timer: Optional[asyncio.Task] = None
    operation: Optional[asyncio.Task] = None


class BrowserSessions:
    def __init__(self) -> None:
        self.active: Optional[Lease] = None
        self.waiting: Dict[Tuple[str, str], asyncio.Task] = {}

    async def open(self, owner: str, session_id: str, args: Dict[str, Any]) -> None:
        from src.services.html_render_service import get_html_render_service

        key = (owner, session_id)
        if (
            len(self.waiting) >= 16
            or key in self.waiting
            or (self.active is not None and (self.active.owner, self.active.session_id) == key)
        ):
            raise RuntimeError("共享浏览器等候队列已满或会话重复")
        service = get_html_render_service()
        wait_ms = max(1, min(int(args["wait_ms"]), MAX_WAIT_MS))
        task = asyncio.current_task()
        assert task is not None
        context = None
        acquired = False
        self.waiting[key] = task
        try:
            settings, cookies = args["options"], args["cookies"]
            if len(cookies) > 256 or len(json.dumps(cookies, ensure_ascii=False).encode()) > 256 * 1024:
                raise ValueError("共享浏览器 Cookie 超限")
            options = {key: settings[key] for key in _CONTEXT_OPTIONS if key in settings}
            viewport = options.get("viewport", {"width": 1280, "height": 720})
            if any(type(viewport[key]) is not int or not 1 <= viewport[key] <= 1920 for key in ("width", "height")):
                raise ValueError("共享浏览器视口超限")
            async with asyncio.timeout(wait_ms / 1000):
                await service.browser_slot.acquire()
                acquired = True
                context = await service.new_plugin_context(
                    {**options, "service_workers": "block", "accept_downloads": False}
                )
                await context.route("**/*", _route)
                if cookies:
                    await context.add_cookies(cookies)
            lease = Lease(
                owner, session_id, context, service.browser_slot, asyncio.get_running_loop().time() + MAX_LEASE_SECONDS
            )
            lease.timer = asyncio.create_task(self._expire(lease))
            self.active = lease
        finally:
            self.waiting.pop(key, None)
            if self.active is None or self.active.context is not context:
                try:
                    if context is not None:
                        await context.close()
                    elif acquired:
                        await service.reset_browser(restart_playwright=True)
                finally:
                    if acquired:
                        service.browser_slot.release()

    async def _expire(self, lease: Lease) -> None:
        await asyncio.sleep(max(0, lease.expires - asyncio.get_running_loop().time()))
        await self._close(lease)

    async def _close(self, lease: Lease) -> None:
        from src.services.html_render_service import get_html_render_service

        if lease.operation is not None:
            lease.operation.cancel()
        async with lease.lock:
            if self.active is not lease:
                return
            if lease.timer is not None and lease.timer is not asyncio.current_task():
                lease.timer.cancel()
            try:
                try:
                    async with asyncio.timeout(5):
                        await lease.context.close()
                except Exception:
                    await get_html_render_service().reset_browser(restart_playwright=True)
            finally:
                self.active = None
                lease.pages.clear()
                lease.html.clear()
                lease.slot.release()

    async def close(self, owner: str, session_id: str) -> None:
        task = self.waiting.get((owner, session_id))
        if task is not None:
            task.cancel()
        lease = self.active
        if lease is not None and (lease.owner, lease.session_id) == (owner, session_id):
            await self._close(lease)

    async def release_owners(self, owners: Set[str]) -> None:
        for owner, session_id in list(self.waiting):
            if owner in owners:
                await self.close(owner, session_id)
        lease = self.active
        if lease is not None and lease.owner in owners:
            await self._close(lease)

    async def call(self, owner: str, session_id: str, action: str, args: Dict[str, Any]) -> Any:
        lease = self.active
        if lease is None or (lease.owner, lease.session_id) != (owner, session_id):
            raise PermissionError("共享浏览器会话不存在或已过期")
        async with lease.lock:
            if self.active is not lease:
                raise PermissionError("共享浏览器会话已关闭")
            timeout = max(
                0, min(int(args.get("operation_ms", 30_000)) / 1000, lease.expires - asyncio.get_running_loop().time())
            )
            lease.operation = asyncio.current_task()
            try:
                async with asyncio.timeout(timeout):
                    return await self._operate(lease, action, args)
            finally:
                lease.operation = None

    async def _operate(self, lease: Lease, action: str, args: Dict[str, Any]) -> Any:
        if action == "new_page":
            if len(lease.context.pages) >= 2:
                raise RuntimeError("共享浏览器会话最多允许两个页面")
            lease.next_page += 1
            lease.pages[lease.next_page] = await lease.context.new_page()
            return lease.next_page
        if action == "api_get":
            options = args["options"]
            response = await lease.context.request.get(
                _url(args["url"]),
                params=options.get("params"),
                headers=options.get("headers"),
                max_redirects=0,
                timeout=0,
            )
            try:
                headers = {
                    key: response.headers[key] for key in ("content-type", "content-length") if key in response.headers
                }
                length = headers.get("content-length", "")
                if length.isdecimal() and int(length) > MAX_BYTES:
                    raise ValueError("共享浏览器响应超过 10 MiB")
                return {"status": response.status, "headers": headers, "body": await _body(await response.body())}
            finally:
                await response.dispose()
        page_id = args["page"]
        page = lease.pages[page_id]
        if action == "close_page":
            await page.close()
            del lease.pages[page_id]
            lease.html.pop(page_id, None)
            lease.html_bytes.pop(page_id, None)
            return None
        if action == "html_chunk":
            chunk = args["chunk"]
            size = lease.html_bytes.get(page_id, 0) + len(chunk.encode("utf-8"))
            if size > MAX_HTML:
                raise ValueError("共享浏览器 HTML 超过 44 MiB")
            lease.html.setdefault(page_id, []).append(chunk)
            lease.html_bytes[page_id] = size
            return None
        if action == "goto":
            return _response(await page.goto(_url(args["url"]), wait_until="domcontentloaded", timeout=0), page)
        if action == "goto_with_json_response":
            return await self._goto_with_json_response(page, args)
        if action == "locator":
            return await self._operate_locator(page, args)
        if action not in _PAGE_OPERATIONS:
            raise ValueError("不支持的共享浏览器操作")
        options = {key: args["options"][key] for key in _PAGE_OPERATIONS[action] if key in args["options"]}
        if action in _WITH_TIMEOUT:
            options["timeout"] = 0
        if action == "set_content" and page_id in lease.html:
            options["html"] = await asyncio.to_thread("".join, lease.html.pop(page_id))
            lease.html_bytes.pop(page_id, None)
        if action == "set_content" and len(options["html"]) > MAX_HTML:
            raise ValueError("共享浏览器 HTML 超过限额")
        result = await getattr(page, action)(**options)
        if action == "reload":
            return _response(result, page)
        return result

    @staticmethod
    async def _goto_with_json_response(page: Any, args: Dict[str, Any]) -> Dict[str, Any]:
        url = _url(args["url"])
        match = args["match"]

        def matches(response: Any) -> bool:
            candidate = urlsplit(response.url)
            return (
                candidate.hostname == match["host"]
                and candidate.path in match["paths"]
                and all(parse_qs(candidate.query).get(key) == [value] for key, value in match["query"].items())
            )

        async with page.expect_response(matches, timeout=args["operation_ms"]) as pending:
            navigation = await page.goto(url, wait_until="domcontentloaded", timeout=args["operation_ms"])
            if navigation is None or navigation.status >= 400:
                raise RuntimeError("共享浏览器页面加载失败")
        response = await pending.value
        return {
            "navigation": _response(navigation, page),
            "status": response.status,
            "body": await _body(await response.body()) if response.status == 200 else "",
        }

    @staticmethod
    async def _operate_locator(page: Any, args: Dict[str, Any]) -> Any:
        operation = args["method"]
        if operation not in _LOCATOR_OPERATIONS:
            raise ValueError("不支持的共享浏览器定位操作")
        locator = None
        if not 1 <= len(args["locator"]) <= 8:
            raise ValueError("无效的共享浏览器定位器")
        for step in args["locator"]:
            kind, value = step
            if kind == "text" and locator is None:
                locator = page.get_by_text(value, exact=True)
            elif kind == "selector":
                locator = (page if locator is None else locator).locator(value)
            elif kind == "first" and locator is not None:
                locator = locator.first
            else:
                raise ValueError("无效的共享浏览器定位器")
        options = {key: args["options"][key] for key in _LOCATOR_OPERATIONS[operation] if key in args["options"]}
        if operation in _WITH_TIMEOUT:
            options["timeout"] = 0
        if operation == "screenshot":
            bounds = await locator.bounding_box(timeout=0)
            if bounds is None or bounds["height"] > 12_000 or bounds["height"] * bounds["width"] > 16_000_000:
                raise ValueError("共享浏览器截图尺寸超限")
        result = await getattr(locator, operation)(**options)
        return await _body(result) if operation == "screenshot" else result


_sessions = BrowserSessions()


async def handle(plugin_id: str, capability: str, args: Dict[str, Any]) -> Any:
    action = args.get("action")
    try:
        if not isinstance(action, str) or action not in _ACTIONS:
            raise ValueError("未知操作")
        session_id = UUID(args["session_id"]).hex
        if action == "open":
            await _sessions.open(plugin_id, session_id, args)
        elif action == "close":
            await _sessions.close(plugin_id, session_id)
        else:
            result = await _sessions.call(plugin_id, session_id, action, args)
            check_result = action == "evaluate" or (action == "locator" and args["method"] != "screenshot")
            if check_result and len(json.dumps(result, ensure_ascii=False).encode()) > 14 * 1024 * 1024:
                raise ValueError("共享浏览器结果超限")
            return {"value": result}
        return {"value": None}
    except Exception as error:
        label = action if isinstance(action, str) and action in _ACTIONS else "RPC"
        return {"error": f"共享浏览器操作失败 ({label}: {type(error).__name__})"}


async def release_owners(owners: Set[str]) -> None:
    """Release leases held by a stopped runner or unloaded plugin."""
    await _sessions.release_owners(owners)

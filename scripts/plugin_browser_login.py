"""Open an official login page on this computer and install a verified plugin cookie file."""

from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List
import argparse
import asyncio
import json
import os
import re
import shlex
import subprocess
import tempfile


SITES = {
    "bilibili": ("bilibili.com", "https://www.bilibili.com", "https://api.bilibili.com/x/web-interface/nav"),
    "modelscope": ("modelscope.cn", "https://modelscope.cn", "https://modelscope.cn/api/v1/users/info"),
}

_REMOTE_WRITE = """\
import os, pathlib, sys, tempfile
target = pathlib.Path(sys.argv[1])
with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
    temp = pathlib.Path(stream.name)
    try:
        stream.write(sys.stdin.buffer.read(256 * 1024 + 1))
        if not 0 < stream.tell() <= 256 * 1024:
            raise ValueError("Invalid cookie file size")
        stream.flush()
        os.fsync(stream.fileno())
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
"""


class LoginError(ValueError):
    """An error with a safe user-facing message."""


def select_cookies(site: str, cookies: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    domain = SITES[site][0]
    return [
        cookie
        for cookie in cookies
        if cookie["domain"].lstrip(".").lower() == domain or cookie["domain"].lstrip(".").lower().endswith("." + domain)
    ]


def is_logged_in(site: str, payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    if site == "bilibili":
        data = payload.get("data")
        return isinstance(data, dict) and data.get("isLogin") is True
    data = payload.get("Data")
    return payload.get("Code") == 200 and isinstance(data, dict) and bool(data.get("user_name") or data.get("user_id"))


async def capture(site: str, channel: str) -> bytes:
    from playwright.async_api import async_playwright

    _, login_url, verify_url = SITES[site]
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=False, channel=channel)
        try:
            context = await browser.new_context(locale="zh-CN")
            page = await context.new_page()
            await page.goto(login_url, wait_until="domcontentloaded")
            await asyncio.to_thread(input, "请在官方网页完成扫码/登录，然后回到此终端按回车：")
            cookies = select_cookies(site, await context.cookies())
            await context.close()
            async with browser_context(browser, cookies) as check:
                response = await check.request.get(verify_url, timeout=15_000, max_redirects=0)
                if not cookies or response.status != 200 or not is_logged_in(site, await response.json()):
                    raise LoginError("未通过登录态校验，未写入 Cookie 文件")
            payload = (json.dumps(cookies, ensure_ascii=False) + "\n").encode()
            if len(payload) > 256 * 1024:
                raise LoginError("Cookie 文件超出大小限制")
            return payload
        finally:
            await browser.close()


@asynccontextmanager
async def browser_context(browser: Any, cookies: List[Dict[str, Any]]):
    context = await browser.new_context()
    try:
        await context.add_cookies(cookies)
        yield context
    finally:
        await context.close()


def write_local(target: Path, payload: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)


def write_remote(host: str, target: str, payload: bytes) -> None:
    if not re.fullmatch(r"(?:[A-Za-z0-9_.-]+@)?[A-Za-z0-9][A-Za-z0-9_.-]*", host):
        raise LoginError("SSH 目标应为 SSH 别名或 user@host")
    path = PurePosixPath(target)
    if not path.is_absolute() or ".." in path.parts or path.suffix != ".json":
        raise LoginError("远程目标必须为已有插件数据目录下的绝对 JSON 路径")
    command = shlex.join(("python3", "-c", _REMOTE_WRITE, str(path)))
    subprocess.run(
        ["ssh", "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, command],
        input=payload,
        check=True,
        timeout=30,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site", choices=SITES)
    parser.add_argument("--output", required=True, help="插件配置指向的 Cookie JSON 文件；替换现有文件")
    parser.add_argument("--ssh", help="可选：通过 SSH 密钥将 Cookie 直接写入已信任的 NAS")
    parser.add_argument("--channel", default="chrome", choices=("chrome", "msedge", "chromium"))
    args = parser.parse_args()
    print(f"校验成功后将替换：{args.ssh + ':' if args.ssh else ''}{args.output}")
    if input("确认请键入 yes：").strip() != "yes":
        return
    try:
        payload = asyncio.run(capture(args.site, args.channel))
        if args.ssh:
            write_remote(args.ssh, args.output, payload)
        else:
            write_local(Path(args.output).expanduser(), payload)
    except LoginError as error:
        parser.exit(1, f"{error}\n")
    except Exception as error:
        parser.exit(1, f"网页登录或写入失败（{type(error).__name__}）；未显示凭据。\n")
    print("已验证并写入 Cookie。插件下次运行会自动读取，无需手填。")


if __name__ == "__main__":
    main()

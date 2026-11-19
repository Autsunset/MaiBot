# 插件共享浏览器

MaiBot 宿主复用其现有 Chromium。`render.html2png` 和插件浏览器会话走同一个单槽队列；
旧 `concurrency_limit` 配置仍可读，但共享浏览器固定串行。排队失败不会启动第二套 Chromium。
请使用支持 `render.browser` 的 MaiBot 版本，并将对应插件一起更新。

插件在 `_manifest.json` 的 `capabilities` 中声明 `render.browser`，在 Runner 中使用：

```python
from src.plugin_runtime.runner.shared_browser import browser_session

async with browser_session(self.ctx, cookies=cookies, locale="zh-CN") as session:
    page = await session.new_page()
    response = await page.goto("https://example.com")
    if response is not None and response.status == 200:
        title = await page.locator("h1").first.inner_text()
```

会话包含独立 Cookie 和页面；页面仅支持 HTTPS 导航，提供常用 DOM 操作、截图和
共享 Cookie 的 `session.request.get()`。不返回浏览器控制地址，不支持持久化浏览器
配置、传入本地文件或关闭宿主浏览器。每个会话最多 180 秒、两个主动创建的页面，
退出、过期或卸载插件时释放。业务代码应把发消息、下轮轮询等待等非浏览器操作放在会话之外，
不要嵌套申请会话或在持有会话时再调用 `render.html2png`。

## 更新登录态

`scripts/plugin_browser_login.py` 在**有桌面的电脑**上运行，默认使用本机 Chrome，不在 NAS 启动浏览器。
它打开干净的官方网页；在 B 站选择扫码，或在 ModelScope 使用站点提供的登录方式。登录后回到
终端按回车。工具用新会话重放仅限该站域名的 Cookie 确认登录，再原子替换目标文件（权限 `0600`）。
验证失败时不会覆盖原文件。密码、验证码只输入官方网页，Cookie 不输出到终端。

本地或挂载目录：指定插件实际读取的文件，例如：

```sh
uv run --no-sync python scripts/plugin_browser_login.py bilibili --output /path/to/bilibili-cookies.json
uv run --no-sync python scripts/plugin_browser_login.py modelscope --output /path/to/cookies.json
```

远程 NAS：若电脑已能用 SSH 密钥访问 NAS，且该账号对目标插件数据目录有写权限，增加
`--ssh user@nas`，把 `--output` 换成 NAS 上**已存在的插件数据目录**中的完整文件名。
SSH 需要预先信任 NAS 的主机密钥，不使用 `sudo`，不会把凭据传给第三方。也可先导出本地文件，
再通过飞牛文件管理器上传到对应目录。不要把 Cookie 文件放进 Git、聊天或公开共享目录。

B 站插件默认读取 `autsun.bilibili-notify/bilibili-cookies.json`，ModelScope 插件默认读取
`autsun.modelscope-checkin/cookies.json`（均相对于 MaiBot 插件数据根目录）。
文件更新后，插件在下一次浏览器任务时重新读取，不需要重启。

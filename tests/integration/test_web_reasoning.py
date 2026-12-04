"""内置聊天页的思考展示；需本机 Chrome 与 browser extra，使用模拟 SSE 离线验证。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import pytest

from doudou.api.app import WEB_INDEX
from doudou.tools.builtin.browser import find_chrome_executable
from tests.unit.test_image_input import PNG_BYTES

if TYPE_CHECKING:
    from playwright.async_api import Page

pytestmark = pytest.mark.integration

_STREAM_STUB = """
const realFetch = window.fetch;
window.fetch = (url, options) => {
  if (!new URL(url, location.href).pathname.endsWith('/chat/stream')) {
    return realFetch(url, options);
  }
  window.chatPayload = JSON.parse(options.body);
  return Promise.resolve(new Response(new ReadableStream({
    start(controller) {
      window.chatStream = controller;
      options.signal.addEventListener('abort', () => {
        controller.error(new DOMException('Stopped', 'AbortError'));
      });
    }
  }), {headers: {'Content-Type': 'text/event-stream'}}));
};
"""


@pytest.fixture
async def chat_page() -> AsyncIterator[Page]:
    playwright = pytest.importorskip("playwright.async_api")
    chrome = find_chrome_executable()
    if chrome is None:
        pytest.skip("需要本机 Chrome；不在测试中下载浏览器")
    html = WEB_INDEX.read_text(encoding="utf-8").replace("__DOUDOU_BASE_PATH__", "/api/v1")
    errors: list[str] = []
    async with playwright.async_playwright() as runtime:
        browser = await runtime.chromium.launch(executable_path=str(chrome), headless=True)
        page = await browser.new_page(viewport={"width": 1280, "height": 900})
        page.on("pageerror", lambda error: errors.append(str(error)))

        async def respond(route: Any) -> None:
            path = urlsplit(route.request.url).path
            if path == "/":
                await route.fulfill(body=html, content_type="text/html")
            elif path.endswith(".png"):
                await route.fulfill(body=PNG_BYTES, content_type="image/png")
            else:
                await route.fulfill(
                    json={"model": "test-model", "tools": [], "threads": [], "approvals": []}
                )

        await page.route("**/*", respond)
        await page.add_init_script(_STREAM_STUB)
        try:
            await page.goto("http://doudou.test/")
            yield page
            assert not errors
        finally:
            await browser.close()


async def push_event(page: Page, name: str, payload: dict[str, object]) -> None:
    event = f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
    await page.evaluate(
        "event => window.chatStream.enqueue(new TextEncoder().encode(event))", event
    )


async def start_question(page: Page) -> None:
    await page.get_by_placeholder("说点什么…").fill("测试问题")
    await page.get_by_role("button", name="发送", exact=True).click()
    await page.wait_for_function("window.chatStream !== undefined")
    await push_event(page, "start", {"thread_id": "web-test"})


async def finish_answer(page: Page) -> None:
    await push_event(page, "delta", {"text": "最终答案"})
    await push_event(page, "done", {"text": "最终答案", "thread_id": "web-test", "steps": 2})
    await page.evaluate("window.chatStream.close()")
    await page.get_by_role("button", name="发送", exact=True).wait_for()


async def test_web_streams_reasoning_separately_and_collapses_after_answer(
    chat_page: Page, tmp_path: Path
) -> None:
    page = chat_page
    await start_question(page)
    assert await page.evaluate("window.chatPayload.show_reasoning") is True
    reasoning = "先分析 <img src=x onerror=alert(1)>"
    await push_event(page, "reasoning_delta", {"text": reasoning, "step": 1})
    await page.get_by_text(reasoning, exact=True).wait_for()
    assert await page.locator(".reasoning-fold").evaluate("node => node.open") is True
    assert await page.locator(".reasoning-content img").count() == 0
    await push_event(page, "tool_call", {"name": "now", "args": {}, "call_id": "c1", "step": 1})
    await push_event(
        page, "tool_result", {"name": "now", "call_id": "c1", "ok": True, "result": "12:00"}
    )
    await push_event(page, "reasoning_delta", {"text": "检查结果", "step": 2})
    await page.get_by_text("检查结果", exact=False).wait_for()
    await page.screenshot(path=str(tmp_path / "thinking.png"), full_page=True)
    await finish_answer(page)

    assert await page.locator(".reasoning-content").text_content() == reasoning + "\n\n检查结果"
    assert await page.locator(".msg.assistant .bubble").text_content() == "最终答案"
    assert await page.locator(".tool-fold").count() == 1
    assert await page.locator(".reasoning-fold").evaluate("node => node.open") is False
    await page.locator(".reasoning-fold summary").click()
    assert await page.locator(".reasoning-content").is_visible()


async def test_web_reasoning_preference_survives_reload(chat_page: Page) -> None:
    page = chat_page
    await page.get_by_role("button", name="设置", exact=True).click()
    await page.get_by_label("显示思考过程").uncheck()
    await page.get_by_role("button", name="保存并重连", exact=True).click()
    await page.reload()
    assert not await page.get_by_label("显示思考过程").is_checked()
    await start_question(page)
    assert await page.evaluate("window.chatPayload.show_reasoning") is False
    await finish_answer(page)
    assert await page.locator(".reasoning-fold").count() == 0
    assert await page.locator(".msg.assistant .bubble").text_content() == "最终答案"


@pytest.mark.parametrize("stop", ["abort", "error"])
async def test_web_keeps_partial_reasoning_on_stop(chat_page: Page, stop: str) -> None:
    page = chat_page
    await start_question(page)
    await push_event(page, "reasoning_delta", {"text": "未完成的思考", "step": 1})
    await page.get_by_text("未完成的思考", exact=True).wait_for()
    if stop == "abort":
        await page.get_by_role("button", name="停止", exact=True).click()
        expected = "（已停止）"
    else:
        await push_event(page, "error", {"message": "测试错误"})
        await page.evaluate("window.chatStream.close()")
        expected = "测试错误"
    await page.get_by_role("button", name="发送", exact=True).wait_for()

    assert await page.locator(".reasoning-content").text_content() == "未完成的思考"
    assert await page.locator(".msg.assistant .bubble").text_content() == expected

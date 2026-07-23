"""
华泰香港基金数据抓取

数据来源:
  - GET  https://am.htsc.com.hk/?f={fund_id}&l={locale}  → 基金信息 + 累积回报表
  - POST https://am.htsc.com.hk/ajax?a=line              → 净值走势 JSON

站点有 Cloudflare 挑战，纯 httpx 会 403；Docker 内固定 headless + chromium-headless-shell。
抓取完成后默认逐个 POST 同步到内部接口 syncHtProductInfo（抓一个同步一个）。

用法:
  uv run python scripts/fetch_htsc.py                    # 连续抓取，失败项下轮优先
  uv run python scripts/fetch_htsc.py --fund 2
  uv run python scripts/fetch_htsc.py --fund 1 2 5
  uv run python scripts/fetch_htsc.py --no-sync          # 只抓取不上传
  uv run python scripts/fetch_htsc.py --fund-gap 20      # 基金间隔秒数，防 CF 硬拦
  uv run python scripts/fetch_htsc.py --fund 5 --start 2025-01-01 --end 2026-07-07
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup
from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright

BASE_URL = "https://am.htsc.com.hk"
DEFAULT_LOCALE = "hk"
# 默认抓取的基金: f=1 港元货币, f=2 美元货币, f=5 人民币货币
DEFAULT_FUND_IDS = [1, 2, 5]

OUTPUT_DIR = Path(__file__).resolve().parent.parent / "output"
FETCH_STATE_PATH = OUTPUT_DIR / "fetch_state.json"
# 持久化浏览器配置，复用 Cloudflare cookie，降低反复挑战
BROWSER_PROFILE_DIR = OUTPUT_DIR / ".browser_profile_htsc"

# 内部同步接口（GET 不支持，必须 POST JSON）
DEFAULT_SYNC_URL = (
    "https://opsz.tfisec.cn/publicfundadmin/cms/task/syncHtProductInfo"
    "?token=REPLACE_WITH_SYNC_TOKEN"
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-HK,zh;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# 连续抓取时基金之间的间隔（秒），过短容易触发 Attention Required
DEFAULT_FUND_GAP_SEC = 20.0
DEFAULT_PAGE_RETRIES = 3
DEFAULT_NAV_RETRIES = 3

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


def fund_page_url(fund_id: int, locale: str) -> str:
    return f"{BASE_URL}/?f={fund_id}&l={locale}"


def parse_line_nav(data: dict[str, Any]) -> dict[str, Any]:
    """解析 ajax?a=line 返回的净值走势。"""
    dates: list[str] = data.get("line") or []
    titles: list[str] = data.get("title") or []

    series: list[dict[str, Any]] = []
    for i, title in enumerate(titles):
        key = f"data{i + 1}"
        values = data.get(key)
        if not isinstance(values, list):
            continue
        points = []
        for j, d in enumerate(dates):
            if j >= len(values):
                break
            v = values[j]
            if v is None or v == "":
                continue
            points.append({"date": d, "nav": v})
        if points:
            series.append({"class_name": title, "points": points})

    latest = {s["class_name"]: s["points"][-1]["nav"] for s in series}

    return {
        "date_range": {"start": dates[0], "end": dates[-1]} if dates else None,
        "point_count": len(dates),
        "classes": titles,
        "latest_nav": latest,
        "series": series,
    }


def table_to_records(table) -> list[list[str]]:
    rows: list[list[str]] = []
    for tr in table.find_all("tr"):
        cells = [c.get_text(strip=True) for c in tr.find_all(["th", "td"])]
        if cells:
            rows.append(cells)
    return rows


def parse_fund_info(soup: BeautifulSoup) -> dict[str, str]:
    """解析基金简要信息表（第一个两列表格）。"""
    info: dict[str, str] = {}
    for table in soup.find_all("table"):
        rows = table_to_records(table)
        if len(rows) >= 2 and len(rows[0]) == 2:
            for row in rows:
                if len(row) == 2:
                    info[row[0]] = row[1]
            if info:
                return info
    return info


def parse_performance_table(soup: BeautifulSoup) -> list[dict[str, str]]:
    """解析「累積表現」回报表。"""
    for table in soup.find_all("table"):
        rows = table_to_records(table)
        if len(rows) < 2:
            continue
        header = rows[0]
        if not any(kw in " ".join(header) for kw in ("1個月", "3個月", "6個月", "年初至今")):
            continue

        records: list[dict[str, str]] = []
        for row in rows[1:]:
            if len(row) < 2:
                continue
            item: dict[str, str] = {}
            for i, h in enumerate(header):
                key = h or f"col_{i}"
                if i < len(row):
                    item[key] = row[i]
            records.append(item)
        logger.info("解析累积回报表 %d 行", len(records))
        return records

    return []


def extract_chart_dates(html: str) -> tuple[str | None, str | None]:
    """从页面 input 提取默认净值查询日期。"""
    start = end = None
    m = re.search(r'id="FundPerformChartStar"[^>]*value="([^"]+)"', html)
    if m:
        start = m.group(1)
    m = re.search(r'id="FundPerformChartEnd"[^>]*value="([^"]+)"', html)
    if m:
        end = m.group(1)
    return start, end


def extract_page_title(html: str) -> str | None:
    m = re.search(r"<title>([^<]+)</title>", html)
    return m.group(1).strip() if m else None


def has_fund_page_content(html: str) -> bool:
    """页面是否已加载真实基金内容（非 CF 挑战页）。"""
    return any(
        kw in html
        for kw in ("累積表現", "資產淨值", "基金管理人", "FundPerformChartStar")
    )


def is_cf_challenge_title(title: str | None) -> bool:
    t = (title or "").strip()
    lower = t.lower()
    return (
        "just a moment" in lower
        or "請稍候" in t
        or "请稍候" in t
        or "attention required" in lower
        or "checking your browser" in lower
    )


def is_blocked_html(html: str) -> bool:
    if has_fund_page_content(html):
        return False
    lower = html.lower()
    title = extract_page_title(html)
    title_lower = (title or "").lower()
    return (
        "you have been blocked" in lower
        or "attention required" in lower
        or "just a moment" in title_lower
        or "cf-mitigated" in lower
    )


def is_hard_cf_block(html: str, title: str | None = None) -> bool:
    """硬拦截（Attention Required）不会靠干等自动恢复。"""
    t = (title or extract_page_title(html) or "").lower()
    lower = html.lower()
    return "attention required" in t or "you have been blocked" in lower


def dismiss_disclaimer(page: Page) -> None:
    """关闭免责声明弹窗。"""
    selectors = [
        "button:has-text('接受')",
        "button:has-text('同意')",
        "a:has-text('接受')",
        "a:has-text('同意')",
        ".modal button",
        "[class*='disclaimer'] button",
    ]
    for sel in selectors:
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=2500):
                logger.info("关闭免责声明: %s", sel)
                btn.click(timeout=5000)
                page.wait_for_timeout(800)
                return
        except Exception as e:
            logger.debug("免责声明选择器 %s 不可用: %s", sel, e)
    logger.info("未发现免责声明弹窗，继续")


class HtscFundFetcher:
    """用 Playwright 内置 Chromium 过 Cloudflare，再抓页面 HTML + ajax 净值。"""

    def __init__(
        self,
        headless: bool = True,
        fund_gap_sec: float = DEFAULT_FUND_GAP_SEC,
        page_retries: int = DEFAULT_PAGE_RETRIES,
        nav_retries: int = DEFAULT_NAV_RETRIES,
        profile_dir: Path | None = None,
    ) -> None:
        self.headless = headless
        self.fund_gap_sec = fund_gap_sec
        self.page_retries = page_retries
        self.nav_retries = nav_retries
        self.profile_dir = profile_dir or BROWSER_PROFILE_DIR
        self._pw = None
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self._fetched_count = 0
        self._captured_nav_line: dict[str, Any] | None = None
        self._last_page_url: str = f"{BASE_URL}/"

    def open(self) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        if not self.headless and not os.environ.get("DISPLAY"):
            logger.warning("无 DISPLAY 环境，强制 headless 模式（容器内不支持有界面）")
            self.headless = True
        logger.info(
            "启动 Playwright 内置 Chromium headless=%s profile=%s",
            self.headless,
            self.profile_dir,
        )
        self._pw = sync_playwright().start()

        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
        ]
        common_kwargs: dict[str, Any] = {
            "user_data_dir": str(self.profile_dir),
            "headless": self.headless,
            "locale": "zh-HK",
            "viewport": {"width": 1440, "height": 900},
            "user_agent": HEADERS["User-Agent"],
            "extra_http_headers": {"Accept-Language": HEADERS["Accept-Language"]},
            "args": launch_args,
            "ignore_default_args": ["--enable-automation"],
        }

        # 使用 Playwright 自带 Chromium（Docker 内固定 headless=True）
        self.context = self._pw.chromium.launch_persistent_context(**common_kwargs)

        # persistent context 不单独持有 browser 对象
        self.browser = None
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self.page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        logger.info("浏览器已就绪 pages=%d", len(self.context.pages))

    def close(self) -> None:
        try:
            if self.context:
                self.context.close()
            if self.browser:
                self.browser.close()
        finally:
            if self._pw:
                self._pw.stop()
            self.page = None
            self.context = None
            self.browser = None
            self._pw = None
            logger.info("浏览器已关闭")

    def restart(self) -> None:
        """硬拦后重启浏览器，保留 profile cookie。"""
        logger.warning("重启浏览器以尝试恢复 Cloudflare 会话...")
        was_headless = self.headless
        self.close()
        time.sleep(2.0)
        self.headless = was_headless
        self.open()

    def _on_nav_line_response(self, fund_id: int, resp: Any) -> None:
        req = resp.request
        if req.method != "POST" or "/ajax" not in resp.url or "a=line" not in resp.url:
            return
        post_data = req.post_data or ""
        if f"kid={fund_id}" not in post_data:
            return
        if resp.status >= 400:
            logger.info(
                "忽略净值响应 status=%s kid=%d post=%s",
                resp.status,
                fund_id,
                post_data[:80],
            )
            return
        try:
            data = json.loads(resp.text())
        except json.JSONDecodeError as e:
            logger.warning("解析自动净值响应 JSON 失败 kid=%d: %s", fund_id, e)
            return
        if not isinstance(data, dict) or not data.get("line"):
            logger.warning("自动净值响应无 line 数据 kid=%d", fund_id)
            return
        self._captured_nav_line = data
        logger.info(
            "捕获页面自动净值 kid=%d points=%d classes=%d post=%s",
            fund_id,
            len(data.get("line") or []),
            len(data.get("title") or []),
            post_data[:120],
        )

    def _wait_page_ready(self, page: Page, url: str) -> str:
        """等待 CF 挑战结束并返回 HTML。硬拦快速失败，软挑战多等一会。"""
        html = ""
        for i in range(20):
            title = page.title()
            html = page.content()
            hard = is_hard_cf_block(html, title)
            ready = has_fund_page_content(html) and not is_cf_challenge_title(title)
            soft = is_blocked_html(html) or is_cf_challenge_title(title)
            logger.info(
                "等待页面就绪 [%d] title=%s len=%d hard=%s soft=%s ready=%s",
                i,
                title,
                len(html),
                hard,
                soft,
                ready,
            )
            if hard:
                # Attention Required 不会自动消失，别空转 60 秒
                raise RuntimeError(
                    f"Cloudflare 硬拦截(Attention Required): {url}"
                )
            if ready:
                return html
            # CF 软挑战页（請稍候/Just a moment）有时 JS 跑不完，但 ajax 仍可成功（见历史日志）
            if not hard and len(html) > 5000 and i >= 2:
                logger.warning(
                    "CF 软挑战未完全通过(title=%s len=%d)，继续尝试抓取",
                    title,
                    len(html),
                )
                return html
            page.wait_for_timeout(2000)

        if is_hard_cf_block(html) or (
            is_blocked_html(html) and not is_cf_challenge_title(page.title())
        ):
            raise RuntimeError(
                f"Cloudflare 拦截未通过: {url}；请加大 --fund-gap 或稍后重试"
            )
        return html

    def _goto_with_retry(
        self, fund_id: int, locale: str, *, skip_gap: bool = False
    ) -> str:
        if not self.page or not self.context:
            raise RuntimeError("fetcher 未 open()")

        url = fund_page_url(fund_id, locale)
        last_err: Exception | None = None

        for attempt in range(1, self.page_retries + 1):
            try:
                # 连续抓取限速，降低触发 Attention Required 概率
                if not skip_gap and (self._fetched_count > 0 or attempt > 1):
                    gap = self.fund_gap_sec * (1.5 if attempt > 1 else 1.0)
                    gap += random.uniform(0.5, 2.0)
                    logger.info(
                        "抓取间隔等待 %.1fs (attempt=%d/%d fetched=%d)",
                        gap,
                        attempt,
                        self.page_retries,
                        self._fetched_count,
                    )
                    time.sleep(gap)

                logger.info("浏览器打开 %s (attempt=%d/%d)", url, attempt, self.page_retries)
                self._captured_nav_line = None

                def _capture(resp: Any) -> None:
                    self._on_nav_line_response(fund_id, resp)

                self.page.on("response", _capture)
                try:
                    referer = self._last_page_url
                    logger.info("导航 referer=%s", referer)
                    resp = self.page.goto(
                        url,
                        wait_until="domcontentloaded",
                        timeout=90_000,
                        referer=referer,
                    )
                    logger.info(
                        "导航完成 status=%s final_url=%s",
                        resp.status if resp else None,
                        self.page.url,
                    )
                    html = self._wait_page_ready(self.page, url)
                    dismiss_disclaimer(self.page)
                    # 等 chart 自动 ajax（listener 仍在）
                    self.page.wait_for_timeout(3000)
                    html = self.page.content()
                finally:
                    self.page.remove_listener("response", _capture)
                logger.info("页面长度=%d, title=%s", len(html), extract_page_title(html))
                if is_hard_cf_block(html) or is_blocked_html(html):
                    raise RuntimeError("页面仍被 Cloudflare 拦截")
                if not has_fund_page_content(html):
                    logger.warning(
                        "页面无基金 DOM(title=%s)，仍尝试 ajax 净值",
                        extract_page_title(html),
                    )
                self._last_page_url = self.page.url
                return html
            except Exception as e:
                last_err = e
                logger.error("打开页面失败 attempt=%d: %s", attempt, e)
                if attempt < self.page_retries:
                    if "硬拦截" in str(e):
                        try:
                            self.restart()
                        except Exception as re_err:
                            logger.error("重启浏览器失败: %s", re_err)
                    backoff = 15.0 * attempt + random.uniform(3.0, 8.0)
                    logger.info("退避等待 %.1fs 后重试", backoff)
                    time.sleep(backoff)

        raise RuntimeError(
            f"多次重试仍无法打开 {url}: {last_err}；请加大 --fund-gap（当前 {self.fund_gap_sec}s）或稍后重试"
        )

    def fetch_page(self, fund_id: int, locale: str, *, skip_gap: bool = False) -> str:
        return self._goto_with_retry(fund_id, locale, skip_gap=skip_gap)

    def _set_nav_date_inputs(self, start: str, end: str) -> None:
        if not self.page:
            raise RuntimeError("fetcher 未 open()")
        for input_id, value in (
            ("FundPerformChartStar", start),
            ("FundPerformChartEnd", end),
        ):
            locator = self.page.locator(f"#{input_id}")
            if locator.count() == 0:
                logger.info("未找到日期输入 #%s，跳过", input_id)
                continue
            locator.fill(value, timeout=5000)
            logger.info("设置日期输入 #%s=%s", input_id, value)

    def _find_nav_query_button(self) -> tuple[Any | None, str | None]:
        if not self.page:
            raise RuntimeError("fetcher 未 open()")
        selectors = [
            "button:has-text('查詢')",
            "button:has-text('查询')",
            "input[value='查詢']",
            "input[value='查询']",
            "#FundPerformChartSearch",
            "a:has-text('查詢')",
        ]
        for sel in selectors:
            try:
                btn = self.page.locator(sel).first
                if btn.is_visible(timeout=2000):
                    return btn, sel
            except Exception as e:
                logger.debug("净值查询按钮 %s 不可用: %s", sel, e)
        return None, None

    def _trigger_nav_query_button(self) -> bool:
        btn, sel = self._find_nav_query_button()
        if btn is None:
            logger.info("未找到净值查询按钮")
            return False
        logger.info("点击净值查询按钮: %s", sel)
        btn.click(timeout=5000)
        return True

    def _fetch_nav_via_page_ui(
        self,
        fund_id: int,
        locale: str,
        start: str,
        end: str,
    ) -> dict[str, Any] | None:
        """通过页面原生日期+查询按钮触发 ajax?a=line，走站点自己的请求链路。"""
        if not self.page:
            raise RuntimeError("fetcher 未 open()")

        page_url = fund_page_url(fund_id, locale)
        expected_body = f"start={start}&end={end}&kid={fund_id}&ext=_{locale}"
        logger.info("页面 UI 触发净值查询 body=%s", expected_body)

        self._set_nav_date_inputs(start, end)
        self.page.wait_for_timeout(500)

        btn, sel = self._find_nav_query_button()
        if btn is None:
            logger.info("无查询按钮，跳过 UI 触发")
            return None

        try:
            with self.page.expect_response(
                lambda r: (
                    "/ajax" in r.url
                    and "a=line" in r.url
                    and r.request.method == "POST"
                    and r.request.post_data is not None
                    and f"kid={fund_id}" in r.request.post_data
                ),
                timeout=30_000,
            ) as resp_info:
                logger.info("点击净值查询按钮: %s", sel)
                btn.click(timeout=5000)
            resp = resp_info.value
        except Exception as e:
            logger.warning("等待页面 UI 净值响应超时/失败: %s", e)
            return None

        status = resp.status
        text = resp.text()
        logger.info(
            "页面 UI 净值 API status=%s body_len=%d referer=%s post=%s",
            status,
            len(text),
            page_url,
            (resp.request.post_data or "")[:120],
        )
        if status >= 400:
            logger.error("页面 UI 净值 API 失败 body(前500)=%s", text[:500])
            return None

        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            logger.error("页面 UI 净值 API 非 JSON body(前500)=%s", text[:500])
            return None

        if not isinstance(data, dict):
            logger.error("页面 UI 净值 API 返回非对象: %s", type(data))
            return None

        logger.info(
            "页面 UI 净值 API 返回 %d 个交易日, %d 个份额类别",
            len(data.get("line") or []),
            len(data.get("title") or []),
        )
        return data

    def _fetch_nav_via_js_fetch(
        self,
        fund_id: int,
        locale: str,
        start: str,
        end: str,
    ) -> dict[str, Any]:
        if not self.page:
            raise RuntimeError("fetcher 未 open()")

        page_url = fund_page_url(fund_id, locale)
        body = f"start={start}&end={end}&kid={fund_id}&ext=_{locale}"
        ajax_url = f"{BASE_URL}/ajax?a=line"
        logger.info("页面内 fetch POST %s body=%s referer=%s", ajax_url, body, page_url)

        result = self.page.evaluate(
            """async ({ajaxUrl, body, referer, origin}) => {
                const resp = await fetch(ajaxUrl, {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                        'X-Requested-With': 'XMLHttpRequest',
                        'Accept': 'application/json, text/javascript, */*; q=0.01',
                        'Referer': referer,
                        'Origin': origin,
                    },
                    body,
                    credentials: 'include',
                });
                const text = await resp.text();
                return { status: resp.status, text };
            }""",
            {
                "ajaxUrl": ajax_url,
                "body": body,
                "referer": page_url,
                "origin": BASE_URL,
            },
        )
        status = result.get("status")
        text = result.get("text") or ""
        logger.info(
            "JS fetch 净值 API status=%s body_len=%d referer=%s",
            status,
            len(text),
            page_url,
        )
        if status >= 400:
            logger.error("JS fetch 净值 API 失败 body(前500)=%s", text[:500])
            raise RuntimeError(f"净值 API HTTP {status}")

        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            logger.error("JS fetch 净值 API 非 JSON body(前500)=%s", text[:500])
            raise

        if not isinstance(data, dict):
            raise RuntimeError(f"净值 API 返回非对象: {type(data)}")

        logger.info(
            "JS fetch 净值 API 返回 %d 个交易日, %d 个份额类别",
            len(data.get("line") or []),
            len(data.get("title") or []),
        )
        return data

    def fetch_nav_line(
        self,
        fund_id: int,
        locale: str,
        start: str,
        end: str,
    ) -> dict[str, Any]:
        if not self.page:
            raise RuntimeError("fetcher 未 open()")

        if self._captured_nav_line:
            data = self._captured_nav_line
            self._captured_nav_line = None
            logger.info(
                "使用页面加载期间捕获的净值数据 points=%d",
                len(data.get("line") or []),
            )
            return data

        last_err: Exception | None = None
        for attempt in range(1, self.nav_retries + 1):
            if attempt > 1:
                wait_sec = 5.0 * attempt + random.uniform(1.0, 2.0)
                logger.info(
                    "净值 API 第 %d/%d 次重试，等待 %.1fs",
                    attempt,
                    self.nav_retries,
                    wait_sec,
                )
                time.sleep(wait_sec)
                if attempt == self.nav_retries:
                    logger.info("净值 API 最后一次重试，刷新基金页 f=%d", fund_id)
                    self.fetch_page(fund_id, locale, skip_gap=True)
                    if self._captured_nav_line:
                        data = self._captured_nav_line
                        self._captured_nav_line = None
                        logger.info(
                            "刷新后捕获净值 points=%d",
                            len(data.get("line") or []),
                        )
                        return data

            data = self._fetch_nav_via_page_ui(fund_id, locale, start, end)
            if data is not None:
                return data

            try:
                return self._fetch_nav_via_js_fetch(fund_id, locale, start, end)
            except Exception as e:
                last_err = e
                logger.error("净值 API attempt=%d 失败: %s", attempt, e)

        raise RuntimeError(f"净值 API 多次重试仍失败: {last_err}")

    def fetch_fund(
        self,
        fund_id: int,
        locale: str = DEFAULT_LOCALE,
        start: str | None = None,
        end: str | None = None,
    ) -> dict[str, Any]:
        html = self.fetch_page(fund_id, locale)

        default_start, default_end = extract_chart_dates(html)
        start = start or default_start or "2025-01-01"
        end = end or default_end or date.today().isoformat()
        logger.info("净值查询区间: %s ~ %s", start, end)

        soup = BeautifulSoup(html, "lxml")
        fund_info = parse_fund_info(soup)
        performance = parse_performance_table(soup)
        logger.info(
            "解析结果 fund_info_keys=%d returns=%d",
            len(fund_info),
            len(performance),
        )

        nav_raw = self.fetch_nav_line(fund_id, locale, start, end)
        nav_parsed = parse_line_nav(nav_raw)
        self._fetched_count += 1

        return {
            "fund_id": fund_id,
            "locale": locale,
            "page_url": fund_page_url(fund_id, locale),
            "title": extract_page_title(html),
            "fund_info": fund_info,
            "returns": performance,
            "nav": nav_parsed,
            "nav_query": {"start": start, "end": end},
        }


def print_summary(data: dict[str, Any]) -> None:
    print("\n" + "=" * 60)
    print(f"基金: {data.get('title')}")
    print(f"ID={data['fund_id']} locale={data['locale']}")
    print("=" * 60)

    info = data.get("fund_info") or {}
    if info.get("基金管理人"):
        print(f"管理人: {info['基金管理人']}")

    latest = (data.get("nav") or {}).get("latest_nav") or {}
    if latest:
        print("\n[最新净值]")
        for cls, nav in latest.items():
            print(f"  {cls}: {nav}")

    returns = data.get("returns") or []
    if returns:
        print(f"\n[累积回报] {len(returns)} 行")
        for row in returns[:5]:
            name = row.get("col_0") or row.get("") or "?"
            print(
                f"  {name}: 1M={row.get('1個月','-')} "
                f"3M={row.get('3個月','-')} YTD={row.get('年初至今','-')}"
            )

    dr = (data.get("nav") or {}).get("date_range") or {}
    if dr:
        print(f"\n净值历史: {dr.get('start')} ~ {dr.get('end')}")
    print("=" * 60 + "\n")


def save_fund_data(data: dict[str, Any], output: Path | None, fund_id: int) -> Path:
    out_path = output if output else OUTPUT_DIR / f"fund_{fund_id}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("已保存: %s", out_path)
    return out_path


def load_fetch_state() -> dict[str, Any]:
    if not FETCH_STATE_PATH.exists():
        return {}
    try:
        data = json.loads(FETCH_STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("读取 fetch_state 失败，忽略: %s", e)
        return {}


def save_fetch_state(
    failed_ids: list[int],
    success_ids: list[int],
    sync_failed_ids: list[int] | None = None,
) -> None:
    FETCH_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    sync_failed = sync_failed_ids or []
    state = {
        "failed_ids": failed_ids,
        "sync_failed_ids": sync_failed,
        "success_ids": success_ids,
        "last_run_at": datetime.now().isoformat(timespec="seconds"),
    }
    FETCH_STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    logger.info(
        "已更新 fetch_state 抓取失败=%s 同步失败=%s 抓取成功=%s",
        failed_ids or "无",
        sync_failed or "无",
        success_ids or "无",
    )


def build_fund_order(explicit_fund_ids: list[int] | None) -> list[int]:
    """默认抓取顺序：上次抓取/同步失败的基金优先，再抓其余默认基金。"""
    if explicit_fund_ids:
        return explicit_fund_ids

    state = load_fetch_state()
    prev_fetch_failed = [
        fid for fid in state.get("failed_ids", []) if fid in DEFAULT_FUND_IDS
    ]
    prev_sync_failed = [
        fid
        for fid in state.get("sync_failed_ids", [])
        if fid in DEFAULT_FUND_IDS and fid not in prev_fetch_failed
    ]
    priority = prev_fetch_failed + prev_sync_failed
    order: list[int] = []
    seen: set[int] = set()
    for fid in priority + DEFAULT_FUND_IDS:
        if fid not in seen:
            order.append(fid)
            seen.add(fid)
    if priority:
        logger.info(
            "上轮待重试 抓取失败=%s 同步失败=%s，本轮优先顺序: %s",
            prev_fetch_failed or "无",
            prev_sync_failed or "无",
            order,
        )
    return order


def load_fund_cache() -> dict[int, dict[str, Any]]:
    """从 funds.json / fund_{id}.json 加载已有成功数据。"""
    cache: dict[int, dict[str, Any]] = {}

    combined_path = OUTPUT_DIR / "funds.json"
    if combined_path.exists():
        try:
            items = json.loads(combined_path.read_text(encoding="utf-8"))
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and isinstance(item.get("fund_id"), int):
                        cache[item["fund_id"]] = item
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("读取 funds.json 失败: %s", e)

    for fund_id in DEFAULT_FUND_IDS:
        if fund_id in cache:
            continue
        path = OUTPUT_DIR / f"fund_{fund_id}.json"
        if not path.exists():
            continue
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(item, dict) and item.get("fund_id") == fund_id:
                cache[fund_id] = item
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("读取 %s 失败: %s", path, e)

    return cache


def merge_fund_outputs(new_data: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """合并本轮新数据与历史缓存，保证 funds.json 尽量包含全部默认基金。"""
    cache = load_fund_cache()
    for item in new_data:
        fund_id = item.get("fund_id")
        if isinstance(fund_id, int):
            cache[fund_id] = item

    merged = [cache[fid] for fid in DEFAULT_FUND_IDS if fid in cache]
    stale = [fid for fid in DEFAULT_FUND_IDS if fid not in cache]
    if stale:
        logger.warning("funds.json 仍缺少历史未抓到的基金: %s", stale)
    return merged


def _post_sync_json(client: httpx.Client, sync_url: str, payload: dict[str, Any]) -> dict[str, Any]:
    """向 syncHtProductInfo POST 单个 JSONObject（后端不能把 JSONArray cast 成 JSONObject）。"""
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    fund_id = payload.get("fund_id")
    logger.info(
        "同步接口 POST %s fund_id=%s body_bytes=%d",
        sync_url.split("?")[0],
        fund_id,
        len(body_bytes),
    )
    resp = client.post(
        sync_url,
        content=body_bytes,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json, text/plain, */*",
            "User-Agent": HEADERS["User-Agent"],
        },
    )
    logger.info(
        "同步响应 fund_id=%s status=%s content_type=%s body_len=%d",
        fund_id,
        resp.status_code,
        resp.headers.get("content-type"),
        len(resp.content),
    )
    text = (resp.text or "").strip()
    logger.info("同步响应原文 fund_id=%s (前2000字): %s", fund_id, text[:2000])

    if resp.status_code >= 400:
        logger.error(
            "同步失败 HTTP %s fund_id=%s body=%s",
            resp.status_code,
            fund_id,
            text[:2000],
        )
        resp.raise_for_status()

    # 该接口成功时可能返回空 body（HTTP 200）
    if not text:
        result = {"success": True, "code": 200, "message": "empty body", "fund_id": fund_id}
        logger.info("同步成功 fund_id=%s (空响应视为成功)", fund_id)
        return result

    try:
        result = resp.json()
    except json.JSONDecodeError:
        logger.error("同步接口返回非 JSON, fund_id=%s status=%s body=%s", fund_id, resp.status_code, text[:500])
        raise

    code = result.get("code") if isinstance(result, dict) else None
    success = result.get("success") if isinstance(result, dict) else None
    if success is False or (code is not None and code not in (0, 200, "0", "200")):
        logger.error("同步业务失败 fund_id=%s: %s", fund_id, result)
        raise RuntimeError(f"syncHtProductInfo 业务失败 fund_id={fund_id}: {result}")

    logger.info("同步成功 fund_id=%s: %s", fund_id, result)
    return result if isinstance(result, dict) else {"raw": result}


def sync_product_info(
    funds: list[dict[str, Any]],
    sync_url: str,
) -> list[dict[str, Any]]:
    """连续抓取结果逐个 POST 到 syncHtProductInfo（接口不支持 GET，且 body 必须是 JSONObject）。"""
    results: list[dict[str, Any]] = []
    with httpx.Client(timeout=60.0, follow_redirects=True) as client:
        for idx, fund in enumerate(funds, start=1):
            logger.info(
                "===== [%d/%d] 同步基金 f=%s =====",
                idx,
                len(funds),
                fund.get("fund_id"),
            )
            results.append(_post_sync_json(client, sync_url, fund))
    logger.info("全部同步完成: %d/%d", len(results), len(funds))
    return results


def run_fetch_job(
    fund_ids: list[int] | None = None,
    locale: str = DEFAULT_LOCALE,
    start: str | None = None,
    end: str | None = None,
    output: Path | None = None,
    sync_url: str = DEFAULT_SYNC_URL,
    no_sync: bool = False,
    headless: bool = True,
    fund_gap_sec: float = DEFAULT_FUND_GAP_SEC,
    page_retries: int = DEFAULT_PAGE_RETRIES,
    nav_retries: int = DEFAULT_NAV_RETRIES,
) -> int:
    """执行一次抓取（可选同步），返回进程 exit code。"""
    fund_ids = build_fund_order(fund_ids)
    if output and len(fund_ids) > 1:
        logger.error("--output 仅支持单基金抓取，请去掉 --output 或只指定一个 --fund")
        return 4

    logger.info(
        "计划连续抓取基金: %s, sync=%s, headless=%s, fund_gap=%.1fs, page_retries=%d, nav_retries=%d",
        fund_ids,
        not no_sync,
        headless,
        fund_gap_sec,
        page_retries,
        nav_retries,
    )

    fetcher = HtscFundFetcher(
        headless=headless,
        fund_gap_sec=fund_gap_sec,
        page_retries=page_retries,
        nav_retries=nav_retries,
    )
    all_data: list[dict[str, Any]] = []
    failed_ids: list[int] = []
    sync_failed_ids: list[int] = []
    synced_ids: list[int] = []
    exit_code = 0

    try:
        fetcher.open()
        sync_client: httpx.Client | None = None
        if not no_sync:
            sync_client = httpx.Client(timeout=60.0, follow_redirects=True)
        try:
            for idx, fund_id in enumerate(fund_ids, start=1):
                logger.info("===== [%d/%d] 抓取基金 f=%d =====", idx, len(fund_ids), fund_id)
                try:
                    data = fetcher.fetch_fund(
                        fund_id=fund_id,
                        locale=locale,
                        start=start,
                        end=end,
                    )
                except Exception:
                    logger.exception("基金 f=%d 抓取失败，继续下一个", fund_id)
                    failed_ids.append(fund_id)
                    exit_code = 2
                    continue

                all_data.append(data)
                save_fund_data(data, output, fund_id)
                print_summary(data)
                logger.info(
                    "[%d/%d] f=%d 抓取完成, latest_nav=%s",
                    idx,
                    len(fund_ids),
                    fund_id,
                    (data.get("nav") or {}).get("latest_nav"),
                )

                if no_sync:
                    continue

                assert sync_client is not None
                logger.info("[%d/%d] f=%d 开始同步 API", idx, len(fund_ids), fund_id)
                try:
                    _post_sync_json(sync_client, sync_url, data)
                except httpx.HTTPError:
                    logger.exception("基金 f=%d 同步 HTTP 失败，继续下一个", fund_id)
                    sync_failed_ids.append(fund_id)
                    exit_code = 6
                    continue
                except RuntimeError:
                    logger.exception("基金 f=%d 同步业务失败，继续下一个", fund_id)
                    sync_failed_ids.append(fund_id)
                    exit_code = 7
                    continue
                except json.JSONDecodeError:
                    logger.exception("基金 f=%d 同步返回非 JSON，继续下一个", fund_id)
                    sync_failed_ids.append(fund_id)
                    exit_code = 8
                    continue

                synced_ids.append(fund_id)
                logger.info("[%d/%d] f=%d 抓取并同步完成", idx, len(fund_ids), fund_id)
        finally:
            if sync_client is not None:
                sync_client.close()
    except Exception:
        logger.exception("抓取流程异常")
        exit_code = 1
    finally:
        fetcher.close()

    if not all_data:
        logger.error("未抓取到任何基金数据 failed=%s", failed_ids)
        save_fetch_state(failed_ids, [], sync_failed_ids)
        return exit_code or 5

    success_ids = [d["fund_id"] for d in all_data if isinstance(d.get("fund_id"), int)]
    save_fetch_state(failed_ids, success_ids, sync_failed_ids)

    combined_path = OUTPUT_DIR / "funds.json"
    combined_path.parent.mkdir(parents=True, exist_ok=True)
    merged_data = merge_fund_outputs(all_data)
    combined_path.write_text(
        json.dumps(merged_data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    logger.info(
        "合并输出: %s (本轮抓取 %d 个, 合并后 %d 个, 抓取失败 %s, 同步成功 %s, 同步失败 %s)",
        combined_path,
        len(all_data),
        len(merged_data),
        failed_ids or "无",
        synced_ids or ("无" if not no_sync else "跳过"),
        sync_failed_ids or "无",
    )

    if no_sync:
        logger.info("no_sync 已指定，未调用同步接口")
        if failed_ids:
            return exit_code or 2
        return 0

    if failed_ids or sync_failed_ids:
        logger.error(
            "部分完成: 抓取成功 %d 个, 同步成功 %d 个; 抓取失败=%s 同步失败=%s",
            len(all_data),
            len(synced_ids),
            failed_ids or "无",
            sync_failed_ids or "无",
        )
        return exit_code or 2

    logger.info("全部完成: 抓取 %d 个基金并已同步", len(all_data))
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="华泰香港基金 HTTP 抓取并同步")
    parser.add_argument(
        "--fund",
        type=int,
        nargs="*",
        default=None,
        help=f"基金 ID (URL 参数 f)，可多个；默认连续抓取 {DEFAULT_FUND_IDS}",
    )
    parser.add_argument("--locale", default=DEFAULT_LOCALE, help="语言/地区 (URL 参数 l, 如 hk)")
    parser.add_argument("--start", help="净值起始日期 YYYY-MM-DD")
    parser.add_argument("--end", help="净值结束日期 YYYY-MM-DD")
    parser.add_argument(
        "--output", "-o", help="输出 JSON 路径（仅单基金时有效，默认 output/fund_{id}.json）"
    )
    parser.add_argument(
        "--sync-url",
        default=DEFAULT_SYNC_URL,
        help="同步接口 URL（默认 opsz syncHtProductInfo）",
    )
    parser.add_argument(
        "--no-sync",
        action="store_true",
        help="只抓取落盘，不调用同步接口",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="有界面模式（仅本机有 DISPLAY 时可用，Docker 内无效）",
    )
    parser.add_argument(
        "--fund-gap",
        type=float,
        default=DEFAULT_FUND_GAP_SEC,
        help=f"连续抓取基金间隔秒数，默认 {DEFAULT_FUND_GAP_SEC}（防 CF Attention Required）",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=DEFAULT_PAGE_RETRIES,
        help=f"单基金页面打开失败重试次数，默认 {DEFAULT_PAGE_RETRIES}",
    )
    parser.add_argument(
        "--nav-retries",
        type=int,
        default=DEFAULT_NAV_RETRIES,
        help=f"净值 API 失败重试次数，默认 {DEFAULT_NAV_RETRIES}",
    )
    args = parser.parse_args()

    exit_code = run_fetch_job(
        fund_ids=args.fund,
        locale=args.locale,
        start=args.start,
        end=args.end,
        output=Path(args.output) if args.output else None,
        sync_url=args.sync_url,
        no_sync=args.no_sync,
        headless=not args.headed,
        fund_gap_sec=args.fund_gap,
        page_retries=args.retries,
        nav_retries=args.nav_retries,
    )
    sys.exit(exit_code)


if __name__ == "__main__":
    main()

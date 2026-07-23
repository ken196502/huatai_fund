"""
探索华泰香港基金页面，用 Playwright 控制本机浏览器拦截请求，
提取基金净值行情与累积回报数据。

用法:
  uv run python scripts/explore_htsc.py              # 有界面，使用本机 Chrome
  uv run python scripts/explore_htsc.py --headless
  uv run python scripts/explore_htsc.py --wait 15
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import Request, Response, sync_playwright

TARGET_URL = "https://am.htsc.com.hk/?f=1&l=hk"

OUTPUT_DIR = Path(__file__).resolve().parent.parent / "output" / "explore"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


def safe_json(text: str) -> Any | None:
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def parse_line_nav(data: dict[str, Any]) -> dict[str, Any]:
    """解析 ajax?a=line 返回的净值走势 JSON。"""
    dates: list[str] = data.get("line") or []
    titles: list[str] = data.get("title") or []

    series: list[dict[str, Any]] = []
    for i, title in enumerate(titles):
        key = f"data{i + 1}"
        values = data.get(key)
        if not isinstance(values, list):
            continue
        points = []
        for j, date in enumerate(dates):
            if j >= len(values):
                break
            v = values[j]
            if v is None or v == "":
                continue
            points.append({"date": date, "nav": v})
        if points:
            series.append({"class_name": title, "data_key": key, "points": points})

    latest: dict[str, str] = {}
    for s in series:
        latest[s["class_name"]] = s["points"][-1]["nav"]

    return {
        "date_range": {"start": dates[0], "end": dates[-1]} if dates else None,
        "point_count": len(dates),
        "classes": titles,
        "latest_nav": latest,
        "series": series,
    }


def dismiss_disclaimer(page) -> None:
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
            if btn.is_visible(timeout=3000):
                logger.info("关闭免责声明: %s", sel)
                btn.click(timeout=5000)
                page.wait_for_timeout(800)
                return
        except Exception as e:
            logger.debug("免责声明选择器 %s 不可用: %s", sel, e)
    logger.info("未发现免责声明弹窗，继续")


def extract_performance_table(page) -> list[dict[str, Any]]:
    """从页面 DOM 提取「累積表現」回报表格。"""
    rows: list[dict[str, Any]] = []

    # 找包含「累積表現」标题后的 table
    tables = page.locator("table").all()
    logger.info("页面共 %d 个 table", len(tables))

    for idx, table in enumerate(tables):
        try:
            raw = table.evaluate(
                """(el) => {
                    const rows = [];
                    for (const tr of el.querySelectorAll('tr')) {
                        const cells = [...tr.querySelectorAll('th,td')].map(c => c.innerText.trim());
                        if (cells.length) rows.push(cells);
                    }
                    return rows;
                }"""
            )
        except Exception as e:
            logger.warning("读取 table[%d] 失败: %s", idx, e)
            continue

        if not raw:
            continue

        header = " ".join(raw[0]) if raw else ""
        # 回报表通常含月份/年份列头
        if not any(kw in header for kw in ("1個月", "1个月", "Month", "YTD", "年初", "Class")):
            if not any(
                any(kw in " ".join(r) for kw in ("1個月", "3個月", "6個月", "YTD", "Class"))
                for r in raw[:3]
            ):
                continue

        logger.info("识别为回报表 table[%d], 行数=%d, 表头=%s", idx, len(raw), raw[0])
        if len(raw) < 2:
            continue

        headers = raw[0]
        for row in raw[1:]:
            if len(row) < 2:
                continue
            item = {"_table_index": idx}
            for i, h in enumerate(headers):
                if i < len(row):
                    item[h or f"col_{i}"] = row[i]
            rows.append(item)

    return rows


def extract_nav_section(page) -> dict[str, Any]:
    """提取资产净值区块的文本信息。"""
    result: dict[str, Any] = {}
    keywords = ["資產淨值", "资产净值", "Net Asset Value", "NAV"]
    for kw in keywords:
        try:
            section = page.locator(f"text={kw}").first
            if section.is_visible(timeout=2000):
                # 取附近文本
                parent = section.locator("xpath=ancestor::div[1]")
                text = parent.inner_text(timeout=3000)
                result["section_text"] = text[:2000]
                logger.info("找到净值区块: %s", kw)
                break
        except Exception:
            pass
    return result


def trigger_nav_query(page) -> None:
    """点击净值查询按钮，触发可能的额外请求。"""
    for sel in ["button:has-text('查詢')", "button:has-text('查询')", "input[value='查詢']"]:
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=2000):
                logger.info("点击查询按钮: %s", sel)
                btn.click(timeout=5000)
                page.wait_for_timeout(2000)
                return
        except Exception as e:
            logger.debug("查询按钮 %s: %s", sel, e)


def summarize_response(resp: Response, req_meta: dict[str, Any] | None) -> dict[str, Any]:
    url = resp.url
    req = resp.request
    entry: dict[str, Any] = {
        "url": url,
        "method": req.method,
        "status": resp.status,
        "resource_type": req.resource_type,
        "content_type": resp.headers.get("content-type", ""),
        "request": req_meta or {},
    }

    # ajax 接口
    if "/ajax" in url:
        qs = parse_qs(urlparse(url).query)
        entry["ajax_action"] = (qs.get("a") or [""])[0]

    ct = entry["content_type"].lower()
    if "json" in ct:
        try:
            body_text = resp.text()
        except Exception as e:
            logger.warning("读取响应失败 %s: %s", url[:120], e)
            entry["read_error"] = str(e)
            return entry

        entry["body_length"] = len(body_text)
        parsed = safe_json(body_text)
        if parsed is not None:
            entry["json"] = parsed
            if entry.get("ajax_action") == "line" and isinstance(parsed, dict):
                entry["parsed_nav"] = parse_line_nav(parsed)
        else:
            entry["body_preview"] = body_text[:500]

    return entry


def run_explore(headless: bool, wait_seconds: float) -> Path:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_file = OUTPUT_DIR / f"htsc_fund_data_{ts}.json"

    captured: list[dict[str, Any]] = []
    request_meta: dict[str, dict[str, Any]] = {}

    logger.info("启动 Playwright, headless=%s, channel=chrome", headless)

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=headless, channel="chrome")
        except Exception as e:
            logger.warning("本机 Chrome 不可用 (%s)，回退到 Chromium", e)
            browser = p.chromium.launch(headless=headless)

        context = browser.new_context(
            locale="zh-HK",
            viewport={"width": 1440, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()

        def on_request(req: Request) -> None:
            if req.resource_type not in ("xhr", "fetch"):
                return
            if "/ajax" not in req.url and "htsc.com" not in req.url:
                return
            key = f"{req.method}:{req.url}"
            request_meta[key] = {
                "post_data": req.post_data,
                "headers": {
                    k: v
                    for k, v in req.headers.items()
                    if k.lower() in ("content-type", "referer", "x-requested-with")
                },
            }
            logger.info("请求 [%s] %s post=%s", req.method, req.url, (req.post_data or "")[:200])

        def on_response(resp: Response) -> None:
            req = resp.request
            if req.resource_type not in ("xhr", "fetch", "document"):
                return
            if resp.status >= 400:
                return

            key = f"{req.method}:{resp.url}"
            # document 只保留首页
            if req.resource_type == "document" and resp.url.split("?")[0] != TARGET_URL.split("?")[0]:
                return

            logger.info("拦截 [%s] %s %s", req.resource_type, resp.status, resp.url[:160])
            entry = summarize_response(resp, request_meta.get(key))
            captured.append(entry)

        page.on("request", on_request)
        page.on("response", on_response)

        logger.info("访问 %s", TARGET_URL)
        page.goto(TARGET_URL, wait_until="networkidle", timeout=90_000)
        logger.info("首屏加载完成, 标题: %s", page.title())

        if "blocked" in page.title().lower() or "cloudflare" in page.title().lower():
            logger.error("被 Cloudflare 拦截，请用有界面模式手动通过验证后重试")
            browser.close()
            sys.exit(2)

        dismiss_disclaimer(page)
        page.wait_for_timeout(1500)

        trigger_nav_query(page)

        logger.info("额外等待 %.1f 秒...", wait_seconds)
        page.wait_for_timeout(int(wait_seconds * 1000))

        page.evaluate("window.scrollTo(0, document.body.scrollHeight / 3)")
        page.wait_for_timeout(1000)
        page.evaluate("window.scrollTo(0, document.body.scrollHeight * 2 / 3)")
        page.wait_for_timeout(1000)
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(1000)

        performance_rows = extract_performance_table(page)
        nav_section = extract_nav_section(page)

        screenshot_path = OUTPUT_DIR / f"htsc_page_{ts}.png"
        page.screenshot(path=str(screenshot_path), full_page=True)
        logger.info("页面截图: %s", screenshot_path)

        browser.close()

    # 汇总基金数据
    nav_from_api: dict[str, Any] | None = None
    ajax_endpoints: list[dict[str, Any]] = []
    for item in captured:
        if item.get("ajax_action"):
            ajax_endpoints.append(
                {
                    "action": item["ajax_action"],
                    "url": item["url"],
                    "method": item["method"],
                    "post_data": item.get("request", {}).get("post_data"),
                }
            )
        if item.get("parsed_nav"):
            nav_from_api = item["parsed_nav"]

    result = {
        "target_url": TARGET_URL,
        "timestamp": ts,
        "summary": {
            "page_title": "華泰港元貨幣市場基金",
            "ajax_endpoints_found": ajax_endpoints,
            "has_nav_api": nav_from_api is not None,
            "performance_row_count": len(performance_rows),
            "total_requests_captured": len(captured),
        },
        "fund_quote": {
            "nav_history": nav_from_api,
            "latest_nav_by_class": (nav_from_api or {}).get("latest_nav"),
        },
        "fund_returns": {
            "performance_table": performance_rows,
        },
        "page_extracts": {
            "nav_section": nav_section,
        },
        "raw_requests": captured,
    }

    out_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("结果已保存: %s", out_file)

    # 控制台摘要
    print("\n" + "=" * 60)
    print("探索结果摘要")
    print("=" * 60)
    if ajax_endpoints:
        print("\n[API 端点]")
        for ep in ajax_endpoints:
            print(f"  POST {ep['url']}")
            if ep.get("post_data"):
                print(f"    body: {ep['post_data'][:300]}")
    if nav_from_api:
        print("\n[最新净值]")
        for cls, nav in nav_from_api.get("latest_nav", {}).items():
            print(f"  {cls}: {nav}")
        dr = nav_from_api.get("date_range") or {}
        print(f"  历史区间: {dr.get('start')} ~ {dr.get('end')} ({nav_from_api.get('point_count')} 个交易日)")
    if performance_rows:
        print(f"\n[累积回报] 共 {len(performance_rows)} 行")
        for row in performance_rows[:6]:
            name = row.get("col_0") or row.get("") or list(row.values())[1] if row else "?"
            print(f"  {row}")
    else:
        print("\n[累积回报] 未能从 DOM 提取，请查看截图或 raw_requests")
    print(f"\n完整输出: {out_file}")
    print("=" * 60)

    return out_file


def main() -> None:
    parser = argparse.ArgumentParser(description="探索华泰香港基金页面网络请求")
    parser.add_argument("--headless", action="store_true", help="无头模式（默认有界面，使用本机 Chrome）")
    parser.add_argument("--wait", type=float, default=8.0, help="页面加载后额外等待秒数")
    args = parser.parse_args()

    try:
        run_explore(headless=args.headless, wait_seconds=args.wait)
    except Exception:
        logger.exception("探索脚本执行失败")
        sys.exit(1)


if __name__ == "__main__":
    main()

"""
全部基金净值同步（先泰康、再华泰）

- 顺序执行泰康（fetch_taikang.run_taikang）与华泰（fetch_htsc.run_fetch_job）。
- 任一基金公司的数据源报错，记录失败原因并继续执行下一家，不中断整体流程。
- 最后统一发送企业微信 webhook 汇报全部同步情况（成功/失败、条数、错误摘要）。
- webhook key 从 .env 的 WECHAT_WEBHOOK_KEY 读取；缺失或发送失败直接报错，不静默。

用法:
  uv run python scripts/sync_all.py                          # 泰康最新一天 + 华泰默认基金
  uv run python scripts/sync_all.py --taikang-all            # 泰康回补全量历史 + 华泰
  uv run python scripts/sync_all.py --taikang-start 2025-12-23
  uv run python scripts/sync_all.py --no-notify              # 不发企微（调试用）
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_htsc  # noqa: E402
import fetch_taikang  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("sync_all")


def send_summary_webhook(text: str, key: str | None = None) -> None:
    """发送企微机器人文本；缺 key 或发送失败直接抛错，不静默兜底。"""
    webhook_key = key or os.environ.get("WECHAT_WEBHOOK_KEY")
    if not webhook_key:
        raise RuntimeError("缺少 WECHAT_WEBHOOK_KEY，无法发送同步汇总 webhook")
    url = f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={webhook_key}"
    resp = httpx.post(
        url,
        json={"msgtype": "text", "text": {"content": text}},
        timeout=15.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"企微 webhook HTTP {resp.status_code}: {resp.text[:500]}")
    try:
        body = resp.json()
    except Exception as exc:
        raise RuntimeError(f"企微 webhook 返回非 JSON: {resp.text[:500]}") from exc
    if body.get("errcode") != 0:
        raise RuntimeError(f"企微 webhook 业务失败: {body}")


def _short(err: str, limit: int = 300) -> str:
    text = " ".join(str(err).split())
    return text if len(text) <= limit else text[:limit] + "..."


def _date_span(start_date: str, end_date: str) -> str:
    """单日只写一天，多日写区间。"""
    if not start_date or not end_date:
        return ""
    return start_date if start_date == end_date else f"{start_date} ~ {end_date}"


def format_summary(results: list[dict[str, Any]], elapsed: float) -> str:
    """根据每家基金公司的执行结果拼出汇总文本。"""
    lines = [f"【基金净值同步汇总】{datetime.now():%Y-%m-%d %H:%M}"]
    ok_count = 0
    for item in results:
        name = item["company"]
        if item["ok"]:
            ok_count += 1
            lines.append(f"✅ {name}：{item['detail']}")
        else:
            lines.append(f"❌ {name}：失败 — {_short(item['error'])}")
    total = len(results)
    status = "全部成功" if ok_count == total else f"部分失败（{ok_count}/{total} 家成功，请跟进）"
    lines.append(f"总体：{status}，耗时 {elapsed:.1f}s")
    return "\n".join(lines)


def run_all(
    taikang_start: str = "",
    taikang_end: str = "",
    taikang_all: bool = False,
    taikang_dry_run: bool = False,
    taikang_sync_url: str | None = None,
    htsc_fund_ids: list[int] | None = None,
    htsc_no_sync: bool = False,
    htsc_sync_url: str | None = None,
    htsc_headless: bool = False,
    htsc_fund_gap_sec: float = fetch_htsc.DEFAULT_FUND_GAP_SEC,
    htsc_page_retries: int = fetch_htsc.DEFAULT_PAGE_RETRIES,
    htsc_nav_retries: int = fetch_htsc.DEFAULT_NAV_RETRIES,
    htsc_cf_cooldown_sec: float = fetch_htsc.DEFAULT_CF_COOLDOWN_SEC,
    notify: bool = True,
    webhook_key: str | None = None,
) -> int:
    """依次同步各基金公司，单家异常不阻断后续，最后发企微汇总。"""
    t0 = time.time()
    results: list[dict[str, Any]] = []

    # 1) 泰康
    logger.info("===== 开始同步泰康 =====")
    try:
        info = fetch_taikang.run_taikang(
            start=taikang_start,
            end=taikang_end,
            all_history=taikang_all,
            dry_run=taikang_dry_run,
            sync_url=taikang_sync_url,
        )
        action = "抓取(未同步)" if taikang_dry_run else "同步"
        span = _date_span(info["start_date"], info["end_date"])
        day_part = f"{info['trading_days']} 个交易日" if info["trading_days"] > 1 else "1 个交易日"
        detail = (
            f"{action}成功 {info['record_count']} 条（{day_part}，{span}）"
            if span
            else f"{action}成功 {info['record_count']} 条"
        )
        results.append({"company": "泰康", "ok": True, "detail": detail, "error": ""})
        logger.info("泰康完成: %s", detail)
    except Exception as exc:
        logger.exception("泰康同步失败，继续下一家")
        results.append({"company": "泰康", "ok": False, "detail": "", "error": str(exc)})

    # 2) 华泰
    logger.info("===== 开始同步华泰 =====")
    try:
        stats: dict[str, Any] = {}
        code = fetch_htsc.run_fetch_job(
            fund_ids=htsc_fund_ids,
            sync_url=htsc_sync_url,
            no_sync=htsc_no_sync,
            headless=htsc_headless,
            fund_gap_sec=htsc_fund_gap_sec,
            page_retries=htsc_page_retries,
            nav_retries=htsc_nav_retries,
            cf_cooldown_sec=htsc_cf_cooldown_sec,
            stats_out=stats,
        )
        nav_dates = [d for d in (stats.get("nav_dates") or {}).values() if d]
        span = _date_span(min(nav_dates), max(nav_dates)) if nav_dates else ""
        date_part = f"，净值日期 {span}" if span else ""
        if code == 0:
            action = "抓取并同步完成" if not htsc_no_sync else "抓取完成(未同步)"
            detail = f"{action}{date_part}"
            results.append({"company": "华泰", "ok": True, "detail": detail, "error": ""})
            logger.info("华泰完成: %s", detail)
        else:
            err = f"exit_code={code}{date_part}，详见日志与 output/fetch_state.json"
            results.append({"company": "华泰", "ok": False, "detail": "", "error": err})
            logger.error("华泰未完全成功: %s", err)
    except Exception as exc:
        logger.exception("华泰同步失败")
        results.append({"company": "华泰", "ok": False, "detail": "", "error": str(exc)})

    elapsed = time.time() - t0
    summary = format_summary(results, elapsed)
    print("\n" + summary + "\n", flush=True)

    if notify:
        try:
            send_summary_webhook(summary, key=webhook_key)
            logger.info("同步汇总 webhook 已发送")
        except Exception as exc:
            logger.error("同步汇总 webhook 发送失败: %s", exc)
            return 1

    return 0 if all(item["ok"] for item in results) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="全部基金净值同步（泰康 → 华泰 + 企微汇总）")
    parser.add_argument("--taikang-start", help="泰康历史起始日期 YYYY-MM-DD")
    parser.add_argument("--taikang-end", help="泰康历史结束日期 YYYY-MM-DD")
    parser.add_argument("--taikang-all", action="store_true", help="泰康回补全量历史")
    parser.add_argument("--taikang-dry-run", action="store_true", help="泰康只抓不写")
    parser.add_argument("--taikang-sync-url", help="泰康同步接口完整 URL")
    parser.add_argument(
        "--fund", type=int, nargs="*", default=None, help="华泰基金 ID，默认连续抓取全部默认基金"
    )
    parser.add_argument("--htsc-no-sync", action="store_true", help="华泰只抓不同步")
    parser.add_argument("--htsc-sync-url", help="华泰同步接口完整 URL")
    parser.add_argument("--headless", action="store_true", help="华泰无界面模式")
    parser.add_argument("--fund-gap", type=float, default=fetch_htsc.DEFAULT_FUND_GAP_SEC)
    parser.add_argument("--retries", type=int, default=fetch_htsc.DEFAULT_PAGE_RETRIES)
    parser.add_argument("--nav-retries", type=int, default=fetch_htsc.DEFAULT_NAV_RETRIES)
    parser.add_argument("--cf-cooldown", type=float, default=fetch_htsc.DEFAULT_CF_COOLDOWN_SEC)
    parser.add_argument("--no-notify", action="store_true", help="不发送企微汇总")
    parser.add_argument("--webhook-key", help="覆盖企微 webhook key")
    args = parser.parse_args()

    return run_all(
        taikang_start=args.taikang_start or "",
        taikang_end=args.taikang_end or "",
        taikang_all=args.taikang_all,
        taikang_dry_run=args.taikang_dry_run,
        taikang_sync_url=args.taikang_sync_url,
        htsc_fund_ids=args.fund,
        htsc_no_sync=args.htsc_no_sync,
        htsc_sync_url=args.htsc_sync_url,
        htsc_headless=args.headless,
        htsc_fund_gap_sec=args.fund_gap,
        htsc_page_retries=args.retries,
        htsc_nav_retries=args.nav_retries,
        htsc_cf_cooldown_sec=args.cf_cooldown,
        notify=not args.no_notify,
        webhook_key=args.webhook_key,
    )


if __name__ == "__main__":
    sys.exit(main())

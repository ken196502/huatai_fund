"""
华泰基金定时抓取调度器

每 2 小时执行一次 fetch_htsc.run_fetch_job，启动时立即跑一轮。
Docker 部署: docker compose up -d

用法:
  uv run python scripts/scheduler.py
  uv run python scripts/scheduler.py --interval-hours 2
  uv run python scripts/scheduler.py --no-sync          # 只抓取不同步
  uv run python scripts/scheduler.py --run-once         # 只跑一次，不启动调度
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from pathlib import Path

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.interval import IntervalTrigger

# 保证 scripts/ 在 import 路径中
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fetch_htsc import DEFAULT_SYNC_URL, run_fetch_job  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

_scheduler: BlockingScheduler | None = None


def _shutdown(signum: int, _frame: object) -> None:
    logger.info("收到信号 %s，停止调度器...", signum)
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)


def _scheduled_job(
    sync_url: str,
    no_sync: bool,
    fund_gap: float,
    retries: int,
    nav_retries: int,
) -> None:
    logger.info("===== 定时任务开始 =====")
    exit_code = run_fetch_job(
        sync_url=sync_url,
        no_sync=no_sync,
        headless=True,
        fund_gap_sec=fund_gap,
        page_retries=retries,
        nav_retries=nav_retries,
    )
    if exit_code == 0:
        logger.info("===== 定时任务成功完成 =====")
    else:
        logger.error("===== 定时任务结束 exit_code=%d =====", exit_code)


def main() -> None:
    global _scheduler

    parser = argparse.ArgumentParser(description="华泰基金 APScheduler 定时抓取")
    parser.add_argument(
        "--interval-hours",
        type=float,
        default=float(os.environ.get("FETCH_INTERVAL_HOURS", "2")),
        help="抓取间隔（小时），默认 2",
    )
    parser.add_argument(
        "--sync-url",
        default=os.environ.get("SYNC_URL", DEFAULT_SYNC_URL),
        help="同步接口 URL",
    )
    parser.add_argument(
        "--no-sync",
        action="store_true",
        help="只抓取落盘，不调用同步接口",
    )
    parser.add_argument(
        "--fund-gap",
        type=float,
        default=float(os.environ.get("FUND_GAP_SEC", "20")),
        help="连续抓取基金间隔秒数",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=int(os.environ.get("PAGE_RETRIES", "3")),
        help="单基金页面打开失败重试次数",
    )
    parser.add_argument(
        "--nav-retries",
        type=int,
        default=int(os.environ.get("NAV_RETRIES", "3")),
        help="净值 API 失败重试次数",
    )
    parser.add_argument(
        "--run-once",
        action="store_true",
        help="只执行一次抓取后退出（不启动调度）",
    )
    args = parser.parse_args()

    logger.info(
        "调度配置 interval=%.1fh sync=%s fund_gap=%.1fs page_retries=%d nav_retries=%d",
        args.interval_hours,
        not args.no_sync,
        args.fund_gap,
        args.retries,
        args.nav_retries,
    )

    if args.run_once:
        exit_code = run_fetch_job(
            sync_url=args.sync_url,
            no_sync=args.no_sync,
            headless=True,
            fund_gap_sec=args.fund_gap,
            page_retries=args.retries,
            nav_retries=args.nav_retries,
        )
        sys.exit(exit_code)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    _scheduler = BlockingScheduler(timezone="Asia/Hong_Kong")
    _scheduler.add_job(
        _scheduled_job,
        trigger=IntervalTrigger(hours=args.interval_hours),
        id="fetch_htsc",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        kwargs={
            "sync_url": args.sync_url,
            "no_sync": args.no_sync,
            "fund_gap": args.fund_gap,
            "retries": args.retries,
            "nav_retries": args.nav_retries,
        },
    )

    logger.info("启动时立即执行第一轮抓取...")
    _scheduled_job(
        sync_url=args.sync_url,
        no_sync=args.no_sync,
        fund_gap=args.fund_gap,
        retries=args.retries,
        nav_retries=args.nav_retries,
    )

    logger.info("调度器已启动，每 %.1f 小时执行一次", args.interval_hours)
    _scheduler.start()


if __name__ == "__main__":
    main()

"""
泰康开泰美元货币基金净值抓取与同步

数据源（hk.taikangasset.cn）:
  - POST /api/tblProductQuotation/getTheLast  → 最新一天各份额净值
  - POST /api/tblProductQuotation/getList      → 历史净值（startDate/stopDate 区间，留空取全量）

同步接口:
  - POST https://opsz.tfisec.cn/publicfundadmin/cms/task/syncLatestNav?token=...
    body {"navDate": "YYYY-MM-DD", "navPrice": <float>, "productId": "<天风国际产品id>"}
  - token 从 .env 的 HTSC_SYNC_TOKEN 读取，缺失直接报错，不做兜底。

份额 → 天风国际产品id（getList language=cn 返回简体名，getTheLast language=hk 返回繁体名）:
  401401  A类-美元-累积 / A類-美元-累積  (HK0000857299)
  401402  I类-美元-累积 / I類-美元-累積  (HK0000857307)
  401403  I类-美元-分派 / I類-美元-分派  (HK0001030045)

用法:
  uv run python scripts/fetch_taikang.py                          # 只同步最新一天
  uv run python scripts/fetch_taikang.py --start 2025-12-23       # 回补自该日起至今
  uv run python scripts/fetch_taikang.py --start 2025-12-23 --end 2026-12-23
  uv run python scripts/fetch_taikang.py --all                    # 回补全量历史
  uv run python scripts/fetch_taikang.py --dry-run                # 只抓不写，打印条数与前几条
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import httpx

TAIKANG_BASE = "https://hk.taikangasset.cn"
GET_THE_LAST_PATH = "/api/tblProductQuotation/getTheLast"
GET_LIST_PATH = "/api/tblProductQuotation/getList"
FUND_CODE = "20220530"

SYNC_URL_BASE = "https://opsz.tfisec.cn/publicfundadmin/cms/task/syncLatestNav"
SYNC_TOKEN_ENV = "HTSC_SYNC_TOKEN"

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"

HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh-TW;q=0.9,zh;q=0.8,en-US;q=0.7,en;q=0.6,ja;q=0.5",
    "Content-Type": "application/json;charset=UTF-8",
    "Connection": "keep-alive",
    "Origin": TAIKANG_BASE,
    "Referer": f"{TAIKANG_BASE}/hk/product_service/productService.html",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/157.0.0.0 Safari/537.36"
    ),
    "sec-ch-ua": '"Not-A.Brand";v="99", "Google Chrome";v="157", "Chromium";v="157"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"macOS"',
    "Cookie": "cookiesession1=678B286CPQRSTUV02345678989018AAB",
}

# 产品id -> 简繁两套份额名
PRODUCT_CLASSES: dict[str, tuple[str, str]] = {
    "401401": ("A类-美元-累积", "A類-美元-累積"),
    "401402": ("I类-美元-累积", "I類-美元-累積"),
    "401403": ("I类-美元-分派", "I類-美元-分派"),
}
NUM_RE = re.compile(r"\d+(\.\d+)?")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("fetch_taikang")
logging.getLogger("httpx").setLevel(logging.WARNING)


def _load_dotenv(path: Path = ENV_FILE) -> None:
    """极简 .env 加载：KEY=VALUE，不覆盖已存在的环境变量。"""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv()


def resolve_sync_url(sync_url: str | None = None) -> str:
    """解析同步接口 URL；token 缺失直接报错，不做隐式兜底。"""
    if sync_url:
        return sync_url
    token = os.environ.get(SYNC_TOKEN_ENV)
    if not token:
        raise RuntimeError(f"缺少 {SYNC_TOKEN_ENV}，请在 .env 中配置同步接口 token")
    return f"{SYNC_URL_BASE}?token={token}"


def _taikang_post(client: httpx.Client, path: str, body: dict[str, Any]) -> Any:
    resp = client.post(f"{TAIKANG_BASE}{path}", headers=HEADERS, json=body)
    if resp.status_code != 200:
        raise RuntimeError(f"泰康接口 {path} HTTP {resp.status_code}: {resp.text[:500]}")
    try:
        data = resp.json()
    except Exception as exc:
        raise RuntimeError(f"泰康接口 {path} 返回非 JSON: {resp.text[:500]}") from exc
    if not isinstance(data, dict) or data.get("code") != 0:
        raise RuntimeError(f"泰康接口 {path} 业务失败: {str(data)[:500]}")
    return data.get("data")


def fetch_history(
    client: httpx.Client,
    start: str = "",
    end: str = "",
) -> list[dict[str, str]]:
    """用 getList 取净值历史（每行含 Date 与简体份额名）。"""
    data = _taikang_post(
        client,
        GET_LIST_PATH,
        {
            "fundCode": FUND_CODE,
            "language": "cn",
            "startDate": start,
            "stopDate": end,
        },
    )
    if not isinstance(data, dict) or not isinstance(data.get("resultList"), list):
        raise RuntimeError(f"getList 响应无 resultList: {str(data)[:500]}")
    rows = data["resultList"]
    if start:
        rows = [r for r in rows if str(r.get("Date", "")) >= start]
    if end:
        rows = [r for r in rows if str(r.get("Date", "")) <= end]
    return rows


def build_records(rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    """按 (日期, 产品id) 展开为 syncLatestNav 的 payload；缺值或非法数字直接抛错。"""
    records: list[dict[str, Any]] = []
    for row in rows:
        nav_date = str(row.get("Date", "")).strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", nav_date):
            raise RuntimeError(f"异常净值日期: {nav_date!r}")
        for product_id, (cn_name, hk_name) in PRODUCT_CLASSES.items():
            raw = row.get(cn_name)
            if raw is None or str(raw).strip() == "":
                raw = row.get(hk_name)
            if raw is None or str(raw).strip() == "":
                raise RuntimeError(f"缺失净值: {nav_date} {product_id} ({cn_name})")
            value = str(raw).strip()
            if not NUM_RE.fullmatch(value):
                raise RuntimeError(f"非法净值: {nav_date} {product_id} {value!r}")
            records.append(
                {
                    "navDate": nav_date,
                    "navPrice": float(value),
                    "productId": product_id,
                }
            )
    return records


def _post_sync_json(client: httpx.Client, sync_url: str, rec: dict[str, Any], idx: int, total: int) -> None:
    resp = client.post(sync_url, json=rec, timeout=30.0)
    if resp.status_code != 200:
        raise RuntimeError(f"[{idx}/{total}] HTTP {resp.status_code}: {rec} -> {resp.text[:500]}")
    text = (resp.text or "").strip()
    if not text:
        raise RuntimeError(f"[{idx}/{total}] 空响应: {rec}")
    try:
        body = resp.json()
    except Exception as exc:
        raise RuntimeError(f"[{idx}/{total}] 非 JSON 响应: {rec} -> {text[:500]}") from exc
    if not (
        isinstance(body, dict)
        and body.get("success") is True
        and str(body.get("code")) in ("200", "0")
    ):
        raise RuntimeError(f"[{idx}/{total}] 同步业务失败: {rec} -> {body}")


def sync_records(records: list[dict[str, Any]], sync_url: str) -> None:
    t0 = time.time()
    with httpx.Client(timeout=30.0, follow_redirects=True) as client:
        for idx, rec in enumerate(records, start=1):
            _post_sync_json(client, sync_url, rec, idx, len(records))
            if idx % 100 == 0 or idx == len(records):
                logger.info("已同步 %d/%d，耗时 %.1fs", idx, len(records), time.time() - t0)


def run_taikang(
    start: str = "",
    end: str = "",
    all_history: bool = False,
    dry_run: bool = False,
    sync_url: str | None = None,
) -> dict[str, Any]:
    """执行一次泰康抓取（可选同步），返回结构化结果供总控汇总；失败直接抛错。"""
    if all_history and (start or end):
        raise ValueError("--all 不能与 --start/--end 同时使用")

    with httpx.Client(timeout=30.0, follow_redirects=True) as client:
        if all_history or start or end:
            rows = fetch_history(client, start=start, end=end)
        else:
            # 默认只同步最新一天：getTheLast 返回各份额最新净值，转成单行
            data = _taikang_post(
                client,
                GET_THE_LAST_PATH,
                {"fundCode": FUND_CODE, "language": "hk"},
            )
            if not isinstance(data, list) or not data:
                raise RuntimeError(f"getTheLast 响应异常: {str(data)[:500]}")
            dates = {str(item.get("date", "")).strip() for item in data}
            if len(dates) != 1:
                raise RuntimeError(f"getTheLast 返回多个/空日期: {dates}")
            row: dict[str, str] = {"Date": dates.pop()}
            for item in data:
                name = item.get("className")
                if name:
                    row[str(name)] = str(item.get("netAssets", "")).strip()
            rows = [row]

    records = build_records(rows)
    if not records:
        raise RuntimeError("未构造出任何净值记录")
    result: dict[str, Any] = {
        "trading_days": len(rows),
        "record_count": len(records),
        "start_date": records[0]["navDate"],
        "end_date": records[-1]["navDate"],
        "synced": False,
        "dry_run": dry_run,
    }
    logger.info(
        "抓取完成: %d 个交易日, %d 条记录 (%s ~ %s)",
        result["trading_days"],
        result["record_count"],
        result["start_date"],
        result["end_date"],
    )

    if dry_run:
        for rec in records[:6]:
            print("  ", json.dumps(rec, ensure_ascii=False))
        if len(records) > 6:
            print(f"   ... 其余 {len(records) - 6} 条省略")
        return result

    sync_url = resolve_sync_url(sync_url)
    logger.info("开始同步 -> %s", sync_url.split("?")[0])
    sync_records(records, sync_url)
    logger.info("完成: %d/%d 条全部 SUCCESS", len(records), len(records))
    result["synced"] = True
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="泰康开泰美元货币基金净值抓取与同步")
    parser.add_argument("--start", help="历史起始日期 YYYY-MM-DD（含），指定后走 getList")
    parser.add_argument("--end", help="历史结束日期 YYYY-MM-DD（含）")
    parser.add_argument("--all", action="store_true", help="回补全部历史（getList 区间留空）")
    parser.add_argument("--dry-run", action="store_true", help="只抓取并打印，不写同步接口")
    parser.add_argument("--sync-url", help="同步接口完整 URL（默认从 .env 的 token 拼出）")
    args = parser.parse_args()

    run_taikang(
        start=args.start or "",
        end=args.end or "",
        all_history=args.all,
        dry_run=args.dry_run,
        sync_url=args.sync_url,
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        logger.error("执行失败: %s", exc)
        sys.exit(1)

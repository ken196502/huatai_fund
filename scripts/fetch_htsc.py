"""
华泰香港基金数据抓取

数据来源:
  - GET  https://am.htsc.com.hk/?f={fund_id}&l={locale}  → 基金信息 + 累积回报表
  - POST https://am.htsc.com.hk/ajax?a=line              → 净值走势 JSON

站点有 Cloudflare 挑战，纯 httpx 会 403；默认用本机 Chrome，缺失时回退本机 Edge。
默认有界面模式，需人工过 CF 时发企微通知（key 从 .env/环境变量 WECHAT_WEBHOOK_KEY 读取）。
Docker 内仍可用 HTSC_BROWSER=playwright-chromium 走内置 chromium-headless-shell。
抓取完成后默认逐个 POST 同步到内部接口 syncHtProductInfo（抓一个同步一个）。

用法:
  uv run python scripts/fetch_htsc.py                    # 连续抓取，失败项下轮优先
  uv run python scripts/fetch_htsc.py --fund 2
  uv run python scripts/fetch_htsc.py --fund 1 2 5
  uv run python scripts/fetch_htsc.py --no-sync          # 只抓取不上传
  uv run python scripts/fetch_htsc.py --fund-gap 20      # 基金间隔秒数，防 CF 硬拦
  uv run python scripts/fetch_htsc.py --headless         # 无界面（遇 CF 无法人工验证）
  uv run python scripts/fetch_htsc.py --fund 5 --start 2025-01-01 --end 2026-07-07
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import shutil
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

# 内部同步接口（GET 不支持，必须 POST JSON）；token 从 .env/环境变量读取
SYNC_URL_BASE = "https://opsz.tfisec.cn/publicfundadmin/cms/task/syncHtProductInfo"
SYNC_TOKEN_ENV = "HTSC_SYNC_TOKEN"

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
# CF 挑战出现后必须冷却并重建会话；在挑战页上继续 POST 只会再吃 403
DEFAULT_CF_COOLDOWN_SEC = 90.0
CF_SOFT_WAIT_SEC = 30.0
# 有界面模式留足时间让玩家手动完成 Cloudflare 验证
CF_HEADED_WAIT_SEC = 180.0

# 需要手动过 CF 时发企微通知；key 从 .env / 环境变量 WECHAT_WEBHOOK_KEY 读取
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
CF_NOTIFY_INTERVAL_SEC = 60.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


def _load_dotenv(path: Path = ENV_FILE) -> None:
    """极简 .env 加载：KEY=VALUE，不覆盖已存在的环境变量。"""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv()


def resolve_sync_url() -> str:
    """拼出同步接口 URL；token 缺失直接报错，不做隐式兜底。"""
    token = os.environ.get(SYNC_TOKEN_ENV)
    if not token:
        raise RuntimeError(f"缺少 {SYNC_TOKEN_ENV}，请在 .env 中配置同步接口 token")
    return f"{SYNC_URL_BASE}?token={token}"


class CfChallengeError(RuntimeError):
    """站点返回 Cloudflare 挑战/拦截（403），需冷却后重建浏览器会话。"""


def send_wechat_text(text: str, key: str | None = None) -> None:
    """发送企微机器人文本通知；失败只告警，不影响抓取主流程。"""
    webhook_key = key or os.environ.get("WECHAT_WEBHOOK_KEY")
    if not webhook_key:
        logger.warning("未配置 WECHAT_WEBHOOK_KEY，跳过 CF 验证企微通知")
        return
    url = f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={webhook_key}"
    try:
        resp = httpx.post(
            url,
            json={"msgtype": "text", "text": {"content": text}},
            timeout=10.0,
        )
        data = resp.json()
        if data.get("errcode") != 0:
            logger.warning("企微通知失败 errcode=%s errmsg=%s", data.get("errcode"), data.get("errmsg"))
        else:
            logger.info("企微通知已发送")
    except Exception as e:
        logger.warning("企微通知异常: %s", e)


def _first_existing(candidates: list[Path | str | None]) -> Path | None:
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if path.is_file():
            return path.resolve()
    return None


def _which(names: tuple[str, ...]) -> Path | None:
    for name in names:
        found = shutil.which(name)
        if found:
            path = _first_existing([found])
            if path:
                return path
    return None


def _win_registry_app_path(exe_name: str) -> Path | None:
    if sys.platform != "win32":
        return None
    import winreg

    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        key_path = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
        try:
            with winreg.OpenKey(hive, key_path) as key:
                raw, _ = winreg.QueryValueEx(key, "")
        except OSError:
            continue
        if raw:
            found = _first_existing([str(raw).strip('"')])
            if found:
                return found
    return None


def _win_browser_from_uninstall(display_marker: str, exe_name: str) -> Path | None:
    if sys.platform != "win32":
        return None
    import winreg

    uninstall_subkey = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in (0, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, uninstall_subkey, 0, winreg.KEY_READ | view) as parent:
                    index = 0
                    while True:
                        try:
                            child_name = winreg.EnumKey(parent, index)
                        except OSError:
                            break
                        index += 1
                        try:
                            with winreg.OpenKey(parent, child_name) as child:
                                try:
                                    display_name, _ = winreg.QueryValueEx(child, "DisplayName")
                                except OSError:
                                    continue
                                if display_marker not in str(display_name).lower():
                                    continue
                                for value_name in ("InstallLocation", "DisplayIcon"):
                                    try:
                                        raw, _ = winreg.QueryValueEx(child, value_name)
                                    except OSError:
                                        continue
                                    if not raw:
                                        continue
                                    text = str(raw).strip('"').split(",")[0].strip('"')
                                    candidate = Path(text)
                                    if candidate.is_dir():
                                        candidate = candidate / exe_name
                                    found = _first_existing([candidate])
                                    if found:
                                        return found
                        except OSError:
                            continue
            except OSError:
                continue
    return None


def find_local_browser(kind: str) -> Path | None:
    """定位本机浏览器可执行文件；找不到返回 None。"""
    pf = os.environ.get("ProgramFiles")
    pf86 = os.environ.get("ProgramFiles(x86)")
    local = os.environ.get("LOCALAPPDATA")

    if kind == "chrome":
        names = ("chrome", "chrome.exe", "google-chrome", "google-chrome-stable")
        known = [
            Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe" if pf else None,
            Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe" if pf86 else None,
            Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe" if local else None,
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path("/opt/google/chrome/chrome"),
        ]
        registry = _win_registry_app_path("chrome.exe")
    elif kind == "edge":
        names = ("msedge", "msedge.exe", "microsoft-edge", "microsoft-edge-stable")
        known = [
            Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe" if pf else None,
            Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe" if pf86 else None,
            Path(local) / "Microsoft" / "Edge" / "Application" / "msedge.exe" if local else None,
            Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            Path("/opt/microsoft/msedge/msedge"),
        ]
        registry = _win_registry_app_path("msedge.exe") or _win_browser_from_uninstall(
            "microsoft edge", "msedge.exe"
        )
    else:
        raise ValueError(f"未知浏览器类型: {kind}")

    return _first_existing([*known, registry]) or _which(names)


def _edge_user_agent() -> str:
    if sys.platform == "win32":
        platform_token = "Windows NT 10.0; Win64; x64"
    elif sys.platform == "darwin":
        platform_token = "Macintosh; Intel Mac OS X 10_15_7"
    else:
        platform_token = "X11; Linux x86_64"
    return (
        f"Mozilla/5.0 ({platform_token}) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
    )


def resolve_browser_choice(base_profile_dir: Path) -> tuple[str, Path | None, Path]:
    """默认本机 Chrome，缺失时回退本机 Edge；Docker 走显式内置 Chromium。"""
    mode = os.environ.get("HTSC_BROWSER", "auto").strip().lower()

    if mode in {"playwright-chromium", "bundled-chromium"}:
        return "playwright-chromium", None, base_profile_dir
    if mode in {"chrome", "edge"}:
        executable = find_local_browser(mode)
        if not executable:
            raise RuntimeError(f"HTSC_BROWSER={mode} 但本机未找到 {mode} 可执行文件")
        profile = base_profile_dir if mode == "chrome" else Path(f"{base_profile_dir}-edge")
        return mode, executable, profile
    if mode != "auto":
        raise RuntimeError("HTSC_BROWSER 只支持 auto/chrome/edge/playwright-chromium")

    chrome = find_local_browser("chrome")
    if chrome:
        return "chrome", chrome, base_profile_dir

    edge = find_local_browser("edge")
    if edge:
        logger.warning("本机未找到 Chrome，回退本机 Edge: %s", edge)
        return "edge", edge, Path(f"{base_profile_dir}-edge")

    raise RuntimeError(
        "本机既未找到 Chrome 也未找到 Edge；请安装其一，"
        "或显式设置 HTSC_BROWSER=playwright-chromium 使用 Playwright 内置 Chromium"
    )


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


def is_cf_challenge_html(html: str) -> bool:
    """识别软挑战页（ Just a moment / 請稍候 ）及 403 挑战响应体。"""
    lower = html.lower()
    return (
        is_cf_challenge_title(extract_page_title(html))
        or "challenges.cloudflare.com" in lower
        or "__cf_chl" in lower
        or "cf-mitigated" in lower
    )


def read_page_state(page: Page) -> tuple[str, str]:
    """读取 (title, html)，容忍 CF 验证通过后重定向期间的导航竞态。"""
    last_err: Exception | None = None
    for _ in range(10):
        try:
            title = page.title()
            html = page.content()
            return title, html
        except Exception as e:
            msg = str(e).lower()
            if (
                "navigating" in msg
                or "changing the content" in msg
                or "execution context was destroyed" in msg
                or "navigation" in msg
            ):
                last_err = e
                logger.debug("页面正在导航，稍后重读: %s", e)
                page.wait_for_timeout(500)
                continue
            raise
    raise RuntimeError(f"页面持续导航，无法读取内容: {last_err}")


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
    """用本机 Chrome（缺失时 Edge）过 Cloudflare，再抓页面 HTML + ajax 净值。"""

    def __init__(
        self,
        headless: bool = False,
        fund_gap_sec: float = DEFAULT_FUND_GAP_SEC,
        page_retries: int = DEFAULT_PAGE_RETRIES,
        nav_retries: int = DEFAULT_NAV_RETRIES,
        cf_cooldown_sec: float = DEFAULT_CF_COOLDOWN_SEC,
        profile_dir: Path | None = None,
    ) -> None:
        self.headless = headless
        self.fund_gap_sec = fund_gap_sec
        self.page_retries = page_retries
        self.nav_retries = nav_retries
        self.cf_cooldown_sec = cf_cooldown_sec
        self.profile_dir = profile_dir or BROWSER_PROFILE_DIR
        self._pw = None
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self._fetched_count = 0
        self._captured_nav_line: dict[str, Any] | None = None
        self._last_page_url: str = f"{BASE_URL}/"
        self._browser_kind: str | None = None
        self._browser_executable: Path | None = None
        self._active_profile_dir: Path | None = None
        self._cf_notified_at: float | None = None

    def open(self) -> None:
        if self._browser_kind is None:
            kind, executable, profile_dir = resolve_browser_choice(self.profile_dir)
            self._browser_kind = kind
            self._browser_executable = executable
            self._active_profile_dir = profile_dir
        else:
            kind = self._browser_kind
            executable = self._browser_executable
            profile_dir = self._active_profile_dir or self.profile_dir

        profile_dir.mkdir(parents=True, exist_ok=True)
        # 只有 Linux 无图形环境才强制 headless；Windows/macOS 原生支持有界面
        if (
            not self.headless
            and sys.platform.startswith("linux")
            and not os.environ.get("DISPLAY")
            and not os.environ.get("WAYLAND_DISPLAY")
        ):
            logger.warning("无 DISPLAY/WAYLAND_DISPLAY，强制 headless 模式（容器内不支持有界面）")
            self.headless = True
        logger.info(
            "启动浏览器 kind=%s headless=%s profile=%s executable=%s",
            kind,
            self.headless,
            profile_dir,
            executable or "playwright-builtin",
        )
        self._pw = sync_playwright().start()

        common_kwargs: dict[str, Any] = {
            "user_data_dir": str(profile_dir),
            "headless": self.headless,
            "locale": "zh-HK",
            "viewport": {"width": 1440, "height": 900},
            "extra_http_headers": {"Accept-Language": HEADERS["Accept-Language"]},
        }

        if kind not in {"chrome", "edge", "playwright-chromium"}:
            raise RuntimeError(f"未知浏览器类型: {kind}")
        if executable is not None:
            common_kwargs["executable_path"] = str(executable)
        common_kwargs["user_agent"] = (
            _edge_user_agent() if kind == "edge" else HEADERS["User-Agent"]
        )
        common_kwargs["args"] = [
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
        ]
        common_kwargs["ignore_default_args"] = ["--enable-automation"]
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

    def _notify_cf(self, reason: str, fund_id: int | None = None) -> None:
        """需要人工过 CF 时发企微；60 秒内去重，避免重试刷屏。"""
        if self.headless:
            return
        now = time.monotonic()
        if (
            self._cf_notified_at is not None
            and now - self._cf_notified_at < CF_NOTIFY_INTERVAL_SEC
        ):
            return
        self._cf_notified_at = now
        fund_text = f"基金 f={fund_id}" if fund_id is not None else "基金抓取"
        text = (
            f"【华泰基金抓取】需要 Cloudflare 验证\n{fund_text}：{reason}\n"
            "请在电脑上的 Edge 浏览器窗口手动完成验证，脚本会自动继续。"
        )
        logger.info("发送 CF 人工验证企微通知: %s", reason)
        send_wechat_text(text)

    def _wait_page_ready(self, page: Page, url: str) -> str:
        """等待真实基金页就绪；挑战页绝不返回给上层继续请求。"""
        html = ""
        soft_seen = False
        wait_budget = CF_HEADED_WAIT_SEC if not self.headless else CF_SOFT_WAIT_SEC
        wait_sec = 2
        for i in range(int(wait_budget / wait_sec) + 1):
            title, html = read_page_state(page)
            hard = is_hard_cf_block(html, title)
            ready = has_fund_page_content(html) and not is_cf_challenge_title(title)
            soft = is_cf_challenge_html(html) or is_blocked_html(html)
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
                raise RuntimeError(f"Cloudflare 硬拦截(Attention Required): {url}")
            if ready:
                return html
            if soft:
                # 挑战页上继续 POST 只会再吃 403；有界面模式等用户手动点验证
                if not soft_seen and not self.headless:
                    logger.warning(
                        "检测到 Cloudflare 验证页，请在浏览器窗口手动完成验证（最长等待 %.0fs）",
                        wait_budget,
                    )
                    m = re.search(r"[?&]f=(\d+)", url)
                    self._notify_cf(
                        f"页面被拦截，需手动过验证（最长等待 {wait_budget:.0f}s）",
                        int(m.group(1)) if m else None,
                    )
                soft_seen = True
                if i >= 2 and i % 5 == 0:
                    logger.warning(
                        "CF 挑战未完成(title=%s len=%d)，继续等待放行",
                        title,
                        len(html),
                    )
                page.wait_for_timeout(wait_sec * 1000)
                continue
            if len(html) > 5000 and i >= 2:
                logger.warning(
                    "页面无基金 DOM 但非 CF 挑战(title=%s len=%d)，继续尝试抓取",
                    title,
                    len(html),
                )
                return html
            page.wait_for_timeout(wait_sec * 1000)

        if soft_seen:
            raise CfChallengeError(f"Cloudflare 挑战超时未通过: {url}")
        if is_hard_cf_block(html) or is_blocked_html(html):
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
                    if not self.headless:
                        # 有界面模式用户就在旁边过验证，不必每次重试干等 90s
                        gap = min(gap, 10.0)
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
                    _, html = read_page_state(self.page)
                finally:
                    self.page.remove_listener("response", _capture)
                logger.info("页面长度=%d, title=%s", len(html), extract_page_title(html))
                if is_cf_challenge_html(html):
                    raise CfChallengeError(f"页面仍是 Cloudflare 挑战页: {url}")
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
                    cf = isinstance(e, CfChallengeError)
                    # 有界面模式不要重启浏览器：那会关掉用户正在点验证的窗口
                    if self.headless and (cf or "硬拦截" in str(e)):
                        try:
                            self.restart()
                        except Exception as re_err:
                            logger.error("重启浏览器失败: %s", re_err)
                    if cf:
                        backoff = self.cf_cooldown_sec * attempt + random.uniform(2.0, 8.0)
                        if not self.headless:
                            backoff = min(backoff, 10.0)
                        logger.warning(
                            "CF 挑战后冷却 %.1fs 再%s重试",
                            backoff,
                            "刷新页面" if not self.headless else "重建会话",
                        )
                    else:
                        backoff = 15.0 * attempt + random.uniform(3.0, 8.0)
                        if not self.headless:
                            backoff = min(backoff, 5.0)
                        logger.info("退避等待 %.1fs 后重试", backoff)
                    time.sleep(backoff)

        if isinstance(last_err, CfChallengeError):
            raise CfChallengeError(
                f"多次重试仍被 Cloudflare 挑战: {url}；请稍后重试、加大 --fund-gap，"
                "或用 --headed 手动通过验证"
            ) from last_err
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
            if is_cf_challenge_html(text):
                logger.warning("页面 UI 净值 API 被 Cloudflare 挑战，需冷却并重建会话")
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
            if is_cf_challenge_html(text):
                raise CfChallengeError(f"净值 API 被 Cloudflare 挑战 (HTTP {status})")
            raise RuntimeError(f"净值 API HTTP {status}")

        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            if is_cf_challenge_html(text):
                raise CfChallengeError("净值 API 被 Cloudflare 挑战（返回非 JSON 挑战页）") from e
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
                cf = isinstance(last_err, CfChallengeError)
                if cf:
                    wait_sec = self.cf_cooldown_sec * attempt + random.uniform(2.0, 8.0)
                    if not self.headless:
                        wait_sec = min(wait_sec, 10.0)
                    logger.warning(
                        "净值 API 被 CF 挑战，第 %d/%d 次重试前冷却 %.1fs",
                        attempt,
                        self.nav_retries,
                        wait_sec,
                    )
                else:
                    wait_sec = 5.0 * attempt + random.uniform(1.0, 2.0)
                    logger.info(
                        "净值 API 第 %d/%d 次重试，等待 %.1fs",
                        attempt,
                        self.nav_retries,
                        wait_sec,
                    )
                time.sleep(wait_sec)
                if cf and self.headless:
                    # headless 无法手动验证：重建会话再试；有界面模式保留窗口让用户点验证
                    self.restart()
                elif cf:
                    logger.warning("请在浏览器窗口完成 Cloudflare 验证，随后会自动重试净值 API")
                    self._notify_cf("净值接口被拦截，需手动过验证", fund_id)
                logger.info("净值 API 重试前重新打开基金页 f=%d", fund_id)
                self.fetch_page(fund_id, locale, skip_gap=True)
                if self._captured_nav_line:
                    data = self._captured_nav_line
                    self._captured_nav_line = None
                    logger.info(
                        "刷新后捕获净值 points=%d",
                        len(data.get("line") or []),
                    )
                    return data

            if not has_fund_page_content(read_page_state(self.page)[1]):
                raise CfChallengeError("基金页非真实内容，拒绝在挑战页上请求净值")

            data = self._fetch_nav_via_page_ui(fund_id, locale, start, end)
            if data is not None:
                return data

            try:
                return self._fetch_nav_via_js_fetch(fund_id, locale, start, end)
            except Exception as e:
                last_err = e
                logger.error("净值 API attempt=%d 失败: %s", attempt, e)

        if isinstance(last_err, CfChallengeError):
            raise CfChallengeError(
                f"净值 API 连续被 Cloudflare 挑战: {last_err}；"
                "可稍后重试或加 --headed 手动通过验证"
            ) from last_err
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


def extract_latest_nav_date(data: dict[str, Any]) -> str:
    """从抓取结果中提取最新净值日期（各份额 series 最后一点的日期最大值）。"""
    nav = data.get("nav") or {}
    dates: list[str] = []
    for series in nav.get("series") or []:
        points = series.get("points") or []
        if points:
            last_date = points[-1].get("date")
            if last_date:
                dates.append(str(last_date))
    date_range = nav.get("date_range") or {}
    end = date_range.get("end")
    if end:
        dates.append(str(end))
    return max(dates) if dates else ""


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
    sync_url: str | None = None,
    no_sync: bool = False,
    headless: bool = False,
    fund_gap_sec: float = DEFAULT_FUND_GAP_SEC,
    page_retries: int = DEFAULT_PAGE_RETRIES,
    nav_retries: int = DEFAULT_NAV_RETRIES,
    cf_cooldown_sec: float = DEFAULT_CF_COOLDOWN_SEC,
    stats_out: dict[str, Any] | None = None,
) -> int:
    """执行一次抓取（可选同步），返回进程 exit code；stats_out 可选回填本轮明细。"""
    fund_ids = build_fund_order(fund_ids)
    if output and len(fund_ids) > 1:
        logger.error("--output 仅支持单基金抓取，请去掉 --output 或只指定一个 --fund")
        return 4
    if not no_sync and not sync_url:
        # 缺 token 直接抛错，避免带着空 token 同步
        sync_url = resolve_sync_url()

    logger.info(
        "计划连续抓取基金: %s, sync=%s, headless=%s, fund_gap=%.1fs, page_retries=%d, nav_retries=%d, cf_cooldown=%.1fs",
        fund_ids,
        not no_sync,
        headless,
        fund_gap_sec,
        page_retries,
        nav_retries,
        cf_cooldown_sec,
    )

    fetcher = HtscFundFetcher(
        headless=headless,
        fund_gap_sec=fund_gap_sec,
        page_retries=page_retries,
        nav_retries=nav_retries,
        cf_cooldown_sec=cf_cooldown_sec,
    )
    all_data: list[dict[str, Any]] = []
    failed_ids: list[int] = []
    sync_failed_ids: list[int] = []
    synced_ids: list[int] = []
    nav_dates: dict[int, str] = {}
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
                except Exception as e:
                    logger.exception("基金 f=%d 抓取失败，继续下一个", fund_id)
                    failed_ids.append(fund_id)
                    exit_code = 2
                    if isinstance(e, CfChallengeError) and idx < len(fund_ids):
                        cooldown = min(cf_cooldown_sec, 10.0) if not headless else cf_cooldown_sec
                        logger.warning(
                            "Cloudflare 拦截，下一只基金前冷却 %.1fs", cooldown
                        )
                        time.sleep(cooldown)
                    continue

                all_data.append(data)
                nav_dates[fund_id] = extract_latest_nav_date(data)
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
        if stats_out is not None:
            stats_out.update(
                {
                    "exit_code": exit_code,
                    "fetched_ids": [d["fund_id"] for d in all_data if isinstance(d.get("fund_id"), int)],
                    "synced_ids": list(synced_ids),
                    "failed_ids": list(failed_ids),
                    "sync_failed_ids": list(sync_failed_ids),
                    "nav_dates": dict(nav_dates),
                }
            )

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
        default=None,
        help="同步接口完整 URL（默认从 .env 的 HTSC_SYNC_TOKEN 拼出）",
    )
    parser.add_argument(
        "--no-sync",
        action="store_true",
        help="只抓取落盘，不调用同步接口",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="有界面模式（默认行为，保留兼容）",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="无界面模式（不推荐：遇到 CF 需人工验证时无法处理）",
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
    parser.add_argument(
        "--cf-cooldown",
        type=float,
        default=DEFAULT_CF_COOLDOWN_SEC,
        help=f"Cloudflare 挑战后的冷却秒数（重试时按次数递增），默认 {DEFAULT_CF_COOLDOWN_SEC}",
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
        headless=args.headless and not args.headed,
        fund_gap_sec=args.fund_gap,
        page_retries=args.retries,
        nav_retries=args.nav_retries,
        cf_cooldown_sec=args.cf_cooldown,
    )
    sys.exit(exit_code)


if __name__ == "__main__":
    main()

"""统一日志配置：控制台 + 按天落盘的文件日志。

每次运行都记入当天日志 output/logs/huatai_fund_YYYY-MM-DD.log（同一天多次运行追加到同一文件），
并在每次运行开始时写一条运行分隔线。文件名按日志时间动态确定，长驻进程跨午夜后
会自动切换到新一天的日志文件。超过保留天数的旧日志在初始化时清理。

output/ 在 docker-compose.yml 中挂为卷，容器重建后日志仍保留在宿主机。

环境变量（可选）：
  LOG_DIR            - 日志目录，默认 <项目根>/output/logs
  LOG_LEVEL          - 日志级别，默认 INFO
  LOG_RETENTION_DAYS - 保留天数，默认 30
"""

from __future__ import annotations

import logging
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOG_DIR = PROJECT_ROOT / "output" / "logs"
DEFAULT_RETENTION_DAYS = 30
LOG_FILE_PREFIX = "huatai_fund"

_LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
_LOG_FILE_RE = re.compile(rf"^{LOG_FILE_PREFIX}_(\d{{4}}-\d{{2}}-\d{{2}})\.log$")

# Windows 控制台可能是 GBK，中文日志写不进去时降级处理，避免抛异常
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # pragma: no cover - 极端环境忽略
            pass


class _DailyFileHandler(logging.Handler):
    """按每条日志的时间写入当天文件 huatai_fund_YYYY-MM-DD.log，同一天追加。"""

    def __init__(self, log_dir: Path) -> None:
        super().__init__()
        self._log_dir = log_dir
        self._current_day = ""
        self._stream = None

    def _day_path(self, day: str) -> Path:
        return self._log_dir / f"{LOG_FILE_PREFIX}_{day}.log"

    def emit(self, record: logging.LogRecord) -> None:
        try:
            day = datetime.fromtimestamp(record.created).strftime("%Y-%m-%d")
            if day != self._current_day:
                self._close_stream()
                self._log_dir.mkdir(parents=True, exist_ok=True)
                self._stream = open(self._day_path(day), "a", encoding="utf-8")
                self._current_day = day
            self._stream.write(self.format(record) + "\n")
            self._stream.flush()
        except Exception:
            self.handleError(record)

    def _close_stream(self) -> None:
        if self._stream is not None:
            try:
                self._stream.close()
            finally:
                self._stream = None

    def close(self) -> None:
        self._close_stream()
        super().close()


def _cleanup_old_logs(log_dir: Path, retention: int) -> None:
    """删除超过保留天数的 huatai_fund_YYYY-MM-DD.log，其他文件不动。"""
    cutoff = (datetime.now() - timedelta(days=retention)).strftime("%Y-%m-%d")
    try:
        for path in log_dir.glob(f"{LOG_FILE_PREFIX}_*.log"):
            m = _LOG_FILE_RE.match(path.name)
            if m and m.group(1) < cutoff:
                path.unlink()
    except OSError as exc:
        logging.getLogger(__name__).warning("清理旧日志失败 %s: %s", log_dir, exc)


def setup_logging() -> Path | None:
    """初始化根 logger：控制台 + 当天文件。幂等，重复调用不会重复挂 handler。"""
    root = logging.getLogger()
    if any(getattr(h, "_huatai_daily_log", False) for h in root.handlers):
        return None

    level_name = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    root.setLevel(level)

    formatter = logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT)

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    root.addHandler(console)

    log_dir = Path(os.environ.get("LOG_DIR", "").strip() or DEFAULT_LOG_DIR)
    try:
        retention = max(1, int(os.environ.get("LOG_RETENTION_DAYS", str(DEFAULT_RETENTION_DAYS))))
    except ValueError:
        retention = DEFAULT_RETENTION_DAYS

    log_file: Path | None = None
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        _cleanup_old_logs(log_dir, retention)
        file_handler = _DailyFileHandler(log_dir)
        file_handler.setFormatter(formatter)
        file_handler._huatai_daily_log = True  # type: ignore[attr-defined]
        root.addHandler(file_handler)
        log_file = file_handler._day_path(datetime.now().strftime("%Y-%m-%d"))
    except OSError as exc:  # 目录不可写时不阻断主流程
        root.warning("无法写入每日日志文件 %s: %s", log_dir, exc)

    root.info(
        "===== 运行开始 %s pid=%d =====",
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        os.getpid(),
    )
    return log_file

import re
import time
import traceback
from pathlib import Path
from typing import Any, Dict


# 分级日志：同一事件可给文件和控制台不同文案，控制台只显示精简版
class ScriptLogger:
    # 级别数值：低于当前 level_value 的日志直接丢弃
    LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40, "OFF": 100}
    # 敏感字段名：命中则值整体替换为 ***
    SENSITIVE = re.compile(r"(pass(word)?|pwd|token|secret|authorization|cookie)", re.I)
    # 手机号字段名：命中则只保留前 3 位和后 4 位
    PHONE = re.compile(r"(phone|mobile|tel)", re.I)

    def __init__(self, path: Path = None, level: str = "INFO", echo: bool = True):
        """path 为空则只输出到控制台；目录不存在会自动创建。"""
        self.level_value = self.LEVELS.get(str(level or "INFO").upper(), 20)
        self.echo = echo
        self.path = Path(path) if path else None
        self._handle = None
        if self.path:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._handle = self.path.open("a", encoding="utf-8", buffering=1)
            except Exception:
                self._handle = None

    def _stamp(self) -> str:
        return f"{time.strftime('%Y-%m-%d %H:%M:%S')}.{int(time.time() * 1000) % 1000:03d}"

    def _write(self, level: str, message: str, console=None):
        """统一出口：先按级别过滤，再写文件、打印控制台。"""
        if self.LEVELS.get(level, 20) < self.level_value:
            return
        if self._handle:
            try:
                self._handle.write(f"{self._stamp()} {level:<5} {message}\n")
            except Exception:
                pass
        if self.echo and console is not False:
            print(console if console is not None else message)

    def debug(self, message: str, console=None):
        self._write("DEBUG", message, console)

    def info(self, message: str, console=None):
        self._write("INFO", message, console)

    def warn(self, message: str, console=None):
        self._write("WARN", message, console)

    def error(self, message: str, console=None):
        self._write("ERROR", message, console)

    def exception(self, message: str = ""):
        """仅 ERROR 级别以上把 traceback 写入文件，控制台不打印堆栈。"""
        if not self._handle or self.LEVELS["ERROR"] < self.level_value:
            return
        try:
            self._handle.write(f"{self._stamp()} ERROR {message}\n{traceback.format_exc()}\n")
        except Exception:
            pass

    def close(self):
        """flush + close，避免进程退出时丢掉最后几行日志。"""
        if self._handle:
            try:
                self._handle.flush()
                self._handle.close()
            except Exception:
                pass
            self._handle = None


def mask_args(value: Any, key: str = ""):
    """日志脱敏：按字段名判断，密码类整体打码，手机号保留前 3 后 4 位。"""
    if isinstance(value, dict):
        masked: Dict[str, Any] = {}
        for item_key, item_value in value.items():
            masked[item_key] = mask_args(item_value, str(item_key))
        target = str(masked.get("target") or masked.get("selector") or "")
        if ScriptLogger.SENSITIVE.search(target):
            for secret_key in ("value", "text", "files"):
                if isinstance(masked.get(secret_key), str):
                    masked[secret_key] = "***"
        elif ScriptLogger.PHONE.search(target):
            for phone_key in ("value", "text"):
                phone_value = masked.get(phone_key)
                if isinstance(phone_value, str) and len(phone_value) >= 7:
                    masked[phone_key] = (
                        f"{phone_value[:3]}{'*' * (len(phone_value) - 7)}{phone_value[-4:]}"
                    )
        return masked
    if isinstance(value, list):
        return [mask_args(item, key) for item in value]
    if isinstance(value, str) and value:
        if ScriptLogger.SENSITIVE.search(key):
            return "***"
        if ScriptLogger.PHONE.search(key) and len(value) >= 7:
            return f"{value[:3]}{'*' * (len(value) - 7)}{value[-4:]}"
    return value
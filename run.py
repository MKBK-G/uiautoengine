import argparse
import sys
from pathlib import Path

from engine import KeywordRunner


def main() -> int:
    """解析命令行参数并执行脚本，返回进程退出码。"""
    parser = argparse.ArgumentParser(description="Playwright 关键字脚本执行器")
    # 位置参数：脚本路径，省略时执行默认的登录用例
    parser.add_argument("script", nargs="?", default="scripts/login.json", help="关键字脚本 JSON 路径")
    parser.add_argument("--headed", action="store_true", help="有头模式运行，便于观察")
    parser.add_argument("--browser", choices=["chromium", "firefox", "webkit"], help="覆盖脚本中的浏览器")
    parser.add_argument("--slow-mo", type=int, default=0, help="每步操作放慢的毫秒数")
    parser.add_argument("--timeout", type=int, help="覆盖默认超时（毫秒）")
    parser.add_argument("--channel", choices=["chrome", "msedge"], help="复用本机已安装的浏览器")
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARN", "ERROR", "OFF"],
        help="日志级别，DEBUG 会记录原始参数",
    )
    parser.add_argument("--log-dir", help="日志输出目录，默认 output/logs")
    args = parser.parse_args()

    # 命令行参数优先于脚本内配置，最终由引擎内部合并
    runner = KeywordRunner(
        Path(args.script),
        headed=args.headed,
        browser=args.browser,
        slow_mo=args.slow_mo,
        timeout=args.timeout,
        channel=args.channel,
        log_level=args.log_level,
        log_dir=args.log_dir,
    )
    return runner.run()


if __name__ == "__main__":
    sys.exit(main())
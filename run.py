import argparse
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent


def main() -> int:
    """解析命令行参数并转交 pytest 执行，返回 pytest 退出码。"""
    parser = argparse.ArgumentParser(description="基于 pytest 的 Playwright 关键字脚本执行器")
    # 位置参数：脚本路径，省略时执行 scripts 目录下的全部用例
    parser.add_argument("script", nargs="?", help="只执行指定脚本，如 scripts/login.json；省略则执行全部")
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
    parser.add_argument("--reuse-browser", action="store_true", help="整个会话复用同一个浏览器进程")
    parser.add_argument("--include-manual", action="store_true", help="连同 manual 标记的脚本一起执行")
    parser.add_argument("--report", help="额外生成 JUnit XML 报告，如 output/junit.xml")
    args, extra = parser.parse_known_args()

    # 脚本路径只用于校验与用例筛选，实际执行由 pytest 收集
    pytest_args = [str(ROOT / "tests"), f"--rootdir={ROOT}"]
    if args.script:
        script_path = Path(args.script)
        if not script_path.is_absolute():
            script_path = ROOT / script_path
        if not script_path.exists():
            parser.error(f"脚本不存在: {script_path}")
        pytest_args += ["-k", script_path.stem]

    if args.headed:
        pytest_args.append("--kw-headed")
    if args.browser:
        pytest_args += ["--kw-browser", args.browser]
    if args.slow_mo:
        pytest_args += ["--kw-slow-mo", str(args.slow_mo)]
    if args.timeout:
        pytest_args += ["--kw-timeout", str(args.timeout)]
    if args.channel:
        pytest_args += ["--kw-channel", args.channel]
    pytest_args += ["--kw-log-level", args.log_level]
    if args.log_dir:
        pytest_args += ["--kw-log-dir", args.log_dir]
    if args.reuse_browser:
        pytest_args.append("--kw-reuse-browser")
    if args.include_manual:
        pytest_args.append("--kw-include-manual")
    if args.report:
        pytest_args += ["--junitxml", args.report]
    # 透传其余 pytest 原生参数，如 -k / -x / -q / --maxfail
    pytest_args += extra

    return int(pytest.main(pytest_args))


if __name__ == "__main__":
    sys.exit(main())
"""pytest 入口配置：注册运行参数、注入浏览器会话与关键字执行器、自动收集脚本。

命令行参数统一加 kw 前缀，避免与 pytest 内置参数（如 --log-level）冲突：
    pytest --kw-headed --kw-browser chromium --kw-reuse-browser
"""

import json
from pathlib import Path

import pytest

from engine import BrowserSession, KeywordRunner

ROOT = Path(__file__).resolve().parent
DEFAULT_SCRIPTS_DIR = ROOT / "scripts"


def pytest_addoption(parser):
    """注册关键字框架的运行参数，取值最终由 kw_options fixture 汇总。"""
    group = parser.getgroup("keyword", "关键字脚本执行")
    group.addoption("--kw-headed", action="store_true", default=False, dest="kw_headed", help="有头模式运行，便于观察")
    group.addoption(
        "--kw-browser",
        choices=["chromium", "firefox", "webkit"],
        default=None,
        dest="kw_browser",
        help="覆盖脚本中的浏览器",
    )
    group.addoption("--kw-slow-mo", type=int, default=0, dest="kw_slow_mo", help="每步操作放慢的毫秒数")
    group.addoption("--kw-timeout", type=int, default=None, dest="kw_timeout", help="覆盖默认超时（毫秒）")
    group.addoption(
        "--kw-channel",
        choices=["chrome", "msedge"],
        default=None,
        dest="kw_channel",
        help="复用本机已安装的浏览器",
    )
    group.addoption(
        "--kw-log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARN", "ERROR", "OFF"],
        dest="kw_log_level",
        help="日志级别，DEBUG 会记录原始参数",
    )
    group.addoption("--kw-log-dir", default=None, dest="kw_log_dir", help="日志输出目录，默认 output/logs")
    group.addoption(
        "--kw-scripts-dir",
        default=str(DEFAULT_SCRIPTS_DIR),
        dest="kw_scripts_dir",
        help="关键字脚本目录，默认 scripts",
    )
    group.addoption(
        "--kw-reuse-browser",
        action="store_true",
        default=False,
        dest="kw_reuse_browser",
        help="整个会话复用同一个浏览器进程，加快多脚本执行",
    )
    group.addoption(
        "--kw-include-manual",
        action="store_true",
        default=False,
        dest="kw_include_manual",
        help="连同脚本内标记 manual=true 的用例一起执行",
    )


def pytest_generate_tests(metafunc):
    """把 scripts 目录下的关键字脚本参数化成一个用例，脚本名即 pytest 用例 id。"""
    if "kw_script" not in metafunc.fixturenames:
        return
    scripts_dir = Path(metafunc.config.getoption("kw_scripts_dir")).resolve()
    include_manual = metafunc.config.getoption("kw_include_manual")
    params = []
    for path, data in discover_scripts(scripts_dir):
        marks = []
        if data.get("manual") and not include_manual:
            reason = data.get("manualReason") or "脚本标记为 manual，需 --kw-include-manual 才执行"
            marks.append(pytest.mark.skip(reason=reason))
        if data.get("enabled") is False:
            marks.append(pytest.mark.skip(reason="脚本内 enabled=false"))
        params.append(pytest.param(path, id=path.stem, marks=marks))
    metafunc.parametrize("kw_script", params)


def discover_scripts(scripts_dir: Path):
    """扫描脚本目录：排除本地变量文件（*.local.json）与没有 steps 的 JSON。"""
    items = []
    for path in sorted(scripts_dir.glob("*.json")):
        if path.name.endswith(".local.json"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            pytest.exit(f"关键字脚本解析失败: {path} -> {exc}", returncode=4)
        if isinstance(data, dict) and isinstance(data.get("steps"), list):
            items.append((path, data))
    return items


@pytest.fixture(scope="session")
def kw_options(pytestconfig):
    """汇总命令行参数，供执行器与会话 fixture 共用。"""
    return {
        "headed": pytestconfig.getoption("kw_headed"),
        "browser": pytestconfig.getoption("kw_browser"),
        "slow_mo": pytestconfig.getoption("kw_slow_mo"),
        "timeout": pytestconfig.getoption("kw_timeout"),
        "channel": pytestconfig.getoption("kw_channel"),
        "log_level": pytestconfig.getoption("kw_log_level"),
        "log_dir": pytestconfig.getoption("kw_log_dir"),
        "reuse_browser": pytestconfig.getoption("kw_reuse_browser"),
    }


@pytest.fixture(scope="session")
def kw_session(kw_options):
    """会话级浏览器：仅在 --kw-reuse-browser 时创建，用例之间共享同一个浏览器进程。"""
    if not kw_options["reuse_browser"]:
        yield None
        return
    session = BrowserSession(
        browser_name=kw_options["browser"] or "chromium",
        headless=not kw_options["headed"],
        slow_mo=kw_options["slow_mo"],
        channel=kw_options["channel"],
    )
    yield session
    session.stop()


@pytest.fixture
def kw_runner(kw_options, kw_session):
    """用例级执行器工厂：按脚本路径构造 KeywordRunner，用例结束统一释放资源。"""
    created = []

    def build(script_path):
        runner = KeywordRunner(
            script_path,
            headed=kw_options["headed"],
            browser=kw_options["browser"],
            slow_mo=kw_options["slow_mo"],
            timeout=kw_options["timeout"],
            channel=kw_options["channel"],
            log_level=kw_options["log_level"],
            log_dir=kw_options["log_dir"],
            session=kw_session,
        )
        created.append(runner)
        return runner

    yield build
    for runner in created:
        runner.stop()
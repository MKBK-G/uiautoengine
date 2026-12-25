"""
关键字执行引擎：把 JSON 脚本翻译成 Playwright 浏览器动作。

分层职责划分（改代码前先确认自己改的是哪一层）：
    1. 用例层 tests/ + conftest.py —— pytest 收集脚本、注入配置、汇总报告
    2. 脚本层 scripts/*.json       —— 业务步骤、测试数据、断言条件
    3. 选择器层 selectors/*.json   —— 元素定位，一个页面一个文件
    4. 引擎层 本文件                —— 只封装浏览器原生能力，不出现业务名词

新增业务用例通常不需要改本文件：定位进 selectors，流程进 scripts，
再由 pytest 自动收集执行。只有出现 Playwright 原生动作缺口时，
才往 KEYWORDS 里补一个能力型关键字。
"""

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from playwright.sync_api import expect, sync_playwright

from log.logger import ScriptLogger, mask_args

# 变量占位符，形如 ${phone}，在每步执行前递归替换为真实值
VAR_PATTERN = re.compile(r"\$\{(\w+)\}")
# navigate 允许的 URL 协议白名单。除常规 http(s) 外也放行 data:/file:/about:/blob:，
# 便于用内联页面做控件自测，不必依赖真实站点
URL_SCHEMES = ("http://", "https://", "data:", "file:", "about:", "blob:")


@dataclass
class RunSummary:
    """一次脚本执行的结果快照，供 pytest 断言与报告使用。"""

    name: str
    script_path: Path
    steps_total: int
    steps_passed: int
    elapsed: float
    log_path: Optional[Path] = None
    artifacts: List[Path] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.steps_passed == self.steps_total

    def line(self) -> str:
        return f"{self.name}: {self.steps_passed}/{self.steps_total} 步通过，耗时 {self.elapsed:.2f}s"


class StepFailure(AssertionError):
    """脚本步骤失败。继承 AssertionError，pytest 会按断言失败而非内部错误展示。"""

    def __init__(self, summary_line: str, index: int, keyword: str, description: str, detail: str, artifacts=None):
        self.index = index
        self.keyword = keyword
        self.description = description
        self.detail = detail
        self.artifacts = list(artifacts or [])
        message = f"{summary_line} | 失败步骤 [{index:02d}] {keyword} {description}".rstrip()
        message += f"\n原因: {detail}"
        if self.artifacts:
            message += "\n失败现场: " + " , ".join(str(item) for item in self.artifacts)
        super().__init__(message)


class BrowserSession:
    """跨用例复用的浏览器进程，对应 pytest 会话级 fixture。

    浏览器只启动一次，每个用例各自新建上下文与页面，既省启动开销又保持用例隔离。
    """

    def __init__(self, browser_name: str = "chromium", headless: bool = True, slow_mo: int = 0, channel: str = None):
        self.browser_name = browser_name
        self.headless = headless
        self.slow_mo = slow_mo
        self.channel = channel
        self.playwright = None
        self.browser = None

    def start(self):
        """惰性启动 Playwright 与浏览器，重复调用返回同一个浏览器实例。"""
        if self.playwright is None:
            self.playwright = sync_playwright().start()
        if self.browser is None:
            launcher = getattr(self.playwright, self.browser_name)
            options: Dict[str, Any] = {"headless": self.headless, "slow_mo": self.slow_mo}
            if self.channel:
                options["channel"] = self.channel
            self.browser = launcher.launch(**options)
        return self.browser

    def stop(self):
        """关闭浏览器并停止 Playwright，重复调用无副作用。"""
        if self.browser is not None:
            try:
                self.browser.close()
            except Exception:
                pass
            self.browser = None
        if self.playwright is not None:
            try:
                self.playwright.stop()
            except Exception:
                pass
            self.playwright = None

    def __repr__(self) -> str:
        return f"BrowserSession({self.browser_name}, channel={self.channel or '无'}, headless={self.headless})"



class KeywordRunner:
    # 关键字映射表：脚本里的 keyword -> 本类方法名
    # 这里只放「能力型」关键字，即 Playwright 原生浏览器动作，数量可穷举，不随业务增长。
    # 业务断言不要新增方法，改在脚本层用 assertAny 表达条件组合。
    KEYWORDS: Dict[str, str] = {
        "openBrowser": "kw_open_browser",
        "closeBrowser": "kw_close_browser",
        "navigate": "kw_navigate",
        "click": "kw_click",
        "dblclick": "kw_dblclick",
        "hover": "kw_hover",
        "fill": "kw_fill",
        "type": "kw_type",
        "press": "kw_press",
        "check": "kw_check",
        "uncheck": "kw_uncheck",
        "select": "kw_select",
        "upload": "kw_upload",
        "scroll": "kw_scroll",
        "waitFor": "kw_wait_for",
        "waitForResponse": "kw_wait_for_response",
        "waitForIdle": "kw_wait_for_idle",
        "readText": "kw_read_text",
        "assertVisible": "kw_assert_visible",
        "assertText": "kw_assert_text",
        "assertUrl": "kw_assert_url",
        "assertAny": "kw_assert_any",
        "screenshot": "kw_screenshot",
        "sleep": "kw_sleep",
    }

    def __init__(
        self,
        script_path,
        headed: bool = False,
        browser: str = None,
        slow_mo: int = 0,
        timeout: int = None,
        channel: str = None,
        log_level: str = "INFO",
        log_dir=None,
        session: "BrowserSession" = None,
    ):
        # 执行参数：命令行传入的覆盖项，优先级高于脚本内的同名配置
        self.script_path = Path(script_path).resolve()
        self.force_headed = headed
        self.browser_override = browser
        self.slow_mo = slow_mo
        self.timeout_override = timeout
        self.channel = channel
        # 共享浏览器会话：pytest 会话级 fixture 注入后，浏览器进程跨用例复用
        self.session = session

        # 运行时数据：脚本内容、选择器库、变量池（readText / waitForResponse 可写入）
        self.script: Dict[str, Any] = {}
        self.selectors: Dict[str, Any] = {}
        self.variables: Dict[str, Any] = {}

        # 产物目录：截图、失败现场、运行日志统一落在脚本所在项目的 output 下
        self.output_dir = self.script_path.parent.parent / "output"
        base_dir = Path(log_dir) if log_dir else self.output_dir / "logs"
        log_path = base_dir / f"run-{self.script_path.stem}-{time.strftime('%Y%m%d-%H%M%S')}.log"
        self.logger = ScriptLogger(log_path, level=log_level)
        self._last_url = None
        self.playwright = None
        self.browser = None
        self.context = None
        self.page = None
        # 失败现场产物路径，pytest 报告里回显给用户
        self.last_artifacts: List[Path] = []

        # 浏览器默认配置，可被脚本顶层字段或 openBrowser 步骤覆盖
        self.browser_name = "chromium"
        self.headless = True
        self.default_timeout = 15000
        self.viewport = None
        self.ignore_https_errors = True

        # 响应滚动日志：页面创建时就挂监听，先记录再查表。
        # 这样「点击后立刻跳转、响应瞬间即逝」的接口也能被 waitForResponse 抓到
        self.response_log: List[Dict[str, Any]] = []
        self._response_log_attached = False

    def run(self) -> int:
        """执行整条脚本，返回 0 表示全部通过，1 表示存在失败步骤（兼容命令行入口）。"""
        try:
            self.execute()
        except Exception as exc:
            self.logger.error(f"执行未通过: {type(exc).__name__}: {exc}")
            return 1
        return 0

    def execute(self, keep_session: bool = False) -> RunSummary:
        """执行整条脚本并返回执行摘要；任一步骤失败抛出 StepFailure 交给 pytest 判定。"""
        started_at = time.perf_counter()
        self.last_artifacts = []
        try:
            # 读脚本失败属于配置错误，直接抛出，不必启动浏览器
            self.script = json.loads(self.script_path.read_text(encoding="utf-8"))
        except Exception as exc:
            self.logger.error(f"脚本读取失败: {self.script_path} -> {exc}")
            self.logger.close()
            raise

        # 变量池来自脚本顶层 variables，步骤参数里用 ${name} 引用
        self.variables = dict(self.script.get("variables") or {})
        # 账号密码等敏感数据放 variablesFile 指向的本地文件，该文件不进版本库
        variables_file = self.script.get("variablesFile")
        if variables_file:
            extra = self._load_variables_file(variables_file)
            if extra is None:
                self.logger.close()
                raise ValueError(f"变量文件不可用: {variables_file}")
            self.variables.update(extra)
        # 选择器文件路径相对脚本自身目录解析，不受启动时工作目录影响
        selectors_file = self.script.get("selectors")
        if selectors_file:
            selectors_path = (self.script_path.parent / selectors_file).resolve()
            try:
                self.selectors = json.loads(selectors_path.read_text(encoding="utf-8"))
            except Exception as exc:
                self.logger.error(f"选择器文件读取失败: {selectors_path} -> {exc}")
                self.logger.close()
                raise

        # 配置优先级：命令行覆盖 > 脚本顶层字段 > 内置默认值
        self.browser_name = self.browser_override or self.script.get("browser") or "chromium"
        self.channel = self.channel or self.script.get("channel")
        self.headless = not self.force_headed
        self.default_timeout = self.timeout_override or self.script.get("defaultTimeout") or 15000
        # 共享会话模式下浏览器只启动一次，配置以会话为准，脚本内的覆盖不再生效
        if self.session is not None:
            self.browser_name = self.session.browser_name
            self.channel = self.session.channel
            self.headless = self.session.headless

        steps = self.script.get("steps") or []
        name = self.script.get("name") or self.script_path.name
        self.logger.info(
            f"开始执行: 名称={name} 脚本={self.script_path} 浏览器={self.browser_name} "
            f"channel={self.channel or '无'} 无头={self.headless} 默认超时={self.default_timeout}ms "
            f"步骤数={len(steps)} 选择器={selectors_file or '无'}",
            console=f"=== 执行脚本: {name} ===",
        )
        self.logger.debug(f"变量: {json.dumps(mask_args(self.variables), ensure_ascii=False)}")
        self.logger.debug(f"选择器项: {len(self.selectors)} 条 {sorted(self.selectors)}")

        passed = 0
        current = 0
        keyword = ""
        description = ""
        elapsed = 0.0
        try:
            self._start_playwright()
            # 逐步骤执行，序号从 1 开始，与日志里的 [01] 对应
            for index, step in enumerate(steps, 1):
                current = index
                keyword = step.get("keyword") or ""
                description = step.get("description") or ""
                self._run_step(index, step)
                passed += 1
            elapsed = time.perf_counter() - started_at
            self.logger.info(
                f"执行结束: 共 {len(steps)} 步，通过 {passed}，失败 0，未执行 0，耗时 {elapsed:.2f}s，日志 {self.logger.path}",
                console=f"=== 执行完成: 共 {len(steps)} 步，全部通过 ===",
            )
        except Exception as exc:
            # 失败现场：异常堆栈 + 当前地址 + 截图 + 页面快照，便于事后定位
            elapsed = time.perf_counter() - started_at
            self.logger.error(f"[{current:02d}] 执行失败: {type(exc).__name__}: {exc}")
            self.logger.exception(f"[{current:02d}] 异常堆栈")
            if self.page:
                self.logger.error(f"     当前页面地址: {self.page.url}")
            self._dump_failure(f"step-{current}")
            self.logger.error(
                f"执行结束: 共 {len(steps)} 步，通过 {passed}，失败 1，未执行 {len(steps) - passed - 1}，"
                f"耗时 {elapsed:.2f}s，日志 {self.logger.path}"
            )
            raise StepFailure(
                f"{name} 共 {len(steps)} 步，通过 {passed}",
                current,
                keyword,
                description,
                f"{type(exc).__name__}: {exc}",
                self.last_artifacts,
            ) from exc
        finally:
            # keep_session 或注入共享会话时只释放页面上下文，浏览器留给后续用例
            if keep_session or self.session is not None:
                self._reset_session()
            else:
                self.stop()
            self.logger.close()

        return RunSummary(
            name=name,
            script_path=self.script_path,
            steps_total=len(steps),
            steps_passed=passed,
            elapsed=elapsed,
            log_path=self.logger.path,
            artifacts=list(self.last_artifacts),
        )

    def _load_variables_file(self, name: str):
        """读取外部变量文件并合并进变量池；文件缺失仅告警，交给脚本内默认值兜底。"""
        path = (self.script_path.parent / name).resolve()
        if not path.exists():
            self.logger.warn(f"变量文件不存在，跳过合并: {path}")
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            self.logger.error(f"变量文件读取失败: {path} -> {exc}")
            return None
        if not isinstance(data, dict):
            self.logger.error(f"变量文件必须是 JSON 对象: {path}")
            return None
        self.logger.debug(f"变量文件已合并: {path} 字段={sorted(data)}")
        return data

    def _start_playwright(self):
        """惰性启动 Playwright，重复调用无副作用；共享会话下直接借用会话的实例。"""
        if self.session is not None:
            self.playwright = self.session.playwright
            return
        if self.playwright is None:
            self.playwright = sync_playwright().start()

    def _reset_session(self):
        """只释放页面与上下文，保留浏览器进程，供下一个用例复用。"""
        for resource in (self.context,):
            try:
                if resource:
                    resource.close()
            except Exception:
                pass
        self.context = None
        self.page = None
        self.response_log = []
        self._response_log_attached = False

    def stop(self):
        """释放浏览器资源并清空状态，保证不残留进程、脚本可重复执行。"""
        self._reset_session()
        if self.session is not None:
            self.browser = None
            self.playwright = None
            self.logger.debug("共享会话模式，浏览器进程保留")
            return
        try:
            if self.browser:
                self.browser.close()
        except Exception:
            pass
        self.logger.debug("浏览器资源已释放")
        self.browser = None
        if self.playwright is not None:
            try:
                self.playwright.stop()
            except Exception:
                pass
            self.playwright = None

    def _ensure_page(self):
        """确保 page 可用：浏览器 / 上下文 / 页面按需创建，已存在则直接复用。"""
        if self.page is not None:
            return
        self._start_playwright()
        if self.browser is None:
            if self.session is not None:
                # 共享会话模式：浏览器由会话统一启动，用例只新建上下文
                self.browser = self.session.start()
                self.logger.debug(f"复用会话浏览器: {self.session}")
            else:
                launcher = getattr(self.playwright, self.browser_name)
                launch_options: Dict[str, Any] = {"headless": self.headless, "slow_mo": self.slow_mo}
                if self.channel:
                    launch_options["channel"] = self.channel
                self.logger.debug(
                    f"启动浏览器: {self.browser_name} 配置={json.dumps(launch_options, ensure_ascii=False)}"
                )
                self.browser = launcher.launch(**launch_options)
        if self.context is None:
            options: Dict[str, Any] = {"ignore_https_errors": self.ignore_https_errors}
            if self.viewport:
                options["viewport"] = self.viewport
            self.logger.debug(f"新建上下文: {json.dumps(options, ensure_ascii=False)}")
            self.context = self.browser.new_context(**options)
        self.page = self.context.new_page()
        self.page.set_default_timeout(self.default_timeout)
        # 必须在页面创建后立刻挂监听，否则会漏掉最早发生的请求
        self._attach_response_log()
        self.logger.debug(f"新建页面: 默认超时={self.default_timeout}ms")

    def _attach_response_log(self):
        """挂载响应监听：每个响应 / 失败请求都写入滚动日志，供 waitForResponse 事后查表。"""
        if self.page is None or self._response_log_attached:
            return

        def on_response(response):
            try:
                self.response_log.append(
                    {
                        "url": response.url,
                        "status": response.status,
                        "method": response.request.method,
                        "resource": response.request.resource_type,
                        "time": time.time(),
                        "failed": False,
                    }
                )
                self._trim_response_log()
            except Exception:
                pass

        def on_request_failed(request):
            try:
                self.response_log.append(
                    {
                        "url": request.url,
                        "status": 0,
                        "method": request.method,
                        "resource": request.resource_type,
                        "time": time.time(),
                        "failed": True,
                        "error": request.failure or "",
                    }
                )
                self._trim_response_log()
            except Exception:
                pass

        self.page.on("response", on_response)
        self.page.on("requestfailed", on_request_failed)
        self._response_log_attached = True

    def _trim_response_log(self):
        """日志上限 500 条，超出后丢弃最旧的 200 条，避免长脚本内存持续增长。"""
        if len(self.response_log) > 500:
            del self.response_log[:200]

    def _run_step(self, index: int, step: Dict[str, Any]):
        """单步流程：查关键字 -> 替换变量 -> 记日志 -> 参数校验 -> 执行 -> 记耗时与地址变化。"""
        keyword = step.get("keyword")
        handler_name = self.KEYWORDS.get(keyword)
        handler = getattr(self, handler_name, None) if handler_name else None
        if handler is None:
            # 关键字拼错时立即报错，避免静默跳过导致用例假通过
            raise ValueError(f"未知关键字: {keyword}")

        args = self.substitute(step.get("args") or {})
        description = step.get("description") or ""
        self.logger.info(
            f"[{index:02d}] {keyword} {description} | args={json.dumps(mask_args(args), ensure_ascii=False)}",
            console=f"[{index:02d}] {keyword} {description}".rstrip(),
        )
        self.logger.debug(
            f"[{index:02d}] 关键字={keyword} 参数字段={sorted(args)} 超时={args.get('timeout', '默认')}"
        )

        # 校验放在执行前：非法参数（如带反引号的 URL）秒级失败，不用等满超时
        self._validate_args(args, index)
        started = time.perf_counter()
        handler(args)
        cost = time.perf_counter() - started
        self.logger.info(
            f"[{index:02d}] 通过 {keyword} 耗时 {cost:.2f}s",
            console=f"     通过 ({cost:.2f}s)",
        )
        self._log_url_change(index)

    def _log_url_change(self, index: int):
        """地址变化时补一行日志，便于从日志看出跳转发生在哪一步。"""
        if not self.page:
            return
        try:
            url = self.page.url
        except Exception:
            return
        if url == self._last_url:
            return
        previous = self._last_url or "起始"
        self._last_url = url
        self.logger.info(f"[{index:02d}] 地址变化: {previous} -> {url}", console=f"     地址: {url}")

    def _validate_args(self, args: Dict[str, Any], index: int):
        """执行前拦截明显写错的参数，最常见的是从 Markdown 复制带进来的反引号。"""
        issues: List[str] = []
        url = args.get("url")
        if isinstance(url, str):
            issues.extend(self._check_url(url))
        for key in ("url", "value", "text"):
            value = args.get(key)
            if isinstance(value, str) and "`" in value:
                issues.append(f"参数 {key} 含有反引号，疑似从 Markdown 复制带入: {value!r}")
        files = args.get("files")
        if isinstance(files, str):
            files = [files]
        for item in files or []:
            if isinstance(item, str) and "`" in item:
                issues.append(f"参数 files 含有反引号，疑似从 Markdown 复制带入: {item!r}")
        if issues:
            raise ValueError("第 " + str(index) + " 步参数校验未通过: " + "；".join(issues))

    def _check_url(self, url: str) -> List[str]:
        """URL 合法性检查：空白字符、反引号、协议前缀。返回问题列表，空列表即通过。"""
        problems: List[str] = []
        if url != url.strip():
            problems.append(f"URL 前后存在空白字符: {url!r}")
        if any(ch in url for ch in (" ", "\t", "\n", "\r")):
            problems.append(f"URL 中间存在空白字符: {url!r}")
        if "`" in url:
            problems.append(f"URL 含有反引号，疑似从 Markdown 复制带入: {url!r}")
        if not url.lower().startswith(URL_SCHEMES):
            problems.append(f"URL 必须以 http:// 或 https:// 等协议开头: {url!r}")
        return problems

    def substitute(self, value):
        """递归替换 ${变量}：支持嵌套 dict / list；变量未定义直接报错，而不是留空。"""
        if isinstance(value, dict):
            return {k: self.substitute(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.substitute(v) for v in value]
        if isinstance(value, str):
            def replace(match):
                key = match.group(1)
                if key not in self.variables:
                    raise KeyError(f"变量 '{key}' 未定义")
                return str(self.variables[key])

            return VAR_PATTERN.sub(replace, value)
        return value

    def resolve(self, args: Dict[str, Any]):
        """解析定位器：优先用选择器库里的 target，其次用步骤内联的 selector。"""
        self._ensure_page()
        target = args.get("target")
        if target:
            spec = self.selectors.get(target)
            if spec is None:
                raise KeyError(f"选择器 '{target}' 未在 selectors 文件中定义")
            return self.build_locator(spec)
        if args.get("selector"):
            return self.page.locator(args["selector"])
        raise ValueError("步骤缺少 target 或 selector")

    def build_locator(self, spec: Dict[str, Any]):
        """按选择器库的 by 字段构造定位器，对应 Playwright 的各类 get_by_* 能力。"""
        by = spec.get("by", "css")
        exact = spec.get("exact", False)

        if by == "css":
            return self.page.locator(spec["selector"])
        if by == "xpath":
            return self.page.locator(f"xpath={spec['selector']}")
        if by == "placeholder":
            return self.page.get_by_placeholder(spec["text"], exact=exact)
        if by == "text":
            return self.page.get_by_text(spec["text"], exact=exact)
        if by == "label":
            return self.page.get_by_label(spec["text"], exact=exact)
        if by == "testid":
            return self.page.get_by_test_id(spec["text"])
        if by == "alttext":
            return self.page.get_by_alt_text(spec["text"], exact=exact)
        if by == "title":
            return self.page.get_by_title(spec["text"], exact=exact)
        if by == "role":
            name = spec.get("name")
            if name is not None and spec.get("regex"):
                name = re.compile(name)
            return self.page.get_by_role(spec["role"], name=name, exact=exact)
        raise ValueError(f"不支持的选择器类型: {by}")

    def kw_open_browser(self, args: Dict[str, Any]):
        """设置浏览器参数并确保页面已创建；参数可覆盖脚本顶层配置。"""
        if args.get("browser"):
            self.browser_name = args["browser"]
        if args.get("channel"):
            self.channel = args["channel"]
        if "headless" in args:
            self.headless = bool(args["headless"]) and not self.force_headed
        if args.get("defaultTimeout"):
            self.default_timeout = int(args["defaultTimeout"])
        if args.get("viewport"):
            self.viewport = args["viewport"]
        if "ignoreHttpsErrors" in args:
            self.ignore_https_errors = bool(args["ignoreHttpsErrors"])
        self._ensure_page()

    def kw_close_browser(self, args: Dict[str, Any]):
        """关闭浏览器并释放资源；后续步骤若再操作页面会自动重新启动。"""
        if self.session is not None:
            # 共享会话模式下浏览器归属 pytest fixture，这里只重置页面，避免影响其他用例
            self.logger.warn("共享会话模式：closeBrowser 仅重置页面上下文，浏览器进程保留")
            self._reset_session()
            return
        self.stop()

    def kw_navigate(self, args: Dict[str, Any]):
        """打开 URL；waitUntil 默认 load，可改 domcontentloaded 加快。"""
        self._ensure_page()
        url = args["url"]
        self.page.goto(
            url,
            wait_until=args.get("waitUntil", "load"),
            timeout=args.get("timeout", self.default_timeout),
        )

    def kw_click(self, args: Dict[str, Any]):
        """点击元素；force=true 可绕过可点击性检查（慎用，会掩盖真实遮挡）。"""
        locator = self.resolve(args)
        timeout = args.get("timeout", self.default_timeout)
        locator.first.click(timeout=timeout, force=args.get("force", False))

    def kw_dblclick(self, args: Dict[str, Any]):
        """双击元素。"""
        locator = self.resolve(args)
        locator.first.dblclick(timeout=args.get("timeout", self.default_timeout))

    def kw_hover(self, args: Dict[str, Any]):
        """鼠标悬停，常用于触发下拉菜单或浮层提示。"""
        locator = self.resolve(args)
        locator.first.hover(timeout=args.get("timeout", self.default_timeout))

    def kw_fill(self, args: Dict[str, Any]):
        """清空后整体写入，速度最快，适合普通输入框。"""
        locator = self.resolve(args)
        locator.first.fill(args["value"], timeout=args.get("timeout", self.default_timeout))

    def kw_type(self, args: Dict[str, Any]):
        """逐字输入并触发 keydown/keyup，适合搜索联想、实时校验类输入框。"""
        locator = self.resolve(args)
        locator.first.press_sequentially(
            str(args["text"]),
            delay=args.get("delay", 50),
            timeout=args.get("timeout", self.default_timeout),
        )

    def kw_press(self, args: Dict[str, Any]):
        """按键；带 target 时作用于元素，不带则作用于当前焦点。"""
        timeout = args.get("timeout", self.default_timeout)
        if args.get("target") or args.get("selector"):
            self.resolve(args).first.press(args["key"], timeout=timeout)
        else:
            self._ensure_page()
            self.page.keyboard.press(args["key"])

    def kw_check(self, args: Dict[str, Any]):
        """勾选复选框，内部兼容 Element / antd 的隐藏原生 input。"""
        self._toggle_checkbox(args, "check")

    def kw_uncheck(self, args: Dict[str, Any]):
        """取消勾选，与 check 共用同一套兼容逻辑。"""
        self._toggle_checkbox(args, "uncheck")

    def _toggle_checkbox(self, args: Dict[str, Any], action: str):
        """勾选 / 取消勾选的三级降级：原生方法 -> 点击包装容器 -> 回读状态校验。"""
        locator = self.resolve(args).first
        timeout = args.get("timeout", self.default_timeout)
        desired = action == "check"
        try:
            getattr(locator, action)(timeout=min(2000, timeout), force=args.get("force", False))
            return
        except Exception:
            pass

        clickable = locator
        # 原生 input 常被零尺寸隐藏导致点不到，改为点击其外层容器
        wrapper = locator.locator(
            "xpath=ancestor::*[contains(@class,'el-checkbox') or "
            "contains(@class,'ant-checkbox-wrapper') or contains(@class,'checkbox')][1]"
        )
        if wrapper.count() > 0:
            clickable = wrapper.first

        for _ in range(2):
            if self._checked_state(locator) == desired:
                return
            clickable.click(timeout=timeout, force=args.get("force", False))

        if self._checked_state(locator) != desired:
            raise AssertionError(f"复选框状态未达到期望: {action}")

    def _checked_state(self, locator) -> bool:
        """读取真实选中状态：原生 input 取 checked，包装容器则查其内部 input。"""
        try:
            return bool(
                locator.evaluate(
                    "el => el.tagName.toLowerCase() === 'input' "
                    "? el.checked : !!(el.querySelector('input') && el.querySelector('input').checked)"
                )
            )
        except Exception:
            return False

    def kw_select(self, args: Dict[str, Any]):
        """下拉选择：原生 select 走 select_option，自定义下拉则点击后按选项文本点选。"""
        locator = self.resolve(args).first
        timeout = args.get("timeout", self.default_timeout)
        exact = args.get("exact", True)
        # 先判断是否原生 select，两条路径的选值方式完全不同
        tag = locator.evaluate("el => el.tagName.toLowerCase()")

        if tag == "select":
            if "value" in args:
                locator.select_option(value=str(args["value"]), timeout=timeout)
            else:
                locator.select_option(label=str(args["label"]), timeout=timeout)
            return

        locator.click(timeout=timeout)
        option = self.page.get_by_role("option", name=str(args.get("label", args.get("value"))), exact=exact)
        if option.count() == 0:
            option = self.page.get_by_text(str(args.get("label", args.get("value"))), exact=exact)
        option.first.click(timeout=timeout)

    def kw_upload(self, args: Dict[str, Any]):
        """上传文件；相对路径以项目根目录为基准，文件不存在直接报错。"""
        locator = self.resolve(args).first
        files = args["files"]
        if isinstance(files, str):
            files = [files]
        paths = []
        for item in files:
            path = Path(item)
            if not path.is_absolute():
                # 相对路径以项目根目录（脚本目录的上一级）为基准
                path = self.script_path.parent.parent / path
            if not path.exists():
                raise FileNotFoundError(f"上传文件不存在: {path}")
            paths.append(str(path))
        locator.set_input_files(paths, timeout=args.get("timeout", self.default_timeout))

    def kw_scroll(self, args: Dict[str, Any]):
        """滚动：带 target 滚到元素，或 to=top/bottom，或 distance 滚轮位移。"""
        self._ensure_page()
        timeout = args.get("timeout", self.default_timeout)
        if args.get("target") or args.get("selector"):
            self.resolve(args).first.scroll_into_view_if_needed(timeout=timeout)
            return
        if args.get("to") == "top":
            self.page.evaluate("window.scrollTo(0, 0)")
        elif args.get("to") == "bottom":
            self.page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        elif args.get("distance"):
            self.page.mouse.wheel(0, float(args["distance"]))
        else:
            raise ValueError("scroll 需要 target / to / distance 之一")

    def kw_wait_for(self, args: Dict[str, Any]):
        """等待元素可见，超时即失败。"""
        locator = self.resolve(args)
        expect(locator.first).to_be_visible(timeout=args.get("timeout", self.default_timeout))

    def kw_wait_for_response(self, args: Dict[str, Any]):
        """等待接口响应：在已记录的响应日志里查表，可断言状态码并存入变量。"""
        self._ensure_page()
        timeout = args.get("timeout", self.default_timeout)
        started = time.time()
        # 轮询查表直到超时；必须用 page.wait_for_timeout，time.sleep 不会派发事件
        deadline = started + timeout / 1000
        while True:
            match = self._find_response(args, started if args.get("fresh") else None)
            if match:
                break
            if time.time() >= deadline:
                recent = "\n".join(
                    f"       {'FAILED' if e['failed'] else e['status']} {e['method']} {e['url']}"
                    for e in self.response_log[-10:]
                )
                raise AssertionError(
                    f"未匹配到期望的接口响应: {args}；已记录 {len(self.response_log)} 条响应，最近 10 条:\n{recent}"
                )
            self.page.wait_for_timeout(100)

        hit = f"命中响应: {match['method']} {match['status']} {match['url']}"
        self.logger.info(hit, console=f"     {hit}")
        self.logger.debug(f"响应详情: {json.dumps(match, ensure_ascii=False)}")
        if args.get("save"):
            self.variables[args["save"]] = json.dumps(
                {"status": match["status"], "url": match["url"], "method": match["method"]},
                ensure_ascii=False,
            )

    def _find_response(self, args: Dict[str, Any], since: float):
        """找第一条匹配响应；fresh=true 时只认本次步骤开始之后产生的响应。"""
        for entry in self.response_log:
            if since is not None and entry["time"] < since:
                continue
            if not self._response_matches(entry, args):
                continue
            return entry
        return None

    def _response_matches(self, entry: Dict[str, Any], args: Dict[str, Any]) -> bool:
        """按 urlContains / urlRegex / method / status / resource 逐项过滤。"""
        if entry["failed"] and not args.get("allowFailed"):
            return False
        if args.get("urlContains") and args["urlContains"] not in entry["url"]:
            return False
        if args.get("urlRegex") and not re.search(args["urlRegex"], entry["url"]):
            return False
        if args.get("method") and entry["method"].upper() != str(args["method"]).upper():
            return False
        if args.get("resource") and entry["resource"] != args["resource"]:
            return False
        if args.get("status") is not None:
            allowed = args["status"] if isinstance(args["status"], list) else [args["status"]]
            if entry["status"] not in [int(item) for item in allowed]:
                return False
        return True

    def kw_wait_for_idle(self, args: Dict[str, Any]):
        """等待页面网络空闲，默认 networkidle，常用作断言前的稳定前置。"""
        self._ensure_page()
        self.page.wait_for_load_state(
            args.get("state", "networkidle"),
            timeout=args.get("timeout", self.default_timeout),
        )

    def kw_read_text(self, args: Dict[str, Any]):
        """读取文本 / 输入框当前值 / 属性值并存入变量，供后续 ${} 引用。"""
        locator = self.resolve(args).first
        timeout = args.get("timeout", self.default_timeout)
        if args.get("attribute"):
            value = locator.get_attribute(args["attribute"], timeout=timeout) or ""
        elif args.get("input"):
            value = locator.input_value(timeout=timeout)
        else:
            value = locator.inner_text(timeout=timeout)
        name = args.get("save", "text")
        self.variables[name] = value.strip()
        shown = mask_args({name: self.variables[name]}).get(name)
        line = f"读取 {name} = {shown!r}"
        self.logger.info(line, console=f"     {line}")

    def kw_assert_visible(self, args: Dict[str, Any]):
        """断言元素可见。"""
        locator = self.resolve(args)
        expect(locator.first).to_be_visible(timeout=args.get("timeout", self.default_timeout))

    def kw_assert_text(self, args: Dict[str, Any]):
        """断言文本；exact=false 时为包含匹配。"""
        locator = self.resolve(args)
        timeout = args.get("timeout", self.default_timeout)
        if args.get("exact"):
            expect(locator.first).to_have_text(args["text"], timeout=timeout)
        else:
            expect(locator.first).to_contain_text(args["text"], timeout=timeout)

    def kw_assert_url(self, args: Dict[str, Any]):
        """断言当前 URL；regex=true 时按正则匹配。"""
        self._ensure_page()
        timeout = args.get("timeout", self.default_timeout)
        if args.get("regex"):
            expect(self.page).to_have_url(re.compile(args["url"]), timeout=timeout)
        else:
            expect(self.page).to_have_url(re.compile(re.escape(args["url"])), timeout=timeout)

    def kw_assert_any(self, args: Dict[str, Any]):
        """通用断言：多个条件命中任一即通过，替代按业务定制的断言方法。"""
        self._ensure_page()
        timeout = args.get("timeout", self.default_timeout)
        # 条件在脚本层声明，引擎只负责轮询求值，新增业务断言无需改代码
        conditions = args.get("any") or []
        if not conditions:
            raise ValueError("assertAny 需要 any 条件列表")

        deadline = time.time() + timeout / 1000
        last_detail = ""
        last_probe = 0.0
        while time.time() < deadline:
            for index, condition in enumerate(conditions, 1):
                if self._condition_met(condition):
                    line = f"命中条件 #{index}: {self._describe_condition(condition)}"
                    self.logger.info(line, console=f"     {line}")
                    return
            if time.time() - last_probe >= 1.0:
                last_probe = time.time()
                last_detail = self._read_toast() or last_detail
            # 200ms 轮询间隔，兼顾抓取瞬时 toast 与开销
            self.page.wait_for_timeout(200)

        wanted = [self._describe_condition(c) for c in conditions]
        raise AssertionError(
            f"所有条件均未满足: {wanted}；当前地址: {self.page.url}；页面提示: {last_detail or '无'}"
        )

    def _condition_met(self, condition: Dict[str, Any]) -> bool:
        """单个条件求值：支持 target 可见 / text 可见 / url 匹配 / url 不含。"""
        if "target" in condition:
            try:
                locator = self.resolve(condition)
                return locator.count() > 0 and locator.first.is_visible()
            except Exception:
                return False
        if "text" in condition:
            try:
                locator = self.page.get_by_text(condition["text"], exact=condition.get("exact", False))
                return locator.count() > 0 and locator.first.is_visible()
            except Exception:
                return False
        if "url" in condition:
            if condition.get("regex"):
                return re.search(condition["url"], self.page.url) is not None
            return condition["url"] in self.page.url
        if "urlNot" in condition:
            return condition["urlNot"] not in self.page.url
        raise ValueError(f"不支持的条件: {condition}")

    def _describe_condition(self, condition: Dict[str, Any]) -> str:
        """把条件翻译成可读文案，用于日志与失败提示。"""
        if "target" in condition:
            return f"元素 '{condition['target']}' 可见"
        if "text" in condition:
            return f"文本 '{condition['text']}' 可见"
        if "url" in condition:
            return f"URL 匹配 '{condition['url']}'"
        if "urlNot" in condition:
            return f"URL 不含 '{condition['urlNot']}'"
        return str(condition)

    def _read_toast(self) -> str:
        """读取常见 UI 库的 toast / notification 文案，失败时作为提示线索。"""
        texts = []
        # 覆盖 Element / Element Plus / antd 常见提示组件
        for selector in (".el-message", ".el-notification", ".ant-message-notice"):
            try:
                for item in self.page.locator(selector).all():
                    text = (item.inner_text() or "").strip()
                    if text:
                        texts.append(text)
            except Exception:
                pass
        return " | ".join(texts)

    def kw_screenshot(self, args: Dict[str, Any]):
        """截图，默认整页，文件名取 name 或当前时间戳。"""
        self._ensure_page()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        name = args.get("name") or time.strftime("%Y%m%d-%H%M%S")
        path = self.output_dir / f"{name}.png"
        self.page.screenshot(path=str(path), full_page=args.get("fullPage", True))
        line = f"截图: {path}"
        self.logger.info(line, console=f"     {line}")

    def kw_sleep(self, args: Dict[str, Any]):
        """固定等待秒数；优先用 waitFor / waitForIdle 等条件等待，这里只作兜底。"""
        seconds = float(args.get("seconds", 1))
        self.logger.debug(f"等待 {seconds}s")
        time.sleep(seconds)

    def _dump_failure(self, tag: str):
        """失败现场：截图 + HTML 快照；保存失败不影响主流程。"""
        if not self.page:
            return
        try:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            png = self.output_dir / f"failure-{tag}-{stamp}.png"
            html = self.output_dir / f"failure-{tag}-{stamp}.html"
            self.page.screenshot(path=str(png), full_page=True)
            html.write_text(self.page.content(), encoding="utf-8")
            self.last_artifacts = [png, html]
            self.logger.info(f"失败截图: {png}", console=f"     失败截图: {png}")
            self.logger.info(f"页面快照: {html}", console=f"     页面快照: {html}")
        except Exception as exc:
            self.logger.warn(f"失败现场保存失败: {exc}", console=f"     失败现场保存失败: {exc}")
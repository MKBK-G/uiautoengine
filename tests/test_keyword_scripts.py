import pytest


@pytest.mark.keyword
def test_keyword_script(kw_script, kw_runner, record_property):
    """执行一个关键字脚本：任一步骤失败即用例失败，并回显日志与失败现场。"""
    summary = kw_runner(kw_script).execute()
    record_property("kw_script", str(summary.script_path))
    record_property("kw_steps", f"{summary.steps_passed}/{summary.steps_total}")
    if summary.log_path:
        record_property("kw_log", str(summary.log_path))
    assert summary.ok, summary.line()
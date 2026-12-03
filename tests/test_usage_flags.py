"""akm/usage_flags.py 的「值契约守护」测试。

这些常量只是字符串，但前端（templates/logs.html）和外部脚本按字符串字面量
匹配它们，改一个字母就会静默丢掉统计口径与告警展示。这里把外部依赖的
字面量钉死，防止无意改动。
"""

from akm import usage_flags


def test_usage_flag_constants_exact_values():
    """前端/脚本按字面量匹配，值必须与约定一致。"""
    assert usage_flags.FLAG_COUNT_TOKENS_FALLBACK == "count_tokens_fallback"
    assert usage_flags.FLAG_USAGE_FALLBACK_ADAPTER == "usage_fallback_adapter"
    assert usage_flags.FLAG_USAGE_ESTIMATED_LIGHT == "usage_estimated_light"
    assert usage_flags.FLAG_MISSING_USAGE_UPSTREAM == "missing_usage_upstream"
    assert usage_flags.FLAG_LOOP_GUARD_TRIGGERED == "loop_guard_triggered"
    assert usage_flags.FLAG_CACHE_UNKNOWN == "cache_unknown"


def test_usage_flags_are_unique():
    """所有标记必须互不相同，否则一个标记会串到另一条展示分支上。"""
    values = [
        usage_flags.FLAG_COUNT_TOKENS_FALLBACK,
        usage_flags.FLAG_USAGE_FALLBACK_ADAPTER,
        usage_flags.FLAG_USAGE_ESTIMATED_LIGHT,
        usage_flags.FLAG_MISSING_USAGE_UPSTREAM,
        usage_flags.FLAG_LOOP_GUARD_TRIGGERED,
        usage_flags.FLAG_CACHE_UNKNOWN,
    ]
    assert len(values) == len(set(values))


def test_usage_flags_literal_used_by_frontend():
    """logs.html 里硬编码了这些字面量，常量漂移时必须能对上。"""
    from pathlib import Path

    import akm

    html = (Path(akm.__file__).parent / "templates" / "logs.html").read_text(encoding="utf-8")
    assert usage_flags.FLAG_COUNT_TOKENS_FALLBACK in html
    assert usage_flags.FLAG_USAGE_ESTIMATED_LIGHT in html

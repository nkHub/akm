"""AG-UI 渲染能力的 schema 加载与工具定义生成。

设计口径（``render_schema.json`` 为唯一真源）：

- 工具名、工具描述、11 种块类型（10 种结构化块 + flow 流程图）的字段都写在
  ``render_schema.json`` 里；服务端据此生成 ``akm_render`` 的工具定义，前端
  ``AGUIRenderer`` 按同一份清单渲染；
- 是否开启由配置 ``agent_render_enabled``（默认 false）决定，开启后才注册工具；
- 参数校验**不在本模块重复实现**：仍然交给 ``layout_schema.validate_layout``
  （同样的 11 种块白名单 + 逐字段归一化 + 夹紧 + 空壳块丢弃），避免出现两套真源。

为什么工具参数用「宽松 schema + 详细描述」而不是完整 JSON Schema：
模型对 ``oneOf`` 11 个分支的遵循度明显低于「一个数组 + 字段清单文字说明」，
而真正的约束由服务端校验兜底。所以这里只声明 ``blocks`` 是对象数组 + 上限。
"""

from __future__ import annotations

import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: schema 文件与模块同目录，随包一起分发
_SCHEMA_PATH = Path(__file__).with_name("render_schema.json")

#: schema 读取失败时使用的兜底值（保证服务不会因为文件缺失而启动失败）
_FALLBACK_TOOL_NAME = "akm_render"
_FALLBACK_MAX_BLOCKS = 5


@lru_cache(maxsize=1)
def load_render_schema() -> dict[str, Any]:
    """读取并缓存 ``render_schema.json``；失败返回最小可用结构并记录告警。"""
    try:
        with _SCHEMA_PATH.open(encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict) or not isinstance(data.get("blocks"), list):
            raise ValueError("render_schema.json 结构不符合预期")
        return data
    except Exception as exc:  # noqa: BLE001 - 配置类文件缺失不应阻断服务启动
        logger.warning("[render_schema] 读取失败，使用兜底定义: %s", exc)
        return {
            "version": "1.0",
            "tool": {"name": _FALLBACK_TOOL_NAME, "description": "渲染结构化卡片", "maxBlocks": _FALLBACK_MAX_BLOCKS},
            "blocks": [],
            "rules": [],
        }


def tool_name() -> str:
    """渲染工具名（前端据此识别工具段并原位替换成卡片）。"""
    tool = load_render_schema().get("tool") or {}
    return str(tool.get("name") or _FALLBACK_TOOL_NAME)


def max_blocks() -> int:
    """单次调用允许的最大块数（与 schema 里声明的保持一致）。"""
    tool = load_render_schema().get("tool") or {}
    try:
        return max(1, int(tool.get("maxBlocks") or _FALLBACK_MAX_BLOCKS))
    except (TypeError, ValueError):
        return _FALLBACK_MAX_BLOCKS


def build_tool_description() -> str:
    """生成 ``akm_render`` 的工具描述：只给块类型名与用途，**不展开字段**。

    为什么分层：完整字段清单占 4.7KB，是全部 49 个工具 schema 的 13%，且实测证明
    对已知块完全冗余——模型靠类型名 + 用途就能填对（6 种常见块 + 6 种冷门块全部
    通过 validate_layout）。字段说明真正的作用是「让模型认识一个它没见过的块」，
    所以挪到 ``akm_render_schema`` 按需取。
    """
    schema = load_render_schema()
    tool = schema.get("tool") or {}
    lines: list[str] = [str(tool.get("description") or "渲染结构化卡片")]
    blocks = schema.get("blocks") or []
    if blocks:
        lines.append("")
        lines.append(
            "blocks 里每个元素必须是下面 %d 种之一，每个块只填它自己那几行字段"
            "（不确定字段名时调用 akm_render_schema 传 type 取该块的完整字段；不传 type 列出全部）："
            % len(blocks)
        )
        for block in blocks:
            block_type = str(block.get("type") or "")
            when = str(block.get("when") or "")
            lines.append(f"- {block_type}：{when}")
    rules = schema.get("rules") or []
    if rules:
        lines.append("")
        lines.append("硬性规则：")
        for index, rule in enumerate(rules, start=1):
            lines.append(f"{index}. {rule}")
    return "\n".join(lines)


def build_block_field_reference(block_type: str = "") -> dict[str, Any]:
    """返回某个块的字段说明；``block_type`` 为空时返回全部块的清单。

    与 ``build_tool_description`` 同源（都读 ``render_schema.json``），所以分层披露
    不会出现「索引说 A、详情说 B」的两套真源。
    """
    schema = load_render_schema()
    blocks = schema.get("blocks") or []
    wanted = (block_type or "").strip()
    if not wanted:
        return {
            "ok": True,
            "types": [str(block.get("type") or "") for block in blocks],
            "hint": "传 type 参数取某一种块的完整字段说明",
        }
    for block in blocks:
        if str(block.get("type") or "") == wanted:
            return {
                "ok": True,
                "type": wanted,
                "when": str(block.get("when") or ""),
                "fields": block.get("fields") or {},
            }
    return {
        "ok": False,
        "error": f"没有名为 {wanted} 的块类型",
        "types": [str(block.get("type") or "") for block in blocks],
    }


def build_schema_tool_description() -> str:
    """``akm_render_schema`` 的工具描述：一句话说明它是 akm_render 的字段查阅入口。"""
    types = [str(block.get("type") or "") for block in (load_render_schema().get("blocks") or [])]
    return (
        "查询 akm_render 的块字段结构。传 type 返回该块的字段说明；不传 type 返回全部块类型清单。"
        "只有当你不确定某个块的字段名时才调用——常见块（" + "、".join(types[:6]) + " 等）凭类型名即可直接填写。"
    )


def build_schema_tool_parameters() -> dict[str, Any]:
    """``akm_render_schema`` 的参数定义：就一个可选的块类型名。"""
    return {
        "type": "object",
        "properties": {
            "type": {
                "type": "string",
                "description": "块类型名（如 stats / chart / flow）；留空则列出全部类型",
            },
        },
    }


def build_tool_parameters() -> dict[str, Any]:
    """渲染工具的 OpenAI function 参数定义（宽松 schema，真正约束靠服务端校验）。"""
    return {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "卡片标题，一句话概括（可选，<= 40 字）",
            },
            "summary": {
                "type": "string",
                "description": "一句话结论（可选，几十字；先输出它能让用户立刻看到要点）",
            },
            "blocks": {
                "type": "array",
                "description": "要渲染的块数组，按展示顺序排列；每个元素是一个块对象，type 必须是允许的 15 种之一",
                "items": {"type": "object"},
                "maxItems": max_blocks(),
            },
        },
        "required": ["blocks"],
    }


def build_layout_payload(
    *,
    title: str = "",
    summary: str = "",
    blocks: Any = None,
    intent: str = "explanation",
) -> dict[str, Any]:
    """把工具入参组装成 ``validate_layout`` 需要的布局载荷。

    字段名与 ``layout_schema`` 完全一致（``version`` / ``intent`` / ``title`` / ``blocks``）；
    ``summary`` 不进 payload（白名单不认它），由 akm_render 工具单独回传前端。
    """
    payload: dict[str, Any] = {
        "version": str(load_render_schema().get("version") or "1.0"),
        "intent": intent,
        "blocks": blocks if isinstance(blocks, list) else [],
    }
    if title:
        payload["title"] = title
    # 注意：不把 summary 塞进 payload —— validate_layout 只认白名单字段，未知字段会被丢弃
    # 或触发结构告警。summary 由调用方（akm_render 工具）单独回传给前端。
    return payload

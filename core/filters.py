from __future__ import annotations

import logging
import re
from typing import Any, Iterable

logger = logging.getLogger(__name__)

# Curated high-precision keywords for filtering political / party-building /
# ideological / anti-corruption news on Chinese university news portals,
# while preserving academic, research, cultural, admission, sports, and student life news.
DEFAULT_POLITICAL_KEYWORDS: tuple[str, ...] = (
    # 党建与党务
    "党建",
    "党务",
    "党支部",
    "党委",
    "党总支",
    "党课",
    "党纪",
    "党风",
    "党史",
    "党员",
    "入党",
    "党代会",
    "从严治党",
    "八项规定",
    "双带头人",
    "三会一课",
    "组织生活会",
    "民主生活会",
    "样板支部",
    "标杆院系",
    "红旗党支部",
    "党心",
    # 思想政治与理论学习
    "思政",
    "思想政治",
    "课程思政",
    "意识形态",
    "政治理论",
    "主题教育",
    "理论学习中心组",
    "中心组学习",
    "思想观点",
    "精神宣讲",
    "学习贯彻",
    "全会精神",
    "党的二十",
    "二十大",
    "二十届",
    "习近平",
    "总书记",
    "中华民族共同体",
    "铸牢",
    "书记面对面",
    "团结•奋进",
    "团结·奋进",
    "主题党日",
    "党日活动",
    "政绩观",
    "四个意识",
    "四个自信",
    "两个维护",
    # 统战、纪检、巡察、廉政
    "统战",
    "统一战线",
    "知联会",
    "欧美同学会",
    "民主党派",
    "侨联",
    "廉洁教育",
    "廉政",
    "清廉",
    "反腐",
    "警示教育",
    "巡视",
    "巡察",
    "纪检",
    "纪委",
    "执纪",
    "问责",
    "师德师风专项整治",
    "政治巡察",
    "政治监督",
    "政治生态",
    "政治素质",
    "政治能力",
    "政治方向",
    "政治建设",
    # 工会/换届/组织任命等偏政务类（按需可调整）
    "换届选举",
    "干部任前",
    "新提拔中层干部",
    "集体廉政谈话",
)

# Only match these unambiguous topic phrases inside the article body/summary,
# avoiding false positives from routine attendance lists such as
# "学院直属党支部书记XX出席活动" in cultural or academic news.
SUMMARY_POLITICAL_KEYWORDS: tuple[str, ...] = (
    "全面从严治党",
    "中央八项规定",
    "理论学习中心组",
    "党的二十大",
    "党的二十届",
    "主题党日",
    "民主生活会",
    "组织生活会",
    "三会一课",
    "集体廉政谈话",
    "政治巡察",
    "政治监督",
    "学习贯彻习近平",
    "思想政治教育工作会议",
    "意识形态工作责任制",
)

# Normalize invisible/fullwidth punctuation before keyword matching
_SPACE_RE = re.compile(r"\s+")


def _norm(text: str) -> str:
    s = (text or "").strip().lower()
    s = _SPACE_RE.sub("", s)
    return s


def match_political_keyword(
    title: str,
    summary: str = "",
    keywords: Iterable[str] | None = None,
) -> str | None:
    """Return the first matching political keyword found in title (or unambiguous topic phrase in summary)."""
    kw_list = list(keywords) if keywords is not None else list(DEFAULT_POLITICAL_KEYWORDS)
    norm_title = _norm(title)

    for raw_kw in kw_list:
        kw = str(raw_kw).strip()
        if not kw:
            continue
        nkw = _norm(kw)
        if nkw and nkw in norm_title:
            return kw

    if summary:
        norm_summary = _norm(summary[:240])
        for kw in SUMMARY_POLITICAL_KEYWORDS:
            if _norm(kw) in norm_summary:
                return kw

    return None


async def classify_political_with_llm(
    context: Any,
    title: str,
    summary: str = "",
    *,
    provider_id: str = "",
) -> tuple[bool | None, str]:
    """Use AstrBot's configured LLM to classify whether a campus news item is political.

    Returns (is_political, reason). Returns (None, reason) if no provider is available or call fails.
    """
    provider = None
    try:
        if provider_id and hasattr(context, "get_provider_by_id"):
            provider = context.get_provider_by_id(provider_id)
        if provider is None and hasattr(context, "get_using_provider"):
            provider = context.get_using_provider()
    except Exception as exc:
        logger.warning("Failed to get LLM provider for political filter: %s", exc)
        return None, f"获取模型失败: {exc}"

    if provider is None:
        return None, "未配置可用大模型"

    snippet = (summary or "").strip()[:300]
    prompt = (
        "你是高校新闻分类助手。请判断下面这条高校新闻是否属于“政治类新闻”。\n"
        "政治类包括：党建党务、党支部活动、党课、学习贯彻政治会议/全会精神、思想政治教育、意识形态、"
        "统战、廉政/反腐/警示教育、巡视巡察、纪检、纯政治宣传或领导政治表态。\n"
        "非政治类包括：科研学术成果、竞赛获奖、招生就业、校园文化活动、师生故事、体育美育、"
        "教学改革、专业认证、国际交流、后勤服务、校企合作、普通通知与科普。\n"
        "只回答一个词：POLITICAL 或 NORMAL。\n\n"
        f"标题：{title}\n"
        f"摘要：{snippet}"
    )

    try:
        resp = await provider.text_chat(prompt=prompt)
        text = str(getattr(resp, "completion_text", "") or resp or "").strip().upper()
        if "POLITICAL" in text:
            return True, "LLM判定为政治类"
        if "NORMAL" in text:
            return False, "LLM判定为非政治类"
        return None, f"LLM返回无法识别: {text[:40]}"
    except Exception as exc:
        logger.warning("LLM political classification failed: %s", exc)
        return None, f"LLM调用异常: {exc}"

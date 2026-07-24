from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from copilot_service.knowledge.markdown_loader import MarkdownLoader


_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:(?:[-_./+][A-Za-z0-9]+)+)?")
_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
_HEADING = re.compile(r"(?m)^[ \t]{0,3}#{1,6}[ \t]+(.+)$")
_INLINE_CODE = re.compile(r"`([^`\n]{1,120})`")
_URL = re.compile(r"https?://\S+")
_CAMEL_CASE = re.compile(r"[a-z][A-Z]")
_CJK_BREAK = re.compile(
    r"为什么|怎样|如何|什么|哪些|是否|以及|或者|其中|用于|关于|通过|从|到|与|和|及|或|的|是"
)
_MAX_FILES = 256
_MAX_FILE_BYTES = 128 * 1024
_MAX_TOTAL_BYTES = 2 * 1024 * 1024
_MAX_PROMPT_CHARACTERS = 512
_MAX_TERMS = 80
_PROMPT_PREFIX = "术语 / Terms: "
_STOPWORDS = frozenset(
    {
        "about",
        "after",
        "again",
        "also",
        "and",
        "are",
        "because",
        "before",
        "between",
        "but",
        "can",
        "code",
        "could",
        "data",
        "does",
        "each",
        "eh",
        "facts",
        "id",
        "for",
        "from",
        "has",
        "have",
        "how",
        "into",
        "its",
        "lastmodified",
        "long",
        "may",
        "meeting",
        "more",
        "not",
        "only",
        "on",
        "other",
        "our",
        "project",
        "should",
        "short",
        "sqrt",
        "that",
        "the",
        "their",
        "then",
        "these",
        "they",
        "this",
        "through",
        "ts",
        "test",
        "tests",
        "use",
        "using",
        "vec",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "will",
        "with",
        "would",
        "your",
    }
)
_CJK_STOPWORDS = frozenset(
    {
        "一部分",
        "个人知识库",
        "作用",
        "使用",
        "关系",
        "准确定义",
        "区别",
        "含义",
        "合规",
        "基础",
        "场景",
        "平台机制",
        "如何",
        "定义",
        "定位",
        "研究流程",
        "思想",
        "意义",
        "纠错",
        "经济逻辑",
        "结果诊断",
        "方法",
        "最后",
        "模板",
        "正确边界",
        "流程",
        "类型系统",
        "清单",
        "自动化",
        "特殊分类",
        "结果",
        "稳健性",
        "组成",
        "过拟合",
        "边界",
        "通常流程",
        "问题",
        "面试",
        "风险",
        "六步诊断",
    }
)
_BILINGUAL_EXPANSIONS: dict[str, tuple[str, ...]] = {
    "alpha": ("阿尔法",),
    "api": ("接口",),
    "backfill": ("回填",),
    "consultant": ("顾问",),
    "correlation": ("相关性",),
    "coverage": ("覆盖率",),
    "covariance": ("协方差",),
    "cross section": ("横截面",),
    "cross-sectional": ("横截面",),
    "data field": ("数据字段",),
    "dataset": ("数据集",),
    "decay": ("衰减",),
    "delay": ("延迟",),
    "drawdown": ("回撤",),
    "fast expression": ("快速表达式",),
    "field": ("数据字段",),
    "fitness": ("适应度",),
    "group": ("分组",),
    "group_neutralize": ("分组中性化",),
    "industry": ("行业",),
    "information ratio": ("信息比率",),
    "investability": ("可投资性",),
    "is": ("样本内",),
    "long-short": ("多空",),
    "long/short": ("多空",),
    "long count": ("多头数量",),
    "matrix": ("矩阵",),
    "market neutral": ("市场中性",),
    "max trade": ("最大交易限制",),
    "maxtrade": ("最大交易限制",),
    "nan": ("缺失值",),
    "nan handling": ("缺失值处理",),
    "neutralization": ("中性化",),
    "operator": ("算子",),
    "operator count": ("算子数量",),
    "os": ("样本外",),
    "pnl": ("盈亏",),
    "rank": ("排序",),
    "rate limit": ("限流",),
    "region": ("区域",),
    "regression": ("回归",),
    "residual": ("残差",),
    "return": ("收益率",),
    "returns": ("收益率",),
    "sector": ("板块",),
    "self correlation": ("自相关",),
    "semi-os": ("半样本外",),
    "settings": ("模拟设置",),
    "sharpe": ("夏普比率",),
    "simulation": ("回测",),
    "short count": ("空头数量",),
    "sub-universe": ("子股票池",),
    "superalpha": ("超级阿尔法",),
    "time series": ("时间序列",),
    "time-series": ("时间序列",),
    "trade_when": ("条件交易",),
    "truncation": ("截断",),
    "turnover": ("换手率",),
    "unit handling": ("单位处理",),
    "universe": ("股票池",),
    "vector": ("向量",),
    "weight": ("权重",),
    "weight concentration": ("权重集中度",),
    "zscore": ("标准分",),
}
_MULTIWORD_SURFACES: dict[str, str] = {
    "cross section": "Cross Section",
    "data field": "Data Field",
    "fast expression": "Fast Expression",
    "information ratio": "Information Ratio",
    "long count": "Long Count",
    "market neutral": "Market Neutral",
    "max trade": "Max Trade",
    "nan handling": "NaN Handling",
    "operator count": "Operator Count",
    "rate limit": "Rate Limit",
    "self correlation": "Self Correlation",
    "short count": "Short Count",
    "time series": "Time Series",
    "unit handling": "Unit Handling",
    "weight concentration": "Weight Concentration",
}
_BILINGUAL_ALIASES = frozenset(
    alias.casefold()
    for aliases in _BILINGUAL_EXPANSIONS.values()
    for alias in aliases
)
_CORE_TERM_ORDER = (
    "brain",
    "worldquant",
    "alpha",
    "superalpha",
    "is",
    "os",
    "sharpe",
    "pnl",
    "return",
    "turnover",
    "fitness",
    "drawdown",
    "correlation",
    "neutralization",
    "decay",
    "truncation",
    "delay",
    "universe",
    "region",
    "investability",
    "coverage",
    "dataset",
    "data field",
    "matrix",
    "vector",
    "group",
    "fast expression",
    "operator",
    "rank",
    "time series",
    "cross section",
    "regression",
    "covariance",
    "group_neutralize",
    "trade_when",
    "simulation",
    "settings",
    "nan handling",
    "maxtrade",
    "consultant",
    "api",
    "long/short",
)


@dataclass(slots=True)
class _Candidate:
    surface: str
    score: int
    count: int
    first_seen: int


def build_asr_initial_prompt(
    knowledge_root: Path,
    *,
    meeting_output_directory: Path | None = None,
) -> str:
    try:
        root = knowledge_root.resolve(strict=True)
    except OSError:
        return ""
    if not root.is_dir():
        return ""

    loader = MarkdownLoader(meeting_output_directory=meeting_output_directory)
    candidates: dict[str, _Candidate] = {}
    seen_parent_parts: set[str] = set()
    order = 0
    total_bytes = 0

    def collect_surface(surface: str, weight: int) -> None:
        nonlocal order
        normalized = surface.casefold()
        if not _eligible(surface, normalized):
            return
        score = weight + _shape_score(surface)
        candidate = candidates.get(normalized)
        if candidate is None:
            candidates[normalized] = _Candidate(
                surface=surface,
                score=score,
                count=1,
                first_seen=order,
            )
            order += 1
        else:
            candidate.score += score
            candidate.count += 1
            if _preferred_surface(surface, candidate.surface):
                candidate.surface = surface

    def collect_latin(text: str, weight: int) -> None:
        for match in _TOKEN.finditer(text):
            collect_surface(match.group(0), weight)
            for part in _compound_parts(match.group(0)):
                collect_surface(part, max(1, weight - 2))

    def collect_cjk(text: str, weight: int) -> None:
        for surface in _cjk_terms(text):
            collect_surface(surface, weight)

    def collect_known_phrases(text: str, weight: int) -> None:
        normalized = text.casefold()
        for anchor, surface in _MULTIWORD_SURFACES.items():
            if anchor in normalized:
                collect_surface(surface, weight)

    paths = sorted(
        root.rglob("*.md"),
        key=lambda path: path.relative_to(root).as_posix().casefold(),
    )
    for path in paths[:_MAX_FILES]:
        if total_bytes >= _MAX_TOTAL_BYTES or not loader.supports(path, root=root):
            continue
        try:
            file_size = path.stat(follow_symlinks=False).st_size
            if file_size <= 0:
                continue
            limit = min(_MAX_FILE_BYTES, _MAX_TOTAL_BYTES - total_bytes)
            with path.open("rb") as stream:
                raw = stream.read(limit)
            text = raw.decode("utf-8", errors="strict")
        except (OSError, UnicodeDecodeError):
            continue

        total_bytes += len(raw)
        relative = path.relative_to(root)
        collect_latin(path.stem, 8)
        collect_cjk(path.stem, 8)
        for part in relative.parts[:-1]:
            normalized_part = part.casefold()
            if normalized_part in seen_parent_parts:
                continue
            seen_parent_parts.add(normalized_part)
            collect_latin(part, 5)
            collect_cjk(part, 5)
        for tag in _frontmatter_tags(text):
            collect_latin(tag, 9)
            collect_cjk(tag, 9)
            collect_known_phrases(tag, 9)
        text = _searchable_body(text)
        collect_known_phrases(text, 6)
        for heading in _HEADING.findall(text):
            collect_latin(heading, 6)
            collect_cjk(heading, 7)
        for code in _INLINE_CODE.findall(text):
            collect_latin(code, 5)
        collect_latin(text, 1)

    for anchor in _BILINGUAL_EXPANSIONS:
        candidate = candidates.get(anchor)
        if candidate is not None:
            candidate.score = max(32, candidate.score + 14)

    ranked = sorted(
        (
            candidate
            for candidate in candidates.values()
            if candidate.score >= 5 or candidate.count >= 3
        ),
        key=lambda candidate: (
            -candidate.score,
            -candidate.count,
            candidate.first_seen,
            candidate.surface.casefold(),
        ),
    )
    ordered = _prioritize_candidates(ranked)
    selected: list[str] = []
    for candidate in ordered:
        if len(selected) >= _MAX_TERMS:
            break
        rendered = _render_candidate(candidate)
        proposed = _PROMPT_PREFIX + ", ".join((*selected, rendered)) + "."
        if len(proposed) > _MAX_PROMPT_CHARACTERS:
            continue
        selected.append(rendered)
    return _PROMPT_PREFIX + ", ".join(selected) + "." if selected else ""


def _compound_parts(value: str) -> tuple[str, ...]:
    if not any(separator in value for separator in "-_./+"):
        return ()
    return tuple(part for part in re.split(r"[-_./+]+", value) if part != value)


def _searchable_body(value: str) -> str:
    if value.startswith("---\n"):
        closing = value.find("\n---\n", 4)
        if closing >= 0:
            value = value[closing + 5 :]
    return _URL.sub(" ", value)


def _eligible(surface: str, normalized: str) -> bool:
    if _contains_cjk(surface):
        return (
            normalized not in _CJK_STOPWORDS
            and 2 <= len(surface) <= 16
            and all(character.isalpha() for character in surface)
        )
    if normalized in _STOPWORDS or len(surface) < 2 or len(surface) > 64:
        return False
    return any(character.isalpha() for character in surface)


def _shape_score(value: str) -> int:
    score = 0
    letters = "".join(character for character in value if character.isalpha())
    if len(letters) >= 2 and letters.isupper():
        score += 6
    if _CAMEL_CASE.search(value):
        score += 5
    if any(character.isdigit() for character in value):
        score += 4
    if any(separator in value for separator in "-_./+"):
        score += 3
    return score


def _preferred_surface(candidate: str, current: str) -> bool:
    candidate_shape = _shape_score(candidate)
    current_shape = _shape_score(current)
    return candidate_shape > current_shape or (
        candidate_shape == current_shape and len(candidate) > len(current)
    )


def _contains_cjk(value: str) -> bool:
    return _CJK_RUN.search(value) is not None


def _cjk_terms(value: str) -> tuple[str, ...]:
    result: list[str] = []
    for match in _CJK_RUN.finditer(value):
        for part in _CJK_BREAK.split(match.group(0)):
            surface = part.strip()
            if surface:
                result.append(surface)
    return tuple(result)


def _frontmatter_tags(value: str) -> tuple[str, ...]:
    if not value.startswith("---\n"):
        return ()
    closing = value.find("\n---\n", 4)
    if closing < 0:
        return ()
    result: list[str] = []
    in_tags = False
    for line in value[4:closing].splitlines():
        stripped = line.strip()
        if stripped == "tags:":
            in_tags = True
            continue
        if not in_tags:
            continue
        if stripped.startswith("- "):
            tag = stripped[2:].strip().strip("\"'")
            if tag:
                result.append(tag)
            continue
        if line and not line[0].isspace():
            in_tags = False
    return tuple(result)


def _balanced_candidates(ranked: list[_Candidate]) -> list[_Candidate]:
    latin = [candidate for candidate in ranked if not _contains_cjk(candidate.surface)]
    cjk = [
        candidate
        for candidate in ranked
        if _contains_cjk(candidate.surface)
        and candidate.surface.casefold() not in _BILINGUAL_ALIASES
    ]
    return [*latin, *cjk]


def _prioritize_candidates(ranked: list[_Candidate]) -> list[_Candidate]:
    by_key = {candidate.surface.casefold(): candidate for candidate in ranked}
    prioritized = [
        by_key[key]
        for key in _CORE_TERM_ORDER
        if key in by_key
    ]
    prioritized_ids = {id(candidate) for candidate in prioritized}
    remainder = [
        candidate
        for candidate in ranked
        if id(candidate) not in prioritized_ids
    ]
    return [*prioritized, *_balanced_candidates(remainder)]


def _render_candidate(candidate: _Candidate) -> str:
    aliases = _BILINGUAL_EXPANSIONS.get(candidate.surface.casefold())
    if not aliases:
        return candidate.surface
    return f"{candidate.surface}（{'、'.join(aliases)}）"


__all__ = ["build_asr_initial_prompt"]

#!/usr/bin/env python3
"""Apply deterministic multi-label tags and reading priority to a forum archive."""

from __future__ import annotations

import argparse
import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any


TAXONOMY: dict[str, tuple[str, ...]] = {
    "课程培训": (
        r"课程|作业|培训|讲座|webinar|course|starter|入门|自学路径",
    ),
    "面试与顾问职业": (
        r"面试|笔试|顾问|consultant|合同|协议|申请流程|研究能力|收入|payment|报酬|兼职",
    ),
    "平台准入与操作": (
        r"注册|登录|账号|认证|生物识别|权限|等级|bronze|silver|gold|平台操作|submit button",
    ),
    "数据理解": (
        r"数据集|数据字段|字段|dataset|datafield|data field|coverage|覆盖率|更新频率",
        r"matrix|vector|group data|向量字段|矩阵字段|backfill|缺失值|nan",
    ),
    "表达式与算子": (
        r"表达式|operator|算子|fastexpr|fast expression|ts_[a-z_]+|group_[a-z_]+",
        r"trade_when|vector_neut|vector_proj|bucket|densify|regression|rank|zscore",
    ),
    "Alpha构造与经济逻辑": (
        r"alpha.{0,12}(模板|构建|生成|灵感|经济|因子|策略)|因子.{0,10}(构建|挖掘|逻辑|模板)",
        r"momentum|reversion|动量|反转|基本面|情绪|新闻|期权|量价|price.?volume",
    ),
    "Settings与中性化": (
        r"neutralization|中性化|delay.?[01]|decay|truncation|pasteuri[sz]ation",
        r"nan handling|unit handling|max.?trade|simulation settings|回测设置",
    ),
    "指标与提交测试": (
        r"sharpe|fitness|turnover|margin|drawdown|long.?count|short.?count|weight test",
        r"submission|提交测试|check.?is|is.?ladder|sub.?universe|robust universe",
    ),
    "相关性与组合分散": (
        r"correlation|相关性|self.?corr|prod.?corr|ppac|power.?pool|ppa",
        r"组合|combine|portfolio|diversif|正交|去重|剪枝",
    ),
    "稳健性与过拟合": (
        r"过拟合|overfit|稳健|robust|out.?of.?sample|semi.?os|样本外|is/os",
        r"investability|after.?cost|capacity|流动性约束|年度稳定|参数敏感",
    ),
    "API与自动化工程": (
        r"\bapi\b|python|代码|脚本|自动化|批量|batch|concurren|并发|限流|429|retry",
        r"simulation limit|回测框架|数据库|爬虫|session|authentication",
    ),
    "SuperAlpha与Genius": (
        r"super.?alpha|\bsa\b|genius|grand.?master|\bgm\b|master|expert|pyramid",
        r"selection expression|combo expression|combined alpha|value factor|\bvf\b",
    ),
    "竞赛": (
        r"\biqc\b|\bsac\b|competition|challenge|比赛|竞赛|排名|leaderboard",
    ),
    "论文与理论": (
        r"论文|paper|research article|理论|capm|fama|pca|主成分|因子模型|金融学",
    ),
    "故障排查": (
        r"报错|错误|失败|fail|error|bug|无法|为什么|怎么解决|卡住|超时|timeout",
        r"check.{0,10}(慢|pending)|提交.{0,10}(慢|失败)|simulation.{0,10}(failed|error)",
    ),
    "社区经验": (
        r"经验|分享|复盘|感想|心得|历程|建议|总结|回馈社区|新人指南|科普",
    ),
}


def compile_taxonomy() -> dict[str, tuple[re.Pattern[str], ...]]:
    return {
        label: tuple(re.compile(pattern, re.IGNORECASE) for pattern in patterns)
        for label, patterns in TAXONOMY.items()
    }


def load_records(path: Path) -> list[dict[str, Any]]:
    records = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                records.append(json.loads(line))
    return records


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def classify(record: dict[str, Any], patterns: dict[str, tuple[re.Pattern[str], ...]]) -> list[str]:
    comments = "\n".join(comment.get("body_text") or "" for comment in record.get("comments") or [])
    text = "\n".join(
        [
            record.get("title") or "",
            record.get("details_text") or "",
            comments,
        ]
    )
    labels = [
        label
        for label, label_patterns in patterns.items()
        if any(pattern.search(text) for pattern in label_patterns)
    ]
    return labels or ["未分类"]


def priority_score(record: dict[str, Any]) -> float:
    votes = max(int(record.get("vote_sum") or 0), 0)
    comments = max(int(record.get("comment_count") or 0), 0)
    body_chars = len(record.get("details_text") or "")
    comment_chars = sum(
        len(comment.get("body_text") or "") for comment in record.get("comments") or []
    )
    score = (
        5.0 * math.log1p(votes)
        + 3.0 * math.log1p(comments)
        + 1.5 * math.log1p(body_chars / 500)
        + 0.75 * math.log1p(comment_chars / 1000)
    )
    if record.get("pinned"):
        score += 5.0
    if record.get("featured"):
        score += 3.0
    if body_chars < 120:
        score -= 4.0
    return round(score, 4)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--archive",
        type=Path,
        default=Path("我的知识库/WorldQuant-BRAIN-个人知识库/_sources/forum"),
    )
    parser.add_argument("--top-per-label", type=int, default=30)
    args = parser.parse_args()

    archive = args.archive.expanduser().resolve()
    records = load_records(archive / "posts.ndjson")
    patterns = compile_taxonomy()
    classified: list[dict[str, Any]] = []
    counts: Counter[str] = Counter()
    for record in records:
        labels = classify(record, patterns)
        counts.update(labels)
        classified.append(
            {
                "id": record.get("id"),
                "title": record.get("title"),
                "created_at": record.get("created_at"),
                "updated_at": record.get("updated_at"),
                "vote_sum": record.get("vote_sum"),
                "comment_count": record.get("comment_count"),
                "pinned": bool(record.get("pinned")),
                "featured": bool(record.get("featured")),
                "labels": labels,
                "priority_score": priority_score(record),
                "html_url": record.get("html_url"),
                "archived_file": f"raw/posts/{record.get('id')}.json",
            }
        )
    classified.sort(
        key=lambda row: (
            -float(row["priority_score"]),
            -int(row["vote_sum"] or 0),
            int(row["id"] or 0),
        )
    )

    top_by_label: dict[str, list[dict[str, Any]]] = {}
    for label in list(TAXONOMY) + ["未分类"]:
        top_by_label[label] = [
            row for row in classified if label in row["labels"]
        ][: args.top_per_label]

    write_json(archive / "classified_inventory.json", classified)
    write_json(
        archive / "taxonomy_stats.json",
        {
            "method": "deterministic multi-label keyword classification over title, body, and comments",
            "warning": "Machine tags support corpus navigation; they are not evidence or source-authority labels.",
            "post_count": len(classified),
            "multi_label_assignments": sum(counts.values()),
            "label_counts": dict(sorted(counts.items())),
        },
    )
    write_json(archive / "priority_reading.json", top_by_label)
    print(
        json.dumps(
            {
                "post_count": len(classified),
                "label_counts": dict(sorted(counts.items())),
                "top_post_ids": [row["id"] for row in classified[:20]],
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

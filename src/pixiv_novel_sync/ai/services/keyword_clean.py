from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any

from ..invocation import normalize_text_invocation
from ..invocation_candidates import collect_candidate_profiles
from ..models import AIAgentConfig
from ..prompts import build_keyword_clean_messages
from ..route_snapshot import canonical_hash

logger = logging.getLogger(__name__)

# 关键词清洗是偏好分析里的可选增强步骤：限时 10 分钟，超时后降级保留机械分词，
# 避免异常上游把同步任务槽位占满默认 30 分钟。
_KEYWORD_CLEAN_DEADLINE_SECONDS = 600
_KEYWORD_CLEAN_OPTIONS = {"temperature": 0.2, "top_p": 0.9, "max_tokens": 1500}


def _validate_keyword_output(text: str) -> dict[str, list[str]]:
    output = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", output, re.DOTALL)
    candidate = fenced.group(1) if fenced else output
    if not fenced:
        brace = re.search(r"\{.*\}", candidate, re.DOTALL)
        if brace:
            candidate = brace.group(0)
    try:
        data = json.loads(candidate)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("validation_failed") from None
    if not isinstance(data, dict):
        raise ValueError("validation_failed")
    result = {}
    for key, limit in (("keywords", 30), ("dropped_sample", 10)):
        values = data.get(key, [] if key == "dropped_sample" else None)
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            raise ValueError("validation_failed")
        result[key] = [value.strip() for value in values if value.strip()][:limit]
    if not result["keywords"]:
        raise ValueError("validation_failed")
    return result


class AIKeywordCleanMixin:
    """关键词清洗：偏好分析用 AI 把机械分词噪声词提炼成可搜索关键词。

    main 分支上这是 AIWritingService 唯一保留的生成能力；
    完整写作模块在 ai-writing 分支。
    """

    def _keyword_agent(self, db, agent_id: int | None = None) -> AIAgentConfig | None:
        enabled = [row for row in db.list_ai_agents() if row.get("enabled")]
        if agent_id is not None:
            selected = next((row for row in enabled if int(row["id"]) == int(agent_id)), None)
        else:
            selected = next((row for kind in ("keyword_clean", "general") for row in enabled
                             if row.get("task_type") == kind), enabled[0] if enabled else None)
        return self._load_agent_config(db, int(selected["id"])) if selected else None

    def keyword_clean_signature(self) -> str | None:
        with self._db() as db, db.read_transaction():
            agent = self._keyword_agent(db)
            if agent is None:
                return None
            return canonical_hash({
                "agent": asdict(agent),
                "candidates": [asdict(profile) for profile in collect_candidate_profiles(db, agent)],
                "prompt": build_keyword_clean_messages(raw_keywords=["word"], tags=["tag"]),
                "settings": _KEYWORD_CLEAN_OPTIONS,
            })

    def clean_keywords(
        self,
        raw_keywords: list[str],
        tags: list[str] | None = None,
        agent_id: int | None = None,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any] | None:
        """#10：用 AI 把机械分词得到的噪声高频词清洗成可搜索关键词（同步调用）。

        优雅降级：未配置可用 Provider/Agent、调用失败或解析失败时返回 None，
        调用方应保留原始 top_keywords 不受影响。返回
        {"keywords": [...], "dropped_sample": [...]}。

        ``is_cancelled`` 传进路由：取消或调度让位时在流式下一帧、重试退避分片或
        候选之间停下，AI 任务记 cancelled，这里返回 None；调用方自己再查一次取消
        信号决定任务终态（偏好分析在发布画像前会查）。
        """
        raw_keywords = [str(k).strip() for k in (raw_keywords or []) if str(k).strip()]
        if not raw_keywords:
            return None

        db = self._db()
        try:
            agent = self._keyword_agent(db, agent_id)
            if agent is None:
                return None
        except InterruptedError:
            raise
        except Exception as error:
            logger.warning("关键词清洗配置不可用（%s）", type(error).__name__)
            return None
        finally:
            db.close()
        try:
            return self._invoke_keyword_clean(
                agent, raw_keywords[:80], (tags or [])[:40], is_cancelled=is_cancelled,
            )
        except InterruptedError:
            raise
        except Exception as error:
            logger.warning("关键词清洗失败（%s）", type(error).__name__)
            return None

    def _invoke_keyword_clean(
        self, agent: AIAgentConfig, raw_keywords: list[str], tags: list[str],
        *, is_cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any] | None:
        raw_keywords, tags = raw_keywords[:80], tags[:40]
        invocation = normalize_text_invocation({
            "messages": build_keyword_clean_messages(raw_keywords=raw_keywords, tags=tags),
            **_KEYWORD_CLEAN_OPTIONS,
        }, agent=agent)
        deadline_at = (
            datetime.now(timezone.utc) + timedelta(seconds=_KEYWORD_CLEAN_DEADLINE_SECONDS)
        ).strftime("%Y-%m-%d %H:%M:%S")
        result, parsed = self._invoke_text(
            agent, invocation, retention_policy="keyword_compat", validator=_validate_keyword_output,
            input_data={"raw_keywords": raw_keywords, "tags": tags},
            stop_requested=is_cancelled,
            deadline_at=deadline_at,
        )
        return parsed if result.job_status == "succeeded" else None

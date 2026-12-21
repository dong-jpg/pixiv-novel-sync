from __future__ import annotations

import time
from typing import Any

from .route_snapshot import canonical_hash


_SUCCESS_TTL = 7 * 86400
_RETRY_DELAY = 6 * 3600


def _terms(words, tags):
    return sorted({canonical_hash({"kind": kind, "word": word})[:16]
                   for kind, values in (("keyword", words), ("tag", tags)) for word in values})


def refresh_keywords(db_path, stats, previous, *, has_new, stop_requested, reporter) -> dict[str, Any]:
    from .service import AIWritingService

    started = time.monotonic()
    words = [item["name"] for item in stats.get("top_keywords", [])[:80] if item.get("name")]
    tags = [item["name"] for item in stats.get("top_tags", [])[:40] if item.get("name")]
    old_terms = previous.get("refined_keywords")
    if isinstance(old_terms, list) and old_terms:
        stats["refined_keywords"] = list(old_terms)
        if "refined_keywords_dropped_sample" in previous:
            stats["refined_keywords_dropped_sample"] = previous["refined_keywords_dropped_sample"]
    saved = previous.get("keyword_clean_cache")
    cache = dict(saved) if isinstance(saved, dict) else {}

    def outcome(status: str, message: str) -> dict[str, Any]:
        if cache:
            stats["keyword_clean_cache"] = cache
        reporter.add_log("warning" if status == "failed" else "info", message)
        return {
            "keyword_clean_status": status,
            "keyword_clean_ms": round((time.monotonic() - started) * 1000),
            "keyword_clean_count": len(stats.get("refined_keywords") or []),
        }

    if not words:
        return outcome("no_input", "暂无可清洗的关键词")
    if not has_new and old_terms and not cache:
        return outcome("unchanged", "本次没有新小说，沿用已有精炼词")
    if stop_requested():
        raise InterruptedError("Task stopped by user")
    service = None
    fingerprint = None
    fallback = "沿用上次成功结果" if old_terms else "保留本地统计词"
    try:
        service = AIWritingService(db_path)
        signature = service.keyword_clean_signature()
        if signature is None:
            return outcome("disabled", f"未配置可用的关键词清洗任务，{fallback}")
        terms = _terms(words, tags)
        fingerprint = canonical_hash({"terms": terms, "config": signature})
        now = time.time()
        previous_terms = cache.get("terms") or []
        if (old_terms and cache.get("config") == signature
                and 0 <= now - float(cache.get("success_at", 0)) < _SUCCESS_TTL
                and (cache.get("success_hash") == fingerprint
                     or (min(len(terms), len(previous_terms)) >= 20
                         and len(set(terms).symmetric_difference(previous_terms)) <= 5))):
            return outcome("cached", "清洗输入与配置无明显变化，复用最近七天的成功结果")
        if cache.get("failed_hash") == fingerprint and now < float(cache.get("retry_after", 0)):
            return outcome("backoff", f"上次清洗失败，仍在重试间隔内，{fallback}")
        cleaned = service.clean_keywords(words, tags=tags, is_cancelled=stop_requested)
        if stop_requested():
            raise InterruptedError("Task stopped by user")
        if cleaned and cleaned.get("keywords") and service.keyword_clean_signature() == signature:
            stats["refined_keywords"] = cleaned["keywords"]
            stats["refined_keywords_dropped_sample"] = cleaned.get("dropped_sample", [])
            cache = {"terms": terms, "config": signature, "success_hash": fingerprint, "success_at": time.time()}
            return outcome("succeeded", f"AI 关键词清洗完成，提炼出 {len(cleaned['keywords'])} 个可搜索关键词")
    except InterruptedError:
        raise
    except Exception as error:
        reporter.add_log("warning", f"关键词清洗异常（{type(error).__name__}）")
    finally:
        if service is not None:
            service.close()
    if fingerprint:
        cache.update(failed_hash=fingerprint, retry_after=time.time() + _RETRY_DELAY)
    return outcome("failed", f"AI 关键词清洗未成功，{fallback}")

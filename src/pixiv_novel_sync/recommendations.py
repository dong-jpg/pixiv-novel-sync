from __future__ import annotations

import difflib
import logging
import math
import time
from collections.abc import Callable
from contextlib import contextmanager
from itertools import chain, zip_longest
from typing import Any

from pixivpy3 import AppPixivAPI

from .auth import PixivAuthManager
from .rate_limiter import RateLimiter
from .settings import Settings
from .storage_db import Database
from .sync.pages import field, read_list_page
from .sync.series_pages import series_cursor
from .sync.utils import positive_pixiv_id, response_is_pixiv_error_page, retry_on_pixiv_error

logger = logging.getLogger(__name__)

# 单个系列拉取章节时的安全翻页上限，避免异常或循环的 next_url 造成无限翻页
_SERIES_PAGE_SAFETY_LIMIT = 50
# 推荐条目保留最近这么多轮（之前的、仍是 new 且没有任何反馈的才清，见 prune_recommendation_items）
RECOMMENDATION_KEEP_RUNS = 30
RECOMMENDATION_BACKLOG_LIMIT = 200
SCHEDULED_MAX_ITEMS = 40
SCHEDULED_MAX_QUERIES = 8
SCHEDULED_REQUEST_LIMIT = 24
SCHEDULED_RUNTIME_SECONDS = 600
_GENERIC_OVERLAP_TAGS = {"原创", "R-18", "R-18G", "小说"}


class _RecommendationBudgetReached(Exception):
    pass


class RecommendationService:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        api: AppPixivAPI | None = None,
        stop_requested: Callable[[], bool] | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.api = api
        self.stop_requested = stop_requested
        self._run_learning = None
        self._deadline: float | None = None
        self._requests = 0
        self._series_owner: int | None = None
        self._series_updates: dict[int, tuple[int, int]] = {}
        self._stats: dict[str, Any] = {}
        # Phase 3.4: 统一限速器
        delay = float(getattr(self.settings.sync, "delay_seconds_between_pages", 1.0))
        self.rate_limiter = RateLimiter(default_delay=delay)

    @contextmanager
    def _measure(self, phase: str):
        started = time.monotonic()
        try:
            yield
        finally:
            elapsed = (time.monotonic() - started) * 1000
            self._stats[phase] = round(self._stats.get(phase, 0) + elapsed, 3)

    def _learning(self):
        if self._run_learning is not None:
            return self._run_learning
        getter = getattr(self.db, "get_preference_learning_signals", None)
        return getter() if callable(getter) else {"weights": {}, "references": {}, "active_run_id": None}

    def build_search_plan(self, profile: dict[str, Any], filters: dict[str, Any] | None = None) -> dict[str, Any]:
        filters = filters or {}
        profile_data = profile.get("profile") or profile
        strategy = profile_data.get("search_strategy") or {}
        queries: list[dict[str, Any]] = []
        seen: set[str] = set()
        learning = self._learning()
        for label, weight in sorted(learning["weights"].items(), key=lambda item: (-item[1], item[0])):
            if weight <= 0 or label in _GENERIC_OVERLAP_TAGS:
                continue
            seen.add(label)
            queries.append({"query": label, "type": "keyword", "expected_reason": "依据明确读后评价和已验证作品特征",
                            "limit": int(filters.get("per_query_limit") or 30)})
            if len(queries) >= 12:
                break
        groups = [queries]
        for query_type, key in (("tag", "primary_tags"), ("keyword", "refined_queries"), ("keyword", "broad_queries"), ("combined", "precise_queries"), ("experimental", "experimental_queries")):
            group = []
            entries = strategy.get(key) or []
            if key == "refined_queries" and not entries:
                entries = (profile.get("stats") or {}).get("refined_keywords") or []
            for query in entries:
                query = str(query).strip()
                if not query or query in seen:
                    continue
                seen.add(query)
                group.append({
                    "query": query,
                    "type": query_type,
                    "expected_reason": "基于默认偏好画像生成",
                    "limit": int(filters.get("per_query_limit") or 30),
                })
            if group:
                groups.append(group)
        max_queries = max(1, min(20, int(filters.get("max_queries") or 20)))
        if sum(map(len, groups)) > max_queries:
            offset = int(filters.get("query_offset") or 0)
            rotated = [group[offset % len(group):] + group[:offset % len(group)] for group in groups if group]
            queries = [query for row in zip_longest(*rotated) for query in row if query]
        else:
            queries = list(chain.from_iterable(groups))
        single_min_chars = max(5000, int(filters.get("single_min_chars") or 5000))
        series_min_total_chars = max(20000, int(filters.get("series_min_total_chars") or 20000))
        negative = profile_data.get("negative_preferences") or {}
        exclude_terms: list[str] = []
        seen_excluded: set[str] = set()
        for raw in (
            list(negative.get("excluded_keywords") or [])
            + list(negative.get("excluded_tags") or [])
            + list(negative.get("avoid_themes") or [])
        ):
            term = str(raw).strip()
            if term and term not in seen_excluded:
                seen_excluded.add(term)
                exclude_terms.append(term)
        return {
            "profile_id": profile.get("id"),
            "queries": queries[:max_queries],
            "exclude_terms": exclude_terms,
            "filters": {
                "single_min_chars": single_min_chars,
                "series_min_total_chars": series_min_total_chars,
                "exclude_archived": bool(filters.get("exclude_archived", True)),
                "exclude_recommended_before": bool(filters.get("exclude_recommended_before", True)),
                "exclude_muted_authors": bool(filters.get("exclude_muted_authors", True)),
                "exclude_muted_tags": bool(filters.get("exclude_muted_tags", True)),
            },
        }

    def run(
        self,
        profile_id: int | None = None,
        search_plan: dict[str, Any] | None = None,
        progress_callback: Any = None,
        claim_finalization: Callable[[], bool] | None = None,
        scheduled_inventory: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        def _emit(event_type: str, data: dict[str, Any]) -> None:
            # 进度回调兼具取消探询：回调内若检测到取消会抛 InterruptedError
            if progress_callback:
                progress_callback(event_type, data)

        profile = self.db.get_preference_profile(profile_id) if profile_id else self.db.get_default_preference_profile()
        if not profile:
            raise RuntimeError("需要先生成默认偏好画像")
        plan_options = {}
        scheduled = scheduled_inventory is not None
        inventory = scheduled_inventory or {}
        item_limit = None
        if scheduled:
            if self.stop_requested and self.stop_requested():
                raise InterruptedError("Task stopped by user")
            if inventory["profile_id"] != profile["id"]:
                raise RuntimeError("默认画像已改变，请重新生成推荐")
            item_limit = min(SCHEDULED_MAX_ITEMS, RECOMMENDATION_BACKLOG_LIMIT - inventory["backlog"])
            rotation = self.db.conn.execute(
                "SELECT count(*) FROM recommendation_runs WHERE profile_id=?", (profile["id"],)
            ).fetchone()[0]
            plan_options = {"max_queries": SCHEDULED_MAX_QUERIES, "query_offset": rotation}
        self._run_learning = None
        self._run_learning = self._learning()
        plan = (
            self._normalize_client_search_plan(search_plan)
            if search_plan
            else self.build_search_plan(profile, plan_options)
        )
        if scheduled:
            plan["queries"] = plan["queries"][:SCHEDULED_MAX_QUERIES]
        if not plan.get("queries"):
            self._run_learning = None
            return {"stats": {**inventory, "skipped_reason": "no_search_queries", "searched": 0, "saved": 0}}
        run_id = self.db.create_recommendation_run(int(profile["id"]), plan)
        stats = {**inventory, "searched": 0, "candidates": 0, "saved": 0, "filtered": 0, "errors": 0, "query_errors": 0, "candidate_errors": 0, "series_deduped": 0}
        stats.update(network_requests=0, search_ms=0, series_ms=0, score_ms=0, publish_ms=0, series_cache_hits=0)
        self._stats = stats
        self._requests = 0
        self._deadline = time.monotonic() + SCHEDULED_RUNTIME_SECONDS if scheduled else None
        # 原子发布：先在内存收集全部候选，全部生成完成后再单事务写入。
        # 中途异常/取消不落任何 item，不会用半截结果覆盖上一轮推荐。
        pending_items: list[dict[str, Any]] = []
        try:
            _emit("phase", {"phase": "登录 Pixiv"})
            self._series_owner = getattr(getattr(self.settings, 'pixiv', None), 'user_id', None) if scheduled else None
            api = self.api or self._login_api()
            if (scheduled and callable(getattr(self.db, 'cached_recommendation_series', None))
                    and callable(getattr(self.db, 'cache_recommendation_series', None))):
                try:
                    self._series_owner = positive_pixiv_id(self._series_owner)
                except ValueError:
                    self._series_owner = None
            else:
                self._series_owner = None
            filter_state = self.db.get_recommendation_filter_state()
            existing_items = list(self.db.get_recent_recommendation_items(limit=100, status="new"))
            # Phase 5.6: 系列去重+memo缓存
            seen_series: set[int] = set()
            seen_novels: set[int] = set()
            series_length_cache: dict[int, tuple[int, int]] = {}

            queries = plan.get("queries") or []
            for query in queries:
                if item_limit is not None and len(pending_items) >= item_limit:
                    break
                if self._budget_reached():
                    stats["budget_exhausted"] = True
                    break
                _emit("phase", {"phase": f"搜索 [{stats['searched'] + 1}/{len(queries)}]"})
                stats["searched"] += 1
                try:
                    with self._measure('search_ms'):
                        novels = self._search_novels(
                            api,
                            query["query"],
                            int(query.get("limit") or 30),
                            _emit,
                            plan.get("exclude_terms") or [],
                            query.get("type"),
                        )
                except _RecommendationBudgetReached:
                    stats["budget_exhausted"] = True
                    break
                except InterruptedError:
                    raise
                except Exception:
                    stats["errors"] += 1
                    stats["query_errors"] += 1
                    continue
                for novel in novels:
                    if item_limit is not None and len(pending_items) >= item_limit:
                        break
                    stats["candidates"] += 1

                    # Phase 5.6: 系列去重
                    try:
                        series_id = self._series_id(novel)
                        novel_id = positive_pixiv_id(getattr(novel, "id", None))
                        if series_id and series_id in seen_series:
                            stats["series_deduped"] += 1
                            stats["filtered"] += 1
                            continue
                        if novel_id in seen_novels:
                            stats["filtered"] += 1
                            continue
                        item = self._candidate_to_item(
                            api, novel, query, profile, plan.get("filters") or {}, filter_state,
                            series_length_cache, pending_items=pending_items,
                            existing_items=existing_items,
                        )
                    except _RecommendationBudgetReached:
                        stats["budget_exhausted"] = True
                        break
                    except InterruptedError:
                        raise
                    except Exception:
                        # 单个候选的 API/数据异常不应炸掉整轮
                        stats["errors"] += 1
                        stats["candidate_errors"] += 1
                        continue
                    if item is None:
                        stats["filtered"] += 1
                        continue
                    # H3: 仅在候选项确实入选后才标记系列已见，避免首个成员被过滤时误杀整个系列
                    if series_id:
                        seen_series.add(series_id)
                    seen_novels.add(novel_id)
                    item["run_id"] = run_id
                    item["profile_id"] = int(profile["id"])
                    pending_items.append(item)
                    stats["saved"] += 1
                if stats.get("budget_exhausted"):
                    break
            if stats["errors"] > 0:
                stats["incomplete"] = True
                stats["aborted_reason"] = "search_errors"
            if stats["searched"] > 0 and stats["query_errors"] == stats["searched"]:
                raise RuntimeError("推荐搜索全部失败")
            # 发布结果与取消互斥：最后一次进度回调之后仍可能收到取消，
            # 仅靠轮询无法关闭「cancelled 但推荐已经落库」的窗口。
            _emit("_cancel_check", {})
            if self.stop_requested is not None and self.stop_requested():
                raise InterruptedError("Task stopped by user")
            if claim_finalization is not None and not claim_finalization():
                raise InterruptedError("Task stopped by user")
            # 单事务发布：全部 upsert + run 终态一起提交，失败则整体回滚
            publish_started = time.monotonic()
            with self.db.transaction():
                current = self.db.get_preference_profile(profile_id) if profile_id else self.db.get_default_preference_profile()
                if current != profile:
                    raise RuntimeError("偏好画像已改变，请重新生成推荐")
                mutes = self.db.list_recommendation_mutes()
                for kind, filter_key in (("author", "muted_authors"), ("tag", "muted_tags")):
                    if {item["mute_value"] for item in mutes if item["mute_type"] == kind} != filter_state[filter_key]:
                        raise RuntimeError("屏蔽设置已改变，请重新生成推荐")
                getter = getattr(self.db, "get_preference_learning_signals", None)
                if callable(getter):
                    current_learning = getter()
                    if any(current_learning.get(key) != self._run_learning.get(key)
                           for key in ("source_fingerprint", "active_run_id")):
                        raise RuntimeError("阅读评价或当前画像已改变，请重新生成推荐")
                for item in pending_items:
                    self.db.upsert_recommendation_item(item)
                if self._series_owner and self._series_updates:
                    self.db.cache_recommendation_series(self._series_owner, self._series_updates)
                stats['publish_ms'] = round((time.monotonic() - publish_started) * 1000, 3)
                self.db.update_recommendation_run(run_id, "succeeded", stats=stats)
            try:
                pruned = self.db.prune_recommendation_items(keep_runs=RECOMMENDATION_KEEP_RUNS, profile_id=profile["id"])
                if pruned:
                    stats["pruned_items"] = pruned
            except Exception as exc:  # 清理失败不影响本轮已发布的结果
                logger.warning("清理旧推荐条目失败: %s", exc)
            return {"run_id": run_id, "stats": stats}
        except InterruptedError:
            # 用户取消：不写任何 item，仅把 run 标记为 cancelled
            self.db.update_recommendation_run(run_id, "cancelled", stats=stats, error_message="用户取消")
            raise
        except Exception as exc:
            self.db.update_recommendation_run(run_id, "failed", stats=stats, error_message=str(exc))
            raise
        finally:
            self._run_learning = None
            self._deadline = None
            self._series_owner = None
            self._series_updates.clear()
            self._stats = {}

    def _login_api(self) -> AppPixivAPI:
        auth = PixivAuthManager(self.settings.pixiv)
        api, result = auth.login()
        if self._deadline is not None:
            self._series_owner = getattr(result, 'user_id', None) or self._series_owner
        return api

    def _page_delay(self, emit: Any = None) -> None:
        """Phase 3.4: 使用统一限速器；emit 命中取消时抛 InterruptedError"""
        if emit:
            emit("_cancel_check", {})
        self.rate_limiter.wait(stop_requested=self._check_budget if self._deadline is not None else self.stop_requested)

    def _budget_reached(self) -> bool:
        return self._deadline is not None and (
            self._requests >= SCHEDULED_REQUEST_LIMIT or time.monotonic() >= self._deadline
        )

    def _check_budget(self) -> bool:
        if self.stop_requested and self.stop_requested():
            return True
        if self._budget_reached():
            raise _RecommendationBudgetReached()
        return False

    def _request_page(self, request: Callable[..., Any], query: dict[str, Any]) -> Any:
        @retry_on_pixiv_error(max_retries=3, stop_requested=self._check_budget)
        def fetch_page():
            if self._check_budget():
                raise InterruptedError("Task stopped by user")
            self._page_delay()
            if self._check_budget():
                raise InterruptedError("Task stopped by user")
            self._requests += 1
            self._stats['network_requests'] = self._requests
            return request(**query)

        return fetch_page()

    def _normalize_client_search_plan(self, plan: dict[str, Any]) -> dict[str, Any]:
        """客户端带来的计划只保留有限条、有限长度的查询。"""
        normalized = dict(plan or {})
        queries: list[dict[str, Any]] = []
        for raw in list(normalized.get("queries") or [])[:20]:
            if isinstance(raw, str):
                raw = {"query": raw}
            if not isinstance(raw, dict):
                continue
            query = str(raw.get("query") or "").strip()[:200]
            if not query:
                continue
            raw_limit = raw.get("limit")
            if raw_limit in (None, ""):
                limit = 30
            else:
                try:
                    limit = int(raw_limit)
                except (TypeError, ValueError):
                    limit = 30
            item = dict(raw)
            item["query"] = query
            item["limit"] = min(100, max(1, limit))
            queries.append(item)
        normalized["queries"] = queries
        terms = []
        for raw in normalized.get("exclude_terms") or []:
            term = str(raw).strip()
            if term and term not in terms:
                terms.append(term[:200])
        normalized["exclude_terms"] = terms
        return normalized

    def _search_novels(
        self,
        api: AppPixivAPI,
        query: str,
        limit: int,
        emit: Any = None,
        exclude_terms: list[str] | None = None,
        query_type: str | None = None,
    ) -> list[Any]:
        results: list[Any] = []
        blocked = [term for term in (exclude_terms or []) if str(term).strip()]
        target = "keyword" if query_type == "keyword" else "partial_match_for_tags"
        next_query: dict[str, Any] | None = {"word": query, "search_target": target, "sort": "date_desc"}
        max_pages = 10  # 7.1: 翻页上限
        page_count = 0
        while next_query and len(results) < limit and page_count < max_pages:
            if emit:
                emit("_cancel_check", {})
            response = self._request_page(api.search_novel, next_query)
            if response_is_pixiv_error_page(response):
                raise RuntimeError("Pixiv 搜索返回错误响应")
            novels = list(getattr(response, "novels", []) or [])
            if not novels:  # 7.1: 空页即停
                break
            if blocked:
                novels = [novel for novel in novels if not self._hits_exclude_term(novel, blocked)]
            results.extend(novels)
            next_query = api.parse_qs(getattr(response, "next_url", None))
            page_count += 1
        return results[:limit]

    def _hits_exclude_term(self, novel: Any, terms: list[str]) -> bool:
        title = str(getattr(novel, "title", "") or "")
        caption = str(getattr(novel, "caption", "") or "")
        haystack = f"{title}\n{caption}\n{' '.join(self._tags(novel))}"
        return any(term and term in haystack for term in terms)

    def _candidate_to_item(
        self,
        api: AppPixivAPI,
        novel: Any,
        query: dict[str, Any],
        profile: dict[str, Any],
        filters: dict[str, Any],
        filter_state: dict[str, Any],
        series_length_cache: dict[int, tuple[int, int]] | None = None,
        pending_items: list[dict[str, Any]] | None = None,
        existing_items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        novel_id = int(getattr(novel, "id", 0) or 0)
        if not novel_id:
            return None
        # 7.3: 统一filter_state取值为.get(..., set())
        if filters.get("exclude_archived", True) and novel_id in filter_state.get("archived_novel_ids", set()):
            return None
        # 7.2: 修正空集回退语义 - 两个集合应该合并而非回退
        recommended = filter_state.get("recommended_novel_ids", set())
        dismissed = filter_state.get("dismissed_novel_ids", set())
        if filters.get("exclude_recommended_before", True) and (novel_id in recommended or novel_id in dismissed):
            return None

        # P1: 相似度去重
        title = str(getattr(novel, "title", "") or "")
        author_id = int(getattr(getattr(novel, "user", None), "id", 0) or 0)
        tags = self._tags(novel)
        # 屏蔽项先用本地数据排除，避免为注定丢弃的候选再拉取整个系列。
        if filters.get("exclude_muted_authors", True) and str(author_id) in filter_state.get("muted_authors", set()):
            return None
        if filters.get("exclude_muted_tags", True) and set(tags) & filter_state.get("muted_tags", set()):
            return None
        profile_data = profile.get("profile") or profile
        primary_tags = set((profile_data.get("search_strategy") or {}).get("primary_tags") or [])
        if self._is_similar_to_existing(
            title,
            author_id,
            tags,
            filters,
            pending_items=pending_items,
            existing_items=existing_items,
            ignored_tags=primary_tags | _GENERIC_OVERLAP_TAGS,
        ):
            return None

        series_id = self._series_id(novel)
        if (
            filters.get("exclude_archived", True)
            and series_id
            and self._series_has_archived_novel(series_id)
        ):
            return None
        recommended_series = filter_state.get("recommended_series_ids", set())
        dismissed_series = filter_state.get("dismissed_series_ids", set())
        if (
            filters.get("exclude_recommended_before", True)
            and series_id
            and (series_id in recommended_series or series_id in dismissed_series)
        ):
            return None
        text_length = int(getattr(novel, "text_length", 0) or 0)
        series_total_text_length = 0
        series_total_novels = 0
        item_type = "series" if series_id else "novel"
        single_min_chars = max(5000, int(filters.get("single_min_chars") or 5000))
        series_min_total_chars = max(20000, int(filters.get("series_min_total_chars") or 20000))
        if series_id:
            # Phase 5.6: 使用memo缓存避免重复API调用
            if series_length_cache is not None and series_id in series_length_cache:
                series_total_text_length, series_total_novels = series_length_cache[series_id]
            else:
                with self._measure('series_ms'):
                    series_total_text_length, series_total_novels = self._series_length(api, series_id)
                if series_length_cache is not None:
                    series_length_cache[series_id] = (series_total_text_length, series_total_novels)
            if series_total_text_length < series_min_total_chars:
                return None
        elif text_length < single_min_chars:
            return None

        author = getattr(novel, "user", None)
        author_name = str(getattr(author, "name", "") or "") if author else ""
        with self._measure('score_ms'):
            score, matched = self._score(novel, tags, profile, series_total_text_length)
        title = str(getattr(novel, "title", "") or "未命名")
        caption = str(getattr(novel, "caption", "") or "")
        matched_tags = matched.get("tags") or []
        matched_keywords = matched.get("keywords") or []
        try:
            x_restrict = max(0, int(getattr(novel, "x_restrict", 0) or 0))
        except (TypeError, ValueError):
            x_restrict = 0
        risk_notes: list[str] = []
        if x_restrict:
            risk_notes.append("包含成人限制内容")
        negative_tags = sorted({str(value) for value in matched.get("negative_tags") or []})
        negative_keywords = sorted(
            {str(value) for value in matched.get("negative_keywords") or []}
        )
        if negative_tags:
            risk_notes.append("命中负向标签：" + "、".join(negative_tags))
        if negative_keywords:
            risk_notes.append("命中负向关键词：" + "、".join(negative_keywords))
        reason_parts = []
        if matched_tags:
            reason_parts.append("命中标签：" + "、".join(matched_tags[:6]))
        if matched_keywords:
            reason_parts.append("命中关键词：" + "、".join(matched_keywords[:6]))
        learning_matches = matched.get("reading_feedback") or []
        if learning_matches:
            liked = [item["label"] for item in learning_matches if item["weight"] > 0]
            disliked = [item["label"] for item in learning_matches if item["weight"] < 0]
            if liked:
                reason_parts.append("与明确喜欢作品的特征相近：" + "、".join(liked[:6]))
            if disliked:
                risk_notes.append("与明确不喜欢作品的特征相近：" + "、".join(disliked[:6]))
        if item_type == "series":
            reason_parts.append(f"系列总字数约 {series_total_text_length} 字")
        else:
            reason_parts.append(f"单篇约 {text_length} 字")
        return {
            "item_type": item_type,
            "novel_id": novel_id,
            "series_id": series_id,
            "title": title,
            "author_id": author_id,
            "author_name": author_name,
            "caption": caption,
            "tags": tags,
            "x_restrict": x_restrict,
            "text_length": text_length,
            "series_total_text_length": series_total_text_length,
            "series_total_novels": series_total_novels,
            "total_bookmarks": int(getattr(novel, "total_bookmarks", 0) or 0),
            "total_views": int(getattr(novel, "total_view", 0) or getattr(novel, "total_views", 0) or 0),
            "score": score,
            "reason": "；".join(reason_parts),
            "matched": matched,
            "risk_notes": risk_notes,
            "source_query": query.get("query"),
            "status": "new",
        }

    def _score(self, novel: Any, tags: list[str], profile: dict[str, Any], series_total_text_length: int) -> tuple[float, dict[str, Any]]:
        profile_data = profile.get("profile") or {}
        positive = profile_data.get("positive_preferences") or {}
        negative = profile_data.get("negative_preferences") or {}  # 7.5: 接入负向偏好
        search_strategy = profile_data.get("search_strategy") or {}
        preferred_tags = set(positive.get("tags") or []) | set(search_strategy.get("primary_tags") or [])
        preferred_keywords = set(positive.get("keywords") or [])
        # 7.5: 负向偏好
        # 规范 key 为 excluded_tags/excluded_keywords（见需求文档与 preferences._build_profile
        # 的生产端）；旧的 tags/keywords 作向后兼容回退，避免历史 profile 数据失效。
        disliked_tags = set(negative.get("excluded_tags") or negative.get("tags") or [])
        disliked_keywords = set(negative.get("excluded_keywords") or negative.get("keywords") or [])

        text = f"{getattr(novel, 'title', '')}\n{getattr(novel, 'caption', '')}"
        matched_tags = [tag for tag in tags if tag in preferred_tags]
        matched_keywords = [kw for kw in preferred_keywords if kw and kw in text]

        # 7.5: 负向匹配
        negative_tags = [tag for tag in tags if tag in disliked_tags]
        negative_keywords = [kw for kw in disliked_keywords if kw and kw in text]

        score = 0.0
        score += len(matched_tags) * 12
        score += len(matched_keywords) * 6
        bookmarks = int(getattr(novel, "total_bookmarks", 0) or 0)
        if bookmarks > 0:
            score += min(11, math.log10(bookmarks + 1) * 5)
        score -= len(negative_tags) * 20
        score -= len(negative_keywords) * 10

        bias = profile_data.get("reading_bias") or {}
        preferred_authors = {str(item) for item in (bias.get("preferred_authors") or []) if str(item)}
        author = getattr(novel, "user", None)
        author_id = int(getattr(author, "id", 0) or 0) if author else 0
        author_name = str(getattr(author, "name", "") or "") if author else ""
        if str(author_id) in preferred_authors or author_name in preferred_authors:
            score += 8
        preferred_min = max(1, int(bias.get("preferred_min_length") or 5000))
        length = series_total_text_length or int(getattr(novel, "text_length", 0) or 0)
        if length > 0:
            score += min(10, math.log1p(length / preferred_min) * 4)
        matched = {"tags": matched_tags, "keywords": matched_keywords, "negative_tags": negative_tags, "negative_keywords": negative_keywords}
        learning = self._learning()
        explicit = [{"label": label, "weight": weight,
                     "sources": learning["references"].get(label, [])}
                    for label, weight in learning["weights"].items()
                    if label not in _GENERIC_OVERLAP_TAGS and (label in tags or label in text)]
        if explicit:
            score += max(-40, min(40, sum(item["weight"] * 8 for item in explicit)))
            matched["reading_feedback"] = explicit
            matched["preference_summary_id"] = learning["active_run_id"]
            matched["feedback_fingerprint"] = learning["source_fingerprint"]
        return round(score, 2), matched

    def _series_has_archived_novel(self, series_id: int) -> bool:
        row = self.db.conn.execute(
            "SELECT 1 FROM novels WHERE series_id = ? LIMIT 1",
            (series_id,),
        ).fetchone()
        return row is not None

    def _series_id(self, novel: Any) -> int | None:
        series = getattr(novel, "series", None)
        value = getattr(series, "id", None) if series else getattr(novel, "series_id", None)
        try:
            number = int(value or 0)
        except (TypeError, ValueError):
            number = 0
        return number or None

    def _series_length(self, api: AppPixivAPI, series_id: int) -> tuple[int, int]:
        if self._series_owner:
            cached = self.db.cached_recommendation_series(self._series_owner, series_id)
            if cached:
                self._stats['series_cache_hits'] += 1
                return cached
        total_length = 0
        expected = None
        cacheable = True
        seen_ids: set[int] = set()
        cursor = 0
        for _ in range(_SERIES_PAGE_SAFETY_LIMIT):
            query = {"series_id": series_id}
            if cursor:
                query["last_order"] = str(cursor)
            response = self._request_page(api.novel_series, query)
            if response_is_pixiv_error_page(response):
                raise RuntimeError("Pixiv 系列返回错误响应")
            novels, identifiers, next_url = read_list_page(response, "novels")
            detail = field(response, 'novel_series_detail')
            for key in ('id', 'series_id'):
                identity = field(detail, key)
                if identity is not None and positive_pixiv_id(identity) != series_id:
                    raise ValueError('系列详情与请求不匹配')
            declared = field(detail, 'content_count')
            if declared is not None:
                count = positive_pixiv_id(declared)
                if expected is not None and expected != count:
                    raise ValueError('系列分页期间章节数发生变化')
                expected = count
            if seen_ids.intersection(identifiers):
                raise ValueError("系列分页重复章节")
            seen_ids.update(identifiers)
            for item in novels:
                length = self._novel_text_length(item)
                if length <= 0:
                    cacheable = False
                total_length += length
            cursor = series_cursor(next_url, series_id, cursor)
            if cursor is None:
                if expected is not None and len(seen_ids) != expected:
                    raise ValueError('系列实际章节数与声明不一致')
                if self._series_owner and expected and cacheable and 0 < total_length < 2**63:
                    self._series_updates[series_id] = (total_length, len(seen_ids))
                return total_length, len(seen_ids)
        raise ValueError("系列分页达到上限，尚未取全目录")

    def _novel_text_length(self, item: Any) -> int:
        if isinstance(item, dict):
            value = item.get("text_length") or item.get("textLength") or 0
        else:
            value = getattr(item, "text_length", 0) or getattr(item, "textLength", 0) or 0
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    def _tags(self, novel: Any) -> list[str]:
        tags: list[str] = []
        for item in list(getattr(novel, "tags", []) or []):
            if isinstance(item, str):
                value = item.strip()
            elif isinstance(item, dict):
                value = str(item.get("name") or item.get("tag") or "").strip()
            else:
                value = str(getattr(item, "name", "") or "").strip()
            if value:
                tags.append(value)
        return tags

    def _is_similar_to_existing(
        self,
        title: str,
        author_id: int,
        tags: list[str],
        filters: dict[str, Any],
        pending_items: list[dict[str, Any]] | None = None,
        existing_items: list[dict[str, Any]] | None = None,
        ignored_tags: set[str] | None = None,
    ) -> bool:
        """检测与已推荐项目的相似度,避免重复推荐

        pending_items: 本轮尚未落库的内存候选（原子发布模式下同一轮内的去重依据）。
        existing_items: run() 开头加载的一轮快照，避免每个候选再查一次库。
        """
        threshold = float(filters.get("similarity_threshold", 0.8))
        if existing_items is None:
            existing = self.db.get_recent_recommendation_items(limit=100, status="new")
        else:
            existing = existing_items
        ignore = ignored_tags or set()
        candidate_tags = set(tags) - ignore

        for item in chain(existing, pending_items or []):
            if item.get("author_id") != author_id:
                continue
            similarity = difflib.SequenceMatcher(None, title, str(item.get("title") or "")).ratio()
            if similarity >= threshold:
                return True
            existing_tags = set(item.get("tags") or []) - ignore
            common_tags = candidate_tags & existing_tags
            if len(common_tags) >= 3 and existing_tags and len(common_tags) / len(existing_tags) >= 0.7:
                return True

        return False

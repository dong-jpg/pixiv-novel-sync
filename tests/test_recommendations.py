from pathlib import Path
from types import SimpleNamespace

import pytest

from pixiv_novel_sync.models import NovelTextRecord, SourceRecord
from pixiv_novel_sync.preferences import PreferenceAnalyzer
from pixiv_novel_sync.recommendations import RecommendationService, _SERIES_PAGE_SAFETY_LIMIT
from pixiv_novel_sync.settings import PixivSettings, Settings, StorageSettings, SyncSettings
from pixiv_novel_sync.storage_db import Database


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        pixiv=PixivSettings(refresh_token="", access_token=None, proxy=None, timeout=30, verify_ssl=True, user_id=None),
        sync=SyncSettings(
            enabled=True,
            initial_manual_only=False,
            download_assets=False,
            write_markdown=True,
            write_raw_text=True,
            bookmark_restricts=["public"],
            max_items_per_run=None,
            max_pages_per_run=None,
            delay_seconds_between_items=0,
            delay_seconds_between_pages=0,
        ),
        storage=StorageSettings(public_dir=tmp_path / "public", private_dir=tmp_path / "private", db_path=tmp_path / "rec.db"),
    )


def test_page_delay_forwards_stop_requested(tmp_path: Path, monkeypatch) -> None:
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    stop_requested = lambda: True
    service = RecommendationService(
        db,
        make_settings(tmp_path),
        stop_requested=stop_requested,
    )
    observed: list[dict[str, object]] = []
    monkeypatch.setattr(
        service.rate_limiter,
        "wait",
        lambda **kwargs: observed.append(kwargs),
    )

    service._page_delay()

    assert observed == [{"stop_requested": stop_requested}]
    db.close()


def test_profile_update_rejects_unknown_fields_and_the_only_default(tmp_path: Path):
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    profile_id = db.create_preference_profile({
        "name": "默认", "source_scope": {}, "stats": {}, "profile": {}, "is_default": True,
    })
    with pytest.raises(ValueError, match="未知字段"):
        db.update_preference_profile(profile_id, {"nope": 1})
    with pytest.raises(ValueError, match="唯一的默认"):
        db.update_preference_profile(profile_id, {"is_default": False})
    db.update_preference_profile(profile_id, {"name": "改名"})
    assert db.get_preference_profile(profile_id)["name"] == "改名"

    run_id = db.create_recommendation_run(profile_id, {"queries": []})
    item_id = db.upsert_recommendation_item({
        "run_id": run_id, "profile_id": profile_id, "item_type": "novel",
        "novel_id": 42, "title": "链接", "tags": [], "score": 1, "matched": {},
    })
    item = db.get_recommendation_item(item_id)
    assert item["source_url"] == "https://www.pixiv.net/novel/show.php?id=42"
    db.close()


def test_min_text_length_change_rebuilds_the_accumulator(tmp_path: Path):
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    db.merge_preference_batch(
        {"keyword": {"旧词": 3}},
        {"novel_count": 2, "series_novel_count": 0, "total_chars": 4000, "length_buckets": {}, "source_dist": {}, "x_restrict_dist": {}},
        [1, 2],
        1000,
    )
    db.merge_preference_batch(
        {"keyword": {"新词": 1}},
        {"novel_count": 1, "series_novel_count": 0, "total_chars": 2000, "length_buckets": {}, "source_dist": {}, "x_restrict_dist": {}},
        [3],
        5000,
    )
    acc = db.get_preference_accumulator()
    assert acc["min_text_length"] == 5000
    assert acc["novel_count"] == 1
    assert db.top_preference_terms("keyword", 10) == [{"name": "新词", "count": 1}]
    db.close()


def test_preference_samples_and_remaining_count_skip_whitespace_only_bodies(tmp_path):
    with Database(tmp_path / 'rec.db') as db:
        db.init_schema()
        for identity, text in ((1, '\n　 \t'), (2, '正文')):
            db.conn.execute(
                """INSERT INTO novels(novel_id, user_id, title, visible, restrict_value, x_restrict,
                       text_length, total_bookmarks, total_views, tags_json, raw_json, meta_hash)
                   VALUES (?, 1, '书名', 1, 'public', 0, 1200, 0, 0, '[]', '{}', 'hash')""",
                (identity,),
            )
            db.upsert_novel_text(NovelTextRecord(identity, text, None, 'hash'))
        db.upsert_source(SourceRecord(2, 'bookmark_public', '1'))
        db.upsert_source(SourceRecord(2, 'user_backup', '1'))
        assert db.count_unanalyzed_preference_rows() == 1
        assert [row['novel_id'] for row in db.fetch_preference_source_rows()] == [2]
        batch = db.fetch_unanalyzed_preference_rows(batch_size=1)
        assert [row['novel_id'] for row in batch] == [2]
        assert set(batch[0]['source_types'].split(',')) == {'bookmark_public', 'user_backup'}


def test_recommendation_page_counts_and_lists_the_same_snapshot(tmp_path):
    with Database(tmp_path / 'rec.db') as reader, Database(tmp_path / 'rec.db') as writer:
        reader.init_schema()
        profile = reader.create_preference_profile({'name': '测试'})
        run = reader.create_recommendation_run(profile, {})
        item = reader.upsert_recommendation_item({
            'run_id': run, 'profile_id': profile, 'item_type': 'novel', 'novel_id': 42,
        })

        def dismiss_before_page_fetch(statement):
            if 'SELECT * FROM recommendation_items' in statement:
                writer.update_recommendation_item_status(item, 'dismissed')

        reader.conn.set_trace_callback(dismiss_before_page_fetch)
        try:
            page = reader.list_recommendation_items_paged()
        finally:
            reader.conn.set_trace_callback(None)
        assert page['total'] == len(page['items']) == 1
        assert reader.list_recommendation_items_paged()['total'] == 0


def test_preferences_page_keeps_running_jobs_in_the_background() -> None:
    text = Path("src/pixiv_novel_sync/templates/dashboard_preferences.html").read_text(encoding="utf-8")
    assert "任务超时" not in text
    assert "仍在后台运行" in text
    assert "result.stats?.stats?.saved" in text
    assert "result.error || result.message" in text
    assert "pageLoading" in text
    assert "排队中" in text


def test_build_search_plan_from_profile(tmp_path: Path):
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    service = RecommendationService(db, make_settings(tmp_path))
    profile = {
        "id": 1,
        "profile": {
            "search_strategy": {
                "primary_tags": ["甜文", "冒险"],
                "broad_queries": ["甜文"],
                "precise_queries": ["甜文 温柔"],
                "experimental_queries": ["冒险 温柔"],
            }
        },
    }

    plan = service.build_search_plan(profile, {"max_queries": 10, "per_query_limit": 5})

    assert plan["filters"]["single_min_chars"] == 5000
    assert plan["filters"]["series_min_total_chars"] == 20000
    assert [q["query"] for q in plan["queries"]] == ["甜文", "冒险", "甜文 温柔", "冒险 温柔"]
    assert all(q["limit"] == 5 for q in plan["queries"])
    db.close()


def test_search_plan_uses_profile_rebuilt_from_refined_keywords(tmp_path: Path):
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    analyzer = PreferenceAnalyzer(db)
    stats = {
        "novel_count": 5,
        "total_chars": 50_000,
        "series_novel_count": 0,
        "single_novel_count": 5,
        "avg_text_length": 10_000,
        "top_tags": [{"name": "校园", "count": 5}],
        "top_keywords": [{"name": "她的", "count": 20}],
        "refined_keywords": ["秘密恋爱"],
    }
    profile = {"id": 1, "profile": analyzer.build_profile(stats)}

    plan = RecommendationService(db, make_settings(tmp_path)).build_search_plan(profile)

    queries = [item["query"] for item in plan["queries"]]
    assert any("秘密恋爱" in query for query in queries)
    assert all("她的" not in query for query in queries)
    db.close()


def test_profile_queries_pair_each_tag_with_a_different_keyword(tmp_path: Path):
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    analyzer = PreferenceAnalyzer(db)
    stats = {
        "novel_count": 8,
        "total_chars": 80_000,
        "series_novel_count": 0,
        "single_novel_count": 8,
        "avg_text_length": 10_000,
        "top_tags": [{"name": f"标签{i}", "count": 10 - i} for i in range(12)],
        "top_title_keywords": [{"name": "标题词", "count": 4}],
        "top_caption_keywords": [{"name": "简介词", "count": 3}],
        "top_keywords": [{"name": "正文词", "count": 2}],
    }
    profile = analyzer.build_profile(stats)
    strategy = profile["search_strategy"]
    assert strategy["precise_queries"][0] == "标签0 标题词"
    assert strategy["precise_queries"][1] == "标签1 简介词"
    assert strategy["broad_queries"] == ["标签10", "标签11"]
    db.close()


def test_search_drops_novels_hitting_exclude_terms(tmp_path: Path):
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    service = RecommendationService(db, make_settings(tmp_path))

    class _Novel:
        def __init__(self, title: str):
            self.title = title
            self.caption = ""
            self.tags = []

    class _Api:
        def search_novel(self, **_kwargs):
            class _Response:
                novels = [_Novel("可以看"), _Novel("含禁词的故事")]
                next_url = None
            return _Response()

        def parse_qs(self, _url):
            return None

    kept = service._search_novels(_Api(), "校园", 10, exclude_terms=["禁词"])
    assert [item.title for item in kept] == ["可以看"]
    db.close()


def test_client_search_plan_is_capped(tmp_path: Path):
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    service = RecommendationService(db, make_settings(tmp_path))
    raw = {
        "queries": [{"query": "a" * 300, "limit": 500}] + [{"query": f"q{i}", "limit": 0} for i in range(25)],
        "exclude_terms": ["  不要  ", "不要"],
    }
    plan = service._normalize_client_search_plan(raw)
    assert len(plan["queries"]) == 20
    assert len(plan["queries"][0]["query"]) == 200
    assert plan["queries"][0]["limit"] == 100
    assert plan["queries"][1]["limit"] == 1
    assert plan["exclude_terms"] == ["不要"]
    db.close()


def test_build_search_plan_enforces_minimum_length_filters(tmp_path: Path):
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    service = RecommendationService(db, make_settings(tmp_path))
    profile = {"id": 1, "profile": {"search_strategy": {"primary_tags": ["甜文"]}}}

    plan = service.build_search_plan(profile, {"single_min_chars": -1, "series_min_total_chars": -1})

    assert plan["filters"]["single_min_chars"] == 5000
    assert plan["filters"]["series_min_total_chars"] == 20000
    db.close()


def test_archived_series_and_generic_tag_overlap_do_not_false_positive(tmp_path: Path):
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    db.conn.execute("INSERT INTO users (user_id, name, raw_json) VALUES (9, 'A', '{}')")
    db.conn.execute(
        """
        INSERT INTO novels (
            novel_id, title, user_id, series_id, visible, restrict_value, x_restrict,
            text_length, total_bookmarks, total_views, tags_json, raw_json, meta_hash
        ) VALUES (10, '已归档', 9, 77, 1, 'public', 0, 10, 0, 0, '[]', '{}', 'h')
        """
    )
    db.conn.commit()
    service = RecommendationService(db, make_settings(tmp_path))
    profile = {
        "profile": {
            "positive_preferences": {"tags": ["甜文"], "keywords": []},
            "search_strategy": {"primary_tags": ["甜文"]},
            "reading_bias": {"preferred_authors": ["9"], "preferred_min_length": 5000},
        }
    }
    filters = {"single_min_chars": 1000, "exclude_archived": True}
    filter_state = {
        "archived_novel_ids": set(),
        "recommended_novel_ids": set(),
        "dismissed_novel_ids": set(),
        "recommended_series_ids": set(),
        "dismissed_series_ids": set(),
        "muted_authors": set(),
        "muted_tags": set(),
    }
    archived_series = SimpleNamespace(
        id=3, text_length=8000, title="系列篇", caption="", tags=["甜文"],
        user=SimpleNamespace(id=9, name="A"), total_bookmarks=10,
        series=SimpleNamespace(id=77),
    )
    assert service._candidate_to_item(None, archived_series, {"query": "甜文"}, profile, filters, filter_state) is None

    existing = [{
        "author_id": 9,
        "title": "完全不同的标题",
        "tags": ["甜文", "原创", "R-18", "小说"],
    }]
    distinctive = SimpleNamespace(
        id=4, text_length=8000, title="另一篇", caption="",
        tags=["甜文", "原创", "R-18", "小说"],
        user=SimpleNamespace(id=9, name="A"), total_bookmarks=10,
    )
    kept = service._candidate_to_item(
        None, distinctive, {"query": "甜文"}, profile, filters, filter_state,
        existing_items=existing,
    )
    assert kept is not None

    crowded = SimpleNamespace(
        id=5, text_length=8000, title="再一篇", caption="",
        tags=["校园", "恋爱", "日常", "甜文"],
        user=SimpleNamespace(id=9, name="A"), total_bookmarks=10,
    )
    dropped = service._candidate_to_item(
        None, crowded, {"query": "甜文"}, profile, filters, filter_state,
        existing_items=[{
            "author_id": 9,
            "title": "毫不相似",
            "tags": ["校园", "恋爱", "日常", "甜文"],
        }],
    )
    assert dropped is None

    plain = SimpleNamespace(
        id=6, text_length=8000, title="作者加分", caption="", tags=["甜文"],
        user=SimpleNamespace(id=9, name="A"), total_bookmarks=10_000_000,
    )
    other = SimpleNamespace(
        id=7, text_length=8000, title="作者加分", caption="", tags=["甜文"],
        user=SimpleNamespace(id=3, name="B"), total_bookmarks=10_000_000,
    )
    preferred = service._score(plain, ["甜文"], profile, 0)
    stranger = service._score(other, ["甜文"], profile, 0)
    assert preferred[0] - stranger[0] == 8
    bookmark_only = service._score(
        SimpleNamespace(title="", caption="", total_bookmarks=10_000_000, text_length=0, user=None),
        [],
        {"profile": {}},
        0,
    )[0]
    assert bookmark_only < 12
    db.close()


def test_candidate_filters_short_single_and_scores(tmp_path: Path):
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    service = RecommendationService(db, make_settings(tmp_path))
    profile = {
        "profile": {
            "positive_preferences": {"tags": ["甜文"], "keywords": ["温柔"]},
            "search_strategy": {"primary_tags": ["甜文"]},
        }
    }
    filter_state = {"archived_novel_ids": set(), "dismissed_novel_ids": set(), "muted_authors": set(), "muted_tags": set()}
    short = SimpleNamespace(id=1, text_length=4999, title="温柔", caption="", tags=["甜文"], user=SimpleNamespace(id=9, name="A"), total_bookmarks=0)
    good = SimpleNamespace(id=2, text_length=6000, title="温柔", caption="", tags=["甜文"], user=SimpleNamespace(id=9, name="A"), total_bookmarks=200)

    assert service._candidate_to_item(None, short, {"query": "甜文"}, profile, {"single_min_chars": -1}, filter_state) is None
    item = service._candidate_to_item(None, good, {"query": "甜文"}, profile, {"single_min_chars": -1}, filter_state)

    assert item is not None
    assert item["item_type"] == "novel"
    assert item["score"] > 0
    assert item["matched"]["tags"] == ["甜文"]
    db.close()


def test_default_list_hides_dismissed_and_muted_and_author_mute_clears_new(tmp_path: Path):
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    profile_id = db.create_preference_profile({"name": "p", "source_scope": {}, "stats": {}, "profile": {}})
    run_id = db.create_recommendation_run(profile_id, {"queries": []})

    def add(novel_id: int, author_id: int, status: str, score: int) -> int:
        return db.upsert_recommendation_item({
            "run_id": run_id,
            "profile_id": profile_id,
            "item_type": "novel",
            "novel_id": novel_id,
            "author_id": author_id,
            "title": f"作品 {novel_id}",
            "tags": [],
            "score": score,
            "matched": {},
            "status": status,
        })

    kept = add(1, 9, "new", 5)
    interested = add(2, 9, "interested", 4)
    dismissed = add(3, 8, "dismissed", 9)
    muted = add(4, 7, "muted", 8)
    other_new = add(5, 8, "new", 1)

    visible = [item["id"] for item in db.list_recommendation_items()]
    assert kept in visible
    assert interested in visible
    assert other_new in visible
    assert dismissed not in visible
    assert muted not in visible
    assert [item["id"] for item in db.list_recommendation_items(status="dismissed")] == [dismissed]

    first = db.create_recommendation_mute("author", "9", "不看了")
    again = db.create_recommendation_mute("author", "9", "还是不看")
    assert first == again
    statuses = {
        item["novel_id"]: item["status"]
        for item in db.list_recommendation_items(status="muted")
    }
    assert statuses[1] == "muted"
    assert 2 not in statuses
    assert db.list_recommendation_items()[0]["novel_id"] in {2, 5}
    db.close()


def test_recommendation_item_upsert_and_mutes(tmp_path: Path):
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    profile_id = db.create_preference_profile({"name": "p", "source_scope": {}, "stats": {}, "profile": {}})
    run_id = db.create_recommendation_run(profile_id, {"queries": []})
    data = {
        "run_id": run_id,
        "profile_id": profile_id,
        "item_type": "novel",
        "novel_id": 1,
        "title": "旧标题",
        "tags": ["甜文"],
        "score": 1,
        "matched": {},
    }
    first_id = db.upsert_recommendation_item(data)
    data["title"] = "新标题"
    data["score"] = 9
    second_id = db.upsert_recommendation_item(data)

    items = db.list_recommendation_items()
    assert first_id == second_id
    assert len(items) == 1
    assert items[0]["title"] == "新标题"
    assert items[0]["score"] == 9

    mute_id = db.create_recommendation_mute("tag", "甜文")
    state = db.get_recommendation_filter_state()
    assert 1 in state["recommended_novel_ids"]
    assert 1 not in state["dismissed_novel_ids"]
    assert "甜文" in state["muted_tags"]
    db.delete_recommendation_mute(mute_id)
    assert not db.list_recommendation_mutes()
    db.close()


def test_recommendation_item_round_trips_restriction_and_risks(tmp_path: Path) -> None:
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    profile_id = db.create_preference_profile(
        {"name": "p", "source_scope": {}, "stats": {}, "profile": {}}
    )
    run_id = db.create_recommendation_run(profile_id, {"queries": []})

    item_id = db.upsert_recommendation_item(
        {
            "run_id": run_id,
            "profile_id": profile_id,
            "item_type": "novel",
            "novel_id": 11,
            "title": "受限内容",
            "tags": [],
            "score": 1,
            "matched": {},
            "x_restrict": 1,
            "risk_notes": ["包含成人限制内容"],
        }
    )

    item = db.get_recommendation_item(item_id)
    assert item is not None
    assert item["x_restrict"] == 1
    assert item["risk_notes"] == ["包含成人限制内容"]
    db.close()


def test_filter_state_tracks_recommended_and_dismissed_series(tmp_path: Path) -> None:
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    profile_id = db.create_preference_profile(
        {"name": "p", "source_scope": {}, "stats": {}, "profile": {}}
    )
    run_id = db.create_recommendation_run(profile_id, {"queries": []})
    for novel_id, series_id, status in ((11, 99, "new"), (12, 100, "dismissed")):
        db.upsert_recommendation_item(
            {
                "run_id": run_id,
                "profile_id": profile_id,
                "item_type": "series",
                "novel_id": novel_id,
                "series_id": series_id,
                "title": f"系列 {series_id}",
                "tags": [],
                "score": 1,
                "matched": {},
                "status": status,
            }
        )

    state = db.get_recommendation_filter_state()

    assert state["recommended_series_ids"] == {99, 100}
    assert state["dismissed_series_ids"] == {100}
    db.close()


def test_exclude_recommended_before_filters_any_previous_item(tmp_path: Path):
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    profile_id = db.create_preference_profile({"name": "p", "source_scope": {}, "stats": {}, "profile": {}})
    run_id = db.create_recommendation_run(profile_id, {"queries": []})
    db.upsert_recommendation_item({
        "run_id": run_id,
        "profile_id": profile_id,
        "item_type": "novel",
        "novel_id": 42,
        "title": "已推荐",
        "tags": [],
        "score": 1,
        "matched": {},
        "status": "new",
    })
    service = RecommendationService(db, make_settings(tmp_path))
    novel = SimpleNamespace(id=42, text_length=6000, title="已推荐", caption="", tags=[], user=SimpleNamespace(id=1, name="A"))

    item = service._candidate_to_item(
        None,
        novel,
        {"query": "x"},
        {"profile": {}},
        {"exclude_recommended_before": True},
        db.get_recommendation_filter_state(),
    )

    assert item is None
    db.close()


def test_previous_series_filters_different_member_before_detail_lookup(tmp_path: Path) -> None:
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    profile_id = db.create_preference_profile(
        {"name": "p", "source_scope": {}, "stats": {}, "profile": {}}
    )
    previous_run_id = db.create_recommendation_run(profile_id, {"queries": []})
    db.upsert_recommendation_item(
        {
            "run_id": previous_run_id,
            "profile_id": profile_id,
            "item_type": "series",
            "novel_id": 11,
            "series_id": 99,
            "title": "旧成员",
            "author_id": 1,
            "tags": [],
            "score": 1,
            "matched": {},
        }
    )
    candidate = SimpleNamespace(
        id=12,
        text_length=6000,
        title="不同的新成员",
        caption="",
        tags=[],
        user=SimpleNamespace(id=2, name="B"),
        total_bookmarks=10,
        series=SimpleNamespace(id=99),
    )

    class FakeApi:
        def __init__(self) -> None:
            self.series_detail_calls = 0

        def search_novel(self, **kwargs):
            return SimpleNamespace(novels=[candidate], next_url=None)

        def novel_series(self, **kwargs):
            self.series_detail_calls += 1
            return SimpleNamespace(
                novels=[SimpleNamespace(text_length=25_000)],
                next_url=None,
            )

        def parse_qs(self, url):
            return None

    api = FakeApi()
    service = RecommendationService(db, make_settings(tmp_path), api=api)
    result = service.run(
        profile_id=profile_id,
        search_plan={
            "queries": [{"query": "新成员", "limit": 1}],
            "filters": {
                "exclude_archived": True,
                "exclude_recommended_before": True,
                "exclude_muted_authors": True,
                "exclude_muted_tags": True,
                "series_min_total_chars": 20_000,
            },
        },
    )

    assert result["stats"]["saved"] == 0
    assert api.series_detail_calls == 0
    db.close()


def test_candidate_exposes_restriction_and_preference_risks(tmp_path: Path) -> None:
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    service = RecommendationService(db, make_settings(tmp_path))
    profile = {
        "profile": {
            "negative_preferences": {
                "excluded_tags": ["禁忌标签"],
                "excluded_keywords": ["冲突情节"],
            }
        }
    }
    novel = SimpleNamespace(
        id=22,
        text_length=6000,
        title="包含冲突情节的标题",
        caption="",
        tags=["禁忌标签"],
        user=SimpleNamespace(id=3, name="C"),
        total_bookmarks=0,
        x_restrict=1,
    )

    item = service._candidate_to_item(
        None,
        novel,
        {"query": "x"},
        profile,
        {"single_min_chars": 5000},
        {
            "archived_novel_ids": set(),
            "recommended_novel_ids": set(),
            "dismissed_novel_ids": set(),
            "recommended_series_ids": set(),
            "dismissed_series_ids": set(),
            "muted_authors": set(),
            "muted_tags": set(),
        },
    )

    assert item is not None
    assert item["x_restrict"] == 1
    assert item["risk_notes"] == [
        "包含成人限制内容",
        "命中负向标签：禁忌标签",
        "命中负向关键词：冲突情节",
    ]
    db.close()


@pytest.mark.parametrize("failure, expected_calls", [("cursor", 2), ("duplicate", 2), ("overflow", _SERIES_PAGE_SAFETY_LIMIT)])
def test_series_length_rejects_invalid_pagination(tmp_path: Path, failure, expected_calls):
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    service = RecommendationService(db, make_settings(tmp_path))

    class LoopingApi:
        def __init__(self) -> None:
            self.calls = 0

        def novel_series(self, **kwargs):
            self.calls += 1
            identity = 1 if failure == "duplicate" else self.calls
            cursor = 1 if failure == "cursor" else self.calls
            return {"novels": [{"id": identity, "text_length": 1000}],
                    "next_url": f"https://app-api.pixiv.net/v2/novel/series?series_id=1&last_order={cursor}"}

    api = LoopingApi()
    with pytest.raises(ValueError):
        service._series_length(api, 1)
    assert api.calls == expected_calls
    db.close()


def test_series_length_validates_and_advances_real_cursor(tmp_path):
    service = RecommendationService(None, make_settings(tmp_path))
    calls = []

    def novel_series(series_id, last_order=None):
        calls.append((series_id, last_order))
        return {"novels": [{"id": len(calls), "text_length": 500}],
                "next_url": None if last_order else "https://app-api.pixiv.net/v2/novel/series?series_id=4&last_order=3"}

    assert service._series_length(SimpleNamespace(novel_series=novel_series), 4) == (1000, 2)
    assert calls == [(4, None), (4, "3")]
    assert service.rate_limiter.default_delay == 0


@pytest.fixture
def scheduled_series(tmp_path):
    settings = make_settings(tmp_path)
    settings.pixiv.user_id = 7
    with Database(tmp_path / 'rec.db') as db:
        db.init_schema()
        profile_id = db.create_preference_profile({'name': '默认', 'is_default': True})
        candidate = SimpleNamespace(id=101, series=SimpleNamespace(id=17), title='候选系列')
        api = SimpleNamespace(
            search_novel=lambda **kwargs: SimpleNamespace(novels=[candidate], next_url=None),
            parse_qs=lambda url: None,
            novel_series=lambda **kwargs: {
                'novel_series_detail': {'id': 17, 'content_count': 1},
                'novels': [{'id': 101, 'text_length': 1000}], 'next_url': None,
            },
        )
        yield SimpleNamespace(db=db, api=api, settings=settings, inventory={'profile_id': profile_id, 'backlog': 0},
                              plan={'queries': ['标签']})


def _run_scheduled_series(case, **kwargs):
    return RecommendationService(case.db, case.settings, api=case.api).run(
        search_plan=case.plan, scheduled_inventory=case.inventory, **kwargs,
    )['stats']


def test_series_cache_scopes_to_owner_expires_and_manual_search_stays_live(scheduled_series):
    case = scheduled_series
    first = _run_scheduled_series(case)
    assert first['network_requests'] == 2 and first['series_cache_hits'] == 0
    cached = _run_scheduled_series(case)
    assert cached['network_requests'] == cached['series_cache_hits'] == 1
    live = RecommendationService(case.db, case.settings, api=case.api).run(search_plan=case.plan)['stats']
    assert live['network_requests'] == 2 and live['series_cache_hits'] == 0
    case.settings.pixiv.user_id = 8
    assert _run_scheduled_series(case)['network_requests'] == 2
    case.settings.pixiv.user_id = 7
    case.db.conn.execute("UPDATE recommendation_series_cache SET checked_at=datetime('now','-37 hours')")
    assert _run_scheduled_series(case)['network_requests'] == 2
    case.settings.pixiv.user_id = None
    assert _run_scheduled_series(case)['network_requests'] == 2
    assert case.db.conn.execute('SELECT count(*) FROM recommendation_series_cache').fetchone()[0] == 1


def test_series_cache_and_run_are_published_together_with_measured_stats(scheduled_series, monkeypatch):
    from pixiv_novel_sync import recommendations

    case = scheduled_series
    clock = iter(range(1000))
    monkeypatch.setattr(recommendations, 'time', SimpleNamespace(monotonic=lambda: next(clock)))
    case.api.novel_series = lambda **kwargs: {
        'novel_series_detail': {'content_count': '2'},
        'novels': [{'id': 101, 'text_length': 21_000}, {'id': 102, 'text_length': 700}], 'next_url': None,
    }
    stats = _run_scheduled_series(case)
    assert stats['saved'] == 1
    assert all(stats[key] > 0 for key in ('search_ms', 'score_ms', 'publish_ms', 'series_ms'))
    assert stats == case.db.list_recommendation_runs()[0]['stats']
    assert case.db.cached_recommendation_series(7, 17) == (21_700, 2)


@pytest.mark.parametrize('invalid', ['count', 'missing_count', 'wrong_id', 'missing_length', 'truncated'])
def test_unverified_series_statistics_are_not_persisted(scheduled_series, invalid):
    case = scheduled_series
    page = case.api.novel_series()
    if invalid == 'count':
        page['novel_series_detail']['content_count'] = 3
    elif invalid == 'missing_count':
        page.pop('novel_series_detail')
    elif invalid == 'wrong_id':
        page['novel_series_detail']['id'] = 18
    elif invalid == 'missing_length':
        page['novels'][0].pop('text_length')
    else:
        page.pop('next_url')
    case.api.novel_series = lambda **kwargs: page
    stats = _run_scheduled_series(case)
    assert stats['saved'] == 0 and stats['network_requests'] == 2
    if invalid in ('count', 'wrong_id', 'truncated'):
        assert stats['incomplete'] and stats['candidate_errors'] == 1
    assert case.db.cached_recommendation_series(7, 17) is None


def test_cancelled_or_rolled_back_publish_does_not_seed_series_cache(scheduled_series, monkeypatch):
    case = scheduled_series
    with pytest.raises(InterruptedError):
        _run_scheduled_series(case, claim_finalization=lambda: False)
    assert case.db.cached_recommendation_series(7, 17) is None
    assert case.db.list_recommendation_runs()[0]['stats']['network_requests'] == 2
    original = case.db.update_recommendation_run

    def reject_success(run_id, status, **kwargs):
        if status == 'succeeded':
            raise RuntimeError('发布被中断')
        original(run_id, status, **kwargs)

    monkeypatch.setattr(case.db, 'update_recommendation_run', reject_success)
    with pytest.raises(RuntimeError, match='发布被中断'):
        _run_scheduled_series(case)
    assert case.db.cached_recommendation_series(7, 17) is None


def test_series_cache_capacity_evicts_oldest_entries_across_accounts(scheduled_series, monkeypatch):
    from pixiv_novel_sync.storage import recommendations

    monkeypatch.setattr(recommendations, 'SERIES_CACHE_LIMIT', 2)
    db = scheduled_series.db
    db.cache_recommendation_series(7, {1: (1000, 2), 2: (3000, 5)})
    db.cache_recommendation_series(8, {3: (800, 1)})
    assert db.cached_recommendation_series(7, 1) is None
    assert db.cached_recommendation_series(7, 2) == (3000, 5)
    assert db.cached_recommendation_series(8, 3) == (800, 1)


def test_plan_reserves_refined_terms_and_rotates_when_truncated(tmp_path):
    with Database(tmp_path / "rec.db") as db:
        db.init_schema()
        service = RecommendationService(db, make_settings(tmp_path))
        profile = {"profile": {"search_strategy": {
            "primary_tags": [f"tag{index}" for index in range(20)],
            "precise_queries": [f"title{index}" for index in range(12)],
        }}, "stats": {"refined_keywords": [f"cleaned{index}" for index in range(12)]}}
        first = service.build_search_plan(profile, {"max_queries": 8})["queries"]
        second = service.build_search_plan(profile, {"max_queries": 8, "query_offset": 1})["queries"]
        assert len(first) == 8 and first != second
        assert {entry["type"] for entry in first} == {"tag", "combined", "keyword"}
        assert any(entry["query"] == "cleaned0" for entry in first)


def test_run_accepts_progress_callback_and_reports_progress(tmp_path: Path):
    """C1: run() 必须接受 progress_callback（Web 推荐 job 走这条路径）。"""
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    profile_id = db.create_preference_profile({
        "name": "default", "source_scope": {}, "stats": {},
        "profile": {"search_strategy": {"primary_tags": ["甜文"]}},
    })
    service = RecommendationService(db, make_settings(tmp_path))

    good = SimpleNamespace(
        id=2, text_length=6000, title="温柔", caption="", tags=["甜文"],
        user=SimpleNamespace(id=9, name="A"), total_bookmarks=200, series=None, series_id=None,
    )

    class FakeApi:
        def search_novel(self, **kwargs):
            return SimpleNamespace(novels=[good], next_url=None)

        def parse_qs(self, url):
            return None

    service.api = FakeApi()

    events: list[str] = []

    def progress_callback(event_type, data):
        events.append(event_type)

    result = service.run(profile_id=profile_id, progress_callback=progress_callback)

    assert "run_id" in result and "stats" in result
    assert result["stats"]["saved"] == 1
    # 至少发出过 phase 进度事件
    assert "phase" in events
    db.close()


def test_scheduled_request_budget_counts_retries_and_keeps_previous_results(tmp_path, monkeypatch):
    from pixiv_novel_sync import recommendations

    monkeypatch.setattr(recommendations, "SCHEDULED_REQUEST_LIMIT", 3)
    monkeypatch.setattr("pixiv_novel_sync.sync.utils.cancellable_sleep", lambda *args: None)
    calls = []

    def search_novel(**kwargs):
        calls.append(kwargs["word"])
        if len(calls) == 2:
            raise RuntimeError("network timeout")
        return SimpleNamespace(novels=[SimpleNamespace(id=1, text_length=6000, title="阅读")], next_url=None)

    with Database(tmp_path / "rec.db") as db:
        db.init_schema()
        profile_id = db.create_preference_profile({"name": "默认", "is_default": True})
        api = SimpleNamespace(search_novel=search_novel, parse_qs=lambda url: None)
        service = RecommendationService(db, make_settings(tmp_path), api=api)
        result = service.run(
            search_plan={"queries": ["校园", "冒险", "音乐"]},
            scheduled_inventory={"profile_id": profile_id, "backlog": 0, "expired_items": 0},
        )["stats"]
        assert calls == ["校园", "冒险", "冒险"]
        assert result["network_requests"] == 3
        assert result["searched"] == 2
        assert result["budget_exhausted"] is True
        assert result["saved"] == len(db.list_recommendation_items()) == 1


def test_scheduled_deadline_checked_during_page_delay_and_cancellation_wins(tmp_path, monkeypatch):
    from pixiv_novel_sync import recommendations

    with Database(tmp_path / "rec.db") as db:
        db.init_schema()
        profile_id = db.create_preference_profile({"name": "默认", "is_default": True})
        scheduled = {"profile_id": profile_id, "backlog": 0, "expired_items": 0}
        clock = SimpleNamespace(now=0, cancelled=False)
        monkeypatch.setattr(recommendations, "time", SimpleNamespace(monotonic=lambda: clock.now))
        api = SimpleNamespace(search_novel=lambda **kwargs: pytest.fail("过期后不应发起网络请求"))
        service = RecommendationService(db, make_settings(tmp_path), api=api, stop_requested=lambda: clock.cancelled)

        def delay(*, stop_requested):
            clock.now += recommendations.SCHEDULED_RUNTIME_SECONDS
            if stop_requested():
                raise InterruptedError("cancelled")
            pytest.fail("达到预算后应中断限速等待")

        monkeypatch.setattr(service.rate_limiter, "wait", delay)
        result = service.run(search_plan={"queries": ["校园"]}, scheduled_inventory=scheduled)["stats"]
        assert result["budget_exhausted"] and result["network_requests"] == 0
        clock.cancelled = True
        with pytest.raises(InterruptedError):
            service.run(search_plan={"queries": ["校园"]}, scheduled_inventory=scheduled)


@pytest.mark.parametrize("change", ["mute", "profile"])
def test_recommendation_does_not_publish_over_concurrent_preferences(tmp_path, change):
    with Database(tmp_path / "rec.db") as db:
        db.init_schema()
        profile_id = db.create_preference_profile({"name": "默认", "is_default": True})
        novel = SimpleNamespace(id=1, text_length=6000, title="阅读", tags=["校园"])
        api = SimpleNamespace(search_novel=lambda **kwargs: SimpleNamespace(novels=[novel], next_url=None),
                              parse_qs=lambda url: None)
        service = RecommendationService(db, make_settings(tmp_path), api=api)

        def change_before_publish():
            if change == "mute":
                db.create_recommendation_mute("tag", "校园")
            else:
                db.update_preference_profile(profile_id, {"name": "已修改"})
            return True

        with pytest.raises(RuntimeError, match="已改变"):
            service.run(search_plan={"queries": ["校园"]}, claim_finalization=change_before_publish)
        assert db.list_recommendation_items() == []
        assert db.list_recommendation_runs()[0]["status"] == "failed"


def test_run_progress_callback_can_cancel(tmp_path: Path):
    """C1: progress_callback 抛 InterruptedError 时 run() 应中断并将 run 标记为 failed。"""
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    profile_id = db.create_preference_profile({
        "name": "default", "source_scope": {}, "stats": {},
        "profile": {"search_strategy": {"primary_tags": ["甜文", "冒险"]}},
    })
    service = RecommendationService(db, make_settings(tmp_path))

    class FakeApi:
        def search_novel(self, **kwargs):
            return SimpleNamespace(novels=[], next_url=None)

        def parse_qs(self, url):
            return None

    service.api = FakeApi()

    def progress_callback(event_type, data):
        # 首个 phase 事件即请求取消
        raise InterruptedError("stop")

    with pytest.raises(InterruptedError):
        service.run(profile_id=profile_id, progress_callback=progress_callback)
    db.close()


def test_archived_membership_is_lazy_and_correct(tmp_path: Path):
    """5.3: archived_novel_ids 走主键索引 EXISTS 惰性判断,而非全表载入 set。"""
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    # 归档一本小说 novel_id=100
    from pixiv_novel_sync.models import NovelRecord
    db.upsert_novel(NovelRecord(
        novel_id=100, user_id=1, series_id=None, title="已归档", caption=None,
        visible=True, restrict="public", x_restrict=0, text_length=6000,
        total_bookmarks=0, total_views=0, cover_url=None, tags_json="[]",
        create_date=None, raw_json="{}", meta_hash="h",
    ))

    state = db.get_recommendation_filter_state()
    archived = state["archived_novel_ids"]

    # 不是真 set,但 `in` 语义照常工作
    assert not isinstance(archived, set)
    assert 100 in archived          # 已归档命中
    assert 999 not in archived      # 未归档不命中
    assert 100 in archived          # 命中结果走缓存,重复判断不重复打库
    assert "bad" not in archived    # 非法值安全返回 False

    # _candidate_to_item 应据此过滤掉已归档候选
    service = RecommendationService(db, make_settings(tmp_path))
    novel = SimpleNamespace(id=100, text_length=6000, title="t", caption="", tags=[], user=SimpleNamespace(id=1, name="A"))
    item = service._candidate_to_item(
        None, novel, {"query": "x"}, {"profile": {}},
        {"exclude_archived": True}, state,
    )
    assert item is None
    db.close()


def test_failed_run_never_changes_visible_recommendations(tmp_path: Path):
    """原子发布: 运行中途失败/取消时,不得写入任何 item,上一轮推荐保持原样。"""
    import pytest

    db = Database(tmp_path / "rec.db")
    db.init_schema()
    profile_id = db.create_preference_profile({
        "name": "default", "source_scope": {}, "stats": {},
        "profile": {"search_strategy": {"primary_tags": ["甜文", "冒险"]}},
    })
    # 上一轮已有的可见推荐
    old_run = db.create_recommendation_run(profile_id, {"queries": []})
    db.upsert_recommendation_item({
        "run_id": old_run, "profile_id": profile_id, "item_type": "novel",
        "novel_id": 1, "title": "旧推荐", "tags": [], "score": 5, "matched": {}, "status": "new",
    })
    db.update_recommendation_run(old_run, "succeeded")

    good = SimpleNamespace(
        id=2, text_length=6000, title="新候选", caption="", tags=["甜文"],
        user=SimpleNamespace(id=9, name="A"), total_bookmarks=200, series=None, series_id=None,
    )

    class FakeApi:
        def search_novel(self, **kwargs):
            return SimpleNamespace(novels=[good], next_url=None)

        def parse_qs(self, url):
            return None

    service = RecommendationService(db, make_settings(tmp_path), api=FakeApi())

    calls = {"n": 0}

    def cancel_after_first_query(event_type, data):
        # 第一个查询产出候选后,在第二个 phase 事件取消
        if event_type == "phase":
            calls["n"] += 1
            if calls["n"] >= 3:  # 登录 + 第1查询 + 第2查询
                raise InterruptedError("stop")

    with pytest.raises(InterruptedError):
        service.run(profile_id=profile_id, progress_callback=cancel_after_first_query)

    items = db.list_recommendation_items()
    assert [item["novel_id"] for item in items] == [1]
    assert items[0]["title"] == "旧推荐"
    latest_run = max(db.list_recommendation_runs(), key=lambda r: r["id"])
    assert latest_run["status"] == "cancelled"

    # 通用异常同样不落库,run 标记 failed
    class BoomApi:
        def search_novel(self, **kwargs):
            return SimpleNamespace(novels=[good], next_url=None)

        def parse_qs(self, url):
            return None

    service2 = RecommendationService(db, make_settings(tmp_path), api=BoomApi())
    boom = {"n": 0}

    def fail_after_first_query(event_type, data):
        if event_type == "phase":
            boom["n"] += 1
            if boom["n"] >= 3:
                raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        service2.run(profile_id=profile_id, progress_callback=fail_after_first_query)

    items = db.list_recommendation_items()
    assert [item["novel_id"] for item in items] == [1]
    assert max(db.list_recommendation_runs(), key=lambda r: r["id"])["status"] == "failed"
    db.close()


def test_cancelled_run_marks_run_cancelled_not_failed(tmp_path: Path):
    """用户取消的 run 终态应为 cancelled 而不是 failed。"""
    import pytest

    db = Database(tmp_path / "rec.db")
    db.init_schema()
    profile_id = db.create_preference_profile({
        "name": "default", "source_scope": {}, "stats": {},
        "profile": {"search_strategy": {"primary_tags": ["甜文"]}},
    })

    class FakeApi:
        def search_novel(self, **kwargs):
            return SimpleNamespace(novels=[], next_url=None)

        def parse_qs(self, url):
            return None

    service = RecommendationService(db, make_settings(tmp_path), api=FakeApi())

    def progress_callback(event_type, data):
        raise InterruptedError("stop")

    with pytest.raises(InterruptedError):
        service.run(profile_id=profile_id, progress_callback=progress_callback)

    assert max(db.list_recommendation_runs(), key=lambda r: r["id"])["status"] == "cancelled"
    db.close()


def test_partial_search_errors_mark_incomplete_but_still_publish(tmp_path: Path):
    """T1-09：部分查询失败时 run 仍 succeeded，但打上 incomplete + search_errors，好候选照常落库。

    回归：单个查询的 API 异常曾直接冒出炸掉整轮，让本可入库的候选全丢；现在
    per-query try/except 累加 errors 并继续，只要不是全败就正常发布。
    """

    db = Database(tmp_path / "rec.db")
    db.init_schema()
    profile_id = db.create_preference_profile({
        "name": "default", "source_scope": {}, "stats": {},
        "profile": {"search_strategy": {"primary_tags": ["甜文", "冒险"]}},
    })

    good = SimpleNamespace(
        id=2, text_length=6000, title="温柔", caption="", tags=["甜文"],
        user=SimpleNamespace(id=9, name="A"), total_bookmarks=200, series=None, series_id=None,
    )

    class FlakyApi:
        def __init__(self):
            self.calls = 0

        def search_novel(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return SimpleNamespace(novels=[good], next_url=None)
            raise RuntimeError("second query boom")

        def parse_qs(self, url):
            return None

    service = RecommendationService(db, make_settings(tmp_path), api=FlakyApi())
    result = service.run(profile_id=profile_id)

    assert result["stats"]["saved"] == 1
    assert result["stats"]["errors"] >= 1
    assert result["stats"]["incomplete"] is True
    assert result["stats"]["aborted_reason"] == "search_errors"
    latest_run = max(db.list_recommendation_runs(), key=lambda r: r["id"])
    assert latest_run["status"] == "succeeded"
    items = db.list_recommendation_items()
    assert [item["novel_id"] for item in items] == [2]
    db.close()


def test_all_search_queries_failing_marks_run_failed_and_publishes_nothing(tmp_path: Path):
    """T1-09：所有查询都失败时 run 标记 failed 并抛 RuntimeError，一条 item 都不落。"""
    import pytest

    db = Database(tmp_path / "rec.db")
    db.init_schema()
    profile_id = db.create_preference_profile({
        "name": "default", "source_scope": {}, "stats": {},
        "profile": {"search_strategy": {"primary_tags": ["甜文", "冒险"]}},
    })

    class BoomApi:
        def search_novel(self, **kwargs):
            raise RuntimeError("all boom")

        def parse_qs(self, url):
            return None

    service = RecommendationService(db, make_settings(tmp_path), api=BoomApi())
    with pytest.raises(RuntimeError, match="推荐搜索全部失败"):
        service.run(profile_id=profile_id)

    assert db.list_recommendation_items() == []
    latest_run = max(db.list_recommendation_runs(), key=lambda r: r["id"])
    assert latest_run["status"] == "failed"
    db.close()


def test_filter_state_includes_feedback_dismissed(tmp_path: Path):
    """recommendation_feedback 中 dismissed/muted 的记录必须并入排除集合。"""
    db = Database(tmp_path / "rec.db")
    db.init_schema()
    db.create_recommendation_feedback({
        "item_type": "novel", "novel_id": 77, "series_id": None,
        "author_id": 1, "feedback_type": "dismissed",
    })
    db.create_recommendation_feedback({
        "item_type": "series", "novel_id": None, "series_id": 88,
        "author_id": 1, "feedback_type": "dismissed",
    })
    db.create_recommendation_feedback({
        "item_type": "novel", "novel_id": 79, "series_id": None,
        "author_id": 1, "feedback_type": "interested",
    })

    state = db.get_recommendation_filter_state()

    assert 77 in state["dismissed_novel_ids"]
    assert 79 not in state["dismissed_novel_ids"]
    assert 88 in state["dismissed_series_ids"]

    # _candidate_to_item 据此过滤
    service = RecommendationService(db, make_settings(tmp_path))
    novel = SimpleNamespace(id=77, text_length=6000, title="t", caption="", tags=[], user=SimpleNamespace(id=1, name="A"))
    item = service._candidate_to_item(
        None, novel, {"query": "x"}, {"profile": {}},
        {"exclude_recommended_before": True}, state,
    )
    assert item is None
    db.close()

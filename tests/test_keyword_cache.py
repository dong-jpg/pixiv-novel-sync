from types import SimpleNamespace

import pytest

from pixiv_novel_sync.ai import keyword_cache, service


@pytest.fixture
def cleaner(monkeypatch, tmp_path):
    state = SimpleNamespace(now=1_800_000_000, config="first", calls=0, closed=0, fail=False, cancel=False)
    monkeypatch.setattr(keyword_cache.time, "time", lambda: state.now)

    class FakeAI:
        def __init__(self, db_path):
            assert db_path == tmp_path / "cache.db"

        def keyword_clean_signature(self):
            return state.config

        def clean_keywords(self, words, *, tags, is_cancelled):
            state.calls += 1
            if state.fail:
                return None
            if state.cancel:
                raise InterruptedError("cancelled")
            return {"keywords": [f"精炼词{state.calls}"]}

        def close(self):
            state.closed += 1

    monkeypatch.setattr(service, "AIWritingService", FakeAI)

    def clean(previous, words=range(25), *, has_new=True, tags=("标签",)):
        stats = {"top_keywords": [{"name": str(word)} for word in words],
                 "top_tags": [{"name": name} for name in tags]}
        result = keyword_cache.refresh_keywords(
            tmp_path / "cache.db", stats, previous, has_new=has_new, stop_requested=lambda: False,
            reporter=SimpleNamespace(add_log=lambda *args: None),
        )
        assert result["keyword_clean_count"] == len(stats.get("refined_keywords", []))
        assert result["keyword_clean_ms"] >= 0
        return result["keyword_clean_status"], stats

    return state, clean


def test_cache_reuses_unordered_and_small_deltas_without_extending_ttl(cleaner):
    state, clean = cleaner
    status, previous = clean({})
    assert status == "succeeded"
    state.now += 7 * 86400 - 1
    for words in (reversed(range(25)), range(27)):
        status, current = clean(previous, words)
        assert status == "cached"
        assert current["keyword_clean_cache"] == previous["keyword_clean_cache"]
        assert current["refined_keywords"] == ["精炼词1"]
    state.now += 1
    status, current = clean(current, has_new=False)
    assert status == "succeeded"
    assert current["refined_keywords"] == ["精炼词2"]
    assert (state.calls, state.closed) == (2, 4)


def test_cache_invalidated_by_config_large_changes_or_changes_in_short_lists(cleaner):
    state, clean = cleaner
    _, previous = clean({})
    state.config = "second"
    status, previous = clean(previous, has_new=False)
    assert status == "succeeded"
    for words, tags in ((range(31), []), (range(3), []), (range(3), ["电影"])):
        status, previous = clean(previous, words, tags=tags)
        assert status == "succeeded"
    assert state.calls == 5


def test_failed_cleaning_retries_same_input_after_backoff_even_without_new_novels(cleaner):
    state, clean = cleaner
    _, previous = clean({})
    state.fail = True
    status, failed = clean(previous, range(40))
    assert status == "failed"
    assert failed["refined_keywords"] == previous["refined_keywords"]
    assert failed["keyword_clean_cache"]["success_hash"] == previous["keyword_clean_cache"]["success_hash"]
    state.fail = False
    state.now += 6 * 3600 - 1
    assert clean(failed, range(40), has_new=False)[0] == "backoff"
    state.now += 1
    status, current = clean(failed, range(40), has_new=False)
    assert status == "succeeded"
    assert "retry_after" not in current["keyword_clean_cache"]
    assert state.calls == 3


def test_clean_cancellation_propagates_and_closes_service(cleaner):
    state, clean = cleaner
    state.cancel = True
    with pytest.raises(InterruptedError):
        clean({})
    assert state.closed == 1


def test_no_input_and_disabled_cleaner_do_not_start_generation(cleaner):
    state, clean = cleaner
    state.config = None
    assert clean({}, ())[0] == "no_input"
    assert clean({})[0] == "disabled"
    assert state.calls == 0

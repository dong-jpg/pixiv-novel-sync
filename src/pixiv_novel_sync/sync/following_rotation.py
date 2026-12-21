"""按作者扫描的兼容入口。常规关注同步使用 following_updates 的新作流。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .. import sync_engine as engine
from .following_snapshot import read_following_snapshot, save_following_snapshot
from .pages import as_object, field, required_field
from .utils import _empty_stats, _merge_stats, positive_pixiv_id, response_is_pixiv_error_page


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _counts(value):
    result = {}
    for key, raw in _mapping(value).items():
        try:
            count = int(raw)
        except (ValueError, TypeError, OverflowError):
            continue
        if count > 0:
            result[str(key)] = count
    return result


def _items(response, name):
    if response_is_pixiv_error_page(response):
        raise ValueError('关注扫描返回错误页')
    items = required_field(response, name)
    if not isinstance(items, (tuple, list)):
        raise ValueError('关注扫描列表格式无效')
    return items


class FollowingRotation:
    """每轮只维护一份进度。完成、停止或取消时统一保存已处理作者的结果。"""

    def __init__(self, service, download_assets, write_markdown, write_raw_text, progress, users_limit):
        self.service = service
        self.options = service.settings.sync
        self.output = download_assets, write_markdown, write_raw_text
        self.progress = progress
        self.limit = users_limit
        self.owner = service.settings.pixiv.user_id
        if not self.owner:
            raise RuntimeError('PIXIV_USER_ID is required to fetch following list')
        self.quota = engine._resolve_following_author_quota(service.settings)
        self.hard_cap = engine._resolve_following_run_cap(service.settings, users_limit)
        self.stats: dict[str, Any] = _empty_stats()
        self.progress_total = 0
        self.candidates = []
        self.synced_items = 0
        watermark = _mapping(service.db.get_watermark('following_novels'))
        self.max_ids = _counts(watermark.get('user_max_ids'))
        self.last_synced = {str(key): str(value) for key, value in _mapping(watermark.get('user_last_synced')).items()}
        self.fail_streak = _counts(watermark.get('user_fail_streak'))
        self.changed = False

    def _save(self):
        if self.changed:
            self.service.db.update_watermark('following_novels', {
                'last_sync_time': datetime.now(timezone.utc).isoformat(),
                'user_max_ids': self.max_ids,
                'user_last_synced': self.last_synced,
                'user_fail_streak': self.fail_streak,
            })

    def _record(self, author_key, scanned_at, finished):
        self.changed = True
        if finished:
            self.fail_streak.pop(author_key, None)
        else:
            streak = self.fail_streak.get(author_key, 0) + 1
            self.fail_streak[author_key] = streak
            if streak < engine.FOLLOWING_AUTHOR_MAX_FAIL_STREAK:
                return
            engine.logger.warning('关注作者 %s 连续 %d 次拉取作品列表失败，移到轮转队尾', author_key, streak)
        self.last_synced[author_key] = scanned_at

    def _wait(self, delay):
        if delay > 0:
            if self.progress:
                self.progress('rate_limit', {'seconds': delay})
            engine._sleep_with_progress_cancel(delay, self.progress)

    def _sync_item(self, novel, author_key, author_name):
        novel_id = positive_pixiv_id(novel.id)
        if novel_id > self.max_ids.get(author_key, 0):
            self.max_ids[author_key] = novel_id
            self.changed = True
        title = getattr(novel, 'title', f'novel_{novel_id}')
        if self.progress:
            self.progress('novel_start', {'novel_id': novel_id, 'title': title, 'author': author_name,
                                          'phase': '同步用户小说'})
        archived = self.service._archive_complete_on_disk(novel_id, *self.output)
        if archived:
            counters = {'skipped': 1, 'bookmarks': 0, 'views': 0, 'assets_downloaded': 0}
        else:
            counters = self.service._sync_novel(novel, None, *self.output, source_type='following_user_scan',
                                                source_key=author_key)
        _merge_stats(self.stats, counters)
        if counters.get('failed'):
            self.stats['incomplete'] = True
            self.stats.setdefault('aborted_reason', 'novel_sync_errors')
        if counters.get('novels', 0) > 0:
            self.synced_items += 1
        if self.progress:
            self.progress('novel_done', {
                'novel_id': novel_id, 'title': title, 'bookmarks': counters.get('bookmarks', 0),
                'views': counters.get('views', 0), 'assets': counters.get('assets_downloaded', 0),
                'failed': counters.get('failed', 0), 'skipped': counters.get('skipped', 0),
            })
        if not archived:
            self._wait(self.options.delay_seconds_between_items)
        return archived

    def _scan(self, author_id, author_name):
        self.stats['following_users_scanned'] += 1
        if self.progress:
            self.progress('user_start', {
                'current': self.stats['following_users_scanned'], 'total': self.progress_total,
                'author': author_name, 'author_id': author_id, 'phase': '同步用户小说',
            })
        query = {'user_id': author_id}
        initial_count = self.synced_items
        existing_streak = 0
        for page in range(1, (self.options.max_pages_per_run or 100) + 1):
            self.service._check_cancel(self.progress)
            try:
                result = self.service.api.user_novels(**query)
                novels = _items(result, 'novels')
            except InterruptedError:
                raise
            except engine.SyncAccountError:
                raise
            except Exception as error:
                engine.logger.error('关注作者 %s 作品列表拉取失败: %s', author_id, error)
                self.stats['failed'] += 1
                self.stats.update(incomplete=True, aborted_reason='fetch_failed')
                return False
            for novel in novels:
                self.service._check_cancel(self.progress)
                archived = self._sync_item(as_object(novel), str(author_id), author_name)
                existing_streak = existing_streak + 1 if archived else 0
                if page > 1 and existing_streak >= 30:
                    engine.logger.info('Stopping user %s scan after %d consecutive existing novels',
                                       author_id, existing_streak)
                    return True
                if self.quota is not None and self.synced_items - initial_count >= self.quota:
                    self.stats['author_quota_hit'] = self.stats.get('author_quota_hit', 0) + 1
                    self.stats.update(incomplete=True, rotation_pending=True)
                    return True
            query = self.service.api.parse_qs(field(result, 'next_url'))
            if not query:
                return True
            self._wait(self.options.delay_seconds_between_pages)
        self.stats.update(truncated=True, incomplete=True)
        return True

    def _sync_author(self, user):
        identity = field(user, 'id')
        if identity is None:
            return
        author_id = positive_pixiv_id(identity)
        scanned_at = datetime.now(timezone.utc).isoformat()
        try:
            finished = self._scan(author_id, field(user, 'name', str(author_id)))
        except InterruptedError:
            raise
        except engine.SyncAccountError:
            raise
        except Exception:
            self._record(str(author_id), scanned_at, False)
            raise
        self._record(str(author_id), scanned_at, finished)

    def _selected(self):
        candidates = read_following_snapshot(self.service.db, self.owner)
        self.stats['following_snapshot_used'] = candidates is not None
        if candidates is None:
            candidates, incomplete, failure = self.service._collect_following_users(
                self.owner, engine.FOLLOWING_LIST_MAX_PAGES, self.options.delay_seconds_between_pages, self.progress,
            )
            if failure:
                self.stats.update(failed=1, incomplete=True, aborted_reason=failure)
                if failure in ('auth_failed', 'rate_limited'):
                    return []
            elif incomplete:
                self.stats.update(truncated=True, incomplete=True)
            else:
                save_following_snapshot(self.service.db, self.owner, candidates)
        empty = self.service.db.get_authors_without_novels()
        self.candidates = candidates
        ordered = self.service._order_following_users_for_rotation(candidates, self.last_synced, empty)
        self.stats['users_total'] = len(ordered)
        self.progress_total = min(self.limit, len(ordered))
        self.stats['rotation_deprioritized'] = sum(
            1 for user in candidates if getattr(user, 'id', None) is not None and int(user.id) in empty
            and engine._iso_age_days(self.last_synced.get(str(int(user.id)))) < engine.NO_NOVELS_RECHECK_DAYS
        )
        return ordered[:self.limit]

    def _all_users(self):
        query = {'user_id': self.owner, 'restrict': 'public'}
        for page in range(1, engine.FOLLOWING_LIST_MAX_PAGES + 1):
            self.service._check_cancel(self.progress)
            try:
                result = self.service.api.user_following(**query)
            except InterruptedError:
                raise
            except engine.SyncAccountError:
                raise
            except Exception as error:
                self.stats.update(failed=self.stats['failed'] + 1, incomplete=True,
                                  aborted_reason=engine._list_failure(error))
                return
            if self.progress:
                self.progress('page', {'page': page})
            try:
                previews = _items(result, 'user_previews')
            except ValueError:
                self.stats.update(failed=self.stats['failed'] + 1, incomplete=True,
                                  aborted_reason=engine._list_failure(result))
                return
            for preview in previews:
                yield field(preview, 'user', preview)
            query = self.service.api.parse_qs(field(result, 'next_url'))
            if not query:
                return
            self._wait(self.options.delay_seconds_between_pages)
        self.stats.update(truncated=True, incomplete=True)

    def _summarize(self):
        remaining = max(0, self.stats['users_total'] - self.stats['following_users_scanned'])
        self.stats['users_remaining'] = remaining
        if remaining:
            self.stats.update(incomplete=True, rotation_pending=True)
        timestamps = [self.last_synced.get(str(int(user.id))) for user in self.candidates
                      if getattr(user, 'id', None) is not None]
        self.stats['rotation_never_synced'] = sum(not stamp for stamp in timestamps)
        ages = [engine._iso_age_days(stamp) for stamp in timestamps if stamp]
        oldest = max((age for age in ages if age != float('inf')), default=None)
        if oldest is not None:
            self.stats['rotation_oldest_age_days'] = round(oldest, 1)

    def run(self):
        try:
            users = self._selected() if self.limit > 0 else self._all_users()
            for user in users:
                if self.hard_cap is not None and self.synced_items >= self.hard_cap:
                    self.stats.update(incomplete=True, truncated=True)
                    break
                self._sync_author(user)
        except engine.SyncAccountError as error:
            self.stats.update(incomplete=True, aborted_reason=error.code)
        finally:
            self._save()
        if self.limit > 0 and 'users_total' in self.stats:
            self._summarize()
        return self.stats

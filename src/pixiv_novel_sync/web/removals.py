from __future__ import annotations

from pathlib import Path
from typing import Any

from ..storage.pending_and_watermarks import removal_revision
from ..storage_files import FileStorage
from ..sync.archive_files import _directory, _kind, archive_reference_conflicts


class RemovalChanged(Exception):
    pass


def _owned_directories(settings, refs):
    storage = FileStorage(settings)
    roots = {scope: storage.base_dir(scope).absolute() for scope in ('public', 'private')}
    owners = {}
    for ref in refs:
        root = roots.get(ref['restrict_value'])
        if root is None:
            raise RemovalChanged('归档范围不明确，请先核对归档')
        folder = storage.resolve_archive_dir(ref['restrict_value'], ref['archive_dir'], ref['user_id'],
                                             ref['author_name'], ref['novel_id'], ref['title']).absolute()
        if not folder.is_relative_to(root):
            raise RemovalChanged('登记目录不在对应书库，请先核对归档')
        relative = folder.relative_to(root)
        parts = relative.parts
        if (len(parts) != 4 or parts[0] != 'authors' or parts[2] != 'novels'
                or not parts[1].startswith(f"{ref['user_id']}_") or not parts[3].startswith(f"{ref['novel_id']}_")):
            raise RemovalChanged('无法确认目录属于该作者和作品，请先核对归档')
        try:
            _kind(root)
            _directory(root, relative)
            for stored in ref['asset_paths']:
                asset = Path(stored).absolute()
                if asset.parent.parent != folder / 'assets' or '..' in asset.parts:
                    raise RemovalChanged('附件不在登记的作品目录中，请先核对归档')
                _directory(folder, asset.parent.relative_to(folder))
                if _kind(asset) not in (None, 'file'):
                    raise RemovalChanged('附件路径异常，请先核对归档')
        except ValueError as exc:
            raise RemovalChanged('归档路径含链接或文件冲突，请先核对归档') from exc
        owners[folder] = ref['novel_id']
    return roots, owners


def remove_archives(db, settings, refs, remove_files, apply_removal):
    roots, owners = _owned_directories(settings, refs)

    def check_ownership():
        if archive_reference_conflicts(db.conn, roots, owners):
            raise RemovalChanged('归档目录或附件还被其他作品引用，请先核对归档')

    with db.read_transaction() as connection:
        version = connection.execute('PRAGMA data_version').fetchone()[0]
        check_ownership()

    def commit_removal():
        with db.transaction() as connection:
            if connection.execute('PRAGMA data_version').fetchone()[0] != version:
                check_ownership()
            apply_removal(connection)

    return remove_files(settings, refs, commit_removal)


def remove_novel(db, settings, novel_id, remove_files):
    refs = db.list_novel_archive_refs(novel_ids=[novel_id])

    def apply_removal(connection):
        if refs != db.list_novel_archive_refs(novel_ids=[novel_id]):
            raise RemovalChanged('作品归档已变化，请刷新后再确认')
        db.delete_novel(novel_id)

    return remove_archives(db, settings, refs, remove_files, apply_removal)


def _preview(db, deletion_id: int):
    record = db.conn.execute(
        "SELECT item_type,item_id,source_type,source_key FROM pending_deletions WHERE id=? AND status='pending'",
        (deletion_id,),
    ).fetchone()
    if record is None:
        raise LookupError('记录不存在或已处理')
    if record['item_type'] not in ('novel', 'series'):
        raise RemovalChanged('无法识别移除类型，请检查记录')
    if record['item_type'] == 'novel':
        if record['source_type'] not in (None, 'bookmark_public', 'bookmark_private'):
            raise RemovalChanged('无法识别收藏来源，请先核对来源')
        if not record['source_key'] or not record['source_type']:
            matches = db.conn.execute(
                "SELECT source_type,source_key FROM sources WHERE novel_id=? "
                "AND source_type IN ('bookmark_public','bookmark_private') AND (? IS NULL OR source_type=?)",
                (record['item_id'], record['source_type'], record['source_type']),
            ).fetchall()
            if len(matches) > 1:
                raise RemovalChanged('旧记录对应多个收藏来源，请保留本地作品并重新核对')
            if matches:
                record = {**dict(record), **dict(matches[0])}
    impact = db.pending_removal_impact([deletion_id]).get(deletion_id, [])
    removals = [row['novel_id'] for row in impact if not row['protected']]
    refs = db.list_novel_archive_refs(novel_ids=removals)
    return dict(record), impact, removals, refs


def confirm_removal(db, settings, deletion_id: int, remove_files, refresh_chapters, *,
                    expected_count: int | None = None, expected_revision: str | None = None) -> dict[str, Any]:
    with db.read_transaction():
        preview = _preview(db, deletion_id)
    record, impact, removals, refs = preview
    if expected_count is not None and len(removals) != expected_count:
        raise RemovalChanged('待移除作品数量发生变化，请刷新后再确认')
    if expected_revision is not None and removal_revision(impact) != expected_revision:
        raise RemovalChanged('作品或来源已变化，请刷新后再确认')
    item_id = record['item_id']

    def apply_removal(connection):
        if _preview(db, deletion_id) != preview:
            raise RemovalChanged('作品或来源已变化，请刷新后再确认')
        if db.confirm_pending_deletion(deletion_id) is None:
            raise LookupError('记录不存在或已处理')
        if record['item_type'] == 'novel':
            if removals:
                db.delete_novel(item_id)
            else:
                connection.execute(
                    "DELETE FROM sources WHERE novel_id=? AND source_type=? AND source_key=?",
                    (item_id, record['source_type'], record['source_key']),
                )
                db.refresh_rescue_item('novel', item_id)
            return
        connection.execute(
            "DELETE FROM sources WHERE source_type='subscribed_series' AND source_key=?",
            (str(item_id),),
        )
        affected = db.delete_series(item_id)
        for novel_id in removals:
            db.delete_novel(novel_id)
        refresh_chapters(db, affected)

    cleanup = remove_archives(db, settings, refs, remove_files, apply_removal)
    return {'archive_cleanup': cleanup, 'removed_count': len(removals),
            'protected_count': len(impact) - len(removals)}

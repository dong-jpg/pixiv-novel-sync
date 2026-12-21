from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from pixiv_novel_sync.storage_db import Database
from pixiv_novel_sync.storage_files import FileStorage
from pixiv_novel_sync.webapp import _sweep_stale_trash, create_app


def test_sweep_removes_trash_older_than_one_day(tmp_path: Path) -> None:
    root = tmp_path / ".trash"
    old = root / "old"
    fresh = root / "fresh"
    old.mkdir(parents=True)
    fresh.mkdir()
    (old / "note.txt").write_text("x", encoding="utf-8")
    expired = time.time() - 90_000
    os.utime(old, (expired, expired))

    assert _sweep_stale_trash(root) == 1
    assert not old.exists()
    assert fresh.exists()


def test_confirm_failure_restores_files_and_pending_status(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DASHBOARD_TOKEN", raising=False)
    public = tmp_path / "public"
    private = tmp_path / "private"
    db_path = tmp_path / "state" / "trash.db"
    monkeypatch.setenv("PIXIV_DB_PATH", str(db_path))
    monkeypatch.setenv("PIXIV_PUBLIC_DIR", str(public))
    monkeypatch.setenv("PIXIV_PRIVATE_DIR", str(private))
    env_path = tmp_path / ".env"
    env_path.write_text("PIXIV_REFRESH_TOKEN=test\n", encoding="utf-8")
    app = create_app(env_path=str(env_path), start_scheduler=False)

    db = Database(db_path)
    db.init_schema()
    db.conn.execute("INSERT INTO users (user_id, name, raw_json) VALUES (1, '作者', '{}')")
    archive_dir = FileStorage.relative_novel_dir(1, "作者", 10, "标题")
    db.conn.execute(
        """
        INSERT INTO novels (
            novel_id, title, user_id, visible, restrict_value, x_restrict,
            text_length, total_bookmarks, total_views, tags_json, raw_json,
            meta_hash, archive_dir
        ) VALUES (10, '标题', 1, 1, 'public', 0, 10, 0, 0, '[]', '{}', 'h', ?)
        """,
        (archive_dir,),
    )
    db.add_pending_deletion("novel", 10, "已取消收藏", "标题", "作者", "")
    deletion_id = db.conn.execute("SELECT id FROM pending_deletions").fetchone()[0]
    db.close()

    cover = public / archive_dir / "assets" / "cover" / "a.jpg"
    cover.parent.mkdir(parents=True, exist_ok=True)
    cover.write_bytes(b"img")

    def boom(self, novel_id: int) -> None:
        raise RuntimeError("删库失败")

    monkeypatch.setattr(Database, "delete_novel", boom)
    response = app.test_client().post(f"/api/dashboard/pending-deletions/{deletion_id}/confirm")

    assert response.status_code == 500
    assert cover.read_bytes() == b"img"
    db = Database(db_path)
    db.init_schema()
    status = db.conn.execute(
        "SELECT status FROM pending_deletions WHERE id = ?",
        (deletion_id,),
    ).fetchone()[0]
    assert status == "pending"
    db.close()


@pytest.mark.parametrize('route', ['direct', 'pending'])
@pytest.mark.parametrize('reference', ['archive_dir', 'asset', 'wrong_owner', 'split', 'concurrent', 'link'])
def test_removal_preserves_archive_referenced_by_another_novel(tmp_path, monkeypatch, route, reference):
    monkeypatch.delenv("DASHBOARD_TOKEN", raising=False)
    public = tmp_path / "public"
    private = tmp_path / "private"
    db_path = tmp_path / "state" / "ownership.db"
    monkeypatch.setenv("PIXIV_DB_PATH", str(db_path))
    monkeypatch.setenv("PIXIV_PUBLIC_DIR", str(public))
    monkeypatch.setenv("PIXIV_PRIVATE_DIR", str(private))
    env_path = tmp_path / ".env"
    env_path.write_text("PIXIV_REFRESH_TOKEN=test\n", encoding="utf-8")
    app = create_app(env_path=str(env_path), start_scheduler=False)

    db = Database(db_path)
    db.init_schema()
    db.conn.execute("INSERT INTO users (user_id, name, raw_json) VALUES (1, '作者', '{}')")
    archive_dir = FileStorage.relative_novel_dir(1, "作者", 10, "标题")
    db.conn.execute(
        """INSERT INTO novels (novel_id,title,user_id,visible,restrict_value,x_restrict,
               text_length,total_bookmarks,total_views,tags_json,raw_json,meta_hash,archive_dir)
           VALUES (10,'标题',1,1,'public',0,10,0,0,'[]','{}','h',?)""",
        (archive_dir,),
    )
    db.conn.execute(
        """INSERT INTO novels (novel_id,title,user_id,visible,restrict_value,x_restrict,
               text_length,total_bookmarks,total_views,tags_json,raw_json,meta_hash)
           VALUES (11,'另一本',1,1,'public',0,10,0,0,'[]','{}','h')""",
    )
    target = public / archive_dir
    if reference == 'archive_dir':
        db.conn.execute("UPDATE novels SET archive_dir=? WHERE novel_id=11", (archive_dir,))
    elif reference == 'asset':
        shared_attachment = public / archive_dir / "assets" / "cover" / "shared.jpg"
        db.conn.execute(
            "INSERT INTO assets(novel_id,asset_type,remote_url,local_path) VALUES(11,'cover','url',?)",
            (str(shared_attachment),),
        )
    elif reference == 'wrong_owner':
        db.conn.execute('UPDATE novels SET user_id=2 WHERE novel_id=10')
    elif reference == 'split':
        misplaced = target.with_name('11_other') / 'assets' / 'cover' / 'file.jpg'
        db.record_asset(10, 'cover', 'url', str(misplaced), 'hash')
    elif reference == 'concurrent':
        from pixiv_novel_sync.webapp import _ArchiveTrash

        original = _ArchiveTrash.stage

        def new_reference(trash):
            original(trash)
            with Database(db_path) as writer:
                writer.conn.execute('UPDATE novels SET archive_dir=? WHERE novel_id=11', (archive_dir,))

        monkeypatch.setattr(_ArchiveTrash, 'stage', new_reference)
    if route == 'pending':
        db.add_pending_deletion("novel", 10, "已取消收藏", "标题", "作者", "")
        deletion_id = db.conn.execute("SELECT id FROM pending_deletions").fetchone()[0]
    db.close()

    if reference == 'link':
        actual = target.with_name('11_other')
        actual.mkdir(parents=True)
        try:
            target.symlink_to(actual, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f'无法创建目录链接: {exc}')
    else:
        target.mkdir(parents=True)
    body = target / 'text.txt'
    body.write_text('正文', encoding='utf-8')
    client = app.test_client()
    if route == 'direct':
        response = client.delete('/api/dashboard/novels/10')
    else:
        response = client.post(f'/api/dashboard/pending-deletions/{deletion_id}/confirm')

    assert response.status_code == 409
    assert body.read_text(encoding='utf-8') == '正文'
    db = Database(db_path)
    assert db.conn.execute("SELECT COUNT(*) FROM novels WHERE novel_id IN (10,11)").fetchone()[0] == 2
    if route == 'pending':
        assert db.get_pending_deletion_count() == 1
    db.close()

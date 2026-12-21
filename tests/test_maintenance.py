import base64
from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
import shutil
import sqlite3
from types import SimpleNamespace
import zipfile

import pytest

from pixiv_novel_sync import cli
from pixiv_novel_sync.maintenance import audit_archives, backup_database, database_space_report, verify_backup
from pixiv_novel_sync.storage_db import Database


@pytest.fixture
def library(tmp_path):
    storage = SimpleNamespace(db_path=tmp_path / '书库#1.db', public_dir=tmp_path / 'public',
                              private_dir=tmp_path / 'private')
    settings = SimpleNamespace(storage=storage, sync=SimpleNamespace(write_raw_text=True, write_markdown=True))
    directory = storage.public_dir / 'authors/1_original/novels/100_first'
    directory.mkdir(parents=True)
    storage.private_dir.mkdir()
    (directory / 'text.txt').write_bytes('正文\r\n第二行'.encode())
    (directory / 'text.md').write_text('标题\n正文', encoding='utf-8')
    db = Database(storage.db_path)
    db.init_schema()
    try:
        db.conn.executemany('''INSERT INTO novels(novel_id,user_id,title,visible,restrict_value,x_restrict,
            text_length,total_bookmarks,total_views,tags_json,raw_json,meta_hash,status,archive_dir)
            VALUES (?,1,'书名',1,'public',0,5,0,0,'[]','{}','h','normal',?)''',
            [(100, 'authors/1_renamed/novels/100_first'), (200, None)])
        db.conn.execute("INSERT INTO novel_texts(novel_id,text_raw,text_markdown,has_content,text_hash) VALUES(100,?,?,1,'h')",
                        ('正文\n第二行', '标题\n正文'))
        db.conn.commit()
        yield settings, directory, db
    finally:
        db.close()


def _registered(connection):
    return connection.execute('SELECT archive_dir FROM novels WHERE novel_id=100').fetchone()[0]


def test_audit_is_read_only_and_verified_repair_preserves_original(library, tmp_path):
    settings, directory, db = library
    before = _registered(db.conn)
    stats = audit_archives(settings)
    assert stats['missing_registered_dirs'] == 2
    assert stats['normal_missing_bodies'] == stats['repairable'] == 1
    assert stats['repaired'] == 0 and _registered(db.conn) == before
    assert '书名' not in str(stats) and 'original' not in str(stats)
    snapshot = tmp_path / 'snapshot.db'
    assert audit_archives(settings, backup=snapshot)['repaired'] == 1
    assert _registered(db.conn) == directory.relative_to(settings.storage.public_dir).as_posix()
    with closing(sqlite3.connect(snapshot)) as previous:
        assert _registered(previous) == before
        assert previous.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
    assert audit_archives(settings)['repairable'] == 0
    with pytest.raises(FileExistsError):
        backup_database(settings.storage.db_path, snapshot)


@pytest.mark.parametrize('conflict', ['duplicate', 'wrong_owner', 'wrong_scope', 'wrong_text', 'wrong_markdown', 'asset'])
def test_repair_refuses_ambiguous_or_inconsistent_paths(library, tmp_path, conflict):
    settings, directory, db = library
    before = _registered(db.conn)
    if conflict == 'duplicate':
        another = directory.with_name('100_second')
        another.mkdir()
        (another / 'text.txt').write_text('其他正文', encoding='utf-8')
    elif conflict == 'wrong_owner':
        db.conn.execute('UPDATE novels SET user_id=2')
    elif conflict == 'wrong_scope':
        db.conn.execute("UPDATE novels SET restrict_value='private'")
    elif conflict == 'wrong_text':
        (directory / 'text.txt').write_text('其他正文', encoding='utf-8')
    elif conflict == 'wrong_markdown':
        (directory / 'text.md').unlink()
    else:
        db.conn.execute("INSERT INTO assets(novel_id,asset_type,remote_url,local_path) VALUES(100,'cover','url','foreign.jpg')")
    db.conn.commit()
    stats = audit_archives(settings, backup=tmp_path / 'before.db')
    assert not stats['repairable'] and not stats['repaired']
    assert _registered(db.conn) == before
    if conflict == 'duplicate':
        assert stats['different_text_versions'] == stats['multiple_dirs'] == 1
    if conflict == 'asset':
        assert stats['misplaced_assets'] == 1


def test_maintenance_does_not_create_a_missing_database(tmp_path):
    missing = tmp_path / 'missing.db'
    with pytest.raises(FileNotFoundError):
        backup_database(missing, tmp_path / 'new.db')
    assert not missing.exists()


def test_backup_failure_prevents_repairs(library, tmp_path, monkeypatch):
    settings, directory, db = library
    before = _registered(db.conn)
    snapshot = tmp_path / 'full.db'
    monkeypatch.setattr('pixiv_novel_sync.maintenance.shutil.disk_usage', lambda parent: SimpleNamespace(free=0))
    with pytest.raises(OSError, match='空间不足'):
        audit_archives(settings, backup=snapshot)
    assert not snapshot.exists() and _registered(db.conn) == before


@pytest.mark.parametrize('suffix', ['-wal', '-SHM', '-journal'])
def test_backup_rejects_sqlite_sidecar_destinations(library, tmp_path, suffix):
    settings, _, _ = library
    destination = tmp_path / f'snapshot.db{suffix}'
    with pytest.raises(ValueError, match='附属文件名'):
        backup_database(settings.storage.db_path, destination)
    assert not destination.exists()


def test_backup_rejects_existing_destination_sidecar(library, tmp_path):
    settings, _, _ = library
    destination = tmp_path / 'snapshot.db'
    sidecar = Path(str(destination) + '-wal')
    sidecar.write_bytes(b'preserve')
    with pytest.raises(FileExistsError, match='附属文件'):
        backup_database(settings.storage.db_path, destination)
    assert sidecar.read_bytes() == b'preserve'
    assert not destination.exists()


@pytest.mark.parametrize('conflict', ['archive_dir', 'asset'])
def test_repair_refuses_paths_referenced_by_another_novel(library, tmp_path, conflict):
    settings, directory, db = library
    before = _registered(db.conn)
    if conflict == 'archive_dir':
        db.conn.execute("UPDATE novels SET archive_dir='authors/1_original/novels/100_first' WHERE novel_id=200")
    else:
        db.conn.execute(
            "INSERT INTO assets(novel_id,asset_type,remote_url,local_path) VALUES(200,'cover','url',?)",
            (str(directory / 'assets' / 'cover' / 'other.jpg'),),
        )
    db.conn.commit()
    stats = audit_archives(settings, backup=tmp_path / 'before.db')
    assert stats['ownership_conflicts'] == 1
    assert not stats['repairable'] and not stats['repaired']
    assert _registered(db.conn) == before


def test_repair_requires_both_archive_mounts_to_be_present(library, tmp_path):
    settings, _, _ = library
    settings.storage.private_dir.rmdir()
    backup = tmp_path / 'not-created.db'
    with pytest.raises(ValueError, match='均已挂载'):
        audit_archives(settings, backup=backup)
    assert not backup.exists()


def test_verify_backup_uses_only_temporary_copy(library, tmp_path, monkeypatch, capsys):
    settings, _, db = library
    snapshot = tmp_path / 'snapshot.db'
    backup_database(settings.storage.db_path, snapshot)
    original = snapshot.read_bytes()
    db.conn.execute('DELETE FROM novels WHERE novel_id=200')
    work = tmp_path / 'work'
    work.mkdir()
    monkeypatch.setattr(cli, 'load_settings', lambda **kwargs: pytest.fail('must not access live configuration'))
    monkeypatch.setattr('sys.argv', ['pixiv-novel-sync', 'verify-backup', str(snapshot), '--work-dir', str(work)])
    cli.main()
    report = json.loads(capsys.readouterr().out)
    assert report['novels'] == 2 and report['bodies'] == 1
    assert report['integrity_check'] == report['foreign_key_check'] == 'ok'
    assert report['sha256'] == hashlib.sha256(original).hexdigest()
    assert snapshot.read_bytes() == original and not list(work.iterdir())
    assert list(tmp_path.glob('snapshot.db*')) == [snapshot]


def test_verify_rejects_non_standalone_or_inconsistent_snapshot(library, tmp_path):
    settings, _, _ = library
    with pytest.raises(ValueError, match='附属文件'):
        verify_backup(settings.storage.db_path)
    snapshot = tmp_path / 'snapshot.db'
    backup_database(settings.storage.db_path, snapshot)
    with closing(sqlite3.connect(snapshot)) as previous:
        previous.execute("INSERT INTO novel_texts(novel_id,text_raw,text_hash) VALUES(999,'body','test')")
        previous.commit()
    with pytest.raises(ValueError, match='外键'):
        verify_backup(snapshot, work_dir=tmp_path)
    assert not list(tmp_path.glob('pixiv-restore-*'))


def test_restored_library_reads_snapshot_progress_and_exports_its_own_cover(library, tmp_path, monkeypatch):
    from pixiv_novel_sync.webapp import create_app

    settings, folder, db = library
    image = folder / 'assets' / 'cover' / 'cover.png'
    image.parent.mkdir(parents=True)
    cover = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==')
    image.write_bytes(cover)
    url = 'https://example.invalid/cover.png'
    db.conn.execute('UPDATE novels SET archive_dir=?, cover_url=? WHERE novel_id=100',
                    (folder.relative_to(settings.storage.public_dir).as_posix(), url))
    db.record_asset(100, 'cover', url, str(image.relative_to(tmp_path)), hashlib.sha256(cover).hexdigest())
    db.upsert_reading_progress(100, 47, 'reading')
    snapshot = tmp_path / 'snapshot.db'
    backup_database(settings.storage.db_path, snapshot)
    restored = tmp_path / 'restore'
    restored.mkdir()
    restored_db = restored / 'library.db'
    shutil.copyfile(snapshot, restored_db)
    shutil.copytree(settings.storage.public_dir, restored / 'public')
    (restored / 'private').mkdir()
    db.upsert_reading_progress(100, 94, 'reading')
    db.conn.execute("UPDATE novel_texts SET text_raw='新版正文' WHERE novel_id=100")
    image.write_bytes(b'new image')

    monkeypatch.chdir(restored)
    monkeypatch.setenv('PIXIV_DB_PATH', str(restored_db))
    monkeypatch.setenv('PIXIV_PUBLIC_DIR', str(restored / 'public'))
    monkeypatch.setenv('PIXIV_PRIVATE_DIR', str(restored / 'private'))
    config, env = str(restored / 'missing.yaml'), str(restored / 'missing.env')
    report = verify_backup(restored_db, work_dir=restored, expected_sha256=hashlib.sha256(snapshot.read_bytes()).hexdigest())
    assert report['bodies'] == report['assets'] == report['reading_progress'] == 1
    counts = audit_archives(cli.load_settings(config, env), verify_assets=True)
    assert counts['asset_hash_checked'] == 1 and counts['asset_hash_mismatches'] == 0
    app = create_app(config_path=config, env_path=env, start_scheduler=False)
    try:
        with app.test_client() as client:
            assert client.get('/api/dashboard/novels/100/progress').get_json()['progress'] == 47
            assert client.get('/api/dashboard/novels/100').get_json()['text_raw'] == '正文\n第二行'
            with client.post('/api/dashboard/novels/export-epub', json={'novel_ids': [100]}) as response:
                assert response.status_code == 200
                with zipfile.ZipFile(io.BytesIO(response.data)) as book:
                    assert book.testzip() is None
                    assert any('第二行'.encode() in book.read(name) for name in book.namelist() if name.endswith('.xhtml'))
                    assert any(book.read(name) == cover for name in book.namelist())
    finally:
        app.extensions['close_work_analysis_owner']()


def test_space_estimate_keeps_markdown_only_rows_separate(library):
    settings, _, db = library
    db.conn.execute("INSERT INTO novel_texts(novel_id,text_raw,text_markdown,text_hash) VALUES(200,?,?,?)",
                    ('\n　', '唯一副本', 'hash'))
    before = db.conn.execute('PRAGMA data_version').fetchone()[0]
    report = database_space_report(settings.storage.db_path)
    assert report['markdown_only'] == report['raw_empty'] == 1
    assert report['markdown_with_raw_bytes'] == len('标题\n正文'.encode())
    assert report['database_bytes'] > 0 and '唯一副本' not in str(report)
    assert db.conn.execute('PRAGMA data_version').fetchone()[0] == before


@pytest.mark.parametrize('stored, checked, mismatch, unavailable, repaired', [
    (hashlib.sha256(b'image').hexdigest().upper(), 1, 0, 0, 1),
    ('0' * 64, 1, 1, 0, 0), ('not-a-hash', 0, 0, 1, 0), (None, 0, 0, 1, 0),
])
def test_asset_audit_hashes_only_when_requested(library, tmp_path, stored, checked, mismatch, unavailable, repaired):
    settings, folder, db = library
    image = folder / 'assets' / 'cover' / 'test.jpg'
    image.parent.mkdir(parents=True)
    image.write_bytes(b'image')
    db.record_asset(100, 'cover', 'url', str(image), stored)
    baseline = audit_archives(settings)
    assert baseline['asset_hash_checked'] == 0 and baseline['repairable'] == 1
    report = audit_archives(settings, backup=tmp_path / 'before.db', verify_assets=True)
    assert report['asset_hash_checked'] == checked
    assert report['asset_hash_mismatches'] == mismatch
    assert report['asset_hash_unavailable'] == unavailable
    assert report['repaired'] == repaired and image.read_bytes() == b'image'


def test_asset_audit_reads_shared_file_once_and_distinguishes_historical_hashes(library, monkeypatch):
    from pixiv_novel_sync import maintenance

    settings, folder, db = library
    image = folder / 'assets' / 'inline_image' / 'same.jpg'
    image.parent.mkdir(parents=True)
    image.write_bytes(b'large')
    for size in ('small', 'large', 'medium'):
        db.record_asset(100, 'inline_image', size, str(image), hashlib.sha256(size.encode()).hexdigest())
    calls = []
    digest = maintenance._file_digest
    monkeypatch.setattr(maintenance, '_file_digest', lambda path: calls.append(path) or digest(path))
    report = audit_archives(settings, verify_assets=True)
    assert calls == [image]
    assert report['asset_hash_checked'] == 3 and report['asset_hash_mismatches'] == 2
    assert report['asset_paths_checked'] == report['asset_paths_mixed'] == 1
    assert report['asset_paths_unmatched'] == report['repairable'] == 0
    image.write_bytes(b'damaged')
    report = audit_archives(settings, verify_assets=True)
    assert report['asset_paths_unmatched'] == 1 and report['asset_paths_mixed'] == 0


@pytest.mark.parametrize('filename,content', [('text.txt', b'cut'), ('text.md', b'\xff')])
def test_verify_text_detects_damage_in_registered_directory(library, filename, content):
    settings, folder, db = library
    relative = folder.relative_to(settings.storage.public_dir).as_posix()
    db.conn.execute('UPDATE novels SET archive_dir=? WHERE novel_id=100', (relative,))
    digest = hashlib.sha256('正文\n第二行'.encode()).hexdigest().upper()
    db.conn.execute('UPDATE novel_texts SET text_hash=?', (digest,))
    db.conn.commit()
    assert 'txt_checked' not in audit_archives(settings)
    intact = audit_archives(settings, verify_text=True)
    assert intact['text_hash_checked'] == intact['txt_checked'] == intact['markdown_checked'] == 1
    assert intact['text_hash_mismatches'] == intact['txt_mismatches'] == intact['markdown_mismatches'] == 0
    (folder / filename).write_bytes(content)
    report = audit_archives(settings, verify_text=True)
    assert report['txt_mismatches'] == int(filename == 'text.txt')
    assert report['markdown_mismatches'] == int(filename == 'text.md')
    assert report['repaired'] == 0 and (folder / filename).read_bytes() == content


@pytest.mark.parametrize('digest,key', [('0' * 64, 'text_hash_mismatches'), ('h', 'text_hash_unavailable')])
def test_verify_text_blocks_repairs_with_bad_database_hash(library, tmp_path, digest, key):
    settings, _, db = library
    before = _registered(db.conn)
    db.conn.execute('UPDATE novel_texts SET text_hash=?', (digest,))
    db.conn.commit()
    report = audit_archives(settings, verify_text=True, backup=tmp_path / 'before.db')
    assert report[key] == report['content_conflicts'] == 1
    assert report['repaired'] == 0 and _registered(db.conn) == before


def test_verify_text_reports_ambiguous_directories_and_blank_database_text(library):
    settings, folder, db = library
    duplicate = folder.with_name('100_duplicate')
    duplicate.mkdir()
    (duplicate / 'text.txt').write_bytes(b'\xff')
    report = audit_archives(settings, verify_text=True)
    assert report['unresolved_text_dirs'] == report['multiple_dirs'] == 1
    assert report['txt_checked'] == 0
    db.conn.execute("UPDATE novel_texts SET text_raw='  '")
    db.conn.commit()
    assert audit_archives(settings, verify_text=True)['empty_database_text'] == 1


def test_verify_backup_refuses_wrong_digest_and_concurrent_change(library, tmp_path, monkeypatch):
    from pixiv_novel_sync import maintenance

    settings, _, _ = library
    snapshot = tmp_path / 'snapshot.db'
    backup_database(settings.storage.db_path, snapshot)
    with pytest.raises(ValueError, match='SHA-256'):
        verify_backup(snapshot, expected_sha256='0' * 64)
    digest = maintenance._file_digest

    def change_source(path, **kwargs):
        result = digest(path, **kwargs)
        if path == snapshot:
            with path.open('ab') as stream:
                stream.write(b'changed')
        return result

    monkeypatch.setattr(maintenance, '_file_digest', change_source)
    with pytest.raises(RuntimeError, match='发生变化'):
        verify_backup(snapshot, work_dir=tmp_path)
    assert not list(tmp_path.glob('pixiv-restore-*'))


@pytest.mark.parametrize('kind', ['empty', 'not-library', 'bad-bytes', 'missing', 'truncated'])
def test_verify_cli_fails_without_printing_private_paths(library, tmp_path, kind, monkeypatch, capsys):
    snapshot = tmp_path / 'sensitive-name.db'
    if kind == 'not-library':
        with closing(sqlite3.connect(snapshot)) as other:
            other.execute('CREATE TABLE novels(id INTEGER)')
    elif kind == 'truncated':
        backup_database(library[0].storage.db_path, snapshot)
        with snapshot.open('r+b') as stream:
            stream.truncate(100)
    elif kind != 'missing':
        snapshot.write_bytes(b'' if kind == 'empty' else b'broken')
    monkeypatch.setattr('sys.argv', ['pixiv-novel-sync', 'verify-backup', str(snapshot), '--work-dir', str(tmp_path)])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 1
    output = capsys.readouterr()
    assert not output.out and output.err and snapshot.name not in output.err and 'Traceback' not in output.err
    assert not list(tmp_path.glob('pixiv-restore-*'))


@pytest.mark.parametrize('args', [['archive-audit', '--repair-paths'], ['verify-backup', 'snapshot', '--sha256', 'bad']])
def test_maintenance_rejects_invalid_options_before_loading_settings(monkeypatch, args):
    monkeypatch.setattr(cli, 'load_settings', lambda **kwargs: pytest.fail('unexpected config read'))
    monkeypatch.setattr('sys.argv', ['pixiv-novel-sync', *args])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2

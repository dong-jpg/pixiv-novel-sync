from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import hashlib
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile

from .sync.archive_files import _kind, archive_reference_conflicts


_SQLITE_SIDECARS = ('-wal', '-shm', '-journal')


def _check_library(database: sqlite3.Connection) -> None:
    required = {'novels', 'novel_texts', 'assets', 'reading_progress'}
    tables = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not required.issubset(tables):
        raise ValueError('不是已初始化的书库数据库')


def _file_digest(path: Path, *, copy_to: Path | None = None) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as reader:
        if copy_to is None:
            for chunk in iter(lambda: reader.read(1024**2), b''):
                digest.update(chunk)
        else:
            with copy_to.open('xb') as writer:
                for chunk in iter(lambda: reader.read(1024**2), b''):
                    writer.write(chunk)
                    digest.update(chunk)
    return digest.hexdigest()


def _snapshot_identity(snapshot: Path) -> tuple[int, ...]:
    if snapshot.name.casefold().endswith(_SQLITE_SIDECARS) or _kind(snapshot) != 'file':
        raise ValueError('请指定独立的数据库快照文件')
    if any(os.path.lexists(str(snapshot) + suffix) for suffix in _SQLITE_SIDECARS):
        raise ValueError('快照旁存在 SQLite 附属文件，请使用独立的在线备份')
    info = snapshot.stat()
    if not info.st_size:
        raise ValueError('快照为空')
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def _open_existing(path: Path, *, writable: bool = False) -> sqlite3.Connection:
    mode = 'rw' if writable else 'ro'
    connection = sqlite3.connect(f'{path.resolve(strict=True).as_uri()}?mode={mode}', uri=True)
    if not writable:
        connection.execute('PRAGMA query_only=ON')
    connection.row_factory = sqlite3.Row
    return connection


def backup_database(source: Path, destination: Path) -> dict:
    """Create a new SQLite snapshot, including committed WAL pages, without migrating the source."""
    if any(path.name.casefold().endswith(_SQLITE_SIDECARS) for path in (source, destination)):
        raise ValueError('数据库和快照不能使用 SQLite 附属文件名')
    with closing(_open_existing(source)) as database:
        pages = database.execute('PRAGMA page_count').fetchone()[0]
        page_size = database.execute('PRAGMA page_size').fetchone()[0]
        _check_library(database)
        if shutil.disk_usage(destination.parent).free < pages * page_size + 16 * 1024**2:
            raise OSError('快照目录可用空间不足')
        if any(os.path.lexists(str(destination) + suffix) for suffix in _SQLITE_SIDECARS):
            raise FileExistsError('快照路径已有 SQLite 附属文件')
        descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        try:
            with closing(_open_existing(destination, writable=True)) as snapshot:
                database.backup(snapshot, pages=256)
                if [row[0] for row in snapshot.execute('PRAGMA quick_check')] != ['ok']:
                    raise ValueError('快照完整性检查未通过')
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
    return {'quick_check': 'ok', 'bytes': destination.stat().st_size}


def verify_backup(snapshot: Path, *, work_dir: Path | None = None, expected_sha256: str | None = None) -> dict:
    """Rehearse a standalone restore without opening the original snapshot in SQLite."""
    identity = _snapshot_identity(snapshot)
    size = identity[-1]
    with tempfile.TemporaryDirectory(dir=work_dir, prefix='pixiv-restore-') as scratch:
        restored = Path(scratch) / 'library.db'
        if shutil.disk_usage(scratch).free < size + 16 * 1024**2:
            raise OSError('试恢复目录可用空间不足')
        digest = _file_digest(snapshot, copy_to=restored)
        if expected_sha256 is not None and expected_sha256.lower() != digest:
            raise ValueError('快照 SHA-256 与预期不符')
        if restored.stat().st_size != size or _file_digest(restored) != digest:
            raise ValueError('试恢复副本与快照不一致')
        with closing(_open_existing(restored)) as database:
            _check_library(database)
            if [row[0] for row in database.execute('PRAGMA integrity_check')] != ['ok']:
                raise ValueError('快照完整性检查未通过')
            if database.execute('PRAGMA foreign_key_check').fetchone() is not None:
                raise ValueError('快照存在外键不一致')
            counts = database.execute('''SELECT (SELECT count(*) FROM novels) AS novels,
                (SELECT count(*) FROM novel_texts WHERE has_content=1) AS bodies,
                (SELECT count(*) FROM assets) AS assets,
                (SELECT count(*) FROM reading_progress) AS reading_progress''').fetchone()
            if _snapshot_identity(snapshot) != identity:
                raise RuntimeError('试恢复期间快照发生变化')
            return {'integrity_check': 'ok', 'foreign_key_check': 'ok', 'bytes': size, 'sha256': digest, **dict(counts)}


def database_space_report(source: Path) -> dict:
    """Measure allocated pages and potential duplicate payloads, never compact the library."""
    with closing(_open_existing(source)) as database:
        database.execute('BEGIN')
        _check_library(database)
        page_size = database.execute('PRAGMA page_size').fetchone()[0]
        page_count = database.execute('PRAGMA page_count').fetchone()[0]
        free_pages = database.execute('PRAGMA freelist_count').fetchone()[0]
        duplicate_bytes = markdown_only = raw_empty = 0
        for raw, markdown_bytes in database.execute(
            'SELECT text_raw, length(CAST(text_markdown AS BLOB)) FROM novel_texts'
        ):
            if raw and raw.strip():
                duplicate_bytes += markdown_bytes or 0
            else:
                raw_empty += 1
                markdown_only += int(bool(markdown_bytes))
        return {'sqlite_version': sqlite3.sqlite_version, 'database_bytes': page_size * page_count,
                'unused_page_bytes': page_size * free_pages, 'disk_free_bytes': shutil.disk_usage(source.parent).free,
                'raw_empty': raw_empty, 'markdown_only': markdown_only, 'markdown_with_raw_bytes': duplicate_bytes}


def _numbered_dirs(parent):
    if _kind(parent) != 'directory':
        return
    for entry in parent.iterdir():
        prefix, separator, suffix = entry.name.partition('_')
        if separator and suffix and prefix.isascii() and prefix.isdecimal() and len(prefix) <= 19:
            if _kind(entry) == 'directory':
                yield int(prefix), entry


def _archive_index(roots):
    index = defaultdict(list)
    for scope, root in roots.items():
        if _kind(root) != 'directory':
            continue
        for author, parent in _numbered_dirs(root / 'authors'):
            for novel, folder in _numbered_dirs(parent / 'novels'):
                index[novel].append((scope, author, folder))
    return index


def _asset_state(path: Path, folder: Path) -> tuple[bool, bool]:
    if not path.is_absolute():
        path = Path.cwd() / path
    if not path.is_relative_to(folder / 'assets') or '..' in path.parts:
        return False, False
    for parent in path.parents:
        if parent == folder:
            break
        if _kind(parent) != 'directory':
            return True, False
    return True, _kind(path) == 'file' and path.stat().st_size > 0


def _text_digest(path: Path) -> str | None:
    if _kind(path) != 'file' or not path.stat().st_size:
        return None
    digest = hashlib.sha256()
    try:
        with path.open('r', encoding='utf-8') as stream:
            for chunk in iter(lambda: stream.read(65536), ''):
                digest.update(chunk.encode('utf-8'))
    except UnicodeDecodeError:
        return None
    return digest.hexdigest()


def _matches_database(database, novel_id, folder, markdown_required):
    text = database.execute('SELECT text_raw,text_markdown FROM novel_texts WHERE novel_id=? AND has_content=1',
                            (novel_id,)).fetchone()
    if not text or not text['text_raw'].strip():
        return False
    for name, content in (('text.txt', text['text_raw']), ('text.md', text['text_markdown'])):
        if name == 'text.md' and not markdown_required and not (folder / name).exists():
            continue
        if not content or _kind(folder / name) != 'file':
            return False
        if (folder / name).read_text(encoding='utf-8') != content.replace('\r\n', '\n').replace('\r', '\n'):
            return False
    return True


def _verify_text(database, novel_id, folder, sync, counts):
    raw, markdown, expected = database.execute(
        'SELECT text_raw,text_markdown,text_hash FROM novel_texts WHERE novel_id=?', (novel_id,)
    ).fetchone()
    if not isinstance(raw, str) or not raw.strip():
        counts['empty_database_text'] += 1
        return False
    valid = True
    if not isinstance(expected, str) or not re.fullmatch('[a-fA-F0-9]{64}', expected):
        counts['text_hash_unavailable'] += 1
        valid = False
    else:
        counts['text_hash_checked'] += 1
        if hashlib.sha256(raw.encode('utf-8')).hexdigest() != expected.lower():
            counts['text_hash_mismatches'] += 1
            valid = False
    if folder is None:
        counts['unresolved_text_dirs'] += 1
        return False
    for name, key, content, enabled in (
        ('text.txt', 'txt', raw, sync.write_raw_text), ('text.md', 'markdown', markdown, sync.write_markdown),
    ):
        path = folder / name
        if not enabled and not path.exists():
            continue
        actual = _text_digest(path)
        counts[key + '_checked'] += 1
        if not isinstance(content, str) or not content.strip():
            counts[key + '_unverifiable'] += 1
            valid = False
        elif actual != hashlib.sha256(content.replace('\r\n', '\n').replace('\r', '\n').encode('utf-8')).hexdigest():
            counts[key + '_mismatches'] += 1
            valid = False
    return valid


def _scan(database, roots, sync, verify_assets, verify_text=False):
    index = _archive_index(roots)
    owners = {folder: novel for novel, copies in index.items() for _, _, folder in copies}
    conflicts = archive_reference_conflicts(database, roots, owners)
    assets = defaultdict(list)
    verified_paths = {}
    mismatched_paths = set()
    matched_paths = set()
    for asset in database.execute('SELECT novel_id,local_path,CASE WHEN ? THEN file_hash END FROM assets', (verify_assets,)):
        assets[asset[0]].append((Path(asset[1]), asset[2]))
    counts = dict(novels=0, missing_bodies=0, normal_missing_bodies=0, missing_registered_dirs=0,
                  missing_txt=0, missing_markdown=0, multiple_dirs=0, different_text_versions=0,
                  split_assets=0, missing_assets=0, misplaced_assets=0, unmatched_archive_ids=0,
                  content_conflicts=0, ownership_conflicts=0, repairable=0, repaired=0,
                  asset_hash_checked=0, asset_hash_mismatches=0, asset_hash_unavailable=0,
                  asset_paths_checked=0, asset_paths_unmatched=0, asset_paths_mixed=0)
    if verify_text:
        counts.update(empty_database_text=0, text_hash_checked=0, text_hash_unavailable=0, text_hash_mismatches=0,
                      unresolved_text_dirs=0, txt_checked=0, txt_mismatches=0, txt_unverifiable=0,
                      markdown_checked=0, markdown_mismatches=0, markdown_unverifiable=0)
    changes = []
    rows = database.execute('''SELECT n.novel_id,n.user_id,n.restrict_value,n.archive_dir,n.status,nt.has_content
                               FROM novels n LEFT JOIN novel_texts nt ON n.novel_id=nt.novel_id''')
    for row in rows:
        counts['novels'] += 1
        novel_id = row['novel_id']
        scope = row['restrict_value']
        root = roots.get(scope)
        copies = index.pop(novel_id, [])
        candidates = [folder for kind, author, folder in copies if kind == scope and author == row['user_id']]
        registered = root / row['archive_dir'] if root and row['archive_dir'] else None
        registered_ok = registered in candidates
        if not row['has_content']:
            counts['missing_bodies'] += 1
            counts['normal_missing_bodies'] += int(row['status'] == 'normal')
        if not registered_ok:
            counts['missing_registered_dirs'] += 1
        if len(copies) > 1:
            counts['multiple_dirs'] += 1
            versions = {_text_digest(folder / 'text.txt') for _, _, folder in copies}
            counts['different_text_versions'] += int(len(versions - {None}) > 1)
        folder = registered if registered_ok else candidates[0] if len(candidates) == 1 else None
        text_ok = True
        if row['has_content']:
            if verify_text:
                text_ok = _verify_text(database, novel_id, folder, sync, counts)
            for key, enabled, name in [('missing_txt', sync.write_raw_text, 'text.txt'),
                                       ('missing_markdown', sync.write_markdown, 'text.md')]:
                if enabled and not any(_kind(path / name) == 'file' and (path / name).stat().st_size for path in candidates):
                    counts[key] += 1
        locations = set()
        assets_ok = True
        for asset, expected_hash in assets[novel_id]:
            for _, _, location in copies:
                belongs, present = _asset_state(asset, location)
                if belongs:
                    locations.add(location)
                    counts['missing_assets'] += int(not present)
                    assets_ok = assets_ok and present and location == folder
                    if verify_assets and present:
                        if not isinstance(expected_hash, str) or not re.fullmatch('[a-fA-F0-9]{64}', expected_hash):
                            counts['asset_hash_unavailable'] += 1
                            assets_ok = False
                        else:
                            counts['asset_hash_checked'] += 1
                            absolute = asset.absolute()
                            if absolute not in verified_paths:
                                verified_paths[absolute] = _file_digest(absolute)
                            if verified_paths[absolute] != expected_hash.lower():
                                mismatched_paths.add(absolute)
                                counts['asset_hash_mismatches'] += 1
                                assets_ok = False
                            else:
                                matched_paths.add(absolute)
                    break
            else:
                counts['misplaced_assets'] += 1
                assets_ok = False
        if len(locations) > 1 or locations - {folder}:
            counts['split_assets'] += 1
        if any(path in conflicts for path in candidates):
            counts['ownership_conflicts'] += 1
            continue
        if registered_ok or not folder or len(copies) != 1 or not assets_ok or not row['has_content']:
            continue
        if not text_ok or not _matches_database(database, novel_id, folder, sync.write_markdown):
            counts['content_conflicts'] += 1
            continue
        changes.append((folder.relative_to(root).as_posix(), novel_id))
    counts['unmatched_archive_ids'] = len(index)
    counts['asset_paths_checked'] = len(verified_paths)
    counts['asset_paths_unmatched'] = len(mismatched_paths - matched_paths)
    counts['asset_paths_mixed'] = len(mismatched_paths & matched_paths)
    counts['repairable'] = len(changes)
    return counts, changes


def audit_archives(settings, *, backup: Path | None = None, verify_assets: bool = False,
                   verify_text: bool = False) -> dict:
    """Report aggregate discrepancies. Only a verified backup allows path corrections."""
    storage = settings.storage
    roots = {'public': storage.public_dir.absolute(), 'private': storage.private_dir.absolute()}
    public, private = (root.resolve() for root in roots.values())
    if public.is_relative_to(private) or private.is_relative_to(public):
        raise ValueError('公开和私密归档根目录必须独立')
    if backup is not None and any(_kind(root) != 'directory' for root in roots.values()):
        raise ValueError('修正前请确认公开和私密归档根目录均已挂载')
    with closing(_open_existing(storage.db_path, writable=backup is not None)) as database:
        version = database.execute('PRAGMA data_version').fetchone()[0]
        if backup is not None:
            backup_database(storage.db_path, backup)
        with database:
            database.execute('BEGIN' if backup is None else 'BEGIN IMMEDIATE')
            if backup is not None and database.execute('PRAGMA data_version').fetchone()[0] != version:
                raise RuntimeError('快照期间书库发生变化，请暂停同步后重试')
            counts, changes = _scan(database, roots, settings.sync, verify_assets, verify_text)
            if backup is not None and changes:
                result = database.executemany('UPDATE novels SET archive_dir=? WHERE novel_id=?', changes)
                counts['repaired'] = result.rowcount
    return counts

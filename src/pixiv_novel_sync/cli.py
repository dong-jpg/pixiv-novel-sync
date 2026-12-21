from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
import re
import sqlite3

from yaml import YAMLError

from .auth import PixivAuthManager
from .jobs.manager import JobManager
from .jobs.models import JobSource, JobSpec, JobStatus, JobType
from .jobs.outcome import task_outcome
from .jobs.runner import JobRunner
from .jobs.tasks import build_default_task_list, execute_task
from .logging_utils import configure_logging
from .settings import load_settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pixiv-novel-sync")
    parser.add_argument("--config", default="config/config.yaml", help="Path to config YAML")
    parser.add_argument("--env-file", default=None, help="Path to .env file")

    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("auth-check", help="Validate Pixiv auth settings")
    subparsers.add_parser("sync-bookmarks", help="Sync bookmarked novels")
    subparsers.add_parser("db-stats", help="Show database statistics")
    backup = subparsers.add_parser("backup-db", help="Create and verify a new SQLite snapshot")
    backup.add_argument("destination", type=Path)
    verify = subparsers.add_parser("verify-backup", help="Rehearse restoring a standalone database snapshot")
    verify.add_argument("snapshot", type=Path)
    verify.add_argument("--work-dir", type=Path, help="Parent directory for the temporary copy")
    verify.add_argument('--sha256', help='Expected SHA-256 from a trusted copy')
    subparsers.add_parser("db-space", help="Show read-only database space and Markdown statistics")
    audit = subparsers.add_parser("archive-audit", help="Check archive paths and files without network access")
    audit.add_argument("--repair-paths", action="store_true", help="Repair only unique, verified directory references")
    audit.add_argument("--backup", type=Path, help="New database backup required before repairs")
    audit.add_argument('--verify-assets', action='store_true', help='Compare archived files with stored SHA-256 hashes')
    audit.add_argument('--verify-text', action='store_true', help='Verify database text hashes and archived TXT/Markdown')

    sync_parser = subparsers.add_parser("sync", help="Build sync job specs")
    sync_parser.add_argument("tasks", nargs="*", default=None)
    status_check_parser = subparsers.add_parser("status-check", help="Build status check job specs")
    status_check_parser.set_defaults(tasks=None)
    status_check_parser.add_argument(
        "tasks",
        nargs="*",
        default=argparse.SUPPRESS,
    )
    subparsers.add_parser("pending-deletion-detection", help="Build pending deletion detection job spec")
    user_backup_parser = subparsers.add_parser("user-backup", help="Build user backup job spec")
    user_backup_parser.add_argument("user_id", type=int)

    web_parser = subparsers.add_parser("web-token-ui", help="Start local web UI for acquiring Pixiv refresh_token")
    web_parser.add_argument("--host", default="127.0.0.1", help="Bind host for token UI")
    web_parser.add_argument("--port", default=5010, type=int, help="Bind port for token UI")
    return parser


def build_job_spec_from_args(args: argparse.Namespace) -> JobSpec:
    if args.command == "sync":
        return JobSpec(source=JobSource.CLI, job_type=JobType.SYNC, task_types=list(args.tasks or []))
    if args.command == "status-check":
        tasks = args.tasks if args.tasks is not None else ["user_status", "novel_status", "series_status"]
        return JobSpec(source=JobSource.CLI, job_type=JobType.STATUS_CHECK, task_types=list(tasks))
    if args.command == "pending-deletion-detection":
        return JobSpec(
            source=JobSource.CLI,
            job_type=JobType.PENDING_DELETION_DETECTION,
            task_types=["pending_deletion_detection"],
        )
    if args.command == "user-backup":
        return JobSpec(
            source=JobSource.CLI,
            job_type=JobType.USER_BACKUP,
            task_types=[f"user_backup:{args.user_id}"],
            params={"user_id": args.user_id},
        )
    raise RuntimeError(f"Unsupported job command: {args.command}")


def run_job_command(args: argparse.Namespace, settings: object) -> int:
    spec = build_job_spec_from_args(args)
    if spec.job_type == JobType.SYNC and not spec.task_types:
        spec.task_types = build_default_task_list(settings)

    manager = JobManager()
    state = manager.submit(spec)
    runner = JobRunner(manager=manager, executor=lambda task_type, context: execute_task(task_type, settings, context))
    result = runner.run(state.job_id)
    outcome = task_outcome(result.stats) if result.status == JobStatus.SUCCEEDED else result.status.value

    output = {
        "job_id": result.job_id,
        "status": outcome,
        "message": "部分完成" if outcome == 'partial' else result.message,
        "stats": result.stats,
        "error": result.error,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if outcome == JobStatus.SUCCEEDED.value else 1


def _run_maintenance(args: argparse.Namespace) -> dict:
    from .maintenance import audit_archives, backup_database, database_space_report, verify_backup

    if args.command == 'verify-backup':
        return verify_backup(args.snapshot, work_dir=args.work_dir, expected_sha256=args.sha256)
    try:
        settings = load_settings(config_path=args.config, env_path=args.env_file)
    except (OSError, ValueError, TypeError, YAMLError) as exc:
        raise ValueError('请检查配置文件的格式和读取权限') from exc
    if args.command == 'backup-db':
        return backup_database(settings.storage.db_path, args.destination)
    if args.command == 'db-space':
        return database_space_report(settings.storage.db_path)
    return audit_archives(settings, backup=args.backup, verify_assets=args.verify_assets, verify_text=args.verify_text)


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    if args.command in {'backup-db', 'verify-backup', 'archive-audit', 'db-space'}:
        if args.command == 'archive-audit' and args.repair_paths != (args.backup is not None):
            parser.error('--repair-paths 和 --backup 必须一起使用')
        if args.command == 'verify-backup' and args.sha256 is not None and not re.fullmatch('[a-fA-F0-9]{64}', args.sha256):
            parser.error('--sha256 需要 64 位十六进制摘要')
        try:
            result = _run_maintenance(args)
        except FileExistsError:
            parser.exit(1, '备份目标或附属文件已存在，请指定新文件。\n')
        except OSError as exc:
            parser.exit(1, f'文件操作失败，请核对路径、权限及可用空间（{type(exc).__name__}）。\n')
        except (sqlite3.Error, UnicodeError):
            parser.exit(1, '数据无法读取，请检查数据库完整性和文件编码。\n')
        except (ValueError, RuntimeError) as exc:
            parser.exit(1, f'维护操作已停止：{exc}\n')
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    settings = load_settings(config_path=args.config, env_path=args.env_file)
    configure_logging(settings.log_level)

    if args.command == "auth-check":
        run_auth_check(args.config, args.env_file)
    elif args.command == "sync-bookmarks":
        from .jobs.quick_sync import run_bookmark_sync

        stats = run_bookmark_sync(settings)
        # S13：收藏同步失败（fetch_failed / 其他 incomplete / truncated）应当退出 1，
        # 供遗留定时器识别；webapp 的状态判定逻辑在 _task_log_status_for_stats。
        if task_outcome(stats) != 'succeeded':
            raise SystemExit(1)
    elif args.command == "db-stats":
        from .storage_db import Database, prepare_schema

        db = Database(settings.storage.db_path)
        try:
            prepare_schema(db)
            print(db.export_stats())
        finally:
            db.close()
    elif args.command == "web-token-ui":
        from waitress import serve

        from .webapp import create_app

        app = create_app(config_path=args.config, env_path=args.env_file)
        serve(app, host=args.host, port=args.port, threads=8, max_request_body_size=17 * 1024**2)
    elif args.command in {
        "sync",
        "status-check",
        "pending-deletion-detection",
        "user-backup",
    }:
        raise SystemExit(run_job_command(args, settings))


def run_auth_check(config_path: str | Path, env_path: str | Path | None) -> None:
    settings = load_settings(config_path=config_path, env_path=env_path)
    auth = PixivAuthManager(settings.pixiv)
    _, result = auth.login()

    output = {
        "user_id": result.user_id,
        "has_access_token": bool(result.access_token),
        "has_refresh_token": bool(result.refresh_token),
    }
    logging.getLogger(__name__).info("Auth check passed")
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

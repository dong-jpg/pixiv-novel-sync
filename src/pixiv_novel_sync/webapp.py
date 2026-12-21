from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import logging
import secrets
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import requests as http_requests
from flask import Flask, Response, abort, g, jsonify, redirect, render_template, request, session, url_for

from . import __version__
from .jobs.manager import JobManager
from .jobs.models import JobSource, JobSpec, JobState, JobStatus, JobType
from .jobs.outcome import task_outcome as _task_log_status_for_stats
from .jobs.runner import JobRunner
from .jobs.tasks import execute_task
from .oauth_helper import OAuthManager
from .settings import Settings
from .storage_db import Database, prepare_schema
from .storage_files import FileStorage
from .utils_env import secure_atomic_write, update_env_keys
from .web.auth_sessions import (
    AUTH_EXPIRY_KEY,
    AUTH_SESSION_KEY,
    BROWSER_SESSION_SECONDS,
    REMEMBER_SESSION_SECONDS,
    AbsoluteAuthSessionInterface,
    credential_version,
    hash_session_id,
    safe_next_path,
    session_record_is_current,
)
from .web.managers import AutoSyncScheduler, SettingsManager, TASK_LABELS
from .web.managers import scheduler_task_priority
from .web.removals import RemovalChanged, confirm_removal, remove_novel
from .work_analysis.coordinator import WorkAnalysisCoordinator
from .work_analysis.contracts import WorkAnalysisError
from .work_analysis.executor import WorkAnalysisExecutor
from .web.utils import (
    _oauth_task_public_payload,
    _shared_job_to_dict,
    _job_to_dict,
    _scheduler_job_spec,
    _web_job_spec,
    _safe_int,
    _restricts_to_label,
    _external_base_url,
    _check_pixiv_user_status,
)

# 经 webapp 再导出：jobs/services.py 依赖 _check_novel_status/_check_series_status，
# tests/test_archive_integrity.py 依赖 _remove_archive_files
from .web.utils import _check_novel_status as _check_novel_status, _check_series_status as _check_series_status  # noqa: F401
from .web.utils import _remove_archive_files as _remove_archive_files  # noqa: F401

__all__ = ["create_app", "_check_novel_status", "_check_series_status", "_remove_archive_files"]

logger = logging.getLogger(__name__)
_PROXY_IMAGE_MAX_BYTES = 25 * 1024 * 1024
_PROXY_IMAGE_CHUNK_SIZE = 64 * 1024

# Nginx 图片缓存目录（可用环境变量覆盖，便于测试）与遍历上限
_NGINX_CACHE_DIR_ENV = "PIXIV_NGINX_CACHE_DIR"
_NGINX_CACHE_DIR_DEFAULT = "/var/cache/nginx/pixiv_img"
_CACHE_SCAN_MAX_FILES = 50000


def _nginx_cache_dir() -> Path:
    return Path(os.getenv(_NGINX_CACHE_DIR_ENV) or _NGINX_CACHE_DIR_DEFAULT)


def _open_database(current_settings: Settings) -> Database:
    """创建 Database 并初始化 schema；init 失败时确保连接被关闭。

    统一辅助：修复大量路由中 db.init_schema() 位于 try/finally 之外、
    初始化抛异常时连接泄漏的问题。调用方仍负责 finally: db.close()。
    """
    db = Database(current_settings.storage.db_path)
    try:
        prepare_schema(db)
    except BaseException:
        db.close()
        raise
    return db


class _LoginFailureTracker:
    """登录失败限流：滑动窗口 + 条目上限（防止 dict 无界增长），读写加锁。"""

    def __init__(
        self,
        max_entries: int = 2048,
        window_seconds: float = 300.0,
        max_failures: int = 5,
    ) -> None:
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}
        self.max_entries = max_entries
        self.window_seconds = window_seconds
        self.max_failures = max_failures

    def is_blocked(self, client: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            failures = [ts for ts in self._failures.get(client, []) if now - ts < self.window_seconds]
            if failures:
                self._failures[client] = failures
            else:
                self._failures.pop(client, None)
            return len(failures) >= self.max_failures

    def record_failure(self, client: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            failures = [ts for ts in self._failures.get(client, []) if now - ts < self.window_seconds]
            failures.append(now)
            self._failures[client] = failures
            if len(self._failures) > self.max_entries:
                overflow = len(self._failures) - self.max_entries
                for key in sorted(self._failures, key=lambda k: self._failures[k][-1])[:overflow]:
                    self._failures.pop(key, None)

    def clear(self, client: str) -> None:
        with self._lock:
            self._failures.pop(client, None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._failures)


_EMPTY_ARCHIVE_STATS = {"dirs_removed": 0, "files_removed": 0, "missing": 0, "skipped": 0}


class _ArchiveTrash:
    """归档删除的"回收站"暂存：先把文件搬到同卷 .trash 目录，DB 提交成功后再清空。

    修复原先"先删文件再写库"的顺序问题：DB 删除失败时可以把文件原样移回。
    路径计算逻辑与 web.utils._remove_archive_files 保持一致。
    """

    def __init__(self, settings: Settings, archive_refs: list[dict[str, Any]]) -> None:
        self._storage = FileStorage(settings)
        self._trash_root = (
            settings.storage.public_dir.parent / ".trash" / uuid.uuid4().hex
        )
        self._moves: list[tuple[Path, Path]] = []
        self.stats = dict(_EMPTY_ARCHIVE_STATS)
        self._novel_dirs, self._asset_paths = self._storage._collect_archive_paths(archive_refs)

    def _move_to_trash(self, source: Path) -> None:
        self._trash_root.mkdir(parents=True, exist_ok=True)
        # 在搬走唯一副本前标记；崩溃或恢复失败时禁止按年龄清除。
        (self._trash_root / ".recovery-required").touch(exist_ok=True)
        dest = self._trash_root / str(len(self._moves))
        # move 跨卷时会先复制再删源；删除中途失败也必须追踪完整目标副本。
        self._moves.append((source, dest))
        shutil.move(str(source), str(dest))

    def stage(self) -> None:
        """把所有待删文件/目录搬进 trash（尚未真正删除）。"""
        moved_dirs: set[Path] = set()
        seen_dirs: set[Path] = set()
        for novel_dir in self._novel_dirs:
            try:
                dir_key = (
                    novel_dir.resolve()
                    if novel_dir.exists()
                    else novel_dir.parent.resolve() / novel_dir.name
                )
            except OSError:
                self.stats["skipped"] += 1
                continue
            if dir_key in seen_dirs:
                continue
            seen_dirs.add(dir_key)
            if not self._storage._is_inside_storage(novel_dir):
                self.stats["skipped"] += 1
                logger.warning("Skip deleting archive outside storage roots: %s", novel_dir)
                continue
            if not novel_dir.exists():
                self.stats["missing"] += 1
                continue
            resolved_dir = novel_dir.resolve()
            was_dir = resolved_dir.is_dir()
            self._move_to_trash(resolved_dir)
            if was_dir:
                moved_dirs.add(resolved_dir)
                self.stats["dirs_removed"] += 1
            else:
                self.stats["files_removed"] += 1

        for asset_path in self._asset_paths:
            try:
                asset_key = (
                    asset_path.resolve()
                    if asset_path.exists()
                    else asset_path.parent.resolve() / asset_path.name
                )
            except OSError:
                self.stats["skipped"] += 1
                continue
            if any(asset_key.is_relative_to(directory) for directory in moved_dirs):
                continue
            if not self._storage._is_inside_storage(asset_path):
                self.stats["skipped"] += 1
                logger.warning("Skip deleting asset outside storage roots: %s", asset_path)
                continue
            if not asset_path.exists():
                self.stats["missing"] += 1
                continue
            resolved_asset = asset_path.resolve()
            if resolved_asset.is_file():
                self._move_to_trash(resolved_asset)
                self.stats["files_removed"] += 1

    def commit(self) -> dict[str, int]:
        """DB 已提交：真正删除 trash 中的文件，返回统计。"""
        shutil.rmtree(self._trash_root, ignore_errors=True)
        return self.stats

    def rollback(self) -> None:
        """DB 失败：把文件移回原位。"""
        pending: list[tuple[Path, Path]] = []
        for source, dest in reversed(self._moves):
            try:
                if not dest.exists() and not dest.is_symlink():
                    if source.exists() or source.is_symlink():
                        continue  # 搬移尚未产生目标，源副本仍完整保留。
                    raise FileNotFoundError(f"归档源与暂存均缺失: {source}")
                if source.exists() or source.is_symlink():
                    raise FileExistsError(f"恢复目标已存在，保留双方副本: {source}")
                source.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dest), str(source))
            except Exception as exc:
                pending.append((source, dest))
                logger.error("归档回收站回滚失败，副本保留于 %s -> %s: %s", dest, source, exc)
        self._moves = list(reversed(pending))
        if not pending:
            shutil.rmtree(self._trash_root, ignore_errors=True)


def _sweep_stale_trash(trash_root: Path, *, max_age_seconds: float = 86400) -> int:
    """清理过期旧暂存；带恢复标记的副本保留供人工恢复。"""
    if not trash_root.is_dir():
        return 0
    cutoff = time.time() - max_age_seconds
    removed = 0
    for child in trash_root.iterdir():
        try:
            if child.is_symlink() or (child / ".recovery-required").exists():
                continue
            if child.stat().st_mtime >= cutoff:
                continue
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
            removed += 1
        except OSError as exc:
            logger.warning("清理回收站失败 %s: %s", child, exc)
    return removed


def _remove_archive_files_atomic(
    settings: Settings,
    archive_refs: list[dict[str, Any]],
    db_delete: Callable[[], Any],
) -> dict[str, int]:
    """安全顺序删除：文件先入 trash → 执行 DB 删除并提交 → 清空 trash。

    DB 删除抛异常时文件被移回原位，异常继续向上抛。
    """
    trash = _ArchiveTrash(settings, archive_refs)
    try:
        trash.stage()
        db_delete()
    except BaseException:
        trash.rollback()
        raise
    return trash.commit()


@dataclass(frozen=True, slots=True)
class _AutoSyncSchedulerOwner:
    scheduler: AutoSyncScheduler
    job_manager: JobManager

    @property
    def sync_job_manager(self) -> JobManager:
        """保留：仅测试/兼容用途。兼容旧测试/扩展读取；生产状态统一由 JobManager 持有。"""
        return self.job_manager


_auto_sync_scheduler_registry: dict[str, _AutoSyncSchedulerOwner] = {}
_auto_sync_scheduler_registry_lock = threading.Lock()


def _scheduler_registry_key(db_path: Path) -> str:
    return os.path.normcase(str(Path(db_path).expanduser().resolve(strict=False)))


def _claim_scheduler_owner(key: str, scheduler: AutoSyncScheduler) -> bool:
    with _auto_sync_scheduler_registry_lock:
        current = _auto_sync_scheduler_registry.get(key)
        if current is not None and current.scheduler is not scheduler:
            return False
        if current is None:
            _auto_sync_scheduler_registry[key] = _AutoSyncSchedulerOwner(
                scheduler=scheduler,
                job_manager=scheduler.shared_job_manager,
            )
        return True


def _release_scheduler_owner(key: str, scheduler: AutoSyncScheduler) -> None:
    with _auto_sync_scheduler_registry_lock:
        current = _auto_sync_scheduler_registry.get(key)
        if current is not None and current.scheduler is scheduler and scheduler.work_coordinator is not None:
            return
        if current is not None and current.scheduler is scheduler:
            _auto_sync_scheduler_registry.pop(key, None)


# task_logs 里表示「跑了但没跑完」的终态。前端 dashboard_logs.html 已把它渲染成
# 黄色「部分完成」，这里复用同一取值。

# 单条任务日志的 stats 体积上限。生产实测 recommendation_run 每轮往 stats 里写
# 351 KB（整个候选列表连正文摘要），100 行日志合计 6.42 MB，均值 67 KB/行——而这些
# 数据本来就在推荐表里，日志里再抄一份既撑大库也让详情弹窗要加载几百 KB JSON。
_TASK_LOG_STATS_MAX_BYTES = 8192
# 单个字段的保留上限：小于这个尺寸的一律留下（status_counts、source_scope 这类小 dict
# 是诊断的主要依据，不能被一刀切掉）。
_TASK_LOG_STATS_FIELD_MAX_BYTES = 512


def _prune_stats_for_log(stats: dict[str, Any] | None) -> dict[str, Any] | None:
    """写进 task_logs 前给 stats 瘦身：只留摘要，不留业务负载。

    按体积裁剪而不是按字段名黑名单：黑名单每加一个新任务就得改一次，漏了不会有人
    发现；按体积裁剪对以后新增的胖字段自动生效。被裁掉的字段会在 ``_pruned`` 里留下
    「类型 + 元素数 + 字节数」，所以日志里看得出「这里原本有东西」而不是凭空消失。

    只裁日志，不裁 ``JobState.stats``：运行中的进度接口读的是内存里那份完整对象。
    """
    if not isinstance(stats, dict):
        return stats
    try:
        encoded = json.dumps(stats, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return stats
    if len(encoded.encode("utf-8")) <= _TASK_LOG_STATS_MAX_BYTES:
        return stats

    pruned: dict[str, Any] = {}
    dropped: dict[str, str] = {}
    for key, value in stats.items():
        if value is None or isinstance(value, (int, float, bool)):
            pruned[key] = value
            continue
        try:
            size = len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
        except (TypeError, ValueError):
            size = _TASK_LOG_STATS_FIELD_MAX_BYTES + 1
        if size <= _TASK_LOG_STATS_FIELD_MAX_BYTES:
            pruned[key] = value
            continue
        if isinstance(value, list):
            dropped[key] = f"list[{len(value)}] {size}B"
        elif isinstance(value, dict):
            dropped[key] = f"dict[{len(value)}] {size}B"
        else:
            dropped[key] = f"{type(value).__name__} {size}B"
    if dropped:
        pruned["_pruned"] = dropped
    return pruned


def _refresh_rescue_chapters(db: Database, chapter_ids: list[int] | tuple[int, ...]) -> None:
    """刷新系列解绑影响的每个章节。

    ``delete_series`` 会保留章节记录并返回章节 ID。Web 层必须消费这些 ID，
    让每个章节立即重新分类（包括历史父系列关系）。所有章节合并为一次范围
    刷新：逐章刷新会让同一系列被重建 N 次。重复 ID 会被忽略。
    """
    novel_ids = list(dict.fromkeys(int(value) for value in chapter_ids))
    if novel_ids:
        db.refresh_rescue_scope(novel_ids=novel_ids)


def _get_or_create_scheduler_owner(
    key: str,
    *,
    config_path: str | None,
    env_path: str | None,
    job_manager: JobManager,
    submit_task: Any = None,
    run_task: Any = None,
    get_task: Any = None,
    cancel_task: Any = None,
) -> tuple[AutoSyncScheduler, bool]:
    with _auto_sync_scheduler_registry_lock:
        existing = _auto_sync_scheduler_registry.get(key)
        if existing is not None:
            return existing.scheduler, False
        scheduler = AutoSyncScheduler(
            config_path=config_path,
            env_path=env_path,
            shared_job_manager=job_manager,
            submit_task=submit_task,
            run_task=run_task,
            get_task=get_task,
            cancel_task=cancel_task,
        )
        scheduler._lifecycle_claim = lambda owner: _claim_scheduler_owner(key, owner)
        scheduler._lifecycle_release = lambda owner: _release_scheduler_owner(key, owner)
        _auto_sync_scheduler_registry[key] = _AutoSyncSchedulerOwner(
            scheduler=scheduler,
            job_manager=job_manager,
        )
        return scheduler, True


def _load_or_create_flask_secret(env_path: str | None) -> str:
    env_secret = os.getenv("PIXIV_FLASK_SECRET")
    if env_secret:
        return env_secret

    path = Path(env_path or os.getenv("ENV_PATH", ".env"))
    return update_env_keys(path, {"PIXIV_FLASK_SECRET": os.urandom(32).hex()},
                           writer=secure_atomic_write, keep_existing=True)["PIXIV_FLASK_SECRET"]



def create_app(
    config_path: str | None = None,
    env_path: str | None = None,
    *,
    start_scheduler: bool | None = None,
) -> Flask:
    app = Flask(__name__, template_folder="templates")
    app.config["MAX_CONTENT_LENGTH"] = 2 * 1024**2

    @app.before_request
    def check_request_size():
        if request.endpoint == "preflight_ai_agent":
            return None
        limit = request.max_content_length
        if limit is not None and request.content_length is not None and request.content_length > limit:
            abort(413)

    @app.errorhandler(413)
    def request_body_too_large(_error):
        return _api_error("请求体超过允许大小", 413, {"max_bytes": request.max_content_length})

    # 修改 Jinja2 变量分隔符，避免与 Vue 3 的 {{ }} 冲突
    app.jinja_env.variable_start_string = "{["
    app.jinja_env.variable_end_string = "]}"
    app.secret_key = _load_or_create_flask_secret(env_path)
    # 加固 cookie：HttpOnly + SameSite=Lax。
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_REFRESH_EACH_REQUEST"] = False
    app.permanent_session_lifetime = timedelta(seconds=REMEMBER_SESSION_SECONDS)
    app.session_interface = AbsoluteAuthSessionInterface()
    settings_manager = SettingsManager(config_path)
    # Secure 必须在 load() 之后看环境变量：DASHBOARD_TRUST_PROXY / PIXIV_COOKIE_SECURE
    # 通常只写在 .env 里，create_app 进来时进程环境还没有它们。
    try:
        settings_manager.load(env_path=env_path)
    except Exception as exc:
        logger.warning("启动加载设置失败，cookie Secure 仅依据已有环境变量：%s", exc)
    _cookie_secure_raw = os.getenv("PIXIV_COOKIE_SECURE", "").strip().lower()
    if _cookie_secure_raw in {"1", "true", "yes", "on"}:
        app.config["SESSION_COOKIE_SECURE"] = True
    elif _cookie_secure_raw in {"0", "false", "no", "off"}:
        app.config["SESSION_COOKIE_SECURE"] = False
    elif os.getenv("DASHBOARD_TRUST_PROXY", "").strip().lower() in {"1", "true", "yes", "on"}:
        app.config["SESSION_COOKIE_SECURE"] = True
    shared_job_manager = JobManager()
    app.config["job_manager"] = shared_job_manager

    # Schema only; the attached owner serializes recovery once below.
    try:
        startup_db = _open_database(settings_manager.load(env_path=env_path))
        startup_db.close()
    except Exception:
        logger.warning("Shared startup schema preparation unavailable")

    try:
        startup_settings = settings_manager.load(env_path=env_path)
        swept = _sweep_stale_trash(startup_settings.storage.public_dir.parent / ".trash")
        if swept:
            logger.info("启动时清理了 %d 个超过 24 小时的回收站目录", swept)
    except Exception as exc:
        logger.warning("启动清理回收站失败：%s", exc)

    work_coordinator = None
    work_ai_factory = None
    preference_service = None
    preference_admission = None
    library_service = None

    def run_web_task(task_type: str, context: dict[str, Any]) -> dict[str, Any] | None:
        current_settings = settings_manager.load(env_path=env_path)
        if task_type == "work_analysis":
            if work_coordinator is None or work_ai_factory is None:
                raise RuntimeError("work_admission_unavailable")
            context = {**context, "work_control_scope": work_coordinator.work_control_scope}
            return WorkAnalysisExecutor(work_coordinator.db_factory, work_ai_factory).run(
                context["params"]["run_id"], context,
            )
        if task_type == "preference_summarize":
            if preference_service is None:
                raise RuntimeError("preference_learning_unavailable")
            context = {**context, "stop_requested": lambda: shared_job_manager.is_cancel_requested(context["job_id"])}
            return preference_service.execute(context["params"]["run_id"], context)
        return execute_task(task_type, current_settings, context)

    shared_job_runner: JobRunner | None = None

    def _api_error(error: str, status: int = 400, detail: Any | None = None):
        payload: dict[str, Any] = {"ok": False, "error": error}
        if detail is not None:
            payload["detail"] = detail
        return jsonify(payload), status

    def _submit_failure(exc: Exception, status: int = 400):
        if "已有同步任务正在运行" in str(exc):
            return _api_error("已有同步任务正在运行，请稍后再试", 409)
        return _api_error(str(exc), status)

    def _shared_job_logs_for_db(job: JobState) -> list[dict[str, Any]]:
        return [{"time": entry.time, "level": entry.level, "message": entry.message} for entry in job.logs]

    def _persist_shared_job_result(job_id: str) -> None:
        job = shared_job_manager.get_job(job_id)
        if job is None or job.status not in {JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED}:
            return
        log_id = job.progress.get("log_id")
        if not log_id:
            return
        current_settings = settings_manager.load(env_path=env_path)
        db = Database(current_settings.storage.db_path)
        try:
            prepare_schema(db)
            logs = _shared_job_logs_for_db(job)
            if job.status == JobStatus.SUCCEEDED:
                db.update_task_log(log_id, _task_log_status_for_stats(job.stats),
                                   stats=_prune_stats_for_log(job.stats), logs=logs)
            elif job.status == JobStatus.FAILED:
                db.update_task_log(log_id, JobStatus.FAILED.value, error_message=job.error, logs=logs)
            else:
                db.update_task_log(log_id, JobStatus.CANCELLED.value, logs=logs)
        except Exception:
            logger.error("Shared task log finalization failed")
        finally:
            db.close()

    def _run_shared_web_job(job_id: str) -> None:
        if shared_job_runner is None:
            raise RuntimeError("shared job runner is not initialized")
        try:
            shared_job_runner.run(job_id)
        finally:
            try:
                if preference_admission is not None:
                    preference_admission.finished(job_id)
                if work_coordinator is not None:
                    work_coordinator.on_job_finished(job_id)
            except Exception:
                logger.warning("Shared work completion reconciliation failed")
            _persist_shared_job_result(job_id)

    def _launch_shared_web_job(job_id: str) -> None:
        def run():
            try:
                job = shared_job_manager.get_job(job_id)
                if job is not None and job.spec.job_type in {JobType.WORK_ANALYSIS, JobType.PREFERENCE_SUMMARIZE}:
                    auto_sync_scheduler._run_and_watch_for_preemption(
                        settings_manager.load(env_path=env_path), job_id, "work_analysis", _run_shared_web_job,
                    )
                else:
                    _run_shared_web_job(job_id)
            except Exception:
                if shared_job_manager.abandon_reserved_start(job_id):
                    shared_job_manager.mark_failed(job_id, "shared_launch_failed")
                    _persist_shared_job_result(job_id)
                logger.warning("Shared work watcher failed")

        thread = threading.Thread(target=run, daemon=True)
        try:
            thread.start()
        except Exception:
            shared_job_manager.abandon_reserved_start(job_id)
            shared_job_manager.mark_failed(job_id, "shared_launch_failed")
            _persist_shared_job_result(job_id)
            raise RuntimeError("shared_launch_failed") from None

    def _check_shared_admission(spec, work_admission_priority, scheduler_priority):
        if work_admission_priority is not None:
            try:
                shared_job_manager.check_work_waiting_admission(spec, work_admission_priority)
            except RuntimeError as error:
                if str(error) == "shared_pending_full":
                    raise RuntimeError("已有同步任务正在运行，等待队列已满") from None
                raise RuntimeError("已有同步任务正在运行，请稍后再试") from None
            return
        active, waiting = shared_job_manager.shared_admission_snapshot()
        if scheduler_priority is not None:
            if spec.source != JobSource.SCHEDULER or type(scheduler_priority) is not int or not 1 <= scheduler_priority <= 3:
                raise ValueError("invalid_scheduler_admission")
            if not active and waiting and scheduler_priority < waiting[0].shared_priority:
                return
        if active or waiting:
            raise RuntimeError("已有同步任务正在运行，请稍后再试")

    def _submit_shared_job(
        spec: JobSpec,
        current_settings: Settings,
        task_type: str,
        task_name: str,
        *,
        is_auto_sync: bool = False,
        progress: dict[str, Any] | None = None,
        run_async: bool = True,
        work_admission_priority: int | None = None,
        scheduler_priority: int | None = None,
    ) -> JobState:
        if work_admission_priority is not None and run_async:
            raise ValueError("waiting work jobs require coordinator admission")
        def _mark_log_failed(log_id: int, message: str) -> None:
            db = _open_database(current_settings)
            try:
                db.update_task_log(log_id, JobStatus.FAILED.value, error_message=message)
            finally:
                db.close()

        # 已有任务时直接拒绝，不打开数据库。写日志仍放在锁外，
        # 避免迁移或磁盘 IO 挡住 get_job / is_cancel_requested。
        with shared_job_manager._lock:
            _check_shared_admission(spec, work_admission_priority, scheduler_priority)

        db = _open_database(current_settings)
        try:
            log_id = db.create_task_log(
                task_type=task_type,
                task_name=task_name,
                is_auto_sync=is_auto_sync,
            )
        finally:
            db.close()

        # 写日志的窗口里可能有别的请求入队，提交前再检查一次。
        try:
            with shared_job_manager._lock:
                _check_shared_admission(spec, work_admission_priority, scheduler_priority)
                if work_admission_priority is None:
                    job = shared_job_manager.submit(spec)
                else:
                    job = shared_job_manager.submit_work_waiting(spec, work_admission_priority)
        except Exception as exc:
            message = str(exc) if "已有同步任务正在运行" in str(exc) else "job submit failed"
            try:
                _mark_log_failed(log_id, message)
            except Exception:
                logger.warning("回写失败的任务日志也失败了", exc_info=True)
            raise

        job.progress["log_id"] = log_id
        # 回填 job_id：日志页按 job_id 关联内存任务与 task_logs 行。
        # RecordingDatabase 等测试替身没有 conn，用 try 包一层，让替身也能过。
        # 回填失败必须把已入队的 job 标成 failed，否则线程不会启动，队列永久占着。
        try:
            db = _open_database(current_settings)
            try:
                with db.transaction() as conn:
                    conn.execute(
                        "UPDATE task_logs SET job_id = ? WHERE id = ?",
                        (job.job_id, log_id),
                    )
            except AttributeError:
                pass
            finally:
                db.close()
        except Exception as exc:
            shared_job_manager.mark_failed(job.job_id, str(exc))
            try:
                _mark_log_failed(log_id, str(exc))
            except Exception:
                logger.warning("回写失败的任务日志也失败了", exc_info=True)
            raise
        if progress:
            shared_job_manager.update_progress(job.job_id, **progress)
        if run_async:
            _launch_shared_web_job(job.job_id)
        return job

    def _submit_scheduler_task(task_settings: Settings, task_name: str) -> JobState | None:
        params = None
        if task_name == "preference_analyze":
            params = {
                "scope": {
                    "batch_size": int(
                        getattr(task_settings.sync, "preference_analyze_batch_size", 200)
                        or 200
                    ),
                    "max_batches": 1,
                }
            }
        spec = _scheduler_job_spec(task_name, params)
        normalized_name = spec.task_types[0] if spec.task_types else task_name
        # task_name 是调度器内部键（novel_status / bookmarks / ...），直接写进
        # task_logs 会让任务日志页显示英文键名。这里翻成中文标签，与手动任务一致。
        display_name = TASK_LABELS.get(task_name) or TASK_LABELS.get(normalized_name) or task_name
        return _submit_shared_job(
            spec,
            task_settings,
            normalized_name,
            display_name,
            is_auto_sync=True,
            run_async=False,
            scheduler_priority=scheduler_task_priority(task_name),
        )

    oauth_manager = OAuthManager(env_path=env_path)

    # 启动定时同步调度器
    # 在 Werkzeug debug reloader 下，主进程会先启动一次再 fork 子进程；只在子进程启动调度器，避免双开
    _is_werkzeug_reload = os.getenv("WERKZEUG_RUN_MAIN") == "true"
    _flask_debug_enabled = os.getenv("FLASK_DEBUG", "").strip().lower() in {"1", "true", "yes", "on"}
    _is_debug = _flask_debug_enabled or bool(os.getenv("WERKZEUG_SERVER_FD"))
    auto_start_scheduler = not _is_debug or _is_werkzeug_reload
    should_start_scheduler = (
        auto_start_scheduler if start_scheduler is None else bool(start_scheduler)
    )
    registry_settings = settings_manager.load(env_path=env_path)
    registry_key = _scheduler_registry_key(registry_settings.storage.db_path)
    auto_sync_scheduler, scheduler_created = _get_or_create_scheduler_owner(
        registry_key, config_path=config_path, env_path=env_path,
        job_manager=shared_job_manager, submit_task=_submit_scheduler_task,
        run_task=_run_shared_web_job, get_task=shared_job_manager.get_job,
        cancel_task=shared_job_manager.request_cancel,
    )
    shared_job_manager = auto_sync_scheduler.shared_job_manager
    start_auto_sync_scheduler = should_start_scheduler and (
        scheduler_created or not auto_sync_scheduler.is_running()
    )

    shared_job_runner = JobRunner(shared_job_manager, run_web_task)
    app.config["work_config_path"] = config_path
    app.config["work_env_path"] = env_path

    def work_database():
        current = settings_manager.load(env_path=env_path)
        if _scheduler_registry_key(current.storage.db_path) != registry_key or not current.storage.db_path.is_file():
            raise WorkAnalysisError("storage_unavailable", 503)
        return Database(current.storage.db_path)

    with _auto_sync_scheduler_registry_lock:
        work_coordinator = auto_sync_scheduler.work_coordinator
        new_work_owner = work_coordinator is None
        if new_work_owner:
            work_coordinator = WorkAnalysisCoordinator(
                shared_job_manager, _submit_shared_job, _launch_shared_web_job,
                lambda: settings_manager.load(env_path=env_path),
                db_factory=work_database, scheduler=auto_sync_scheduler,
            )
            auto_sync_scheduler.work_coordinator = work_coordinator
            auto_sync_scheduler.cancel_task = work_coordinator.cancel_shared_job
    app.extensions["work_analysis_coordinator"] = work_coordinator

    if new_work_owner:
        try:
            work_coordinator.startup_recover()
        except Exception:
            logger.warning("Work analysis startup recovery unavailable")

    def close_work_analysis_owner():
        # Application/process teardown only, never an HTTP auto-sync action.
        # Call after request serving stops and existing workers have drained.
        work_coordinator.close()
        auto_sync_scheduler.stop()
        thread = auto_sync_scheduler._thread
        if thread is not None and thread.is_alive():
            raise RuntimeError("shared_owner_still_active")
        with _auto_sync_scheduler_registry_lock:
            if auto_sync_scheduler.work_coordinator is work_coordinator:
                auto_sync_scheduler.work_coordinator = None
        _release_scheduler_owner(registry_key, auto_sync_scheduler)

    app.extensions["close_work_analysis_owner"] = close_work_analysis_owner
    app.config["job_manager"] = shared_job_manager
    app.config["run_shared_job"] = _run_shared_web_job
    app.config["submit_shared_web_job"] = _submit_shared_job
    app.config["auto_sync_scheduler"] = auto_sync_scheduler

    def _auto_login_worker(task, username, password, proxy, timeout):
        """后台线程：用 Playwright 无头浏览器自动完成 Pixiv OAuth 登录"""
        from .playwright_login import PlaywrightLoginHelper
        try:
            helper = PlaywrightLoginHelper(proxy=proxy, timeout=timeout)
            result = helper.login(task.login_url, username, password)
            if result.success and result.callback_url:
                task.message = "登录成功，正在兑换 token..."
                oauth_manager.exchange_callback_url(task, result.callback_url)
                if task.refresh_token:
                    oauth_manager.save_to_env(task.refresh_token, task.user_id)
                    task.status = "done"
                    task.message = "自动登录成功，token 已保存"
                else:
                    task.status = "failed"
                    task.message = "token 兑换失败：未获取到 refresh_token"
            else:
                task.status = "failed"
                task.message = result.error or "自动登录失败"
        except Exception as exc:
            task.status = "failed"
            task.message = f"自动登录异常: {exc}"
            logger.exception("Playwright 自动登录失败")

    # --- 认证中间件 ---
    # /proxy/image 需要登录（防止开放代理）。OAuth 回调与健康检查路径必须豁免（无 cookie 场景）。
    # /nginx-health 不在豁免名单里：它曾是 nginx 探活专用路径，实际从未注册路由，
    # 留在豁免表只会让人误以为存在一条无认证入口。
    _AUTH_EXEMPT_PATHS = {
        "/api/auth/login",
        "/api/csrf-token",
        "/api/health",
    }

    _CSRF_EXEMPT_PATHS = {
        "/api/auth/login",
        "/api/health",
    }
    _MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
    _login_failures = _LoginFailureTracker()
    app.config["login_failure_tracker"] = _login_failures

    def _authenticated_session_fresh(current_settings: Settings) -> bool:
        token_hash = hash_session_id(session.get(AUTH_SESSION_KEY))
        if token_hash is None:
            if any(key in session for key in (AUTH_SESSION_KEY, "authenticated", "authenticated_at")):
                session.clear()
            return False
        # Do not clear/modify the cookie until verification has completed. A
        # transient connection/read error must fail closed but remain retryable.
        db = _open_database(current_settings)
        try:
            record = db.get_web_auth_session(token_hash)
        finally:
            db.close()
        version = credential_version(app.secret_key, str(current_settings.dashboard_token))
        if not session_record_is_current(record, version, time.time()):
            session.clear()
            return False
        return True

    def _auth_storage_unavailable(exc: Exception):
        logger.warning("Dashboard authentication storage unavailable (%s)", type(exc).__name__)
        return jsonify({"error": "authentication temporarily unavailable; please retry"}), 503

    def _get_csrf_token() -> str:
        token = session.get("csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["csrf_token"] = token
        return str(token)

    def _csrf_failed():
        return jsonify({"error": "csrf token invalid"}), 403

    # 是否信任反向代理注入的 X-Forwarded-For。仅当确实部署在可信反代（nginx 等）
    # 之后才应开启；否则客户端可伪造该头绕过本机判定。
    _trust_proxy = (os.getenv("DASHBOARD_TRUST_PROXY") or "").strip().lower() in {"1", "true", "yes", "on"}
    # 可信反代层数：真实客户端 IP 位于 X-Forwarded-For 右侧倒数第 hops 个条目。
    # 默认 1（单层 nginx）。用于抵御伪造 XFF 绕过限流 / 本机判定 (M2)。
    try:
        _trusted_proxy_hops = max(1, int(os.getenv("DASHBOARD_TRUSTED_PROXY_HOPS", "1")))
    except (ValueError, TypeError):
        _trusted_proxy_hops = 1
    _LOCAL_ADDRS = {"127.0.0.1", "::1", "localhost"}

    def _is_loopback_addr(addr: str) -> bool:
        candidate = (addr or "").strip()
        if not candidate:
            return False
        if candidate in _LOCAL_ADDRS:
            return True
        try:
            return ipaddress.ip_address(candidate).is_loopback
        except ValueError:
            return False

    def _client_addr() -> str:
        """解析真实客户端地址。反代后 remote_addr 恒为 127.0.0.1，必须看 XFF。

        安全要点 (M2)：真实的反代把客户端 IP **追加**到 XFF 右侧，攻击者只能在
        左侧伪造条目。因此取右数第 _trusted_proxy_hops 个条目（跳过我方可信代理层），
        而非最左值 —— 否则轮换伪造的最左 IP 即可绕过登录限流与本机判定。
        """
        if _trust_proxy:
            xff = request.headers.get("X-Forwarded-For", "")
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if len(parts) < _trusted_proxy_hops:
                return ""
            return parts[-_trusted_proxy_hops]
        return request.remote_addr or ""

    def _behind_proxy() -> bool:
        return bool(request.headers.get("X-Forwarded-For") or request.headers.get("X-Real-IP"))

    def _is_local_request() -> bool:
        return _is_loopback_addr(_client_addr())

    _ALLOWED_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

    def _request_hostname() -> str:
        raw = (request.host or "").strip().lower().rstrip(".")
        if raw.startswith("["):
            end = raw.find("]")
            return raw[1:end] if end > 1 else raw
        if raw.count(":") == 1:
            return raw.split(":", 1)[0]
        return raw

    def _csrf_blocked(path: str):
        if request.method not in _MUTATING_METHODS or path in _CSRF_EXEMPT_PATHS:
            return None
        submitted = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token") or ""
        expected = _get_csrf_token()
        try:
            matched = secrets.compare_digest(str(submitted).encode("utf-8"), expected.encode("utf-8"))
        except Exception:
            matched = False
        if not submitted or not matched:
            return _csrf_failed()
        return None

    @app.before_request
    def _check_auth():
        path = request.path
        if path.startswith("/api/rescue/v1/"):
            return
        current_settings = settings_manager.load(env_path=env_path)
        token = current_settings.dashboard_token
        if not token:
            # 安全加固：未配置 token 时仅允许真正的本机访问。
            # 若检测到代理头但未显式信任代理，说明很可能暴露在反代后，
            # 此时 remote_addr=127.0.0.1 不可信，一律拒绝，避免私密收藏泄漏。
            # 本机模式同样校验 Host 与 CSRF：DNS 重绑定和跨站表单都不能直接改库。
            if _behind_proxy() and not _trust_proxy:
                return jsonify({"error": "dashboard token required when behind a proxy"}), 403
            if not _is_local_request():
                return jsonify({"error": "dashboard token required for non-local access"}), 403
            if _request_hostname() not in _ALLOWED_LOCAL_HOSTS:
                return jsonify({"error": "host not allowed"}), 403
            blocked = _csrf_blocked(path)
            if blocked is not None:
                return blocked
            return
        if path in _AUTH_EXEMPT_PATHS:
            return
        if path.startswith("/static/"):
            return
        try:
            authenticated = _authenticated_session_fresh(current_settings)
        except Exception as exc:
            return _auth_storage_unavailable(exc)
        if authenticated:
            blocked = _csrf_blocked(path)
            if blocked is not None:
                return blocked
            return
        if request.method in {"GET", "HEAD"} and request.endpoint in {"index", "dashboard_home"}:
            return render_template("library_entry.html")
        # API 请求返回 401，页面请求重定向到登录
        if path.startswith("/api/"):
            return jsonify({"error": "unauthorized"}), 401
        next_path = request.full_path if request.query_string else request.path
        return redirect(url_for("auth_login", next=safe_next_path(next_path)))

    def _csp_nonce() -> str:
        """本次请求的 CSP nonce；模板里每个内联 <script> 都带 nonce="{[ csp_nonce() ]}"。"""
        nonce = getattr(g, "csp_nonce", None)
        if nonce is None:
            nonce = secrets.token_urlsafe(18)
            g.csp_nonce = nonce
        return nonce

    @app.context_processor
    def _inject_csp_nonce():
        return {"csp_nonce": _csp_nonce}

    @app.after_request
    def _add_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if response.mimetype == "text/html":
            # 内联脚本靠每次请求的 nonce 放行，不开 'unsafe-inline'，注入进页面的 <script> 不会执行。
            # Vue 全局版在浏览器里编译模板（new Function），必须 'unsafe-eval'。
            # 样式：模板里有 style="" 与 Vue 的 :style 绑定，只能放开 'unsafe-inline'。
            # 图片：封面走同源 /proxy/image，阅读器导出 EPUB 用 blob:，SVG 图标用 data:。
            response.headers.setdefault(
                "Content-Security-Policy",
                "; ".join(
                    (
                        "default-src 'self'",
                        f"script-src 'self' 'nonce-{_csp_nonce()}' 'unsafe-eval'",
                        "style-src 'self' 'unsafe-inline'",
                        "img-src 'self' data: blob:",
                        "font-src 'self' data:",
                        "connect-src 'self'",
                        "object-src 'none'",
                        "frame-ancestors 'none'",
                        "base-uri 'self'",
                        "form-action 'self'",
                    )
                ),
            )
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    script_versions = {
        'js/' + asset.name: hashlib.sha256(asset.read_bytes().replace(b'\r\n', b'\n')).hexdigest()[:12]
        for asset in (Path(app.static_folder) / 'js').glob('*.js')
    }

    @app.after_request
    def _cache_versioned_static(response):
        if request.endpoint != 'static' or response.status_code != 200:
            return response
        filename = request.view_args['filename']
        version = request.args.get('v')
        if filename.startswith('js/') and (not version or version != script_versions.get(filename)):
            response.headers['Cache-Control'] = 'private, no-store'
        elif version:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

    # 启动期安全提示：未配置 dashboard_token 时给出明确告警。
    if not (settings_manager.load(env_path=env_path).dashboard_token):
        logger.warning(
            "DASHBOARD_TOKEN 未配置：仅允许本机访问。若部署在反向代理后，"
            "请设置 DASHBOARD_TOKEN，并仅在可信反代下设置 DASHBOARD_TRUST_PROXY=1。"
        )

    def current_settings_for_routes() -> Settings:
        return settings_manager.load(env_path=env_path)

    from .ai_web import register_ai_routes
    register_ai_routes(app, current_settings_for_routes)
    from .work_analysis.service import WorkAnalysisService
    from .work_analysis_web import register_work_analysis_routes

    register_work_analysis_routes(app, WorkAnalysisService(
        work_coordinator.db_factory,
        lambda: app.extensions["pixiv_novel_sync.ai_service"],
        app.extensions["work_analysis_coordinator"],
    ))
    app.extensions["pixiv_novel_sync.work_ai_factory"] = lambda: app.extensions["pixiv_novel_sync.ai_service"]
    work_ai_factory = lambda: app.extensions["pixiv_novel_sync.work_ai_factory"]()

    from .preference_learning.admission import PreferenceLearningAdmission
    from .preference_learning.library import LibraryAnalysisService
    from .preference_learning.profiles import PreferenceLearningService
    from .preference_learning_web import register_preference_learning_routes

    with _auto_sync_scheduler_registry_lock:
        preference_service = auto_sync_scheduler.preference_learning_service
        library_service = auto_sync_scheduler.library_analysis_service
        preference_admission = auto_sync_scheduler.preference_learning_admission
        new_learning_owner = preference_service is None
        if new_learning_owner:
            preference_service = PreferenceLearningService(work_database, work_ai_factory)
            library_service = LibraryAnalysisService(work_database, work_ai_factory, work_coordinator)
            preference_admission = PreferenceLearningAdmission(
                preference_service, work_coordinator, _submit_shared_job,
                lambda: settings_manager.load(env_path=env_path),
            )
            auto_sync_scheduler.preference_learning_service = preference_service
            auto_sync_scheduler.library_analysis_service = library_service
            auto_sync_scheduler.preference_learning_admission = preference_admission

    if new_learning_owner:
        def recover_learning():
            preference_service.startup_recover()
            library_service.startup_recover()
            preference_admission.ready = True
            work_coordinator.set_discovery_hook(discover_learning, probe_idle=True)

        def discover_learning(reason=None):
            if not preference_admission.ready:
                if reason == "scheduler_tick" and shared_job_manager.shared_admission_is_idle():
                    recover_learning()
                return
            preference_admission.tick()
            library_service.tick(reason)

        try:
            recover_learning()
        except Exception:
            work_coordinator.set_discovery_hook(discover_learning)
            logger.warning("Preference learning startup recovery unavailable")

    def ensure_learning_scheduler():
        auto_sync_scheduler.start()
        work_coordinator.wake("created")

    register_preference_learning_routes(
        app, preference_service, library_service, ensure_scheduler=ensure_learning_scheduler,
        profile_control=preference_admission.control,
        admission_available=lambda: preference_admission.ready and work_coordinator.admission_ready,
    )

    from .preference_web import register_preference_routes
    register_preference_routes(app, current_settings_for_routes)

    from .rescue_web import register_rescue_routes
    register_rescue_routes(app, current_settings_for_routes, _client_addr)

    if start_auto_sync_scheduler:
        auto_sync_scheduler.start()

    @app.route("/api/auth/login", methods=["GET", "POST"])
    def auth_login():
        current_settings = settings_manager.load(env_path=env_path)
        token = current_settings.dashboard_token
        if not token:
            return redirect("/")
        next_path = safe_next_path(request.form.get("next", request.args.get("next")))
        remember_device = request.method == "POST" and request.form.get("remember_device") == "1"

        def login_page(error: str | None = None, status: int = 200):
            return Response(
                render_template(
                    "login.html", error=error, next_path=next_path, remember_device=remember_device,
                ),
                status=status,
                content_type="text/html; charset=utf-8",
            )

        if request.method == "GET":
            return login_page()
        import hmac as _hmac
        now = time.time()
        client = _client_addr()
        if _login_failures.is_blocked(client, now):
            response = login_page("尝试次数过多，请稍后再试。", 429)
            response.headers["Retry-After"] = str(int(_login_failures.window_seconds))
            return response
        input_token = request.form.get("token", "")
        # compare_digest 两边编码成 bytes：DASHBOARD_TOKEN 含中文等非 ASCII 时，
        # str 版本会直接抛 TypeError 变成 500，而不是按「密码错」计一次 401。
        if _hmac.compare_digest(input_token.encode("utf-8"), str(token).encode("utf-8")):
            session_id = secrets.token_urlsafe(32)
            lifetime = REMEMBER_SESSION_SECONDS if remember_device else BROWSER_SESSION_SECONDS
            expires_at = now + lifetime
            try:
                db = _open_database(current_settings)
                try:
                    db.replace_web_auth_session(
                        token_hash=hash_session_id(session_id),
                        credential_version=credential_version(app.secret_key, str(token)),
                        created_at=now,
                        expires_at=expires_at,
                        persistent=remember_device,
                        previous_token_hash=hash_session_id(session.get(AUTH_SESSION_KEY)),
                    )
                finally:
                    db.close()
            except Exception as exc:
                logger.warning("Dashboard login storage unavailable (%s)", type(exc).__name__)
                return login_page("登录服务暂时不可用，请稍后重试。", 503)
            # Only replace the browser cookie after the insert AND revoke commit.
            _login_failures.clear(client)
            session.clear()
            session.permanent = remember_device
            session[AUTH_SESSION_KEY] = session_id
            session[AUTH_EXPIRY_KEY] = expires_at
            _get_csrf_token()
            return redirect(next_path)
        _login_failures.record_failure(client, now)
        return login_page("密码错误，请重试。", 401)

    @app.get("/api/csrf-token")
    def csrf_token():
        return jsonify({"csrf_token": _get_csrf_token()})

    @app.route("/api/auth/logout", methods=["POST"])
    def auth_logout():
        token_hash = hash_session_id(session.get(AUTH_SESSION_KEY))
        if token_hash is not None:
            try:
                db = _open_database(settings_manager.load(env_path=env_path))
                try:
                    db.revoke_web_auth_session(token_hash)
                finally:
                    db.close()
            except Exception as exc:
                return _auth_storage_unavailable(exc)
        session.clear()
        return jsonify({"ok": True})

    @app.get("/proxy/image")
    def proxy_image():
        url = request.args.get("url", "").strip()
        if not url:
            return Response("Missing url parameter", status=400)
        try:
            parsed = urlparse(url)
            port = parsed.port
        except ValueError:
            return Response("Invalid image URL", status=400)
        if parsed.scheme not in {"http", "https"}:
            return Response("Invalid scheme", status=400)
        if port not in (None, 80, 443):
            return Response("Invalid port", status=400)
        hostname = parsed.hostname or ""
        if not (hostname == "pximg.net" or hostname.endswith(".pximg.net")):
            return Response("Only pixiv images are allowed", status=403)
        try:
            headers = {
                "Referer": "https://www.pixiv.net/",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            }
            current_settings = settings_manager.load(env_path=env_path)
            proxies = {"http": current_settings.pixiv.proxy, "https": current_settings.pixiv.proxy} if current_settings.pixiv.proxy else None
            resp = http_requests.get(url, headers=headers, timeout=15, verify=current_settings.pixiv.verify_ssl, proxies=proxies, allow_redirects=False, stream=True)
            # 不跟随 3xx：跟随重定向会让本端点变成开放代理（跳到非 pximg 域）。
            # 其余非 200 也不把上游错误体当图片回给前端。
            if resp.status_code != 200:
                resp.close()
                return Response(f"Upstream returned {resp.status_code}", status=502)
            content_length = resp.headers.get("Content-Length")
            try:
                declared_size = int(content_length) if content_length is not None else None
            except (TypeError, ValueError):
                declared_size = None
            if declared_size is not None and declared_size > _PROXY_IMAGE_MAX_BYTES:
                resp.close()
                return Response("Upstream image is too large", status=502)

            upstream_closed = False

            def close_upstream():
                nonlocal upstream_closed
                if not upstream_closed:
                    upstream_closed = True
                    resp.close()

            def stream_image():
                total_size = 0
                try:
                    for chunk in resp.iter_content(chunk_size=_PROXY_IMAGE_CHUNK_SIZE):
                        if not chunk:
                            continue
                        remaining = _PROXY_IMAGE_MAX_BYTES - total_size
                        if len(chunk) > remaining:
                            if remaining:
                                yield chunk[:remaining]
                            logger.warning("图片代理上游响应超过 %s 字节，已截断：%s", _PROXY_IMAGE_MAX_BYTES, url)
                            return
                        total_size += len(chunk)
                        yield chunk
                except Exception:
                    logger.exception("图片代理流式读取失败：%s", url)
                finally:
                    close_upstream()

            out = Response(stream_image(), content_type=resp.headers.get("Content-Type", "image/jpeg"))
            out.call_on_close(close_upstream)
            if resp.headers.get("Cache-Control"):
                out.headers["Cache-Control"] = resp.headers["Cache-Control"]
            return out
        except Exception as exc:
            return Response(f"Failed to fetch image: {exc}", status=502)

    @app.get("/")
    def index():
        return redirect("/dashboard")

    @app.get("/token-login")
    def token_login():
        return render_template("token_login.html")

    @app.get("/dashboard")
    def dashboard_home():
        return render_template("dashboard.html")

    @app.get("/dashboard/logs")
    def dashboard_logs_page():
        return render_template("dashboard_logs.html")

    @app.get("/dashboard/pending-deletions")
    def dashboard_pending_deletions_page():
        return render_template("dashboard_pending_deletions.html")

    @app.get("/api/token-config")
    def get_token_config():
        """检查是否配置了 Pixiv 账号密码（不泄露实际值）"""
        current_settings = settings_manager.load(env_path=env_path)
        has_credentials = bool(
            current_settings.pixiv.username
            and current_settings.pixiv.password
        )
        return jsonify({"has_credentials": has_credentials})

    @app.post("/api/token-jobs")
    def create_token_job():
        current_settings = settings_manager.load(env_path=env_path)
        has_credentials = bool(
            current_settings.pixiv.username
            and current_settings.pixiv.password
        )
        task = oauth_manager.create_task(_external_base_url(request))
        if has_credentials:
            # 自动登录模式：启动后台线程用 Playwright 完成登录
            task.status = "running"
            task.message = "正在自动登录 Pixiv..."
            worker = threading.Thread(
                target=_auto_login_worker,
                args=(task, current_settings.pixiv.username, current_settings.pixiv.password, current_settings.pixiv.proxy, current_settings.pixiv.timeout),
                daemon=True,
            )
            worker.start()
            return jsonify({
                "task_id": task.task_id,
                "status": task.status,
                "message": task.message,
                "login_url": task.login_url,
                "callback_url": task.callback_url,
                "mode": "auto",
            })
        else:
            return jsonify({
                "task_id": task.task_id,
                "status": task.status,
                "message": task.message,
                "login_url": task.login_url,
                "callback_url": task.callback_url,
                "mode": "manual",
            })

    @app.get("/api/token-jobs/<job_id>")
    def get_token_job(job_id: str):
        task = oauth_manager.get_task(job_id)
        if task is None:
            return jsonify({"error": "task not found"}), 404
        return jsonify(_oauth_task_public_payload(task, mode="oauth"))

    @app.post("/api/save-token")
    def save_token():
        manager = oauth_manager
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "请求体必须是 JSON 对象"}), 400
        refresh_token = str(payload.get("refresh_token") or "").strip()
        user_id_raw = payload.get("user_id")
        if user_id_raw in (None, ""):
            user_id = None
        else:
            # _safe_int 把非数字收成 0，和负数一样拒绝，避免 int() 抛出变成 500。
            user_id = _safe_int(user_id_raw, 0)
            if user_id <= 0:
                return jsonify({"error": "invalid user_id"}), 400
        if not refresh_token:
            return jsonify({"error": "missing refresh_token"}), 400
        # refresh_token 只允许 Pixiv 颁发的字符集：带换行的值写进 .env 会拆行，
        # 把下一行变成新的 KEY=VALUE，造成配置注入。
        if not re.fullmatch(r"[A-Za-z0-9_\-]{10,}", refresh_token):
            return jsonify({"error": "invalid refresh_token format"}), 400
        manager.save_to_env(refresh_token, user_id)
        return jsonify({"ok": True, "message": "已写入 .env"})

    @app.get("/oauth/task/<task_id>")
    def oauth_task(task_id: str):
        task = oauth_manager.get_task(task_id)
        if task is None:
            return jsonify({"error": "task not found"}), 404
        return jsonify(_oauth_task_public_payload(task, mode="oauth"))

    @app.post("/oauth/exchange/<task_id>")
    def oauth_exchange(task_id: str):
        task = oauth_manager.get_task(task_id)
        if task is None:
            return jsonify({"error": "task not found"}), 404
        payload = request.get_json(silent=True) or {}
        callback_url = str(payload.get("callback_url") or "").strip()
        if not callback_url:
            return jsonify({"error": "missing callback_url"}), 400
        try:
            oauth_manager.exchange_callback_url(task, callback_url)
        except Exception as exc:
            task.status = "failed"
            task.message = f"token 交换失败：{exc}"
            return jsonify({"error": task.message}), 400
        return jsonify({"ok": True, **_oauth_task_public_payload(task, mode="oauth")})

    @app.post("/oauth/save/<task_id>")
    def oauth_save(task_id: str):
        task = oauth_manager.get_task(task_id)
        if task is None:
            return jsonify({"error": "task not found"}), 404
        if not task.refresh_token:
            return jsonify({"error": "task has no refresh_token"}), 400
        oauth_manager.save_to_env(task.refresh_token, task.user_id)
        return jsonify({"ok": True, "message": "已写入 .env"})

    @app.get("/api/dashboard/status")
    def dashboard_status():
        current_settings = settings_manager.load(env_path=env_path)
        db = _open_database(current_settings)
        try:
            stats = db.dashboard_stats(current_settings.pixiv.user_id)
            current_user = db.get_user_summary(current_settings.pixiv.user_id)
        finally:
            db.close()
        latest_job = shared_job_manager.current_job()
        return jsonify(
            {
                "user_id": current_settings.pixiv.user_id,
                "current_user": current_user,
                "sync_enabled": current_settings.sync.enabled,
                "bookmark_restricts": current_settings.sync.bookmark_restricts,
                "bookmark_restricts_label": _restricts_to_label(current_settings.sync.bookmark_restricts),
                "max_items_per_run": current_settings.sync.max_items_per_run,
                "max_pages_per_run": current_settings.sync.max_pages_per_run,
                "delay_seconds_between_items": current_settings.sync.delay_seconds_between_items,
                "delay_seconds_between_pages": current_settings.sync.delay_seconds_between_pages,
                "series_sync_limit": current_settings.sync.series_sync_limit,
                "stats": stats,
                "latest_job": _job_to_dict(latest_job),
            }
        )

    def _utf8_json(payload: Any) -> Response:
        """不把汉字转成 \\uXXXX 的 JSON 响应，给正文/日志这类以中文为主的大响应用。

        Flask 默认 ensure_ascii：20 万字正文 0.61 MB 会变成 1.22 MB，手机端
        JSON.parse 也慢一个数量级。其余字段与 jsonify 一致（同一个 provider）。
        """
        return Response(
            app.json.dumps(payload, ensure_ascii=False),
            mimetype="application/json",
        )

    from .web.library import register_library_routes
    register_library_routes(app, current_settings_for_routes, _open_database, _utf8_json)

    from .web.reading_progress import register_reading_progress_routes
    register_reading_progress_routes(
        app, lambda: _open_database(settings_manager.load(env_path=env_path)))

    from .web.epub import register_epub_routes
    register_epub_routes(app, lambda: settings_manager.load(env_path=env_path), _open_database, FileStorage)

    @app.post("/api/dashboard/users/<int:user_id>/check")
    def check_user_status(user_id: int):
        current_settings = settings_manager.load(env_path=env_path)
        from .auth import PixivAuthManager
        db = None
        try:
            auth = PixivAuthManager(current_settings.pixiv)
            api, _ = auth.login()
            db = _open_database(current_settings)
            status = _check_pixiv_user_status(api, user_id)
            db.upsert_user_status(user_id, status)
            return jsonify({"ok": True, "status": status})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500
        finally:
            if db is not None:
                db.close()

    @app.post("/api/dashboard/users/<int:user_id>/sync")
    def sync_user_novels(user_id: int):
        """触发某用户全部小说的后台备份任务，避免阻塞 HTTP 请求。"""
        current_settings = settings_manager.load(env_path=env_path)
        try:
            spec = _web_job_spec([f"user_backup:{user_id}"])
            job = work_coordinator.request_sync(spec, current_settings, "user_backup", f"用户 {user_id} 备份")
        except Exception as exc:
            return _submit_failure(exc, 500)
        return jsonify({"ok": True, "job_id": job.job_id, "job": _shared_job_to_dict(job)})

    def _save_settings(payload: dict[str, Any], section: str | None = None) -> dict[str, Any]:
        before = settings_manager.load(env_path=env_path)
        saved = settings_manager.save_sync_settings(payload, section=section)
        after = settings_manager.load(env_path=env_path)
        auto_sync_scheduler.refresh_changed_schedules(before, after)
        return saved

    from .web.settings_routes import register_settings_routes
    register_settings_routes(app, current_settings_for_routes, _save_settings, _api_error)

    from .web.sync_routes import register_sync_routes
    register_sync_routes(app, current_settings_for_routes, settings_manager, _open_database, _api_error, _submit_failure)

    @app.get("/api/dashboard/logs")
    def get_logs():
        """获取任务日志列表。

        category=sync（默认）查 task_logs（同步/偏好/推荐）；category=ai 查 ai_jobs
        （AI 创作任务，只读投影为统一结构）。两张表不合并存储，仅在此处按分类分流。
        """
        try:
            page = request.args.get("page", 1, type=int)
            page_size = request.args.get("page_size", 20, type=int)
            task_type = request.args.get("task_type")
            status = request.args.get("status") or None
            is_auto = request.args.get("is_auto")
            days = max(1, min(request.args.get("days", 3, type=int) or 3, 90))
            category = request.args.get("category") or "sync"

            is_auto_sync = None
            if is_auto == "true":
                is_auto_sync = True
            elif is_auto == "false":
                is_auto_sync = False

            current_settings = settings_manager.load(env_path=env_path)
            db = _open_database(current_settings)
            try:
                if category == "ai":
                    result = db.get_ai_task_logs(
                        page=page,
                        page_size=page_size,
                        task_type=task_type,
                        status=status,
                        days=days,
                    )
                else:
                    result = db.get_task_logs(
                        page=page,
                        page_size=page_size,
                        task_type=task_type,
                        is_auto_sync=is_auto_sync,
                        days=days
                    )
                    for item in result.get("items", []):
                        item.setdefault("category", "sync")
            finally:
                db.close()
            return _utf8_json(result)
        except Exception as e:
            logger.error("获取日志失败：%s", e)
            return jsonify({"error": str(e)}), 500

    @app.get("/api/dashboard/logs/<int:log_id>")
    def get_log_detail(log_id: int):
        """获取单条任务日志详情"""
        try:
            current_settings = settings_manager.load(env_path=env_path)
            db = _open_database(current_settings)
            try:
                item = db.get_task_log_by_id(log_id)
            finally:
                db.close()
            if not item:
                return jsonify({"error": "log not found"}), 404
            return _utf8_json(item)
        except Exception as e:
            logger.error("获取日志详情失败：%s", e)
            return jsonify({"error": str(e)}), 500

    @app.get("/api/cache/status")
    def cache_status():
        cache_dir = _nginx_cache_dir()
        if not cache_dir.exists():
            return jsonify({"exists": False, "size_bytes": 0, "size_human": "0B"})
        total_size = 0
        file_count = 0
        truncated = False
        for f in cache_dir.rglob("*"):
            if f.is_file():
                total_size += f.stat().st_size
                file_count += 1
                if file_count >= _CACHE_SCAN_MAX_FILES:
                    # 遍历上限：超大缓存目录下避免无限扫描拖垮请求
                    truncated = True
                    break
        def human_size(size):
            for unit in ['B', 'KB', 'MB', 'GB']:
                if size < 1024:
                    return f"{size:.1f}{unit}"
                size /= 1024
            return f"{size:.1f}TB"
        return jsonify({
            "exists": True,
            "size_bytes": total_size,
            "size_human": human_size(total_size),
            "file_count": file_count,
            "truncated": truncated
        })

    @app.post("/api/cache/clear")
    def cache_clear():
        import shutil
        cache_dir = _nginx_cache_dir()
        if not cache_dir.exists():
            return jsonify({"ok": True, "message": "缓存目录不存在"})
        try:
            for item in cache_dir.iterdir():
                if item.is_dir():
                    shutil.rmtree(item)
                else:
                    item.unlink()
            return jsonify({"ok": True, "message": "缓存已清空"})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500
    
    # 数据删除 API
    @app.delete("/api/dashboard/novels/<int:novel_id>")
    def delete_novel(novel_id: int):
        """删除小说"""
        current_settings = settings_manager.load(env_path=env_path)
        db = _open_database(current_settings)
        try:
            archive_cleanup = remove_novel(db, current_settings, novel_id, _remove_archive_files_atomic)
            return jsonify({"ok": True, "message": "小说已删除", "archive_cleanup": archive_cleanup})
        except RemovalChanged as exc:
            return _api_error(str(exc), 409)
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500
        finally:
            db.close()
    
    @app.delete("/api/dashboard/series/<int:series_id>")
    def delete_series(series_id: int):
        """删除系列"""
        current_settings = settings_manager.load(env_path=env_path)
        db = _open_database(current_settings)
        try:
            with db.transaction():
                chapter_ids = db.delete_series(series_id)
                _refresh_rescue_chapters(db, chapter_ids)
            return jsonify({"ok": True, "message": "系列已删除"})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500
        finally:
            db.close()
    
    @app.delete("/api/dashboard/bookmarks/<int:novel_id>")
    def delete_bookmark(novel_id: int):
        """删除收藏记录"""
        current_settings = settings_manager.load(env_path=env_path)
        db = _open_database(current_settings)
        try:
            db.delete_bookmark(novel_id)
            return jsonify({"ok": True, "message": "收藏记录已删除"})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500
        finally:
            db.close()

    # ------------------------------------------------------------------
    # 待确认删除 API
    # ------------------------------------------------------------------

    @app.get("/api/dashboard/pending-deletions")
    def list_pending_deletions_api():
        current_settings = settings_manager.load(env_path=env_path)
        page = max(_safe_int(request.args.get("page", 1), 1), 1)
        page_size = _safe_int(request.args.get("page_size", 20), 20)
        item_type = request.args.get("item_type") or None
        if item_type not in (None, "novel", "series"):
            item_type = None
        db = _open_database(current_settings)
        try:
            payload = db.list_pending_deletions(page=page, page_size=page_size, item_type=item_type)
        finally:
            db.close()
        return jsonify(payload)

    @app.get("/api/dashboard/shell-data")
    def shell_data():
        """提供前端 Shell (Navbar 等) 需要的全局聚合数据"""
        current_settings = settings_manager.load(env_path=env_path)
        db = _open_database(current_settings)
        try:
            pending_count = db.get_pending_deletion_count()
            # 可以根据需要扩展用户信息等
        finally:
            db.close()
        return jsonify({
            "pending_count": pending_count
        })

    @app.post("/api/dashboard/pending-deletions/detect")
    def trigger_pending_detection():
        current_settings = settings_manager.load(env_path=env_path)
        try:
            spec = _web_job_spec(["pending_deletion_detection"])
            job = work_coordinator.request_sync(spec, current_settings, "pending_deletion_detection", "检测取消收藏/追更")
        except Exception as exc:
            return _submit_failure(exc)
        message = "检测任务已排队，等待共享执行槽" if job.shared_waiting else "检测任务已启动"
        return jsonify({"ok": True, "message": message, "job": _shared_job_to_dict(job)})

    @app.post("/api/dashboard/pending-deletions/<int:deletion_id>/confirm")
    def confirm_pending_deletion(deletion_id: int):
        current_settings = settings_manager.load(env_path=env_path)
        db = _open_database(current_settings)
        try:
            expected = request.args.get('remove_count')
            if expected is not None and (not expected.isdecimal() or len(expected) > 10):
                return _api_error('移除数量无效')
            result = confirm_removal(
                db, current_settings, deletion_id, _remove_archive_files_atomic, _refresh_rescue_chapters,
                expected_count=int(expected) if expected is not None else None,
                expected_revision=request.args.get('impact_revision'),
            )
            return jsonify({"ok": True, "message": "已确认移除", **result})
        except RemovalChanged as exc:
            return _api_error(str(exc), 409)
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500
        finally:
            db.close()

    @app.post("/api/dashboard/pending-deletions/<int:deletion_id>/restore")
    def restore_pending_deletion(deletion_id: int):
        current_settings = settings_manager.load(env_path=env_path)
        db = _open_database(current_settings)
        try:
            # 单事务恢复：restore + 来源补录 + 系列订阅恢复一并提交（原子）
            record = db.restore_pending_deletion_atomic(
                deletion_id,
                bookmark_source_key=str(current_settings.pixiv.user_id or 0),
            )
            if record is None:
                return jsonify({"error": "记录不存在或已处理"}), 404
            if record.get("refresh_failed"):
                return jsonify({
                    "ok": True,
                    "restored": True,
                    "message": "已恢复，但救援目录刷新失败",
                })
            return jsonify({"ok": True, "restored": True, "message": "已恢复"})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500
        finally:
            db.close()

    # ------------------------------------------------------------------
    # 健康检查 API
    # ------------------------------------------------------------------
    @app.get("/api/health")
    def health_check():
        """返回服务健康状态。探活不打开数据库。version 留给已有测试和契约。"""
        return jsonify({
            "status": "ok",
            "version": __version__,
        })

    # ------------------------------------------------------------------
    # 导出同步统计数据 API
    # ------------------------------------------------------------------
    @app.get("/api/dashboard/export/stats")
    def dashboard_export_stats():
        """导出同步统计数据"""
        current_settings = settings_manager.load(env_path=env_path)
        db = _open_database(current_settings)
        try:
            return jsonify(db.collect_library_export())
        except Exception as exc:
            logger.error("Export stats failed: %s", exc)
            return jsonify({"error": str(exc)}), 500
        finally:
            db.close()

    @app.context_processor
    def inject_task_labels():
        return {"task_labels": TASK_LABELS}

    return app


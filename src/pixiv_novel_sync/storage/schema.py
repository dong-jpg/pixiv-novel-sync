"""数据库 Schema 和迁移相关方法。

本模块包含所有数据库表结构定义和迁移逻辑。
"""
import logging
import time

from .utils import PIXIV_NOVEL_URL_PREFIX, PIXIV_SERIES_URL_PREFIX


logger = logging.getLogger(__name__)


class SchemaMixin:
    """数据库 Schema 和迁移相关方法的 Mixin 类。"""

    def init_schema(self) -> None:
        # PRAGMA 已在 conn property 中每连接执行,这里只建表
        self._assert_no_interrupted_rebuild()
        self.conn.executescript(
            """

        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            account TEXT,
            raw_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'unknown',
            last_checked_at TEXT,
            restricted_streak INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS novels (
            novel_id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            series_id INTEGER,
            title TEXT NOT NULL,
            caption TEXT,
            visible INTEGER NOT NULL,
            restrict_value TEXT NOT NULL,
            x_restrict INTEGER NOT NULL,
            text_length INTEGER NOT NULL,
            total_bookmarks INTEGER NOT NULL,
            total_views INTEGER NOT NULL,
            cover_url TEXT,
            tags_json TEXT NOT NULL,
            create_date TEXT,
            raw_json TEXT NOT NULL,
            meta_hash TEXT NOT NULL,
            source_url TEXT,
            archive_dir TEXT,
            first_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS novel_texts (
            novel_id INTEGER PRIMARY KEY REFERENCES novels(novel_id) ON DELETE CASCADE,
            text_raw TEXT NOT NULL,
            has_content INTEGER NOT NULL DEFAULT 0,
            text_markdown TEXT,
            text_hash TEXT NOT NULL,
            fetched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS assets (
            asset_id INTEGER PRIMARY KEY AUTOINCREMENT,
            novel_id INTEGER NOT NULL REFERENCES novels(novel_id) ON DELETE CASCADE,
            asset_type TEXT NOT NULL,
            remote_url TEXT NOT NULL,
            local_path TEXT NOT NULL,
            file_hash TEXT,
            downloaded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(novel_id, asset_type, remote_url)
        );

        CREATE TABLE IF NOT EXISTS sources (
            novel_id INTEGER NOT NULL REFERENCES novels(novel_id) ON DELETE CASCADE,
            source_type TEXT NOT NULL,
            source_key TEXT NOT NULL,
            discovered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (novel_id, source_type, source_key)
        );

        CREATE TABLE IF NOT EXISTS series (
            series_id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            description TEXT,
            user_id INTEGER NOT NULL,
            cover_url TEXT,
            total_novels INTEGER DEFAULT 0,
            source_url TEXT,
            first_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS novel_fts USING fts5(
            novel_id UNINDEXED,
            title,
            caption,
            author_name,
            body
        );

        CREATE TABLE IF NOT EXISTS task_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_type TEXT NOT NULL,
            task_name TEXT NOT NULL,
            job_id TEXT,
            status TEXT NOT NULL DEFAULT 'running',
            started_at TEXT NOT NULL,
            finished_at TEXT,
            duration_seconds REAL,
            stats_json TEXT,
            error_message TEXT,
            logs_json TEXT,
            is_auto_sync INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_task_logs_type ON task_logs(task_type);
        CREATE INDEX IF NOT EXISTS idx_task_logs_started_at ON task_logs(started_at DESC);

        CREATE INDEX IF NOT EXISTS idx_novels_user_id ON novels(user_id);
        CREATE INDEX IF NOT EXISTS idx_novels_series_id ON novels(series_id);
        CREATE INDEX IF NOT EXISTS idx_novels_last_seen_at ON novels(last_seen_at DESC);

        CREATE TABLE IF NOT EXISTS web_auth_sessions (
            token_hash TEXT PRIMARY KEY,
            credential_version TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            persistent INTEGER NOT NULL CHECK (persistent IN (0, 1))
        );
        CREATE INDEX IF NOT EXISTS idx_web_auth_sessions_expiry ON web_auth_sessions(expires_at);
        """
        )
        # 迁移：为旧版 users 表添加 status、last_checked_at、restricted_streak 字段
        self._migrate_users_table()
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_users_status ON users(status)")
        # 修复：重置错误标记为 cleared 的用户状态
        self._fix_cleared_status()
        # 迁移：为 novels 表添加 status 和 last_checked_at 字段
        self._migrate_novels_table()
        # 迁移：为 series 表添加 is_subscribed、status、last_checked_at 字段
        self._migrate_series_table()
        # 注意：不再在 init_schema 常规路径里把 running 日志改成失败，
        # 否则 Web 请求并发打开数据库时会把正在运行的任务误标为 failed。
        # 进程重启后的遗留 running 日志由应用启动时显式调用
        # fail_stale_task_logs()（见 webapp.create_app）处理一次。
        # 迁移：创建待确认删除表
        self._migrate_pending_deletions_table()
        # 迁移：创建救援纠错和独立只读 Token 表
        self._migrate_rescue_tables()
        # 迁移：创建同步水位线表
        self._migrate_sync_watermarks_table()
        # 迁移：创建 AI 创作工作台相关表（main 只保留 provider/agent/job/模型路由）
        self._migrate_ai_tables()
        # 迁移：创建偏好画像与推书相关表
        self._migrate_preference_tables()
        # 写作项目 / 成人润色表迁移已随模块剥离移除；
        # 存量库中的这些表保留不动（迁移只加不减），由 ai-writing 分支继续使用。
        # 迁移：创建阅读进度追踪表
        self._migrate_reading_progress_table()
        # 迁移：为旧版 novel_texts 表添加正文完整度辅助列
        self._migrate_novel_texts_table()
        # 迁移：把 novel_fts 的 rowid 对齐到 novel_id（历史错位索引整表重建）
        self._migrate_novel_fts_rowid()
        self._migrate_core_foreign_keys()
        self._migrate_query_indexes()
        from .work_analysis.schema import migrate_work_analysis
        from .preference_learning import migrate_preference_learning
        from ..sync.rescan import migrate_rescans
        from ..sync.series_inventory import migrate_inventory
        from .preference_statistics import migrate_statistics
        from .library_analysis import migrate_library_analysis

        with self.transaction() as conn:
            migrate_work_analysis(conn)
            migrate_preference_learning(conn)
            migrate_rescans(conn)
            migrate_inventory(conn)
            migrate_statistics(conn)
            migrate_library_analysis(conn)
            conn.execute("""CREATE TABLE IF NOT EXISTS novel_fetch_attempts(
                novel_id INTEGER PRIMARY KEY, failures INTEGER NOT NULL DEFAULT 0, retry_at TEXT)""")
            migrated = conn.execute("SELECT 1 FROM sync_watermarks WHERE sync_type='migration' AND key='fetch_attempts_v1'").fetchone()
            if not migrated:
                conn.execute("""INSERT INTO novel_fetch_attempts(novel_id,failures,retry_at)
                    SELECT novel_id,coalesce(fetch_fail_count,0),fetch_fail_until FROM novels
                    WHERE fetch_fail_count>0 OR fetch_fail_until IS NOT NULL
                    ON CONFLICT(novel_id) DO UPDATE SET failures=max(failures,excluded.failures),
                        retry_at=nullif(max(coalesce(retry_at,''),coalesce(excluded.retry_at,'')),'')""")
                conn.execute("INSERT INTO sync_watermarks(sync_type,key,value_json) VALUES('migration','fetch_attempts_v1','{}')")
            conn.execute("""CREATE TABLE IF NOT EXISTS following_feed_pending(
                owner_id INTEGER NOT NULL, novel_id INTEGER NOT NULL, author_id INTEGER NOT NULL,
                scope TEXT NOT NULL CHECK(scope IN ('public','private')), retry_at TEXT,
                PRIMARY KEY(owner_id, novel_id))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS novel_illustrations(
                novel_id INTEGER NOT NULL REFERENCES novels(novel_id) ON DELETE CASCADE,
                marker TEXT NOT NULL, remote_url TEXT NOT NULL, PRIMARY KEY(novel_id,marker))""")
            conn.execute("""INSERT INTO series(series_id,title,user_id,total_novels,is_subscribed,source_url)
                SELECT n.series_id,COALESCE(MAX(CASE WHEN json_valid(n.raw_json)
                THEN json_extract(n.raw_json,'$.series.title') END),''),MAX(n.user_id),0,0,
                'https://www.pixiv.net/novel/series/' || n.series_id FROM novels n
                LEFT JOIN series se ON se.series_id=n.series_id
                WHERE n.series_id IS NOT NULL AND se.series_id IS NULL GROUP BY n.series_id""")
        self._commit_if_needed()

    def _migrate_query_indexes(self) -> None:
        """丢掉被主键或唯一约束覆盖的索引，给轮转查询补上能走的索引。"""
        for name in (
            "idx_assets_novel_id",
            "idx_sources_novel_id",
            "idx_ai_jobs_job_id",
            "idx_sources_source_type",
            "idx_rescue_overrides_action",
            "idx_reading_progress_status",
            "idx_reading_progress_last_read",
            "idx_task_logs_auto_sync",
        ):
            self.conn.execute(f"DROP INDEX IF EXISTS {name}")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_novels_last_checked ON novels(last_checked_at, novel_id)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_users_last_checked ON users(last_checked_at, user_id)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_series_last_checked ON series(last_checked_at, series_id)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_novels_status ON novels(status)"
        )
        # P10：书库「按收藏排序」、追更页、首页推荐分页、删除小说时清推荐，
        # 以前都是全表扫描或临时 B 树排序（合成 6000 本库 520 / 97 / 236 / 72 ms）。
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_novels_bookmarks ON novels(total_bookmarks DESC, novel_id DESC)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_series_subscribed_seen "
            "ON series(is_subscribed, last_seen_at DESC, series_id DESC)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_recommendation_items_run_score "
            "ON recommendation_items(run_id DESC, score DESC, id DESC)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_recommendation_items_novel_id ON recommendation_items(novel_id)"
        )

    def _has_foreign_key(self, table_name: str, column_name: str, target_table: str) -> bool:
        return any(
            row[3] == column_name and row[2] == target_table
            for row in self.conn.execute(f"PRAGMA foreign_key_list({table_name})").fetchall()
        )

    def _migrate_core_foreign_keys(self) -> None:
        rebuilt = False
        if not self._has_foreign_key("novel_texts", "novel_id", "novels"):
            self._rebuild_novel_texts_with_foreign_key()
            rebuilt = True
        if not self._has_foreign_key("assets", "novel_id", "novels"):
            self._rebuild_assets_with_foreign_key()
            rebuilt = True
        if not self._has_foreign_key("sources", "novel_id", "novels"):
            self._rebuild_sources_with_foreign_key()
            rebuilt = True
        self.conn.execute("PRAGMA foreign_keys=ON")
        if not rebuilt:
            return
        violations = self.conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            # 不再 RuntimeError：历史数据残留 FK 违规不应让全部路由 500。
            # 记录警告并继续，让应用保持可用，运维侧可据日志清理数据。
            logger.warning(
                "SQLite foreign_key_check violations detected (count=%d): %r. "
                "Application will continue to run; please clean up orphan rows.",
                len(violations),
                violations[:10],
            )

    def _rebuild_novel_texts_with_foreign_key(self) -> None:
        self._rebuild_table_with_foreign_key(
            "novel_texts",
            """
            CREATE TABLE novel_texts (
                novel_id INTEGER PRIMARY KEY REFERENCES novels(novel_id) ON DELETE CASCADE,
                text_raw TEXT NOT NULL,
                has_content INTEGER NOT NULL DEFAULT 0,
                text_markdown TEXT,
                text_hash TEXT NOT NULL,
                fetched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            INSERT INTO novel_texts (novel_id, text_raw, has_content, text_markdown, text_hash, fetched_at)
            SELECT old.novel_id, old.text_raw, old.has_content, old.text_markdown, old.text_hash, old.fetched_at
            FROM novel_texts_old old
            JOIN novels n ON n.novel_id = old.novel_id
            """,
        )

    def _rebuild_assets_with_foreign_key(self) -> None:
        self._rebuild_table_with_foreign_key(
            "assets",
            """
            CREATE TABLE assets (
                asset_id INTEGER PRIMARY KEY AUTOINCREMENT,
                novel_id INTEGER NOT NULL REFERENCES novels(novel_id) ON DELETE CASCADE,
                asset_type TEXT NOT NULL,
                remote_url TEXT NOT NULL,
                local_path TEXT NOT NULL,
                file_hash TEXT,
                downloaded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(novel_id, asset_type, remote_url)
            )
            """,
            """
            INSERT OR IGNORE INTO assets (asset_id, novel_id, asset_type, remote_url, local_path, file_hash, downloaded_at)
            SELECT old.asset_id, old.novel_id, old.asset_type, old.remote_url, old.local_path, old.file_hash, old.downloaded_at
            FROM assets_old old
            JOIN novels n ON n.novel_id = old.novel_id
            """,
        )

    def _rebuild_sources_with_foreign_key(self) -> None:
        self._rebuild_table_with_foreign_key(
            "sources",
            """
            CREATE TABLE sources (
                novel_id INTEGER NOT NULL REFERENCES novels(novel_id) ON DELETE CASCADE,
                source_type TEXT NOT NULL,
                source_key TEXT NOT NULL,
                discovered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (novel_id, source_type, source_key)
            )
            """,
            """
            INSERT OR IGNORE INTO sources (novel_id, source_type, source_key, discovered_at)
            SELECT old.novel_id, old.source_type, old.source_key, old.discovered_at
            FROM sources_old old
            JOIN novels n ON n.novel_id = old.novel_id
            """,
        )

    def _assert_no_interrupted_rebuild(self) -> None:
        leftovers = [
            row[0]
            for row in self.conn.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'table'
                  AND name IN ('novel_texts_old', 'assets_old', 'sources_old')
                """
            )
        ]
        if leftovers:
            raise RuntimeError(f"检测到未完成的表重建，请先处理: {', '.join(leftovers)}")

    def _rebuild_table_with_foreign_key(self, table_name: str, create_sql: str, copy_sql: str) -> None:
        old_name = f"{table_name}_old"
        self._commit_if_needed()
        existing = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (old_name,),
        ).fetchone()
        if existing is not None:
            raise RuntimeError(f"检测到未完成的表重建，请先处理: {old_name}")
        # foreign_keys 开关不能放进事务。
        self.conn.execute("PRAGMA foreign_keys=OFF")
        try:
            with self.transaction() as conn:
                restore_library_triggers = table_name == "novel_texts" and conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
                    "AND name IN ('library_analysis_clock','library_analysis_sources')"
                ).fetchone()[0] == 2
                if restore_library_triggers:
                    # SQLite rewrites cross-table trigger references during a
                    # rename. A restored legacy text table can therefore leave
                    # this novels trigger pointing at an already removed table,
                    # preventing ALTER TABLE from validating the schema.
                    conn.execute("DROP TRIGGER IF EXISTS library_analysis_membership")
                self.conn.execute(f"ALTER TABLE {table_name} RENAME TO {old_name}")
                self.conn.execute(create_sql)
                self.conn.execute(copy_sql)
                self.conn.execute(f"DROP TABLE {old_name}")
                if restore_library_triggers:
                    from .library_analysis import create_library_analysis_source_triggers

                    # Reinstall after copying: migrating unchanged texts must
                    # not become a stream of newly authorized analysis targets.
                    create_library_analysis_source_triggers(conn)
        finally:
            self.conn.execute("PRAGMA foreign_keys=ON")

    def _migrate_users_table(self) -> None:
        """为旧版 users 表添加 status、last_checked_at 和 restricted_streak 字段"""
        cursor = self.conn.execute("PRAGMA table_info(users)")
        columns = {row[1] for row in cursor.fetchall()}
        if "status" not in columns:
            self.conn.execute("ALTER TABLE users ADD COLUMN status TEXT NOT NULL DEFAULT 'unknown'")
        if "last_checked_at" not in columns:
            self.conn.execute("ALTER TABLE users ADD COLUMN last_checked_at TEXT")
        if "restricted_streak" not in columns:
            # 连续判不出状态的轮次。生产实测 6 个账号恒定返回「您的访问权限已经被限制了」，
            # 这是账号级权限限制而非限流，三态判定正确地留在 unknown（不会误标删除），
            # 但它们每轮都白占一次 API 请求和一格 consecutive_unknown 熔断额度（上限 15）。
            # 累计到阈值后降频巡检，见 storage/users.py:get_users_for_status_check。
            # DEFAULT 0 让旧库现有行直接补 0，无需回填 UPDATE。
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN restricted_streak INTEGER NOT NULL DEFAULT 0"
            )

    def _fix_cleared_status(self) -> None:
        """重置错误标记为 cleared 的用户状态为 unknown"""
        try:
            pending = self.conn.execute(
                "SELECT 1 FROM users WHERE status = 'cleared' LIMIT 1"
            ).fetchone()
            if pending is None:
                return
            self.conn.execute("UPDATE users SET status = 'unknown' WHERE status = 'cleared'")
            self._commit_if_needed()
        except Exception:
            pass

    def fail_stale_task_logs(self) -> int:
        """应用启动时显式调用：将进程重启后遗留的 running 日志标记为 failed。

        返回受影响的行数。不要在 init_schema 常规路径调用（会误杀并发运行中的任务）。
        """
        try:
            cursor = self.conn.execute(
                "UPDATE task_logs SET status = 'failed', error_message = '进程重启，任务中断', "
                "finished_at = CURRENT_TIMESTAMP WHERE status = 'running'"
            )
            self._commit_if_needed()
            return int(cursor.rowcount or 0)
        except Exception:
            return 0

    def _migrate_novels_table(self) -> None:
        """为 novels 表添加 status、last_checked_at 和 source_url 字段"""
        cursor = self.conn.execute("PRAGMA table_info(novels)")
        columns = {row[1] for row in cursor.fetchall()}
        if "status" not in columns:
            self.conn.execute("ALTER TABLE novels ADD COLUMN status TEXT NOT NULL DEFAULT 'unknown'")
        if "last_checked_at" not in columns:
            self.conn.execute("ALTER TABLE novels ADD COLUMN last_checked_at TEXT")
        if "last_confirmed_at" not in columns:
            self.conn.execute("ALTER TABLE novels ADD COLUMN last_confirmed_at TEXT")
        # source_url 是 novel_id 的确定性投影，整列一次回填即可；之后 upsert_novel
        # 负责维护。它给「Pixiv 原站还在不在」提供一个不依赖 status 推断的判定入口。
        if "source_url" not in columns:
            self.conn.execute("ALTER TABLE novels ADD COLUMN source_url TEXT")
        # 抓取失败退避（2026-11 生产）：error_page 反复失败的作品零持久化，每轮
        # 原样重试烧掉整轮预算（10 天 279 条失败日志、238 个 ID 日内重复）。
        # 连败 3 次进 3 天冷却窗口；成功即清零。content_unavailable（真删/私密）
        # 不走这里——它是终局结论，每轮照常跳过不重试。
        if "fetch_fail_count" not in columns:
            self.conn.execute("ALTER TABLE novels ADD COLUMN fetch_fail_count INTEGER NOT NULL DEFAULT 0")
        if "fetch_fail_until" not in columns:
            self.conn.execute("ALTER TABLE novels ADD COLUMN fetch_fail_until TEXT")
        if "archive_dir" not in columns:
            self.conn.execute("ALTER TABLE novels ADD COLUMN archive_dir TEXT")
        # P12：下面两个回填探针以前各全表扫描一次（novels 的 raw_json 在这两列前面，
        # 要读溢出页；合成 6000 本库每次 init_schema 约 700 ms，CLI 每次调用都付）。
        # 部分索引只收录还没回填的行，平时是空的，探针变成一次空索引查找；
        # upsert_novel 总会写这两列，所以索引不会在日常写入时变大。
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_novels_missing_source_url ON novels(novel_id) "
            "WHERE source_url IS NULL OR source_url = ''"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_novels_missing_archive_dir ON novels(novel_id) "
            "WHERE archive_dir IS NULL OR archive_dir = ''"
        )
        missing_url = self.conn.execute(
            "SELECT 1 FROM novels WHERE source_url IS NULL OR source_url = '' LIMIT 1"
        ).fetchone()
        if missing_url is not None:
            self.conn.execute(
                "UPDATE novels SET source_url = ? || novel_id "
                "WHERE source_url IS NULL OR source_url = ''",
                (PIXIV_NOVEL_URL_PREFIX,),
            )
        self._backfill_novel_archive_dirs()

    def _backfill_novel_archive_dirs(self) -> None:
        """按当前作者名补上还没记下的归档相对路径。已有值不覆盖。"""
        pending = self.conn.execute(
            "SELECT 1 FROM novels WHERE archive_dir IS NULL OR archive_dir = '' LIMIT 1"
        ).fetchone()
        if pending is None:
            return
        from ..storage_files import FileStorage

        rows = self.conn.execute(
            """
            SELECT n.novel_id, n.user_id, n.title, COALESCE(u.name, 'unknown')
            FROM novels n
            LEFT JOIN users u ON u.user_id = n.user_id
            WHERE n.archive_dir IS NULL OR n.archive_dir = ''
            """
        ).fetchall()
        self.conn.executemany(
            "UPDATE novels SET archive_dir = ? WHERE novel_id = ?",
            [
                (FileStorage.relative_novel_dir(row[1], row[3], row[0], row[2] or ""), row[0])
                for row in rows
            ],
        )

    def _migrate_novel_texts_table(self) -> None:
        """为旧版 novel_texts 表添加正文完整度辅助列并回填。"""
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(novel_texts)").fetchall()}
        if "has_content" not in columns:
            self.conn.execute(
                "ALTER TABLE novel_texts ADD COLUMN has_content INTEGER NOT NULL DEFAULT 0"
            )
            self.conn.execute(
                "UPDATE novel_texts SET has_content = CASE WHEN TRIM(text_raw) != '' THEN 1 ELSE 0 END"
            )

    def _migrate_novel_fts_rowid(self) -> None:
        """把 novel_fts 的 rowid 对齐到 novel_id，并重建错位的历史索引。

        建表时 novel_id 声明为 UNINDEXED，而 rowid 是自增值，两者完全不对应
        （生产实测 7627 行里 rowid == novel_id 的有 0 行，如 rowid=12 对应
        novel_id=25310744）。于是 ``WHERE novel_id = ?`` 只能全表扫描 1 GB 的
        FTS 索引——生产实测单次 DELETE 39 秒，而每同步一篇小说都要付一次，
        这是同步吞吐的头号瓶颈（单篇 51 秒里有 40 秒花在这）。搜索路径同样
        受害：SELECT novel_id ... MATCH 要 0.22 秒，走 rowid 只要 0.002 秒。

        改法是让 rowid 等于 novel_id，按 ID 的读写一律走 rowid（FTS5 主键，
        O(1)）。历史数据的 rowid 全部错位，只能整表重建。
        """
        rows = self.conn.execute(
            """
            SELECT rowid, novel_id FROM (
                SELECT rowid, novel_id FROM novel_fts ORDER BY rowid ASC LIMIT 1
            )
            UNION ALL
            SELECT rowid, novel_id FROM (
                SELECT rowid, novel_id FROM novel_fts ORDER BY rowid DESC LIMIT 1
            )
            """
        ).fetchall()
        if not rows:
            # 空索引：建表语句本身不写 rowid，后续写入路径会显式指定，无需重建。
            return
        if all(int(row[0]) == int(row[1]) for row in rows):
            # 头尾都对齐才跳过。只看最小 rowid 会漏掉「前面已对齐、尾部仍错位」的半截重建。
            return

        total = int(self.conn.execute("SELECT COUNT(*) FROM novel_fts").fetchone()[0])
        logger.warning(
            "正在重建 novel_fts 索引以对齐 rowid（%d 行）。这是一次性迁移，"
            "期间服务启动会阻塞约 1-3 分钟，请勿中断。",
            total,
        )
        started = time.time()
        # 前面的迁移可能刚跑过 UPDATE 而把隐式事务留着（例如 _migrate_novel_texts_table
        # 补完 has_content 后的回填）。此时 BEGIN IMMEDIATE 会抛
        # "cannot start a transaction within a transaction"，让老库一启动就崩，
        # 所以先把待提交的写落盘再开自己的事务。
        self._commit_if_needed()
        # 整个重建包在一个事务里：中断则回滚，下次启动重试，不会留下半个索引。
        with self.transaction():
            self.conn.execute("DROP TABLE novel_fts")
            self.conn.execute(
                """
                CREATE VIRTUAL TABLE novel_fts USING fts5(
                    novel_id UNINDEXED,
                    title,
                    caption,
                    author_name,
                    body
                )
                """
            )
            # 从权威表回填，显式指定 rowid = novel_id。
            self.conn.execute(
                """
                INSERT INTO novel_fts (rowid, novel_id, title, caption, author_name, body)
                SELECT n.novel_id, n.novel_id, n.title, COALESCE(n.caption, ''),
                       COALESCE(u.name, ''), COALESCE(nt.text_raw, '')
                FROM novels n
                LEFT JOIN users u ON u.user_id = n.user_id
                LEFT JOIN novel_texts nt ON nt.novel_id = n.novel_id
                """
            )
        rebuilt = int(self.conn.execute("SELECT COUNT(*) FROM novel_fts").fetchone()[0])
        logger.warning(
            "novel_fts 重建完成：%d 行，耗时 %.1f 秒", rebuilt, time.time() - started
        )

    def _migrate_rescue_tables(self) -> None:
        """创建救援人工纠错和单例 API Token 表。"""
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS rescue_overrides (
                item_type TEXT NOT NULL CHECK (item_type IN ('novel', 'series')),
                item_id INTEGER NOT NULL,
                action TEXT NOT NULL CHECK (action IN ('include', 'exclude')),
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (item_type, item_id)
            );

            CREATE TABLE IF NOT EXISTS rescue_api_token (
                singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                token_hash TEXT NOT NULL,
                token_prefix TEXT NOT NULL,
                rotated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS rescue_catalog (
                item_type TEXT NOT NULL CHECK (item_type IN ('novel', 'series')),
                item_id INTEGER NOT NULL,
                content_kind TEXT NOT NULL CHECK (
                    content_kind IN ('series', 'series_chapter', 'standalone')
                ),
                series_id INTEGER,
                title TEXT NOT NULL,
                user_id INTEGER NOT NULL DEFAULT 0,
                author_name TEXT NOT NULL DEFAULT '',
                cover_url TEXT,
                rescue_state TEXT NOT NULL CHECK (rescue_state IN ('success', 'partial')),
                remote_status TEXT NOT NULL,
                eligibility_reason TEXT NOT NULL,
                expected_count INTEGER,
                local_count INTEGER NOT NULL DEFAULT 0,
                complete_count INTEGER NOT NULL DEFAULT 0,
                last_checked_at TEXT,
                updated_at TEXT,
                refreshed_at TEXT NOT NULL,
                PRIMARY KEY (item_type, item_id)
            );

            CREATE TABLE IF NOT EXISTS rescue_catalog_sources (
                item_type TEXT NOT NULL,
                item_id INTEGER NOT NULL,
                source_kind TEXT NOT NULL CHECK (
                    source_kind IN (
                        'bookmark', 'subscribed_series', 'following_user',
                        'user_backup', 'other'
                    )
                ),
                source_type TEXT NOT NULL,
                source_key TEXT NOT NULL DEFAULT '',
                source_user_id INTEGER,
                source_user_name TEXT,
                PRIMARY KEY (item_type, item_id, source_kind, source_key),
                FOREIGN KEY (item_type, item_id)
                    REFERENCES rescue_catalog(item_type, item_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS rescue_catalog_meta (
                singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                refreshed_at TEXT NOT NULL,
                item_count INTEGER NOT NULL,
                duration_ms INTEGER NOT NULL
            );

            -- Last known novel-to-series links let incremental refreshes recover
            -- a parent after the visible chapter row is suppressed or deleted.
            -- Deliberately no FK: a raw novel delete must leave the old link
            -- available until refresh_rescue_item() consumes and removes it.
            CREATE TABLE IF NOT EXISTS rescue_catalog_memberships (
                novel_id INTEGER PRIMARY KEY,
                series_id INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_rescue_catalog_memberships_series
                ON rescue_catalog_memberships(series_id, novel_id);

            CREATE INDEX IF NOT EXISTS idx_rescue_catalog_kind_state
                ON rescue_catalog(content_kind, rescue_state);
            CREATE INDEX IF NOT EXISTS idx_rescue_catalog_item_type
                ON rescue_catalog(item_type, last_checked_at DESC, item_id DESC);
            CREATE INDEX IF NOT EXISTS idx_rescue_catalog_checked
                ON rescue_catalog(last_checked_at DESC, item_id DESC);
            CREATE INDEX IF NOT EXISTS idx_rescue_catalog_updated
                ON rescue_catalog(updated_at DESC, item_id DESC);
            CREATE INDEX IF NOT EXISTS idx_rescue_catalog_sources_kind
                ON rescue_catalog_sources(source_kind, item_type, item_id);
            """
        )
        missing_membership = self.conn.execute(
            """
            SELECT 1
            FROM novels n
            JOIN series se ON se.series_id = n.series_id
            LEFT JOIN rescue_catalog_memberships m ON m.novel_id = n.novel_id
            WHERE m.novel_id IS NULL
            LIMIT 1
            """
        ).fetchone()
        if missing_membership is not None:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO rescue_catalog_memberships (novel_id, series_id)
                SELECT n.novel_id, n.series_id
                FROM novels n
                JOIN series se ON se.series_id = n.series_id
                """
            )
        self._commit_if_needed()

    def _migrate_series_table(self) -> None:
        """为 series 表添加 is_subscribed、status、last_checked_at、source_url 字段"""
        cursor = self.conn.execute("PRAGMA table_info(series)")
        columns = {row[1] for row in cursor.fetchall()}
        if "is_subscribed" not in columns:
            self.conn.execute("ALTER TABLE series ADD COLUMN is_subscribed INTEGER NOT NULL DEFAULT 0")
        if "status" not in columns:
            self.conn.execute("ALTER TABLE series ADD COLUMN status TEXT NOT NULL DEFAULT 'unknown'")
        if "last_checked_at" not in columns:
            self.conn.execute("ALTER TABLE series ADD COLUMN last_checked_at TEXT")
        if "last_confirmed_at" not in columns:
            self.conn.execute("ALTER TABLE series ADD COLUMN last_confirmed_at TEXT")
        if "source_url" not in columns:
            self.conn.execute("ALTER TABLE series ADD COLUMN source_url TEXT")
        missing_url = self.conn.execute(
            "SELECT 1 FROM series WHERE source_url IS NULL OR source_url = '' LIMIT 1"
        ).fetchone()
        if missing_url is not None:
            self.conn.execute(
                "UPDATE series SET source_url = ? || series_id "
                "WHERE source_url IS NULL OR source_url = ''",
                (PIXIV_SERIES_URL_PREFIX,),
            )

    def _migrate_preference_tables(self) -> None:
        """创建偏好画像与推荐相关表。"""
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS preference_profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT,
                source_scope_json TEXT NOT NULL,
                stats_json TEXT NOT NULL,
                profile_json TEXT NOT NULL,
                is_default INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS recommendation_series_cache (
                owner_id INTEGER NOT NULL,
                series_id INTEGER NOT NULL,
                total_length INTEGER NOT NULL,
                chapter_count INTEGER NOT NULL,
                checked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (owner_id, series_id)
            );

            CREATE TABLE IF NOT EXISTS recommendation_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                search_plan_json TEXT NOT NULL,
                stats_json TEXT,
                error_message TEXT,
                started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                finished_at TEXT
            );

            CREATE TABLE IF NOT EXISTS recommendation_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                profile_id INTEGER NOT NULL,
                item_type TEXT NOT NULL,
                novel_id INTEGER,
                series_id INTEGER,
                title TEXT NOT NULL,
                author_id INTEGER,
                author_name TEXT,
                caption TEXT,
                tags_json TEXT NOT NULL,
                text_length INTEGER NOT NULL DEFAULT 0,
                series_total_text_length INTEGER NOT NULL DEFAULT 0,
                series_total_novels INTEGER NOT NULL DEFAULT 0,
                total_bookmarks INTEGER NOT NULL DEFAULT 0,
                total_views INTEGER NOT NULL DEFAULT 0,
                score REAL NOT NULL DEFAULT 0,
                reason TEXT,
                matched_json TEXT NOT NULL,
                source_query TEXT,
                x_restrict INTEGER NOT NULL DEFAULT 0,
                risk_notes_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'new',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_recommendation_items_identity
              ON recommendation_items(item_type, COALESCE(novel_id, 0), COALESCE(series_id, 0));
            CREATE INDEX IF NOT EXISTS idx_recommendation_items_status ON recommendation_items(status);
            CREATE INDEX IF NOT EXISTS idx_recommendation_items_score ON recommendation_items(score DESC);

            CREATE TABLE IF NOT EXISTS recommendation_feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_type TEXT NOT NULL,
                novel_id INTEGER,
                series_id INTEGER,
                author_id INTEGER,
                feedback_type TEXT NOT NULL,
                note TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS recommendation_mutes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mute_type TEXT NOT NULL,
                mute_value TEXT NOT NULL,
                reason TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(mute_type, mute_value)
            );

            -- 清理出 recommendation_items 的旧条目只留 ID：「不重复推荐」的去重靠它继续生效
            CREATE TABLE IF NOT EXISTS recommendation_seen (
                item_type TEXT NOT NULL,
                item_id INTEGER NOT NULL,
                PRIMARY KEY (item_type, item_id)
            ) WITHOUT ROWID;

            CREATE INDEX IF NOT EXISTS idx_recommendation_feedback_author_id ON recommendation_feedback(author_id);
            CREATE INDEX IF NOT EXISTS idx_recommendation_feedback_series_id ON recommendation_feedback(series_id);
            CREATE INDEX IF NOT EXISTS idx_recommendation_feedback_novel_id ON recommendation_feedback(novel_id);

            -- 增量偏好分析累加器: 单行标量状态(id 固定为 1)
            CREATE TABLE IF NOT EXISTS preference_accumulator (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                novel_count INTEGER NOT NULL DEFAULT 0,
                series_novel_count INTEGER NOT NULL DEFAULT 0,
                total_chars INTEGER NOT NULL DEFAULT 0,
                length_buckets_json TEXT NOT NULL DEFAULT '{}',
                source_dist_json TEXT NOT NULL DEFAULT '{}',
                x_restrict_dist_json TEXT NOT NULL DEFAULT '{}',
                min_text_length INTEGER NOT NULL DEFAULT 1000,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            -- 词项累计计数: 标签/共现对/关键词/标题词/简介词/作者
            CREATE TABLE IF NOT EXISTS preference_term_counts (
                term_type TEXT NOT NULL,
                term TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (term_type, term)
            );

            CREATE INDEX IF NOT EXISTS idx_preference_term_counts_type_count
              ON preference_term_counts(term_type, count DESC);

            -- 已分析小说去重表
            CREATE TABLE IF NOT EXISTS preference_analyzed_novels (
                novel_id INTEGER PRIMARY KEY,
                analyzed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        item_columns = {
            row[1]
            for row in self.conn.execute(
                "PRAGMA table_info(recommendation_items)"
            ).fetchall()
        }
        if "x_restrict" not in item_columns:
            self.conn.execute(
                "ALTER TABLE recommendation_items "
                "ADD COLUMN x_restrict INTEGER NOT NULL DEFAULT 0"
            )
        if "risk_notes_json" not in item_columns:
            self.conn.execute(
                "ALTER TABLE recommendation_items "
                "ADD COLUMN risk_notes_json TEXT NOT NULL DEFAULT '[]'"
            )

    def _migrate_ai_tables(self) -> None:
        """创建 AI 创作工作台相关表。"""
        from .ai.model_schema import migrate_model_routing_schema

        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS ai_providers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                provider_type TEXT NOT NULL,
                base_url TEXT,
                api_key_encrypted TEXT,
                default_model TEXT,
                available_models_json TEXT,
                timeout_seconds INTEGER NOT NULL DEFAULT 120,
                max_retries INTEGER NOT NULL DEFAULT 2,
                proxy TEXT,
                context_window INTEGER NOT NULL DEFAULT 128000,
                stream_enabled INTEGER NOT NULL DEFAULT 1,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS ai_agents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                task_type TEXT NOT NULL,
                provider_id INTEGER NOT NULL REFERENCES ai_providers(id) ON DELETE RESTRICT,
                model TEXT,
                system_prompt TEXT NOT NULL,
                temperature REAL NOT NULL DEFAULT 0.8,
                top_p REAL NOT NULL DEFAULT 0.9,
                max_tokens INTEGER NOT NULL DEFAULT 4000,
                context_window INTEGER NOT NULL DEFAULT 16000,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS ai_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL UNIQUE,
                task_type TEXT NOT NULL,
                agent_id INTEGER,
                status TEXT NOT NULL DEFAULT 'running',
                input_json TEXT NOT NULL,
                output_text TEXT,
                output_json TEXT,
                error_message TEXT,
                started_at TEXT,
                finished_at TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_ai_agents_task_type ON ai_agents(task_type);
            CREATE INDEX IF NOT EXISTS idx_ai_agents_provider_id ON ai_agents(provider_id);
            CREATE INDEX IF NOT EXISTS idx_ai_jobs_created_at ON ai_jobs(created_at DESC);
            """
        )
        provider_columns = {
            row[1] for row in self.conn.execute("PRAGMA table_info(ai_providers)").fetchall()
        }
        if "context_window" not in provider_columns:
            self.conn.execute(
                "ALTER TABLE ai_providers ADD COLUMN context_window INTEGER NOT NULL DEFAULT 128000"
            )
        if "stream_enabled" not in provider_columns:
            self.conn.execute(
                "ALTER TABLE ai_providers ADD COLUMN stream_enabled INTEGER NOT NULL DEFAULT 1"
            )

        self.conn.execute("PRAGMA foreign_keys=OFF")
        try:
            with self.transaction():
                migrate_model_routing_schema(self.conn)
        finally:
            self.conn.execute("PRAGMA foreign_keys=ON")

        # ai_jobs 的 owner_scope / idempotency_key_hash 两列原先由成人迁移添加，
        # 剥离后挪到这里（带守卫的 ADD COLUMN），通用查询与 ai-writing 分支都依赖它们。
        # 必须放在 migrate_model_routing_schema 之后：路由迁移在新库上会整表重建
        # ai_jobs（_create_ai_jobs_table 不含这两列），先加列会被重建抹掉——
        # 旧顺序正是靠「跑两次 init_schema 才补上」掩盖的。
        ai_job_columns = {
            row[1] for row in self.conn.execute("PRAGMA table_info(ai_jobs)").fetchall()
        }
        if "owner_scope" not in ai_job_columns:
            self.conn.execute("ALTER TABLE ai_jobs ADD COLUMN owner_scope TEXT")
        if "idempotency_key_hash" not in ai_job_columns:
            self.conn.execute("ALTER TABLE ai_jobs ADD COLUMN idempotency_key_hash TEXT")

    def _migrate_pending_deletions_table(self) -> None:
        """创建待确认删除表"""
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS pending_deletions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_type TEXT NOT NULL,
                item_id INTEGER NOT NULL,
                reason TEXT NOT NULL,
                title TEXT,
                author_name TEXT,
                cover_url TEXT,
                source_type TEXT,
                source_key TEXT,
                detected_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                status TEXT NOT NULL DEFAULT 'pending',
                confirmed_at TEXT,
                restored_at TEXT,
                keep_local INTEGER NOT NULL DEFAULT 0,
                UNIQUE(item_type, item_id)
            );
            CREATE INDEX IF NOT EXISTS idx_pending_deletions_status ON pending_deletions(status);
            CREATE INDEX IF NOT EXISTS idx_pending_deletions_detected_at ON pending_deletions(detected_at DESC);
            CREATE INDEX IF NOT EXISTS idx_pending_deletions_item_type_status ON pending_deletions(item_type, status);
            """
        )

        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(pending_deletions)")}
        if "keep_local" not in columns:
            self.conn.execute("ALTER TABLE pending_deletions ADD COLUMN keep_local INTEGER NOT NULL DEFAULT 0")
        if "source_key" not in columns:
            self.conn.execute("ALTER TABLE pending_deletions ADD COLUMN source_key TEXT")

    def _migrate_sync_watermarks_table(self) -> None:
        """创建同步水位线表"""
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sync_watermarks (
                sync_type TEXT NOT NULL,
                key TEXT NOT NULL DEFAULT '_',
                value_json TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (sync_type, key)
            );
            """
        )

    def _migrate_reading_progress_table(self) -> None:
        """创建阅读进度追踪表。"""
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS reading_progress (
                novel_id INTEGER PRIMARY KEY,
                progress INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'unread',
                last_read_at TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            """
        )
        columns = {row[1] for row in self.conn.execute('PRAGMA table_info(reading_progress)')}
        if 'version' not in columns:
            self.conn.execute('ALTER TABLE reading_progress ADD COLUMN version INTEGER NOT NULL DEFAULT 1 CHECK(version>0)')
        if 'is_reset' not in columns:
            self.conn.execute('ALTER TABLE reading_progress ADD COLUMN is_reset INTEGER NOT NULL DEFAULT 0 CHECK(is_reset IN (0,1))')
        self.conn.execute('''CREATE TABLE IF NOT EXISTS reading_progress_mutations (
            novel_id INTEGER NOT NULL REFERENCES reading_progress(novel_id) ON DELETE CASCADE,
            mutation_id TEXT NOT NULL, request_hash TEXT NOT NULL CHECK(length(request_hash)=64),
            applied_version INTEGER NOT NULL CHECK(applied_version>0),
            PRIMARY KEY(novel_id,mutation_id), UNIQUE(novel_id,applied_version))''')

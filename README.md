<p align="center">
  <img src="assets/main-logo.svg" width="112" height="112" alt="Pixiv Novel Sync：书页与同步环图标">
</p>

# Pixiv Novel Sync

**把喜欢的小说，留在自己的书库里。**

单用户自托管的 Pixiv 小说私人书库。把公开收藏、私密收藏、关注新作和追更系列增量归档到自己的设备，随时检索、阅读和导出。同步和阅读不需要 AI。

[Python 快速开始](#快速开始) · [NAS / Docker 安装](docs/DOCKER.md) · [备份与归档核对](#备份与归档核对) · [文档](docs/INDEX.md)

## 分支选择

- **main：私人书库。** 包含本地同步、归档、阅读、推荐、偏好 / XP 分析，支持 NAS / Docker 部署；main 不包含写作模块。
- **ai-writing：书库与写作。** [ai-writing 分支](https://github.com/dong-jpg/pixiv-novel-sync/tree/ai-writing)在书库基础上额外提供创作项目、章节、创作向导、风格蒸馏与润色。共享改动先进入 main，再合并到 ai-writing；实际继承版本与发布状态见 [项目现状](docs/STATUS.md)，分支名称不代表已同步到最新提交。

## 书库体验

- **增量同步**：手动和定时同步都优先抓新作。关注作者的历史作品由独立备份任务分批补齐。
- **本地检索**：保存正文、作者、标签、系列、封面和插图，支持全文检索。取消收藏或追更时先预览影响，再决定是否移除。
- **移动阅读**：跨设备同步阅读进度，也可导出 EPUB 到自己的阅读器。
- **规则推荐**：依据本地统计生成偏好，搜索 Pixiv 并筛选候选。可选 AI 分析只在明确配置和授权后使用。
- **本地救援**：从 `/dashboard/novels?category=rescue` 查找失效作品，可选用[油猴脚本](docs/RESCUE_USER_GUIDE.md)在原站阅读已有备份。

已归档文件可以本地保存或导出阅读。网页的 Vue 和样式均随安装包提供，打开书库无需连接前端 CDN；网页数据仍需连接自己的服务器。

### 原站救援阅读

救援仅读取已经存在的私人本地备份，不能恢复从未归档的作品，也不能绕过访问限制。

**先核对书库地址，再填写独立救援 Token。** [直装脚本](https://raw.githubusercontent.com/dong-jpg/pixiv-novel-sync/main/userscripts/pixiv-rescue.user.js)预设作者自用服务器。使用其他服务器时，请按[救援指南](docs/RESCUE_USER_GUIDE.md)调整[脚本源码](userscripts/pixiv-rescue.user.js)里的 `DEFAULT_API_ORIGIN` 和 `@connect`，避免自动更新覆盖自定义地址。脚本菜单只能设置或清除 Token。

确认地址后，在脚本菜单填写已有的救援 Token。首次使用可到 `/dashboard/settings/system` 生成并妥善保存。明文只显示一次，轮换会使所有设备的旧 Token 失效。Token 只保存在脚本的特权存储中，通过 `Authorization` 请求头发送，不写入 Pixiv 页面 DOM、Cookie 或查询参数。

正常可读的小说或系列页保留原内容，失效或状态不明时可查询备份，显式救援链接可直接打开备份阅读层。列表页只重建失效卡片，手机新作页的「拯救系列」标签单独展示救援系列。需要支持用户脚本扩展的浏览器，安卓原生 Chrome 默认不支持。

## 快速开始

需要 Git 和 Python ≥ 3.10。项目使用 Flask + SQLite，无需前端构建。

### 1. 选择 main 并创建环境

~~~bash
git clone --branch main --single-branch https://github.com/dong-jpg/pixiv-novel-sync.git
cd pixiv-novel-sync
python -m venv .venv
~~~

### 2. 激活环境并安装

Linux / macOS：

~~~bash
source .venv/bin/activate
~~~

Windows PowerShell：

~~~powershell
.venv\Scripts\Activate.ps1
~~~

激活后安装：

~~~bash
pip install -e .
~~~

默认安装支持手动录入凭据。需要浏览器自动登录或自动刷新网页 Cookie 时，在同一环境运行 `python -m pip install -e ".[browser]"`，再运行 `python -m playwright install chromium`。

### 3. 复制本地配置

首次安装时复制示例；已有配置请勿覆盖。

Linux / macOS：

~~~bash
cp .env.example .env
cp config/config.yaml.example config/config.yaml
~~~

Windows PowerShell：

~~~powershell
Copy-Item .env.example .env
Copy-Item config/config.yaml.example config/config.yaml
~~~

同步前在 `.env` 填写 `PIXIV_REFRESH_TOKEN`，也可启动后通过 [本地 Token 登录](http://127.0.0.1:5010/token-login) 获取。追更系列另需配置登录 Pixiv 网页后的 `PIXIV_WEB_COOKIE`。

### 4. 启动书库与首次同步

~~~bash
pixiv-novel-sync web-token-ui
~~~

访问 [本地书库](http://127.0.0.1:5010/dashboard)。默认仅监听 `127.0.0.1:5010`，不直接对公网开放。

使用 wheel 安装时，从同一版本的源码获取配置模板和可选油猴脚本。在存放配置的工作目录执行 `pixiv-novel-sync --config config/config.yaml --env-file .env web-token-ui`。维护和同步命令也把这两个参数放在子命令前，避免虚拟环境位于其他目录时读错配置。

推荐在 Dashboard 中启动同步。若改用 CLI，先停止同一书库的 Web 服务和独立定时器，再在已激活虚拟环境的项目目录执行。不同进程不共用任务槽。

~~~bash
pixiv-novel-sync sync bookmark following_novels subscribed_series
~~~

### 备份与归档核对

在与 Web 服务相同的工作目录和配置环境下运行。以下命令不访问 Pixiv，也不会初始化不存在的书库。快照所在目录须事先建立，目标文件必须不存在。

~~~bash
pixiv-novel-sync backup-db /path/to/backups/library.db
pixiv-novel-sync verify-backup /path/to/backups/library.db --work-dir /path/to/scratch
pixiv-novel-sync db-space
pixiv-novel-sync archive-audit
pixiv-novel-sync archive-audit --verify-assets
pixiv-novel-sync archive-audit --verify-text --verify-assets
~~~

`backup-db` 使用 SQLite 在线备份并在副本上执行 `quick_check`。不要使用 `-wal`、`-shm`、`-journal` 结尾的附属文件名。

`verify-backup` 只读指定的独立快照。它会在临时目录中复制一份，核对 SHA-256、关键表、`integrity_check` 和外键并输出汇总，退出后清理试恢复副本。`--work-dir` 指定已存在且有足够空间的目录，省略时使用系统临时目录。异地传输后可用 `--sha256 <原快照的64位摘要>` 比对来源。旁边还有 SQLite 附属文件的快照不参与试恢复。不要自行删除原库的 WAL。

`db-space` 只读统计库大小、空闲页、原文为空的行数以及同时存在原文和 Markdown 的字节量。`markdown_only` 是需保留兜底的记录。`markdown_with_raw_bytes` 不等于可直接释放的磁盘空间，命令不会清库或压缩。

`archive-audit` 默认只读，仅输出汇总数量。`missing_registered_dirs` 表示登记路径未命中，不等于正文丢失。`ownership_conflicts` 表示目录被其他作品登记或引用。它与 `multiple_dirs`、`different_text_versions`、`split_assets` 和 `misplaced_assets` 均需要人工核对。

分析**已脱敏的任务日志副本**时，也可只读地汇总最近 14 天的 11 类自动任务。汇总不读取日志正文、执行参数或私密数据库之外的文件。不要在生产服务器安装开发依赖，或在此检查中打开唯一的生产库。

~~~bash
python scripts/summarize_task_logs.py /path/to/redacted-library.db --days 14
~~~

默认只查附件存在且非空。`--verify-assets` 还会分块读取有有效摘要的归档附件，输出 `asset_hash_checked`（已核对记录）、`asset_hash_mismatches`（不匹配记录）和 `asset_hash_unavailable`（没有可用摘要）。同一路径只读一次。`asset_paths_checked` 统计独立路径，`asset_paths_unmatched` 表示没有任何记录与文件内容匹配，`asset_paths_mixed` 表示同一路径同时有匹配和不匹配的记录。旧版可能将不同网址的同名图片写入同一路径，新下载的文件按网址摘要分别保存。大库建议在低负载时运行。与路径修正同时使用时，摘要不匹配或无法校验的作品不修正。命令执行成功仍需核对异常计数，运行失败返回 1，选项错误返回 2。

`--verify-text` 逐篇核对数据库原文 SHA-256，并在已登记或可唯一定位的目录比对 TXT 与 Markdown，忽略换行格式差异。`empty_database_text` 统计标记有正文但原文为空的记录，`text_hash_mismatches` 表示库内摘要不符，`unresolved_text_dirs` 表示无法确定比对目录。`txt_mismatches` 和 `markdown_mismatches` 包括应有文件缺失、编码损坏或内容不同，`*_unverifiable` 表示缺少库内比对文本。关闭某种输出时仍核对已存在的文件。该选项不会重写正文。

若需修正作者改名等造成的失配，先停止所有写入并确认公开、私密库挂载正确，再运行 `pixiv-novel-sync archive-audit --repair-paths --backup /path/to/backups/before-repair.db`。仅在快照校验成功、目录唯一、范围和作者及作品 ID 一致、正文与已启用的 Markdown 匹配、附件归属明确时更新 `archive_dir`。不搬移或删除文件，不合并多个版本。执行后再跑一次只读核对。

数据库快照不含外部归档或配置。另行加密备份配置、密钥和公开/私密归档到其他设备。恢复时先停服务，在空目录还原配套文件和数据库，避免混入旧 WAL/SHM，再检查副本、抽读正文和图片，确认无误才启用调度。

## 部署与安全

**NAS 推荐使用 [Docker Compose](docs/DOCKER.md)**：准备 `config/config.yaml`、`config/.env` 和数据目录，设置访问密码及目录权限后运行 `docker compose up -d --build`。只运行一个应用容器，SQLite 数据库放在 NAS 本地存储卷；默认镜像使用手动 Token/Cookie，可选构建包含自动登录浏览器的镜像。原云端执行方案已移除，旧服务停用及数据迁移见指南。

Linux Web 部署入口是 [deploy.sh](deploy.sh)，使用 APT、Nginx 与 systemd，并配置虚拟环境。执行前先审阅脚本并备份；新安装默认 main（可设 `PIXIV_BRANCH=ai-writing`）。更新保留当前分支，只从 `origin/main` 或 `origin/ai-writing` 快进，有未提交代码或分叉时中止。

新装和升级共用 [Nginx 站点安装器](scripts/install_nginx.sh)。自建站点请在运行脚本的 shell 中导出 `PIXIV_SERVER_NAME`、`PIXIV_SSL_CERTIFICATE` 和 `PIXIV_SSL_CERTIFICATE_KEY`，分别指向自己的域名、证书和私钥文件。安装器保留默认站点，检查证书文件并备份已有站点配置。配置检查或重载失败时尝试恢复原站点。该回滚仅覆盖 Nginx 站点配置，不回退代码、虚拟环境或数据库。

本版 [update.sh](update.sh) 在拉取代码前备份配置、创建并校验 SQLite 快照，失败即停止。首次从旧版升级须先独立备份。旧脚本没有这一步，单独复制新版脚本到不支持 `backup-db` 的旧环境也会在更新前停止。升级前核对运行环境指向正确书库，留足快照空间，定期将 `.backup` 中的历史快照转移到其他设备。脚本保留旧提交记录并核对本机健康接口，不删除旧备份，也不备份外部归档。

[scripts/install_server.sh](scripts/install_server.sh) 仅用于独立 timer 同步，安装 `pixiv-novel-bookmarks.service/timer`，不覆盖 Web 服务。旧版同名 timer 需先确认任务结束并停止、禁用，再迁移；同一书库只保留一个自动同步入口。

- **公网访问**：公网或反向代理部署必须为 `DASHBOARD_TOKEN` 设置强随机访问密码，并使用 HTTPS；留空时仅允许本机访问。HTTPS 下显式配置 `PIXIV_COOKIE_SECURE=1`，不要在公网关闭 Secure cookie。
- **访客首页**：配置访问密码后，`/` 与 `/dashboard` 的访客入口直接显示，无需 JavaScript、Vue 或登录跳转。打开设置、私人书库或控制台内容时才要求登录；私人正文、偏好、任务接口继续受保护。救援 API 使用独立 Bearer Token，不需要先登录网站。
- **会话密钥**：固定 `PIXIV_FLASK_SECRET` 并保持稳定，用于会话签名；变更后需要重新登录。
- **设备登录**：仅在私人设备选择“保持登录 30 天”（默认不勾选）。会话固定到期，不因访问无限续期；密码不保存到浏览器缓存。
- **敏感数据与备份**：不要公开 `.env`、令牌、数据库、私密备份与日志，也不要提交到仓库。备份应覆盖 `.env`、`config/config.yaml`、SQLite 数据库和归档文件；使用 AI 或救援时，同时妥善保管相应密钥与 Token。
- **任务与留存**：任务日志默认保留 14 天，通过 `sync.task_log_retention_days` 调整（系统维护页可改）。自动同步与限速在 `config/config.yaml` 中配置，详见 [任务系统](docs/JOB_SYSTEM.md)。

## 可选进阶

无需配置 AI Provider，也能同步、阅读和使用规则推荐。可选 AI 提供关键词清洗、已归档单篇/系列作品报告，以及基于明确阅读评价和有效作品报告的个人画像 AI 总结；推荐用可核对的反馈与画像特征生成搜索词和评分。实现、验收与实际部署状态见 [项目现状](docs/STATUS.md)。

关键词清洗（`clean_keywords`）失败时保留既有清洗结果或原始统计词，普通本地统计继续可用。推荐解释由确定性规则给出，能追溯命中的评价和画像特征。

- 在 `/dashboard/preferences?view=work-analysis` 选择一篇已归档小说或一个已归档系列，先核对当前正文范围、章序、可能使用的 Provider/模型及累计预算，再显式开始。整部优先，仅输入容量超限时分章/块；报告附源版本与短证据，输入覆盖、原作完整性和模型解释可靠性分开显示，不代表已核实完整原作或用户偏好。此入口只处理本次选择，不调用 Pixiv 补章。
- 在 `/dashboard/preferences?view=learning` 管理全库批次、后续新增/更新作品的自动分析，以及个人偏好画像。持续策略默认关闭，先确认范围、模型、每作品上限和跨批次累计总预算；同版本报告与已尝试目标不会反复付费，重启不重置额度或重播调用。批次发现结束后，仍可逐部查看报告状态。
- 阅读页与系列页可明确记录喜欢、不喜欢、中立或撤回。归档、收藏、感兴趣和仅已读都不会自动记为喜欢；个人画像只使用评价与有效报告，并需显式启用到推荐。反馈更新会影响下一轮搜索和排序，撤回或删除来源会使相关画像失效。操作步骤见 [偏好学习指南](docs/PREFERENCE_LEARNING_GUIDE.md)。
- 作品分析的暂停、取消与恢复使用业务检查点和累计预算，不开放旧 main AI job continue。正文不保存为完整输入重放副本，有界短证据可能与极短章节重合；正文/报告不进入普通调用历史、日志或浏览器持久缓存。分析可删除，但不承诺备份/WAL 的物理清除。
- AI 配置与单次文本调用基础设施独立运行，不依赖 Magpie 或额外 Agent 框架。
- 在 `/dashboard/settings/models?view=providers|models|groups` 管理 Provider、模型目录和路由组（原模型池）；旧 URL 不变。在 `/dashboard/settings/agents` 的“AI 任务”页选固定模型或路由组，查看配置候选链，并显式输入测试文本做零网络容量预检。
- 任务设置页的预检展示已保存的 system prompt 和完整 user 文本，按候选分别估算，不读取小说或创建 AI job；1M 候选可与被排除的 128k 候选并列，估算通过不代表服务商已接受真实 1M 请求。日志只展示服务端安全计划、业务校验与已报告用量；未知不按零处理，旧 AI job Continue 不可用。
- 模型目录可通过 `/api/dashboard/ai/providers/<provider_id>/models/sync` 同步，也可保留手工模型。模型池按成员顺序和后备池展开；单个 job 最多尝试 16 个候选、发起 32 次网络请求、运行 30 分钟。
- 保存 Provider API key 前须设置并保持 `PIXIV_NOVEL_SYNC_AI_SECRET_KEY` 稳定，用于加密保存凭据。跨 Provider fallback 可能将同一 Prompt 发给多个 Provider；启用前确认完整 Provider 范围，只提交你愿意交给这些服务的数据。

配置细节与调用预算见 [模型路由指南](docs/MODEL_ROUTING_GUIDE.md)。

## 文档与开发

- [文档索引](docs/INDEX.md)：使用指南、设计约束与当前状态。
- [修复与优化实施计划](docs/IMPLEMENTATION_PLAN.md)：分阶段任务、依赖和验收标准。
- [前端 API 契约](docs/frontend-api-contract.md) 与 [页面清单](docs/frontend-pages.md)：接口、路由和前端入口。
- [开发约定](CLAUDE.md)：目录结构、命令与代码约定。
- [贡献说明](CONTRIBUTING.md)：如何复现问题、运行检查及提交可公开的反馈。

代码位于 [src/pixiv_novel_sync/](src/pixiv_novel_sync/)。安装测试依赖并运行：

~~~bash
pip install -e ".[test]"
python -m pytest -q
~~~

前端脚本回归还需要 Node.js，浏览器回归和可选的浏览器登录需要 Playwright 的 Chromium（`python -m playwright install chromium`）。改动模板样式后用 `python scripts/build_tailwind_css.py --check` 检查提交的 CSS。

## 许可证与反馈

本项目采用 [MIT License](LICENSE)。

问题、功能建议与使用交流请提交 [GitHub Issues](https://github.com/dong-jpg/pixiv-novel-sync/issues)。

# 参与贡献

共享书库功能向 `main` 提交，写作专属功能向 `ai-writing` 提交。开始前先阅读 [仓库约定](AGENTS.md) 和 [文档索引](docs/INDEX.md)。

## 准备环境

使用 Python 3.10 或更高版本创建并激活虚拟环境。在仓库根目录执行：

```bash
python -m pip install -e ".[test]"
python -m pytest -q
```

前端测试需要 Node.js，浏览器测试还需要 `python -m playwright install chromium`。测试只使用临时书库和合成样本，不要连接生产服务器或付费模型。在空目录准备合成归档，避免使用私人备份作为复现材料。

## 提交前

- 修复问题时加入能复现旧行为的回归用例。先运行对应模块，再执行完整测试。
- 修改模板类名时运行 `python scripts/build_tailwind_css.py`，提交生成的 CSS，并用 `--check` 确认一致。
- 更新受影响的指南、API 契约或任务文档。执行 `python -m compileall -q src` 和 `git diff --check`。
- 提交信息使用 `type: 简短描述`。拉取请求写明行为变化、测试环境、结果和还未验证的范围。界面变更请附合成数据截图。

## 发布前验包

在构建包的同一份源码上执行以下命令。构建使用独立临时目录，验包会核对源码文件清单和内容，再用隔离的临时书库检查路由与静态资源。

```bash
python -m pip wheel --no-deps . -w dist
python scripts/verify_wheel.py "dist/pixiv_novel_sync-*.whl"
```

如果目录中有多个版本，请指定本次构建的完整 `.whl` 文件名。写作分支验包时加 `--writing`。验包通过后再选择要发布的文件，不要上传整个工作目录。

## 报告问题

提供版本、部署方式、最小复现步骤和已脱敏的报错摘要。不要上传 Token、Cookie、密钥、私有地址、配置原件、数据库、小说正文、作者清单或未脱敏的日志与截图。

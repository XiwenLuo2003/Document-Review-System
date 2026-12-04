# 本地运行与当前实现范围

## 启动

在本目录的 PowerShell 中执行：

```powershell
python -m venv .venv
$env:PIP_NO_CACHE_DIR = '1'
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\run.ps1
```

打开 `http://127.0.0.1:8000/`，接口文档位于 `http://127.0.0.1:8000/docs`。本地开发令牌：管理员 `dev-admin`，审核员 `dev-reviewer`，另一审核员 `dev-reviewer-b`，只读用户 `dev-viewer`。页面右上角输入令牌。开发令牌仅在 `APP_ENV=development` 时有效；其他环境必须设置 `ADMIN_TOKEN`、`REVIEWER_TOKEN` 等环境变量。

测试命令：

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
```

运行时数据存放在本目录的 `data/`，包括 SQLite 数据库和上传/预览文件；该目录已加入 `.gitignore`。可运行的代码、依赖和测试均位于当前项目目录。

## 已实现

- 上传 PDF、DOCX、PNG、JPG；原生文字解析，扫描 PDF 与图片使用 RapidOCR；页级文本、预览与 OCR 置信度。
- 参考资料版本、适用范围、有效期、启停用；待审任务按受理时刻固定参考版本快照。
- 异步任务、状态流转、失败记录和重试；基于资料的数值冲突、缺章节、文内不一致、模糊表述检查；标准优先于常识和案例，低置信度证据转为待核实。
- 任务、意见、历史运行、人工处理与审计记录的 API；角色权限、任务分享、受控文件预览、结构化请求/状态/作业日志。
- Web 页面上传、任务进度、原文/意见查看、历史浏览和人工处理。
- 集成测试覆盖主链路、真实图片与扫描 PDF OCR、权限、错误请求、重试、并发重试、版本有效期、证据优先级与低置信度。

## 尚未达到 STAGE.md 的部分里程碑

当前是**单机本地实现**：SQLite、项目目录文件存储和进程内 Worker 代替 `STAGE.md` 的 PostgreSQL、Redis/Celery、S3/MinIO。进程重启后会恢复排队任务，处理中任务会标记为失败以便重试；尚未验证多进程、多节点部署。未接入语义模型与向量检索，审核规则目前只覆盖已实现的几类模式，不代表能发现所有不合理内容。

P2 的大批量压测、真实行业样本的误报/漏报评估、旋转页和复杂表格 OCR 质量验证、告警与指标、结果导出尚未完成。生产部署前还需实现和验证上述分布式依赖、密钥管理、存储加密、备份与保留策略。本文件记录实际完成情况，不将本地测试通过等同于 P0～P2 全部验收通过。

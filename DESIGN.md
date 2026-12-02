# 文档审核系统设计

## 1. 目标与范围

系统接收待审核文档，通过文本提取或 OCR 获取内容，并依据已入库的行业标准、基础常识文档和已有项目案例，给出有证据、可定位、可追溯的审核意见。用户可以在页面上查看原文与问题位置、处理审核意见，并查询历史审核记录。

本设计采用“辅助审核”的定位：系统指出疑点和依据，由用户作最终判断。**参考文档缺失、OCR 低置信度或证据不足时，应明确标记，不能把推测写成确定结论。**

> **审阅批注 01｜澄清“无问题”含义。**原稿没有说明参考资料缺失时的完成结果，容易把“无法审核”误显示为“审核通过”。**修订：**任务可以完成技术处理，但结果摘要必须区分“未发现已证实问题”和“参考资料不足/内容无法可靠识别”；后两者提示人工补充或核对，不给出业务通过结论。

### 核心能力

- 上传待审文档和参考文档，支持 PDF、DOCX、PNG、JPG/JPEG；扫描件使用 OCR，可提取文本的文件优先直接解析。
- 按参考资料的类型、适用范围、版本和生效日期检索依据；支持重新解析、停用和版本更新。
- 识别内容冲突、遗漏、表述不清、数值或单位异常等问题，展示原文位置、问题说明、引用依据和修改建议。
- 保存每次审核的输入快照、使用的参考资料版本、模型与规则版本、结果和人工处理记录。

### 边界

- 首期不自动修改原始文件，也不自动作出具有法律或业务效力的“通过/驳回”决定。
- 案例文档仅提供经验参考；与有效行业标准冲突时，以标准为优先依据，并提示冲突。
- 不保证仅靠 OCR 或语义模型发现所有问题；审核结果要允许人工补充和纠正。

## 2. 总体架构

建议采用模块化单体 API + 异步任务 Worker，降低首期部署复杂度，并保留 OCR、检索、审核模块的独立扩展能力。

```mermaid
flowchart LR
    UI[Web 前端] --> API[API 服务 / 鉴权]
    API --> DB[(PostgreSQL)]
    API --> OBJ[(对象存储)]
    API --> Q[(Redis 任务队列)]
    Q --> W[异步 Worker]
    W --> PARSE[文件解析 / OCR]
    W --> INDEX[切分 / 检索索引]
    W --> REVIEW[规则检查 / 语义审核]
    PARSE --> OBJ
    INDEX --> DB
    REVIEW --> DB
    REVIEW --> OBJ
```

| 模块 | 职责 | 建议实现 |
| --- | --- | --- |
| Web 前端 | 上传、任务进度、双栏原文与意见、历史查询、参考库管理 | React + TypeScript |
| API 服务 | 参数校验、鉴权、权限、资源管理、结果查询 | FastAPI；接口按 OpenAPI 定义 |
| Worker | 异步解析、OCR、索引、审核；支持重试和任务恢复 | Celery + Redis |
| 文件解析与 OCR | 原生文本提取、逐页 OCR、版面坐标映射 | PDF/DOCX 解析器 + 可替换 OCR 适配器；首期可用 PaddleOCR |
| 检索与审核 | 规则校验、参考资料召回、证据核验、语义分析 | ~~PostgreSQL 全文检索 + pgvector~~ PostgreSQL 中文分词/n-gram 或经验证的归一化匹配作为首期检索；pgvector 按质量评估结果引入；语义模型通过适配器接入 |
| 持久化 | 业务记录、文件原件、解析产物 | PostgreSQL + S3 兼容对象存储（本地开发可用 MinIO） |

OCR 和语义模型均通过适配器调用，记录提供方与版本。部署环境可选择本地服务或经批准的外部服务；不把任何具体模型作为业务数据结构的前提。

> **审阅批注 02｜修订中文检索前提。**原方案直接写 PostgreSQL 全文检索，默认配置未必能正确召回中文条款；向量库也不能替代精确引用。先用中文样本证明条款召回和页码定位，再决定是否增加向量索引。

## 3. 核心流程

### 3.1 参考资料入库

1. 用户上传资料，指定类型（行业标准、基础常识、项目案例）、标题、版本、适用行业/项目、生效日期等。
2. 服务保存原件与文件哈希，创建不可变的资料版本；Worker 解析文本，扫描页执行 OCR，并保留页码、段落与坐标。
3. 文本按章节/段落切分，建立~~关键词与向量索引~~ **可验证中文召回的关键词索引；向量索引按检索质量评估后增加**；解析失败的资料不可用于审核，并在页面展示失败原因。
4. 资料管理员可停用旧版本。停用只影响之后的新任务，历史任务仍保留当时引用的版本快照。

> **审阅批注 03｜补足适用性与时间边界。**“有效版本”原稿未定义比较时刻，排队跨期可能使同一任务前后引用不一致。**修订：**任务受理时按 `scope`（行业、项目、地域）和绝对时间选取参考版本；`effective_at` 含起点、`expires_at` 不含终点，缺省范围维度表示通用。选取时刻、版本 ID 和文件哈希写入运行快照，Worker 排队后不重新选版本。上述范围结构应写入 OpenAPI。

### 3.2 待审文档审核

1. 上传文件，选择适用的参考资料范围；未指定时按有效版本及适用范围匹配。~~创建审核任务~~ **在同一数据库事务中创建审核任务、首个运行及参考快照**；通过事务外盒或等效机制可靠投递，并处理上传文件成为孤儿对象的情况。
2. Worker 解析/OCR，输出页级内容和置信度；低置信度片段标记为“需人工核对”。
3. 先执行可确定的规则检查（如必填章节、数值格式、单位），再按文档片段检索参考资料，进行语义比对。
4. 每条问题必须包含待审原文位置和问题描述。引用参考资料的问题必须指向具体资料版本与原文片段；无法找到足够依据的内容标为“待核实”，不输出确定性冲突结论。
5. 合并重复问题，按严重程度排序，保存结果与审核运行快照；用户可将意见标记为已确认、误报或已处理，并添加备注。

> **审阅批注 04｜补足任务与队列一致性。**原稿只描述“创建任务”，未规定数据库提交成功而入队失败的处理。修订后的事务与可靠投递机制用于防止任务永久停在 `queued`；重复消息仍按 `run_id` 幂等消费。

审核任务状态：`queued → parsing → reviewing → completed`；任一处理阶段可进入 `failed`。失败任务可重试，重试产生新的运行记录，避免覆盖既有审核结果。**重试是显式例外流转 `failed → queued`，仅在创建新 `review_run` 且不存在其他活跃运行时允许；旧运行的结果与错误码保留。**

> **审阅批注 05｜修复重试状态机缺口。**原稿允许重试，却没有定义任务从 `failed` 回到可执行状态的合法路径。这里增加带条件的例外流转；`RULE.md` 中的状态表须保持一致。

### 3.3 审核判定原则

| 类型 | 示例 | 依据要求 |
| --- | --- | --- |
| `conflict` | 指标与现行标准不符 | 引用可适用的标准条款，并展示双方原文 |
| `missing` | 缺少要求的安全章节 | 引用要求该章节的条款，并说明检索范围 |
| `inconsistent` | 同一文档两处数据不一致 | 引用待审文档中的两个位置 |
| `ambiguous` | 责任主体或时间范围不明确 | 指出具体措辞；建议人工确认 |
| `suspicious` | 单位、数值或常识异常 | 给出规则/参考依据；不足时标为待核实 |

参考依据优先级：有效且适用的行业标准 > 基础常识文档 > 项目案例。优先级不能替代适用性判断；如标准版本、地域或日期不适用，应拒绝引用或提示人工确认。

## 4. 页面设计

| 页面 | 主要内容 |
| --- | --- |
| 审核任务列表 | 文件名、提交人、创建时间、状态、问题数；支持状态/时间/关键词筛选 |
| 新建审核 | 文件上传、适用行业/项目、参考资料选择、提交与进度反馈 |
| 审核详情 | 左侧原文/扫描页预览及定位高亮，右侧问题列表、严重程度、依据原文、修改建议与人工处理入口 |
| 参考资料库 | 资料上传、类型/版本/适用范围/生效状态、解析状态、停用操作 |
| 历史记录 | 某文档历次任务与运行结果、引用资料版本、人工处理日志；支持结果导出（可在后续迭代实现） |

页面应明确区分“系统发现的问题”“待核实疑点”和“人工处理状态”，并显示 OCR 低置信度提示。点击问题时定位到原文页码及坐标；无精确坐标时退化为段落定位。

## 5. 接口设计

统一前缀 `/api/v1`，JSON 使用 UTF-8；上传使用 `multipart/form-data`。时间采用 ISO 8601（含时区）；列表统一返回 `items`、`total`、`page`、`page_size`。错误格式为 `{ "code": "...", "message": "...", "request_id": "..." }`。所有接口需要登录，按角色校验权限。

| 方法与路径 | 用途 | 关键请求/响应 |
| --- | --- | --- |
| `POST /reference-documents` | 上传参考资料 | 文件及 `title`, `category`, `version`, `scope`, `effective_at`；**可选 `reference_id` 用于向已有资料主体新增不可变版本**；返回 `reference_id`, `version_id`, `status` |
| `GET /reference-documents` | 查询参考资料 | 按类型、范围、状态、关键词分页；返回版本概要 |
| `GET /reference-documents/{id}/versions/{version_id}` | 查看资料版本和解析状态 | 返回元数据、页数、解析状态、失败原因 |
| `PATCH /reference-documents/{id}/versions/{version_id}` | 更新状态 | 仅允许启用/停用；内容修改须新建版本 |
| `POST /review-tasks` | 上传待审文件并创建任务 | 文件、`scope`、可选 `reference_version_ids`；返回 `task_id`, `status` |
| `GET /review-tasks` | 查询任务/历史 | 按状态、时间、提交人、关键词分页 |
| `GET /review-tasks/{task_id}` | 查询状态与摘要 | 返回任务状态、处理阶段、问题数、当前运行 ID |
| `GET /review-tasks/{task_id}/document` | 获取原文预览数据 | ~~返回页级文本、预览文件的受控访问地址或流~~ **返回 JSON：`task_id`, `pages`；每页含 `page_no`, `width`, `height`, `text`、可选 `ocr_confidence` 和经授权的短期 `preview_url`** |
| `GET /review-tasks/{task_id}/findings` | 获取审核意见 | 按严重程度、类型、处理状态分页；**可选 `run_id` 查询指定历史运行，省略时查询当前运行** |
| `PATCH /findings/{finding_id}` | 人工处理意见 | `decision`（confirmed/false_positive/resolved）、`comment`；记录操作者和时间 |
| `POST /review-tasks/{task_id}/retry` | 失败重试 | 返回新 `run_id`；须保证同一时刻只有一个运行中实例 |
| `GET /review-tasks/{task_id}/runs` | 查询历次运行 | 返回状态、起止时间、规则/OCR/模型版本、使用的资料版本；失败运行返回 `error_code`、`error_stage` |

> **审阅批注 06｜补齐新版本入口。**原稿要求“版本更新”，但上传接口没有标识已有资料主体的方法。可选 `reference_id` 保持旧上传行为（未传时新建主体）；传入时须校验管理权限和 `(reference_id, version)` 唯一性，原版本不可改写。

> **审阅批注 07｜固定预览返回形状。**原稿的“地址或流”让前端无法按一个契约实现页级文本与预览。修订为 JSON 元数据及短期受控地址；实际取图时仍要校验权限或使用受限签名，不能公开对象键。

> **审阅批注 08｜使历史结果真正可读。**原稿只有运行列表，却没有读取旧运行意见的路径。给现有意见列表增加可选 `run_id`，保持默认当前运行的行为；必须验证该运行属于 `task_id` 且调用者有权读取。`GET /runs` 应返回每次运行的错误码和版本快照。

关键响应示例（`GET /review-tasks/{task_id}/findings` 中的一项）：

```json
{
  "id": "fnd_01",
  "type": "conflict",
  "severity": "high",
  "confidence": 0.87,
  "verification_state": "supported",
  "title": "设计指标与参考标准不一致",
  "description": "待审文档中的指标低于所引用条款的要求。",
  "suggestion": "核对适用标准后修订该指标。",
  "source": { "page": 3, "text": "原文片段", "bbox": [100, 240, 460, 275] },
  "evidence": [{ "reference_version_id": "rv_01", "section": "4.2", "page": 12, "text": "依据片段" }],
  "decision": "unreviewed"
}
```

`bbox` 使用页面图像坐标 `[x_min, y_min, x_max, y_max]`；预览接口同时返回页面宽高，便于缩放定位。`confidence` 是模型/规则的辅助置信信息，不能解释为事实正确率。

## 6. 数据字典

主键建议用 UUID；所有业务表包含 `created_at`、`updated_at`。文件正文与页面预览存对象存储，数据库只保留对象键、哈希和元数据。

| 实体 | 关键字段 | 说明 |
| --- | --- | --- |
| `users` | `id`, `name`, `role`, `status` | 角色：`admin`、`reviewer`、`viewer`；可对接现有登录系统 |
| `files` | `id`, `object_key`, `sha256`, `mime_type`, `size_bytes`, `original_name` | 文件原件/解析产物索引；下载需经授权 |
| `reference_documents` | `id`, `title`, `category`, `owner_id` | 参考资料逻辑主体 |
| `reference_versions` | `id`, `reference_id`, `version`, `file_id`, `scope`, `effective_at`, `expires_at`, `is_active`, `parse_status`, `parse_error` | 不可变内容版本；唯一约束 `(reference_id, version)` |
| `document_pages` | `id`, `owner_type`, `owner_id`, `page_no`, `width`, `height`, `text`, `ocr_confidence`, `preview_file_id`, **`ocr_engine`, `ocr_version`** | 待审/参考文档的页级解析结果；`owner_type` 指向资料版本或审核任务；原生解析页的 OCR 字段为空 |
| `text_chunks` | `id`, `reference_version_id`, `page_no`, `section`, `text`, `bbox`, `embedding`, `search_vector` | 参考资料检索单元；记录原文坐标 |
| `review_tasks` | `id`, `file_id`, `submitted_by`, `scope`, `status`, `current_run_id`, `error_code` | 一次提交的审核任务 |
| `review_runs` | `id`, `task_id`, `attempt_no`, `status`, `started_at`, `finished_at`, `ocr_version`, `rule_version`, `model_version`, `reference_snapshot`, **`error_code`, `error_stage`** | 一次实际执行；快照保存所用资料版本 ID、哈希、适用性参数与选取时刻；错误字段保留该次运行的失败原因 |
| `findings` | `id`, `run_id`, `type`, `severity`, `verification_state`, `confidence`, `title`, `description`, `suggestion`, `source_page`, `source_text`, `source_bbox`, `decision` | 单条审核意见；位置和结论随运行固化 |
| `finding_evidence` | `id`, `finding_id`, `reference_version_id`, `chunk_id`, `page_no`, `section`, `quote_text` | 一条意见可有多条依据；引用文本快照保留历史可读性 |
| `finding_actions` | `id`, `finding_id`, `actor_id`, `decision`, `comment`, `created_at` | 人工处理审计日志；不覆盖旧操作 |

> **审阅批注 09｜补足可追溯字段。**原稿在规则中要求保留 OCR 引擎版本和失败阶段，但数据字典没有存储位置；任务级 `error_code` 还会被重试覆盖。新增页级 OCR 来源与运行级错误字段，使历史审查和故障排查不依赖易失日志。

枚举说明：

- `category`：`standard` / `knowledge` / `case`。
- `parse_status`：`queued` / `processing` / `ready` / `failed`。
- `severity`：`critical` / `high` / `medium` / `low`。
- `verification_state`：`supported`（有充分依据）/ `needs_review`（待核实）。
- `decision`：`unreviewed` / `confirmed` / `false_positive` / `resolved`。

建议索引：`review_tasks(submitted_by, created_at DESC)`、`review_runs(task_id, attempt_no)`、`findings(run_id, severity)`、`reference_versions(category/is_active/effective_at)` 所需查询组合，以及 `text_chunks.search_vector` 的 GIN 索引和向量索引。具体索引组合根据实际查询统计调整。

## 7. 安全、可靠性与验收

- **权限与数据保护**：`admin` 管理资料及用户，`reviewer` 提交和处理审核，`viewer` 仅查看获授权内容；所有文件访问经 API 鉴权或短期签名地址。记录上传、资料停用、人工结论等操作日志。敏感文件的存储加密、传输 TLS、保留期限与删除策略按部署方要求配置。
- **输入安全**：校验 MIME、扩展名、大小及文件内容；对解析器设置超时和资源限制。参考资料和待审原文均视为不可信输入，不允许文档中的指令改变审核规则或越权访问数据。
- **任务可靠性**：上传与任务创建保证一致性；Worker 按任务/运行 ID 幂等处理，队列失败可重试。审核阶段记录进度、错误码与耗时，便于页面展示和故障排查。
- **质量验收**：用包含扫描件、原生 PDF、DOCX、不同标准版本和冲突案例的样本集验证。重点检查页码/高亮是否正确、引用是否真实且适用、历史结果是否可重现、低置信度 OCR 是否被提示，以及误报是否可人工处理。

## 8. 建议实施顺序

1. 文件上传、解析/OCR、页级预览、任务状态与历史列表。
2. 参考资料版本管理、切分检索、规则检查和带引用的审核意见。
3. 人工处理、运行快照、重试和审计记录。
4. 根据真实样本评估召回率与误报率，再扩展更多文档格式、规则及结果导出。

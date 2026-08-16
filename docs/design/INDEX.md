# 设计文档索引

这份索引给 `docs/design/` 下每一份设计文档标注一个**实现状态判定**，方便后来者不必逐篇打开
全文猜"这个到底上没上"。

## 判定依据

- 主要依据 `CHANGELOG.md`（仓根）——找版本条目里是否点名对应设计/能力。
- CHANGELOG 没有直接点名时，用 `git log --oneline --all` 搜对应 `feat(...)`/`docs(design):...`
  提交佐证（例如笔记三组件、可见性切换、核心目的等功能落地时 CHANGELOG 正文没有单独摘要，
  但能在提交历史里精确定位到实现提交）。
- 部分文档自身写明了状态（"已实现(0.22.0)"、"已确认存在，决定暂不处理"等），采信其自述并
  用 CHANGELOG/git log 交叉核实。
- **`unknown-需人核` 的含义**：判断不出来就标这个，绝不猜。本表所有行经过 CHANGELOG 或 git
  log 至少一处直接证据支撑，本轮盘点没有出现需要标 `unknown-需人核` 的文档；但**状态是本轮
  人工判定，不是绝对事实**——设计文档改了/新版本发了而没人回来更新这张表，判定就会腐烂。
  怀疑某一行不对，请先去核实 CHANGELOG 与 git log 里最新的相关记录，而不是直接相信本表。

## 状态说明

| 状态 | 含义 |
|---|---|
| `implemented` | 已落地上线（CHANGELOG 有对应版本记录，或代码/迁移/服务单元/测试可直接找到，或文档自述已验收） |
| `partially-implemented` | 部分落地，仍有明确未做的部分 |
| `superseded` | 被后来的设计取代/推翻 |
| `pending` | 写了设计但还没动工（或仅完成文档本身，尚无实现提交） |
| `unknown-需人核` | 判断不出来，需要人来核实（本轮盘点未使用） |

## 索引表（按日期倒序）

| 文档 | 日期 | 状态 | 一句话说明 |
|---|---|---|---|
| [2026-08-14-系统性整理盘点与方案.md](2026-08-14-系统性整理盘点与方案.md) | 2026-08-14 | `pending` | 老板指令驱动的补丁堆积盘点 + 三级收敛方案（A 结构收敛/B 债务清偿/C 流程止血）；本身是规划文档，A1/A2/A3 均未开工，B9（本索引）与 B1（错误码注册表）正在独立 worktree 推进但尚未合并 main。 |
| [2026-08-13-发布健康巡检与静默失败处置-design.md](2026-08-13-发布健康巡检与静默失败处置-design.md) | 2026-08-13 | `pending` | 0.25.0 设计稿：笔记发布后持续巡检可见性/互动可达性，静默失败自动删重发。截至 0.24.5，仓内只有一串 `docs(design): 0.25.0 补……` 的规格补丁提交，没有任何 `feat` 实现提交，判据仍在打磨中。 |
| [2026-08-12-audience-behavior-library-design.md](2026-08-12-audience-behavior-library-design.md) | 2026-08-12 | `implemented` | 受众公开行为库（互动者身份/纵向轨迹/群体切片/潜客漏斗）。CHANGELOG 0.24.0"受众行为库上线"直接点名本设计文件，`audience_events`/`audience_sync_state` 两表 + 5 分析端点已落地。 |
| [2026-08-10-managed-accounts-design.md](2026-08-10-managed-accounts-design.md) | 2026-08-10 | `implemented` | 小红书代管账号计划：广播发布 + 五指标加权自动淘汰超量笔记。文档自述"已实现(0.22.0)"，CHANGELOG 0.22.0/0.23.0/0.23.1 三个版本连续记录其上线与修正，一致。 |
| [2026-08-07-collection-remove-design.md](2026-08-07-collection-remove-design.md) | 2026-08-07 | `implemented` | 已发布笔记「移出合集」P0 + 合集成员名单 P1 + 批量移出 P2。CHANGELOG 0.20.0 的"移出合集 + 合集成员名单 + 批量清理"条目对应，git 提交 `145c17e feat(collection): 移出合集(P0)+合集成员名单与批量清理(P1/P2)` 确认。 |
| [2026-08-05-dreamina-clips-design.md](2026-08-05-dreamina-clips-design.md) | 2026-08-05 | `implemented` | 即梦(Dreamina)视频生成服务化：CLI/登录态/积分/提交轮询取片全部收进 server。CHANGELOG 0.19.0 正文直接引用本设计文件路径，`video_clips` 表与 6 端点均已上线，0.19.1 起继续迭代模型档位。 |
| [2026-08-03-note-editing-design.md](2026-08-03-note-editing-design.md) | 2026-08-03 | `implemented` | 已发布笔记编辑（改标题/改正文/加删图），文档写作时 HARD-GATE 尚未闭环，但同批 `feat(components): 笔记三组件+编辑已发布笔记` 提交（`e910092`/`c897118`/`468e35f`）已实现，CHANGELOG 0.23.2/0.23.3 有后续长正文编辑修复与易用性增强，证明功能在线且持续维护。 |
| [2026-08-02-interaction-backfill-scheduler-design.md](2026-08-02-interaction-backfill-scheduler-design.md) | 2026-08-02 | `implemented` | 补量自动续跑调度器，把存量互动补量"6 天才能补完"的活自动跑完。文档自述"状态：已实现"，git 提交 `0a78316 feat(interaction-backfill): 补量自动续跑` 对应，CHANGELOG 0.24.2 的两个断路器是其上的后续加固。 |
| [2026-08-02-interaction-backfill-design.md](2026-08-02-interaction-backfill-design.md) | 2026-08-02 | `implemented` | 历史笔记互动补量（点赞/收藏）四层节流 + 撞墙即停。文档自述"待实现"，但 git 提交 `7bb0f3a`/`b63f69a feat(backfill): 历史笔记互动补量` 显示已落地，后续调度器与断路器均建立在其上。 |
| [2026-08-02-fingerprint-inconsistency-note.md](2026-08-02-fingerprint-inconsistency-note.md) | 2026-08-02 | `implemented` | **非功能设计，是一份隐患留档**：`webgl_renderer`/`webgl_vendor` 未真正传给浏览器，文档结论是"已确认存在，决定暂不处理"。提交 `76fc825 docs(fingerprint): 留档指纹自相矛盾隐患` 之后未见任何改动该行为的提交，说明"不处理"这个决策本身已被忠实执行、维持至今——这里"implemented" 指该决策已生效，不代表有代码改动。 |
| [2026-08-01-note-purpose-design.md](2026-08-01-note-purpose-design.md) | 2026-08-01 | `implemented` | 笔记核心目的字段（note_purpose）+ 手工笔记正文回填，声明/推断双路径。git 提交 `e2ed4b1`/`1abe874 feat(purpose): 笔记核心目的 note_purpose + 手工笔记正文回填` 确认已实现，CHANGELOG 未见独立摘要条目（本轮判定依据 git log 而非 CHANGELOG）。 |
| [2026-08-01-note-components-design.md](2026-08-01-note-components-design.md) | 2026-08-01 | `implemented` | 笔记三组件（加入合集 / 引用笔记 / 关联活动）+ 编辑已发布笔记入口。git 提交 `e910092 feat(components): 笔记三组件(合集/引用/活动)+编辑已发布笔记` 确认落地；后续 0.20.x-0.24.x 多版本持续修引用弹窗相关 bug，功能在线但仍有已知残留（候选窗口 ~50 篇上限，见 `docs/DEBT.md` #3）。 |
| [2026-07-31-published-note-ledger-design.md](2026-07-31-published-note-ledger-design.md) | 2026-07-31 | `implemented` | 发布笔记永久台账 `published_notes`（笔记 id/标题/正文/媒体/发布时间等）。`published_notes` 表在 0.22.0/0.23.0 等多版本被广泛引用为既有基础设施（含新增 `protected`/`deleted_at` 列），证明该设计已上线且被后续功能持续复用。 |
| [2026-07-31-note-visibility-design.md](2026-07-31-note-visibility-design.md) | 2026-07-31 | `implemented` | 笔记可见性切换（公开 ↔ 仅自己可见），落库 `permission_code` 等四列。文档写作时状态为"待实现"，git 提交 `b69c9b6`/`625eb00 feat(note-visibility): 可见性切换` 确认已实现并开出 REST。 |
| [2026-07-31-matrix-interact-design.md](2026-07-31-matrix-interact-design.md) | 2026-07-31 | `implemented` | 矩阵互动：发布成功后矩阵内其余账号窗口内随机点赞/收藏/评论。CHANGELOG 0.18.0 标题即为"矩阵互动"，与本设计文件路径直接对应。 |
| [2026-07-24-api-worker-split-design.md](2026-07-24-api-worker-split-design.md) | 2026-07-24 | `implemented` | 事故驱动的架构升级：API/Worker 进程拆分 + 任务台账全落库 + 多账号并行调度。`deploy/systemd/` 下 `nbdpsy-api.service`/`nbdpsy-worker.service` 双单元已存在，git 提交 `a538c38 feat(deploy): api/worker 双 systemd 单元` 确认落地。 |
| [2026-07-22-video-pipeline-migration-design.md](2026-07-22-video-pipeline-migration-design.md) | 2026-07-22 | `implemented` | 视频搬运/再制作管线迁入 nbdpsy-server（方案 C 独立 asyncio worker）。CHANGELOG 无独立版本条目点名，但 `app/video/`（含 worker.py/scheduler.py/pipeline/remake 全套）、对应 alembic 迁移（`61197d6e298f_video_jobs_表` 等）与 `deploy/systemd/nbdpsy-video-worker.service` 均已存在于仓库，判定依据代码/迁移/部署单元而非 CHANGELOG 文字。 |
| [2026-07-15-publish-job-modify-design.md](2026-07-15-publish-job-modify-design.md) | 2026-07-15 | `implemented` | 待发定时任务原地修改：`PATCH /api/publish-jobs/{job_id}`。CHANGELOG 0.6.0"待发定时任务原地修改"条目直接对应。 |
| [2026-07-15-extension-account-manager-design.md](2026-07-15-extension-account-manager-design.md) | 2026-07-15 | `implemented` | Chrome 插件精简为"账号管理器"（v2.1.0），移除当前页 cookie 采集。CHANGELOG 0.6.0"chrome 插件账号管理器化(v2.1.0)"条目对应。 |
| [2026-07-15-claudeai-enablement-design.md](2026-07-15-claudeai-enablement-design.md) | 2026-07-15 | `implemented` | claude.ai 接入：图片上传端点 + 薄 MCP facade，让运营在 claude.ai 网页/App 里也能发小红书。CHANGELOG 0.4.0 条目一一对应（上传端点、`/mcp` facade、7 工具）。 |
| [2026-07-15-browser-concurrency-design.md](2026-07-15-browser-concurrency-design.md) | 2026-07-15 | `implemented` | 浏览器并发闸 + 空闲释放 + SQLite 并发写硬化，支撑 20+ 运营。CHANGELOG 0.5.0"浏览器并发硬化"条目逐项对应（`browser_gate`/`browser_reaper`/WAL+busy_timeout）。 |
| [2026-07-13-selector-self-heal-design.md](2026-07-13-selector-self-heal-design.md) | 2026-07-13 | `implemented` | 发布流程选择器自愈（默认关闭，配 LLM key 才启用）。CHANGELOG 0.3.0"选择器自愈(默认关)"条目对应。 |
| [2026-07-13-rest-api-conversion-design.md](2026-07-13-rest-api-conversion-design.md) | 2026-07-13 | `implemented` | nbdpsy-mcp → 纯 REST API 转型，删 FastMCP、加 `GET /api/manifest`。CHANGELOG 0.2.0"BREAKING: MCP 接入方式作废"条目正是本设计的落地记录。 |
| [2026-07-13-note-metrics-collection-design.md](2026-07-13-note-metrics-collection-design.md) | 2026-07-13 | `implemented` | 账号笔记数据采集：移植创作中心 Excel 导出为快照 + 每日趋势两表。CHANGELOG 0.3.0"账号笔记数据采集"条目对应。 |
| [2026-07-07-nbdpsy-mcp-design.md](2026-07-07-nbdpsy-mcp-design.md) | 2026-07-07 | `superseded` | 最初的纯 MCP 后台服务设计（FastMCP + apikey 鉴权）。被 [2026-07-13-rest-api-conversion-design.md](2026-07-13-rest-api-conversion-design.md) 取代——CHANGELOG 0.2.0 是一次 **BREAKING** 变更，彻底删除 `/mcp` 端点与 `app/tools/`，改为纯 REST + `GET /api/manifest`。本设计里定义的 MCP 工具集架构本身已不存在。 |

## 状态分布统计

| 状态 | 篇数 |
|---|---|
| `implemented` | 22 |
| `pending` | 2 |
| `superseded` | 1 |
| `partially-implemented` | 0 |
| `unknown-需人核` | 0 |
| **合计** | **25** |

> 注：`docs/DEBT.md` #9 与本次任务指令都写"24 份"——目录里实际是 **25 份**，多出的一份是
> [2026-08-14-系统性整理盘点与方案.md](2026-08-14-系统性整理盘点与方案.md) 本身（它是"给
> 24 份设计文档建索引"这件事的**发起文档**，很可能在数"24"的时候没有把自己算进去）。
> 本表把这 25 份全部纳入索引，不做人为排除。

## 生成方式与维护提醒

- 生成日期：2026-08-16。
- 判定方式：**人工对照 CHANGELOG.md 与 `git log --oneline --all` 逐篇核实**，非自动生成、
  非脚本扫描。
- **本表会腐烂**：以后改设计文档、发新版本、或某个 `pending` 项目动工/合并，请顺手回来更新
  对应行的状态与说明，否则这份索引本身也会变成又一份"没人维护的文档"。

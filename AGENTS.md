# AGENTS.md — vreader

把「视频博主 → 结构化知识」的通用管线。首个频道 `token_bug`：处理抖音博主
「token（词源）」的模型实测视频，自动维护一张「模型 × bug 难度」榜单。
详细规划见 `docs/plans/vreader-mvp-plan-v6.md`（经 6 轮对抗评审收敛）。

**状态：已上线生产（launchd `ai.chivox.vreader`，运维斯登记）。** 主转写为 Gladia、失败时回落到
本地 SenseVoiceSmall，生产提取走 osaka cliproxy 的 `gpt-6.1-terra`、兜底 `Gemini 4 Hydrogen`（2026-11-20 起；弃用 agy）。研发测试全量 490 项。

## 纪律（public 仓，硬禁令）

凭据只在 `.env`（gitignore）；内网/部署细节在 `DEPLOY.local.md`（gitignore）；
视频/音频/转写/提取/榜单等他人版权衍生数据全在 `data/`（gitignore），不进仓。

## 关键不变量（勿破坏）
- 连接绝不跨线程共享（learnings sqlite-shared-connection-threads）。
- 终态状态更新与通知写 outbox 必须同一事务（`db.finalize_task`，失败必达飞书，无静默）。
- record_id = `model_key`（未知模型用 raw 归一）＋`bug_slot`（空 bug_id 用 evidence 指纹）
  ＋难度＋score 的指纹，**不含 confidence**、顺序无关；`auto_ok` 每次按 confidence 重判，
  `approved`/`rejected_conflict` 凭指纹继承恒存（`rejected_conflict` 缺失不 stale）；
  五态待确认 pending/pending_unknown/pending_conflict/pending_new_version/pending_suspect，board 只渲染 auto_ok+approved。
  **疑似历史回顾闸**（2026-11-26）：标题点了某系列的版本（过 version_map、容 `.0` 孪生）而记录是该系列别的版本
  （博主拿往期成绩对比）→ `pending_suspect`（优先于新版本/低置信判定）：批量确认跳过，`vr明细` 标注原因，
  属实则 `vr确认 <id> <记录码>` 逐条入榜（未登记版本同事务登记），不属实不用管（随 pending 过期）；
  回执报「疑似历史回顾」并从名单推断中剔除。标题没提该系列或没给版本 → 不判（标题常只列部分选手）。
- known_versions 读消费点（prompt 注入、Gladia 热词、决策判定）开只读短连接读已提交集合；
  决策时点集合 B 由入口在 `publish_lock` 内读好传 `apply_decisions(known=...)`；提取输入集合 A
  写入 `known_versions_used`（**永不改写**），决策快照写 `known_versions_used_at_decision`（M08）。
- 提取输出必须过 schema + evidence_quote 是 transcript 子串，否则丢弃（全丢→no_content
  成功，不当失败重试）；缓存 extract.json 读回也必过 `validate_extract`，坏则留证重建。
  **分段证据**（省略号分隔的有序多段原文，每段 ≥8 字、段间隔 ≤800 归一化字符）兜底接受但
  **强制人工复核**（confidence 封顶 0.6，不 auto_ok）；prompt 仍要求连续摘录。某等级本视频只有
  一个 bug_id 时空 bug_id 回填（让同格 attempt_key 对齐 → 矛盾组走 pending_conflict，不自动裁决）。
  **单段证据近似找回**（WP-B）：精确与分段都失败时，单段且归一化 ≥20 字的证据用编辑距离找回，
  编辑数 1..min(3, L//20) 且最优命中唯一（多处不重叠等距命中 → 丢弃）；quote 改写为**原始转写连续切片**，
  LLM 原文留 envelope `evidence_repaired`，confidence 封顶 0.6 强制复核。多段证据不做近似。
  **证据前缀剥离**（2026-11-03）：精确失败后，若引文开头恰是**本条自己的等级+编号**（如 `王者BUGK005`，
  容许空格/`BUG`/分隔符；编号不符不剥），剥掉再走精确/近似；剥后精确命中不降置信度（引文仍是原文），
  剥后近似仍封顶 0.6。
  回执带丢弃原因聚合 + **丢失内容身份**（模型×等级×编号）+ 证据错字修正计数 + 名单×bug 疑似漏格告警
  （只告警，不改决策）+ UNKNOWN 组给出**候选版本与可粘贴的 `vr确认 …=<系列>/<版本>` 命令**（只提示，
  不自动判定；标题系列只是 UNKNOWN 时改报「模型未识别」而非「无任何记录」；见 `pipeline._receipt_warnings`）。
- **`.0` 孪生写法按已登记写法归一**（WP-A）：`norm_version` 仍不去 `.0`（3.0≠3 的全局语义不改），
  但 `models.known_spelling` 在精确写法未登记、而其孪生（`5`↔`5.0`，仅整数与单个 `.0`）已登记时沿用已登记写法
  （提取 `resolve_record` / 校正 `normalize_triple` 两入口）：先看同变体，再看**同系列任意变体**（2026-11 起：
  正式版 `Hunyuan|4|''` 跟随已登记的 `Hunyuan|4.0|Preview` → `Hunyuan 4.0`）；同系列两种写法都在用 → 按精确写法。批量确认拒绝
  「孪生已登记的 pending_new_version」（不批准不登记，回执逐条给 `=系列/版本/变体` 校正命令，`twin_blocked_pending`）。
- **发布版标记与已口播版本**（2026-11）：models.yml 顶层 `release_markers`（正式版/release…，非系列，`load_series` 剥离）。
  raw 带标记、或源文本该系列+版本紧邻标记（`anchors["release"]`）→ 无变体、不做唯一已知变体补全；同版本另有变体
  组合锚点 → UNKNOWN（判定表见 `resolve_record` docstring）。版本锚定接受 `.0` 孪生等价；raw 的版本号是本系列锚定提及时
  优先于 LLM 版本，且最终版本只能是它或其孪生（known 破歧不得换成别的版本）。
- **批量公布题**（2026-11）：博主一句话公布、未念编号、结果相同的基础题，LLM 出 `batch_count`，代码按
  (model_key, 等级, score) 分组**取最大 N（不求和）**展开为 N 条，写 `batch_slot="<score>-<k>"`；身份槽 `b:<batch_slot>`
  （与输出顺序无关；无 batch_slot 的旧记录身份不变），`_backfill_bug_ids` 跳过。只限青铜/白银/黄金，容量闸
  （点名+batch ≤5/等级；史山考核每级 3 道、第一代史山 25 题每级 5 道），confidence 封顶 0.6 强制复核；同组不同原文被合并记 `batch_merged` 并回执提示。
  校正命令拒绝 batch 记录（journal 只记单 rid），走 `repair_extract.py`（delete+add，可 `manual_triple`）。
  gold 评测里 batch 一律计「batch 多报」。
- **提取模型可观测**（2026-11）：extract 顶层 `llm_model`（实际 transport:model）、降级时 `llm_fallback_reason`
  （固定分类，不写原始错误）；每条回执显示「提取模型：…」，落兜底时加警示行。`LLM_MODEL` 可写
  `latest:<glob>`（agy 无 latest 别名；运行时解析 `agy models`，见 `extract.resolve_agy_model`）。
- 单实例执行权：数据目录 flock（serve 最先取），CLI 写路径同锁，`--board` 纯读不取锁。
- 执行边界：外网/重型阶段带 subprocess timeout + 下载字节/时限硬限 + 任务总预算；
  健康 healthz 三态判定，不健康返 503（线程死/outbox 积压/db 连错/低磁盘/ASR 卡死）。
- 频道插件化：通用逻辑在 core/，频道特定在 channels/<ch>/。

## 用法（飞书）

把抖音分享链接发给机器人 → 自动下载/转写/提取 → 处理完回执。同一视频重发：处理中/已完成 →
回「已在处理/已完成」；**已 terminal_failed → 重置为 received（retry_count 清零）重新排队**
（`db.requeue_failed_task`，条件 UPDATE 只动 terminal_failed 行）。
- `vr帮助` 显示用法说明
- `vr榜单` 取回最新榜单
- `vr卡片` 能力卡片（飞书 interactive 卡片）：🧠 复杂问题能力（钻石/王者，同场同题对决胜率与难度调整分两个百分位的平均；
  能力分 第1/2/3/4轮 3/2/1/0.5、第5轮+ 0.1，门槛 ≥4 次）与 🛠 执行力（青铜~黄金，一次过率按 Wilson 95% 下界排，门槛 ≥6 次）
  分开排名，未达门槛折叠「样本不足」（用户 2026-12 定口径，勿改）。统计在 `channels/token_bug/ability.py`（纯函数），
  `/card` 端点在 publish_lock 内取与 board 同一快照、锁外统计。卡片超 50 行/28KB 时不带 card，上游改发分段文本（≤18000 字节/段）
- `vr明细 <video_id>` 看某视频逐条明细（记录码 + 状态 + 完整证据；未知/新版本另显 raw 原文 + 归一三元组）
- `vr确认 <video_id>` 批量确认普通/新版本待确认记录入榜（**新版本首次确认即登记**，此后同版本自动上榜）；
  `vr确认 <video_id> <记录码>` 逐条确认矛盾记录；`vr确认 <video_id> rev:<版本>` 绑版本确认（防确认过时内容）
- `vr确认 <video_id> <记录码>[@<result_rev>]=<系列>/<版本>[/<变体>]` **校正模型名并确认**（见下「校正命令」）
- `vr确认 <video_id> 全部未识别=<系列>/<版本>[/<变体>]` **整视频校正**：本视频所有 pending_unknown（含批量题）一次改名并确认（见下「校正命令」）

## 管线与架构

```
分享链接 → 解析 aweme_id → 下载(移动端 feed 接口取详情) → Gladia 云转写(主)
  ｜失败回落 ffmpeg 16k wav → SenseVoice 分块转写
  → LLM 提取(schema+证据校验) → 决策(auto_ok/pending)
  → 渲染 board.md → 飞书回执
```

- **入口**：飞书（复用 life-assistant 飞书号，skill_router HMAC 透传到本服务 127.0.0.1:8232）。
- **下载**：**不用 yt-dlp**（Douyin extractor 漏参已坏）。详情走移动端 feed 接口
  `aweme.snssdk.com/aweme/v1/feed/?aweme_id=`（无签名/无 cookie，字段结构同 web aweme_detail；
  返回列表混推荐视频，**必须按 aweme_id 严格匹配**）。web detail API（`/aweme/v1/web/aweme/detail/`）
  2026-10 起被 ArgusSecurityPlugin 全量 403（强制 uifid + a_bogus 签名），已弃。feed 是未公开老接口，
  若再被封，备选：生产机已装 Playwright chromium，可无头打开视频页截取详情。播放地址下载仍带 ttwid。
- **ASR**：**Gladia 云转写主**（gold 97 格 100% vs SenseVoice 89.7%，~11s/条，带 models.yml
  热词；`GLADIA_API_KEY` 配 .env，免费 10h/月），失败自动回落本地 SenseVoiceSmall（funasr, CPU）。
  Gladia 每个请求（上传/建任务/轮询）网络失败先直连重试 3 次、再走 `GLADIA_PROXY` 代理一次
  （切到代理后粘住），4xx（鉴权/参数）不重试；全挂才回落 SenseVoice。
  SenseVoice 长视频**必须分块**转写（整段喂入峰值 10GB+ 拖垮 16G 机）。`extract.json` 的 `asr_model`
  记录实际所用引擎；单任务回执 + 榜单末尾均会**显式警示**落到兜底 ASR 的视频（名字易糊、结果存疑）。
  （评估过的等价替代：Gemini `gemini-3.5-transcribe-live` 并发流式，gold 92.4%≈Gladia 91.8%、
  无 RPM/RPD 限、~4.5x 实时；工具 `ops/live_transcribe.py`，**未接入主管线**、生产 wss 需代理；
  详见 `docs/asr-gemini-transcribe-vs-gladia-eval.md`。当前生产仍 Gladia。）
- **提取 LLM**：`LLM_BACKEND` 可选 `agy`（Antigravity CLI）/ `openai`（:8317 cliproxy）/ `claude`（本地 CLI）。
  **生产（2026-11-20 起）`LLM_BACKEND=openai`，主 `gpt-6.1-terra`（cliproxy openai 出口 = codex 订阅额度，与 NewRead 等共用），
  兜底只有 `Gemini 4 Hydrogen`**（cliproxy 模型 id 含空格，`.env` 不加引号）。gold 167 格（11-20，`ops/model_eval.py`）：
  terra 156、检查集 16/18，与 Hydrogen 打平且错格同源，单条中位 20s（Hydrogen 159s）；`gpt-5.6-luna` 150。
  11-19～11-20 主为 Hydrogen、兜底 `gemini-flash-latest,gemini-3.5-flash`；11-07～11-19 主为 `gemini-flash-latest`（11-13 起频繁 503）。
  gold 167 格（11-19）：Hydrogen 156（=3.8，错格同源）、opencode `glm-5.3` 125/137（30 格的 7674 等 9 分钟后返回空，
  其余同 Hydrogen 少 1 格，每条 2～9 分钟）、`oc-glm-5.3-flash` 140。cliproxy 请求一律带 `x-opencode-session`
  （`glm-5.3` 无 oc- 前缀也强制）。以下为 11-07 记录：cliproxy 在 osaka（3 个 AI Studio
  免费 key，round-robin，每 key 每 flash 模型约 20 次/天）。gold 167 格：3.8 156、3.5 Flash 155（差额全在 7677
  评测环境缺已知集 + 7668 两格 G002 未编号）；7704 批量题只有 3.8 提对（3.5 的批量证据被丢）。
  **免费 3.7/3.8 常 503 high demand**：cliproxy `request-retry: 3` 会把 3 个 key 一起打进冷却，冷却期内秒回
  `auth_unavailable`；vreader 主模型失败自动落兜底并在回执标注。评测须串行、失败等 5 分钟重试，勿并发。
  agy 已弃用（3.7 下线、3.8 headless 常 `no output produced`、Argon 额度贵；**2026-12 起 agy 的 3.x Flash 全部退役**，只剩 Gemini 4 系列，`latest:<glob>` 的 `*` 只匹配纯数字版本、对 Gemini 4 命名无效，需写显式 ID）；`latest:<glob>` 解析代码保留备用。**研发机调 agy 必须走与生产相同的美国代理**（`.env` 的
  `AGY_PROXY`），否则双地登录触发 Google 风控（2026-09-25 两机 agy 同时被要求验证账号）。
- **轮次驱动打分**（2026-09 改，用户确认）：LLM 出 `solved_round`（第几轮做对；钻石/王者可到
  第4轮=白做0分但已解，0=没做对），代码 `derive_from_round` 反推 score/solved/rounds
  ——修掉钻石/王者 score=0 二义。board 第4轮做对显示第[4]次、计解出、0分；博主追加轮（如王者
  第5轮）做对同理=已解0分（`MAX_ROUND=9` 防垃圾值）。标题作对战名单提召回。
- **完整性加固**（2026-09）：证据须为转写原文（分段证据规则见不变量）；回执附丢弃原因聚合、
  未识别/缺编号计数、名单×bug「疑似漏提」与标题系列无记录告警。
- **模型归一（series-norm）**，见 `core/models.py` + `docs/plans/vreader-series-norm-plan-v5.md`：
  `models.yml` 是**系列表**（format 身份模板 + 系列别名 + 两级昵称 + 变体 + seed 版本），版本号不写死。
  LLM 出 `model_raw/series/version/variant`（**不出 canonical，均不可信**）；代码对
  transcript+title 做「提及锚定」（`build_anchors`）产出 `(series,version[,variant])` 锚点，
  `resolve_record` 六步（raw 拆词纠错 → 版本锚定核验 → 系列纠正 → 共指兜底 → 组合锚定总闸
  → `compose_canonical` round-trip 撞名校验）拼出 canonical。version 靠源文本数字，不靠昵称。
  **共指兜底扩展（偏离 plan 严格「同视频共指」，因真实 ASR 常不口播版本/糊系列名）**：
  本视频无锚点时退**已知版本集**唯一兜底（裸「豆包」→Doubao Seed 2.1）；本视频锚定歧义时
  用 known 破歧（ASR 糊出「豆包2」+「豆包2.1」→取已知 2.1）；version 口播但变体未口播且
  (series,version) 仅一个已知变体时补全（「step3.7」→Step 3.7 Flash）。**均只用 known 破歧/
  兜底、绝不覆盖已口播版本**（多个已知版本且无口播 → UNKNOWN，不臆断；见测试守卫）。
  「一哥/火星刺客」随期指系列当时最新版本，只绑系列（见 [[glm-yige-dynamic-reference]]）。
  未见过版本首次出现 → `pending_new_version`，`vr确认` 同事务 `register_known_version`
  入 `known_versions` 表（三入口：批量/冲突赢家/rev）。extract 带 `schema_rev=2`；旧产物
  （无 schema_rev）canonical 须 ∈ 冻结 `LEGACY_CANONICALS`，`validate_extract` 双轨判。
  `MiMo` 与 `MiniMax` 均支持 `Flash` 变体（如 `MiMo/2.6/Flash` → `MiMo 2.6 Flash`、
  `MiniMax/3.1/Flash` → `MiniMax M3.1 Flash`，确认时登记版本，不走 seed 预置）。
  模型分类（用户 2026-09 拍板，勿改）：**Claude Opus 4.8 ≠ Opus 5.0**（去 version_map 4.8→5）、
  **Fable 5 ≠ Fable 5.1**、**GPT 5.6 有 Sol/Terra/Luna 三变体**（均已进 models.yml seed）。
- **状态**：SQLite（tasks / notification_outbox / record_decisions；WAL、每线程独立连接、原子领取）；
  崩溃恢复按落盘产物前推跳过阶段（产物齐全时不依赖上游网络）；recover 递增 retry_count 防毒丸崩溃循环。
- **通知**：outbox 表，与任务终态同事务写入，独立线程退避重试，重启恢复投递。
- **可靠性加固**：flock 单实例执行权；健康三态 healthz（在执行/空闲有活/退避）+ 线程
  守护三分支；磁盘门禁（拒收+暂停+限频告警）；下载字节/时限硬限、subprocess timeout + killpg
  后代、任务总预算；产物原子写 + 发布锁。

## 校正命令（V-M16，见 `docs/plans/vreader-confirm-correction-command-plan-v8.md`）
`vr确认 <video_id> <记录码>[@<result_rev>]=<系列>/<版本>[/<变体>]` —— 对 pending/pending_unknown/
pending_new_version 记录人工指定三元组，一步「改 extract 四字段 → 登记 known_version →
决策 APPROVED → 上榜」。`@result_rev` **可选**（带则校验防陈旧明细，不带则直接改——同视频连改
不受 rev 变化牵制）。系列/变体名对输入宽容（精确→忽略大小写→别名，如 `preview`/`预览版`→Preview、
`deepseek`/`ds`→DeepSeek）；canonical 由 format 定（DeepSeek 带 V，如 `DeepSeek V4.1 Flash`）。
改名会改 rid，双存储（文件/DB）非原子，用 `correction_operations` journal + source/target sha CAS
恢复（serve 启动 + 命令入口各恢复一次；命令内限当前视频）。停机期被 reprocess 改写 → 恢复转
`needs_review`，人工 CLI 解决：`--list-corrections`（只读 `db.connect_ro`）查看，
`--resolve-correction <op_id> <keep-file|apply-journal>`（停 serve、取 flock）二选一。
`keep-file` 保留全局版本登记、仅回退产物。含空格系列名（Claude Opus 等）与批量记录（batch_slot）不支持，走手改
（批量记录用 `ops/repair_extract.py` 整组 delete+add）。
**整视频校正**（2026-12-23）：`全部未识别=系列/版本[/变体]` 只动本视频 pending_unknown 记录（其他状态不碰），
**批量题一起改**（整组改名，身份 `b:<batch_slot>` 不变；单条校正仍拒批量记录）；单事务 + 单条 journal op
（op 的 old_rid/new_rid 列存逗号拼接，仅展示用）。改名后彼此撞身份（同一题被提成几个不同的未识别模型）或撞本视频已有记录 → 整体拒绝。
不按原文名拦（同一模型常有多种糊写），回执逐条列原文名供核对，混入别的模型须人工回退。上游 skill_router 的 `\S+` 参数槽已放行，无需改上游。
**新变体无条件接受**（V-M17，用户 2026-10 定：人工标定优先于清单）：已知系列下 models.yml 未声明的变体
（如 `gemini/4/Argon`）原样接受（首次输入定大小写，此后忽略大小写复用），同事务登记进 `known_versions`；
`models.load_series()` 每次合并「known_versions 中 yml 外的变体」（只读短连接），变体名本身作别名
→ 此后自动锚定/归一，prompt/热词/读回校验同步可见。**未知系列仍拒**（须改 models.yml 定 format）；
自动提取/批量确认不会引入新变体。删学到变体的最后一条 known_versions 行会让引用它的 extract 判坏，见回滚手册。

## 生产部署
见 `DEPLOY.local.md`（gitignore）。生产解释器=`~/workspace/vreader/.venv/bin/python`
（launchd plist 用它；系统 `/usr/local/bin/python3.11` 无 jsonschema 等项目依赖，勿用）。
git 仓部署：`git pull`（**必走 HTTP 代理**，直连 pack 卡死）→ `bash ops/prod.sh restart` →
`bash ops/prod.sh health`。reprocess/迁移等 CLI 写操作需 flock，**必须先 `launchctl unload` 停 serve** 再跑。
launchd 管理（禁 nohup），登记运维斯 SERVICES.md。

## 服务拓扑
<!-- topology:v1 -->
- 产物形态：服务
- 用户界面：飞书（复用 life-assistant 飞书号，skill_router 命中抖音链接 / `vr` 前缀命令后 HMAC 透传）
- 部署宿主：office（重内存 ASR 兜底 SenseVoice 跑在生产机；研发机不部署）

| 提供 ref | 进程管理 | 健康端点 |
|---|---|---|
| office:vreader | launchd | http://127.0.0.1:8232/healthz（POST，不健康 503） |

| 提供 ref | 依赖 ref | 硬/软 | 挂了的表现 |
|---|---|---|---|
| office:vreader | remote:douyin-feed-api | 硬 | 取不到视频详情，新链接全部处理失败 |
| office:vreader | remote:feishu-open-api | 硬 | 回执/榜单发不出，outbox 积压超 1h 后 healthz 503 |
| office:vreader | remote:gladia-api | 软 | 回落本地 SenseVoice：变慢、模型名易糊（回执与榜单显式警示） |
| office:vreader | remote:singreality-proxy | 软 | Gladia 直连失败时的代理兜底失效，直连也不通则回落本地 SenseVoice |
| office:vreader | osaka:cliproxy.service | 硬 | 提取主通道（gpt-6.1-terra）与兜底（Gemini 4 Hydrogen）全在此，挂了新视频提取失败（终态失败通知） |

## 开发与测试

`pytest -q`（490 项全绿，**只在研发机跑**；生产机不跑 pytest）。

```bash
python3.11 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # 填凭据，chmod 600
pytest -q
python -m core.cli "<抖音分享链接>"          # 手动处理一条（建真值集）
python -m core.cli --board                  # 打印榜单（纯读，不取写锁）
python -m core.cli --render                  # 用现有 extract 重渲染 board.md（不重提取）
python -m core.cli --reprocess <aweme_id>   # 现有 transcript 重跑提取+决策（prompt/别名改动后）
python -m core.cli --retranscribe <aweme_id> # 删 transcript 强制用 Gladia 重转+提取（修兜底 ASR 数据）
python -m core.service                       # 起服务
python ops/eval_gold.py <data副本> --min-extract 96        # gold 准确率评测（只读）
python ops/repair_extract.py --data <data> --spec <spec> --expect-spec-sha256 <sha> [--apply]
                                             # 单视频外科式修复（默认 dry-run；apply 需停 serve）
python ops/replay_extract_fixture.py --fixture ... --sha256 ... --expect-file ... --expect-sha256 ...
                                             # 提取回放（不调 LLM）
python ops/eval_extract_repeat.py --data <副本> --videos gold --runs N --out <dir> [--prompt <模板>]
                                             # prompt 重复评测（agy，nonce 防缓存；研发机须带 AGY_PROXY）
python ops/model_eval.py run --models "A,B"  # 新模型标准评测：拉快照→分出口跑→对比表（data/eval/runs/<ts>/report.md）
python ops/model_eval.py report <run> [<run>...] [--snapshot <dir>]   # 离线复算（不调 LLM，按当前代码）
```

- **模型评测（`ops/model_eval.py`）**：快照=生产 gold 13 条 + 检查视频 7704/7709/7712 的 transcript/extract，
  外加只读导出的 known_versions（建只含该表的 vreader.db，已学变体靠它）。gold 视频用旧 extract 的
  `known_versions_used`（与历史基线可比），检查视频用生产当前全部 known_versions。按 cliproxy `/v1/models`
  的 `owned_by` 分出口：同出口串行、出口间并行；google 出口请求间隔 30s（key 池与生产共用）。
  cliproxy 无主动限速，但上游 429/503 后凭据**冷却**、冷却期内秒回错误 → 限流类错误等 5/10/15 分钟重试；
  空返回/超时/其他错误不重试。`--out` 指向已有运行目录即续跑。基线：Hydrogen 156/167（≥156 算同档）。
  检查集真值 `tests/gold/token_bug/check.json`（可选，`batch` 段记未编号批量题）；检查视频 7704/7709/7712
  （7712 防往期回顾被提成本期成绩）。

- 真值集：`tests/gold/token_bug/gold.json`（用户人工标注 13 视频得分 + aweme_id 映射，进仓）；
  `eval_gold.py` 比较键 aweme_id×canonical×bug_id，缺格/多报/重复/冲突全计错，双口径 + 逐格 diff。
- `repair_extract.py` apply 取 flock、备份 `data/backup/repair-<id>-<ts>/`、实际决策≠预期自动恢复。
- 升级/回滚运维手册：`docs/ops-series-norm-upgrade-rollback.md`（快照清单 + 有界回滚 +
  撤销登记≠撤销批准）；上游透传补丁：`docs/skill_router-vreader-help-detail-confirm.patch`
  （验收 `ops/verify_upstream_routing.py <life-assistant-checkout>`）。

## 目录

```
core/        douyin/asr/extract/db/pipeline/service/feishu/routing/config/cli
channels/token_bug/   extract_prompt.md · models.yml · board.py
schemas/     token_bug.extract.schema.json
ops/         部署与验证脚本、launchd 模板
tests/       pytest；gold/ 真值集与合成回放 fixture 进仓，`fixtures/*.private.*`（真实转写）gitignore
```

## 迭代记录
- **2026-12-24 7722397249971440905 批量题缺变体（生产数据修复，无代码改动）**：KIMI3.2Flash 单人考核，3 条点名题
  正确归一为 `Kimi K3.2 Flash`（用户逐条 `=Kimi/3.2/Flash` 确认），但「九个基础 bug 一次性做对」展开的 9 条批量记录
  被归成无变体 `Kimi K3.2`（pending_new_version）。飞书命令都改不了：单条校正拒绝批量记录，`全部未识别=` 只收
  pending_unknown。用 `repair_extract.py` 的 `edit` 只改 9 条的 `model_variant`/`model_canonical`（不重跑 LLM、身份
  `b:<slot>` 不变）→ 转 pending → `vr确认` 批量入榜；该行 14 分（备份 `data/backup/repair-7722…-20261224-092256`）。
  **缺口未修**：批量题「版本对、变体漏」目前没有飞书命令可改（可考虑把整视频校正扩到 pending_new_version，待用户定）。
- **2026-12-23 整视频校正命令 + 7719/7722**：主播开始一句话公布多题、多模型同场，7719844487102516489（DeepSeek Flash 1214，
  9 道基础题一句话全过）12 条全部 UNKNOWN（未口播版本 + `DeepThink` 糊写），其中 8 条批量记录单条校正不收。用户定 1214 记
  `DeepSeek V4.1 Flash`（与 1017 同行合并）。新增 `vr确认 <vid> 全部未识别=…`；DeepSeek 别名补 `deepthink`/`deep think`。
  生产数据副本回放：12 条→V4.1 Flash，该行 36→49 分。7722（Opus 5.6 vs Gemini Helium）用户已用现有命令确认：Opus 5.6 新版本、
  Helium 登记为 Gemini 4 新变体；Helium K004 第 3 轮转写未念结果（只在画面），用户看视频确认未做出。
  **已上线**（`1e230cf`）：用户飞书发 `全部未识别=DeepSeek/4.1/Flash`，生产 12 条 approved/12 条 stale、journal op done，
  榜单该行 49 分第 1，与副本回放一致。
- **2026-12-21 7719 容量闸 3→5**：GPT 6.3 Astra 速通第一代史山 25 题（每级 5 道），LLM 正确输出青铜/白银/黄金各 `batch_count=5`，
  被写死的「每级 ≤3」容量闸整级丢弃（回执「batch 超容量 3 条」）。闸改 5、prompt 补第一代先验；7719 用 `repair_extract.py`
  把被丢的 15 条原样加回（不重跑 LLM，22 条/36 分）。转写里 K001/D004/D005 从未被口播（只有「最终25个全部拿下」一句），视频末尾结果图也只列
  K004/K005 一轮、基础 15 道一轮、两轮 5 道（D001~003/K002/K003）；用户定按排除法补为第 1 轮（证据用「全部拿下」原句，
  conf 0.58），再次 `repair_extract.py` 加 3 条 → 25 条/45 分，全 pending_new_version 待 `vr确认`。
- **2026-12-04 7715 Step 5.0 正式版 vs DeepSeek Flash**：「九道基础 Bug 全都一轮通过」被批量题机制正确展开为 9 条（12 分），无需改逻辑；Step 5.0（正式版，无变体）首次出现走 pending_new_version，用户 `vr确认` 登记。3 条 DeepSeek 未口播版本保持 UNKNOWN，用户校正为 V4.1 Flash。修：DeepSeek 别名补 `deep thick`（原只有无空格 `deepthick`，回执对「Deep Thick Flash」给不出候选/修正命令）。
- **2026-12-02 `vr卡片` 能力卡片 + agy 3.x Flash 退役清理**：`vr榜单` 是 49 行 × 8 列 markdown 纯文本，手机上看是一堆 `|`，
  总分随出场累加、不分难度。新增 `vr卡片`（口径见「用法」），`vr榜单`/board.md 字节不变（冻结快照新旧 `--render` 一致）。
  上游 life-assistant skill_router 加 `/card` 路由与受检送达：卡片明确失败回落分段文本，超时不回落（防重复）。
  规划 v5（review-loop 4 轮 8.72 分）在研发机本地 `docs/plans/vreader-ability-card-plan-v5.md`（gitignore）；遗留 #3
  （跨文件/DB 混读用例）实施时实测关闭：去掉 `build_ability_card` 的锁，`-k snapshot` 两例都失败。冻结快照
  `data/eval/ability-snapshot-20261202/check_ability.py` 离线核数两段前五与预期一致（注意 `validate_extract` 读已知集走
  `VREADER_DATA_DIR`，脚本已指向快照库副本；指错会少 7 个视频）。混合版本演练四种组合均符合预期（旧上游不转发 `vr卡片`；
  新上游 + 旧 vreader 得 404 文本）。WP-E：agy 只剩 Gemini 4 Neon/Carbon/Hydrogen 与 Orchestrator，`latest:gemini-*-flash-*`
  已无匹配；`.env.example` 改为生产现状（openai / gpt-6.1-terra / Gemini 4 Hydrogen），用 agy 须写显式 ID（如 `gemini-4-hydrogen-medium`）。
  当时生产未配 `VREADER_ADMIN_CHAT_ID`（只配了 `VREADER_ADMIN_SENDER_ID`），预览按 open_id 私聊发送；`service.py:107` 的磁盘不足告警
  因此从未发出。同日补配为管理员与机器人的私聊（tasks 里管理员全部 37 条均来自该会话；`.env` 备份 `.env.bak.20261202-adminchat`），
  重启后测试消息送达。**已上线**：vreader `d12990f` → 上游 skill-router `a155078`，生产 `/card` 自检返回卡片
  （7360 字节、1 段文本），视频数 44/决策 703 未变时 `/board` 重渲染 board.md 字节与部署前一致；用户飞书发 `vr卡片`
  电脑与手机渲染正常。回滚（已演练、无冲突）：上游 `git revert a155078 61b0d6f`，vreader `git revert d12990f a7a6066 e20567d 2f77935`（WP-E `4ecccbb` 保留）。
- **2026-10-10 抖音 403 修复**：web detail API 被 Argus 全量拦截（`Uifid Not Found` → 补 uifid 后
  `Signature Not Found`），10-07~10-10 间生效；`fetch_detail` 改走移动端 feed 接口（严格 id 匹配）。
  同时修 ingest 去重：terminal_failed 任务重发即重新排队（此前任何已存在 id 都拒收，与失败通知
  「可重新发链接重试」矛盾）。生产已部署，用户重发失败视频端到端成功。
- **2026-10-18 新变体无条件接受（V-M17）**：`vr确认 … =gemini/4/Argon` 被「系列 Gemini 无变体 Argon」
  拒（以往每遇新变体都要改 yml+部署）。改为人工校正可登记新变体，存 known_versions、load_series 合并。
- **2026-10-24 版本 `.0` 孪生重名 + 证据错字漏提**：`Step 5 Preview` 与 `Step 5.0 Preview`
  （以及 `Hunyuan 4`/`4.0 Preview`）在榜单上重复——`norm_version` 不去 `.0`，批量确认又登记了孪生写法；
  另有记录因 LLM 证据抄错一个字被丢弃。规划已评审定稿（研发机本地 `docs/plans/version-dot0-evidence-fuzzy-plan-v5.md`，
  该目录 gitignore）。已实施：WP-A 孪生写法按已登记写法归一（见不变量）；WP-B 单段证据近似找回（强制人工复核；
  回放 fixture 7689 因此多找回 1 条「这这/这这这」并转 pending_conflict，私有 expect 已同步）。
  生产外科修复两个视频（7699 Step 5→5.0 两条 + 补回白银 S001；7694 混元 4→4.0 三条）并撤销
  `Step|5|Preview`、`Hunyuan|4|Preview` 两条孪生登记。
- **2026-10-27 `vr帮助` 补「系列名怎么写」**：校正命令最常见的坑是系列名照抄榜面（带版本字母/空格），
  如 `Kimi K3.1 Pro` 应写 `=Kimi/3.1/Pro`（`K` 是 models.yml 的 version_letter）；写错时消息在**路由层**
  就被判成普通聊天、静默回生活助手菜单（`_CONFIRM` 参数正则不允许空格，上下游两份），所以文案只防写错、
  不治静默失败。含空格系列（Claude Opus / Mistral Large）仍不支持校正，走手改。
- **2026-11-07 批量公布题 + 正式版 + 提取模型漂移**：7704「Hy4正式版」只提 2 条且全 UNKNOWN。根因：生产
  `LLM_MODEL=gemini-3.7-flash-medium` 已从 agy 下线，每条静默落兜底 flash-lite；「正式版」被补成 4.0 Preview、
  「混源4.0正式版」被已知集破歧成 Hunyuan 3.0；「其他八道全部一轮作对」这类不念编号的批量结果无法表达
  （历史 7698 漏 7 道、7688 青铜少计 1 道）。已实施：批量题 batch_count/batch_slot、正式版 release_markers、
  跨变体 .0 写法、口播版本闸、标题版本优先破歧、提取模型与降级入 extract+回执、读超时走兜底、改用 cliproxy
  gemini-flash-latest。规划 `docs/plans/vreader-batch-bugs-release-variant-agy-model-plan-v5.md`（review-loop 4 轮）。
  回滚目标 tag `rollback-base`（旧逻辑 + 宽容 schema + batch 身份兼容，回滚不改写数据）。
- **2026-11-03 证据前缀剥离 + UNKNOWN 回执可操作化**：视频 7703544421631003904（DeepSeek V4.1 Flash
  vs GPT 6 Astra，王者 K005/钻石 D001）LLM 4 格全召回，但 2 条裸「DeepSick Flash」因版本未口播且
  4/4.1 两个已知版本并存判 UNKNOWN（用户定：**保持 UNKNOWN 不猜最新**）；GPT×王者被丢弃（LLM 自加
  `王者BUGK005` 前缀并把 `DBT6` 改成 `GBT6`，编辑距离 10>3）。已实施：证据前缀剥离（见不变量）、
  prompt 示例去前缀并明令照抄错字、回执给丢弃身份 + UNKNOWN 候选版本/可粘贴校正命令、reprocess 优先
  沿用 extract 标题（tasks.title 常为空）。规划 `docs/plans/vreader-evidence-prefix-unknown-receipt-plan-v1.md`。
- **2026-11-19 主提取模型换 Hydrogen + Gemini 三兄弟糊名**：`gemini-flash-latest` 从 11-13 起频繁 503，落到兜底
  （回执分类为 other）。gold 评测后主模型改为 `Gemini 4 Hydrogen`（156/167，和 3.8 持平）；GLM 5.3 慢、长视频返回空，未采用。
  视频 7709（Gemini 4 Argon/Carbon/Hydrogen）共 8 条全部 UNKNOWN，起因有三：Gladia 把 Gemini 糊成 Germanite 等写法、
  Carbon/Hydrogen 是新变体、LLM 改写证据丢了 1 条。修复：Gemini 加糊写别名；`hy` 不再误中 Hydrogen；raw 先命中系列别名时
  也能识别学来的变体；cliproxy 请求一律带 `x-opencode-session`。生产上用 `vr确认` 登记 Carbon/Hydrogen，再用
  `repair_extract.py` 补回 Hydrogen×D001。待办：把模型评测做成标准流程（见 memory `model-eval-procedure-handoff`）。
- **2026-11-20 模型评测标准化 + 主模型换 gpt-6.1-terra**：新增 `ops/model_eval.py`（快照/分出口并行跑/离线复算/对比表），
  检查视频 7704/7709 由用户人工标注进 `tests/gold/token_bug/check.json`。查明 cliproxy 无主动限速但上游 429/503 后
  凭据冷却、冷却期内秒回错误，评测据此等待重试。实测 `gpt-6.1-terra` 156/167 = Hydrogen，且快 7～8 倍、无 Gemini 免费 key 503 问题
  → 生产主模型改 terra、兜底只留 Hydrogen（`.env` 备份 `.env.bak.20261120-terra`）。已知问题未修：7709 里 Hydrogen 的记录
  会被归成不带变体的 `Gemini 4` 或 UNKNOWN（各模型都有，归一代码问题，非模型问题）。
- **2026-11-26 往期回顾被提成本期成绩**：7712（GLM5.4 单人考核）多提 2 条 GLM-5.3：博主拿三个月前的 5.3 成绩对比
  （「之前5.3是无论如何也没能把它做对过的」），其中 K005 conf 0.98 + 已知版本 → auto_ok 上榜（5.3 王者格多一次尝试），
  另一条 pending 会被批量确认带上榜；回执的「疑似漏提 5.3×D001」「5.3 基础题 1/9」都是它引起的。已实施：prompt 明令往期成绩
  不出记录；代码加「疑似历史回顾闸」`pending_suspect`（见不变量；生产 455 条历史记录离线回放只命中 7712 与 7674——后者标题
  Opus4.8、口播 OPUS5）；7712 进检查集。terra 评测 gold 153/167（7661 的 GPT 5.6 Sol 变体输出时有时无，同 prompt 重跑 9/9，
  属模型波动）、检查集 27/29（7712 11/11）。生产用 `repair_extract.py` 删 7712 的两条 5.3。

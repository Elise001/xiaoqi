# 维护说明

## 启动链路

`RUN_XIAOQI.cmd` → `xiaoqi_launcher.py` → `xiaoqi_guardian.py` → `xiaoqi_bot.py --send`。

- **启动器**加载 `private/secrets.json`、`private/runtime_paths.json`，设好语音相关环境变量和 `NO_PROXY`（国内接口不走本机代理）。`--check` / `--status` / `--brain` / `--songs` 是离线或面板入口，不启动机器人。
- **守护**只在异常退出时重启，按最近一小时的崩溃次数退避（15 秒起翻倍，最长 10 分钟），崩溃时把退出码和最后 20 行输出写进 `xiaoqi_guardian.log`。机器人以退出码 75 退出表示单实例锁被占（多半是上次没杀干净的进程），守护等 60 秒再试。守护把自己放进 Windows 作业对象，守护被结束时机器人跟着结束。存在 `STOP_XIAOQI` 时不启动。
- **机器人**先拿单实例锁、核对登录的微信号与 `config.json` 一致，再写心跳起点；启动时作废过时任务，180 秒内的任务和消息照常处理；停机期间 2 小时内冲她说的话（最多 100 条）补进记忆。

主循环每轮：刷新会话列表 → 收消息路由（`xiaoqi_inbox`）→ 收/派模型任务（`xiaoqi_generate`）→ 发一条待发回复（`xiaoqi_send`）→ 定时与主动任务（`xiaoqi_schedule`）。微信 GUI 只在主线程里操作；模型调用、识图、学习、长期记忆整理、心的每分钟 tick 都在后台线程。导入任何模块都不会连接微信或调用模型。

语音解码和识别在独立工作线程运行，同一会话等转写完成后推进游标，其余会话照常扫描。提醒使用固定事件键直接写入待发送队列，写入完成后才提交领取状态。旧版已领取的提醒保留原状态。

运行中的自检：每 45 秒往 `xiaoqi_runtime.db` 的 `health` 表写心跳；醒着时 45 分钟没有新消息，看门狗检查微信窗口和数据库，异常就重新绑定。主动私聊和群里冒泡的启动宽限按连续在线时间算，“过会儿再看”的推迟时间存进 `snooze` 表，重启不丢。

重启和停止用 `scripts/restart.py`（写 `STOP_XIAOQI` 等最多 90 秒优雅退出，超时结束进程树，再新开控制台跑 `RUN_XIAOQI.cmd`；`--stop` 只停，`--dry-run` 只列进程）。开机自启是计划任务 `XiaoqiAutostart`（登录后 1 分钟、每天 08:33）调 `tools_scripts/autostart.py`，依次拉起微信、点“进入微信”、机器人和记忆面板，已在跑的不动，有 `STOP_XIAOQI` 时不启动机器人。

## 模块职责

入口与运行：

| 模块 | 职责 |
|---|---|
| `xiaoqi_launcher.py` | 加载本机配置与环境变量，选择入口；`bot_processes()` / `open_console()` 供重启和自启脚本共用 |
| `xiaoqi_guardian.py` | 守护：异常退出退避重启、单实例冲突等待、作业对象、按天日志 |
| `xiaoqi_bot.py` | 入口与主循环，持有一次运行的共享状态（连接、会话表、开关） |
| `xiaoqi_inbox.py` | 读新消息、拆群前缀和引用、拦截管理/状态/点歌指令、收图和表情、防抖合流后决定回不回并入队 |
| `xiaoqi_owner.py` | 本人管理指令：暂停/恢复/状态/停止、情感、心情/性格/心事/口癖/说法、语音点歌开关；不经模型、不进队列 |
| `xiaoqi_generate.py` | 把排队任务交给线程池里的模型，收结果，失败按退避重试 |
| `xiaoqi_send.py` | 主线程发送：过时与许可检查、分条、按节奏发出、回读确认后记账 |
| `xiaoqi_schedule.py` | 提醒、早报、每日新闻、主动私聊、群里冒泡，以及刷热榜/自学/视频/点歌的后台轮询 |
| `xiaoqi_health.py` | 心跳、连续在线起点、snooze、微信会话库故障记录与恢复报告（只发给老大） |
| `xiaoqi_check.py` | 离线检查：源码解析、模块导入、依赖和配置 |
| `xiaoqi_common.py` | 路径、消息键、作息判断、模型参数 |
| `xiaoqi_wechat_db.py` | 保存已核对账号的微信数据库连接，供记忆、联系人和媒体模块共用 |
| `xiaoqi_settings.py` | 配置读取、发送许可名单、暂停状态 |
| `xiaoqi_queue.py` | 回复队列表结构、入队去重、消息与任务的新鲜度 |
| `xiaoqi_messages.py` | 文本、媒体、@、新闻命令分类 |
| `xiaoqi_debounce.py` | 按（会话，发送人）防抖合流；被 @ 时撤掉同群插话；空 @ 往前追溯语境 |
| `xiaoqi_status.py` | “大肥鱼出列”状态卡；本人的语音、点歌开关 |

收发与界面：

| 模块 | 职责 |
|---|---|
| `xiaoqi_transport.py` | 联系人唯一映射、GUI 绑定、发送与数据库回读确认；发完 8 秒还原被最小化的窗口 |
| `xiaoqi_mention.py` | @ 人：名字 → 唯一成员 wxid → 选择器唯一筛选词，发送后按 at_list 核对；重名拒绝 |
| `xiaoqi_rhythm.py` | 回不回、隔多久回、要不要拍一下 |
| `xiaoqi_engagement.py` | 群聊接话窗口：被叫出来后同一人 4 分钟内免 @ 续聊 |
| `xiaoqi_style.py` | 回复出门前处理：去“老大”呼语、小表情换真实表情包、按 `heart.budget()` 配图、剥掉心情标签交给心 |

人设、记忆与关系：

| 模块 | 职责 |
|---|---|
| `xiaoqi_identity.py` | 当前登录账号昵称、称呼解析、人设文件加载 |
| `xiaoqi_replies.py` | 组合人设、身份、记忆、心的注入块和工具结果，调模型生成回复 |
| `xiaoqi_memory.py` | 聊天原文（turns）与全文索引、确认记忆版本、事实更正、语音记忆确认；追问她先前立场时补充本会话近 3 天的本人表态；对接长期记忆 |
| `xiaoqi_brain/` | 长期记忆：`engine` 写入与五路检索、`store` 单库存储、`governance` 衰减归档合并冲突、`models` 向量与提炼、`dashboard` 面板（端口 5678）、`evaluate` 检索评估、`rebuild` 从原文重建 |
| `xiaoqi_privacy.py` | 每人的记忆开关、主动私聊许可与候选（数据在 `xiaoqi_emotion_data/`，目录名是历史遗留） |
| `xiaoqi_social_graph.py` | 群里谁是谁：名字解析与缓存、人物别名唯一来源 `people()` / `who_is()`、@ 频控 |
| `xiaoqi_proactive.py` | 什么时候想冒泡或主动私聊、凑素材；不发消息 |

性格情感（`xiaoqi_heart/`，设计见 [性格情感培养设计](性格情感培养_设计.md)）：

| 模块 | 职责 |
|---|---|
| `__init__.py` | 注册表与公开接口：`observe` / `context` / `budget` / `strip_tag` / `feel` / `record_reply`；后台线程每分钟调各模块 `tick` |
| `appraise.py` | 入站消息 → 至多一个快情绪标签（13 个），零模型调用 |
| `mood.py` | 快情绪（强度、原因、来源会话、到期）+ 慢心情 PAD 按半衰期回基线 |
| `relation.py` | 每人一行：亲近、信任、玩笑容忍、称呼、惦记；冷落检测 |
| `body.py` | 【今天的你】：回了几句、token、被纠正几次 |
| `selfnotes.py` | 【心事】笔记，按可见范围注入，每次改动存版本 |
| `traits.py` | 8 项性格特质的周汇总、24 小时待生效、回归基线、版本回滚 |
| `reflect.py` | 每晚 02:30 反思一次（先备份，留 7 份），周日 02:40 汇总特质投票 |
| `expressions.py` | 从群聊学“情境 → 说法”，热梗冷却 |
| `catchphrase.py` | 口癖刹车：全局高频说法和本会话最近反复说的片段只作提示；眼前话题需要时仍可说 |
| `store.py` | `heart.sqlite3` 表结构与特质基线 |

学习、检索与媒体：

| 模块 | 职责 |
|---|---|
| `xiaoqi_learning/` | `core` 学习库与设置、视觉额度、问模型要 JSON、token 记账；`knowledge` 联网学习笔记、空闲学习、热梗库；`expressions` 表情看图、收藏、按语境挑图；`tools` 聊天工具定义与调用循环 |
| `xiaoqi_tools.py` | 提醒、搜索入口与额度、可选音频转写 |
| `xiaoqi_websearch.py` | 查询清洗、相关性打分、DeepSeek 官方搜索、`logs/search_trace.jsonl`（超 1MB 裁剪） |
| `xiaoqi_browse.py` | 六家公开热榜并发抓取，挑几条写她的看法；全失败时 5 分钟起翻倍重试 |
| `xiaoqi_tieba.py` | 借本机 Edge 登录态读贴吧帖子（`private/secrets.json` 里 `XIAOQI_TIEBA_STUDY` 设为 `on` 才开） |
| `xiaoqi_social.py` | 从微信卡片/引用消息里抽公开链接与标题 |
| `xiaoqi_sharelink.py` | B站/抖音/微博/小红书分享链接：解析标题和直链，截几帧给视觉模型 |
| `xiaoqi_media.py` | 百炼识图（图片/动图/视频抽帧）、天气、新闻；识别结果按 md5 复用，缓存按天清理 |
| `xiaoqi_media_context.py` | 回复要带的视觉上下文：引用的图/表情/链接、新发的图、发图人最近一张图 |
| `xiaoqi_media_gen.py` | 通义万相画图、改图（视频功能 11-01 已删，有人要视频回一句不做） |

语音与点歌（见 [AUDIO.md](AUDIO.md)）：

| 模块 | 职责 |
|---|---|
| `xiaoqi_voice.py` | 单条语音：常驻 TTS 进程合成、在机器人进程内发送、回读确认 |
| `xiaoqi_voice_generate.py` | TTS 工作进程（faster-qwen3-tts），在语音环境里运行 |
| `xiaoqi_voice_sender.py` | 按住右 Alt 把 WAV 放进虚拟声卡录成语音，复用已绑定的 GUI |
| `xiaoqi_voice_input.py` / `xiaoqi_asr.py` | 微信语音提取、解码，以及在语音环境里跑的识别进程 |
| `xiaoqi_autosong_v1/` | 点歌指令、曲库、取音源、人声分离与转换调度 |
| `xiaoqi_singing/xiaoqi_songstudio/song_core.py` | Seed-VC 转换核心 |

脚本：`scripts/restart.py`（重启/停止）、`scripts/at_alias.py`（维护 `private/aliases.json`）、`scripts/clean_databases.py`（清理聊天/长期记忆孤儿索引、截断 WAL、清过期事件、VACUUM；运行前要关闭机器人和记忆面板）、`tools_scripts/autostart.py`（开机自启）。

## 数据位置

每类数据只有一个来源，其他模块只读或经它的接口写。

| 数据 | 位置 | 负责模块 |
|---|---|---|
| 聊天原文（含语音转写、图片描述） | `xiaoqi5_memory.sqlite3` 的 `turns`，全文索引 `turn_search` | `xiaoqi_memory` |
| 确认记忆及版本链 | 同库 `memory_vault`（`active=1` 为当前版本），语音待确认在 `pending_memory` | `xiaoqi_memory` |
| 长期事实、经历、日记、道理、人物图谱、每日统计 | `xiaoqi_brain/brain.db` | `xiaoqi_brain` |
| 情绪、关系、特质、心事、学来的说法、口癖 | `xiaoqi_heart/heart.sqlite3`，备份在 `xiaoqi_heart/backups/` | `xiaoqi_heart` |
| 人物别名 | `xiaoqi_social_graph._KNOWN_PROFILES` + `private/aliases.json` | `xiaoqi_social_graph.people()` / `who_is()` |
| 名字缓存、@ 频控 | `xiaoqi_social_graph.sqlite3` | `xiaoqi_social_graph` |
| 每人记忆开关、主动私聊许可 | `xiaoqi_emotion_data/emotion.sqlite3`（`profiles`） | `xiaoqi_privacy` |
| 回复队列、每个会话读到哪条（停机补记从这里接上）、群活动计数、识图结果复用 | `xiaoqi_v33_queue.sqlite3`（`jobs`、`cursors`、`group_activity`、`media_vision`） | `xiaoqi_queue` |
| 心跳、snooze、会话库故障记录 | `xiaoqi_runtime.db` | `xiaoqi_health` |
| 知识笔记、热梗、表情索引 | `xiaoqi_learning.sqlite3`，表情图片在 `expressions/` | `xiaoqi_learning` |
| 热榜与她的看法 | `xiaoqi_browse.sqlite3` | `xiaoqi_browse` |
| 提醒、搜索记录 | `xiaoqi7_tasks.sqlite3` | `xiaoqi_tools` |
| 画图任务 | `xiaoqi_media_tasks.sqlite3`，文件在 `xiaoqi4_media_cache/`（7 天清理） | `xiaoqi_media_gen` |
| 点歌曲库 | `xiaoqi_autosong_v1/catalog.sqlite3`，分离缓存 30 天清理 | `xiaoqi_autosong_v1` |
| 日志 | `logs/bot_YYYYMMDD.log`（14 天）、`xiaoqi_guardian.log`、`logs/search_trace.jsonl` | 守护、检索 |

文件名是现有数据接口的一部分，不要改名。SQLite 统一用 WAL，多条写放进一个事务一次提交。

## 修改方法

- 语气和性格：优先编辑 `大肥鱼人设.md`；身份名称来自微信账号信息。情绪规则改 `xiaoqi_heart/appraise.py`，特质基线和范围改 `xiaoqi_heart/store.py` 的 `TRAITS`。
- 收消息与路由：`xiaoqi_inbox.py`；发送、分条与送达记账：`xiaoqi_send.py` 和 `xiaoqi_transport.py`；模型上下文：`xiaoqi_replies.py`。
- 心的新能力：在 `xiaoqi_heart/` 加模块并登记到 `__init__.py` 的 `MODULES` / `TICKERS`，模块提供 `lines(ctx)`、`on_observe`、`on_reply`、`tick` 中需要的几个。
- 新增人物外号：`scripts/at_alias.py --add wxid 外号`，改后重启。
- 长期记忆检索权重和门槛：`xiaoqi_brain/settings.json`，改完跑 `python -m xiaoqi_brain.evaluate` 对比。
- 新增模块先写离线测试，再接入主循环。

队列记录发送中断或无法确认送达时，状态为 `uncertain`，不自动重发，人工核对实际聊天记录后处理；明确只送达一部分时记为 partial，只把已确认的内容写入聊天记录。附件须与本会话成功生成的作品记录相符。测试应验证目标账号、唯一联系人、目标输入框和目标数据库回执。

## 验证边界

`--check` 做本地静态解析、模块导入、依赖和配置检查。单元与集成测试使用模拟微信、模拟模型和临时 SQLite，测试替换数据库时长期记忆自动关闭，不会写进真实记忆。心的测试要用 `patch.object(heart, "_start_worker", lambda: None)` 挡住后台线程。真实微信版本适配及 API 可用性在正常启动后的实际交互中验证。

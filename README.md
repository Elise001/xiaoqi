# 小鲸鱼微信机器人

本项目在 Windows 本地运行，通过 `wechatauto-replica` 读取微信消息，并以目标账号校验、界面输入框校验及数据库回读确认完成发送。聊天身份取当前登录微信昵称；人设、记忆、性格情感、识图、主动聊天、提醒、热榜和可选语音由独立模块负责。

## 快速开始（拉取后即可使用）

1. 准备 Windows 桌面环境、已登录的电脑版微信 4.x、Python **3.11 x64** 和 DeepSeek API Key（识图/生图/长期记忆向量另需百炼 `DASHSCOPE_API_KEY`）。
2. 双击 `INIT.cmd`（会自动创建 `.venv`、安装 `requirements.txt`、生成默认配置并探测本机微信账号），或在命令行运行：

```powershell
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe xiaoqi_launcher.py --init
```

3. 确认 `config.json`（`db_account`、`approved_account_wxid`、`owner_wxid`）与 `private/secrets.json`（`DEEPSEEK_API_KEY`）填写完整后，双击 `CHECK.cmd` 检查通过，即可双击 `RUN_XIAOQI.cmd` 启动。

## 本机入口

| 操作 | 方法 |
|---|---|
| 初始化 | 双击 `INIT.cmd`（建 `.venv`、装依赖、生成模板配置并探测微信账号） |
| 启动 | 双击 `RUN_XIAOQI.cmd`（桌面“启动小鲸鱼.bat”也走这里） |
| 重启 | `.venv\Scripts\python.exe scripts\restart.py`：写 `STOP_XIAOQI` 等机器人收尾退出（最多 90 秒），再结束整棵进程树、新开控制台跑 `RUN_XIAOQI.cmd` |
| 只停 | `scripts\restart.py --stop`；`--dry-run` 只列出会结束哪些进程 |
| 开机自启 | 计划任务 `XiaoqiAutostart`（登录后 1 分钟、每天 08:33 各跑一次）用 `pythonw` 调 `tools_scripts/autostart.py`：启动微信、点“进入微信”、拉起机器人和记忆面板；已在跑的不动，日志在 `tools_scripts/autostart.log` |
| 检查 | 双击 `CHECK.cmd`，只做离线检查，不连微信 |
| 记忆面板 | 双击 `MANAGE_MEMORY.cmd`，打开 http://127.0.0.1:5678 |
| 暂停 / 恢复 | 本人私聊发“暂停”/“恢复”；桌面“暂停小鲸鱼.bat”“恢复小鲸鱼.bat”写 `xiaoqi_owner_control.json`，效果相同 |
| 停止 | 运行窗口按 Ctrl+C，或本人私聊发“停止运行” |

存在 `STOP_XIAOQI` 文件时，守护和开机自启都不会拉起机器人。`restart.py` 重启时会自动删掉它；`--stop` 会保留它，下次启动前要删掉，或者直接用 `restart.py` 启动。

守护只在异常退出时重启，按最近一小时的崩溃次数退避（15 秒起翻倍，最长 10 分钟）。机器人日志按天写在 `logs/bot_YYYYMMDD.log`，保留 14 天。

## 环境与依赖

Windows 交互式桌面、Python **3.11 x64**、已登录的电脑版微信、DeepSeek API Key；识图、生图和长期记忆的向量另需百炼 API Key。微信版本适配以安装的 `wechatauto-replica` 为准。

本机使用 `.venv`。重新建立环境时运行：

```powershell
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe xiaoqi_launcher.py --init
.venv\Scripts\python.exe xiaoqi_launcher.py --check
```

`requirements.txt` 列出机器人主环境的直接依赖（固定版本），`requirements-dev.txt` 是 ruff 和 vulture。语音识别、语音合成和点歌用独立环境，见 [可选音频能力](docs/AUDIO.md)。

## 配置

| 文件 | 用途 |
|---|---|
| `config.json` | 微信数据库账号、允许登录的账号、本人 wxid（管理指令只认这一个）、聊天模型 |
| `private/secrets.json` | 本机 API Key 和识图模型；进程环境变量优先 |
| `private/runtime_paths.json` | 可选语音环境、音色档案和虚拟声卡 |
| `private/aliases.json` | 人物外号表，`wxid → [外号, ...]`；用 `scripts/at_alias.py` 维护，改后重启生效 |
| `大肥鱼人设.md` | 性格和说话方式；`{nickname}` 替换为当前微信昵称 |
| `xiaoqi_final_settings.json` | 群聊、私聊、主动发言、画图与发送总开关，作息时段 |
| `xiaoqi_queue_settings.json` | 队列并发、重试、群聊节奏与话题调度 |
| `xiaoqi_proactive_settings.json` | 群里冒泡、主动私聊的门槛与上限 |
| `xiaoqi_v4_send_allowlist.json` | 发送目标的微信 ID 许可名单 |
| `xiaoqi_learning_settings.json` | 联网学习模型与空闲学习间隔 |
| `xiaoqi_vision_settings.json` | 可选：识图每日额度、媒体缓存天数；没有这个文件就用代码默认值 |
| `xiaoqi_browse_settings.json` | 刷热榜间隔 |
| `xiaoqi_emotion_data/settings.json` | 每人记忆开关、主动私聊许可与每日上限 |
| `xiaoqi_heart/settings.json` | 性格情感总开关 `enabled`、回复尾心情标签 `tag` |
| `xiaoqi_brain/settings.json` | 长期记忆检索权重、门槛与各项开关 |
| `xiaoqi_autosong_v1/autosong.json` | 点歌开关、转换环境与唱歌参考音色 |

新环境可参考 `config.example.json`、`private/secrets.example.json` 和 `private/runtime_paths.example.json`。API Key 只在私有文件或环境变量中填写；相关文件已列入 `.gitignore`。

本机作息为北京时间每天 01:30–08:40 休息，期间停止日常回复、主动发言与自主学习。免打扰起止时间相同表示全天开放，也可跨午夜配置。

## 记忆与群聊参与

每类数据只有一个来源：聊天原文在 `xiaoqi5_memory.sqlite3` 的 `turns` 表；明确保存的记忆在同库 `memory_vault`（带版本）；自动整理出的长期事实、经历和人物关系在 `xiaoqi_brain/brain.db`；情绪与关系在 `xiaoqi_heart/heart.sqlite3`。详见 [维护说明](docs/MAINTENANCE.md)。

| 私聊命令 | 用途 |
|---|---|
| `记住：工作地点：上海` | 保存确认记忆 |
| `记忆 更新 工作地点：杭州` | 更新同一事实 |
| `记忆 查看` / `记忆 查找 工作地点` | 查看当前记忆及编号 |
| `记忆 修改 12：新内容` | 按编号修改记忆 |
| `记忆 历史 12` | 查看这条记忆的历次版本 |
| `记忆 删除 12` | 删除该条记忆及历史版本 |
| `别记住我` / `恢复记忆` / `清除我的记忆` | 关闭、恢复或清除对自己的记忆 |
| `可以主动找我` / `不要主动找我` | 是否允许她主动私聊 |

已有确认记忆也可通过明确自述更新，例如保存“我喜欢喝咖啡”后说“我现在不喜欢喝咖啡了”。通过微信语音提出的记忆更新会显示转写内容，需在 10 分钟内用文字回复 `确认记忆`。

群聊由模型结合上下文决定是否接话。@ 消息直接进入回复流程；被叫出来后同一人 4 分钟内免 @ 续聊；其他聊天按群聊节奏进入观察，模型可以发言，也可以安静。机器人停着的时候冲她说的话（2 小时内），重启后补进记忆。

回复按模型写的行分条发送：一行就是一个气泡，闲聊里的“短句，短句”会拆开，正事（长回答、链接、列条目）不拆，条间间隔按字数算。

## 性格情感

`xiaoqi_heart/` 让她有会变的情绪和性格，设计见 [性格情感培养设计](docs/性格情感培养_设计.md)。

- **情绪**：快情绪 13 个标签（开心、委屈、得意、吃醋等，另有默认的平静和精力低时显示的犯困；带强度 1–3 和到期时间），加按半衰期回落的慢心情（愉悦、精力、掌控）。情绪由规则评估入站消息，以及模型在回复末尾写的 `[[心情:标签强度]]`（程序剥掉，不会发出去）。
- **关系**：每人一行，记亲近、信任、玩笑容忍、老梗和惦记。琴酒亲近基线 85、不低于 70，其他人从 20 开始慢慢长。
- **自我认知**：【今天的你】（今天回了几句、用了多少 token、被纠正几次）和【心事】笔记。
- **性格特质**：傲娇、黏人、毒舌、话痨、自嘲、好奇、贪吃、情感觉察 8 项。只由夜间反思的证据推动：每周每项最多 ±3，离基线不超过 10，变更先挂 24 小时可否决，每次变更有版本可回滚。
- **夜间反思**：每晚 02:30 一次，先备份 `heart.sqlite3`（留 7 份，在 `xiaoqi_heart/backups/`）。
- **表达**：从群友聊天学“什么情境用什么说法”（只读群聊，不读私聊），自己老说的口癖会被提醒换说法，热梗有冷却；气泡数、每条字数、配图概率和打字节奏随情绪变化。

琴酒本人的指令（私聊直接发，群里要 @ 她或叫她名字；群里查看时不显示私聊来源的内容）：

| 指令 | 作用 |
|---|---|
| `心情` | 当前情绪、PAD 和今天的数据 |
| `心情 设 委屈 2` / `心情 清` | 手动设情绪 / 清回平静 |
| `性格` | 8 项特质的当前值、基线、范围和待生效变更 |
| `性格 调 毒舌 +5`（或 `=50`，加 `强制` 可越出范围） | 直接改一项 |
| `性格 锁 黏人` / `性格 解锁 黏人` | 锁住后自动变更不再动它 |
| `性格 批准` / `性格 拒绝` | 处理挂着的待生效变更 |
| `性格 记录` / `性格 回滚 [版本]` / `性格 重置` | 看变更记录、回滚、全部回基线 |
| `心事` | 列出心事笔记 |
| `心事 加 在意 内容` / `心事 加公开 在意 内容` | 加一条（节为 在意/发现/感情/想要；加公开的群里也能看到） |
| `心事 删 编号` / `心事 版本` / `心事 回滚 版本` / `心事 清空` | 删除、看版本、回滚、清空 |
| `口癖` / `口癖 禁 片段 [天数]` / `口癖 解禁 片段` | 看她近 7 天的口癖统计，手动禁用或解禁 |
| `说法` / `说法 删 编号` | 看从群友那学来的说法（群里只看本群的），删掉不想要的 |
| `情感 状态` / `情感 开启` / `情感 关闭` | 关闭后心情和关系照常记录，只是不再写进回复（改 `xiaoqi_heart/settings.json`） |
| `情感 好感度 微信ID` / `情感 记忆 微信ID` | 查某人的资料和长期事实；`情感 帮助` 列出全部 |

其他本人指令：`暂停` / `恢复` / `状态` / `停止运行`、`开语音` / `关语音`、`开点歌` / `关点歌`。任何人喊“大肥鱼出列”可看一张只含公开信息的状态卡。

## 人设与自主学习

人设集中在 `大肥鱼人设.md`。微信昵称是小鲸鱼，大肥鱼、鲸鱼娘、大鲸鱼也是她的称呼，均用于自我认知和点名识别。

聊天中，模型可以自行查公开资料、回忆往事、挑选收藏的表情。空闲时自己选主题学习，笔记保留日期和来源；她还会刷微博、抖音、B站、知乎、贴吧、百度的公开热榜，挑几条记一句自己的看法，用作冒泡和接话素材。遇到图片时判断它是否值得收藏为表情，经去重后保存。真人照片、聊天记录和文档作为私人资料处理。

联网学习使用百炼 `qwen-plus`，检索走 DeepSeek 官方搜索，会消耗模型及搜索额度。空闲学习默认每 6 小时一次，原生动画表情的识图额度默认每天 24 次。详见 [人设与学习说明](docs/PERSONA_AND_LEARNING.md)。

## 维护

```powershell
.venv\Scripts\python.exe xiaoqi_launcher.py --status          # 离线显示运行配置和近两周任务统计
.venv\Scripts\python.exe -m unittest discover -s tests -v     # 全部测试（模拟微信与模型）
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m ruff check .
.venv\Scripts\python.exe -m ruff format --check .
.venv\Scripts\python.exe scripts\at_alias.py                  # 预览群成员备注；--write 写入外号表，--add wxid 外号 手动加
.venv\Scripts\python.exe -m xiaoqi_brain.evaluate             # 长期记忆检索评估
.venv\Scripts\python.exe -m xiaoqi_brain.rebuild              # 从聊天原文重建长期记忆（会清空 brain.db）
.venv\Scripts\python.exe scripts\clean_databases.py           # 截断 WAL、清过期事件、VACUUM
```

模块职责、数据位置和修改方法见 [维护说明](docs/MAINTENANCE.md)，变更历史见 [CHANGELOG](CHANGELOG.md)。

原作者信息见 [AUTHOR.md](AUTHOR.md)，许可状态见 [原始许可说明](docs/OPEN_SOURCE_LICENSE.md)。

# 本地语音与点歌

语音识别、说话合成和点歌都是可选能力，各自跑在 `../speech/` 下的独立环境里，机器人进程只通过子进程调用它们。

## 组成

| 用途 | 环境 | 模型 |
| --- | --- | --- |
| 语音识别 | `../speech/.venv`（Python 3.11） | `models/faster-whisper-small`，CPU INT8 |
| 说话合成 | `../speech/.venv_fastqwen`（faster-qwen3-tts，需要 CUDA） | `models/Qwen3-TTS-12Hz-1.7B-Base` |
| 设计新音色（只在造音色时用） | `../speech/.venv_qwen3tts`（qwen-tts） | `models/Qwen3-TTS-12Hz-1.7B-VoiceDesign` |
| 点歌人声分离 | `../speech/.venv_sep`（pymss，MIT） | `models/pymss/`：BS-RoFormer 人声/伴奏、Mel-Band RoFormer 主唱/和声与去混响 |
| 点歌音色转换 | `../speech/.venv_seedvc` + `../speech/seed-vc`（GPL-3.0） | Seed-VC 44k 音高条件模型，零样本，参考片段取 `autosong.json` 的 `reference` |

Qwen3-TTS 权重与代码为 Apache-2.0，faster-qwen3-tts 为 MIT。

pymss 源码没装进 `.venv_sep`，放在 `xiaoqi_singing/rvc_train/Retrieval-based-Voice-Conversion-WebUI-main/tools/`（`pymss/`、`pymss_core/`），分离子进程把这个目录加进 `sys.path`。RVC WebUI 的其余部分和 RVC 备选引擎已删除。

代码分工：

| 文件 | 职责 |
| --- | --- |
| `xiaoqi_voice.py` | 语音文字清洗、常驻合成进程、显卡互斥、在机器人进程里发送、回读确认 |
| `xiaoqi_voice_generate.py` | 合成工作进程，在 `.venv_fastqwen` 里运行；`--serve` 常驻，`--check` 只加载模型 |
| `xiaoqi_voice_sender.py` | 打开目标会话、核对会话名、按住右 Alt 把 WAV 放进虚拟声卡录成语音 |
| `xiaoqi_voice_input.py` / `xiaoqi_asr.py` | 从微信媒体库取 SILK 语音、用 pilk 解码，再在 `../speech/.venv` 里识别 |
| `xiaoqi_autosong_v1/` | `xiaoqi_song_hook` 认指令和发送；`song_engine` 曲库、解析、制作调度；`song_fetch` 取音源；`separator` 分离与混音；`conversion_worker` 制作子进程入口；`music_app` 曲库窗口 |
| `xiaoqi_singing/xiaoqi_songstudio/song_core.py` | 起 Seed-VC 子进程转音色，结果写在 `outputs/<任务>/`，混音后删掉 |

## 音色档案

说话音色是一个目录 `private/voices/<名字>/`（gitignored）：

- `reference.wav`：用 VoiceDesign 按文字描述生成的原创参考片段，不来自任何真人或已有角色。
- `voice.json`：`model`、`python`、`reference_text`（参考片段原文，必填）、`language`（默认 Chinese）、`temperature`（默认 0.8）、`min_similarity`（默认 0.975），以及设计时的描述和种子。相对路径按档案目录解析。

每句都用同一个参考片段做克隆。采样偶尔会跑成别的嗓音，所以每句合成后用模型的说话人编码器和参考片段比相似度，低于 `min_similarity` 就重来，最多 3 次取最像的一条。

换音色只改 `private/runtime_paths.json` 的 `voice_profile`（启动器映射成 `XIAOQI_VOICE_PROFILE`）；没配就不发语音。唱歌的参考片段单独在 `autosong.json` 的 `reference` 里配。

## 语音回复

只在对方明确要语音时才发（私聊、群里 @ 她或她接话时，由 `xiaoqi_messages.wants_voice` 判断）；主动冒泡和主动私聊不发语音，也不会随机发语音。

发之前要同时满足：没有 `STOP_XIAOQI`；没有 `MUTE_VOICE_XIAOQI`（本人发“关语音”时写入，“开语音”删除）；`XIAOQI_VOICE_ENABLE`、`XIAOQI_VOICE_SCOPE`、`XIAOQI_VOICE_TARGETS` 允许这个会话；音色档案和合成 Python 存在；虚拟声卡能匹配上；距上一条语音超过 3 秒。

流程：

1. 文字清洗：去掉表情标签、括号旁白和 Markdown 符号，有引号台词就只念台词，数字、百分号、OK/AI 等转成口语，最多 150 字。
2. 合成：常驻子进程第一次用时启动并加载模型（约 15～20 秒），之后一句 2～3 秒；空闲 5 分钟自动退出，释放约 4.5 GB 显存。进程中途退出会重启一次再试。日志在系统临时目录 `xiaoqi_tts_worker.log`，超过 2 MB 从头写。
3. 显卡互斥：显卡只有 8 GB，点歌做分离和转换时先关掉常驻合成进程；这期间要语音会直接判“没发出去”。
4. 发送：在机器人进程里复用已绑定的微信窗口，打开会话、核对会话名，按住右 Alt 播放 WAV（重采样到 48 kHz，限 0.5～56 秒）。
5. 回读：15 秒内在微信数据库里找到一条自己发的新语音才记为已发。

按录音键之前出的错（合成失败、超时、显卡被占、会话对不上）改发文字；按下之后出错，或者回读不到，记为 `uncertain`，不重发。

## 语音识别

`voice_input_private` / `voice_input_group` 打开私聊、群聊的语音识别（启动器映射成 `XIAOQI8_VOICE_PRIVATE` / `XIAOQI8_VOICE_GROUP`）。识别结果以 `[语音] ...` 写进聊天原文，长期记忆能看到；用语音提出的记忆修改要用文字确认（见 README）。

## 配置

路径保存在 `private/runtime_paths.json`，字段样例见 `private/runtime_paths.example.json`：

| 字段 | 环境变量 | 说明 |
| --- | --- | --- |
| `voice_profile` | `XIAOQI_VOICE_PROFILE` | 音色档案目录 |
| `asr_python` / `asr_model` | `XIAOQI_ASR_PYTHON` / `XIAOQI_ASR_MODEL` | 识别用的 Python 和 faster-whisper 模型目录 |
| `voice_output_device` | `XIAOQI_VOICE_OUTPUT_DEVICE` | 虚拟声卡播放设备名的一部分，默认 `CABLE Input`，优先匹配 WASAPI 设备 |
| `voice_input_private` / `voice_input_group` | `XIAOQI8_VOICE_PRIVATE` / `XIAOQI8_VOICE_GROUP` | 私聊、群聊语音识别开关 |
| `voice_enable` / `voice_scope` / `voice_targets` | `XIAOQI_VOICE_ENABLE` / `XIAOQI_VOICE_SCOPE` / `XIAOQI_VOICE_TARGETS` | 语音回复总开关（默认 1）、范围（默认 `all`；`all` 或 `group` 时群里也发，其他值只在私聊发）、允许的会话名（`|` 分隔，默认 `*`） |

已经设置的进程环境变量优先于这个文件。

## 环境复查

在 `../speech/` 双击 `CHECK_ENV.cmd`：对 `.venv`、`.venv_fastqwen`、`.venv_sep` 跑 `pip check`，再加载识别模型和 `XIAOQI_VOICE_PROFILE` 指向的音色档案的合成模型（这个环境变量要先设好，脚本不读 `runtime_paths.json`）。Seed-VC 环境不在检查范围内，要制作新歌时才会暴露问题。

## 点歌

```powershell
.venv\Scripts\python.exe xiaoqi_launcher.py --songs
```

打开本地曲库窗口：添加音源 WAV（整首，入库后待转换）、转换选中、试听，以及“启用微信点歌”开关（即 `autosong.json` 的 `wechat_enabled`，本人发“开点歌”/“关点歌”效果相同）。

### 点歌说法

`点歌 晴天`、`点歌 晴天-周杰伦`、`点歌 周杰伦唱的晴天`、`来首《晴天》周杰伦`、`唱一首周杰伦的《晴天》`。“来个”“我想听”这类日常说法要带《》才算点歌。群里以“点歌”开头不用 @；“来首”“唱一首”要 @ 她或叫她名字。发“曲库”“歌单”“怎么点歌”列出会唱的歌和用法。

同一句 30 秒内只认一次，队列最多 3 首，后台单线程制作；6 小时还没发出的作废。暂停、`STOP_XIAOQI` 或关闭点歌时，排着的全部取消。

### 取音源

曲库没有时，`song_fetch` 在 `controller_python` 里跑（超时 300 秒）：

- 同时搜网易云、QQ音乐、酷狗的公开接口和 B站 音乐视频，只要标成免费的曲目。
- 不要：歌名对不上、伴奏/纯音乐/钢琴/教学一类、短于 60 秒或长于 10 分钟、点了歌手却不是这位唱的。原版排在 DJ/变速和翻唱/Live 前面；条件相同时平台曲目排在 B站 前面，平台之间按网易云、QQ音乐、酷狗的顺序。
- 每次最多试 6 个候选；下下来不足 60 秒（试听片段）或解不开的跳过。都不行就照实说找不到，并列几首会唱的。
- 可选：`private/secrets.json` 里的 `NETEASE_MUSIC_U`（本人的网易云登录凭证）可以放会员曲。凭证失效时日志里提醒一句，按没配处理。

### 制作

`song_engine` 起 `conversion_worker`（`controller_python`，超时 3600 秒，`conversion.lock` 保证同时只做一首），只做一段副歌，默认 55 秒（`clip_seconds` 只能改短）：

1. BS-RoFormer 把整首分成人声和伴奏，每首缓存一次（`vocals/<id>_rf_*`，30 天清理；可随时删，重做时重新分离）。
2. 在人声里找能量最强的一段（或用 `song_engine.CHORUS_MAP` 指定的起点）切片，伴奏切同一位置。
3. Mel-Band RoFormer 拆出主唱和和声，和声并回伴奏；主唱再去混响。
4. 原唱音高离 330 Hz 远一个八度以上时整八度移调，再用 Seed-VC 转成她的音色。
5. 人声 100 Hz 高通、压缩、3.5 kHz +2 dB、小房间混响；按有声段响度比伴奏高 3 dB 混合，整体 -16 dB，峰值压到约 -1 dBFS。

### 发送

主线程每轮看一次队首：成品切成一段不超过 55 秒的单声道片段（头尾淡入淡出），走和语音回复相同的发送与回读。确定没发出去时下一轮再试，最多 3 次；回读不到记为 `uncertain`，不重发。

### 文件

都在 `xiaoqi_autosong_v1/` 下：`catalog.sqlite3` 曲库；`vocals/<sha256>.wav` 入库音源；`converted/<id>.wav` 成品；`conversion_jobs/` 每次制作的请求和日志，成功即删，失败留 7 天；`clips/` 发送用片段，发完即删；`jobs/` 点歌记录，留 30 天。

### `autosong.json`

| 字段 | 说明 |
| --- | --- |
| `wechat_enabled` | 微信点歌开关 |
| `project` | 机器人目录（看 `STOP_XIAOQI` 用） |
| `controller_python` | 取音源和制作用的 Python（`../speech/.venv`） |
| `studio` | `xiaoqi_singing/xiaoqi_songstudio` |
| `reference` | 唱歌音色参考片段，填某个音色档案的 `reference.wav` |
| `clip_seconds` | 副歌长度，默认 30 |

Seed-VC 和分离用的环境、模型路径写死在代码里：`../speech/.venv_seedvc`、`../speech/seed-vc`、`../speech/.venv_sep`、`../speech/models/pymss`。

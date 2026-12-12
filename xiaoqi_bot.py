"""微信机器人入口与主循环。导入本模块不连微信、不调模型。

每轮：刷新会话列表 → 收消息路由（xiaoqi_inbox）→ 收/派模型任务（xiaoqi_generate）
→ 发一条待发回复（xiaoqi_send）→ 定时与主动任务（xiaoqi_schedule）。
微信 GUI 只在主线程里动；模型调用、识图、学习在后台线程。发送里的拟人停顿、放语音、等回执
都用 Bot.idle：等的时候照常心跳、收消息、合流路由、收/派模型任务，只是不发送、不碰界面。
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import faulthandler
import json
import logging
import os
import sqlite3
import sys
import time
import traceback

# 拟人节奏由本程序自己控制（xiaoqi_rhythm），wechatauto 的内置节奏关掉
os.environ["WECHATAUTO_RHYTHM"] = "off"
try:
    import wechatauto.rhythm as wx_rhythm

    wx_rhythm.set_profile("off")
except Exception:
    pass
# wechatauto 一导入就把根 logger 设成 DEBUG，httpcore/openai 的 trace 会灌满 wechatauto_logs
logging.getLogger().setLevel(logging.INFO)

import xiaoqi_generate as generate
import xiaoqi_health as health
import xiaoqi_heart as heart
import xiaoqi_identity as identity
import xiaoqi_inbox as inbox
import xiaoqi_memory as memory
import xiaoqi_schedule as schedule
import xiaoqi_send as send
import xiaoqi_settings as settings
import xiaoqi_transport as transport
import xiaoqi_wechat_db as wechat_db
from xiaoqi_common import CONFIG, STOP, get_chats, in_quiet_hour, msg_key, now_local
from xiaoqi_debounce import MessageDebouncer
from xiaoqi_engagement import EngagementTracker
from xiaoqi_media_context import flush_uncaptioned
from xiaoqi_queue import (
    FRESH_SECONDS,
    cancel_pending,
    incoming_reason,
    message_time,
    queue_connection,
    queue_stats,
    recent_job_outcomes,
    recover_on_start,
    timestamp,
)

SESSION_REFRESH_SECONDS = 45
REPORT_CHECK_SECONDS = 60
WX_REBIND_SECONDS = 30
# 连续这么多次重新绑定都只找到登录/锁定小窗，就算微信已登出（约一分半）
LOGIN_SCREEN_LIMIT = 3
MAX_STEP_FAILURES = 10
HEARTBEAT_SECONDS = 45
# 启动时离上次心跳超过这么久，算她掉线过一次（重启只要一两分钟）
OFFLINE_GAP_SECONDS = 600
# 静默时段轮询放慢到这么久一轮
SLEEP_POLL_SECONDS = 10
# 一轮超过这么久还没跑完，把所有线程的栈打进日志（不退出）
STUCK_SECONDS = 300
# 协作式等待里多久收一次消息；离等完不到 PUMP_MIN_LEFT 秒就不再开一轮，免得把停顿拖长
PUMP_SECONDS = 1.0
PUMP_MIN_LEFT = 0.5
# 已经有一个机器人在跑：守护见到这个退出码就等一会儿再试，不当成正常停止（守护里同名常量要一致）
ALREADY_RUNNING_EXIT = 75
# 停机期间冲她说的话，这么久以内的补进记忆
CATCH_UP_SECONDS = 2 * 3600
CATCH_UP_LIMIT = 100
# 醒着的时候这么久一条新消息都没有，就查一下微信窗口和数据库
WATCHDOG_SECONDS = 45 * 60


def _seq(m):
    return int(m.get("sort_seq") or 0)


def _note_offline(when=None):
    """掉线记进【今天的你】，被问起"是不是掉线了"有真事可说。"""
    try:
        from xiaoqi_heart import body

        body.note_offline(when)
    except Exception as ex:  # noqa: BLE001
        print("掉线记录跳过", type(ex).__name__, flush=True)


def initialize_windows():
    if sys.platform != "win32":
        raise RuntimeError("当前微信收发实现需要 Windows")
    import ctypes
    from ctypes import wintypes

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        pass
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.OpenWindowStationW.argtypes = [wintypes.LPCWSTR, wintypes.BOOL, wintypes.DWORD]
    user32.OpenWindowStationW.restype = wintypes.HANDLE
    user32.SetProcessWindowStation.argtypes = [wintypes.HANDLE]
    user32.SetProcessWindowStation.restype = wintypes.BOOL
    hwinsta = user32.OpenWindowStationW("WinSta0", False, 0x037F)
    if hwinsta:
        user32.SetProcessWindowStation(hwinsta)

    user32.OpenDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.OpenDesktopW.restype = wintypes.HANDLE
    user32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
    user32.SetThreadDesktop.restype = wintypes.BOOL
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    user32.CloseDesktop.restype = wintypes.BOOL
    handle = user32.OpenDesktopW("default", 0, False, 0x01FF)
    # A desktop assigned to the current thread stays open for the process lifetime.
    if handle and not user32.SetThreadDesktop(handle):
        user32.CloseDesktop(handle)


def acquire_instance_lock():
    if sys.platform != "win32":
        return
    import atexit
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    k.CreateMutexW.restype = wintypes.HANDLE
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.CloseHandle.restype = wintypes.BOOL
    h = k.CreateMutexW(None, False, "Local\\XiaoQi_WeChat_Bot_Single_Instance_V1")
    if not h:
        raise RuntimeError("单实例锁创建失败")
    if ctypes.get_last_error() == 183:
        k.CloseHandle(h)
        print("检测到另一个机器人正在运行，拒绝重复启动", flush=True)
        raise SystemExit(ALREADY_RUNNING_EXIT)
    atexit.register(k.CloseHandle, h)
    print("机器人单实例锁已获得", flush=True)


def _open_db(cfg):
    """打开微信数据库并核对登录的是不是配置里那个号。"""
    from wechatauto import WeChatDB

    db = WeChatDB(account=cfg["db_account"])
    me = db.get_self_info()
    if me.get("username") != cfg["approved_account_wxid"]:
        raise RuntimeError(
            f"微信账户验证失败: 当前登录微信号 {me.get('username')} 与配置 {cfg['approved_account_wxid']} 不符"
        )
    identity.bind(me)
    wechat_db.bind(db)
    return db


class Bot:
    """一次运行的全部状态；各模块拿它读写共享的连接、会话表和开关。"""

    def __init__(self, auto_send):
        self.auto_send = auto_send
        self.cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
        self.my_wxid = str(self.cfg.get("approved_account_wxid") or "")
        self.s = settings.load_settings()
        self.q = settings.queue_settings()
        if auto_send and not self.s["auto_send_enabled"]:
            raise RuntimeError("请先在 xiaoqi_final_settings.json 设置 auto_send_enabled 为 true")
        if not auto_send and self.s["auto_send_enabled"]:
            raise RuntimeError("草稿模式要求将 auto_send_enabled 设置为 false")
        self.db = _open_db(self.cfg)
        print("已加载微信昵称身份:", identity.name(), flush=True)
        self.client = None
        if os.environ.get("DEEPSEEK_API_KEY"):
            from openai import OpenAI

            # 失败重试交给队列层（xiaoqi_generate 的退避），SDK 只补一次网络抖动
            self.client = OpenAI(
                api_key=os.environ["DEEPSEEK_API_KEY"],
                base_url="https://api.deepseek.com",
                timeout=45,  # 11-03/04 高峰时 25 秒常超时，三次一过回复就过期了
                max_retries=1,
            )
        self.persona = memory.ROLE
        self.now = now_local()
        self.sleeping = False
        self.paused = settings.owner_paused()
        self.stop_requested = False
        # 停机期间来的、上次没发完的，只要还新鲜照样回；更早的由新鲜度规则挡掉
        self.started_wall = time.time() - FRESH_SECONDS
        self.started_mono = time.monotonic()

        self.health = health.connect()
        # 微信窗口只绑宽的主窗口；绑不上（停在登录界面、还没开）先只收消息，wechat_ready 每 30 秒再试
        self.wx = None
        self.wx_retry_after = 0.0
        self.login_screens = 0  # 连续几次只找到登录/锁定小窗
        self.wechat_ready()
        last_beat, self.online_since = health.start_run(self.health)
        if last_beat:
            print(
                "上次心跳在 %d 秒前，连续在线 %d 分钟"
                % (time.time() - last_beat, (time.time() - self.online_since) // 60),
                flush=True,
            )
            if time.time() - last_beat > OFFLINE_GAP_SECONDS:
                _note_offline(last_beat)
        self.next_beat = time.monotonic() + HEARTBEAT_SECONDS
        self.qc = queue_connection()
        discarded = recover_on_start(self.qc, self.started_wall)
        print("启动时已作废过时的待回复任务:", discarded, flush=True)

        self.groups = {}
        self.chats = {}
        self.cursors = {}
        self.member_names = {}
        self.inbox_retry_after = {}
        self.inbox_failures = {}
        self.active = {}  # 在算的模型任务：jid -> (future, chat)
        self.done_today = set()
        self.timers = {"study": time.monotonic() + 120}  # 启动两分钟后再开始自学
        self.debouncer = MessageDebouncer(debounce_seconds=1.8, max_burst_seconds=4.0)
        # 被叫之后的续聊窗口，只在内存里，几分钟不说话自然冷却
        self.engagement = EngagementTracker()
        self.pool = ThreadPoolExecutor(max_workers=self.q["max_parallel_ai"])
        self.pending_voice = {}  # 每个会话最多等待一段，回收后推进游标
        self.voice_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="asr")
        self.study_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="learning")
        self.study_future = None

        self.last_message = time.monotonic()  # 看门狗：上次读到新消息
        self.last_message_wall = time.time()

        self.sessions_failed = True  # 会话库刷新失败时只按已知会话收消息，不发
        self.refresh_failures = 0
        self.next_refresh = 0.0
        self.next_report = 0.0
        self.holding = False  # 上一轮是不是在睡/暂停（只在刚进入时取消一次待回复）
        self.pumping = False  # 正在协作式等待里收消息
        self.next_pump = 0.0
        self.deferred = []  # 等待期间要发的文字（老大指令的回复），这轮发送做完再发
        self.settings_error = ""
        print("老大控制：当前" + ("暂停回复" if self.paused else "正常回复"), flush=True)

    # ---------- 各模块共用 ----------

    def my_names(self):
        return tuple(identity.ALIASES) + ((identity.name(),) if identity._nickname else ())

    def name_of(self, uid):
        """会话名：先查已发现的会话表，没有再去通讯录唯一确认（查不到或重名返回 None）。"""
        if uid.endswith("@chatroom"):
            return self.groups.get(uid) or transport.resolve_group_name(self.db, uid)
        return self.chats.get(uid) or transport.resolve_private_name(self.db, uid)

    def send_text(self, uid, text):
        """发一条文字（老大指令的回复、点歌提示、视频配文）。

        协作式等待里不能碰界面：这时先记下，这一轮的发送做完再发（flush_deferred）。
        """
        if self.pumping:
            self.deferred.append((uid, text))
            print("正在等着发别的，这句先记下稍后发", repr(self.name_of(uid)), flush=True)
            return None
        if uid.endswith("@chatroom"):
            return transport.send_wechat_group(self.wx, self.db, uid, text)
        return transport.send_wechat_private(self.wx, self.db, uid, text)

    def flush_deferred(self):
        while self.deferred:
            uid, text = self.deferred.pop(0)
            try:
                self.send_text(uid, text)
            except Exception as ex:
                print("稍后发的那句没发出去", type(ex).__name__, str(ex)[:120], flush=True)

    def idle(self, seconds):
        """协作式等待：发送里的拟人停顿、气泡间隔、放语音、等回执都用它代替 time.sleep。

        等的时候每 PUMP_SECONDS 跑一轮 pump（心跳、收消息、合流路由、收/派模型任务），
        期间 transport 拒绝任何发送和界面操作；pump 里又要等（重入）就直接睡。
        """
        deadline = time.monotonic() + max(0.0, float(seconds))
        if self.pumping:
            time.sleep(max(0.0, deadline - time.monotonic()))
            return
        self.pumping = True
        try:
            while True:
                now = time.monotonic()
                left = deadline - now
                if left <= 0:
                    return
                if left >= PUMP_MIN_LEFT and now >= self.next_pump:
                    self.next_pump = now + PUMP_SECONDS
                    try:
                        with transport.gui_closed():
                            self.pump()
                    except Exception:
                        print("等待期间收消息出错，跳过这一轮", flush=True)
                        traceback.print_exc()
                    continue
                time.sleep(min(left, max(0.02, self.next_pump - now)))
        finally:
            self.pumping = False

    def pump(self):
        """协作式等待里跑的一轮：只做不碰界面的事，不发送、不重绑窗口、不重连数据库。"""
        self.now = now_local()
        self.beat()
        inbox.scan(self)
        inbox.route_bursts(self)
        generate.collect(self)
        if self.holding or self.stop_requested:
            return
        for chat, _sender in flush_uncaptioned(self.qc, self.now):
            print("单独图片回复已排队", repr(self.name_of(chat)), flush=True)
        generate.dispatch(self)

    def beat(self):
        if time.monotonic() < self.next_beat:
            return
        self.next_beat = time.monotonic() + HEARTBEAT_SECONDS
        try:
            health.beat(self.health)
        except sqlite3.Error as ex:
            print("心跳写入失败", type(ex).__name__, flush=True)

    def set_cursor(self, uid, seq):
        self.cursors[uid] = seq
        self.qc.execute("UPDATE cursors SET seq=? WHERE chat=?", (seq, uid))
        self.last_message, self.last_message_wall = time.monotonic(), time.time()

    def wechat_ready(self):
        """发送前确认微信窗口还是绑定时那个；微信重启过就重新绑定。

        只绑宽的主窗口、并且回读库核对过账号（transport.rebind）；只找到登录/锁定小窗时不换绑定、
        这轮不发。连续 LOGIN_SCREEN_LIMIT 次都这样就记成"微信已登出"，主窗口回来后给老大发恢复报告。
        """
        if not self.auto_send:
            return False
        if self.wx is not None and send.wechat_window_alive(self.wx):
            return True
        if time.monotonic() < self.wx_retry_after:
            return False
        self.wx_retry_after = time.monotonic() + WX_REBIND_SECONDS
        try:
            fresh = transport.rebind(self.db)
        except transport.WeChatLoginScreen as ex:
            self.login_screens += 1
            print(
                f"微信处于登录/锁定界面，不换绑定、这轮不发，{WX_REBIND_SECONDS}秒后再看",
                flush=True,
            )
            if self.login_screens == LOGIN_SCREEN_LIMIT:
                print("微信已登出：暂停发送，等主窗口回来", flush=True)
                try:
                    health.failed(self.health, ex, health.LOGIN)
                except sqlite3.Error as err:
                    print("故障记录写入失败", type(err).__name__, flush=True)
                _note_offline()
            return False
        except Exception as ex:
            print(
                f"微信窗口不可用，重新绑定未成功，{WX_REBIND_SECONDS}秒后再试",
                type(ex).__name__,
                str(ex)[:120],
                flush=True,
            )
            return False
        if self.login_screens >= LOGIN_SCREEN_LIMIT:
            print("微信重新登录了，恢复发送", flush=True)
        self.login_screens = 0
        self.wx_retry_after = 0.0
        try:
            # 记过的"已登出"（也可能是上一次运行记的）到这里算恢复，报告由 deliver_recovery_report 发
            health.recovered(self.health, health.LOGIN)
        except sqlite3.Error as ex:
            print("故障记录更新失败", type(ex).__name__, flush=True)
        print("微信窗口已绑定" if self.wx is None else "微信窗口已变化，已重新绑定", flush=True)
        self.wx = fresh
        return True

    # ---------- 会话列表 ----------

    def _discover(self, uid, name):
        """本次运行第一次看到这个会话。

        从没跟过的会话游标从现在开始，只回之后的消息。上次就跟着的会话从上次的游标接着读：
        已经不新鲜的那段（停机期间的）只把冲她说的话补进记忆，还新鲜的留给 inbox.scan 照常处理。
        """
        recent = sorted(self.db.get_messages(uid, limit=CATCH_UP_LIMIT), key=_seq)
        latest = _seq(recent[-1]) if recent else 0
        row = self.qc.execute("SELECT seq FROM cursors WHERE chat=?", (uid,)).fetchone()
        missed = 0
        if row is None or row[0] >= latest:
            seq = max(latest, row[0] if row else 0)
        else:
            seq = max(row[0], _seq(recent[0]) - 1)  # 比这一窗更早的不补
            for m in recent:
                if _seq(m) <= seq:
                    continue
                if incoming_reason(m, self.started_wall) is None:
                    break
                missed += self._remember_missed(uid, m)
                seq = _seq(m)
        self.qc.execute(
            "INSERT INTO cursors(chat,seq) VALUES (?,?) ON CONFLICT(chat) DO UPDATE SET seq=excluded.seq",
            (uid, seq),
        )
        self.cursors[uid] = seq
        if uid.endswith("@chatroom"):
            self.qc.execute(
                "INSERT INTO group_activity(chat,seen) VALUES (?,?) ON CONFLICT(chat) DO UPDATE SET seen=excluded.seen",
                (uid, self.now.isoformat()),
            )
        print(
            "发现",
            "群" if uid.endswith("@chatroom") else "私聊",
            repr(name),
            "补记停机期间的消息 %d 条" % missed if missed else "",
            flush=True,
        )

    def _remember_missed(self, uid, m):
        """停机期间别人私聊她、在群里叫她的话写进记忆（不回）。写了返回 True。"""
        received = message_time(m)
        if received is None or received < time.time() - CATCH_UP_SECONDS:
            return False
        group = uid.endswith("@chatroom")
        if not settings.send_allowed(uid) or (
            not group and not settings.private_allowed(self.s, uid)
        ):
            return False
        sender = str(m.get("sender_username") or "")
        raw = str(m.get("content") or "")
        if group:
            prefix_id, raw = inbox.split_group_prefix(raw)
            sender = sender or prefix_id
        if sender == self.my_wxid or str(m.get("sender_id")) == "2":
            return False
        content = inbox._content(self, uid, m, raw)
        if not content or (group and not inbox._calls_me(self, m, content)):
            return False
        memory.record(
            uid,
            "user",
            content,
            event_key=f"recv:{uid}:{msg_key(m)}",
            sender=sender,
            when=received,
        )
        return True

    def refresh_sessions(self):
        """每 45 秒刷新群和私聊列表；读库失败按退避重试，几次失败后重建数据库连接。"""
        if time.monotonic() < self.next_refresh:
            return
        try:
            identity.bind(self.db.get_self_info())
            # 只增不减：通讯录库偶尔读到空表/半张表（get_groups 打不开库时返回 []），
            # 整体替换会让已发现的群瞬间"消失"，待发回复被当成不在名单里扣下
            if self.s["discover_all_groups"]:
                self.groups.update(
                    (str(v["username"]), str(v.get("name") or "群聊"))
                    for v in self.db.get_groups()
                    if str(v.get("username") or "").endswith("@chatroom")
                )
            else:
                self.groups.clear()
            if self.s["private_reply_enabled"]:
                self.chats.update(get_chats(self.db, self.chats))
            else:
                self.chats.clear()
            for uid, name in list(self.groups.items()) + list(self.chats.items()):
                if uid not in self.cursors:
                    self._discover(uid, name)
        except Exception as ex:
            self.refresh_failures += 1
            delay = min(300, 5 * 2 ** min(self.refresh_failures - 1, 6))
            self.next_refresh = time.monotonic() + delay
            self.sessions_failed = True
            try:
                health.failed(self.health, ex, health.SESSIONS)
            except sqlite3.Error:
                pass
            print(
                "会话数据库访问异常",
                type(ex).__name__,
                "第%d次，%d秒后重试" % (self.refresh_failures, delay),
                str(ex)[:120],
                flush=True,
            )
            if isinstance(ex, OSError) and self.refresh_failures in (3, 7, 12):
                self._reopen_db()
            return
        self.next_refresh = time.monotonic() + SESSION_REFRESH_SECONDS
        if self.sessions_failed:
            if self.refresh_failures:
                print("会话数据库恢复正常，已解除读取熔断", flush=True)
            try:
                health.recovered(self.health, health.SESSIONS)
            except sqlite3.Error as ex:
                print("故障记录更新失败", type(ex).__name__, flush=True)
        self.sessions_failed = False
        self.refresh_failures = 0

    def _reopen_db(self):
        try:
            self.db = _open_db(self.cfg)
            if self.wx is not None:
                transport.bind_gui_database(self.wx, self.db)
            print("会话数据库连接已重新初始化（待下次刷新验证）", flush=True)
        except Exception as ex:
            print("会话数据库重建暂未成功", type(ex).__name__, flush=True)

    def watchdog(self):
        """醒着却很久没读到一条新消息：查微信窗口和会话库，不对劲就重绑窗口、重连数据库。"""
        if self.sleeping:
            self.last_message = time.monotonic()
            return
        if time.monotonic() - self.last_message < WATCHDOG_SECONDS:
            return
        self.last_message = time.monotonic()
        problems = []
        window_dead = self.wx is not None and not send.wechat_window_alive(self.wx)
        if window_dead:
            problems.append("微信窗口已失效")
        db_broken = False
        try:
            behind = [
                s["username"]
                for s in self.db.get_sessions(50)
                if s.get("username") in self.cursors
                and (
                    s["username"] in self.groups or settings.private_allowed(self.s, s["username"])
                )
                and (timestamp(s.get("last_time")) or 0) > self.last_message_wall + 60
            ]
            if behind:
                db_broken = True
                problems.append("%d 个会话列表显示有新消息却没读到" % len(behind))
        except Exception as ex:
            db_broken = True
            problems.append("会话列表读不出（%s）" % type(ex).__name__)
        quiet = WATCHDOG_SECONDS // 60
        if not problems:
            print(f"看门狗：{quiet} 分钟没有新消息，微信窗口和数据库检查正常", flush=True)
            return
        print(f"看门狗：{quiet} 分钟没有新消息，{'，'.join(problems)}，重新绑定/连接", flush=True)
        if window_dead:
            self.wx_retry_after = 0.0
            self.wechat_ready()
        if db_broken:
            self._reopen_db()

    def deliver_recovery_report(self):
        if self.wx is None or time.monotonic() < self.next_report:
            return
        self.next_report = time.monotonic() + REPORT_CHECK_SECONDS
        owner = str(memory.OWNER_ID)
        if owner not in self.chats:
            return
        try:
            health.deliver_one(
                self.health, lambda msg: transport.send_wechat_private(self.wx, self.db, owner, msg)
            )
        except sqlite3.Error as ex:
            print("故障报告存储异常", type(ex).__name__, flush=True)

    # ---------- 主循环 ----------

    def step(self):
        """跑一轮。返回 False 表示该退出了。卡住超过 STUCK_SECONDS 就把所有线程的栈打进日志。"""
        faulthandler.dump_traceback_later(STUCK_SECONDS, exit=False)
        try:
            return self._step()
        finally:
            faulthandler.cancel_dump_traceback_later()

    def _step(self):
        try:
            self.s, self.q = settings.load_settings(), settings.queue_settings()
            self.settings_error = ""
        except (OSError, ValueError) as ex:
            # 改配置改坏了：沿用上一份能用的，别让进程崩掉反复重启
            if str(ex) != self.settings_error:
                print(
                    "配置文件有误，沿用上一份设置：", type(ex).__name__, str(ex)[:120], flush=True
                )
            self.settings_error = str(ex)
        self.now = now_local()
        self.beat()
        if bool(self.s["auto_send_enabled"]) != bool(self.auto_send):
            print("发送开关已变化，安全停止", flush=True)
            return False
        sleeping = in_quiet_hour(self.now, self.s["quiet_hours_start"], self.s["quiet_hours_end"])
        if sleeping != self.sleeping:
            print("作息：" + ("到点睡了，暂停回复" if sleeping else "醒了，恢复回复"), flush=True)
            self.sleeping = sleeping
        paused = settings.owner_paused()
        if paused != self.paused:
            self.paused = paused
            print(
                "老大控制状态同步：当前" + ("【⏸️ 暂停回复】" if paused else "【▶️ 正常回复】"),
                flush=True,
            )
        # 刚睡下/刚暂停时把没发的取消一次；之后不会再进新任务，不用每轮写库
        hold = self.paused or self.sleeping
        if hold and not self.holding:
            cancel_pending(self.qc, "睡眠时段" if self.sleeping else "老大暂停")
            self.debouncer.clear()
            for uid, (future, message) in list(self.pending_voice.items()):
                future.cancel()
                self.set_cursor(uid, _seq(message))
                del self.pending_voice[uid]
        self.holding = hold

        self.refresh_sessions()  # 失败了照样按已知会话收消息
        inbox.scan(self)
        self.next_pump = time.monotonic() + PUMP_SECONDS
        # 睡觉时不发、不重绑窗口；会话库读不出时只收不发
        ready = not self.sleeping and not self.sessions_failed and self.wechat_ready()
        if ready:
            self.flush_deferred()
        if self.stop_requested:
            return False
        self.watchdog()
        inbox.route_bursts(self)
        generate.collect(self)
        if ready:
            self.deliver_recovery_report()
        if hold:
            return True
        for chat, _sender in flush_uncaptioned(self.qc, self.now):
            print("单独图片回复已排队", repr(self.name_of(chat)), flush=True)
        generate.dispatch(self)
        if self.sessions_failed:
            return True
        if ready:
            send.send_next(self)
            self.flush_deferred()
        schedule.tick(self, gui=ready)
        if ready:
            self.flush_deferred()
        return True

    def run(self):
        print("机器人已启动，当前微信昵称：", identity.name(), flush=True)
        heart.start()
        failures = 0
        try:
            while not STOP.exists():
                try:
                    if not self.step():
                        break
                    failures = 0
                except Exception:
                    # 偶发的库锁、界面异常别把进程带崩（重启会丢掉所有待回复和续聊状态）；
                    # 连续出错说明真坏了，交给守护进程重启
                    failures += 1
                    print(f"本轮出错（连续第{failures}次）", flush=True)
                    traceback.print_exc()
                    if failures >= MAX_STEP_FAILURES:
                        raise
                time.sleep(SLEEP_POLL_SECONDS if self.sleeping else self.q["poll_seconds"])
        except KeyboardInterrupt:
            print("用户手动停止", flush=True)
        finally:
            self.voice_pool.shutdown(wait=False, cancel_futures=True)
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.study_pool.shutdown(wait=False, cancel_futures=True)
            print("机器人已退出，队列状态:", queue_stats(self.qc), flush=True)
            self.qc.close()
            try:
                health.beat(self.health)  # 停机时间按最后这一下算
            except sqlite3.Error:
                pass
            self.health.close()


def run(auto_send_groups=False):
    initialize_windows()
    acquire_instance_lock()
    if STOP.exists():
        raise RuntimeError("检测到 STOP_XIAOQI 文件")
    Bot(auto_send_groups).run()


def main(argv=None):
    parser = argparse.ArgumentParser(description="微信机器人：账号昵称、人设、记忆、识图与可选语音")
    parser.add_argument("--send", action="store_true", help="按当前配置真实收发消息")
    parser.add_argument("--status", action="store_true", help="离线显示运行配置和近两周任务统计")
    args = parser.parse_args(argv)
    if args.status:
        print(
            json.dumps(
                {
                    "settings": settings.load_settings(),
                    "queue": settings.queue_settings(),
                    "job_outcomes": recent_job_outcomes(),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        run(auto_send_groups=args.send)


if __name__ == "__main__":
    main()

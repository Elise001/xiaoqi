"""运行记录：心跳、连续在线起点、主动开口的"过会儿再看"，以及故障记录（会话库读不出、微信退出登录）与恢复报告，
还有识图连续失败的提醒（同一原因一天一条）。故障记录只存错误类型和时间，不存聊天内容。

报告只发给老大，由主程序的发送校验负责；发送中断或失败记 uncertain，永不自动重发。
"""

from contextlib import closing
import datetime
import sqlite3
import time

from xiaoqi_common import ROOT

DB = ROOT / "xiaoqi_runtime.db"
# 心跳断档超过这么久才算真停过机；更短的是重启，在线时间接着算
OUTAGE_SECONDS = 10 * 60
# 故障种类：微信会话库读不出、微信退出登录（只剩登录/锁定小窗）
SESSIONS = "wechat_sessions"
LOGIN = "wechat_login"
# 识图连续失败（xiaoqi_media 记）：不等恢复，记下就待发；error_type 是失败原因
VISION = "vision"
# 恢复报告里每种故障的（原因, 处理）
_REPORT = {
    SESSIONS: (
        "检测到微信会话数据库访问异常；具体占用进程未确定。",
        "按已知会话照常收消息、暂停发送，退避重试并尝试重建连接；恢复后重新验证聊天对象。",
    ),
    LOGIN: (
        "微信退出了登录（或停在锁定界面），只找得到登录小窗。",
        "期间暂停发送、不绑定登录小窗；主窗口回来后重新绑定并核对了账号。",
    ),
}
# 识图提醒里每种原因的（说明, 怎么办）；原因由 xiaoqi_media.failure_reason 给
_VISION_REPORT = {
    "arrears": ("百炼账户欠费（Arrearage）", "去百炼控制台把欠费补上"),
    "quota": (
        "识图模型的免费额度用完了，或者被限流",
        "去百炼控制台「模型用量 / 免费额度」看一眼，用完了就充值",
    ),
    "timeout": ("识图接口一直超时", "先看网络；网络没事就是百炼那边慢，过会儿会自己好"),
    "auth": (
        "百炼密钥失效或没有识图模型的权限",
        "检查 private/secrets.json 里的 DASHSCOPE_API_KEY",
    ),
    "error": ("识图接口一直报错", "看日志里「识图调用失败」那几行"),
}


def _open(path=None):
    con = sqlite3.connect(str(path or DB), timeout=10, isolation_level=None)
    con.execute("PRAGMA busy_timeout=10000")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("""CREATE TABLE IF NOT EXISTS recovery_incidents(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        component TEXT NOT NULL, started REAL NOT NULL, ended REAL,
        failures INTEGER NOT NULL DEFAULT 1,
        error_type TEXT NOT NULL, winerror INTEGER,
        send_state TEXT NOT NULL DEFAULT 'open', last_detail TEXT NOT NULL DEFAULT '')""")
    # 每个组件一行：bot 的 last_ok 是心跳，bot_online 的 last_ok 是这段连续在线的起点
    con.execute("""CREATE TABLE IF NOT EXISTS health (
        component TEXT PRIMARY KEY, status TEXT NOT NULL,
        failures INTEGER NOT NULL DEFAULT 0, last_ok REAL,
        last_error REAL, retry_at REAL, detail TEXT NOT NULL DEFAULT '')""")
    con.execute("CREATE TABLE IF NOT EXISTS snooze(chat TEXT PRIMARY KEY, until REAL NOT NULL)")
    return con


def connect(path=None):
    """主程序启动时开一次，常驻。"""
    con = _open(path)
    # 上次进程死在发送途中：不知道发没发出去，不能再发
    con.execute("UPDATE recovery_incidents SET send_state='uncertain' WHERE send_state='sending'")
    return con


# ---------- 心跳与在线时间 ----------


def _get(con, component):
    row = con.execute("SELECT last_ok FROM health WHERE component=?", (component,)).fetchone()
    return row[0] if row else None


def _put(con, component, value):
    con.execute(
        "INSERT INTO health(component,status,last_ok) VALUES (?,'ok',?)"
        " ON CONFLICT(component) DO UPDATE SET status='ok',last_ok=excluded.last_ok",
        (component, value),
    )


def beat(con, now=None):
    _put(con, "bot", time.time() if now is None else now)


def start_run(con, now=None):
    """本次启动：返回 (上次心跳, 连续在线起点)。上次心跳离现在超过 OUTAGE_SECONDS 算真停过机，
    在线时间从现在重新算；短的断档（重启）接着算。"""
    now = time.time() if now is None else now
    last, since = _get(con, "bot"), _get(con, "bot_online")
    if last is None or since is None or now - last > OUTAGE_SECONDS:
        since = now
    _put(con, "bot_online", since)
    beat(con, now)
    return last, since


# ---------- 主动开口的"过会儿再看" ----------


def snoozes(now=None):
    """还没到期的 {聊天: 到期时间戳}；过期的顺手删掉。"""
    now = time.time() if now is None else now
    with closing(_open()) as con:
        con.execute("DELETE FROM snooze WHERE until<=?", (now,))
        return dict(con.execute("SELECT chat,until FROM snooze").fetchall())


def save_snooze(chat, until):
    with closing(_open()) as con:
        con.execute(
            "INSERT INTO snooze(chat,until) VALUES (?,?)"
            " ON CONFLICT(chat) DO UPDATE SET until=excluded.until",
            (str(chat), float(until)),
        )


# ---------- 故障与恢复报告 ----------


def failed(con, ex, component=SESSIONS):
    detail = (str(ex) or "")[:160]
    row = con.execute(
        "SELECT id FROM recovery_incidents WHERE component=? AND send_state='open' ORDER BY id DESC LIMIT 1",
        (component,),
    ).fetchone()
    if row:
        con.execute(
            "UPDATE recovery_incidents SET failures=failures+1,last_detail=? WHERE id=?",
            (detail, row[0]),
        )
    else:
        con.execute(
            "INSERT INTO recovery_incidents(component,started,error_type,winerror,last_detail)"
            " VALUES (?,?,?,?,?)",
            (
                component,
                time.time(),
                type(ex).__name__,
                getattr(ex, "winerror", None),
                detail,
            ),
        )


def recovered(con, component=SESSIONS):
    con.execute(
        "UPDATE recovery_incidents SET ended=?,send_state='pending' WHERE component=? AND send_state='open'",
        (time.time(), component),
    )


def vision_alert(reason, failures, detail="", now=None):
    """识图连续失败：排一条给老大的提醒。今天已经为同一原因排过就不再排，返回是否排上了。"""
    now = time.time() if now is None else now
    today = datetime.datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    with closing(_open()) as con:
        con.execute("BEGIN IMMEDIATE")  # 两个识图线程同时失败时只排一条
        try:
            if con.execute(
                "SELECT 1 FROM recovery_incidents WHERE component=? AND error_type=? AND started>=?"
                " LIMIT 1",
                (VISION, reason, today.timestamp()),
            ).fetchone():
                return False
            con.execute(
                "INSERT INTO recovery_incidents(component,started,ended,failures,error_type,"
                "send_state,last_detail) VALUES (?,?,?,?,?,'pending',?)",
                (VISION, now, now, int(failures), reason, str(detail)[:160]),
            )
            return True
        finally:
            con.execute("COMMIT")


def _format_time(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M:%S")


def _vision_report(start, count, reason):
    cause, action = _VISION_REPORT.get(reason, _VISION_REPORT["error"])
    return (
        "识图提醒\n"
        f"时间：{_format_time(start)}\n原因：{cause}\n连续失败：{count} 次\n"
        "影响：群里的图片、表情、视频和分享链接她暂时看不懂，会当没看清，不编图里的内容。\n"
        f"处理：{action}\n今天同样的原因不再提醒。"
    )


def deliver_one(con, sender):
    """发一条待发的恢复报告或识图提醒。sender 只能是发给老大精确 wxid 的发送函数。"""
    row = con.execute(
        "SELECT id,component,started,ended,failures,error_type,winerror FROM recovery_incidents"
        " WHERE send_state='pending' ORDER BY id LIMIT 1"
    ).fetchone()
    if not row:
        return False
    rid, component, start, end, count, typ, win = row
    if component == VISION:
        report = _vision_report(start, count, typ)
    else:
        duration = max(0, int(end - start))
        code = "WinError " + str(win) if win is not None else typ
        cause, action = _REPORT[component]
        report = (
            "机器人故障恢复报告\n"
            f"发生时间：{_format_time(start)}\n恢复时间：{_format_time(end)}\n"
            f"持续：{duration // 60}分{duration % 60}秒，失败次数：{count}\n"
            f"错误：{code}\n原因：{cause}\n处理：{action}"
        )
    con.execute(
        "UPDATE recovery_incidents SET send_state='sending' WHERE id=? AND send_state='pending'",
        (rid,),
    )
    try:
        sender(report)
    except Exception as ex:
        con.execute(
            "UPDATE recovery_incidents SET send_state='uncertain',last_detail=? WHERE id=?",
            (type(ex).__name__ + ": " + str(ex)[:110], rid),
        )
        print(
            "故障报告未能确认发送，标记为 uncertain，禁止自动重发：", type(ex).__name__, flush=True
        )
        return False
    con.execute("UPDATE recovery_incidents SET send_state='sent' WHERE id=?", (rid,))
    print("故障恢复报告已确认发送给老大", rid, flush=True)
    return True


if __name__ == "__main__":
    con = connect()
    print("故障记录：", DB)
    for r in con.execute(
        "SELECT id,started,ended,failures,error_type,send_state,last_detail FROM recovery_incidents"
        " ORDER BY id DESC LIMIT 20"
    ):
        print(r[0], _format_time(r[1]), _format_time(r[2]) if r[2] else "未恢复", *r[3:])
    con.close()

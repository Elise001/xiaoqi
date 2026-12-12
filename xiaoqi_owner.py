"""老大管理指令：暂停/恢复/状态/停止、情感指令、心情/性格/心事/口癖/说法/关系/群像、语音点歌开关。
不经模型、不进队列。"""

import re
import time

import xiaoqi_identity as identity
import xiaoqi_privacy as privacy
import xiaoqi_status as status_card
from xiaoqi_common import STOP
from xiaoqi_queue import cancel_pending
from xiaoqi_settings import set_owner_paused

PAUSE_CMDS = {
    "暂停回复",
    "暂停",
    "暂停发消息",
    "闭嘴",
    "别说话",
    "别回复",
    "停止回复",
    "暂停聊天",
    "静音",
    "别聊了",
}
RESUME_CMDS = {
    "恢复回复",
    "恢复",
    "继续回复",
    "继续",
    "说话",
    "解除暂停",
    "开始回复",
    "恢复聊天",
    "开机",
}
STATUS_CMDS = {"查看状态", "状态", "查询状态", "运行状态", "检查状态"}
STOP_BASE = {"停止运行", "退出运行", "完全退出", "下线"}
# 情感指令带参数（微信 ID），空格要留着；随口说"情感上…"不算
_EMOTION = re.compile(r"^情感\s*(帮助|状态|开启|关闭|好感度|记忆)(?:\s+(\S+))?$")


def _strip(content):
    """去掉称呼和"管理/助手"前缀。"""
    cmd = identity.strip_address(str(content or "").strip())
    return re.sub("^(?:管理|助手)[，,：: ]*", "", cmd).strip()


def emotion_command(cmd, arg=None):
    """情感 帮助/状态/开启/关闭/好感度 微信ID/记忆 微信ID。"""
    import xiaoqi_brain as brain
    import xiaoqi_heart as heart

    if cmd == "帮助":
        return (
            "情感管理指令：\n情感 状态\n情感 好感度 微信ID\n情感 记忆 微信ID\n情感 开启\n情感 关闭\n"
            "另有：" + " / ".join(_HEART_HELP)
        )
    if cmd == "状态":
        return (
            f"情感：{'开启' if heart.enabled() else '关闭'}\n已识别好友：{privacy.contact_count()}\n"
            f"长期事实：{brain.fact_count()}\n个人资料仅保存在本机。"
        )
    if cmd in ("开启", "关闭"):
        heart.set_enabled(cmd == "开启")
        return "情感已" + (
            "开启。" if cmd == "开启" else "关闭，心情和关系照常记，只是不再写进回复。"
        )
    if not arg:
        return f"要带微信ID：情感 {cmd} wxid_xxx"
    if cmd == "好感度":
        return privacy.profile_text(arg)
    return privacy.facts_text(arg, "该好友已保存的事实：\n", "该微信ID没有长期事实记忆。")


def _status_text(bot):
    uptime = int(time.monotonic() - bot.started_mono)
    sent = bot.qc.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('sent','partial')").fetchone()[0]
    state = "⏸️ 【已暂停回复】（静默待命）" if bot.paused else "▶️ 【正常回复中】（活跃插话）"
    return (
        f"【{identity.name()}运行状态】\n当前状态：{state}\n"
        f"本次运行：{uptime // 3600}小时{uptime % 3600 // 60}分钟\n"
        f"累计已发送任务：{sent}条\n"
        "老大快捷指令：暂停回复 / 恢复回复 / 查看状态 / 停止运行"
    )


def _pause(bot):
    if bot.paused:
        return "我当前已经是【暂停状态】啦。\n发送「恢复回复」即可随时解除暂停。"
    set_owner_paused(True)
    bot.paused = True
    cancel_pending(bot.qc, "老大暂停，取消待回复任务")
    print("老大控制：已暂停全部群聊回复与插话", flush=True)
    return "【指令确认】收到！已暂停全部群聊及私聊的自动回复与插话。\n当前进入静默待命状态，等待你的指令「恢复回复」。"


def _resume(bot):
    if not bot.paused:
        return "我已经在【正常回复状态】啦，随时可以接话～"
    set_owner_paused(False)
    bot.paused = False
    print("老大控制：已恢复全部群聊回复与插话", flush=True)
    return "【指令确认】收到！已恢复自动回复与自主插话，我重新上岗摸鱼啦～"


def _reply(bot, uid, text):
    if not text or bot.wx is None:
        return
    try:
        bot.send_text(uid, text)
    except Exception as ex:
        print("回复老大管理指令失败:", type(ex).__name__, ex, flush=True)


def handle(bot, uid, content):
    """老大冲我说的管理指令：处理了返回 True，不是指令返回 False。"""
    spaced = _strip(content)
    cmd = re.sub(r"\s+", "", spaced)
    if _HEART.match(spaced):
        _reply(bot, uid, heart_command(uid, spaced))
        return True
    emotion_cmd = _EMOTION.match(spaced)
    if emotion_cmd:
        try:
            _reply(bot, uid, emotion_command(*emotion_cmd.groups()))
            print("老大情感管理指令已处理", flush=True)
        except Exception as ex:
            print("老大情感指令失败", type(ex).__name__, str(ex)[:140], flush=True)
        return True
    if cmd in STOP_BASE or cmd == "关闭" + identity.name():
        print("收到老大停止命令，尝试发送确认消息", flush=True)
        _reply(bot, uid, "收到老大指令，我已安全下线啦。随时双击桌面快捷方式重新启动。")
        bot.stop_requested = True
        # 自启每 15 分钟查一次：留下 STOP，免得刚下线又被拉起来（双击桌面启动时启动器会删掉它）
        STOP.write_text("owner", encoding="utf-8")
        print("老大停止指令已核实，正在安全退出", flush=True)
        return True
    if cmd in STATUS_CMDS:
        _reply(bot, uid, _status_text(bot))
        return True
    if cmd in PAUSE_CMDS:
        _reply(bot, uid, _pause(bot))
        return True
    if cmd in RESUME_CMDS:
        _reply(bot, uid, _resume(bot))
        return True
    try:
        toggled = status_card.owner_toggle(cmd)
    except Exception as ex:
        print("老大开关指令失败:", type(ex).__name__, str(ex)[:140], flush=True)
        return False
    if toggled:
        _reply(bot, uid, toggled)
        print("老大开关指令已处理", cmd, flush=True)
        return True
    return False


# ---------------------------------------------------------------- 心：心情 / 性格 / 心事 / 关系 / 群像
# 只在琴酒本人的消息里生效（inbox 已经核过是他）。群里查看时不显示私聊的心事和原因
_HEART = re.compile(r"^(心情|性格|心事|口癖|说法|关系|群像)(?:\s+(.+))?$")
_HEART_HELP = {
    "心情": "心情 / 心情 设 委屈 2 / 心情 清",
    "性格": "性格 / 性格 调 毒舌 +5（或 =50，加「强制」可出范围）/ 性格 锁 黏人 / 性格 解锁 黏人 / "
    "性格 批准 / 性格 拒绝 / 性格 记录 / 性格 回滚 [版本] / 性格 重置",
    "心事": "心事 / 心事 加 在意 内容（「心事 加公开 …」群里也能看到）/ 心事 删 编号 / "
    "心事 版本 / 心事 回滚 版本 / 心事 清空",
    "口癖": "口癖 / 口癖 禁 片段 [天数] / 口癖 解禁 片段",
    "说法": "说法（学来的说法）/ 说法 删 编号",
    "关系": "关系（各人档位）/ 关系 小火 / 关系 设 小火 亲近 60 玩笑 65（可设 亲近/信任/玩笑，0–100）",
    "群像": "群像（本群最近的群像）/ 群像 清",
}


def _mood_text(uid, args):
    from xiaoqi_heart import body, mood, store
    from xiaoqi_heart.appraise import LABELS

    group = str(uid).endswith("@chatroom")
    if args == "清":
        with store.connect() as c:
            c.execute(
                "UPDATE mood SET label='平静', intensity=0, cause='', cause_chat='', cause_who='', "
                "quiet=0, expires=0 WHERE id=1"
            )
        return "好 心情清空了，现在平静"
    m = re.fullmatch(r"设\s*(\S{1,3}?)\s*([1-3])?", args)
    if m:
        label, n = m.group(1), int(m.group(2) or 1)
        if label not in LABELS or label in ("平静", "犯困"):
            return "能设的：" + " ".join(x for x in LABELS if x not in ("平静", "犯困"))
        mood.apply(uid, "", label, n, "owner", cause="琴酒说的", evidence="琴酒指令")
        return f"心情设成 {label}{n} 了"
    if args:
        return "心情指令：" + _HEART_HELP["心情"]
    s = mood.current()
    cause = s["cause"] if s["cause"] and (not group or s["cause_chat"] == uid) else ""
    head = f"{s['label']}{s['intensity'] or ''}" + (f"（{cause}）" if cause else "")
    return (
        f"【心情】{head}\n愉悦{s['p']:+.2f} 精力{s['a']:+.2f} 掌控{s['d']:+.2f}\n"
        f"【今天】{body.describe(body.stats(chat=uid))}"
    )


def _trait_text(args):
    from xiaoqi_heart import store, traits

    if not args:
        out = ["【性格】"]
        for r in traits.rows():
            line = f"{r['name']} {r['value']:g}（基线{r['baseline']:g}，{r['lo']:g}–{r['hi']:g}）"
            if r["locked"]:
                line += " 已锁"
            if r["pending_delta"]:
                line += f" 待生效{r['pending_delta']:+g}"
            out.append(line)
        out.append("感情：" + traits.emotion_band())
        return "\n".join(out)
    m = re.fullmatch(r"调\s*(\S+?)\s*([+\-=＋－＝])\s*(\d+(?:\.\d+)?)\s*(强制)?", args)
    if m:
        name, op, n, force = m.group(1), m.group(2), float(m.group(3)), bool(m.group(4))
        row = traits.get(name)
        if not row:
            return "没有这项，能调的：" + " ".join(store.TRAITS)
        op = {"＋": "+", "－": "-", "＝": "="}.get(op, op)
        value = n if op == "=" else row["value"] + (n if op == "+" else -n)
        old, new, _ = traits.set_value(name, value, force=force)
        tail = (
            ""
            if force or new == value
            else f"（范围 {row['lo']:g}–{row['hi']:g}，加「强制」可越过）"
        )
        return f"{name} {old:g} → {new:g}{tail}"
    m = re.fullmatch(r"(锁|解锁)\s*(\S+)", args)
    if m:
        if not traits.get(m.group(2)):
            return "没有这项，能锁的：" + " ".join(store.TRAITS)
        traits.lock(m.group(2), m.group(1) == "锁")
        return f"{m.group(2)} {'锁住了' if m.group(1) == '锁' else '解锁了'}"
    if args == "批准":
        return f"批准了 {traits.approve()} 项待生效变更"
    if args == "拒绝":
        return f"拒绝了 {traits.reject()} 项待生效变更"
    if args == "记录":
        logs = traits.log(10)
        return (
            "\n".join(
                ["【性格记录】"]
                + [
                    f"v{r['version']} {r['name']} {r['old']:g}→{r['new']:g} {r['source']} {r['reason']}"
                    for r in logs
                ]
            )
            if logs
            else "还没有变更记录"
        )
    m = re.fullmatch(r"回滚\s*(\d+)?", args)
    if m:
        changed = traits.rollback(int(m.group(1)) if m.group(1) else None)
        return "回滚了：" + "；".join(changed) if changed else "没有可回滚的"
    if args == "重置":
        changed = traits.reset()
        return "全部回到基线：" + "；".join(changed) if changed else "本来就在基线上"
    return "性格指令：" + _HEART_HELP["性格"]


def _note_text(uid, args):
    from xiaoqi_heart import selfnotes

    group = str(uid).endswith("@chatroom")
    if not args:
        rows = selfnotes.rows(uid if group else None)
        if not rows:
            return "还没有心事"
        return "\n".join(
            ["【心事】"]
            + [
                f"{r['id']}. {r['section']}：{r['text']}"
                + ("" if r["scope"] == selfnotes.PUBLIC else "（私密）")
                for r in rows
            ]
        )
    m = re.fullmatch(r"加(公开)?\s*(在意|发现|感情|想要)\s+(.+)", args)
    if m:
        scope = selfnotes.PUBLIC if m.group(1) else uid
        nid = selfnotes.add(m.group(2), m.group(3), scope, ["owner"])
        return f"记下了（{nid}）" if nid else "没记上"
    m = re.fullmatch(r"删\s*(\d+)", args)
    if m:
        return "删了" if selfnotes.remove(int(m.group(1))) else "没有这条"
    if args == "版本":
        vs = selfnotes.versions(8)
        return (
            "\n".join(
                ["【心事版本】"]
                + [
                    f"v{v['version']} {time.strftime('%m-%d %H:%M', time.localtime(v['ts']))}"
                    for v in vs
                ]
            )
            if vs
            else "还没有版本"
        )
    m = re.fullmatch(r"回滚\s*(\d+)", args)
    if m:
        return "恢复了" if selfnotes.restore(int(m.group(1))) else "没有这个版本"
    if args == "清空":
        return f"清空了 {selfnotes.clear()} 条"
    return "心事指令：" + _HEART_HELP["心事"]


def _catchphrase_text(args):
    from xiaoqi_heart import catchphrase

    if not args:
        rows = catchphrase.listing()
        if not rows:
            return "还没统计出口癖"
        now = time.time()
        out = ["【口癖】近 7 天她说了几条 / 是别人的几倍"]
        for r in rows:
            line = f"{r['phrase']} {r['mine_7d']}条 ×{r['ratio']:.1f}"
            if r["ban_until"] > now:
                line += " 禁到" + time.strftime("%m-%d %H:%M", time.localtime(r["ban_until"]))
            out.append(line)
        return "\n".join(out)
    m = re.fullmatch(r"禁\s*(\S+?)(?:\s+(\d{1,2}))?", args)
    if m:
        days = int(m.group(2) or catchphrase.BAN_DAYS)
        catchphrase.ban(m.group(1), days=days)
        return f"「{m.group(1)}」禁 {days} 天"
    m = re.fullmatch(r"解禁\s*(\S+)", args)
    if m:
        return f"「{m.group(1)}」解禁了" if catchphrase.unban(m.group(1)) else "没有这个口癖"
    return "口癖指令：" + _HEART_HELP["口癖"]


def _expression_text(uid, args):
    from xiaoqi_heart import expressions

    if not args:
        # 群里只看这个群学来的，私聊看全部
        rows = expressions.listing(uid if str(uid).endswith("@chatroom") else "")
        if not rows:
            return "还没学到说法"
        return "\n".join(
            ["【学来的说法】"]
            + [
                f"{r['id']}. {r['situation']} → {r['style']}（{r['count']}次"
                + ("，待定" if r["status"] == "pending" else "")
                + "）"
                for r in rows
            ]
        )
    m = re.fullmatch(r"删\s*(\d+)", args)
    if m:
        return "删了" if expressions.reject(int(m.group(1))) else "没有这条"
    return "说法指令：" + _HEART_HELP["说法"]


def _relation_text(args):
    from xiaoqi_heart import relation

    if not args:
        rows = relation.listing()
        if not rows:
            return "还没有关系记录"
        return "\n".join(
            ["【关系】"]
            + [
                f"{r['name'] or r['wxid']} {relation.LEVEL_WORDS[r['level']]}：亲近{r['closeness']:.0f}"
                f" 信任{r['trust']:.0f} 玩笑{r['banter']:.0f} 往来{r['interactions']}次"
                for r in rows
            ]
        )
    m = re.fullmatch(r"设\s*(\S+)\s+((?:(?:亲近|信任|玩笑)\s*\d{1,3}\s*)+)", args)
    if m:
        wxid = relation.find(m.group(1))
        if not wxid:
            return f"不认得「{m.group(1)}」"
        values = dict(re.findall(r"(亲近|信任|玩笑)\s*(\d{1,3})", m.group(2)))
        r = relation.set_values(wxid, values, name=m.group(1))
        return (
            f"{m.group(1)} 现在是{relation.LEVEL_WORDS[relation.level(wxid)]}：亲近{r['closeness']:.0f}"
            f" 信任{r['trust']:.0f} 玩笑{r['banter']:.0f}"
        )
    if args.startswith("设"):
        return "关系指令：" + _HEART_HELP["关系"]
    wxid = relation.find(args)
    return relation.describe(wxid) if wxid else f"不认得「{args}」"


def _portrait_text(uid, args):
    from xiaoqi_heart import portrait

    group = str(uid).endswith("@chatroom")
    if args == "清":
        if not group:
            return "在要清的群里说「群像 清」"
        return "清掉了，下一版从头写" if portrait.clear(uid) else "这个群还没有群像"
    if args:
        return "群像指令：" + _HEART_HELP["群像"]
    out = []
    for chat in [uid] if group else portrait.chats():
        note = portrait.current(chat)
        if note and note["text"]:
            when = time.strftime("%m-%d %H:%M", time.localtime(note["created"]))
            head = "【群像】" if group else f"【群像·{chat}】"
            out.append(f"{head}v{note['version']}（{when}，学了{note['lines']}条）\n{note['text']}")
    return "\n\n".join(out) or "还没有群像"


def heart_command(uid, spaced):
    """琴酒的心情/性格/心事/口癖/说法/关系/群像指令 → 回给他的文字。"""
    m = _HEART.match(spaced)
    what, args = m.group(1), re.sub(r"\s+", " ", m.group(2) or "").strip()
    try:
        if what == "心情":
            return _mood_text(uid, args)
        if what == "性格":
            return _trait_text(args)
        if what == "口癖":
            return _catchphrase_text(args)
        if what == "说法":
            return _expression_text(uid, args)
        if what == "关系":
            return _relation_text(args)
        if what == "群像":
            return _portrait_text(uid, args)
        return _note_text(uid, args)
    except Exception as ex:  # noqa: BLE001
        print("老大心指令失败", type(ex).__name__, str(ex)[:140], flush=True)
        return "这条没办成：" + type(ex).__name__

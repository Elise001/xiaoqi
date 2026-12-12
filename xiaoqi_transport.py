"""Verified recipient selection and single-threaded GUI delivery.

发送结果分三种：
* 成功：目标会话 ID 在数据库里回读到了本条新消息；
* ``SendNotDelivered``：确定没发出去（会话/输入框对不上、@ 没选中人、内容没落进输入框、
  窗口句柄失效……），调用方可以安全地重新排队；
* 其他 ``RuntimeError``：已经按过回车但回读不到，状态不确定，禁止自动重试。
"""

import ctypes
import functools
import re
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

from wechatauto.uia_driver import CHAT_NAME_TAIL, CHAT_WINDOW_CLASSES

from xiaoqi_settings import send_allowed


class SendNotDelivered(RuntimeError):
    """确定没有发出去：调用方可以重新排队再发。"""


class WeChatUIDown(SendNotDelivered):
    """微信界面本身不可用（控件树没了、输入框整个不见、窗口进程失效）：不是这条消息的错，等界面好了再发。"""


class GuiClosed(SendNotDelivered):
    """主线程正在等（拟人停顿、放语音、等回读），等的时候只收消息，不碰界面。"""


class WeChatLoginScreen(RuntimeError):
    """只找得到登录/锁定小窗：微信多半退出登录了，不能绑定。"""


# 库在打开会话前会把挡住微信的窗口最小化、把微信设成置顶，但从不还原。一次回复的几条气泡、
# 表情、附件之间最多隔两三秒；停这么久没有下一次发送，就当这批发完了，一次性还原。
# 每条都还原会让窗口来回闪，还会在下一条之前重新挡住微信。
RELEASE_AFTER = 8.0
# 回车后按目标会话 ID 回读：文字最多等这么久；图片/文件上传慢，多等一会儿（只是晚点判定，不重发）
RECEIPT_SECONDS = 5.0
MEDIA_RECEIPT_SECONDS = 25.0
RECEIPT_POLL = 0.25
# 比这窄的微信窗口是登录/锁定小窗（和 tools_scripts/autostart.main_window 同一个标准）
MAIN_MIN_WIDTH = 600
MAIN_TITLES = ("微信", "Weixin", "WeChat")
_GUI_LOCK = threading.RLock()
_release_timer = None
_BOUND = (None, None)
_GUI_CLOSED = False


def bound():
    """bind_gui_database 最近绑定的 (wx, db)；语音和点歌在机器人进程里复用这个 GUI。"""
    return _BOUND


@contextmanager
def gui_closed():
    """这段时间里任何发送、截图都直接抛 GuiClosed（主线程的协作式等待里收消息时用）。"""
    global _GUI_CLOSED
    previous, _GUI_CLOSED = _GUI_CLOSED, True
    try:
        yield
    finally:
        _GUI_CLOSED = previous


@contextmanager
def sending(gui):
    """GUI 发送期间持锁；结束 RELEASE_AFTER 秒内没有下一次发送，就还原窗口。"""
    global _release_timer
    if _GUI_CLOSED:
        # 锁是可重入的：等待里再发一条会插进正在进行的发送（比如按着右 Alt 放语音的时候）
        raise GuiClosed("主线程正在等，这时不碰界面，未发送")
    with _GUI_LOCK:
        if _release_timer is not None:
            _release_timer.cancel()
            _release_timer = None
        try:
            yield
        finally:
            _release_timer = threading.Timer(RELEASE_AFTER, _release, (gui,))
            _release_timer.daemon = True
            _release_timer.start()


def _gui_send(fn):
    """包住一次 GUI 发送：串行化，并在这批发完后还原窗口。"""

    @functools.wraps(fn)
    def run(wx, *args, **kwargs):
        with sending(getattr(wx, "_gui", None)):
            return fn(wx, *args, **kwargs)

    return run


def _release(gui):
    global _release_timer
    with _GUI_LOCK:
        if threading.current_thread() is not _release_timer:
            return  # 等锁时又发了一条，已经重新计时
        _release_timer = None
        release = getattr(gui, "release_foreground", None)
        if release is None:
            return
        try:
            release()  # 取消微信置顶 + 还原本对象最小化过的窗口
        except Exception as exc:  # noqa: BLE001
            print("还原被最小化的窗口失败", type(exc).__name__, str(exc)[:120], flush=True)
        # 库 15 秒内不重复最小化；窗口刚还原回来，下一次发送得重新处理
        gui._last_visible_ok = False


def _mention_popup_items(gui, box):
    """OCR 当前输入框上方那一条带，返回 (文本, 中心点) 列表（含聊天内容，要和基线对比）。"""

    pane_left = getattr(gui, "right_pane_left", None) or 0

    y0 = max(80, (box[1] if box else int(gui.render_h * 0.49)) - 500)

    y1 = box[1] if box else int(gui.render_h * 0.77)

    items = gui.ocr((pane_left, y0, gui.render_w, y1)) or []

    out = []

    for text, x, y, w, h in items:
        out.append((str(text), (x + w // 2, y + h // 2)))

    return out


def _picker_rows(baseline, current):
    """@ 之后新冒出来的文字按行合并，就是选择器里的成员行。

    那条带里本来就有聊天气泡和发言人名字（正好也是群成员的名字），
    只认「@ 之前截图里没有」的文字，聊天内容一律剔除。
    """

    def key(text):
        return re.sub(r"\s+", "", text)

    fresh = sorted(
        (
            (text, pt)
            for text, pt in current
            if key(text)
            and not key(text).startswith(("@", "＠"))
            and not any(
                key(text) == key(old) and abs(pt[0] - p[0]) <= 12 and abs(pt[1] - p[1]) <= 12
                for old, p in baseline
            )
        ),
        key=lambda item: (item[1][1], item[1][0]),
    )

    rows = []

    for text, (_x, y) in fresh:
        if rows and abs(rows[-1][1] - y) <= 10:
            rows[-1][0].append(text)
        else:
            rows.append(([text], y))

    return [texts for texts, _y in rows]


# 输入框 Name 里会话名之外的界面装饰。尾巴（「长按鼠标 语音输入」一族）直接用库里的
# 同一个正则，微信改文案时跟着库一起更新。
_NAME_DECORATIONS = (
    CHAT_NAME_TAIL,
    re.compile(r"^(?:发送给|发消息给)[:：]?"),
    re.compile(r"(?:的聊天输入框|聊天输入框|输入框|[-—·]微信)$"),
    re.compile(r"[（(]\d+[)）]$"),
)


def _match_session_name(e_name: str, target_name: str) -> bool:
    """逐层剥掉已知的界面装饰，剩下的会话名必须和目标完全相等（不做包含匹配）。"""

    def norm(value):
        return re.sub(r"[\s\u2005\u3000\u200b]+", "", str(value or "")).casefold()

    current, target = norm(e_name), norm(target_name)
    if not target:
        return False
    seen = set()
    while current and current not in seen:
        if current == target:
            return True
        seen.add(current)
        for pattern in _NAME_DECORATIONS:
            stripped = pattern.sub("", current)
            if stripped != current:
                current = stripped
                break
    return False


def _dismiss(gui_input):
    """Esc 撤掉弹层 + 清空输入框，别留半截 @ 在输入框里。"""

    try:
        gui_input.key(0x1B)

        gui_input.key(0x41, ctrl=True)

        gui_input.key(0x2E)

    except Exception:  # noqa: BLE001
        pass


def _input_value(e):
    """回读输入框里的真实文本（只认 UIA ValuePattern），读不到返回 None。

    Name 是「会话名 + 占位符」，不是框里的内容，不能拿来判断草稿。
    @ 选中人之后，输入框里的 mention 会表示成一个对象替换符 `\\ufffc`，
    所以「值里出现 \\ufffc」就等于「真的点到人了」。
    """

    if e is None:
        return None

    try:
        value = e.GetValuePattern().Value

    except Exception:  # noqa: BLE001
        return None

    return None if value is None else str(value)


def _input_owner(uia, e):
    """输入框属于哪个会话：独立聊天窗的输入框 Name 只是「输入」，会话名在根窗口上。"""

    win = getattr(uia, "_win", None)
    if win is not None and getattr(win, "ClassName", "") in CHAT_WINDOW_CLASSES:
        return getattr(win, "Name", "")
    return getattr(e, "Name", "")


def _get_matched_chat_input(uia, target_name: str, max_retries: int = 4, interval: float = 0.1):
    """Wait for and retrieve the chat_input_field matching target_name with retries."""

    if uia is None or not target_name:
        return None

    for attempt in range(max_retries):
        try:
            e = uia._chat_input()

            # 新版 AutomationId 是点分路径，末段才是 chat_input_field
            aid = str(getattr(e, "AutomationId", "") or "").rsplit(".", 1)[-1]

            if e is not None and aid == "chat_input_field":
                if _match_session_name(_input_owner(uia, e), target_name):
                    return e

        except Exception:
            pass

        if attempt < max_retries - 1:
            time.sleep(interval)

    return None


def _bound_gui(wx, db):
    """GUI 必须绑在已验证账号的数据库上；窗口进程失效时库会抛错，那也是没发出去。"""

    gui = wx._gui

    try:
        bound = gui._get_db() is db

    except Exception as exc:
        raise WeChatUIDown(f"{exc}，未发送") from exc

    if not bound:
        raise SendNotDelivered("GUI 回读数据库没有绑定已验证账号，未发送")

    return gui


def _open_input(gui, name, what):
    """打开目标会话并拿到 Name 对得上的输入框，返回 (uia, 输入框)。

    第一次对不上（或输入框整个不见了，比如窄窗口里没能带回聊天页）时，按库自己的办法
    恢复一次：强制重新热激活 UIA、点回「微信」栏、重新打开目标会话；还不行就不发。
    """

    uia = None

    for attempt in range(2):
        uia = gui._get_uia(refresh=True) if attempt else gui._get_uia()

        if uia is None:
            raise WeChatUIDown("UIA不可用，拒绝降级鼠标发送，未发送")

        if attempt:
            try:
                uia.back_to_chat_tab()

            except Exception:  # noqa: BLE001
                pass

        already_open = False

        if not attempt:
            try:
                already_open = _match_session_name(uia.current_chat(), name)

            except Exception:  # noqa: BLE001
                pass

        if not already_open and not gui.open_chat(name, exact=True):
            continue

        e = _get_matched_chat_input(uia, name)

        if e is not None:
            return uia, e

    try:
        raw_e = uia._chat_input()

    except Exception:  # noqa: BLE001
        raw_e = None

    raise (WeChatUIDown if raw_e is None else SendNotDelivered)(
        f"UIA输入框与目标{what}不匹配(got={repr(getattr(raw_e, 'Name', None))}, expect={repr(name)})，未发送"
    )


def _uia_send_text(gui, uia, name, text, what):
    """UIA 粘贴 + 回读 + 回车。内容没落进输入框就恢复会话再试一次，仍不行抛 SendNotDelivered。"""

    for attempt in range(2):
        if uia.send_text(text):
            return

        if getattr(uia, "_send_attempted", False):
            # 回车可能已经投递出去了，不能当成没发
            raise RuntimeError(f"{what}回车已投递但未确认，状态不确定，禁止自动重试")

        if not attempt:
            uia, _e = _open_input(gui, name, what)

    raise SendNotDelivered(f"{what}内容没落进输入框，未发送")


def _watermark(db, chat):
    before = {_row_key(m) for m in db.get_messages(chat, limit=30)}

    return before, max((seq for seq, _ in before), default=0)


def _is_new_text(m, text, me, before, max_before):
    """回读的这行是不是本条：本账号发的、水位之后的新行、正文（忽略空白）对得上。"""

    norm_text = "".join(str(text or "").split())

    body = "".join(str(m.get("content") or "").split())

    return (
        (
            m.get("content") == text
            or body == norm_text
            or (len(norm_text) >= 10 and norm_text[:30] in body)
        )
        and str(m.get("sender_username") or "") == me
        and _row_key(m) not in before
        and int(m.get("sort_seq") or 0) >= max_before
    )


def _wait_receipt(db, chat, match, seconds=RECEIPT_SECONDS, limit=50, wait=time.sleep):
    """按目标会话 ID 回读，每 RECEIPT_POLL 秒看一次、最多等 seconds 秒；返回第一条匹配的消息或 None。"""

    deadline = time.monotonic() + seconds

    while True:
        for m in db.get_messages(chat, limit=limit):
            if match(m):
                return m

        if time.monotonic() >= deadline:
            return None

        wait(RECEIPT_POLL)


def _row_key(m):
    return int(m.get("sort_seq") or 0), int(m.get("local_id") or 0)


class Batch:
    """一次回复里几条气泡（文字、@、表情、附件）共用的核对结果：会话名和本账号 wxid 只查一次，
    后一条的水位直接用前一条回读到的那行。只在一次回复内用，发送之间没有别的发送插进来。"""

    def __init__(self):
        self._names = {}
        self._me = None
        self._last = {}  # 会话 -> 上一条回读到的 (sort_seq, local_id)

    def name(self, db, chat):
        if chat not in self._names:
            resolve = resolve_group_name if chat.endswith("@chatroom") else resolve_private_name
            self._names[chat] = resolve(db, chat)
        return self._names[chat]

    def me(self, db):
        if self._me is None:
            self._me = str(db.get_self_info().get("username") or "")
        return self._me

    def watermark(self, db, chat):
        """(发送前已有的行, 最大 sort_seq)；回复里已经回读过一条就只认它之后的。"""
        last = self._last.get(chat)
        return ({last}, last[0]) if last else _watermark(db, chat)

    def landed(self, chat, m):
        self._last[chat] = _row_key(m)


def _display(contact):
    return str(contact.get("remark") or contact.get("nick_name") or "").strip()


def _verified_name(db, uid, name_of):
    """uid → 会话名，且这个名字在通讯录里只指向 uid：任何一步对不上都返回 None（不发）。

    WeChatDB.search_contact 是 LIKE 模糊查询、每次最多 50 条，所以不拿空串当「全部联系人」，
    而是先按 uid 精确找到本人，再按名字查一遍，看同名（显示名或群昵称）的是不是只有它。
    """
    try:
        own = [c for c in db.search_contact(uid) or [] if c.get("username") == uid]
        if len(own) != 1:
            return None
        name = name_of(own[0])
        if not name or name == uid:
            return None
        same = [
            c
            for c in db.search_contact(name) or []
            if _display(c) == name
            or (
                str(c.get("username") or "").endswith("@chatroom")
                and str(c.get("nick_name") or "").strip() == name
            )
        ]
    except Exception:
        return None
    return name if len(same) == 1 and same[0].get("username") == uid else None


def resolve_group_name(db, group_id):
    """群 ID → 唯一群名；重名（含与好友同名）或查不到就返回 None。"""
    if not isinstance(group_id, str) or not group_id.endswith("@chatroom"):
        return None
    return _verified_name(db, group_id, lambda c: str(c.get("nick_name") or "").strip())


def resolve_private_name(db, uid):
    """好友 ID → 唯一显示名（备注优先）；重名或查不到就返回 None。"""
    if not isinstance(uid, str) or not uid or uid.endswith("@chatroom"):
        return None
    return _verified_name(db, uid, _display)


@_gui_send
def send_wechat_group(wechat, db, chat, text, batch=None):
    """群名唯一映射 + 发送前水位 + GUI验证 + 指定群ID独立回读。batch：同一次回复的几条共用核对结果。"""

    batch = batch or Batch()

    if not send_allowed(str(chat)):
        raise SendNotDelivered("群聊未在精确ID发送许可名单中，未发送")

    if not text or not text.strip():
        raise SendNotDelivered("空消息，未发送")

    name = batch.name(db, chat)

    if not name:
        raise SendNotDelivered("群名映射无法唯一确认，未发送")

    me = batch.me(db)

    before, max_before = batch.watermark(db, chat)

    # 验证支持由正确账号的数据库完成；WxResponse 成功不能代替群ID回读。

    gui = _bound_gui(wechat, db)

    uia, _e = _open_input(gui, name, "群")

    _uia_send_text(gui, uia, name, text, "群")

    # 无论 GUI 返回如何，都独立检查明确的目标群 ID（不能仅靠名称）。

    sent = _wait_receipt(db, chat, lambda m: _is_new_text(m, text, me, before, max_before))

    if sent is None:
        raise RuntimeError("目标群数据库未确认本条新消息，状态不确定，禁止自动重试")

    batch.landed(chat, sent)

    return {"status": "成功"}


def _pick_member(gui, gui_input, uia, box, keyword, member, others):
    """唤起 @ 选择器、按 keyword 筛选、核对弹层里只剩目标本人后回车选中。

    回车之前选择器必须真的开着、而且只列出目标：否则回车会把「@关键词」当文字整段发进群。
    """
    import xiaoqi_mention as mention

    baseline = _mention_popup_items(gui, box)

    gui_input.key(0x32, shift=True)  # Shift+2：打出 @ 唤起选择器

    time.sleep(0.8)

    if gui.set_clipboard(keyword) is False:
        _dismiss(gui_input)

        raise SendNotDelivered("写剪贴板失败，未发送")

    gui_input.key(0x56, ctrl=True)  # VK_V：粘贴筛选词（支持中文与英文）原生筛选

    time.sleep(0.8)

    problem = mention.picker_problem(
        _picker_rows(baseline, _mention_popup_items(gui, box)), member, others
    )

    if problem:
        _dismiss(gui_input)

        raise SendNotDelivered(f"用「{keyword}」筛选后{problem}，未发送")

    gui_input.key(0x0D)  # VK_RETURN：选中弹层里唯一的那一项

    time.sleep(0.6)

    value = _input_value(uia._chat_input())

    if not (value or "").strip():
        # 草稿没了：回车可能把「@关键词」当文字发出去了
        raise RuntimeError(
            f"用「{keyword}」回车后输入框被清空，可能已把文字发出，状态不确定，禁止自动重试"
        )

    if value.count("\ufffc") != 1:
        _dismiss(gui_input)

        raise SendNotDelivered(
            f"用「{keyword}」筛选后没能选中成员（输入框里 {value.count(chr(0xFFFC))} 个成员块），未发送"
        )


@_gui_send
def send_wechat_group_at(wechat, db, chat, target, text, speaker="", batch=None):
    """名字解析成唯一成员 → 唯一筛选词唤起 @ 选择器 → 核对弹层 → 发送 → 按 at_list 回读核对。"""
    import xiaoqi_mention as mention

    batch = batch or Batch()

    if not send_allowed(str(chat)):
        raise SendNotDelivered("群聊未在精确ID发送许可名单中，未发送")

    name = batch.name(db, chat)

    if not name:
        raise SendNotDelivered("群名映射无法唯一确认，未发送")

    me = batch.me(db)

    roster = mention.members(db, chat)
    member = mention.resolve(db, chat, target, speaker=speaker, my_wxid=me, roster=roster)
    keyword = mention.picker_keyword(db, chat, member, my_wxid=me, roster=roster)
    others = [m for m in roster if m["uid"] not in (member["uid"], me)]

    gui = _bound_gui(wechat, db)

    gui_input = getattr(gui, "_input", None)

    if not (
        callable(getattr(gui_input, "key", None))
        and callable(getattr(gui, "set_clipboard", None))
        and callable(getattr(gui, "click_send", None))
    ):
        # 没法真点名：交给调用方按纯文字发
        raise mention.MentionError("当前微信输入器不支持@选择器")

    before, max_before = batch.watermark(db, chat)

    uia, entry = _open_input(gui, name, "群")

    clean_text = re.sub(r"^@[^\s\u2005]+\s*", "", str(text or "")).strip()

    gui.focus_input()

    try:
        entry.SendKeys("{Ctrl}a{Delete}", waitTime=0.05)

    except Exception:  # noqa: BLE001
        pass

    _dismiss(gui_input)

    time.sleep(0.15)

    try:
        box = gui.get_input_box()

    except Exception:  # noqa: BLE001
        box = None

    _pick_member(gui, gui_input, uia, box, keyword, member, others)

    if clean_text:
        if gui.set_clipboard(clean_text) is False:
            _dismiss(gui_input)

            raise SendNotDelivered("写剪贴板失败，未发送")

        gui_input.key(0x56, ctrl=True)

        time.sleep(0.4)

    if not gui.click_send():
        entry = uia._chat_input()

        if (_input_value(entry) or "").strip():
            # 草稿还在框里：click_send 的像素判断没过，用 UIA 回车补一次
            try:
                entry.SendKeys("{Enter}", waitTime=0.1)

            except Exception:  # noqa: BLE001
                pass

            time.sleep(0.5)

            if (_input_value(entry) or "").strip():
                _dismiss(gui_input)

                raise SendNotDelivered("点击发送失败，草稿还在输入框里，未发送")

    # 回读比的是真正粘进去的那段（开头的「@名字」已被剥掉，由选择器生成）
    norm_text = "".join(clean_text.split())

    def is_sent(m):
        body = "".join(str(m.get("content") or "").split())
        return (
            str(m.get("sender_username") or "") == me
            and _row_key(m) not in before
            and int(m.get("sort_seq") or 0) >= max_before
            # @ 消息读回来会带「@昵称」前缀，所以认「正文在末尾」
            and (body.endswith(norm_text) or (len(norm_text) >= 6 and norm_text[:20] in body))
        )

    sent = _wait_receipt(db, chat, is_sent)

    if not sent:
        raise RuntimeError("目标群数据库未确认本条@新消息，状态不确定，禁止自动重试")

    batch.landed(chat, sent)

    at_ids = [str(x) for x in (sent.get("at_list") or [])]
    if at_ids and member["uid"] not in at_ids:
        print("警告：@ 回读目标不一致", member["uid"], at_ids, flush=True)

    return {"status": "成功", "uid": member["uid"], "at_list": at_ids}


@_gui_send
def send_wechat_private(wechat, db, uid, text, batch=None):

    batch = batch or Batch()

    if not send_allowed(str(uid)):
        raise SendNotDelivered("私聊未在精确ID发送许可名单中，未发送")

    if not text or not text.strip():
        raise SendNotDelivered("空消息，未发送")

    name = batch.name(db, uid)

    if not name:
        raise SendNotDelivered("私聊联系人无法唯一验证，未发送")

    me = batch.me(db)

    before, max_before = batch.watermark(db, uid)

    gui = _bound_gui(wechat, db)

    u, _e = _open_input(gui, name, "私聊")

    _uia_send_text(gui, u, name, text, "私聊")

    sent = _wait_receipt(db, uid, lambda m: _is_new_text(m, text, me, before, max_before))

    if sent is None:
        raise RuntimeError("私聊目标ID数据库回读不确定，禁止重试")

    batch.landed(uid, sent)

    return True


def _attach_db(wx, db):
    """把已验证账号的 WeChatDB 塞进 GUI 的回读缓存（键和库自己算的一致）。"""

    gui = wx._gui

    from wechatauto.db import auto_detect_db_dir

    db_root = str(Path(auto_detect_db_dir()).resolve())

    pid = gui._get_pid(gui.main_hwnd)

    gui._cached_db = db

    gui._cached_db_key = (gui.main_hwnd, pid, db_root, db.account)


def bind_gui_database(wx, db):
    """GUI 回读用已验证账号的库，并记成当前绑定（语音和点歌复用）。"""

    _attach_db(wx, db)

    global _BOUND
    _BOUND = (wx, db)


class _WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.UINT),
        ("flags", wintypes.UINT),
        ("showCmd", wintypes.UINT),
        ("ptMinPosition", wintypes.POINT),
        ("ptMaxPosition", wintypes.POINT),
        ("rcNormalPosition", wintypes.RECT),
    ]


def wechat_windows():
    """可见的微信顶层窗口 [(hwnd, 宽, 高, 标题)]；最小化的按还原后的大小算。"""

    import psutil

    user32 = ctypes.windll.user32
    pids = {
        p.pid
        for p in psutil.process_iter(["name"])
        if (p.info["name"] or "").lower() == "weixin.exe"
    }
    found = []

    def visit(hwnd, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and user32.IsWindowVisible(hwnd):
            rect = wintypes.RECT()
            if user32.IsIconic(hwnd):
                place = _WINDOWPLACEMENT(length=ctypes.sizeof(_WINDOWPLACEMENT))
                user32.GetWindowPlacement(hwnd, ctypes.byref(place))
                rect = place.rcNormalPosition
            else:
                user32.GetWindowRect(hwnd, ctypes.byref(rect))
            w, h = rect.right - rect.left, rect.bottom - rect.top
            if w > 150 and h > 150:
                title = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, title, 256)
                found.append((hwnd, w, h, title.value))
        return True

    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(visit)
    user32.EnumWindows(callback, 0)
    return found


def rebind(db):
    """重新绑定微信主窗口，返回新的 WeChat；没换成就抛错，调用方照旧用原来的。

    只认宽 ≥ MAIN_MIN_WIDTH 的窗口（只找到竖着的小窗抛 WeChatLoginScreen），
    绑上之后还要核对窗口进程开着的正是这个账号的库，核对不过不换。
    """

    windows = wechat_windows()
    wide = [w for w in windows if w[1] >= MAIN_MIN_WIDTH]
    if not wide:
        if any(w < h for _, w, h, _ in windows):
            raise WeChatLoginScreen("微信只剩登录/锁定小窗")
        raise WeChatUIDown("没找到可见的微信主窗口")
    from wechatauto import WeChat
    from wechatauto.guia import WeChatGUI

    # 独立聊天窗也可能很宽：标题是「微信」的才是主窗口，其次挑最大的
    hwnd = max(wide, key=lambda w: (w[3].strip() in MAIN_TITLES, w[1] * w[2]))[0]
    fresh = WeChat(db=db, gui=WeChatGUI(hwnd=hwnd))
    _attach_db(fresh, db)
    _bound_gui(fresh, db)
    bind_gui_database(fresh, db)
    return fresh


@_gui_send
def capture_expression(wx, db, chat, message):
    """Capture a newly received native sticker in its verified conversation."""

    from wechatauto.wx import Chat, _db_row_to_message

    name = (
        resolve_group_name(db, chat)
        if chat.endswith("@chatroom")
        else resolve_private_name(db, chat)
    )

    if not name:
        return None

    recent = db.get_messages(chat, limit=5)

    recent_ids = {m.get("local_id") for m in recent}

    if message.get("local_id") not in recent_ids:
        return None

    gui = wx._gui

    if gui._get_db() is not db or not gui.open_chat(name, exact=True):
        return None

    # 原始动图由 tools.fetch_emoji 按 CDN 地址先取；走到这里只剩界面截图兜底
    wrapper = _db_row_to_message(
        message, Chat(name, gui=gui, db=db), self_wxid=db.get_self_info()["username"], db=db
    )

    p = wrapper.capture(save_dir=str(Path(__file__).parent / "xiaoqi4_media_cache" / "expressions"))

    if p and Path(p).is_file() and Path(p).stat().st_size > 500:
        return p

    return None


@_gui_send
def _send_attachment(wx, db, chat, path, what, send_fallback, landed, batch, wait):
    """图片/文件共用：核对会话 → 粘贴附件回车 → 按目标会话 ID 等送达回执。"""

    batch = batch or Batch()

    if not send_allowed(chat):
        raise SendNotDelivered(f"目标会话未授权发送{what}，未发送")

    name = batch.name(db, chat)

    if not name:
        raise SendNotDelivered(f"无法确认{what}接收会话，未发送")

    gui = _bound_gui(wx, db)

    _uia, entry = _open_input(gui, name, f"{what}接收会话")

    box = None

    try:
        entry.SetFocus()

        rect = entry.BoundingRectangle

        box = (
            rect.left - gui.origin_x,
            rect.top - gui.origin_y,
            rect.right - gui.origin_x,
            rect.bottom - gui.origin_y,
        )

    except Exception:
        box = None

    _, before = batch.watermark(db, chat)

    me = batch.me(db)

    send_ok = False

    try:
        if box is not None and callable(getattr(gui, "_paste_attachment_and_send", None)):
            send_ok = bool(gui._paste_attachment_and_send(str(path), box=box))

    except Exception:
        send_ok = False

    # 库的 send_image/send_file 失败都发生在回车之前（窗口不可见、会话打不开、粘贴失败）
    if not send_ok and not send_fallback(gui)(str(path), who=name):
        raise SendNotDelivered(f"{what}发送未完成，未发送")

    sent = _wait_receipt(
        db,
        chat,
        lambda m: (
            int(m.get("sort_seq") or 0) > before and m.get("sender_username") == me and landed(m)
        ),
        seconds=MEDIA_RECEIPT_SECONDS,
        limit=20,
        wait=wait,
    )

    if sent is None:
        raise RuntimeError(f"{what}的送达回执尚未确认")

    batch.landed(chat, sent)


def send_wechat_image(wx, db, chat, path, batch=None, wait=time.sleep):
    """表情或生成的图片。wait 是等回执时用的等待（机器人传协作式等待，期间照常收消息）。"""

    _send_attachment(
        wx,
        db,
        chat,
        path,
        "图片",
        lambda gui: gui.send_image,
        lambda m: str(m.get("type")) in ("图片", "3", "动画表情", "47"),
        batch,
        wait,
    )


def send_wechat_file(wx, db, chat, path, batch=None, wait=time.sleep):
    """视频等文件，回执规则同图片。"""

    _send_attachment(
        wx, db, chat, path, "文件", lambda gui: gui.send_file, lambda m: True, batch, wait
    )

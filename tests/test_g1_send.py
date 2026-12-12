"""g1：发送与 @ 人（输入框核对、恢复、@ 选择器核对、SendNotDelivered 契约、@ 频控持久化）。"""

import sqlite3
import tempfile
from contextlib import closing
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import xiaoqi_mention as mention
import xiaoqi_social_graph as social_graph
import xiaoqi_transport as transport

CHIP = chr(0xFFFC)
ROOM = "room@chatroom"
GROUP = "三幻-战区分红内部群"
TAIL = "长按鼠标 语音输入"


class MatcherTests(unittest.TestCase):
    def test_known_decorations_are_ignored(self):
        match = transport._match_session_name
        self.assertTrue(match(GROUP + TAIL, GROUP))  # 10-29 21:11 日志原样
        self.assertTrue(match("文件传输助手按住鼠标 语音输入文字", "文件传输助手"))
        self.assertTrue(match("测试小鲸鱼群语音输入文字", "测试小鲸鱼群"))
        self.assertTrue(match("测试小鲸鱼群 长按鼠标语音输入", "测试小鲸鱼群"))
        self.assertTrue(match("发送给：测试小鲸鱼群", "测试小鲸鱼群"))
        self.assertTrue(match("测试小鲸鱼群(12)" + TAIL, "测试小鲸鱼群"))
        self.assertTrue(match(GROUP, GROUP))

    def test_other_conversations_never_match(self):
        match = transport._match_session_name
        self.assertFalse(match(GROUP + "2" + TAIL, GROUP))
        self.assertFalse(match(GROUP + TAIL, "三幻-战区"))  # 不做包含匹配
        self.assertFalse(match("测试小鲸鱼群" + TAIL, "测试小鲸鱼"))
        self.assertFalse(match("小鲸鱼" + TAIL, "测试小鲸鱼"))
        self.assertFalse(match(TAIL, ""))
        self.assertFalse(match(None, GROUP))
        self.assertFalse(match("", GROUP))


class FakeEdit:
    AutomationId = "chat_input_field"

    def __init__(self, world, name):
        self.world, self.Name = world, name

    def GetValuePattern(self):
        return SimpleNamespace(Value=self.world.value)

    def SendKeys(self, keys, waitTime=0):
        if keys.startswith("{Ctrl}a"):
            self.world.value = ""


class World:
    """一个最小的「微信」：一个群、一个输入框、一个 @ 选择器、一个按群 ID 回读的库。"""

    def __init__(self, input_name=GROUP + TAIL, members=None, cards=None):
        self.input_name = input_name
        self.input_missing_until_refresh = False
        self.paste_lands = True
        self.value = ""
        self.clipboard = ""
        self.sent = []
        self.ops = []
        self.chat_ocr = [("琴酒", 40, 60, 40, 16), ("今晚开黑吗", 40, 90, 80, 16)]
        self.picker = None  # 筛选后选择器里列出的名字；None 表示选择器没弹出来
        self.members = members or [
            {"username": "owner", "nick_name": "zh"},
            {"username": "rabbit", "nick_name": "兔"},
        ]
        self.cards = cards or {"owner": "琴酒"}
        self.db = SimpleNamespace(
            search_contact=lambda q: [{"username": ROOM, "nick_name": GROUP}],
            get_self_info=lambda: {"username": "bot"},
            get_messages=self.rows,
            get_group_members=lambda chat: self.members,
        )
        self.uia = self.make_uia()
        self.gui = SimpleNamespace(
            _get_db=lambda: self.db,
            _get_uia=self.get_uia,
            open_chat=lambda name, exact: self.ops.append(("open", name)) or True,
            focus_input=lambda: True,
            get_input_box=lambda: (0, 600, 400, 700),
            ocr=self.ocr,
            set_clipboard=self.set_clipboard,
            click_send=self.click_send,
            right_pane_left=0,
            render_w=400,
            render_h=800,
            _input=SimpleNamespace(key=self.key),
        )
        self.wx = SimpleNamespace(_gui=self.gui)

    def make_uia(self):
        def chat_input():
            if self.input_missing_until_refresh:
                return None
            return FakeEdit(self, self.input_name)

        def send_text(text):
            uia._send_attempted = False
            if not self.paste_lands:
                return False
            uia._send_attempted = True
            self.sent.append(text)
            return True

        uia = SimpleNamespace(
            _chat_input=chat_input,
            current_chat=lambda: transport.CHAT_NAME_TAIL.sub("", self.input_name).strip(),
            send_text=send_text,
            back_to_chat_tab=lambda: self.ops.append(("back",)) or True,
            _send_attempted=False,
        )
        return uia

    def get_uia(self, refresh=False):
        if refresh:
            self.ops.append(("refresh",))
            self.input_missing_until_refresh = False
        return self.uia

    def rows(self, chat, limit=30):
        assert chat == ROOM
        return [
            {"sort_seq": i + 1, "local_id": i + 1, "sender_username": "bot", "content": text}
            for i, text in enumerate(self.sent)
        ]

    def set_clipboard(self, text):
        self.clipboard = text
        return True

    def key(self, vk, ctrl=False, shift=False):
        self.ops.append(("key", vk, ctrl, shift))
        if vk == 0x32 and shift:
            self.value += "@"
        elif vk == 0x56 and ctrl:
            self.value += self.clipboard
        elif vk == 0x2E or vk == 0x1B:
            self.value = "" if vk == 0x2E else self.value
        elif vk == 0x0D:
            if self.value.startswith("@") and self.picker:
                self.value = CHIP  # 选中弹层里高亮的人
            elif self.value:
                self.sent.append(self.value)  # 选择器没开：回车把文字发出去了
                self.value = ""

    def picker_open(self):
        return self.value.startswith("@") and self.picker is not None

    def ocr(self, box):
        items = list(self.chat_ocr)
        if self.picker_open():
            items += [(name, 20, 400 + 40 * i, 60, 18) for i, name in enumerate(self.picker)]
        return items

    def click_send(self):
        if not self.value:
            return False
        self.sent.append(self.value.replace(CHIP, "@琴酒 "))
        self.value = ""
        return True


class TransportBase(unittest.TestCase):
    def setUp(self):
        for target, value in (
            (transport, "send_allowed"),
            (transport.time, "sleep"),
        ):
            patcher = patch.object(
                target,
                value,
                (lambda *a, **k: True) if value == "send_allowed" else (lambda *_: None),
            )
            patcher.start()
            self.addCleanup(patcher.stop)


class GroupTextTests(TransportBase):
    def test_tail_in_input_name_no_longer_blocks_group_send(self):
        w = World()
        self.assertEqual(transport.send_wechat_group(w.wx, w.db, ROOM, "hello"), {"status": "成功"})
        self.assertEqual(w.sent, ["hello"])

    def test_wrong_group_is_not_delivered(self):
        w = World(input_name="三幻-战区分红内部群2" + TAIL)
        with self.assertRaises(transport.SendNotDelivered):
            transport.send_wechat_group(w.wx, w.db, ROOM, "hello")
        self.assertEqual(w.sent, [])

    def test_missing_input_recovers_once_by_reopening(self):
        w = World()
        w.input_missing_until_refresh = True
        self.assertEqual(transport.send_wechat_group(w.wx, w.db, ROOM, "hello"), {"status": "成功"})
        self.assertIn(("refresh",), w.ops)
        self.assertIn(("back",), w.ops)
        self.assertIn(("open", GROUP), w.ops)

    def test_missing_input_after_recovery_raises_not_delivered(self):
        w = World()
        w.uia._chat_input = lambda: None
        with self.assertRaisesRegex(transport.WeChatUIDown, "got=None"):
            transport.send_wechat_group(w.wx, w.db, ROOM, "hello")

    def test_paste_not_landing_is_not_delivered(self):
        w = World()
        w.paste_lands = False
        with self.assertRaisesRegex(transport.SendNotDelivered, "没落进输入框"):
            transport.send_wechat_group(w.wx, w.db, ROOM, "hello")

    def test_enter_attempted_but_unconfirmed_stays_uncertain(self):
        w = World()
        w.rows = lambda chat, limit=30: []
        w.db.get_messages = w.rows
        with self.assertRaises(RuntimeError) as ctx:
            transport.send_wechat_group(w.wx, w.db, ROOM, "hello")
        self.assertNotIsInstance(ctx.exception, transport.SendNotDelivered)

    def test_dead_window_handle_is_not_delivered(self):
        w = World()

        def dead():
            raise RuntimeError("微信窗口进程已失效或变化，请重新绑定窗口")

        w.gui._get_db = dead
        with self.assertRaisesRegex(transport.SendNotDelivered, "进程已失效"):
            transport.send_wechat_group(w.wx, w.db, ROOM, "hello")


class WindowReleaseTests(TransportBase):
    """库为发送最小化的窗口要在「一批发完」后还原一次，不能每条气泡都还原。"""

    def test_blockers_are_restored_once_after_the_batch(self):
        import threading

        w = World()
        released = threading.Event()
        calls = []
        w.gui.release_foreground = lambda: calls.append("release") or released.set()
        w.gui._last_visible_ok = True
        with patch.object(transport, "RELEASE_AFTER", 0.3):
            transport.send_wechat_group(w.wx, w.db, ROOM, "第一条")
            transport.send_wechat_group(w.wx, w.db, ROOM, "第二条")
            self.assertEqual(calls, [])  # 两条之间不还原
            self.assertTrue(released.wait(3))
        self.assertEqual(calls, ["release"])
        self.assertFalse(w.gui._last_visible_ok)  # 下次发送重新最小化遮挡窗口


class ContactMappingTests(unittest.TestCase):
    """search_contact 和真库一样是 LIKE 模糊查询、最多 50 条。"""

    def db(self, contacts):
        def search(keyword):
            hits = [
                c
                for c in contacts
                if any(keyword in str(c.get(k) or "") for k in ("username", "nick_name", "remark"))
            ]
            return hits[:50]

        return SimpleNamespace(search_contact=search)

    def test_contacts_beyond_the_first_50_still_resolve(self):
        contacts = [{"username": f"wxid_{i}", "nick_name": f"路人{i}"} for i in range(80)]
        contacts.append({"username": ROOM, "nick_name": GROUP})
        contacts.append({"username": "zh_owner", "nick_name": "zh", "remark": "老大"})
        db = self.db(contacts)
        self.assertEqual(transport.resolve_group_name(db, ROOM), GROUP)
        self.assertEqual(transport.resolve_private_name(db, "zh_owner"), "老大")

    def test_same_display_name_anywhere_refuses(self):
        db = self.db(
            [
                {"username": ROOM, "nick_name": GROUP},
                {"username": "friend", "nick_name": "x", "remark": GROUP},
                {"username": "a", "nick_name": "兔"},
                {"username": "b", "nick_name": "兔"},
            ]
        )
        self.assertIsNone(transport.resolve_group_name(db, ROOM))
        self.assertIsNone(transport.resolve_private_name(db, "a"))


class PickerKeywordTests(unittest.TestCase):
    def keyword(self, members, cards, uid):
        db = SimpleNamespace(get_group_members=lambda chat: members)
        with patch("xiaoqi_social_graph._load_chatroom_cards", return_value=cards):
            member = next(m for m in mention.members(db, ROOM) if m["uid"] == uid)
            return mention.picker_keyword(db, ROOM, member, my_wxid="bot")

    def test_short_latin_nick_loses_to_chinese_card(self):
        # 10-29 21:40：「zh」按拼音首字母能筛出一堆人
        members = [{"username": "owner", "nick_name": "zh"}, {"username": "a", "nick_name": "张华"}]
        self.assertEqual(self.keyword(members, {"owner": "琴酒"}, "owner"), "琴酒")

    def test_short_latin_only_label_is_refused(self):
        members = [{"username": "owner", "nick_name": "zh"}, {"username": "a", "nick_name": "张华"}]
        with self.assertRaises(mention.MentionError):
            self.keyword(members, {}, "owner")

    def test_short_latin_nick_is_used_when_no_name_spells_like_it(self):
        # 测试小鲸鱼群：只有 zh、Tuwi、大肥鱼，没人的拼音/首字母含 zh
        members = [
            {"username": "owner", "nick_name": "zh"},
            {"username": "a", "nick_name": "Tuwi🍥"},
        ]
        self.assertEqual(self.keyword(members, {}, "owner"), "zh")

    def test_contained_label_is_skipped_and_long_latin_is_last_resort(self):
        members = [
            {"username": "owner", "nick_name": "Tuwi"},
            {"username": "a", "nick_name": "琴酒的狗"},
        ]
        self.assertEqual(self.keyword(members, {"owner": "琴酒"}, "owner"), "Tuwi")


class GroupAtTests(TransportBase):
    def setUp(self):
        super().setUp()
        self.world = World()
        patcher = patch(
            "xiaoqi_social_graph._load_chatroom_cards",
            side_effect=lambda chat, db=None: self.world.cards,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def send(self):
        w = self.world
        return transport.send_wechat_group_at(w.wx, w.db, ROOM, "琴酒", "出来冒个泡")

    def test_single_matching_row_is_selected_and_sent(self):
        w = self.world
        w.picker = ["琴酒"]
        result = self.send()
        self.assertEqual(result["uid"], "owner")
        self.assertEqual(w.clipboard, "出来冒个泡")
        self.assertEqual(w.sent, ["@琴酒 出来冒个泡"])

    def test_closed_picker_never_presses_enter(self):
        # 那条带里本来就有发言人「琴酒」，旧代码会把它当成「弹层里有人」然后回车
        w = self.world
        w.picker = None
        with self.assertRaisesRegex(transport.SendNotDelivered, "弹层里没人"):
            self.send()
        self.assertNotIn(0x0D, [op[1] for op in w.ops if op[0] == "key"])
        self.assertEqual(w.sent, [])
        self.assertEqual(w.value, "")

    def test_other_member_in_picker_is_refused(self):
        w = self.world
        w.picker = ["琴酒", "兔"]
        with self.assertRaisesRegex(transport.SendNotDelivered, "还有别人"):
            self.send()
        self.assertEqual(w.sent, [])

    def test_unrecognised_row_is_refused(self):
        w = self.world
        w.picker = ["张华"]
        with self.assertRaisesRegex(transport.SendNotDelivered, "没认出目标"):
            self.send()
        self.assertEqual(w.sent, [])

    def test_enter_that_clears_the_box_is_uncertain(self):
        w = self.world
        w.picker = ["琴酒"]
        original = w.key

        def key(vk, ctrl=False, shift=False):
            if vk == 0x0D:
                w.sent.append(w.value)
                w.value = ""
                return
            original(vk, ctrl, shift)

        w.gui._input = SimpleNamespace(key=key)
        with self.assertRaises(RuntimeError) as ctx:
            self.send()
        self.assertNotIsInstance(ctx.exception, transport.SendNotDelivered)


class SocialDbTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "social.sqlite3"

    def test_rate_limit_is_5_per_hour_60s_apart_and_survives_restart(self):
        now = [10_000.0]
        with patch("time.time", lambda: now[0]):
            for _ in range(5):
                self.assertEqual(
                    social_graph.check_at_permission(ROOM, db_path=self.path), (True, "")
                )
                social_graph.record_at_usage(ROOM, db_path=self.path)
                self.assertEqual(
                    social_graph.check_at_permission(ROOM, db_path=self.path), (False, "cooldown")
                )
                now[0] += 59
                self.assertFalse(social_graph.check_at_permission(ROOM, db_path=self.path)[0])
                now[0] += 2
            self.assertEqual(
                social_graph.check_at_permission(ROOM, db_path=self.path), (False, "hourly_limit")
            )
            self.assertTrue(
                social_graph.check_at_permission("other@chatroom", db_path=self.path)[0]
            )
            # 计数在库里：换一个连接（等同重启）照样拦
            with closing(sqlite3.connect(self.path)) as conn, conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM at_usage").fetchone()[0], 5)
            now[0] = 10_000.0 + 3601
            self.assertTrue(social_graph.check_at_permission(ROOM, db_path=self.path)[0])


if __name__ == "__main__":
    unittest.main()

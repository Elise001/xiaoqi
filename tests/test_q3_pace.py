"""第三轮 q3：该开口才开口、开口说得少。被嫌话多就收着、插话看这句有没有梗、同一人连说合成一次回、
没配文的图只接有梗的。例子取自 10-31 晚上大群的真实聊天。"""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from support import IsolatedCase

import xiaoqi_debounce as debounce
import xiaoqi_engagement as engagement
import xiaoqi_heart as heart
import xiaoqi_identity as identity
import xiaoqi_inbox as inbox
import xiaoqi_media_context as media_context
from xiaoqi_common import now_local
from xiaoqi_queue import queue_connection

ROOM = "10000000001@chatroom"
ME = "wxid_bot"
OWNER = "wxid_demo_owner"
CAT = "wxid_demo_cat"
T0 = datetime(2026, 10, 31, 21, 0).timestamp()


class Bot:
    """route_burst 要用到的那几样：队列、接话窗口、防抖池、设置。"""

    def __init__(self, qc):
        self.groups = {ROOM: "三幻-战区分红内部群"}
        self.chats = {}
        self.s = {"reply_to_mention": True, "proactive_enabled": True}
        self.q = {
            "group_unmentioned_replies": True,
            "group_unmentioned_min_interval_seconds": 600,
            "group_ambient_max_per_hour": 5,
        }
        self.qc = qc
        self.engagement = engagement.EngagementTracker()
        self.debouncer = debounce.MessageDebouncer()
        self.my_wxid = ME
        self.member_names = {}
        self.db = None
        self.now = now_local()

    def my_names(self):
        return tuple(identity.ALIASES) + (identity.name(),)

    def name_of(self, uid):
        return self.groups.get(uid, uid)


class PaceCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        identity.bind({"nick_name": "大肥鱼"})
        self.qc = queue_connection()
        self.addCleanup(self.qc.close)
        self.bot = Bot(self.qc)
        self.clock = T0
        self.stack.enter_context(patch.object(inbox, "other_names", lambda b, c: ("琴酒", "小火")))
        self.stack.enter_context(patch.object(inbox, "_roll", lambda: 0.99))
        # 收着到什么时候、心算预算时的"现在"都按这里的钟走
        clock = SimpleNamespace(time=lambda: self.clock)
        for module in (engagement, heart):
            self.stack.enter_context(patch.object(module, "time", clock))
        self.stack.enter_context(
            patch.object(engagement.EngagementTracker, "_now", staticmethod(self._now))
        )

    def _now(self, value=None):
        return self.clock if value is None else float(value)

    def say(self, who, text, after=5.0, quote=""):
        """群里 who 说了一句，过 after 秒路由。返回这句排上的任务 (kind, engaged, payload) 或 None。"""
        self.clock += after
        self.bot.now = datetime.fromtimestamp(self.clock, now_local().tzinfo)
        m = {"sender_username": who, "create_time": self.clock, "sort_seq": int(self.clock)}
        if quote:
            m["_quote_chatusr"] = quote
        if text.startswith("@大肥鱼"):
            m["at_list"] = [ME]
        self.bot.debouncer.add(ROOM, who, text, m, int(self.clock), self.clock, now=self.clock)
        before = self.qc.execute("SELECT COALESCE(MAX(id),0) FROM jobs").fetchone()[0]
        for burst in self.bot.debouncer.get_ready_bursts(now=self.clock + 5):
            inbox.route_burst(self.bot, burst)
        row = self.qc.execute(
            "SELECT kind,engaged,payload FROM jobs WHERE id>? ORDER BY id DESC", (before,)
        ).fetchone()
        return row and (row[0], bool(row[1]), row[2])

    def sent(self, who):
        """她把排着的都发了，最后一条是回 who 的。"""
        self.qc.execute("UPDATE jobs SET status='sent' WHERE status='queued'")
        self.bot.engagement.record_reply(ROOM, who, stamp=self.clock + 10)
        self.clock += 10


class HushTests(PaceCase):
    def test_words_that_mean_she_talks_too_much(self):
        for text in (
            "@大肥鱼 你话密了哦，小肥鱼",
            "你话太多了",
            "少说两句",
            "闭嘴吧你",
            "别刷屏了",
        ):
            self.assertTrue(engagement.told_quiet(text), text)
        for text in ("你电话多少", "这话多少有点道理", "话说回来今晚打谁", "说话算话"):
            self.assertFalse(engagement.told_quiet(text), text)

    def test_owner_says_she_talks_too_much(self):
        # 10-31 23:46 琴酒 @她"你话密了哦"，她嘴上说闭嘴，接着又连回两轮。现在：这条照回；
        # 之后续聊窗口关掉，接她话头说的不接、不插嘴；再 @ 她照接；二十分钟后恢复
        calm = heart.budget(ROOM, OWNER, "ambient", now=self.clock)["ambient_factor"]
        self.say(OWNER, "@大肥鱼 关处这梗是骂蠢还是骂菜")
        self.sent(OWNER)
        self.assertEqual(self.say(OWNER, "关处就是关畜，骂人的")[:2], ("mention", False))
        self.sent(OWNER)
        self.assertEqual(self.say(OWNER, "@大肥鱼 你话密了哦，小肥鱼")[:2], ("mention", False))
        self.assertTrue(engagement.hushed(ROOM, self.clock))
        self.assertEqual(heart.budget(ROOM, OWNER, "ambient")["ambient_factor"], 0.0)
        self.sent(OWNER)
        self.assertIsNone(self.say(OWNER, "用你战力区间和阵容做参考，骂的是阵容"))
        self.assertIsNone(self.say(OWNER, "你觉得呢？"))
        with patch.object(inbox, "_roll", lambda: 0.0):
            self.assertIsNone(self.say("wxid_x", "你们觉着大肥鱼还应该加强哪方面", after=700))
        self.assertEqual(self.say(OWNER, "@大肥鱼 我给你把网线拔了")[:2], ("mention", False))
        self.clock += engagement.HUSH_SECONDS
        self.assertFalse(engagement.hushed(ROOM, self.clock))
        self.assertEqual(heart.budget(ROOM, OWNER, "ambient")["ambient_factor"], calm)
        self.sent(OWNER)
        self.assertEqual(self.say(OWNER, "拔了你也回得来")[:2], ("mention", False))

    def test_hushed_reply_is_one_line_and_she_is_told_why(self):
        # 收着的时候：这轮最多一条，给她的消息后面附一行提示；提示是程序写的，不算他打的字
        import xiaoqi_memory as memory

        first = self.say(OWNER, "@大肥鱼 你话密了哦，小肥鱼")
        self.assertIn(inbox.HUSH_HINT, first[2])
        self.assertEqual(heart.budget(ROOM, OWNER, "mention", "嗯")["bubbles_max"], 1)
        self.sent(OWNER)
        payload = self.say(OWNER, "@大肥鱼 我给你把网线拔了")[2]
        self.assertIn(inbox.HUSH_HINT, payload)
        said, hints = memory.strip_inbox_hints(memory._newest(payload))
        self.assertEqual(hints, [inbox.HUSH_HINT])
        self.assertNotIn("嫌你话多", said)
        self.sent(OWNER)
        self.clock += engagement.HUSH_SECONDS
        self.assertNotIn(inbox.HUSH_HINT, self.say(OWNER, "@大肥鱼 拔了你也回得来")[2])


class AmbientInterestTests(PaceCase):
    def test_plain_lines_rarely_worth_chiming_in(self):
        names = self.bot.my_names()
        got = {
            text: engagement.ambient_interest(text, names)
            for text in (
                "你们觉着大肥鱼还应该加强哪方面",  # 说到她
                "有没有人知道今晚打谁？",  # 问大家
                "我焯了，我的耳朵",  # 在闹
                "还不如不出分",
                "对不起",
            )
        }
        self.assertEqual(list(got.values()), [1.0, 0.5, 0.3, 0.08, 0.0])
        plan = {"ambient_factor": 0.9}
        with (
            patch.object(heart, "budget", lambda *a, **k: plan),
            patch.object(inbox, "_roll", lambda: 0.2),
        ):
            self.assertTrue(inbox._ambient_roll(ROOM, got["你们觉着大肥鱼还应该加强哪方面"]))
            self.assertFalse(inbox._ambient_roll(ROOM, got["还不如不出分"]))

    def test_chimes_in_on_her_name_not_on_small_talk(self):
        with patch.object(inbox, "_roll", lambda: 0.3):
            self.assertIsNone(self.say(CAT, "那就真太低了"))
            self.assertEqual(self.say(OWNER, "你们觉着大肥鱼还应该加强哪方面")[0], "ambient")


class FoldTests(PaceCase):
    def test_same_person_twice_before_she_answers(self):
        # 10-31 22:16 猫头嘤隔 19 秒说了两句，她回了两次；第一条还没发出去时第二句到了，就合成一次回
        self.say(OWNER, "@大肥鱼 来唱一首")
        self.sent(OWNER)
        first = self.say(CAT, "大肥鱼的音色不行")
        self.assertEqual(first[0], "mention")
        kind, engaged, payload = self.say(CAT, "原唱其实没这么抽象", after=19)
        rows = self.qc.execute("SELECT status,detail FROM jobs WHERE speaker=?", (CAT,)).fetchall()
        self.assertEqual(rows[0], ("skipped", "合进他后一句一起回"))
        self.assertEqual((kind, engaged), ("mention", False))
        self.assertIn("音色不行", payload)
        self.assertIn("原唱其实没这么抽象", payload)

    def test_reply_already_going_out_is_left_alone(self):
        self.say(CAT, "@大肥鱼 你唱的什么")
        self.qc.execute("UPDATE jobs SET status='sending'")
        _, _, payload = self.say(CAT, "@大肥鱼 再来一首", after=8)
        self.assertNotIn("你唱的什么", payload)
        self.assertEqual(
            self.qc.execute("SELECT status FROM jobs ORDER BY id").fetchall(),
            [("sending",), ("queued",)],
        )


class MediaHookTests(PaceCase):
    SCREENSHOT = (
        "这是游戏截图，主要内容为一名银发角色持武器站立于夜景城市背景中。\n看不清：左下角小字"
    )
    PORTRAIT = "这是游戏截图／动漫角色立绘，蓝发女仆装少女躺卧姿态，背景模糊带光斑。\n看不清具体文字或数值。"
    CHAT_SHOT = (
        "游戏截图：角色“神木”立绘居中，界面含主菜单与聊天框。\n昵称：超级大鼠鼠\n"
        "聊天内容：「私聊 我对燎原火 ：嗨~我又回来了」"
    )
    MEME = "这是表情包图片＋蓝发女仆装动漫角色，双手张开，上方有文字“token来”。\ntoken来：token来"
    FAN_ART = "蓝发女仆装二次元角色被金币淹没，头顶气泡文字‘token太多用不完啦！’"
    CAPTION = "这是游戏/插画截图＋角色抱鲸鱼玩偶，配文“我没有偷懒，只是切到低功耗”。"

    def test_only_images_with_something_to_riff_on(self):
        for desc in (self.SCREENSHOT, self.PORTRAIT, self.CHAT_SHOT):
            self.assertFalse(media_context.has_hook(desc), desc[:20])
        for desc in (self.MEME, self.FAN_ART, self.CAPTION):
            self.assertTrue(media_context.has_hook(desc), desc[:20])

    def test_plain_screenshot_in_group_gets_no_reply(self):
        now = now_local()
        seen = (now - timedelta(seconds=30)).isoformat()
        for n, desc in enumerate((self.SCREENSHOT, self.MEME)):
            self.qc.execute(
                "INSERT INTO pending_media_sender(chat,sender,event_key,description,seen)"
                " VALUES (?,?,?,?,?)",
                (ROOM, f"u{n}", f"k{n}", desc, seen),
            )
        with patch.object(media_context.random, "random", lambda: 0.0):
            self.assertEqual(media_context.flush_uncaptioned(self.qc, now), [(ROOM, "u1")])


class LooseTurnTests(PaceCase):
    def test_answering_a_loose_line_does_not_make_his_next_line_for_her(self):
        # 场景 5890：她接了琴酒一句续聊（"没，只是"，其实在回大火），琴酒接着对大火说的下一句
        # 以前被当成"在回她"硬接；现在只算续聊
        t = engagement.EngagementTracker()

        def route(who, text, at):
            return engagement.classify(
                t, ROOM, who, text, has_mention="@大肥鱼" in text, my_wxid=ME, stamp=T0 + at
            )

        self.assertEqual(route(OWNER, "@大肥鱼 关处是骂人的", 0), ("mention", False))
        t.record_reply(ROOM, OWNER, stamp=T0 + 15)
        self.assertEqual(route("wxid_fire", "我以为在骂我呢", 20), (None, False))
        self.assertEqual(route(OWNER, "没，只是", 60), ("mention", True))
        t.record_reply(ROOM, OWNER, stamp=T0 + 70)
        self.assertEqual(
            route(OWNER, "用你战力区间和阵容做参考，骂的是阵容", 95), ("mention", True)
        )
        # 明确冲她说的那句她回了，紧接着的照旧算在回她
        self.assertEqual(route(OWNER, "@大肥鱼 那你说呢", 120), ("mention", False))
        t.record_reply(ROOM, OWNER, stamp=T0 + 130)
        self.assertEqual(route(OWNER, "行吧算你对", 140), ("mention", False))

    def test_classify_alone_closes_the_window_after_being_told(self):
        # 评测台只重放 classify：在 classify 里就要收住
        t = engagement.EngagementTracker()

        def route(text, at):
            return engagement.classify(
                t, ROOM, OWNER, text, has_mention="@大肥鱼" in text, my_wxid=ME, stamp=T0 + at
            )

        self.assertEqual(route("@大肥鱼 你话密了哦，小肥鱼", 0), ("mention", False))
        t.record_reply(ROOM, OWNER, stamp=T0 + 15)
        self.assertEqual(route("没，只是", 30), (None, False))
        self.assertEqual(route("@大肥鱼 我给你把网线拔了", 60), ("mention", False))


class StickerTurnTests(PaceCase):
    """原生表情（type 47）也是一句话：11-01 晚琴酒接着她"把米缸吃空了"回了个乞讨表情，她没看见。"""

    BEG = "群友发的表情：黄色卡通袋鼠形象，手持破碗和钱袋，下方文字‘该用户正在乞讨’"

    def sticker(self, who, seen, after=5.0):
        self.clock += after
        self.bot.now = datetime.fromtimestamp(self.clock, now_local().tzinfo)
        m = {"sender_username": who, "create_time": self.clock, "sort_seq": int(self.clock)}
        before = self.qc.execute("SELECT COALESCE(MAX(id),0) FROM jobs").fetchone()[0]
        with patch.object(self.bot.debouncer, "current_time", lambda: self.clock):
            inbox._sticker_turn(self.bot, ROOM, m, "k%d" % self.clock, who, "琴酒", "beg", seen)
        for burst in self.bot.debouncer.get_ready_bursts(now=self.clock + 5):
            inbox.route_burst(self.bot, burst)
        return self.qc.execute(
            "SELECT kind,engaged,payload,quote_media FROM jobs WHERE id>? ORDER BY id DESC",
            (before,),
        ).fetchone()

    def test_sticker_right_after_her_reply_is_answered_with_its_picture(self):
        self.assertEqual(self.say(OWNER, "@大肥鱼 你这两天吃了我6亿五千万的token了")[0], "mention")
        self.sent(OWNER)
        kind, engaged, payload, quote = self.sticker(OWNER, self.BEG)
        self.assertEqual((kind, bool(engaged)), ("mention", False))
        self.assertIn("该用户正在乞讨", payload)
        self.assertIn('"sent": true', quote)

    def test_stray_sticker_is_not_a_cue(self):
        self.assertIsNone(self.sticker(CAT, self.BEG))

    def test_unseen_sticker_still_counts_as_a_turn(self):
        self.say(OWNER, "@大肥鱼 在吗")
        self.sent(OWNER)
        self.assertIn("（发了个表情）", self.sticker(OWNER, "")[2])


class HerFoodTests(PaceCase):
    def test_token_talk_is_about_her(self):
        # 11-01 21:52 琴酒在群里打"token来"，插话系数只有 0.08，没接
        self.assertEqual(engagement.ambient_interest("token来"), 1.0)
        self.assertEqual(engagement.ambient_interest("这把Token拿满了"), 1.0)

    def test_token_meme_in_group_skips_the_coin(self):
        now = now_local()
        self.qc.execute(
            "INSERT INTO pending_media_sender(chat,sender,event_key,description,seen)"
            " VALUES (?,?,?,?,?)",
            (ROOM, OWNER, "k", MediaHookTests.MEME, (now - timedelta(seconds=30)).isoformat()),
        )
        with patch.object(media_context.random, "random", lambda: 0.99):
            self.assertEqual(media_context.flush_uncaptioned(self.qc, now), [(ROOM, OWNER)])

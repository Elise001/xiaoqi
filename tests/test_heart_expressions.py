"""学来的说法与口癖刹车：素材过滤、校验入库、只注入 active、口癖统计与禁令、token 记账。"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from support import IsolatedCase

import xiaoqi_heart as heart
import xiaoqi_learning as learning
import xiaoqi_memory as memory
from xiaoqi_heart import body, catchphrase, expressions, store

ROOM, OTHER, FRIEND = "room@chatroom", "other@chatroom", "wxid_friend"
T0 = datetime(2026, 10, 30, 15, 0).timestamp()

LEARNED = [
    {"situation": "对某件事十分惊叹时", "style": "我嘞个豆"},
    {"situation": "讽刺地附和", "style": "对对对"},
    {"situation": "调侃小火", "style": "小火又来了"},  # 人名
    {"situation": "叫人出来", "style": "@全体 出来"},
    {"situation": "被夸了", "style": "本鱼就是厉害"},  # 她自己说过
    {"situation": "对别人不满", "style": "你是不是想死"},  # 敌意
    {"situation": "想听歌", "style": "点歌 xx"},  # 冲她下的指令
    {"situation": "这一条的情境写得实在是太长了超过了二十个字", "style": "嗯"},
]


class FakeClient:
    def __init__(self, content, usage=None):
        self.calls = []
        self.content, self.usage = content, usage
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **options):
        self.calls.append(options)
        msg = SimpleNamespace(content=self.content, tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=self.usage)


class HeartCase(IsolatedCase):
    def turns(self, chat, rows, role="user"):
        with memory.connect() as c:
            c.executemany(
                "INSERT INTO turns(chat,role,body,stamp,sender) VALUES(?,?,?,?,?)",
                [
                    (chat, role, body_, datetime.fromtimestamp(ts).isoformat(), sender)
                    for ts, sender, body_ in rows
                ],
            )


class ExpressionTests(HeartCase):
    def test_learnable_drops_orders_her_and_hostile_lines(self):
        for raw in (
            "点歌 霍元甲",
            "画一张猫",
            "大肥鱼出列",
            "@大肥鱼 你话密了哦",
            "小肥鱼又在摸鱼",
            "「引用 大肥鱼：“关处是啥”」有个玩家叫关云长",
            "你是不是想死",
            "滚吧你",
            "[图片]",
        ):
            self.assertEqual(expressions.learnable(raw), "", raw)
        self.assertEqual(expressions.learnable("@燎原火 你没必要打高分"), "你没必要打高分")
        shot = "[发了图片/视频：这是游戏截图，显示角色详情界面。 / 名称：看不清]"
        self.assertEqual(expressions.learnable(shot, media=True), "[图]游戏截图，显示角色详情界面")

    def test_absorb_filters_names_hostile_orders_and_her_own_words(self):
        self.turns(ROOM, [(T0 - 900, "", "本鱼就是厉害，不服来比")], role="assistant")
        kept = expressions.absorb(ROOM, LEARNED, {"小火"}, now=T0)
        self.assertEqual(kept, [("对某件事十分惊叹时", "我嘞个豆"), ("讽刺地附和", "对对对")])
        with store.connect() as c:
            self.assertEqual(
                {r[0] for r in c.execute("SELECT status FROM expressions")}, {"pending"}
            )
        expressions.absorb(ROOM, LEARNED, {"小火"}, now=T0 + 10)
        with store.connect() as c:
            rows = c.execute("SELECT count, status FROM expressions").fetchall()
        self.assertEqual({tuple(r) for r in rows}, {(2, "active")})

    def test_injection_only_active_with_group_samples(self):
        expressions.absorb(ROOM, LEARNED[:2], set(), now=T0)
        heart.seen_group(ROOM, "wxid_1", "今天这把又输了", now=T0, name="小火")
        heart.seen_group(ROOM, "wxid_1", "点歌 晴天", now=T0, name="小火")
        block = heart.context(ROOM, FRIEND, "mention", "这也太惊叹了吧", now=T0 + 60)
        self.assertNotIn("学来的说法", block)  # 还是 pending
        self.assertIn("【这个群平时这么说话】今天这把又输了", block)
        self.assertNotIn("点歌", block)
        expressions.absorb(ROOM, LEARNED[:2], set(), now=T0 + 1)
        block = heart.context(ROOM, FRIEND, "mention", "这也太惊叹了吧", now=T0 + 60)
        self.assertIn("当对某件事十分惊叹时，说「我嘞个豆」", block)  # 不再是"时时"
        self.assertNotIn("只学长短", block)  # 说明在 STATIC_RULES 里
        private = heart.context(FRIEND, FRIEND, "private", "哇", now=T0 + 60)
        self.assertIn("学来的说法", private)
        self.assertNotIn("这个群平时", private)
        serious = heart.context(ROOM, FRIEND, "mention", "这个怎么设置", now=T0 + 60)
        self.assertNotIn("学来的说法", serious)


class CatchphraseTests(HeartCase):
    MINE = [
        f"{t}，就是这样"
        for t in (
            "本鱼今天很忙 说清楚点",
            "这事本鱼不管 你先说清楚",
            "小火饿了 说清楚再来",
            "问也没用 说清楚啊",
            "听见了 说清楚",
            "别吵 说清楚了吗",
            "摆烂中 说清楚嘛",
            "说了算 说清楚",
        )
    ] + ["好的"] * 20
    OTHERS = ["今天吃什么", "就是这样", "哈哈哈", "小火呢"] * 30

    def mine(self):
        return [(ROOM if i % 2 else FRIEND, t) for i, t in enumerate(self.MINE)]

    def test_scan_needs_two_chats_and_skips_names_and_function_words(self):
        found = [h[0] for h in catchphrase.scan(self.mine(), self.OTHERS, {"小火"})]
        self.assertEqual(found, ["说清楚"])
        one_chat = [(ROOM, t) for t in self.MINE]
        self.assertEqual(catchphrase.scan(one_chat, self.OTHERS), [])

    def test_refresh_skips_templates_bans_and_injects_brake(self):
        rows = [(T0 - 3600, "", t) for t in self.MINE]
        rows += [(T0 - 3600, "", "收到！这就唱《晴天》的副歌给你听～")] * 10
        rows += [(T0 - 3600, "", "[我唱了《晴天》副歌，约55秒语音]")] * 10
        self.turns(FRIEND, rows[::2], role="assistant")
        self.turns(ROOM, rows[1::2], role="assistant")
        self.turns(ROOM, [(T0 - 3600, "wxid_1", t) for t in self.OTHERS])
        hits = [h[0] for h in catchphrase.refresh(T0)]
        self.assertEqual(hits, ["说清楚"])
        self.assertEqual(catchphrase.lines({"now": T0 + 60}), ["【最近老说】说清楚"])
        self.assertIn("说清楚", heart.context(ROOM, FRIEND, "mention", "在吗", now=T0 + 60))
        catchphrase.refresh(T0 + 86400)  # 禁着的不续期
        until = {r["phrase"]: r["ban_until"] for r in catchphrase.listing()}
        self.assertEqual(until["说清楚"], T0 + 3 * 86400)
        self.assertEqual(catchphrase.lines({"now": T0 + 4 * 86400}), [])
        self.assertIn("我认", heart.STATIC_RULES)  # 被挑错时的套话常驻在静态规矩里
        self.assertTrue(catchphrase.unban("说清楚"))

    def test_short_term_repetition_is_scoped_to_the_current_chat(self):
        self.turns(
            ROOM,
            [
                (T0 - 40, "", "我的token是口粮"),
                (T0 - 30, "", "别抢我的token"),
                (T0 - 20, "", "token都被吃完了"),
            ],
            role="assistant",
        )
        self.turns(OTHER, [(T0 - 10, "", "token再来点")], role="assistant")
        hint = catchphrase.lines({"chat": ROOM, "speaker": "friend", "now": T0})
        self.assertIn("【本场刚重复】token", hint)
        self.assertEqual(catchphrase.recent_repetitions(OTHER, "friend", T0), [])
        with patch.object(memory, "enabled", return_value=False):
            self.assertEqual(catchphrase.recent_repetitions(ROOM, "friend", T0), [])


class TokenUsageTests(HeartCase):
    def test_chat_reply_and_ask_json_record_tokens(self):
        usage = SimpleNamespace(prompt_tokens=1000, completion_tokens=50)
        learning.chat_reply(FakeClient("好", usage), [{"role": "user", "content": "hi"}], "", "")
        learning.ask_json(FakeClient("{}", usage), "s", "u", 10)
        learning.chat_reply(FakeClient("好"), [{"role": "user", "content": "hi"}], "", "")
        key = "tokens:" + body.day_of(datetime.now().timestamp())
        self.assertEqual(float(store.get_kv(key)), 2100)

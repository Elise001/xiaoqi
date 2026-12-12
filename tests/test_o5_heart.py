"""seen_group、群像更新与注入、群里的往来计数、琴酒的「关系」「群像」指令。"""

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from support import IsolatedCase

import xiaoqi_heart as heart
import xiaoqi_memory as memory
import xiaoqi_owner as owner
from xiaoqi_heart import portrait, relation, store

ROOM, FRIEND, FIRE = (
    "room@chatroom",
    "wxid_friend",
    "wxid_demo_xiaohuo",
)  # FIRE 是写死的熟人「小火」
T0 = datetime(2026, 10, 31, 21, 0).timestamp()


class FakeClient:
    def __init__(self, data):
        self.calls, self.data = [], data
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **options):
        self.calls.append(options["messages"][1]["content"])
        msg = SimpleNamespace(content=json.dumps(self.data, ensure_ascii=False))
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)


class O5Case(IsolatedCase):
    def chat(self, rows, chat=ROOM):
        """rows: (秒偏移, wxid, 原话)。写进聊天原文，同时像 inbox 那样过一遍 seen_group。"""
        for dt, who, text in rows:
            memory.record(chat, "user", text, f"k{dt}{who}", sender=who, when=T0 + dt)
            heart.seen_group(chat, who, text, now=T0 + dt, name="万剑一" if who == FRIEND else "")


LINES = [
    (0, FRIEND, "满了，保底就不用抽了吧"),
    (1, FIRE, "下一个魂将应该是新年魂将了"),
    (2, FIRE, "点歌 浮夸"),
    (3, FRIEND, "@大肥鱼 安慰一下我"),
    (4, FIRE, "你是不是想死"),
    (5, FIRE, "[发了图片/视频：这是游戏截图，显示角色详情界面。 / 名称：看不清]"),
] + [(10 + i, FRIEND if i % 2 else FIRE, f"要么不抽要么抽满 第{i}次") for i in range(10)]


class SeenGroupTests(O5Case):
    def test_counts_names_samples_and_respects_opt_out(self):
        with patch.object(relation, "allowed", lambda chat, who: who != "wxid_out"):
            self.chat(LINES)
            heart.seen_group(ROOM, "wxid_out", "我不想被记住的一句话", now=T0 + 30)
        heart.seen_group(FRIEND, FRIEND, "私聊不算", now=T0 + 31)
        with store.connect() as c:
            fresh = c.execute("SELECT fresh FROM group_pulse WHERE chat=?", (ROOM,)).fetchone()[0]
            people = dict(c.execute("SELECT wxid, n FROM group_people").fetchall())
            names = dict(c.execute("SELECT wxid, name FROM group_people").fetchall())
            samples = [r[0] for r in c.execute("SELECT text FROM samples")]
            self.assertIsNone(
                c.execute("SELECT 1 FROM group_pulse WHERE chat=?", (FRIEND,)).fetchone()
            )
        self.assertEqual(fresh, 12)  # 指令、@她、敌意、纯图片不算
        self.assertEqual((people[FIRE], people[FRIEND], people["wxid_out"]), (9, 7, 1))
        self.assertEqual(names[FRIEND], "万剑一")
        self.assertIn("满了，保底就不用抽了吧", samples)
        self.assertFalse(any("点歌" in t or "想死" in t or "不想被记住" in t for t in samples))

    def test_group_reply_and_directed_message_count_as_interactions(self):
        heart.observe(ROOM, FRIEND, "@大肥鱼 在吗", "mention", name="万剑一", now=T0)
        heart.record_reply(ROOM, FRIEND, "在呢", now=T0 + 5)
        heart.record_reply(ROOM, FIRE, "保底留着呗", now=T0 + 6)  # 插话回的人也算
        heart.observe(ROOM, FRIEND, "大家好", "ambient", name="万剑一", now=T0 + 7)  # 不冲她不算
        self.assertEqual(relation.get(FRIEND)["interactions"], 2)
        self.assertEqual(relation.get(FIRE)["interactions"], 1)


class PortraitTests(O5Case):
    NOTE = "群里在聊三幻抽卡，大家都说要么不抽要么抽满；小火爱报魂将情报，万剑一常问建议，节奏慢、句子短。"

    def test_update_filters_material_versions_and_learns_expressions(self):
        self.chat(LINES)
        client = FakeClient(
            {
                "note": self.NOTE,
                "expressions": [{"situation": "给抽卡建议", "style": "要么不抽要么抽满"}],
            }
        )
        got = portrait.update(ROOM, T0 + 60, client=client)
        self.assertEqual(got["version"], 1)
        prompt = client.calls[0]
        self.assertIn("【上一版群像】\n（还没有）", prompt)
        self.assertIn("21:00 万剑一: 满了，保底就不用抽了吧", prompt)
        self.assertIn("小火: [图]游戏截图", prompt)
        for gone in ("点歌", "大肥鱼", "想死", "安慰一下我"):
            self.assertNotIn(gone, prompt)
        self.assertEqual(got["expressions"], [("给抽卡建议", "要么不抽要么抽满")])
        # 第二版：带上上一版，只看上一版之后的新消息
        self.chat([(100 + i, FIRE, f"今晚打阴后 第{i}把") for i in range(9)])
        client.data = {"note": self.NOTE + "今晚在打阴后。", "expressions": []}
        got = portrait.update(ROOM, T0 + 200, client=client)
        self.assertEqual(got["version"], 2)
        self.assertIn(self.NOTE, client.calls[1])
        self.assertNotIn("保底", client.calls[1].split("【新消息】")[1])
        self.assertEqual(portrait.current(ROOM)["text"], self.NOTE + "今晚在打阴后。")

    def test_tick_waits_for_a_batch_and_injects_only_in_group(self):
        client = FakeClient({"note": self.NOTE, "expressions": []})
        with patch.object(portrait, "_client", lambda: client):
            self.chat(LINES[:5])
            portrait.tick(T0 + 60)  # 能学的话不够 MIN_FRESH
            self.assertEqual(client.calls, [])
            self.chat(LINES[5:])
            portrait.tick(T0 + 60)  # 第一次：没有上一版，够 MIN_FRESH 就写
            portrait.tick(T0 + 120)
            self.assertEqual(len(client.calls), 1)
            self.chat([(300 + i, FIRE, f"新的一句话 {i}") for i in range(portrait.BATCH)])
            portrait.tick(T0 + 600)  # 攒够一批，但离上次尝试不到 MIN_GAP
            self.assertEqual(len(client.calls), 1)
            portrait.tick(T0 + 60 + portrait.MIN_GAP)
            self.assertEqual(len(client.calls), 2)
        later = T0 + 60 + portrait.MIN_GAP + 3600
        group = heart.context(ROOM, FRIEND, "mention", "在吗", now=later)
        self.assertIn("【群像】（1小时前更新）" + self.NOTE, group)
        self.assertIn("【群像】", heart.STATIC_RULES)
        self.assertNotIn("群像", heart.context(FRIEND, FRIEND, "private", "在吗", now=later))

    def test_owner_commands(self):
        self.chat(LINES)
        portrait.update(ROOM, T0 + 60, client=FakeClient({"note": self.NOTE, "expressions": []}))
        self.assertIn(self.NOTE, owner.heart_command(ROOM, "群像"))
        self.assertIn("清掉了", owner.heart_command(ROOM, "群像 清"))
        self.assertEqual(owner.heart_command(ROOM, "群像"), "还没有群像")
        self.assertNotIn("群像", heart.context(ROOM, FRIEND, "mention", "在吗", now=T0 + 120))

        heart.observe(ROOM, FIRE, "@大肥鱼 朕是皇帝", "mention", name="小火", now=T0)
        self.assertIn("小火 新面孔：亲近20", owner.heart_command(ROOM, "关系"))
        out = owner.heart_command(ROOM, "关系 设 小火 亲近 60 玩笑 65")
        self.assertEqual(out, "小火 现在是老损友：亲近60 信任50 玩笑65")
        self.assertIn("能开的玩笑：65/100", owner.heart_command(ROOM, "关系 小火"))
        self.assertIn("不认得", owner.heart_command(ROOM, "关系 设 路人甲 亲近 60"))


class OwnerStopTests(IsolatedCase):
    def test_stop_leaves_stop_file_so_autostart_does_not_relaunch(self):
        bot = SimpleNamespace(wx=None, stop_requested=False)
        self.assertTrue(owner.STOP.is_relative_to(self.root))
        self.assertTrue(owner.handle(bot, "owner", "停止运行"))
        self.assertTrue(bot.stop_requested)
        self.assertEqual(owner.STOP.read_text(encoding="utf-8"), "owner")

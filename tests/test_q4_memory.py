"""q4：被嫌话多沉淀成心事和话痨票、情绪素材分清谁说的、关系笔记不重复；群像不带数字、不编人。"""

from datetime import datetime
from unittest.mock import patch

from test_heart_reflect import HeartCase
from test_o5_heart import FIRE, ROOM, FakeClient, O5Case, T0

import xiaoqi_heart as heart
import xiaoqi_learning as learning
import xiaoqi_memory as memory
from xiaoqi_heart import mood, portrait, reflect, selfnotes, store

OWNER = "owner"
LATE = datetime(2026, 10, 31, 23, 46).timestamp()
NIGHT = datetime(2026, 11, 1, 2, 35).timestamp()


class FeedbackReflectTests(HeartCase):
    def say(self, n, role, text, sender=OWNER, chat=ROOM, dt=0):
        memory.record(chat, role, text, f"k{n}", sender=sender, when=LATE + dt)

    def test_told_too_chatty_becomes_selfnote_and_one_vote(self):
        self.say(1, "assistant", "关处这梗是骂蠢还是骂菜来着")
        self.say(2, "user", "@大肥鱼 你话密了哦，小肥鱼", dt=20)
        self.say(3, "user", "他俩话多半是在开玩笑", sender="wxid_x", dt=900)  # 不是嫌她：不算
        mood.apply(ROOM, OWNER, "心虚", 2, "tag", "那我刚才问得多傻", now=LATE + 30)
        mat = reflect.materials("2026-10-31")
        fb = [k for k in mat["items"] if k.startswith("fb:")]
        emo = [k for k in mat["items"] if k.startswith("emo:")]
        self.assertEqual(len(fb), 1)
        self.assertIn("【有人嫌你话多】", mat["text"])
        self.assertIn("琴酒说「你话密了哦，小肥鱼」", mat["text"])
        self.assertIn("你回琴酒「那我刚才问得多傻」时心虚2", mat["text"])
        with store.connect() as c:
            c.execute("INSERT INTO relations(wxid,name) VALUES(?,?)", ("wxid_cat", "猫头嘤"))
            c.execute(
                "INSERT INTO relation_notes(wxid,kind,text,scope,created) VALUES(?,?,?,?,?)",
                ("wxid_cat", "joke", "嫌我音色不行，下次点歌我挑刺", ROOM, LATE),
            )
        fake = {
            "selfnotes": {
                "add": [
                    {
                        "section": "在意",
                        "text": "被叫出来接一句就够，不连发补充",
                        "visibility": "public",
                        "evidence": fb,
                    }
                ]
            },
            "relations": [
                {"name": "琴酒", "kind": "joke", "text": "嫌我话密", "evidence": fb},
                {
                    "name": "猫头嘤",
                    "kind": "joke",
                    "text": "说我音色不行，点歌这笔账我记着",  # 和已有的那条一个意思
                    "evidence": emo,
                },
            ],
            "trait_votes": [{"trait": "话痨", "dir": -1, "evidence": fb}],
        }
        with patch.object(learning, "ask_json", lambda *a: fake):
            done = reflect.nightly("2026-10-31", NIGHT, client=object())
        self.assertEqual(done, {"心事": 1, "关系": 0, "投票": 1})
        self.assertIn("被叫出来接一句就够，不连发补充", [r["text"] for r in selfnotes.rows()])
        with store.connect() as c:
            votes = c.execute("SELECT name, dir FROM trait_votes").fetchall()
            jokes = c.execute("SELECT COUNT(*) FROM relation_notes").fetchone()[0]
        self.assertEqual([tuple(v) for v in votes], [("话痨", -1)])
        self.assertEqual(jokes, 1)

    def test_vote_lands_even_when_model_ignores_feedback(self):
        self.say(1, "user", "大肥鱼你好啰嗦啊")
        with patch.object(learning, "ask_json", lambda *a: {}):
            done = reflect.nightly("2026-10-31", NIGHT, client=object())
        self.assertEqual(done["投票"], 1)


class PortraitTidyTests(O5Case):
    def test_note_drops_numbers_self_and_people_not_in_messages(self):
        self.chat([(i, FIRE, f"今晚打阴后吗 第{i}把") for i in range(10)])
        note = (
            "群里在聊三幻山河和抽卡，节奏很快。"
            "琴酒拿1.7万亿战力当参考，"
            "黑火天天晒截图，"
            "大肥鱼被逗得团团转；"
            "小火爱报情报，T1签运也有人聊。"
        )
        client = FakeClient({"note": note, "expressions": []})
        portrait.update(ROOM, T0 + 60, client=client)
        self.assertIn("【最近说话的人】小火\n", client.calls[0])  # 只有名字，没有条数
        self.assertEqual(
            portrait.current(ROOM)["text"],
            "群里在聊三幻山河和抽卡，节奏很快。小火爱报情报，T1签运也有人聊。",
        )


class SampleTests(O5Case):
    def test_lines_aimed_at_her_are_not_group_samples(self):
        self.chat(
            [
                (0, FIRE, "你可以永远相信乘风"),
                (1, FIRE, "你能联网吗"),
                (2, FIRE, "@大肥鱼 今晚打阴后"),
            ]
        )
        heart.record_reply(ROOM, FIRE, "能啊", now=T0 + 100)
        self.chat([(110, FIRE, "那你给我唱一段"), (111, FIRE, "今晚山河打不打")])
        with store.connect() as c:
            got = [r[0] for r in c.execute("SELECT text FROM samples ORDER BY id")]
        self.assertEqual(got, ["你可以永远相信乘风", "今晚山河打不打"])

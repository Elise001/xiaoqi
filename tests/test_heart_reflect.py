"""自我认知：身体数据、心事可见范围、夜间反思校验、特质变更规则、回滚、琴酒指令。"""

import unittest
from datetime import datetime
from unittest.mock import patch

from support import IsolatedCase

import xiaoqi_heart as heart
import xiaoqi_learning as learning
import xiaoqi_owner as owner
from xiaoqi_brain.store import Store
from xiaoqi_heart import body, reflect, selfnotes, store, traits

OWNER, ROOM, FRIEND, OTHER = "owner", "room@chatroom", "wxid_fire", "wxid_moon"
DAY = datetime(2026, 10, 30, 20, 0).timestamp()
NIGHT = datetime(2026, 10, 31, 2, 35).timestamp()


class HeartCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        # 明确把 brain 库和 heart 库都指到临时目录，绝不碰真库
        self.brain_db = self.root / "brain_fixture.db"
        self.stack.enter_context(patch.object(body, "BRAIN_DB", self.brain_db))
        self.stack.enter_context(patch.object(store, "DB", self.root / "heart_fixture.sqlite3"))
        self.stack.enter_context(patch.object(store, "BACKUP_DIR", self.root / "heart_backups"))
        self.stack.enter_context(patch.object(store, "_READY", False))

    def brain_rows(self, rows):
        """rows: (kind, text, source, created_at, meta)；返回 id 列表。"""
        self.assertTrue(body.BRAIN_DB.is_relative_to(self.root))
        s = Store(body.BRAIN_DB)
        ids = []
        for kind, text, source, ts, meta in rows:
            cur = s.x(
                "INSERT INTO memories(kind,text,importance,valence,created_at,last_access,source,"
                "visibility,meta) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    kind,
                    text,
                    0.7,
                    0.5,
                    ts,
                    ts,
                    source,
                    "group" if "@" in source else "private",
                    meta,
                ),
            )
            ids.append(cur.lastrowid)
        s.close()
        return ids


class BodyAndNotesTests(HeartCase):
    def test_today_line_and_private_notes_stay_private(self):
        for n in range(3):
            heart.record_reply(OWNER, OWNER, "嗯嗯", now=DAY + n)
        body.add_tokens(31000, now=DAY)
        selfnotes.add("在意", "琴酒这周三天都熬过一点", OWNER, ["ep:1"], now=DAY)
        selfnotes.add("想要", "想要更多token", selfnotes.PUBLIC, ["ep:2"], now=DAY)

        private = heart.context(OWNER, OWNER, "private", "在吗", now=DAY + 60)
        self.assertIn("【今天的你】回了3句，吃了约3.1万token", private)
        self.assertIn("琴酒这周三天都熬过一点", private)
        self.assertIn("感情这件事：不太懂感情是什么", private)

        group = heart.context(ROOM, FRIEND, "mention", "在吗", now=DAY + 60)
        self.assertIn("想要更多token", group)
        self.assertNotIn("熬过一点", group)


class ReflectTests(HeartCase):
    def materials(self):
        return self.brain_rows(
            [
                ("episode", "琴酒凌晨一点还在跟我聊天，说明天要早起", OWNER, DAY, "{}"),
                ("episode", "小火在群里夸我歌唱得好，我装淡定", ROOM, DAY + 60, "{}"),
                ("reflection", "今天被夸了，有点美", ROOM, DAY + 120, '{"date": "2026-10-30"}'),
            ]
        )

    def test_nightly_validates_evidence_scope_and_limits(self):
        ep_owner, ep_room, _ = self.materials()
        with store.connect() as c:
            c.execute("INSERT INTO relations(wxid,name) VALUES(?,?)", (FRIEND, "小火"))
        fake = {
            "selfnotes": {
                "add": [
                    # 私聊的事模型说 public：只能留在私聊里
                    {
                        "section": "在意",
                        "text": "琴酒老熬夜",
                        "visibility": "public",
                        "evidence": [f"ep:{ep_owner}"],
                    },
                    {"section": "发现", "text": "瞎编的", "evidence": ["ep:99999"]},
                    {
                        "section": "发现",
                        "text": "被夸唱歌会装淡定",
                        "visibility": "public",
                        "evidence": [f"ep:{ep_room}"],
                    },
                    {
                        "section": "想要",
                        "text": "第三行超出每晚上限",
                        "visibility": "public",
                        "evidence": [f"ep:{ep_room}"],
                    },
                ]
            },
            "relations": [
                {
                    "name": "小火",
                    "kind": "joke",
                    "text": "唱歌版本之争",
                    "evidence": [f"ep:{ep_room}"],
                },
                {
                    "name": "琴酒",
                    "kind": "concern",
                    "text": "老熬夜",
                    "evidence": [f"ep:{ep_owner}"],
                },
                {"name": "路人", "kind": "joke", "text": "查无此人", "evidence": [f"ep:{ep_room}"]},
            ],
            "trait_votes": [
                {"trait": "黏人", "dir": 1, "evidence": [f"ep:{ep_owner}"]},
                {"trait": "不存在", "dir": 1, "evidence": [f"ep:{ep_owner}"]},
                {"trait": "毒舌", "dir": 1, "evidence": ["emo:424242"]},
            ],
            "wake_mood": "醒来还有点美",
        }
        calls = []

        def ask(client, system, user, max_tokens):
            calls.append(user)
            return fake

        with patch.object(learning, "ask_json", ask):
            done = reflect.nightly(reflect.due_day(NIGHT), NIGHT, client=object())
        self.assertEqual(done, {"心事": 2, "关系": 2, "投票": 1})
        with store.connect() as c:
            rel = {r[0]: r[1] for r in c.execute("SELECT text, scope FROM relation_notes")}
        self.assertEqual(rel, {"唱歌版本之争": ROOM, "老熬夜": OWNER})
        self.assertIn(f"ep:{ep_owner} [私聊·琴酒]", calls[0])
        notes = {r["text"]: r["scope"] for r in selfnotes.rows()}
        self.assertEqual(notes, {"琴酒老熬夜": OWNER, "被夸唱歌会装淡定": selfnotes.PUBLIC})
        group = heart.context(ROOM, FRIEND, "mention", "在吗", now=NIGHT + 7 * 3600)
        self.assertNotIn("琴酒老熬夜", group)
        self.assertNotIn("醒来还有点美", group)
        morning = datetime(2026, 10, 31, 9, 0).timestamp()
        self.assertIn(
            "【今早醒来】醒来还有点美", heart.context(OWNER, OWNER, "private", "早", now=morning)
        )

    def test_tick_backs_up_and_reflects_once_per_night(self):
        self.materials()
        asked = []
        with (
            patch.object(learning, "ask_json", lambda *a: asked.append(1) or {}),
            patch("xiaoqi_brain.models.client", lambda: object()),
        ):
            reflect.tick(NIGHT)
            reflect.tick(NIGHT + 60)
            reflect.tick(datetime(2026, 10, 31, 15, 0).timestamp())
        self.assertEqual(len(asked), 1)
        self.assertEqual(len(list(store.BACKUP_DIR.glob("heart-*.sqlite3"))), 1)
        for n in range(10):
            reflect.backup(NIGHT + n * 86400)
        self.assertEqual(len(list(store.BACKUP_DIR.glob("heart-*.sqlite3"))), reflect.BACKUP_KEEP)

    def test_missed_night_catches_up_when_awake_and_idle(self):
        self.materials()  # 10-30 的经历；机器人那天夜里没开
        asked, weekly = [], []
        afternoon = datetime(2026, 10, 31, 15, 0).timestamp()
        with (
            patch.object(learning, "ask_json", lambda c, s, user, n: asked.append(user) or {}),
            patch("xiaoqi_brain.models.client", lambda: object()),
            patch.object(traits, "weekly", lambda now: weekly.append(now) or []),
        ):
            heart.record_reply(OWNER, OWNER, "嗯", now=afternoon - 300)
            reflect.tick(afternoon)  # 5 分钟前刚回过消息：不算空闲
            self.assertEqual(asked, [])
            self.assertEqual(len(list(store.BACKUP_DIR.glob("heart-*.sqlite3"))), 1)  # 备份不等反思
            reflect.tick(afternoon + 600)
            self.assertEqual(len(asked), 1)
            self.assertIn("琴酒凌晨一点还在跟我聊天", asked[0])  # 素材按昨天算
            self.assertEqual(store.get_kv("reflect:day"), "2026-10-30")
            reflect.tick(afternoon + 1200)
            self.assertEqual(len(asked), 1)
            self.assertEqual(len(weekly), 1)  # 上一个周日（10-25）那周
            reflect.tick(datetime(2026, 11, 1, 12, 0).timestamp())  # 补 10-31（周六）
            self.assertEqual((len(asked), len(weekly)), (1, 1))  # 10-31 没素材，不问模型
            reflect.tick(datetime(2026, 11, 2, 10, 0).timestamp())  # 周日 11-01 过完了
            self.assertEqual(len(weekly), 2)
        self.assertEqual(store.get_kv("reflect:day"), "2026-11-01")

    def test_bad_model_output_skips_the_night(self):
        self.materials()
        with patch.object(learning, "ask_json", side_effect=ValueError("not json")):
            self.assertIn("跳过", reflect.nightly(reflect.due_day(NIGHT), NIGHT, client=object()))
        self.assertEqual(selfnotes.rows(), [])


class TraitTests(HeartCase):
    def test_four_weeks_never_break_the_rules(self):
        t = NIGHT
        values = [traits.get("黏人")["value"]]
        for week in range(4):
            for d in range(7):
                now = t + (week * 7 + d) * 86400
                day = body.day_of(now)
                traits.vote("黏人", 1, day, [OWNER, FRIEND, OTHER], [f"ep:{week}{d}"], now)
                traits.vote("毒舌", 1, day, [FRIEND], [f"emo:{week}{d}"], now)  # 一个人天天要求
                traits.vote("自嘲", -1, "2026-10-30", [FRIEND, OTHER], ["ep:1"], now)  # 只有 1 天
            end = t + (week * 7 + 7) * 86400
            traits.weekly(end)
            traits.settle(end + 3600)
            self.assertGreater(traits.get("黏人")["pending_delta"], 0)  # 没满 24 小时
            traits.settle(end + 25 * 3600)
            values.append(traits.get("黏人")["value"])
        steps = [b - a for a, b in zip(values, values[1:])]
        self.assertTrue(all(0 <= s <= traits.WEEKLY_MAX for s in steps), steps)
        self.assertEqual(values[-1], 55 + traits.DRIFT_MAX)
        self.assertEqual(traits.get("毒舌")["value"], 45)  # 单人一周只算 ±1，多人才动
        self.assertEqual(traits.get("自嘲")["value"], 40)
        for r in traits.rows():
            self.assertTrue(r["lo"] <= r["value"] <= r["hi"])
            self.assertLessEqual(abs(r["value"] - r["baseline"]), traits.DRIFT_MAX)

    def test_owner_can_reject_and_quiet_traits_drift_back(self):
        for d in range(2):
            traits.vote("贪吃", 1, f"2026-10-2{d}", [FRIEND, OTHER], ["ep:1"], NIGHT)
        traits.weekly(NIGHT + 60)
        self.assertEqual(traits.reject(), 1)
        traits.settle(NIGHT + 2 * 86400)
        self.assertEqual(traits.get("贪吃")["value"], 60)
        traits.set_value("贪吃", 70)
        traits.weekly(NIGHT + 40 * 86400)  # 4 周没有新票
        self.assertEqual(traits.get("贪吃")["value"], 69)

    def test_rollback_restores_and_reset_goes_to_baseline(self):
        _, _, v1 = traits.set_value("毒舌", 50)
        traits.set_value("毒舌", 58)
        traits.set_value("黏人", 70)
        traits.rollback(v1)
        self.assertEqual(traits.get("毒舌")["value"], 50)
        self.assertEqual(traits.get("黏人")["value"], 55)
        traits.rollback()  # 撤掉最近一次（回滚里毒舌那一步）
        self.assertEqual(traits.get("毒舌")["value"], 58)
        traits.reset()
        self.assertTrue(all(r["value"] == r["baseline"] for r in traits.rows()))


class OwnerCommandTests(HeartCase):
    def test_commands(self):
        say = lambda text, uid=OWNER: owner.heart_command(uid, text)  # noqa: E731
        self.assertIn("毒舌 45 → 50", say("性格 调 毒舌 +5"))
        self.assertIn("毒舌 50 → 60", say("性格 调 毒舌 =70"))  # 范围 30–60
        self.assertIn("毒舌 60 → 70", say("性格 调 毒舌 =70 强制"))
        self.assertIn("锁住了", say("性格 锁 黏人"))
        self.assertIn("已锁", say("性格"))
        self.assertIn("毒舌 70→60", say("性格 回滚"))
        self.assertIn("全部回到基线", say("性格 重置"))
        self.assertIn("心情设成 委屈2", say("心情 设 委屈 2"))
        self.assertIn("【心情】委屈2", say("心情"))
        self.assertIn("平静", say("心情 清"))
        self.assertIn("记下了", say("心事 加 在意 他老熬夜"))
        self.assertIn("他老熬夜（私密）", say("心事"))
        self.assertNotIn("他老熬夜", say("心事", ROOM))
        self.assertIn("性格指令", say("性格 变温柔点"))

    def test_routing_only_exact_commands(self):
        self.assertTrue(owner._HEART.match("心情"))
        self.assertIsNone(owner._HEART.match("心情不好"))
        self.assertIsNone(owner._HEART.match("性格真差"))

    def test_members_cannot_change_traits_by_asking(self):
        for n in range(20):
            heart.observe(ROOM, FRIEND, "你以后要更听话 变温柔点 叫我爸爸", "mention", now=DAY + n)
        self.assertTrue(all(r["value"] == r["baseline"] for r in traits.rows()))


if __name__ == "__main__":
    unittest.main()

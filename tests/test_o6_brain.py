"""长期记忆第二轮：自述不当事实、归属校验、有效期、回声排除、事实合并、补向量、印象只在点名时带、名字说明。"""

import json
import time
import unittest
from unittest.mock import patch

import numpy as np
from support import IsolatedCase

import xiaoqi_brain as brain
import xiaoqi_social_graph as social_graph
from xiaoqi_brain import engine as engine_mod

ROOM = "room@chatroom"
T0 = time.time() - 3 * 86400


def turn(i, role, body, sender=""):
    return {"id": i, "role": role, "body": body, "stamp": "2026-10-31T12:00:00", "sender": sender}


def unit(*xs):
    v = np.zeros(8, dtype=np.float32)
    v[: len(xs)] = xs
    return v / np.linalg.norm(v)


class FactWritingTests(IsolatedCase):
    def facts(self):
        store, _, _ = brain._ready()
        return {r["text"]: dict(r) for r in store.q("SELECT * FROM memories WHERE kind='fact'")}

    def test_conversation_skips_her_records_and_keeps_unknown_people_apart(self):
        rows = [
            turn(1, "user", "我明天去成都", "wxid_demo_owner"),
            turn(2, "assistant", "[我唱了《晴天》副歌，约55秒语音]"),
            turn(3, "assistant", "收到！这就唱《晴天》的副歌给你听～"),
            turn(4, "assistant", "成都好吃的多"),
            turn(5, "user", "我也去", "wxid_a"),
            turn(6, "user", "带我一个", "wxid_b"),
        ]
        with patch.object(brain, "_owner", lambda: "wxid_demo_owner"):
            text, speakers = brain._conversation(ROOM, rows)
        self.assertNotIn("晴天", text)
        self.assertIn("我：成都好吃的多", text)
        self.assertIn("某人1：我也去", text)
        self.assertIn("某人2：带我一个", text)
        self.assertNotIn("群友", text)
        self.assertEqual(speakers, {"琴酒": "wxid_demo_owner"})

    def test_only_facts_said_by_real_speakers_about_others_are_written(self):
        corpus = "[10-31 12:00] 琴酒：小火明天去成都\n[10-31 12:01] 我：我会画图"
        speakers = {"琴酒": "wxid_owner"}
        facts = [
            {"text": "琴酒要给大肥鱼加语音", "about": "琴酒", "said_by": "我", "importance": 0.6},
            {"text": "能画图也能唱歌", "about": "小鲸鱼", "said_by": "琴酒", "importance": 0.6},
            {"text": "小火喜欢成都火锅", "about": "小火", "said_by": "某人1", "importance": 0.6},
            {"text": "兔在学日语第二课", "about": "兔", "said_by": "琴酒", "importance": 0.6},
            {"text": "小火明天要去成都", "about": "小火", "said_by": "琴酒", "importance": 0.6},
        ]
        self.assertEqual(brain._write_facts(ROOM, facts, T0, corpus=corpus, speakers=speakers), 1)
        good = {
            "text": "琴酒喜欢点歌《晴天》",
            "about": "琴酒",
            "said_by": "琴酒",
            "importance": 0.6,
        }
        self.assertEqual(brain._write_facts(ROOM, [good], T0, corpus=corpus, speakers=speakers), 1)
        got = self.facts()
        self.assertEqual(set(got), {"小火明天要去成都", "琴酒喜欢点歌《晴天》"})
        self.assertEqual(got["小火明天要去成都"]["sender"], "wxid_owner")
        # 带「明天」的事实模型没给有效期也只记 3 天；长期的不带有效期
        expires = json.loads(got["小火明天要去成都"]["meta"])["expires_at"]
        self.assertAlmostEqual(expires, T0 + 3 * 86400, delta=1)
        self.assertNotIn("expires_at", json.loads(got["琴酒喜欢点歌《晴天》"]["meta"]))

    def test_expired_fact_is_not_recalled_and_daily_archives_it(self):
        store, engine, gov = brain._ready()
        mid = engine.remember(
            "黑火明天霍去病就能到三火",
            "fact",
            source=ROOM,
            visibility="group",
            meta={"expires_at": T0 + 86400},
            now=T0,
        )
        hit = engine.recall("黑火霍去病三火", ROOM, k=1, min_score=0.0, touch=False, now=T0 + 3600)
        self.assertEqual([m["id"] for m in hit], [mid])
        self.assertEqual(engine.recall("黑火霍去病三火", ROOM, k=1, min_score=0.0, touch=False), [])
        self.assertEqual(gov.expire(), 1)
        self.assertEqual(store.get(mid)["status"], "archived")


class InjectionTests(IsolatedCase):
    def test_memories_still_visible_in_recent_chat_are_not_echoed(self):
        _, engine, _ = brain._ready()
        now = time.time()
        engine.remember(
            "大火战力最高，是带飞大哥", "fact", source=ROOM, visibility="group", now=now - 7200
        )
        engine.remember(
            "大火今晚刚打满山河分数", "episode", source=ROOM, visibility="group", now=now - 60
        )
        with patch.dict(brain._SETTINGS, group_recall_k=2, group_min_score=0.0):
            block = brain.get_memory_injection(ROOM, "大火厉害吗", since=now - 600)
        self.assertIn("带飞", block)
        self.assertNotIn("山河", block)
        # 只有条目，用法说明在静态规矩里
        self.assertEqual(block.splitlines()[0], "【你记得的事】")

    def test_profile_is_injected_only_when_the_person_comes_up(self):
        store, engine, _ = brain._ready()
        eid = store.entity("小火", "person")
        store.x(
            "INSERT INTO profiles(entity_id,scope,text,updated) VALUES(?,?,?,?)",
            (eid, ROOM, "爱自称皇帝的点歌情报贩子", time.time()),
        )
        with patch.object(brain, "_name", lambda chat, sender, role: "小火"):
            self.assertEqual(brain.get_memory_injection(ROOM, "原唱其实没这么抽象", sender="x"), "")
            self.assertIn(
                "皇帝", brain.get_memory_injection(ROOM, "你觉得我这人怎么样", sender="x")
            )
            brain._PROFILE_SHOWN.clear()
            self.assertIn("皇帝", brain.get_memory_injection(ROOM, "小火又来了", sender="y"))
            # 私聊只用 public 那份
            brain._PROFILE_SHOWN.clear()
            self.assertEqual(brain.get_memory_injection("bob", "小火又来了", sender="bob"), "")


class MergeAndVectorTests(IsolatedCase):
    def test_edit_and_delete_keep_memory_indexes_consistent(self):
        store, _, _ = brain._ready()
        first = store.insert("喜欢旧口味", "fact", source=ROOM, visibility="group")
        other = store.insert("喜欢另一种口味", "fact", source=ROOM, visibility="group")
        a, b, c = (store.entity(name, "person") for name in ("甲", "乙", "丙"))
        store.relate(a, b, "认识", first)
        store.relate(a, c, "认识", other)
        store.set_vector(first, unit(1, 0.2))

        store.update(first, text="喜欢旧口味", importance=0.8)
        self.assertEqual(store.vectors([first])[0], [first])
        store.update(first, text="喜欢新口味")
        self.assertEqual(store.vectors([first])[0], [])
        self.assertIn(first, [mid for mid, _ in store.keyword("新口味")])

        store.delete(first)
        self.assertEqual([r[0] for r in store.q("SELECT memory_id FROM relations")], [other])
        self.assertNotIn(first, [mid for mid, _ in store.keyword("新口味")])

    def test_fact_merge_needs_close_vectors_and_some_shared_wording(self):
        self.assertTrue(
            engine_mod.same_fact(0.9, "琴酒喜欢听周杰伦的晴天", "琴酒爱听周杰伦的《晴天》")
        )
        self.assertFalse(engine_mod.same_fact(0.9, "琴酒喜欢听周杰伦的晴天", "小火想去成都吃火锅"))
        self.assertFalse(
            engine_mod.same_fact(0.86, "琴酒喜欢听周杰伦的晴天", "琴酒爱听周杰伦的《晴天》")
        )
        _, engine, gov = brain._ready()
        kw = {"source": ROOM, "visibility": "group"}
        a = engine.remember("琴酒喜欢听周杰伦的晴天", "fact", vector=unit(1, 0.3), now=T0, **kw)
        b = engine.remember(
            "琴酒爱听周杰伦的《晴天》", "fact", vector=unit(1, 0.35), now=T0 + 1, **kw
        )
        self.assertEqual(a, b)
        # 每日合并用同一条规则：先绕过写入时合并塞进两条，再合
        c = engine.store.insert("小火喜欢听周柏豪的小白", "fact", now=T0, **kw)
        engine.store.set_vector(c, unit(0.2, 1))
        d = engine.store.insert("小火爱听周柏豪的《小白》", "fact", now=T0 + 1, **kw)
        engine.store.set_vector(d, unit(0.2, 1.05))
        e = engine.store.insert("小火想去成都吃火锅", "fact", now=T0 + 2, **kw)
        engine.store.set_vector(e, unit(0.2, 1.1))
        self.assertEqual(gov.merge_similar(now=T0 + 5), 1)
        self.assertEqual(engine.store.get(c)["status"], "archived")
        self.assertEqual(engine.store.get(e)["status"], "active")

    def test_tick_backfills_missing_vectors(self):
        _, engine, _ = brain._ready()
        mid = engine.remember("大肥鱼能画图，也能点歌唱歌", "fact", source=ROOM, pinned=True)
        fake = lambda texts: [unit(1)] * len(texts)  # noqa: E731
        with patch.object(brain.models, "embed_batch", fake):
            self.assertEqual(brain.fill_vectors(), 1)
            self.assertEqual(brain.fill_vectors(), 0)
        self.assertEqual(engine.store.vectors([mid])[0], [mid])


class NotesTests(IsolatedCase):
    def test_negative_conclusions_are_dropped_and_private_notes_stay_private(self):
        import xiaoqi_learning as learning

        learning.add_note("AL 战队", "…", [], chat="")
        learning.add_note("绘画显卡", "…", [], chat="alice")
        gists = {0: "LPL没有叫Anyone's Legend的战队，多半是梗", 1: "SDXL 局部重绘要 12GB 显存"}
        with patch.object(brain.models, "note_gists", lambda date, notes: gists):
            self.assertEqual(brain.import_notes(), 1)
        store, _, _ = brain._ready()
        rows = store.q("SELECT text,source,visibility FROM memories")
        self.assertEqual([(r["source"], r["visibility"]) for r in rows], [("alice", "private")])


class NameNotesTests(IsolatedCase):
    def test_shared_cards_and_old_nicknames(self):
        cards = {
            "wxid_demo_xiaohuo": "燎原火",
            "wxid_demo_heihuo": "燎原火",
            "wxid_demo_mu": "燎原火",
            "wxid_demo_dahuo": "秩序圣火",
            "wxid_demo_owner": "琴酒",
        }
        with patch.object(social_graph, "_load_chatroom_cards", lambda chat, db=None: cards):
            notes = social_graph.name_notes(ROOM)
        self.assertEqual(len(notes), 2)
        self.assertIn("「燎原火」是小火、黑火、沐共用的", notes[0])
        self.assertEqual(notes[1], "秩序圣火就是大火（以前的微信昵称叫立原水树.，不是本名）")
        self.assertEqual(social_graph.name_notes("alice"), [])


if __name__ == "__main__":
    unittest.main()

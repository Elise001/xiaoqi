"""记忆检索排序：问句的时间提示分经历/事实，点名的人写在正文里也算挂钩。"""

import unittest

from support import IsolatedCase

import xiaoqi_brain as brain

ROOM = "room@chatroom"


class RecallRankingTests(IsolatedCase):
    def top(self, query):
        _, engine, _ = brain._ready()
        return engine.recall(query, ROOM, k=1, min_score=0.0, touch=False)[0]["kind"]

    def test_episode_cue_prefers_episodes_and_habit_cue_prefers_facts(self):
        _, engine, _ = brain._ready()
        engine.remember("小火喜欢在群里点歌", "fact", source=ROOM, visibility="group")
        engine.remember("小火点歌《小白》，嫌版本不对", "episode", source=ROOM, visibility="group")
        self.assertEqual(self.top("上次小火在群里点歌那次"), "episode")
        self.assertEqual(self.top("小火平时在群里点歌吗"), "fact")

    def test_named_person_in_text_counts_even_without_graph_link(self):
        _, engine, _ = brain._ready()
        engine.remember(
            "群里大火问了S赛冠军是谁",
            "episode",
            source=ROOM,
            visibility="group",
            entities=[("大火", "person")],
        )
        engine.remember(
            "秩序圣火就是大火，本名立原水树",
            "fact",
            source=ROOM,
            visibility="group",
            entities=[("秩序圣火", "person")],
        )
        got = engine.recall("大火的本名", ROOM, k=1, min_score=0.0, touch=False)
        self.assertIn("立原水树", got[0]["text"])


if __name__ == "__main__":
    unittest.main()

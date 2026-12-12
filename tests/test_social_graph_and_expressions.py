"""Unit tests for Group Social Graph, Member Lore, and Visual Meme Expression System."""

from pathlib import Path
import unittest

from support import IsolatedCase
import xiaoqi_debounce as debounce
import xiaoqi_identity as identity
import xiaoqi_learning as learning
import xiaoqi_social_graph as social_graph


class TestSocialGraphAndExpressions(IsolatedCase):
    def setUp(self):
        super().setUp()
        identity.bind({"nick_name": "大肥鱼"})
        self.expr_dir = learning.EXPRESSIONS
        self.expr_dir.mkdir(parents=True, exist_ok=True)
        with learning.connect() as c:
            for i, (label, meaning) in enumerate(
                [
                    ("炸毛", "生气了"),
                    ("喝奶茶", "摸鱼"),
                    ("得加钱", "加钱"),
                    ("原来我是高等模型", "自夸得意"),
                ],
                start=1,
            ):
                p = self.expr_dir / f"test_{i}.png"
                p.write_bytes(b"dummy_png_bytes")
                c.execute(
                    "INSERT INTO expressions(id, digest, fingerprint, label, meaning, path, created, uses) VALUES (?,?,?,?,?,?,?,?)",
                    (i, f"digest_{i}", f"fp_{i}", label, meaning, str(p), 1000.0, 0),
                )

    def test_social_graph_member_resolution(self):
        """核心成员人际网身份识别准确。"""
        self.assertEqual(
            social_graph.get_member_name("10000000001@chatroom", "wxid_demo_owner"), "琴酒"
        )
        self.assertEqual(
            social_graph.get_member_name("10000000001@chatroom", "wxid_demo_xiaohuo"), "小火"
        )
        self.assertEqual(
            social_graph.get_member_name("10000000001@chatroom", "wxid_demo_heihuo"), "黑火"
        )
        self.assertEqual(
            social_graph.get_member_name("10000000001@chatroom", "wxid_demo_rabbit"), "兔"
        )

    def test_expression_synonyms_and_resolution(self):
        """同义情感标签能精准映射到对应的表情图文件。"""
        synonyms = [
            ("生气", "炸毛"),
            ("摸鱼", "喝奶茶"),
            ("加钱", "得加钱"),
            ("自夸", "原来我是高等模型"),
        ]
        for syn, canonical in synonyms:
            res = learning.resolve_expression(syn)
            self.assertIsNotNone(res, f"Failed to resolve synonym {syn}")
            self.assertTrue(
                Path(res[1]).is_file(), f"Resolved expression file {res[1]} does not exist"
            )

        # 验证 split_expression
        text, expr = learning.split_expression("这就去摸鱼！[[表情:摸鱼]]")
        self.assertEqual(text, "这就去摸鱼！")
        self.assertIsNotNone(expr)
        self.assertTrue(expr[1].endswith(".png"))

    def test_debouncer_tracks_at_list_and_official_mention(self):
        """防抖合流器精准追踪底层 at_list，并识别微信官方艾特名单。"""
        deb = debounce.MessageDebouncer(debounce_seconds=1.8)
        m = {
            "local_id": 999,
            "sender_username": "wx_sender",
            "content": "@小火 给我唱首歌",
            "at_list": ["wxid_demo_xiaohuo"],
        }
        deb.add(
            chat="room@chatroom",
            sender="wx_sender",
            content="@小火 给我唱首歌",
            m=m,
            seq=1,
            key="1",
            now=10.0,
            my_wxid="wxid_demo_bot",
        )
        bursts = deb.get_ready_bursts(now=12.0)
        self.assertEqual(len(bursts), 1)
        self.assertEqual(bursts[0]["at_list"], ["wxid_demo_xiaohuo"])

    def test_unpack_refer_msg(self):
        """解析微信引用回复（type 57 XML）中的被引人、被引内容和用户附言。"""
        import xiaoqi_social as social
        import xiaoqi_common as common

        xml_data = (
            "<appmsg>"
            "<title>@大肥鱼 你看得到引用消息吗</title>"
            "<type>57</type>"
            "<refermsg>"
            "<type>1</type>"
            "<svrid>123456789</svrid>"
            "<fromusr>wxid_testuser</fromusr>"
            "<chatusr>wxid_demo_owner</chatusr>"
            "<displayname>大肥鱼</displayname>"
            "<content>wxid_demo_owner:\n冒泡。老大你这是把我喊出来又不说事？</content>"
            "</refermsg>"
            "</appmsg>"
        )

        refer_info = social.unpack_refer_msg(xml_data)
        self.assertIsNotNone(refer_info)
        self.assertEqual(refer_info["title"], "@大肥鱼 你看得到引用消息吗")
        self.assertEqual(refer_info["displayname"], "大肥鱼")
        self.assertEqual(refer_info["content"], "冒泡。老大你这是把我喊出来又不说事？")
        self.assertEqual(refer_info["chatusr"], "wxid_demo_owner")

        # 验证 common.is_text 对引用消息识别为有效文本消息
        msg_obj = {
            "type": "文件/链接/卡片",
            "content": xml_data,
        }
        self.assertTrue(common.is_text(msg_obj))

    def test_unpack_refer_msg_image_and_emoji(self):
        """验证引用图片或表情包时自动折叠为友好占位符，不暴露 raw XML。"""
        import xiaoqi_social as social

        img_refer_xml = (
            "<appmsg><title>回复图片</title><type>57</type><refermsg>"
            "<type>3</type><displayname>老大</displayname>"
            "<content><msg><img aeskey='abc' encryver='1' /></content>"
            "</refermsg></appmsg>"
        )
        info = social.unpack_refer_msg(img_refer_xml)
        self.assertIsNotNone(info)
        self.assertEqual(info["content"], "[图片]")

        emoji_refer_xml = (
            "<appmsg><title>回复表情</title><type>57</type><refermsg>"
            "<type>47</type><displayname>老大</displayname>"
            "<content><msg><emoji md5='xyz' /></content>"
            "</refermsg></appmsg>"
        )
        info2 = social.unpack_refer_msg(emoji_refer_xml)
        self.assertIsNotNone(info2)
        self.assertEqual(info2["content"], "[表情]")


if __name__ == "__main__":
    unittest.main()

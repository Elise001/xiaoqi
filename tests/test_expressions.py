"""Unit tests for expression parsing, resolution, and management."""

from pathlib import Path
from PIL import Image
import unittest

from support import IsolatedCase
import xiaoqi_learning as learning
import xiaoqi_tools as tools


class ExpressionTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.expr_dir = learning.EXPRESSIONS
        self.expr_dir.mkdir(parents=True, exist_ok=True)

        # Insert test expressions into isolated DB
        with learning.connect() as c:
            # Create a sample test image
            img = Image.new("RGB", (320, 320), "blue")
            p1 = self.expr_dir / "sailor_whale.png"
            img.save(p1)
            c.execute(
                "INSERT INTO expressions(id, digest, fingerprint, label, meaning, path, created, uses) VALUES (?,?,?,?,?,?,?,?)",
                (1, "digest1", "0x123", "海鲜水手鲸", "适合开心撒欢、吃货上线", str(p1), 1000.0, 5),
            )

            p2 = self.expr_dir / "funny_fish.png"
            img.save(p2)
            c.execute(
                "INSERT INTO expressions(id, digest, fingerprint, label, meaning, path, created, uses) VALUES (?,?,?,?,?,?,?,?)",
                (2, "digest2", "0x456", "杂鱼三连", "适合表达轻度嫌弃或玩梗", str(p2), 1001.0, 2),
            )

    def test_split_expression_by_numeric_id(self):
        text, expr = learning.split_expression("收到啦！[[表情:1]]")
        self.assertEqual(text, "收到啦！")
        self.assertIsNotNone(expr)
        self.assertEqual(expr[0], 1)
        self.assertTrue(Path(expr[1]).is_file())

    def test_split_expression_by_fullwidth_colon(self):
        text, expr = learning.split_expression("这是全角冒号[[表情：2]]")
        self.assertEqual(text, "这是全角冒号")
        self.assertIsNotNone(expr)
        self.assertEqual(expr[0], 2)

    def test_split_expression_by_label_name(self):
        # This was the exact bug in the user's screenshot!
        text, expr = learning.split_expression(
            "那给你一张，收好，别看完就只会点头。\n\n[[表情:海鲜水手鲸]]"
        )
        self.assertEqual(text, "那给你一张，收好，别看完就只会点头。")
        self.assertIsNotNone(expr)
        self.assertEqual(expr[0], 1)
        self.assertIn("sailor_whale.png", expr[1])

    def test_split_expression_by_partial_label(self):
        text, expr = learning.split_expression("吃我一记[[表情:水手鲸]]")
        self.assertEqual(text, "吃我一记")
        self.assertIsNotNone(expr)
        self.assertEqual(expr[0], 1)

    def test_split_expression_strips_unknown_tag(self):
        # Hallucinated tag that does not exist should be stripped without leaking into text
        text, expr = learning.split_expression("我很生气[[表情:完全不存在的火星标签12345]]")
        self.assertEqual(text, "我很生气")
        # Should not leak [[表情:...]] tag into text
        self.assertNotIn("[[表情", text)

    def test_list_expressions(self):
        output = learning.list_expressions()
        self.assertIn("海鲜水手鲸", output)
        self.assertIn("杂鱼三连", output)
        self.assertIn("共收录 2 个表情", output)

    def test_delete_expression(self):
        res = learning.delete_expression("2")
        self.assertIn("杂鱼三连", res)
        with learning.connect() as c:
            remaining = c.execute("SELECT id FROM expressions").fetchall()
            self.assertEqual(remaining, [(1,)])

    def test_text_command_expression_list(self):
        cmd_res = tools.text_command("alice", "表情 列表")
        self.assertIsNotNone(cmd_res)
        self.assertIn("海鲜水手鲸", cmd_res)


if __name__ == "__main__":
    unittest.main()

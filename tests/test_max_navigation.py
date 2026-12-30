import unittest
from unittest.mock import Mock
from max_bot import ChatReconciler, ChatReport, category_page, report_menu

REF = "abcdef123456"

class NavigationTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.api.send.return_value = {"message": {"body": {"mid": "m1"}}}
        self.bot = ChatReconciler(self.api, Mock())
        self.addCleanup(self.bot.pool.shutdown)
        self.report = {"items": [{"no": i, "name_invoice": f"Item {i}", "diff": None}
                                 for i in range(1, 8)]}
        self.bot.reports[REF] = ChatReport(1, {"status": {"report": self.report}})

    def test_pagination(self):
        text, buttons = category_page(REF, self.report, "missing", 2)
        self.assertIn("2/2", text)
        self.assertEqual([b["text"] for b in buttons[0]], ["6", "7"])
        self.assertIn("list:missing:1", buttons[1][0]["payload"])

    def test_menu_count(self):
        self.assertIn("(7)", report_menu(REF, self.report)[1][0]["text"])

    def test_prompt_and_home(self):
        self.bot.callback(1, {"callback_id": "c1", "payload": f"mirage:nav:{REF}:code:missing:1:1"})
        self.assertEqual(self.bot.pending[1], (REF, 1))
        self.bot.callback(1, {"callback_id": "c2", "payload": "mirage:menu:home"})
        self.assertNotIn(1, self.bot.pending)

    def test_private_report(self):
        with self.assertRaises(ValueError):
            self.bot.callback(2, {"callback_id": "c3", "payload": f"mirage:nav:{REF}:list:missing:1"})

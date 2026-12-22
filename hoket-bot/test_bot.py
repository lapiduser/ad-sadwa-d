"""Offline tests. No external requests, keys or actual orders."""
import os
import sqlite3
import unittest
from dataclasses import replace
from unittest.mock import patch

import main


def event(mid, channel="HOKETSHOP", date=101, **fields):
    return {"channel_post": {
        "chat": {"type": "channel", "id": -11 if channel == "HOKETSHOP" else -12,
                 "username": channel},
        "message_id": mid, "date": date, **(fields or {"text": "отзыв"})}}


class Offline(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.item = dict(service="1999", name="Telegram Просмотры на пост [Медленные]",
                         rate="0.1993", min="10", max=1000000)
        self.wallet = dict(currency="RUB", balance="10")
        self.orders, self.sent = [], []
        self.answer = {"order": 555}
        with patch.dict(os.environ, {"BOT_TOKEN": "12:fake", "LOOKSMM_API_KEY": "dummy",
                                     "ADMIN_ID": "17", "DRY_RUN": "false"}, clear=True):
            self.cfg = main.Settings.load()
        mock = patch("main.post", side_effect=self.request)
        mock.start()
        self.addCleanup(mock.stop)
        self.bot = main.Bot(self.cfg, self.db, 100)

    def request(self, host, path, data, *args):
        if host == "api.telegram.org":
            if path.endswith("getChatMember"):
                return {"ok": True, "result": {"status": "administrator"}}
            self.sent.append(data["text"])
            return {"ok": True, "result": True}
        self.assertEqual((host, path), ("looksmm.ru", "/api/v2"))
        self.assertEqual(data["key"], "dummy")
        if data["action"] == "services":
            return [self.item]
        if data["action"] == "balance":
            return self.wallet
        self.assertEqual(data["action"], "add")
        self.orders.append((data["link"], data["quantity"], data["service"]))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def command(self, cmd, uid=17):
        self.bot.handle({"message": {"chat": {"type": "private", "id": uid},
                                     "from": {"id": uid}, "text": cmd}})

    def test_forwarded_pair_and_proof(self):
        self.bot.handle(event(1, photo=[{}], forward_origin={"type": "user"}))
        self.bot.handle(event(2, text="отзыв", forward_origin={"type": "hidden_user"}))
        self.bot.handle(event(3, "hoketmedia", photo=[{}], caption="выплата"))
        self.assertEqual(self.orders, [("https://t.me/hoketshop/1", 450, 1999),
                                       ("https://t.me/hoketshop/2", 450, 1999),
                                       ("https://t.me/hoketmedia/3", 40, 1999)])

    def test_no_duplicates_after_restart_or_album(self):
        self.bot.handle(event(1))
        self.bot = main.Bot(self.cfg, self.db, 103)
        self.bot.handle(event(1))
        self.bot.handle(event(2, photo=[{}], media_group_id="777"))
        self.bot.handle(event(3, photo=[{}], media_group_id="777"))
        self.assertEqual(len(self.orders), 2)

    def test_skip_edits_old_posts_other_channels_and_service_messages(self):
        self.bot.handle({"edited_channel_post": event(1)["channel_post"]})
        self.bot.handle(event(2, date=90))
        self.bot.handle(event(3, "other"))
        self.bot.handle(event(4, pinned_message={"text": "pin"}))
        self.assertFalse(self.orders)

    def test_price_and_identity(self):
        self.item["rate"] = "0.2001"
        self.bot.handle(event(1))
        self.item.update(rate="0.20", name="Telegram Просмотры на пост [Быстрые]")
        self.bot.handle(event(2))
        self.wallet["currency"] = "USD"
        self.bot.handle(event(3))
        self.assertFalse(self.orders)

    def test_limits_and_balance(self):
        self.item.update(rate="0.20", min=50)
        self.bot.handle(event(1, "hoketmedia"))
        self.bot.handle(event(2))
        self.wallet["balance"] = "0.01"
        self.bot.handle(event(3))
        self.assertEqual(self.orders, [("https://t.me/hoketshop/2", 450, 1999)])

    def test_unknown_outcome_no_retry(self):
        self.answer = main.Problem("Timeout")
        self.bot.handle(event(1))
        self.bot.handle(event(1))
        self.assertIn("Сверь историю", self.sent[-1])
        self.assertEqual(len(self.orders), 1)

    def test_default_is_test_and_live_skips_backlog(self):
        with patch.dict(os.environ, {"BOT_TOKEN": "12:fake"}, clear=True):
            self.assertTrue(main.Settings.load().test)
            os.environ["DRY_RUN"] = "false"
            with self.assertRaises(main.Problem):
                main.Settings.load()
        test = main.Bot(replace(self.cfg, test=True), self.db, 100)
        test.handle(event(1))
        live = main.Bot(self.cfg, self.db, 103)
        live.handle(event(2, date=102))
        self.assertFalse(self.orders)
        live.handle(event(3, date=104))
        self.assertEqual(len(self.orders), 1)

    def test_owner_only_and_pause(self):
        self.command("/check", 77)
        self.command("/pause", 77)
        self.assertFalse(self.sent)
        self.command("/check")
        self.assertIn("0.007972", self.sent[-1])
        self.bot.handle(event(1))
        self.command("/pause")
        self.bot.handle(event(2))
        with patch("main.time.time", return_value=105):
            self.command("/resume")
        self.bot.handle(event(3, date=104))
        self.bot.handle(event(4, date=106))
        self.assertEqual(len(self.orders), 2)
        self.command("/last")
        self.assertIn("№555", self.sent[-1])


if __name__ == "__main__":
    unittest.main()

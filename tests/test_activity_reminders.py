"""Offline acceptance for schedule, subscription, delivery and command routing."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config
import feishu
import httpx
from activity_reminders import ActivityReminders, BEIJING, ReminderStore, WorkCalendar
from commands import parse_command


def bj(value):
    return datetime.fromisoformat(value).replace(tzinfo=BEIJING)


class CalendarTests(unittest.TestCase):
    def setUp(self):
        self.calendar = WorkCalendar()

    def test_holidays_and_makeup_workdays_for_both_years(self):
        for year, holiday_count, extra_count in ((2026, 33, 6), (2027, 29, 5)):
            holidays, extra = self.calendar.years[year]
            self.assertEqual(len(holidays), holiday_count)
            self.assertEqual(len(extra), extra_count)
            for day in holidays:
                self.assertFalse(self.calendar.is_workday(day), day)
            for day in extra:
                self.assertTrue(self.calendar.is_workday(day), day)
        for value in ("2026-12-26", "2026-12-27", "2027-02-13", "2027-09-15"):
            self.assertFalse(self.calendar.is_workday(date.fromisoformat(value)), value)
        for value in ("2026-12-25", "2027-01-04", "2027-02-14", "2027-05-08"):
            self.assertTrue(self.calendar.is_workday(date.fromisoformat(value)), value)

    def test_exactly_twelve_slots_with_inclusive_end(self):
        slots = [self.calendar.due_slot(bj(f"2026-12-25T{hour:02}:00:05")) for hour in range(24)]
        self.assertEqual([hour for hour, slot in enumerate(slots) if slot], list(range(11, 23)))
        for value in ("2026-12-25T10:59:59", "2026-12-25T11:01:00", "2026-12-25T22:01:00",
                      "2026-12-26T11:00:00", "2027-01-01T11:00:00"):
            self.assertIsNone(self.calendar.due_slot(bj(value)), value)
        self.assertIsNotNone(self.calendar.due_slot(bj("2027-02-14T11:00:00")))

    def test_host_timezone_does_not_change_beijing_schedule(self):
        self.assertEqual(self.calendar.due_slot(datetime(2026, 12, 25, 3, tzinfo=timezone.utc)),
                         "2026-12-25T11:00:00+08:00")
        self.assertIsNone(self.calendar.due_slot(datetime(2026, 12, 25, 16, tzinfo=timezone.utc)))

    def test_next_slot_skips_weekends_holidays_and_crosses_year(self):
        for start, expected in (("2026-12-25T10:00:00", "2026-12-25T11:00:00"),
                                ("2026-12-25T11:15:00", "2026-12-25T12:00:00"),
                                ("2026-12-25T22:00:00", "2026-12-28T11:00:00"),
                                ("2026-12-31T22:00:00", "2027-01-04T11:00:00"),
                                ("2027-02-04T22:00:00", "2027-02-14T11:00:00")):
            self.assertEqual(self.calendar.next_time(bj(start)), bj(expected))

    def test_missing_year_never_falls_back_to_weekdays(self):
        with self.assertRaisesRegex(ValueError, "2028"):
            self.calendar.due_slot(bj("2028-01-03T11:00:00"))
        with self.assertRaisesRegex(ValueError, "2028"):
            self.calendar.next_time(bj("2027-12-31T22:00:00"))


class ReminderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp_root = ROOT / ".test-tmp"
        temp_root.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=temp_root)
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / "reminders"
        self.now = bj("2026-12-25T10:30:00")
        self.sender = AsyncMock(return_value="om_synthetic")
        self.service = ActivityReminders(self.directory, sender=self.sender, clock=lambda: self.now)

    async def test_no_side_effects_until_explicit_opt_in(self):
        await self.service.tick()
        self.assertIn("未开启", await self.service.command("ou_test", "状态"))
        await self.service.command("ou_test", "关闭")
        self.assertIn("用法", await self.service.command("ou_test", "错误参数"))
        self.assertIn("未识别", await self.service.command("anonymous", "开启"))
        self.assertFalse(self.directory.exists())
        self.sender.assert_not_awaited()

    async def test_subscription_persists_and_only_affects_self(self):
        response = await self.service.command("ou_test", "开启")
        self.assertIn("2026-12-25 11:00", response)
        self.sender.assert_not_awaited()
        restarted = ActivityReminders(self.directory, sender=self.sender, clock=lambda: self.now)
        self.assertIn("已开启", await restarted.command("ou_test", "状态"))
        await restarted.command("ou_other", "开启")
        await restarted.command("ou_test", "关闭")
        self.assertEqual(restarted.store.active_users(), ["ou_other"])

    async def test_all_twelve_reminders_once_with_restart_and_no_backfill(self):
        await self.service.command("ou_test", "开启")
        for hour in range(11, 23):
            self.now = bj(f"2026-12-25T{hour}:00:03")
            await self.service.tick()
            restarted = ActivityReminders(self.directory, sender=self.sender, clock=lambda: self.now)
            await restarted.tick()
        self.assertEqual(self.sender.await_count, 12)
        self.assertEqual(len({call.kwargs["uuid"] for call in self.sender.await_args_list}), 12)
        for value in ("2026-12-25T23:00:00", "2026-12-28T13:20:00"):
            self.now = bj(value)
            await self.service.tick()
        self.assertEqual(self.sender.await_count, 12)
        self.now = bj("2026-12-28T14:00:00")
        await self.service.tick()
        self.assertEqual(self.sender.await_count, 13)

    async def test_enable_at_an_hour_waits_until_next_hour_and_repeat_enable_keeps_subscription(self):
        self.now = bj("2026-12-25T11:00:00")
        await self.service.command("ou_test", "开启")
        await self.service.tick()
        self.sender.assert_not_awaited()
        self.now = bj("2026-12-25T11:59:00")
        await self.service.command("ou_test", "开启")
        self.now = bj("2026-12-25T12:00:00")
        await self.service.tick()
        self.sender.assert_awaited_once()
        await self.service.command("ou_test", "关闭")
        await self.service.command("ou_test", "开启")
        await self.service.tick()
        self.sender.assert_awaited_once()

    async def test_makeup_sunday_sends_holiday_and_disabled_user_do_not(self):
        await self.service.command("ou_test", "开启")
        for value in ("2026-12-26T11:00:00", "2027-02-05T11:00:00"):
            self.now = bj(value)
            await self.service.tick()
        self.sender.assert_not_awaited()
        self.now = bj("2027-02-14T11:00:00")
        await self.service.tick()
        self.sender.assert_awaited_once()
        await self.service.command("ou_test", "关闭")
        self.now = bj("2027-02-14T12:00:00")
        await self.service.tick()
        self.sender.assert_awaited_once()

    async def test_concurrent_instances_claim_same_slot_only_once(self):
        await self.service.command("ou_test", "开启")
        slot = bj("2026-12-25T11:00:00").isoformat()
        def claim(_):
            return ReminderStore(self.service.store.path).claim("ou_test", slot)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(claim, range(8)))
        self.assertEqual(sum(results), 1)

    async def test_retries_are_bounded_and_reuse_same_uuid(self):
        await self.service.command("ou_test", "开启")
        self.now = bj("2026-12-25T11:00:00")
        self.sender.side_effect = [TimeoutError(), None, "om_success"]
        with patch("activity_reminders.asyncio.sleep", new_callable=AsyncMock):
            await self.service.tick()
        self.assertEqual(self.sender.await_count, 3)
        self.assertEqual(len({call.kwargs["uuid"] for call in self.sender.await_args_list}), 1)
        await self.service.tick()
        self.assertEqual(self.sender.await_count, 3)

    async def test_exhausted_delivery_is_not_replayed_by_later_tick(self):
        await self.service.command("ou_test", "开启")
        self.now = bj("2026-12-25T11:00:00")
        self.sender.return_value = None
        with patch("activity_reminders.asyncio.sleep", new_callable=AsyncMock):
            await self.service.tick()
            await self.service.tick()
        self.assertEqual(self.sender.await_count, 3)

    async def test_retry_stops_after_minute_or_when_user_disables(self):
        for stop_reason in ("minute", "disable"):
            with self.subTest(stop_reason=stop_reason):
                self.now = bj("2026-12-25T10:30:00")
                user = f"ou_{stop_reason}"
                await self.service.command(user, "开启")
                self.now = bj("2026-12-25T11:00:58")
                async def fail(*args, **kwargs):
                    if stop_reason == "minute":
                        self.now = bj("2026-12-25T11:01:00")
                    else:
                        self.service.store.disable(user)
                    raise TimeoutError()
                self.sender.reset_mock()
                self.sender.side_effect = fail
                with patch("activity_reminders.asyncio.sleep", new_callable=AsyncMock):
                    await self.service.tick()
                self.sender.assert_awaited_once()
                self.service.store.disable(user)

    async def test_unknown_year_pauses_existing_subscription_and_rejects_new_one(self):
        await self.service.command("ou_test", "开启")
        self.now = bj("2028-01-03T11:00:00")
        self.assertIn("2028", await self.service.command("ou_new", "开启"))
        self.assertFalse(self.service.store.is_enabled("ou_new"))
        self.assertIn("已暂停", await self.service.command("ou_test", "状态"))
        with self.assertRaisesRegex(ValueError, "2028"):
            await self.service.tick()
        self.sender.assert_not_awaited()

    async def test_main_routes_arguments_privately_and_reset_keeps_subscription(self):
        spec = importlib.util.spec_from_file_location("bot_main_reminder_test", ROOT / "main.py")
        module = importlib.util.module_from_spec(spec)
        with patch.object(config, "assert_ready"), patch("threading.Thread.start"):
            spec.loader.exec_module(module)
        self.addCleanup(module._bg_loop.close)
        with patch.object(module, "activity_reminders", self.service), \
                patch.object(module, "get_user_name", AsyncMock(return_value="synthetic")), \
                patch.object(module, "reply_text", AsyncMock()) as reply:
            event = {"sender": {"sender_id": {"open_id": "ou_test"}},
                     "message": {"message_id": "om_test", "chat_type": "group",
                                 "message_type": "text", "content": json.dumps({"text": "/活动提醒 开启"})}}
            await module._handle_message(event)
            self.assertFalse(self.directory.exists())
            reply.assert_not_awaited()
            event["message"]["chat_type"] = "p2p"
            await module._handle_message(event)
            self.assertTrue(self.service.store.is_enabled("ou_test"))
            self.assertIn("已开启", reply.await_args.args[1])
            event["message"]["content"] = json.dumps({"text": "/reset"})
            await module._handle_message(event)
            self.assertTrue(self.service.store.is_enabled("ou_test"))
            self.assertEqual(parse_command("/活动提醒 关闭"), ("/活动提醒", "关闭"))
            for text, expected in (("/help", "/活动提醒"), ("/ping", "pong")):
                event["message"]["content"] = json.dumps({"text": text})
                await module._handle_message(event)
                self.assertIn(expected, reply.await_args.args[1])

    async def test_startup_keeps_one_sdk_connection_and_closes_reminders(self):
        spec = importlib.util.spec_from_file_location("bot_main_reminder_startup", ROOT / "main.py")
        module = importlib.util.module_from_spec(spec)
        with patch.object(config, "assert_ready"), patch("threading.Thread.start"):
            spec.loader.exec_module(module)
        self.addCleanup(module._bg_loop.close)
        client = Mock()
        client.start.side_effect = RuntimeError("synthetic disconnect")
        with patch.object(module.activity_reminders, "start") as start, \
                patch.object(module.activity_reminders, "close") as close, \
                patch.object(module.lark.ws, "Client", return_value=client) as constructor:
            with self.assertRaisesRegex(RuntimeError, "synthetic disconnect"):
                module.main()
            constructor.assert_called_once()
            start.assert_called_once()
            close.assert_called_once()

    async def test_original_three_environment_settings_are_still_sufficient(self):
        with patch.object(config, "FEISHU_APP_ID", "synthetic-app"), \
                patch.object(config, "FEISHU_APP_SECRET", "synthetic-secret"), \
                patch.object(config, "DIFY_API_KEY", "synthetic-key"):
            config.assert_ready()


class FeishuSendTests(unittest.IsolatedAsyncioTestCase):
    async def test_proactive_message_uses_open_id_text_and_uuid(self):
        def handler(request):
            self.assertEqual(request.url.path, "/open-apis/im/v1/messages")
            self.assertEqual(request.url.params["receive_id_type"], "open_id")
            body = json.loads(request.content)
            self.assertEqual(body["receive_id"], "ou_synthetic")
            self.assertEqual(body["msg_type"], "text")
            self.assertEqual(json.loads(body["content"]), {"text": "站起来活动一下"})
            self.assertEqual(body["uuid"], "synthetic-delivery-id")
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_result"}})
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch.object(feishu, "get_tenant_access_token", AsyncMock(return_value="synthetic-token")), \
                patch.object(feishu.httpx, "AsyncClient", return_value=client):
            result = await feishu.send_text("ou_synthetic", "站起来活动一下", uuid="synthetic-delivery-id")
        self.assertEqual(result, "om_result")


if __name__ == "__main__":
    unittest.main()

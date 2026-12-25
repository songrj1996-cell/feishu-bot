"""Opt-in private reminders; offline Chinese work calendar and durable slot claims."""
import asyncio
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import sqlite3
import threading
import uuid

from feishu import send_text

logger = logging.getLogger(__name__)
BEIJING = timezone(timedelta(hours=8), name="Asia/Shanghai")
SCHEDULE = "北京时间 11:00—22:00，每小时整点一次（含 22:00），按中国法定工作日，含调休。"
REMINDER_TEXT = "⏰ 到点啦，站起来活动一下吧！走动两三分钟，伸展一下肩颈，顺便喝口水～"


class WorkCalendar:
    def __init__(self, path: Path | None = None):
        path = path or Path(__file__).with_name("china_workdays.json")
        entries = json.loads(path.read_text(encoding="utf-8"))
        self.years = {}
        for year_text, entry in entries.items():
            year = int(year_text)
            holidays = set()
            for start_text, end_text in entry["holidays"]:
                start, end = date.fromisoformat(start_text), date.fromisoformat(end_text)
                if start.year != year or end.year != year or end < start:
                    raise ValueError("invalid holiday range")
                holidays.update(start + timedelta(days=i) for i in range((end - start).days + 1))
            extra = {date.fromisoformat(value) for value in entry["extra_workdays"]}
            if any(day.year != year for day in extra) or holidays & extra:
                raise ValueError("invalid extra workday")
            self.years[year] = (holidays, extra)

    def is_workday(self, day: date) -> bool:
        if day.year not in self.years:
            raise ValueError(f"缺少 {day.year} 年官方工作日日历，活动提醒已暂停，需更新日历。")
        holidays, extra = self.years[day.year]
        return day in extra or (day.weekday() < 5 and day not in holidays)

    def due_slot(self, now: datetime) -> str | None:
        now = now.astimezone(BEIJING)
        if now.minute != 0 or not 11 <= now.hour <= 22:
            return None
        if not self.is_workday(now.date()):
            return None
        return now.replace(second=0, microsecond=0).isoformat()

    def next_time(self, now: datetime) -> datetime:
        candidate = now.astimezone(BEIJING).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        # Any missing year raises explicitly rather than silently using weekdays.
        for _ in range(24 * 370):
            if 11 <= candidate.hour <= 22 and self.is_workday(candidate.date()):
                return candidate
            candidate += timedelta(hours=1)
        raise ValueError("未找到下次活动提醒时间，请检查工作日日历。")


class ReminderStore:
    def __init__(self, path: Path):
        self.path = path

    def _connect(self):
        return sqlite3.connect(self.path, timeout=5)

    def enable(self, open_id: str, now: datetime):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS subscriptions (
                open_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL,
                enabled_at REAL NOT NULL, last_slot TEXT NOT NULL DEFAULT '')""")
            db.execute("""INSERT INTO subscriptions(open_id, enabled, enabled_at) VALUES (?, 1, ?)
                ON CONFLICT(open_id) DO UPDATE SET enabled=1, enabled_at=excluded.enabled_at
                WHERE subscriptions.enabled=0""", (open_id, now.timestamp()))

    def disable(self, open_id: str):
        if self.path.exists():
            with closing(self._connect()) as db, db:
                db.execute("UPDATE subscriptions SET enabled=0 WHERE open_id=?", (open_id,))

    def active_users(self) -> list[str]:
        if not self.path.exists():
            return []
        with closing(self._connect()) as db:
            return [row[0] for row in db.execute("SELECT open_id FROM subscriptions WHERE enabled=1")]

    def is_enabled(self, open_id: str) -> bool:
        if not self.path.exists():
            return False
        with closing(self._connect()) as db:
            row = db.execute("SELECT enabled FROM subscriptions WHERE open_id=?", (open_id,)).fetchone()
            return bool(row and row[0])

    def claim(self, open_id: str, slot: str) -> bool:
        with closing(self._connect()) as db, db:
            result = db.execute("""UPDATE subscriptions SET last_slot=?
                WHERE open_id=? AND enabled=1 AND enabled_at<? AND last_slot<?""",
                (slot, open_id, datetime.fromisoformat(slot).timestamp(), slot))
            return result.rowcount == 1


class ActivityReminders:
    def __init__(self, directory: Path, *, sender=None, clock=None, calendar=None):
        self.store = ReminderStore(directory / "subscriptions.sqlite3")
        self.calendar = calendar or WorkCalendar()
        self.sender = sender or send_text
        self.clock = clock or (lambda: datetime.now(BEIJING))
        self.stop_event = threading.Event()
        self.thread = None
        self._warned_year = None

    async def command(self, open_id: str, arg: str) -> str:
        if not open_id or open_id == "anonymous":
            return "未识别到你的飞书账号，请在机器人私聊中重试。"
        if arg not in {"开启", "关闭", "状态", ""}:
            return "用法：/活动提醒 开启｜关闭｜状态"
        now = self.clock()
        if arg == "关闭":
            self.store.disable(open_id)
            return "已关闭你的活动提醒。"
        if arg == "开启":
            try:
                next_time = self.calendar.next_time(now)
            except ValueError as exc:
                return str(exc)
            self.store.enable(open_id, now)
            return (f"已开启你的私聊活动提醒。\n{SCHEDULE}\n"
                    f"下次提醒：{next_time:%Y-%m-%d %H:%M}。\n发送 /活动提醒 关闭 可停止。")
        if not self.store.is_enabled(open_id):
            return f"你的活动提醒未开启。\n{SCHEDULE}\n发送 /活动提醒 开启 即可订阅。"
        try:
            upcoming = f"下次提醒：{self.calendar.next_time(now):%Y-%m-%d %H:%M}。"
        except ValueError as exc:
            upcoming = str(exc)
        return f"你的私聊活动提醒已开启。\n{SCHEDULE}\n{upcoming}"

    async def _deliver(self, open_id: str, slot: str):
        # Stable for retries/restarts; Feishu also deduplicates using the UUID.
        delivery_id = uuid.uuid5(uuid.NAMESPACE_URL, f"activity-reminder:{open_id}:{slot}").hex
        for attempt in range(3):
            if (self.stop_event.is_set() or not self.store.is_enabled(open_id)
                    or self.calendar.due_slot(self.clock()) != slot):
                return
            try:
                message_id = await self.sender(open_id, REMINDER_TEXT, uuid=delivery_id)
                if message_id:
                    return
            except Exception as exc:
                # Do not print recipient IDs, credentials or API response bodies.
                logger.warning("Activity reminder delivery failed: %s", type(exc).__name__)
            if attempt < 2:
                await asyncio.sleep(5)
        logger.warning("Activity reminder delivery exhausted for slot %s", slot)

    async def tick(self):
        users = self.store.active_users()
        if not users:
            return
        slot = self.calendar.due_slot(self.clock())
        if slot is None:
            return
        for open_id in users:
            # Check again after earlier sends: never backfill an expired hour.
            if self.calendar.due_slot(self.clock()) != slot:
                break
            if self.store.claim(open_id, slot):
                await self._deliver(open_id, slot)

    async def run(self):
        while not self.stop_event.is_set():
            try:
                await self.tick()
            except ValueError as exc:
                year = self.clock().astimezone(BEIJING).year
                if self._warned_year != year:
                    logger.error("Activity reminders paused: %s", exc)
                    self._warned_year = year
            except Exception as exc:
                logger.warning("Activity reminder worker: %s", type(exc).__name__)
            await asyncio.sleep(5)

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=lambda: asyncio.run(self.run()),
                                           name="activity-reminders", daemon=True)
            self.thread.start()

    def close(self):
        self.stop_event.set()
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=2)

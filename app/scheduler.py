# -*- coding: utf-8 -*-
"""定时任务：每天到点自动抓取新剧。"""
from __future__ import annotations

import logging
from datetime import datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from . import crawler, db

log = logging.getLogger("drama.scheduler")

JOB_ID = "daily_new_drama_crawl"


class SchedulerService:
    def __init__(self) -> None:
        self.scheduler: AsyncIOScheduler | None = None
        self.timezone_name: str = "Asia/Shanghai"
        self.daily_time: str = "09:00"

    # ------------------------------------------------------------------
    def start(self) -> None:
        settings = db.get_settings()
        self.timezone_name = settings.get("timezone") or "Asia/Shanghai"
        self.daily_time = settings.get("daily_time") or "09:00"
        self.scheduler = AsyncIOScheduler(timezone=self.timezone_name)
        self._schedule_job()
        self.scheduler.start()
        log.info("定时任务已启动：每天 %s (%s)", self.daily_time, self.timezone_name)

    def _schedule_job(self) -> None:
        if self.scheduler is None:
            return
        hour, minute = parse_hhmm(self.daily_time)
        trigger = CronTrigger(hour=hour, minute=minute, timezone=self.timezone_name)
        self.scheduler.add_job(
            self._run, trigger=trigger, id=JOB_ID, name="每日新剧抓取刷新",
            replace_existing=True, coalesce=True, misfire_grace_time=3600, max_instances=1,
        )

    async def _run(self) -> None:
        log.info("定时抓取触发")
        try:
            crawler.manager.start_crawl(trigger="schedule")
        except RuntimeError:
            log.warning("定时抓取跳过：已有抓取任务在进行")

    def reschedule(self, daily_time: str | None = None, timezone_name: str | None = None) -> None:
        old_tz = self.timezone_name
        if daily_time:
            parse_hhmm(daily_time)  # 校验格式
            self.daily_time = daily_time
        if timezone_name:
            self.timezone_name = timezone_name
        if self.scheduler is None:
            return
        if self.timezone_name != old_tz:
            # 时区变化需要重建调度器
            self.scheduler.shutdown(wait=False)
            self.scheduler = AsyncIOScheduler(timezone=self.timezone_name)
            self._schedule_job()
            self.scheduler.start()
        else:
            self._schedule_job()

    def next_run(self) -> str | None:
        if self.scheduler is None:
            return None
        job = self.scheduler.get_job(JOB_ID)
        if job is None or job.next_run_time is None:
            return None
        return job.next_run_time.isoformat()

    def status(self) -> dict:
        nr = self.next_run()
        next_display = ""
        if nr:
            try:
                dt = datetime.fromisoformat(nr)
                next_display = dt.strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                next_display = nr
        return {
            "running": bool(self.scheduler and self.scheduler.running),
            "daily_time": self.daily_time,
            "timezone": self.timezone_name,
            "next_run": nr,
            "next_run_display": next_display,
        }

    def shutdown(self) -> None:
        if self.scheduler is not None:
            try:
                self.scheduler.shutdown(wait=False)
            except Exception:  # noqa: BLE001
                pass


def parse_hhmm(value: str) -> tuple[int, int]:
    try:
        hh, mm = str(value).strip().split(":")
        hour, minute = int(hh), int(mm)
    except (ValueError, AttributeError) as exc:
        raise ValueError("时间格式应为 HH:MM，例如 09:00") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("时间超出范围")
    return hour, minute


service = SchedulerService()

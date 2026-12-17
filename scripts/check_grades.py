#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import hmac
import re
import sys
import time
import unicodedata
from datetime import date, datetime
from zoneinfo import ZoneInfo

from config import ConfigError, Settings, load_settings
from completion import completion_key
from grade_source import GradeSourceError, VerificationRequired, fetch_grades
from models import Grade
from notifications import NotificationError, send_channel, send_email
from report import weighted_average, write_transcript
from state import MonitorState, load_state, save_state


class MonitorError(RuntimeError):
    pass


def normalized_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    return re.sub(r"\s+", "", normalized).casefold()


def shanghai_today() -> date:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def is_complete(settings: Settings, grades: list[Grade]) -> bool:
    if settings.completion_mode == "names":
        names = {normalized_name(grade.course_name) for grade in grades}
        expected = {normalized_name(name) for name in settings.expected_course_names}
        return expected.issubset(names)
    if settings.completion_mode == "count":
        return len(grades) >= settings.expected_grade_count
    return bool(grades and settings.monitor_until and shanghai_today() >= settings.monitor_until)


def should_skip(settings: Settings) -> bool:
    today = shanghai_today()
    if settings.force_check:
        print("Manual force check enabled; monitor switch and date window are ignored.")
        return False
    if not settings.enabled:
        print("Monitor disabled.")
        return True
    if settings.check_start_date and today < settings.check_start_date:
        print("Monitor has not reached its start date.")
        return True
    if settings.monitor_until and today > settings.monitor_until:
        print("Monitor has passed its stop date.")
        return True
    return False


def fetch_grades_with_retry(
    settings: Settings,
    attempts: int = 3,
    delay_seconds: float = 3,
) -> list[Grade]:
    for attempt in range(1, attempts + 1):
        try:
            return asyncio.run(fetch_grades(settings))
        except VerificationRequired:
            raise
        except GradeSourceError:
            if attempt == attempts:
                raise
            print(f"JWXT attempt {attempt} failed; retrying.", file=sys.stderr)
            time.sleep(delay_seconds)
    raise AssertionError("unreachable")


def format_grades(grades: list[Grade], average_gpa: float | None = None) -> str:
    lines = []
    for grade in grades:
        details = [f"成绩：{grade.score}"]
        if grade.gpa:
            details.append(f"绩点：{grade.gpa}")
        if grade.credit:
            details.append(f"学分：{grade.credit}")
        lines.append(f"{grade.course_name}｜{'，'.join(details)}")
    if average_gpa is not None:
        lines.append(f"平均绩点：{average_gpa:.2f}")
    return "\n".join(lines)


def completion_summary(settings: Settings, grades: list[Grade]) -> str:
    average_gpa = weighted_average(grades, "gpa")
    message = "已到设定的监控截止日期。" if settings.completion_mode == "date" else "本学期成绩已全部到齐。"
    parts = [message]
    if average_gpa is not None:
        parts.append(f"平均绩点：{average_gpa:.2f}")
    return "\n".join(parts)


def initialize_channel_baselines(state: MonitorState, channels: tuple[str, ...], current_hashes: set[str]) -> None:
    for channel in channels:
        if channel not in state.delivered_by_channel:
            state.delivered_by_channel[channel] = set(current_hashes)
            print(f"Initialized notification channel: channel={channel}.")


def deliver_realtime(
    settings: Settings,
    state: MonitorState,
    grades_by_hash: dict[str, Grade],
    detected_complete: bool,
) -> list[str]:
    failures: list[str] = []
    completion_marker = f"completion:{settings.semester}"
    all_grades = list(grades_by_hash.values())
    average_gpa = weighted_average(all_grades, "gpa")
    for channel in settings.notifications.realtime_channels():
        delivered = state.delivered(channel)
        pending_hashes = [item for item in grades_by_hash if item not in delivered]
        pending_grades = [grades_by_hash[item] for item in pending_hashes]
        try:
            if pending_grades:
                send_channel(
                    settings.notifications,
                    channel,
                    "NJFU GPA 新成绩",
                    format_grades(pending_grades, average_gpa),
                )
        except NotificationError as exc:
            failures.append(f"{channel}: {exc}")
        else:
            delivered.intersection_update({completion_marker})
            delivered.update(grades_by_hash)

        if detected_complete and completion_marker not in delivered:
            try:
                send_channel(
                    settings.notifications,
                    channel,
                    "NJFU GPA 成绩已齐",
                    completion_summary(settings, all_grades),
                )
                delivered.add(completion_marker)
            except NotificationError as exc:
                failures.append(f"{channel}: {exc}")
    return failures


def deliver_email(
    settings: Settings,
    state: MonitorState,
    grades: list[Grade],
    detected_complete: bool,
    new_count: int,
) -> list[str]:
    if not settings.notifications.email_enabled():
        return []
    completion_marker = f"completion:{settings.semester}"
    delivered = state.delivered("email")
    current_hashes = {grade.identity(settings.state_salt) for grade in grades}
    state.email_pending_count += new_count
    # Legacy email states contain only the marker, so their pending work is retained.
    if delivered - {completion_marker} and not current_hashes - delivered:
        state.email_pending_count = 0
    threshold_reached = state.email_pending_count >= settings.email_batch_size or (
        detected_complete and state.email_pending_count > 0
    )
    final_due = (
        detected_complete
        and settings.final_report_enabled
        and completion_marker not in delivered
    )
    if not threshold_reached and not final_due:
        return []

    subject = f"NJFU {settings.semester} {'最终成绩单' if final_due else '成绩更新'}"
    try:
        html = write_transcript(settings.report_path, grades, settings.semester, settings.username)
        send_email(settings.notifications, subject, completion_summary(settings, grades), html)
    except NotificationError as exc:
        return [f"email: {exc}"]
    except OSError as exc:
        return [f"email: report generation failed: {type(exc).__name__}"]
    state.email_pending_count = 0
    delivered.intersection_update({completion_marker})
    delivered.update(current_hashes)
    if final_due:
        delivered.add(completion_marker)
    return []


def deliver_health_alert(settings: Settings, count: int, *, verification: bool = False) -> bool:
    title = "NJFU GPA 监控需要处理"
    body = f"已连续 {count} 次无法读取教务系统。请重新打开设置页验证登录；通知中未包含课程或成绩。"
    if verification:
        body = "学校要求二次认证，本轮已停止查分。请在学校官方页面完成验证；本机验证不一定适用于云端。"
    sent = False
    for channel in settings.notifications.realtime_channels():
        try:
            send_channel(settings.notifications, channel, title, body)
            sent = True
        except NotificationError:
            print(f"Health alert failed: channel={channel}.", file=sys.stderr)
    if settings.notifications.email_enabled():
        try:
            send_email(settings.notifications, title, body, f"<p>{body}</p>")
            sent = True
        except NotificationError:
            print("Health alert failed: channel=email.", file=sys.stderr)
    return sent


def run() -> None:
    settings = load_settings()
    state = load_state(settings.state_path, settings.semester)
    if should_skip(settings):
        return
    channels = settings.notifications.realtime_channels()
    if not channels and not settings.notifications.email_enabled():
        raise MonitorError("Configure at least one notification channel.")
    key = completion_key(
        semester=settings.semester, mode=settings.completion_mode, count=settings.expected_grade_count,
        names=settings.expected_course_names,
        until=settings.monitor_until.isoformat() if settings.monitor_until else "",
        channels=channels + (("email",) if settings.notifications.email_enabled() else ()),
        final_report=settings.final_report_enabled, salt=settings.state_salt, username=settings.username,
    )
    same_policy = hmac.compare_digest(state.completion_key, key)
    if state.complete and same_policy and not settings.force_check:
        print("Monitoring completed under the current configuration; skipping JWXT login.")
        return
    if state.completion_key and not same_policy:
        for delivered in state.delivered_by_channel.values():
            delivered.discard(f"completion:{settings.semester}")

    try:
        grades = fetch_grades_with_retry(settings)
    except VerificationRequired:
        if not state.verification_alerted:
            state.verification_alerted = deliver_health_alert(settings, 0, verification=True)
        save_state(settings.state_path, state)
        raise
    except GradeSourceError:
        state.consecutive_failures += 1
        if state.consecutive_failures >= 3 and state.consecutive_failures % 3 == 0:
            deliver_health_alert(settings, state.consecutive_failures)
        save_state(settings.state_path, state)
        raise
    state.consecutive_failures = 0
    state.verification_alerted = False
    grades_by_hash = {grade.identity(settings.state_salt): grade for grade in grades}
    current_hashes = set(grades_by_hash)
    detected_complete = is_complete(settings, grades)

    if not state.initialized:
        state.initialized = True
        state.observed_hashes = set(current_hashes)
        if not settings.notify_on_first_run:
            baseline_channels = channels + (("email",) if settings.notifications.email_enabled() else ())
            initialize_channel_baselines(state, baseline_channels, current_hashes)
        new_count = len(current_hashes) if settings.notify_on_first_run else 0
    else:
        new_count = len(current_hashes - state.observed_hashes)
        initialize_channel_baselines(state, channels, current_hashes)

    failures = deliver_realtime(settings, state, grades_by_hash, detected_complete)
    failures.extend(deliver_email(settings, state, grades, detected_complete, new_count))
    state.observed_hashes = set(current_hashes)
    state.complete = detected_complete and not failures
    state.completion_key = key
    save_state(settings.state_path, state)
    print(f"Grade check finished: changed={new_count > 0} complete={state.complete}.")
    if failures:
        raise MonitorError("Notification delivery failed: " + "; ".join(failures))


def main() -> int:
    try:
        run()
        return 0
    except (ConfigError, GradeSourceError, MonitorError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

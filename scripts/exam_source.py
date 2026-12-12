from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import re
import sys
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from html import escape
from html.parser import HTMLParser
from types import SimpleNamespace
from typing import Any, Protocol
from urllib.parse import urljoin, urlparse

from config import DEFAULT_BASE_URL, beijing_today, infer_semester
from models import Exam


class ExamSourceError(RuntimeError):
    pass


class ExamStageError(ExamSourceError):
    def __init__(self, stage: str, reason: str) -> None:
        self.stage = stage if stage in {"open_login", "login", "fill_username", "fill_password", "submit_login", "wait_login", "open_exam", "discover_projects"} else "browser"
        self.reason = reason if reason in {"timeout", "browser"} else "browser"
        super().__init__("Exam query unavailable")


AUTH_STAGES = frozenset(
    {
        "login",
        "wait_login",
        "open_exam",
        "exam_form",
        "discover_projects",
        "submit_query",
        "follow_redirect",
        "read_frame",
        "parse_table",
        "unknown",
    }
)
AUTH_REASONS = frozenset(
    {
        "missing_credentials",
        "credentials_rejected",
        "verification_required",
        "account_locked",
        "still_on_login",
        "session_expired",
        "http_downgrade",
        "top_login_redirect",
        "frame_login_redirect",
        "iframe_login_blocked",
        "stub_login_redirect",
        "cas_session_rejected",
        "cas_loop_on_exam_list",
        "form_unavailable",
        "auth",
    }
)


class ExamAuthenticationError(ExamSourceError):
    def __init__(
        self,
        message: str = "NJFU authentication failed",
        *,
        stage: str = "unknown",
        reason: str = "auth",
    ) -> None:
        self.stage = stage if stage in AUTH_STAGES else "unknown"
        self.reason = reason if reason in AUTH_REASONS else "auth"
        super().__init__(message)


class ExamParseError(ExamSourceError):
    pass


class ExamSettings(Protocol):
    base_url: str
    username: str
    password: str
    cookie: str
    semester: str


@dataclass(frozen=True)
class ExamProject:
    project_id: str
    name: str


@dataclass(frozen=True)
class ExamFetchResult:
    exams: tuple[Exam, ...]
    projects: tuple[ExamProject, ...]
    failed_projects: tuple[ExamProject, ...] = ()
    failure_reasons: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.failed_projects


ALLOWED_NJFU_HOSTS = {
    "jwxt.njfu.edu.cn",
    "authserver.njfu.edu.cn",
    "uia.njfu.edu.cn",
}
EXAM_QUERY_PATH = "/jsxsd/xsks/xsksap_query"
EXAM_PROJECT_PATH = "/jsxsd/xsks/xsksap_ksmc"
EXAM_LIST_PATH = "/jsxsd/xsks/xsksap_list"
EMPTY_EXAM_MARKERS = (
    "未查询到数据",
    "暂无数据",
    "没有找到你要相关信息",
    "没有找到相关数据",
    "暂无考试安排",
    "无考试安排",
)
PROJECT_QUERY_STEPS = frozenset(
    {
        "select_project",
        "select_category",
        "submit_query",
        "read_body",
        "follow_redirect",
        "read_frame",
        "parse_table",
        "dedup_exams",
    }
)


def _is_njfu_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in ALLOWED_NJFU_HOSTS


def _require_njfu_url(url: str) -> None:
    if not _is_njfu_url(url):
        raise ExamSourceError("Refusing to send credentials outside approved NJFU HTTPS hosts.")


def _upgrade_njfu_http_url(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and host in ALLOWED_NJFU_HOSTS and parsed.port in (None, 80):
        return parsed._replace(scheme="https", netloc=host).geturl()
    return url


def _is_login_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return host in {"authserver.njfu.edu.cn", "uia.njfu.edu.cn"} and "login" in parsed.path.lower()


def _cookie_entries(cookie_header: str, base_url: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for item in cookie_header.split(";"):
        if "=" not in item:
            continue
        name, value = item.strip().split("=", 1)
        if name:
            entries.append({"name": name, "value": value, "url": base_url})
    return entries


def parse_exam_projects(data: Any) -> list[ExamProject]:
    if isinstance(data, dict):
        data = data.get("data")
    if not isinstance(data, list):
        raise ExamParseError("The exam project response is not a JSON list.")

    projects: list[ExamProject] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            raise ExamParseError("The exam project response contains an invalid item.")
        project_id = str(item.get("kw0401id") or "").strip()
        name = str(item.get("ksmc") or "").strip()
        if not project_id or not name:
            raise ExamParseError("The exam project response is missing kw0401id or ksmc.")
        if project_id not in seen:
            seen.add(project_id)
            projects.append(ExamProject(project_id, name))
    return projects


async def fetch_exams(settings: ExamSettings) -> ExamFetchResult:
    try:
        return await _fetch_exams(settings)
    except ExamSourceError:
        raise
    except Exception as exc:
        raise ExamSourceError(f"Exam browser step failed: {type(exc).__name__}") from exc


async def _fetch_exams(settings: ExamSettings) -> ExamFetchResult:
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise ExamSourceError("Playwright is not installed; run pip install -r requirements.txt.") from exc

    base_url = settings.base_url.rstrip("/")
    _require_njfu_url(base_url)
    login_url = f"{base_url}/jsxsd/framework/xsMainV.jsp"
    query_url = f"{base_url}{EXAM_QUERY_PATH}"

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            locale="zh-CN",
        )
        if settings.cookie:
            cookies = _cookie_entries(settings.cookie, base_url)
            if cookies:
                await context.add_cookies(cookies)
        page = await context.new_page()
        stage = "open_login"
        try:
            await page.goto(login_url, wait_until="domcontentloaded", timeout=60000)
            if _is_login_url(page.url):
                stage = "login"
                if not settings.username or not settings.password:
                    raise ExamAuthenticationError(
                        "JW_COOKIE expired; configure JW_USERNAME and JW_PASSWORD as fallback.",
                        stage="login",
                        reason="missing_credentials",
                    )
                _require_njfu_url(page.url)
                stage = "fill_username"
                await page.fill("#username", settings.username)
                stage = "fill_password"
                await page.fill('#passwordShow:visible, #password:visible', settings.password)
                stage = "submit_login"
                await page.click('#fm1 #passbutton:visible, button[type="submit"]:visible')
                stage = "wait_login"
                await _wait_for_login_completion(page)
            _require_njfu_url(_upgrade_njfu_http_url(page.url))
            if _is_login_url(page.url):
                raise ExamAuthenticationError(
                    "Login did not complete; verify credentials or interactive verification requirements.",
                    stage="wait_login",
                    reason="still_on_login",
                )

            stage = "open_exam"
            await page.goto(query_url, wait_until="domcontentloaded", timeout=60000)
            _require_njfu_url(_upgrade_njfu_http_url(page.url))
            if _is_login_url(page.url):
                raise ExamAuthenticationError(
                    "The NJFU login session expired before the exam query.",
                    stage="open_exam",
                    reason="session_expired",
                )

            stage = "discover_projects"
            await _upgrade_insecure_njfu_form_targets(page)
            projects = await _discover_exam_projects(page, settings.semester)
            exams: list[Exam] = []
            failed: list[ExamProject] = []
            failure_reasons: list[str] = []
            seen_keys: set[str] = set()

            for project in projects:
                project_step = "select_project"
                try:
                    html = await _query_exam_project(page, base_url, settings.semester, project)
                    project_step = "parse_table"
                    parsed, recognized = parse_exam_html(
                        html,
                        settings.semester,
                        project.project_id,
                        project.name,
                    )
                    if not recognized:
                        raise ExamParseError("The exam result table was not recognized.")
                    project_step = "dedup_exams"
                    for exam in parsed:
                        key = exam.stable_key()
                        if key not in seen_keys:
                            seen_keys.add(key)
                            exams.append(exam)
                except ExamAuthenticationError:
                    raise
                except Exception as exc:
                    failed.append(project)
                    step_for_reason = getattr(exc, "_exam_step", None) or project_step
                    failure_reasons.append(_safe_failure_reason(exc, step=step_for_reason))

            exams.sort(key=lambda item: (item.start_time, item.course_name, item.location))
            return ExamFetchResult(
                tuple(exams), tuple(projects), tuple(failed), tuple(failure_reasons)
            )
        except ExamSourceError:
            raise
        except Exception as exc:
            raise ExamStageError(stage, "timeout" if type(exc).__name__ == "TimeoutError" else "browser") from exc
        finally:
            await browser.close()


async def _discover_exam_projects(page: Any, semester: str) -> list[ExamProject]:
    if await page.locator("#xnxqid").count() != 1:
        raise ExamAuthenticationError(
            "The NJFU exam query form is unavailable after login.",
            stage="exam_form",
            reason="form_unavailable",
        )
    selected = await page.select_option("#xnxqid", semester)
    if semester not in selected:
        raise ExamParseError("The requested semester is unavailable in the exam query form.")
    async with page.expect_response(
        lambda response: EXAM_PROJECT_PATH in response.url
    ) as response_info:
        await page.evaluate(
            """() => {
            const project = document.querySelector('#kw0401id');
            if (!project || typeof onckKsmc !== 'function') {
                throw new Error('exam project loader unavailable');
            }
            project.innerHTML = '<option value="">--请选择--</option>';
            onckKsmc();
        }"""
        )
    response = await response_info.value
    if not response.ok:
        raise ExamSourceError("The exam project request failed.")
    try:
        return parse_exam_projects_text(await response.text())
    except ExamParseError:
        # Some school pages decode the project response in their own loader.
        rendered = await page.wait_for_function(
            """semester => {
                if (document.querySelector('#xnxqid')?.value !== semester) return false;
                const items = Array.from(document.querySelectorAll('#kw0401id option'))
                    .filter(option => option.value.trim() && option.textContent.trim())
                    .map(option => ({kw0401id: option.value, ksmc: option.textContent}));
                return items.length ? items : false;
            }""", arg=semester, timeout=10000,
        )
        return parse_exam_projects(await rendered.json_value())


def parse_exam_projects_text(text: str) -> list[ExamProject]:
    text = text.lstrip("\ufeff")
    if _looks_like_login_page(text):
        raise ExamAuthenticationError(
            "The NJFU login session expired during project discovery.",
            stage="discover_projects",
            reason="session_expired",
        )
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ExamParseError("The exam project response is not valid JSON.") from exc
    return parse_exam_projects(data)


def _tag_project_step(exc: Exception, step: str) -> Exception:
    if getattr(exc, "_exam_step", None) is None:
        exc._exam_step = step if step in PROJECT_QUERY_STEPS else "unknown"  # type: ignore[attr-defined]
    return exc


def _is_evicted_body_error(exc: Exception) -> bool:
    message = str(exc)
    return any(
        marker in message
        for marker in (
            "No resource with given identifier found",
            "No data found for resource with given identifier",
            "Response body is unavailable for redirect responses",
        )
    )


def _is_transient_navigation_error(exc: Exception) -> bool:
    message = str(exc)
    return any(
        marker in message
        for marker in (
            "interrupted by another navigation",
            "Execution context was destroyed",
            "Cannot find context with specified id",
            "net::ERR_ABORTED",
        )
    )


async def _await_frame_domcontentloaded(frame: Any) -> None:
    wait_load = getattr(frame, "wait_for_load_state", None)
    if not callable(wait_load):
        return
    try:
        awaitable = wait_load("domcontentloaded", timeout=60000)
        if inspect.isawaitable(awaitable):
            await awaitable
    except Exception as exc:
        if not _is_transient_navigation_error(exc):
            raise


async def _classify_login_page_reason(page: Any) -> str | None:
    locator = getattr(page, "locator", None)
    if not callable(locator):
        return None
    try:
        inner_text_fn = getattr(locator("body"), "inner_text", None)
        if not callable(inner_text_fn):
            return None
        maybe_text = inner_text_fn()
        if not inspect.isawaitable(maybe_text):
            return None
        text = _normalize_text(await maybe_text)
    except Exception:
        return None
    if any(marker in text for marker in ("用户名或密码错误", "账号或密码错误", "密码错误")):
        return "credentials_rejected"
    if any(marker in text for marker in ("验证码", "滑块", "人机验证")):
        return "verification_required"
    if any(marker in text for marker in ("账号已锁定", "账户已锁定", "账号已停用")):
        return "account_locked"
    return None


async def _wait_for_login_completion(page: Any, *, max_polls: int = 80, poll_ms: int = 250) -> None:
    for attempt in range(max_polls):
        current_url = getattr(page, "url", "")
        if (
            isinstance(current_url, str)
            and current_url.startswith("https://")
            and not _is_login_url(current_url)
            and "ticket=" not in current_url.lower()
        ):
            await _await_frame_domcontentloaded(page)
            return
        if attempt >= 5 and isinstance(current_url, str) and _is_login_url(current_url):
            failure_reason = await _classify_login_page_reason(page)
            if failure_reason is not None:
                raise ExamAuthenticationError(
                    "Login did not complete; verify credentials or interactive verification requirements.",
                    stage="wait_login",
                    reason=failure_reason,
                )
        await page.wait_for_timeout(poll_ms)

    current_url = getattr(page, "url", "")
    if isinstance(current_url, str) and _is_login_url(current_url):
        failure_reason = await _classify_login_page_reason(page) or "still_on_login"
        raise ExamAuthenticationError(
            "Login did not complete; verify credentials or interactive verification requirements.",
            stage="wait_login",
            reason=failure_reason,
        )


async def _upgrade_insecure_njfu_form_targets(page: Any) -> None:
    evaluate = getattr(page, "evaluate", None)
    if not callable(evaluate):
        return
    awaitable = evaluate(
        """() => {
            const upgrade = raw => String(raw || '').replace(
                /^http:\\/\\/(jwxt|authserver|uia)\\.njfu\\.edu\\.cn(?::80)?(?=\\/|$)/i,
                'https://$1.njfu.edu.cn'
            );
            if (document.head && !document.querySelector('meta[data-njfu-upgrade]')) {
                const meta = document.createElement('meta');
                meta.httpEquiv = 'Content-Security-Policy';
                meta.content = 'upgrade-insecure-requests';
                meta.setAttribute('data-njfu-upgrade', '1');
                document.head.prepend(meta);
            }
            for (const base of document.querySelectorAll('base[href]')) {
                const current = base.getAttribute('href') || '';
                const next = upgrade(current);
                if (next !== current) base.setAttribute('href', next);
            }
            for (const form of document.querySelectorAll('form[action]')) {
                const current = form.getAttribute('action') || '';
                const next = upgrade(current);
                if (next !== current) form.setAttribute('action', next);
            }
            if (!window.__njfuSubmitUpgraded && typeof HTMLFormElement !== 'undefined') {
                const rawSubmit = HTMLFormElement.prototype.submit;
                HTMLFormElement.prototype.submit = function () {
                    const current = this.getAttribute('action') || '';
                    const next = upgrade(current);
                    if (next !== current) this.setAttribute('action', next);
                    return rawSubmit.apply(this, arguments);
                };
                window.__njfuSubmitUpgraded = true;
            }
        }"""
    )
    if inspect.isawaitable(awaitable):
        await awaitable


async def _ensure_project_selected_after_category(page: Any, project_id: str) -> None:
    evaluate = getattr(page, "evaluate", None)
    if not callable(evaluate):
        return
    maybe_current = evaluate("() => document.querySelector('#kw0401id')?.value ?? null")
    if not inspect.isawaitable(maybe_current):
        return
    current_value = await maybe_current
    if not isinstance(current_value, str) or current_value == project_id:
        return
    wait_fn = getattr(page, "wait_for_function", None)
    if callable(wait_fn):
        try:
            maybe_wait = wait_fn(
                """pid => Array.from(document.querySelectorAll('#kw0401id option'))
                    .some(opt => opt.value === pid)""",
                arg=project_id,
                timeout=3000,
            )
            if inspect.isawaitable(maybe_wait):
                await maybe_wait
        except Exception:
            await evaluate(
                """() => {
                    const cat = document.querySelector('#xqlb');
                    if (cat) cat.value = '';
                    if (typeof onckKsmc === 'function') onckKsmc();
                }"""
            )
            if callable(wait_fn):
                maybe_retry = wait_fn(
                    """pid => Array.from(document.querySelectorAll('#kw0401id option'))
                        .some(opt => opt.value === pid)""",
                    arg=project_id,
                    timeout=5000,
                )
                if inspect.isawaitable(maybe_retry):
                    await maybe_retry
    await page.select_option("#kw0401id", project_id)


async def _recover_cas_service_session(page: Any, redirect_url: str) -> bool:
    _require_njfu_url(redirect_url)
    context = getattr(page, "context", None)
    new_page_fn = getattr(context, "new_page", None)
    if not callable(new_page_fn):
        return False
    maybe_page = new_page_fn()
    if not inspect.isawaitable(maybe_page):
        return False
    temp_page = await maybe_page
    try:
        await temp_page.goto(redirect_url, wait_until="domcontentloaded", timeout=30000)
        for _ in range(24):
            temp_url = _upgrade_njfu_http_url(str(getattr(temp_page, "url", "") or ""))
            if (
                temp_url.startswith("https://")
                and not _is_login_url(temp_url)
                and "ticket=" not in temp_url.lower()
            ):
                await _await_frame_domcontentloaded(temp_page)
                break
            await temp_page.wait_for_timeout(250)
        final_url = _upgrade_njfu_http_url(str(getattr(temp_page, "url", "") or ""))
        if _is_login_url(final_url):
            raise ExamAuthenticationError(
                "The NJFU CAS session was rejected during the exam query.",
                stage="follow_redirect",
                reason="cas_session_rejected",
            )
        if final_url.startswith(("http://", "https://")):
            _require_njfu_url(final_url)
        return True
    finally:
        await temp_page.close()


async def _ensure_exam_query_form(page: Any, base_url: str, semester: str) -> None:
    current_url = str(getattr(page, "url", "") or "")
    if not getattr(page, "url", None) or not isinstance(getattr(page, "url", None), str):
        return
    if EXAM_QUERY_PATH in current_url:
        locator = getattr(page, "locator", None)
        if not callable(locator):
            return
        maybe_count = locator("#kw0401id").count()
        if not inspect.isawaitable(maybe_count) or await maybe_count == 1:
            return
    query_url = f"{base_url}{EXAM_QUERY_PATH}"
    await page.goto(query_url, wait_until="domcontentloaded", timeout=60000)
    _require_njfu_url(_upgrade_njfu_http_url(page.url))
    if _is_login_url(page.url):
        raise ExamAuthenticationError(
            "The NJFU login session expired before the exam query.",
            stage="open_exam",
            reason="session_expired",
        )
    await _upgrade_insecure_njfu_form_targets(page)
    await _discover_exam_projects(page, semester)


async def _query_exam_project(
    page: Any,
    base_url: str,
    semester: str,
    project: ExamProject,
    *,
    allow_cas_retry: bool = True,
) -> str:
    step = "select_project"
    try:
        await _ensure_exam_query_form(page, base_url, semester)
        query_category = _infer_query_category(project.name)
        selected_project = await page.select_option("#kw0401id", project.project_id)
        if project.project_id not in selected_project:
            raise ExamParseError("The exam project cannot be selected in the query form.")

        step = "select_category"
        selected_category = await page.select_option("#xqlb", query_category)
        if query_category not in selected_category:
            raise ExamParseError("The exam project cannot be selected in the query form.")
        await _ensure_project_selected_after_category(page, project.project_id)

        step = "submit_query"
        await _upgrade_insecure_njfu_form_targets(page)
        async with page.expect_response(lambda response: EXAM_LIST_PATH in response.url) as response_info:
            await page.click("#btn_query")
        response = await response_info.value
        response_url = str(getattr(response, "url", "") or "")
        if _is_login_url(response_url):
            raise ExamAuthenticationError(
                "The NJFU login session expired during the exam query.",
                stage="submit_query",
                reason="session_expired",
            )
        status = getattr(response, "status", 200 if response.ok else 500)
        http_redirect_target: str | None = None
        if 300 <= status < 400:
            headers = getattr(response, "headers", None)
            if isinstance(headers, dict):
                http_redirect_target = (
                    headers.get("location") or headers.get("Location") or ""
                ).strip() or None
            response_body = b""
        elif not response.ok:
            raise ExamSourceError(f"The exam query returned HTTP {status}.")
        else:
            step = "read_body"
            try:
                response_body = await response.body()
            except Exception as exc:
                if not _is_evicted_body_error(exc):
                    raise
                response_body = b""

        decoded_candidates: list[str] = []
        if response_body:
            step = "read_body"
            for encoding in ("utf-8", "gb18030"):
                try:
                    decoded = response_body.decode(encoding)
                except UnicodeDecodeError:
                    continue
                decoded_candidates.append(decoded)
                if (
                    any(marker in decoded for marker in ("课程名称", "考试科目", *EMPTY_EXAM_MARKERS))
                    and not _looks_like_login_page(decoded)
                ):
                    return decoded

        result_frame = response.frame
        redirect_target = http_redirect_target or next(
            (target for text in decoded_candidates if (target := _extract_redirect_target(text))),
            None,
        )
        if redirect_target:
            step = "follow_redirect"
            redirect_url = _upgrade_njfu_http_url(urljoin(response.url, redirect_target))
            if _is_login_url(redirect_url):
                if response_url.startswith("http://"):
                    raise ExamAuthenticationError(
                        "The NJFU exam form submitted over insecure HTTP and lost session state.",
                        stage="submit_query",
                        reason="http_downgrade",
                    )
                await page.wait_for_timeout(600)
                await _await_frame_domcontentloaded(result_frame)
                page_url = getattr(page, "url", "")
                frame_url = getattr(result_frame, "url", "")
                if isinstance(page_url, str) and _is_login_url(page_url):
                    raise ExamAuthenticationError(
                        "The NJFU login session expired during the exam query.",
                        stage="follow_redirect",
                        reason="top_login_redirect",
                    )
                if isinstance(frame_url, str) and _is_login_url(frame_url):
                    raise ExamAuthenticationError(
                        "The NJFU login session expired during the exam query.",
                        stage="follow_redirect",
                        reason="frame_login_redirect",
                    )
                if isinstance(frame_url, str) and frame_url.startswith("chrome-error://"):
                    if allow_cas_retry and await _recover_cas_service_session(page, redirect_url):
                        return await _query_exam_project(
                            page, base_url, semester, project, allow_cas_retry=False
                        )
                    raise ExamAuthenticationError(
                        "The NJFU login redirect was blocked inside the exam frame.",
                        stage="follow_redirect",
                        reason="iframe_login_blocked",
                    )
                if allow_cas_retry and await _recover_cas_service_session(page, redirect_url):
                    return await _query_exam_project(
                        page, base_url, semester, project, allow_cas_retry=False
                    )
                raise ExamAuthenticationError(
                    "The NJFU login session expired during the exam query.",
                    stage="follow_redirect",
                    reason="stub_login_redirect" if allow_cas_retry else "cas_loop_on_exam_list",
                )
            _require_njfu_url(redirect_url)
            if getattr(result_frame, "url", "") != redirect_url:
                try:
                    await result_frame.goto(redirect_url, wait_until="domcontentloaded", timeout=60000)
                except Exception as exc:
                    if not _is_transient_navigation_error(exc):
                        raise
                    await _await_frame_domcontentloaded(result_frame)
            else:
                await _await_frame_domcontentloaded(result_frame)
        elif not response_body:
            await _await_frame_domcontentloaded(result_frame)

        step = "read_frame"
        for _ in range(20):
            frame_url = getattr(result_frame, "url", "")
            if isinstance(frame_url, str) and frame_url.startswith(("http://", "https://")):
                upgraded_frame_url = _upgrade_njfu_http_url(frame_url)
                if _is_login_url(upgraded_frame_url):
                    raise ExamAuthenticationError(
                        "The NJFU login session expired during the exam query.",
                        stage="read_frame",
                        reason="session_expired",
                    )
                _require_njfu_url(upgraded_frame_url)
            try:
                rows = await result_frame.eval_on_selector_all(
                    "table tr",
                    """rows => rows.map(row =>
                        Array.from(row.querySelectorAll('th,td')).map(cell => cell.innerText.trim())
                    )""",
                )
            except Exception as exc:
                if not _is_transient_navigation_error(exc):
                    raise
                rows = []
            if rows:
                return _rows_to_html(rows)
            await page.wait_for_timeout(250)
        raise ExamParseError(f"The exam response shape is {_safe_response_shape(response_body)}.")
    except ExamAuthenticationError:
        raise
    except Exception as exc:
        raise _tag_project_step(exc, step) from exc


def _rows_to_html(rows: list[list[str]]) -> str:
    rendered_rows = []
    for row in rows:
        cells = "".join(f"<td>{escape(str(cell))}</td>" for cell in row)
        rendered_rows.append(f"<tr>{cells}</tr>")
    return f"<table>{''.join(rendered_rows)}</table>"


def _safe_response_shape(body: bytes) -> str:
    lowered = body.lower()
    if not body.strip():
        return "empty"
    if b"username" in lowered and b"password" in lowered:
        return "login"
    if b"window.location" in lowered or b"top.location" in lowered:
        return "redirect"
    if b"<table" in lowered:
        return "table"
    return "html" if b"<html" in lowered else "other"


_REDIRECT_PATTERN = re.compile(
    r"(?:window|top)\.location(?:\.href)?\s*=\s*['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)


def _extract_redirect_target(html: str) -> str | None:
    lowered = html.lower()
    if len(html) >= 2048 or "<table" in lowered or "<form" in lowered:
        return None
    if re.search(r"\bfunction\s+[a-zA-Z0-9_$]*\s*\(", html):
        return None
    match = _REDIRECT_PATTERN.search(html)
    return match.group(1).strip() if match else None


def _normalize_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _normalize_header(value: str) -> str:
    return re.sub(r"[\s:：()（）\[\]【】]", "", _normalize_text(value))


class _ExamTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.table_depth = 0
        self.in_row = False
        self.cell_tag = ""
        self.cell_text: list[str] = []
        self.current_row: list[str] = []
        self.rows: list[list[str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self.table_depth += 1
        elif self.table_depth and tag == "tr":
            self.in_row = True
            self.current_row = []
        elif self.in_row and tag in {"th", "td"}:
            self.cell_tag = tag
            self.cell_text = []
        elif self.cell_tag and tag == "br":
            self.cell_text.append(" ")

    def handle_data(self, data: str) -> None:
        if self.cell_tag:
            self.cell_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self.cell_tag and tag == self.cell_tag:
            self.current_row.append(_normalize_text("".join(self.cell_text)))
            self.cell_tag = ""
            self.cell_text = []
        elif self.in_row and tag == "tr":
            if self.current_row and any(self.current_row):
                self.rows.append(self.current_row)
            self.in_row = False
        elif tag == "table" and self.table_depth:
            self.table_depth -= 1


_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "campus": ("考试校区", "校区"),
    "course_code": ("课程编号", "课程代码"),
    "course_name": ("课程名称", "考试科目", "科目"),
    "exam_time": ("考试时间", "考试日期", "时间", "日期"),
    "location": ("考场", "考试地点", "地点", "教室"),
    "exam_type": ("考试类型", "考试方式"),
}


def _header_indexes(headers: list[str]) -> dict[str, int]:
    normalized = [_normalize_header(item) for item in headers]
    indexes: dict[str, int] = {}
    for field, aliases in _HEADER_ALIASES.items():
        for alias in aliases:
            target = _normalize_header(alias)
            if target in normalized:
                indexes[field] = normalized.index(target)
                break
    return indexes


def parse_exam_html(
    html: str,
    semester: str,
    project_id: str,
    project_name: str,
) -> tuple[list[Exam], bool]:
    if _looks_like_login_page(html):
        raise ExamAuthenticationError(
            "The NJFU login session expired during the exam query.",
            stage="parse_table",
            reason="session_expired",
        )

    parser = _ExamTableParser()
    parser.feed(html)
    rows = parser.rows
    for header_index, row in enumerate(rows):
        indexes = _header_indexes(row)
        if "course_name" not in indexes or "exam_time" not in indexes:
            continue
        exams = _parse_exam_rows(rows[header_index + 1 :], indexes, semester, project_id, project_name)
        return exams, True
    if any(marker in html for marker in EMPTY_EXAM_MARKERS):
        return [], True
    return [], False


def _looks_like_login_page(html: str) -> bool:
    lower = html.lower()
    return (
        (re.search(r"(?:name|id)\s*=\s*['\"]?username\b", lower) is not None)
        and (re.search(r"(?:name|id)\s*=\s*['\"]?password\b", lower) is not None)
    ) or (
        ("统一身份认证" in html or "unified identity authentication" in lower)
        and "login" in lower
    )


def _parse_exam_rows(
    rows: list[list[str]],
    indexes: dict[str, int],
    semester: str,
    project_id: str,
    project_name: str,
) -> list[Exam]:
    def value(row: list[str], field: str) -> str:
        index = indexes.get(field, -1)
        return row[index] if 0 <= index < len(row) else ""

    exams: list[Exam] = []
    for row in rows:
        course_name = value(row, "course_name")
        if not course_name or any(marker in course_name for marker in EMPTY_EXAM_MARKERS):
            continue
        start_time, end_time = _parse_datetime_range(value(row, "exam_time"), semester)
        if start_time is None or end_time is None:
            raise ExamParseError("An exam row has no parseable date and time.")
        exams.append(
            Exam(
                semester=semester,
                exam_project_id=project_id,
                exam_project_name=project_name,
                exam_type=value(row, "exam_type") or _infer_exam_type(project_name),
                campus=value(row, "campus") or _infer_campus(project_name),
                course_code=value(row, "course_code"),
                course_name=course_name,
                start_time=start_time,
                end_time=end_time,
                location=value(row, "location"),
            )
        )
    return exams


_DATE_PATTERNS = (
    re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})"),
    re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?"),
)
_MONTH_DAY_PATTERN = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日?")
_TIME_RANGE_PATTERN = re.compile(
    r"(\d{1,2}:\d{2})\s*(?:-|~|－|—|至|到)\s*(\d{1,2}:\d{2})"
)
_SINGLE_TIME_PATTERN = re.compile(r"\b(\d{1,2}:\d{2})\b")
_SEMESTER_PATTERN = re.compile(r"(\d{4})-(\d{4})-([12])")


def _infer_year_from_semester(semester: str, month: int) -> int:
    match = _SEMESTER_PATTERN.fullmatch(semester)
    if not match:
        return date.today().year
    start_year, end_year, term = match.groups()
    if term == "1":
        return int(start_year if month >= 8 else end_year)
    return int(end_year)


def _parse_date(text: str, semester: str) -> date | None:
    for pattern in _DATE_PATTERNS:
        match = pattern.search(text)
        if match:
            try:
                return date(*(int(part) for part in match.groups()))
            except ValueError:
                return None
    match = _MONTH_DAY_PATTERN.search(text)
    if not match:
        return None
    month, day = (int(part) for part in match.groups())
    try:
        return date(_infer_year_from_semester(semester, month), month, day)
    except ValueError:
        return None


def _parse_clock(value: str) -> time | None:
    try:
        return datetime.strptime(value, "%H:%M").time()
    except ValueError:
        return None


def _parse_datetime_range(text: str, semester: str = "") -> tuple[datetime | None, datetime | None]:
    normalized = _normalize_text(text)
    exam_date = _parse_date(normalized, semester)
    if exam_date is None:
        return None, None
    range_match = _TIME_RANGE_PATTERN.search(normalized)
    if range_match:
        start_clock = _parse_clock(range_match.group(1))
        end_clock = _parse_clock(range_match.group(2))
    else:
        single = _SINGLE_TIME_PATTERN.search(normalized)
        start_clock = _parse_clock(single.group(1)) if single else None
        end_clock = start_clock
    if start_clock is None or end_clock is None:
        return None, None
    return datetime.combine(exam_date, start_clock), datetime.combine(exam_date, end_clock)


def _infer_exam_type(project_name: str) -> str:
    if "机考" in project_name or "上机" in project_name:
        return "机考"
    if "补考" in project_name or "重修" in project_name:
        return "补考"
    if "期中" in project_name:
        return "期中考试"
    if "期末" in project_name:
        return "期末考试"
    return ""


def _infer_query_category(project_name: str) -> str:
    """Map the visible NJFU project name to the xsksap_list category field."""
    if "补考" in project_name or "期初" in project_name:
        return "1"
    if "期中" in project_name:
        return "2"
    return "3"


def _infer_campus(project_name: str) -> str:
    match = re.search(r"[（(]([^）)]*校区)[）)]", project_name)
    return match.group(1) if match else ""


def _base_failure_reason(exc: Exception) -> str:
    if isinstance(exc, ExamParseError):
        match = re.search(r"response shape is (empty|login|redirect|table|html|other)", str(exc))
        if match:
            return f"response_{match.group(1)}"
        return "parse"
    if isinstance(exc, ExamSourceError):
        return "source"
    name = type(exc).__name__
    if name in {"TimeoutError", "TypeError", "ValueError"}:
        return name
    message = str(exc)
    if name == "TargetClosedError" or "Target page, context or browser has been closed" in message:
        return "target_closed"
    if "Element is not a <select> element" in message:
        return "not_select"
    if _is_evicted_body_error(exc):
        return "body_evicted"
    if _is_transient_navigation_error(exc) or "Frame was detached" in message:
        return "navigation"
    return "browser"


def _safe_failure_reason(exc: Exception, *, step: str | None = None) -> str:
    base = _base_failure_reason(exc)
    effective_step = step if step is not None else getattr(exc, "_exam_step", None)
    if effective_step is None:
        return base
    safe_step = effective_step if effective_step in PROJECT_QUERY_STEPS else "unknown"
    return f"{safe_step}:{base}"


def suggested_monitor_until(exams: tuple[Exam, ...] | list[Exam]) -> date | None:
    if not exams:
        return None
    return max(exam.end_time.date() for exam in exams) + timedelta(days=30)


def describe_result(result: ExamFetchResult) -> dict[str, Any]:
    latest = max((exam.end_time.date() for exam in result.exams), default=None)
    suggested = suggested_monitor_until(result.exams)
    reason_counts = {
        reason: result.failure_reasons.count(reason)
        for reason in sorted(set(result.failure_reasons))
    }
    if not result.complete:
        status = "incomplete"
    elif not result.projects:
        status = "not_published"
    elif not result.exams:
        status = "empty"
    else:
        status = "ready"
    return {
        "status": status,
        "exam_count": len(result.exams),
        "project_count": len(result.projects),
        "latest_exam_date": latest.isoformat() if latest else None,
        "suggested_monitor_until": suggested.isoformat() if suggested else None,
        "complete": result.complete,
        "failed_project_count": len(result.failed_projects),
        "failure_reasons": reason_counts,
    }


async def suggestion_for_setup(settings: ExamSettings) -> dict[str, Any]:
    try:
        result = await fetch_exams(settings)
    except ExamAuthenticationError:
        return {
            "status": "authentication_required",
            "semester": getattr(settings, "semester", ""),
            "exam_count": 0,
            "project_count": 0,
            "latest_exam_date": None,
            "suggested_monitor_until": None,
            "complete": False,
            "failed_project_count": 0,
            "error": "教务登录已失效，请先重新验证账号。",
        }
    except ExamSourceError:
        return {
            "status": "unavailable",
            "semester": getattr(settings, "semester", ""),
            "exam_count": 0,
            "project_count": 0,
            "latest_exam_date": None,
            "suggested_monitor_until": None,
            "complete": False,
            "failed_project_count": 0,
            "error": "无法读取考试安排，请检查教务登录状态后重试。",
        }
    payload = describe_result(result)
    payload["semester"] = getattr(settings, "semester", "")
    if not result.complete:
        payload["error"] = "部分考试项目查询失败，不能自动采用建议日期。"
    elif not result.projects:
        payload["error"] = "该学期未返回考试项目，可能尚未发布；请稍后再查或手动填写停止日期，不能据此判断没有考试。"
    elif not result.exams:
        payload["error"] = "考试项目已发布，但当前账号没有可用的考试日期；请核对学期或手动填写停止日期。"
    return payload


def _exam_to_json(exam: Exam) -> dict[str, str]:
    return {
        "semester": exam.semester,
        "project_id": exam.exam_project_id,
        "project_name": exam.exam_project_name,
        "exam_type": exam.exam_type,
        "campus": exam.campus,
        "course_code": exam.course_code,
        "course_name": exam.course_name,
        "start_time": exam.start_time.isoformat(),
        "end_time": exam.end_time.isoformat(),
        "location": exam.location,
    }


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Query NJFU exam arrangements.")
    parser.add_argument("--semester", default=os.environ.get("JW_SEMESTER") or infer_semester(beijing_today()))
    parser.add_argument("--base-url", default=os.environ.get("JW_BASE_URL") or DEFAULT_BASE_URL)
    parser.add_argument(
        "--format",
        choices=("json", "summary", "latest", "suggested"),
        default="summary",
        help="Output full JSON, a private-safe summary, the latest exam date, or latest + 30 days.",
    )
    return parser


def _run_cli(argv: list[str] | None = None) -> int:
    args = _build_cli_parser().parse_args(argv)
    settings = SimpleNamespace(
        base_url=args.base_url,
        username=os.environ.get("JW_USERNAME", ""),
        password=os.environ.get("JW_PASSWORD", ""),
        cookie=os.environ.get("JW_COOKIE", ""),
        semester=args.semester,
    )
    if not settings.cookie and (not settings.username or not settings.password):
        print("error: set JW_USERNAME and JW_PASSWORD, or provide JW_COOKIE", file=sys.stderr)
        return 3
    try:
        result = asyncio.run(fetch_exams(settings))
    except ExamAuthenticationError as exc:
        print(
            f"error: NJFU authentication failed (stage={exc.stage}, reason={exc.reason})",
            file=sys.stderr,
        )
        return 3
    except ExamParseError as exc:
        print(f"error: NJFU exam response could not be parsed: {exc}", file=sys.stderr)
        return 4
    except ExamStageError as exc:
        print(f"error: NJFU exam query failed (stage={exc.stage}, reason={exc.reason})", file=sys.stderr)
        return 5
    except ExamSourceError:
        print("error: NJFU exam query failed", file=sys.stderr)
        return 5

    summary = describe_result(result)
    if args.format == "json":
        print(json.dumps({
            **summary,
            "projects": [asdict(project) for project in result.projects],
            "exams": [_exam_to_json(item) for item in result.exams],
        }, ensure_ascii=False, indent=2))
    elif args.format == "latest":
        print(summary["latest_exam_date"] or "")
    elif args.format == "suggested":
        print(summary["suggested_monitor_until"] or "")
    else:
        print(json.dumps(summary, ensure_ascii=False))
    return 0 if result.complete else 2


if __name__ == "__main__":
    raise SystemExit(_run_cli())

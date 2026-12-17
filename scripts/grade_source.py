from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

from config import Settings
from models import Grade


class GradeSourceError(RuntimeError):
    pass


class GradeAuthenticationError(GradeSourceError):
    pass


class VerificationRequired(GradeAuthenticationError):
    pass


def _requires_verification(text: str) -> bool:
    return (
        ("二次认证" in text and ("短信验证码" in text or "双因子" in text))
        or ("检测到新的登录设备" in text and "设为可信任设备" in text)
    )


class GradeParseError(GradeSourceError):
    pass


ALLOWED_NJFU_HOSTS = {
    "jwxt.njfu.edu.cn",
    "authserver.njfu.edu.cn",
    "uia.njfu.edu.cn",
}


def _is_njfu_url(url: str) -> bool:
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and hostname in ALLOWED_NJFU_HOSTS


def _require_njfu_url(url: str) -> None:
    if not _is_njfu_url(url):
        raise GradeSourceError("Refusing to send credentials outside approved NJFU HTTPS hosts.")


def _is_login_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return host in {"authserver.njfu.edu.cn", "uia.njfu.edu.cn"} and "login" in parsed.path.lower()


def _looks_like_login_page(html: str) -> bool:
    lowered = html.lower()
    has_credentials = (
        re.search(r"(?:name|id)\s*=\s*['\"]?username\b", lowered) is not None
        and re.search(r"(?:name|id)\s*=\s*['\"]?password\b", lowered) is not None
    )
    unified_login = (
        "统一身份认证" in html or "unified identity authentication" in lowered
    ) and "login" in lowered
    return has_credentials or unified_login


def _cookie_entries(cookie_header: str, base_url: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for item in cookie_header.split(";"):
        if "=" not in item:
            continue
        name, value = item.strip().split("=", 1)
        if name:
            entries.append({"name": name, "value": value, "url": base_url})
    return entries


async def fetch_grades(settings: Settings) -> list[Grade]:
    try:
        return await _fetch_grades(settings)
    except GradeSourceError:
        raise
    except Exception as exc:
        raise GradeSourceError(f"JWXT browser step failed: {type(exc).__name__}") from exc


async def _fetch_grades(settings: Settings) -> list[Grade]:
    try:
        from playwright.async_api import TimeoutError as BrowserTimeout, async_playwright
    except ImportError as exc:
        raise GradeSourceError("Playwright is not installed; run pip install -r requirements.txt.") from exc

    _require_njfu_url(settings.base_url)
    login_url = f"{settings.base_url}/jsxsd/framework/xsMainV.jsp"
    grade_url = f"{settings.base_url}/jsxsd/kscj/cjcx_list"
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
            cookies = _cookie_entries(settings.cookie, settings.base_url)
            if cookies:
                await context.add_cookies(cookies)
        page = await context.new_page()
        try:
            await page.goto(login_url, wait_until="domcontentloaded", timeout=60000)
            if _is_login_url(page.url):
                if not settings.username or not settings.password:
                    raise GradeAuthenticationError("Cookie 已失效，请填写学号和密码后重新验证。")
                _require_njfu_url(page.url)
                await page.fill("#username", settings.username)
                await page.fill('#passwordShow:visible, #password:visible', settings.password)
                await page.click('#fm1 #passbutton:visible, button[type="submit"]:visible')
                try:
                    await page.wait_for_url(
                        lambda url: urlparse(url).hostname == "jwxt.njfu.edu.cn",
                        wait_until="domcontentloaded", timeout=10000,
                    )
                except BrowserTimeout:
                    if urlparse(page.url).hostname == "jwxt.njfu.edu.cn":
                        raise
            _require_njfu_url(page.url)
            if urlparse(page.url).hostname in {"uia.njfu.edu.cn", "authserver.njfu.edu.cn"}:
                if _requires_verification(await page.locator("body").inner_text()):
                    raise VerificationRequired("学校要求二次认证，本轮已停止重试。请在学校官方页面完成验证。")
            if _is_login_url(page.url):
                raise GradeAuthenticationError("登录未完成，请检查账号密码；若学校要求验证码，请稍后重试。")

            await page.goto(grade_url, wait_until="domcontentloaded", timeout=60000)
            _require_njfu_url(page.url)
            if _is_login_url(page.url):
                raise GradeAuthenticationError("登录会话在读取成绩前已失效，请重新验证。")
            html = await post_grade_query(page, grade_url, settings.semester)
            if _looks_like_login_page(html):
                raise GradeAuthenticationError("登录会话在查询成绩时已失效，请重新验证。")
            grades = parse_grade_response(html)
            semester_rows = [grade for grade in grades if grade.semester == settings.semester]
            return semester_rows if any(grade.semester for grade in grades) else grades
        finally:
            await browser.close()


async def post_grade_query(page: Any, grade_url: str, semester: str) -> str:
    return await page.evaluate(
        """async ({url, semester}) => {
            const form = new URLSearchParams({kksj: semester, kcxz: '', kcsx: '', kcmc: '', xsfs: 'all'});
            const response = await fetch(url, {
                method: 'POST',
                headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                body: form.toString(),
                credentials: 'include'
            });
            if (!response.ok) throw new Error(`grade query failed: ${response.status}`);
            return await response.text();
        }""",
        {"url": grade_url, "semester": semester},
    )


def normalize_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


HEADER_ALIASES = {
    "semester": {"学年学期", "开课学期", "学期"},
    "course_code": {"课程代码", "课程编号"},
    "course_name": {"课程名称", "课程"},
    "score": {"成绩", "总评成绩"},
    "credit": {"学分"},
    "gpa": {"绩点"},
    "course_type": {"课程属性", "课程性质", "课程类别"},
}


def _header_indexes(labels: list[str]) -> dict[str, int]:
    indexes: dict[str, int] = {}
    for field, aliases in HEADER_ALIASES.items():
        for index, label in enumerate(labels):
            if label in aliases:
                indexes[field] = index
                break
    return indexes


class GradeTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_table = False
        self.found_table = False
        self.in_row = False
        self.cell_tag = ""
        self.cell_text: list[str] = []
        self.current_row: list[str] = []
        self.rows: list[list[str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "table" and attributes.get("id") == "dataList":
            self.in_table = True
            self.found_table = True
        elif self.in_table and tag == "tr":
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
            self.current_row.append(normalize_text("".join(self.cell_text)))
            self.cell_tag = ""
            self.cell_text = []
        elif self.in_row and tag == "tr":
            if self.current_row:
                self.rows.append(self.current_row)
            self.in_row = False
        elif self.in_table and tag == "table":
            self.in_table = False


def parse_grades_html(html: str) -> list[Grade]:
    parser = GradeTableParser()
    parser.feed(html)
    if not parser.rows:
        return []
    indexes = _header_indexes(parser.rows[0])
    fallback = {
        "semester": 1,
        "course_code": 2,
        "course_name": 3,
        "score": 4,
        "credit": 6,
        "gpa": 8,
        "course_type": 13,
    }

    def value(columns: list[str], field: str) -> str:
        index = indexes.get(field, fallback[field])
        return columns[index] if index < len(columns) else ""

    grades: list[Grade] = []
    for columns in parser.rows[1:]:
        if not columns:
            continue
        grade = Grade(
            semester=value(columns, "semester"),
            course_code=value(columns, "course_code"),
            course_name=value(columns, "course_name"),
            score=value(columns, "score"),
            credit=value(columns, "credit"),
            gpa=value(columns, "gpa"),
            course_type=value(columns, "course_type"),
        )
        if grade.course_name and grade.score:
            grades.append(grade)
    return grades


def parse_grade_response(html: str) -> list[Grade]:
    if _looks_like_login_page(html):
        raise GradeAuthenticationError("登录会话已失效，请重新验证。")
    if not has_grade_table(html):
        raise GradeParseError("教务系统已响应，但成绩表结构无法识别；请稍后重试或报告兼容性问题。")
    parser = GradeTableParser()
    parser.feed(html)
    indexes = _header_indexes(parser.rows[0] if parser.rows else [])
    if not {"course_name", "score"}.issubset(indexes):
        raise GradeParseError("教务系统成绩表缺少必要列；请稍后重试或报告兼容性问题。")
    return parse_grades_html(html)


def has_grade_table(html: str) -> bool:
    parser = GradeTableParser()
    parser.feed(html)
    return parser.found_table

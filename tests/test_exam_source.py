from __future__ import annotations

import io
import json
import asyncio
import unittest
from contextlib import redirect_stdout
from contextlib import redirect_stderr
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from exam_source import (
    ExamAuthenticationError,
    ExamFetchResult,
    ExamParseError,
    ExamProject,
    ExamSourceError,
    _infer_campus,
    _infer_exam_type,
    _infer_query_category,
    _discover_exam_projects,
    _extract_redirect_target,
    _is_login_url,
    _parse_datetime_range,
    _query_exam_project,
    _run_cli,
    _rows_to_html,
    _safe_failure_reason,
    _safe_response_shape,
    _upgrade_njfu_http_url,
    _wait_for_login_completion,
    describe_result,
    parse_exam_html,
    parse_exam_projects,
    parse_exam_projects_text,
    suggested_monitor_until,
    suggestion_for_setup,
)
from models import Exam


def make_exam(
    course_name: str = "测试课程",
    start: str = "2026-07-10T10:15:00",
    end: str = "2026-07-10T12:15:00",
    project_id: str = "project-1",
) -> Exam:
    return Exam(
        semester="2025-2026-2",
        exam_project_id=project_id,
        exam_project_name="期末考试（淮安校区）",
        exam_type="期末考试",
        campus="淮安校区",
        course_code="TEST001",
        course_name=course_name,
        start_time=datetime.fromisoformat(start),
        end_time=datetime.fromisoformat(end),
        location="测试教室",
    )


class ExamProjectTests(unittest.TestCase):
    def test_parses_njfu_project_response(self) -> None:
        projects = parse_exam_projects(
            [
                {"kw0401id": "a", "ksmc": "期末考试（新庄校区）"},
                {"kw0401id": "b", "ksmc": "期末考试机考（淮安校区）"},
            ]
        )
        self.assertEqual(projects, [
            ExamProject("a", "期末考试（新庄校区）"),
            ExamProject("b", "期末考试机考（淮安校区）"),
        ])

    def test_deduplicates_project_ids(self) -> None:
        projects = parse_exam_projects([
            {"kw0401id": "a", "ksmc": "期末考试"},
            {"kw0401id": "a", "ksmc": "期末考试"},
        ])
        self.assertEqual(len(projects), 1)

    def test_empty_project_list_is_valid(self) -> None:
        self.assertEqual(parse_exam_projects([]), [])

    def test_rejects_changed_project_schema(self) -> None:
        with self.assertRaises(ExamParseError):
            parse_exam_projects([{"id": "a", "name": "期末考试"}])

    def test_rejects_non_json_project_response(self) -> None:
        with self.assertRaises(ExamParseError):
            parse_exam_projects_text("<html>server error</html>")

    def test_accepts_utf8_bom_in_project_response(self) -> None:
        projects = parse_exam_projects_text('\ufeff[{"kw0401id":"a","ksmc":"期末考试"}]')
        self.assertEqual(projects, [ExamProject("a", "期末考试")])

    def test_recognizes_both_njfu_login_hosts(self) -> None:
        self.assertTrue(_is_login_url("https://authserver.njfu.edu.cn/authserver/login"))
        self.assertTrue(_is_login_url("https://uia.njfu.edu.cn/cas/login"))
        self.assertFalse(_is_login_url("https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_query"))

    def test_upgrades_njfu_http_urls_only(self) -> None:
        self.assertEqual(
            _upgrade_njfu_http_url("http://jwxt.njfu.edu.cn:80/jsxsd/xsks/xsksap_list"),
            "https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list",
        )
        self.assertEqual(
            _upgrade_njfu_http_url("http://evil.example/jsxsd/xsks/xsksap_list"),
            "http://evil.example/jsxsd/xsks/xsksap_list",
        )


class ExamRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_project_discovery_uses_school_page_loader(self) -> None:
        page = MagicMock()
        page.locator.return_value.count = AsyncMock(return_value=1)
        page.select_option = AsyncMock(return_value=["2025-2026-2"])
        page.evaluate = AsyncMock()
        response = MagicMock(ok=True)
        response.text = AsyncMock(return_value='[{"kw0401id":"p1","ksmc":"期末考试（新庄校区）"}]')
        response_value = asyncio.Future()
        response_value.set_result(response)
        response_info = SimpleNamespace(value=response_value)
        response_context = MagicMock()
        response_context.__aenter__ = AsyncMock(return_value=response_info)
        response_context.__aexit__ = AsyncMock(return_value=False)
        page.expect_response.return_value = response_context
        projects = await _discover_exam_projects(page, "2025-2026-2")
        self.assertEqual(projects, [ExamProject("p1", "期末考试（新庄校区）")])
        self.assertIn("onckKsmc", page.evaluate.await_args.args[0])

        response.text.return_value = "not JSON"
        rendered = MagicMock()
        rendered.json_value = AsyncMock(return_value=[{"kw0401id": "p2", "ksmc": "测试项目"}])
        page.wait_for_function = AsyncMock(return_value=rendered)
        self.assertEqual(await _discover_exam_projects(page, "2025-2026-2"),
                         [ExamProject("p2", "测试项目")])

    async def test_project_discovery_requires_exam_form(self) -> None:
        page = MagicMock()
        page.locator.return_value.count = AsyncMock(return_value=0)
        with self.assertRaises(ExamAuthenticationError):
            await _discover_exam_projects(page, "2025-2026-2")

    def _make_query_page(
        self,
        response: Any,
        *,
        selected_project: list[str] | None = None,
        selected_category: list[str] | None = None,
    ) -> MagicMock:
        page = MagicMock()
        page.select_option = AsyncMock(
            side_effect=[
                ["p1"] if selected_project is None else selected_project,
                ["3"] if selected_category is None else selected_category,
            ]
        )
        page.click = AsyncMock()
        page.wait_for_timeout = AsyncMock()
        response_future: asyncio.Future[Any] = asyncio.Future()
        response_future.set_result(response)
        response_context = MagicMock()
        response_context.__aenter__ = AsyncMock(return_value=SimpleNamespace(value=response_future))
        response_context.__aexit__ = AsyncMock(return_value=False)
        page.expect_response.return_value = response_context
        return page

    async def test_query_project_recovers_when_body_evicted_and_frame_navigating(self) -> None:
        frame = MagicMock(url="https://jwxt.njfu.edu.cn/jsxsd/xsks/redirected_result")
        frame.eval_on_selector_all = AsyncMock(
            side_effect=[
                RuntimeError("Frame.eval_on_selector_all: Execution context was destroyed, most likely because of a navigation"),
                [["课程名称", "考试时间"], ["高等数学", "2026-12-20 09:00~11:00"]],
            ]
        )
        response = MagicMock(
            ok=True,
            status=200,
            url="https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list",
            frame=frame,
        )
        response.body = AsyncMock(
            side_effect=RuntimeError(
                "Response.body: Protocol error (Network.getResponseBody): No resource with given identifier found"
            )
        )
        page = self._make_query_page(response)
        html = await _query_exam_project(
            page, "https://jwxt.njfu.edu.cn", "2026-2027-1", ExamProject("p1", "期末考试")
        )
        exams, recognized = parse_exam_html(html, "2026-2027-1", "p1", "期末考试")
        self.assertTrue(recognized)
        self.assertEqual(len(exams), 1)
        self.assertEqual(exams[0].course_name, "高等数学")

    async def test_query_project_tolerates_in_flight_browser_redirect(self) -> None:
        frame = MagicMock(url="https://jwxt.njfu.edu.cn/jsxsd/xsks/redirected_result")
        frame.goto = AsyncMock(
            side_effect=RuntimeError(
                'Frame.goto: Navigation to "https://jwxt.njfu.edu.cn/jsxsd/xsks/redirected_result" is interrupted by another navigation'
            )
        )
        frame.wait_for_load_state = AsyncMock()
        frame.eval_on_selector_all = AsyncMock(
            return_value=[["课程名称", "考试时间"], ["线性代数", "2026-12-22 14:00~16:00"]]
        )
        response = MagicMock(
            ok=True,
            status=200,
            url="https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list",
            frame=frame,
        )
        response.body = AsyncMock(
            return_value=b"<html><script>window.location.href='/jsxsd/xsks/redirected_result'</script></html>"
        )
        page = self._make_query_page(response)
        html = await _query_exam_project(
            page, "https://jwxt.njfu.edu.cn", "2026-2027-1", ExamProject("p1", "期末考试")
        )
        exams, recognized = parse_exam_html(html, "2026-2027-1", "p1", "期末考试")
        self.assertTrue(recognized)
        self.assertEqual(exams[0].course_name, "线性代数")

    async def test_query_project_blocks_redirect_outside_njfu_hosts(self) -> None:
        frame = MagicMock(url="https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list")
        frame.goto = AsyncMock()
        response = MagicMock(
            ok=True,
            status=200,
            url="https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list",
            frame=frame,
        )
        response.body = AsyncMock(
            return_value=b"<html><script>window.location.href='https://evil.example/phish'</script></html>"
        )
        page = self._make_query_page(response)
        with self.assertRaises(ExamSourceError) as ctx:
            await _query_exam_project(
                page, "https://jwxt.njfu.edu.cn", "2026-2027-1", ExamProject("p1", "期末考试")
            )
        frame.goto.assert_not_awaited()
        self.assertEqual(_safe_failure_reason(ctx.exception), "follow_redirect:source")

    async def test_query_project_tags_category_step_without_private_text(self) -> None:
        page = MagicMock()
        page.select_option = AsyncMock(
            side_effect=[
                ["p1"],
                RuntimeError("Page.select_option: Error: Element is not a <select> element: synthetic-secret"),
            ]
        )
        with self.assertRaises(Exception) as ctx:
            await _query_exam_project(
                page, "https://jwxt.njfu.edu.cn", "2026-2027-1", ExamProject("p1", "期末考试")
            )
        reason = _safe_failure_reason(ctx.exception)
        self.assertEqual(reason, "select_category:not_select")
        self.assertNotIn("synthetic-secret", reason)

    async def test_query_project_follows_http_302_redirect_within_njfu(self) -> None:
        frame = MagicMock(url="https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list")
        frame.goto = AsyncMock()
        frame.eval_on_selector_all = AsyncMock(
            return_value=[["课程名称", "考试时间"], ["大学物理", "2026-12-23 09:00~11:00"]]
        )
        response = MagicMock(
            ok=False,
            status=302,
            headers={"Location": "/jsxsd/xsks/redirected_result?p=1"},
            url="https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list",
            frame=frame,
        )
        page = self._make_query_page(response)
        html = await _query_exam_project(
            page, "https://jwxt.njfu.edu.cn", "2026-2027-1", ExamProject("p1", "期末考试")
        )
        frame.goto.assert_awaited_once_with(
            "https://jwxt.njfu.edu.cn/jsxsd/xsks/redirected_result?p=1",
            wait_until="domcontentloaded",
            timeout=60000,
        )
        exams, recognized = parse_exam_html(html, "2026-2027-1", "p1", "期末考试")
        self.assertTrue(recognized)
        self.assertEqual(exams[0].course_name, "大学物理")

    async def test_query_project_reports_auth_stage_when_redirected_to_login(self) -> None:
        frame = MagicMock(url="https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list")
        response = MagicMock(
            ok=True,
            status=200,
            url="https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list",
            frame=frame,
        )
        response.body = AsyncMock(
            return_value=b"<html><script>window.top.location.href='https://uia.njfu.edu.cn/authserver/login?service=x'</script></html>"
        )
        page = self._make_query_page(response)
        with self.assertRaises(ExamAuthenticationError) as ctx:
            await _query_exam_project(
                page, "https://jwxt.njfu.edu.cn", "2026-2027-1", ExamProject("p1", "期末考试")
            )
        self.assertEqual((ctx.exception.stage, ctx.exception.reason), ("follow_redirect", "stub_login_redirect"))

    async def test_query_project_ignores_uncalled_login_helper_inside_result_page(self) -> None:
        html_with_helper = (
            "<html><head><script>function onTimeout(){window.top.location.href="
            "'https://uia.njfu.edu.cn/authserver/login';}</script></head>"
            "<body><table><tr><th>考试科目</th><th>考试时间</th></tr>"
            "<tr><td>离散数学</td><td>2026-12-26 14:00~16:00</td></tr></table></body></html>"
        ).encode("utf-8")
        frame = MagicMock(url="https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list")
        response = MagicMock(
            ok=True,
            status=200,
            url="https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list",
            frame=frame,
        )
        response.body = AsyncMock(return_value=html_with_helper)
        page = self._make_query_page(response)
        html = await _query_exam_project(
            page, "https://jwxt.njfu.edu.cn", "2026-2027-1", ExamProject("p1", "期末考试")
        )
        exams, recognized = parse_exam_html(html, "2026-2027-1", "p1", "期末考试")
        self.assertTrue(recognized)
        self.assertEqual(exams[0].course_name, "离散数学")

    async def test_query_project_recovers_via_top_level_cas_handshake(self) -> None:
        frame = MagicMock(url="https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list")
        first_response = MagicMock(
            ok=True,
            status=200,
            url="https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list",
            frame=frame,
        )
        first_response.body = AsyncMock(
            return_value=b"<script>window.location.href='https://uia.njfu.edu.cn/authserver/login?service=x'</script>"
        )
        second_response = MagicMock(
            ok=True,
            status=200,
            url="https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list",
            frame=frame,
        )
        second_response.body = AsyncMock(
            return_value="<table><tr><th>课程名称</th><th>考试时间</th></tr><tr><td>概率论</td><td>2026-12-28 09:00~11:00</td></tr></table>".encode("utf-8")
        )
        page = MagicMock()
        page.select_option = AsyncMock(side_effect=[["p1"], ["3"], ["p1"], ["3"]])
        page.click = AsyncMock()
        page.wait_for_timeout = AsyncMock()
        fut1: asyncio.Future[Any] = asyncio.Future()
        fut1.set_result(first_response)
        fut2: asyncio.Future[Any] = asyncio.Future()
        fut2.set_result(second_response)
        ctx1, ctx2 = MagicMock(), MagicMock()
        ctx1.__aenter__ = AsyncMock(return_value=SimpleNamespace(value=fut1))
        ctx1.__aexit__ = AsyncMock(return_value=False)
        ctx2.__aenter__ = AsyncMock(return_value=SimpleNamespace(value=fut2))
        ctx2.__aexit__ = AsyncMock(return_value=False)
        page.expect_response.side_effect = [ctx1, ctx2]

        temp_page = MagicMock(url="https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list")
        temp_page.goto = AsyncMock()
        temp_page.wait_for_load_state = AsyncMock()
        temp_page.wait_for_timeout = AsyncMock()
        temp_page.close = AsyncMock()
        page.context.new_page = AsyncMock(return_value=temp_page)

        html = await _query_exam_project(
            page, "https://jwxt.njfu.edu.cn", "2026-2027-1", ExamProject("p1", "期末考试")
        )
        temp_page.goto.assert_awaited_once()
        temp_page.close.assert_awaited_once()
        exams, recognized = parse_exam_html(html, "2026-2027-1", "p1", "期末考试")
        self.assertTrue(recognized)
        self.assertEqual(exams[0].course_name, "概率论")

    async def test_wait_for_login_completion_waits_past_cas_ticket_redirect(self) -> None:
        urls = iter(
            [
                "https://uia.njfu.edu.cn/authserver/login",
                "https://uia.njfu.edu.cn/authserver/login",
                "https://jwxt.njfu.edu.cn/jsxsd/framework/xsMainV.jsp?ticket=ST-123",
                "https://jwxt.njfu.edu.cn/jsxsd/framework/xsMainV.jsp",
            ]
        )
        page = MagicMock()
        type(page).url = property(lambda _self: next(urls, "https://jwxt.njfu.edu.cn/jsxsd/framework/xsMainV.jsp"))
        page.wait_for_timeout = AsyncMock()
        page.wait_for_load_state = AsyncMock()
        await _wait_for_login_completion(page)
        self.assertEqual(page.wait_for_timeout.await_count, 3)
        page.wait_for_load_state.assert_awaited_once_with("domcontentloaded", timeout=60000)

    async def test_wait_for_login_completion_detects_verification_requirement(self) -> None:
        page = MagicMock(url="https://uia.njfu.edu.cn/authserver/login")
        page.wait_for_timeout = AsyncMock()
        page.locator.return_value.inner_text = AsyncMock(return_value="请输入验证码完成人机验证")
        with self.assertRaises(ExamAuthenticationError) as ctx:
            await _wait_for_login_completion(page)
        self.assertEqual((ctx.exception.stage, ctx.exception.reason), ("wait_login", "verification_required"))

class ExamHTMLTests(unittest.TestCase):
    def test_rendered_rows_round_trip_through_parser(self) -> None:
        html = _rows_to_html([
            ["课程编号", "课程名称", "考试时间", "考场"],
            ["T1", "测试<&课程", "2026-07-10 10:15~12:15", "B101"],
        ])
        exams, recognized = parse_exam_html(html, "2025-2026-2", "p", "期末考试")
        self.assertTrue(recognized)
        self.assertEqual(exams[0].course_name, "测试<&课程")

    def test_parses_verified_njfu_table_shape(self) -> None:
        html = """
        <table id="dataList">
          <tr><th>序号</th><th>校区</th><th>考试校区</th><th>考试场次</th>
          <th>课程编号</th><th>课程名称</th><th>授课教师</th><th>考试时间</th>
          <th>考场</th><th>座位号</th><th>准考证号</th><th>备注</th><th>操作</th></tr>
          <tr><td>1</td><td>淮安校区</td><td>淮安校区</td><td>001</td>
          <td>TEST001</td><td>测试课程</td><td>测试教师</td><td>2026-07-10 10:15~12:15</td>
          <td>测试教室</td><td>18</td><td></td><td></td><td></td></tr>
        </table>
        """
        exams, recognized = parse_exam_html(html, "2025-2026-2", "p1", "期末考试（淮安校区）")
        self.assertTrue(recognized)
        self.assertEqual(len(exams), 1)
        self.assertEqual(exams[0].course_code, "TEST001")
        self.assertEqual(exams[0].course_name, "测试课程")
        self.assertEqual(exams[0].campus, "淮安校区")
        self.assertEqual(exams[0].location, "测试教室")
        self.assertEqual(exams[0].start_time, datetime(2026, 7, 10, 10, 15))
        self.assertEqual(exams[0].end_time, datetime(2026, 7, 10, 12, 15))

    def test_course_name_does_not_match_course_code_header(self) -> None:
        html = """
        <table><tr><th>课程编号</th><th>课程名称</th><th>考试时间</th><th>考场</th></tr>
        <tr><td>CODE9</td><td>课程九</td><td>2026-06-01 08:00~10:00</td><td>A101</td></tr></table>
        """
        exams, _ = parse_exam_html(html, "2025-2026-2", "p", "期末考试")
        self.assertEqual(exams[0].course_code, "CODE9")
        self.assertEqual(exams[0].course_name, "课程九")

    def test_explicit_empty_table_is_recognized(self) -> None:
        html = "<table><tr><th>课程名称</th><th>考试时间</th></tr><tr><td colspan='2'>未查询到数据</td></tr></table>"
        exams, recognized = parse_exam_html(html, "2025-2026-2", "p", "期末考试")
        self.assertTrue(recognized)
        self.assertEqual(exams, [])

    def test_unrelated_html_is_incomplete(self) -> None:
        exams, recognized = parse_exam_html("<html><p>系统提示</p></html>", "2025-2026-2", "p", "期末考试")
        self.assertFalse(recognized)
        self.assertEqual(exams, [])

    def test_unparseable_exam_time_is_not_silently_ignored(self) -> None:
        html = """
        <table><tr><th>课程名称</th><th>考试时间</th></tr>
        <tr><td>测试课程</td><td>时间另行通知</td></tr></table>
        """
        with self.assertRaises(ExamParseError):
            parse_exam_html(html, "2025-2026-2", "p", "期末考试")

    def test_login_page_raises_authentication_error(self) -> None:
        html = '<form><input name="username"><input name="password"></form>'
        with self.assertRaises(ExamAuthenticationError):
            parse_exam_html(html, "2025-2026-2", "p", "期末考试")

    def test_single_quoted_login_page_raises_authentication_error(self) -> None:
        html = "<form><input name='username'><input id='password'></form>"
        with self.assertRaises(ExamAuthenticationError):
            parse_exam_html(html, "2025-2026-2", "p", "期末考试")


class DateParsingTests(unittest.TestCase):
    def test_parses_full_range(self) -> None:
        start, end = _parse_datetime_range("2026-07-10 10:15~12:15", "2025-2026-2")
        self.assertEqual(start, datetime(2026, 7, 10, 10, 15))
        self.assertEqual(end, datetime(2026, 7, 10, 12, 15))

    def test_infers_year_across_autumn_semester(self) -> None:
        december, _ = _parse_datetime_range("12月20日 09:00~11:00", "2026-2027-1")
        january, _ = _parse_datetime_range("1月5日 09:00~11:00", "2026-2027-1")
        self.assertEqual(december, datetime(2026, 12, 20, 9, 0))
        self.assertEqual(january, datetime(2027, 1, 5, 9, 0))

    def test_single_time_does_not_invent_duration(self) -> None:
        start, end = _parse_datetime_range("2026-07-10 10:15", "2025-2026-2")
        self.assertEqual(start, end)

    def test_invalid_date_is_rejected(self) -> None:
        self.assertEqual(_parse_datetime_range("2026-02-30 09:00~11:00"), (None, None))


class ClassificationTests(unittest.TestCase):
    def test_project_name_classification(self) -> None:
        self.assertEqual(_infer_exam_type("期末考试机考（淮安校区）"), "机考")
        self.assertEqual(_infer_exam_type("开学补考"), "补考")
        self.assertEqual(_infer_campus("期末考试（新庄校区）"), "新庄校区")

    def test_query_category_matches_njfu_form_values(self) -> None:
        self.assertEqual(_infer_query_category("开学补考"), "1")
        self.assertEqual(_infer_query_category("期中考试"), "2")
        self.assertEqual(_infer_query_category("期末考试机考（淮安校区）"), "3")


class SuggestionTests(unittest.TestCase):
    def test_adds_30_days_to_latest_exam(self) -> None:
        exams = [
            make_exam(end="2026-07-02T10:00:00"),
            make_exam(start="2026-07-10T10:15:00", end="2026-07-10T12:15:00"),
        ]
        self.assertEqual(suggested_monitor_until(exams), date(2026, 8, 9))

    def test_description_counts_projects_even_when_they_have_no_rows(self) -> None:
        projects = (ExamProject("p1", "期末考试"), ExamProject("p2", "期末机考"))
        payload = describe_result(ExamFetchResult((make_exam(),), projects))
        self.assertEqual(payload["exam_count"], 1)
        self.assertEqual(payload["project_count"], 2)
        self.assertEqual(payload["suggested_monitor_until"], "2026-08-09")
        self.assertTrue(payload["complete"])
        self.assertEqual(payload["status"], "ready")

    def test_no_projects_means_schedule_not_published(self) -> None:
        payload = describe_result(ExamFetchResult((), ()))
        self.assertEqual(payload["status"], "not_published")
        self.assertTrue(payload["complete"])

    def test_published_projects_without_rows_are_distinct(self) -> None:
        payload = describe_result(ExamFetchResult((), (ExamProject("p1", "期末考试"),)))
        self.assertEqual(payload["status"], "empty")
        self.assertTrue(payload["complete"])

    def test_failed_project_makes_result_incomplete(self) -> None:
        project = ExamProject("p1", "期末考试")
        payload = describe_result(ExamFetchResult((), (project,), (project,), ("parse",)))
        self.assertFalse(payload["complete"])
        self.assertEqual(payload["status"], "incomplete")
        self.assertEqual(payload["failed_project_count"], 1)
        self.assertEqual(payload["failure_reasons"], {"parse": 1})

    def test_failure_reason_never_includes_exception_message(self) -> None:
        reason = _safe_failure_reason(ExamParseError("private course response"))
        self.assertEqual(reason, "parse")
        stepped = _safe_failure_reason(ExamParseError("private course response"), step="parse_table")
        self.assertEqual(stepped, "parse_table:parse")
        untrusted = _safe_failure_reason(RuntimeError("private-value"), step="synthetic-secret")
        self.assertEqual(untrusted, "unknown:browser")
        self.assertNotIn("synthetic", untrusted)
        self.assertNotIn("private", untrusted)

    def test_response_shape_contains_no_body_content(self) -> None:
        body = b"<html><script>window.location='/private'</script></html>"
        self.assertEqual(_safe_response_shape(body), "redirect")
        reason = _safe_failure_reason(ExamParseError("The exam response shape is redirect."))
        self.assertEqual(reason, "response_redirect")

    def test_extracts_school_result_redirect_without_executing_script(self) -> None:
        html = "<script>window.location.href='/jsxsd/xsks/result?id=token'</script>"
        self.assertEqual(
            _extract_redirect_target(html), "/jsxsd/xsks/result?id=token"
        )

    def test_setup_failure_is_sanitized(self) -> None:
        with patch("exam_source.fetch_exams", new=AsyncMock(side_effect=ExamParseError("private response"))):
            result = __import__("asyncio").run(suggestion_for_setup(object()))
        self.assertFalse(result["complete"])
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("private response", result["error"])

    def test_setup_authentication_failure_has_actionable_status(self) -> None:
        settings = type("Settings", (), {"semester": "2025-2026-2"})()
        with patch(
            "exam_source.fetch_exams",
            new=AsyncMock(side_effect=ExamAuthenticationError("private login detail")),
        ):
            result = __import__("asyncio").run(suggestion_for_setup(settings))
        self.assertEqual(result["status"], "authentication_required")
        self.assertEqual(result["semester"], "2025-2026-2")
        self.assertNotIn("private login detail", result["error"])


class CLITests(unittest.TestCase):
    def test_diagnostic_reports_stage_without_private_exception_text(self) -> None:
        import exam_source
        output = io.StringIO()
        with patch.dict("os.environ", {"JW_COOKIE": "synthetic-cookie"}, clear=True), patch(
            "exam_source.fetch_exams", new=AsyncMock(side_effect=exam_source.ExamStageError("open_login", "timeout")),
        ), redirect_stderr(output):
            self.assertEqual(_run_cli([]), 5)
        self.assertIn("open_login", output.getvalue())
        self.assertIn("timeout", output.getvalue())
        self.assertNotIn("synthetic-cookie", output.getvalue())

    def test_diagnostic_rejects_untrusted_labels(self) -> None:
        from exam_source import ExamStageError
        error = ExamStageError("synthetic-secret", "synthetic-response")
        self.assertEqual((error.stage, error.reason), ("browser", "browser"))
        self.assertNotIn("synthetic", str(error))
        auth_error = ExamAuthenticationError(
            "synthetic-login-body", stage="synthetic-stage", reason="synthetic-reason"
        )
        self.assertEqual((auth_error.stage, auth_error.reason), ("unknown", "auth"))

    def test_auth_diagnostic_reports_stage_without_private_exception_text(self) -> None:
        output = io.StringIO()
        auth_exc = ExamAuthenticationError(
            "private-credential-detail", stage="follow_redirect", reason="session_expired"
        )
        with patch.dict("os.environ", {"JW_COOKIE": "synthetic-cookie"}, clear=True), patch(
            "exam_source.fetch_exams", new=AsyncMock(side_effect=auth_exc)
        ), redirect_stderr(output):
            self.assertEqual(_run_cli([]), 3)
        self.assertIn("stage=follow_redirect", output.getvalue())
        self.assertIn("reason=session_expired", output.getvalue())
        self.assertNotIn("private-credential-detail", output.getvalue())
        self.assertNotIn("synthetic-cookie", output.getvalue())

    def test_summary_is_private_safe(self) -> None:
        result = ExamFetchResult((make_exam(course_name="不应出现在摘要"),), (ExamProject("p", "期末考试"),))
        output = io.StringIO()
        environment = {"JW_USERNAME": "user", "JW_PASSWORD": "password"}
        with patch.dict("os.environ", environment, clear=True), patch(
            "exam_source.fetch_exams", new=AsyncMock(return_value=result)
        ), redirect_stdout(output):
            exit_code = _run_cli(["--semester", "2025-2026-2", "--format", "summary"])
        self.assertEqual(exit_code, 0)
        payload = json.loads(output.getvalue())
        self.assertNotIn("exams", payload)
        self.assertNotIn("不应出现在摘要", output.getvalue())

    def test_incomplete_query_has_distinct_exit_code(self) -> None:
        project = ExamProject("p", "期末考试")
        result = ExamFetchResult((), (project,), (project,))
        with patch.dict("os.environ", {"JW_COOKIE": "cookie"}, clear=True), patch(
            "exam_source.fetch_exams", new=AsyncMock(return_value=result)
        ), redirect_stdout(io.StringIO()):
            self.assertEqual(_run_cli(["--format", "latest"]), 2)

    def test_missing_credentials_has_auth_exit_code(self) -> None:
        with patch.dict("os.environ", {}, clear=True), redirect_stderr(io.StringIO()):
            self.assertEqual(_run_cli([]), 3)


if __name__ == "__main__":
    unittest.main()

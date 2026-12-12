import asyncio
import importlib.util
import io
import json
import logging
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient

import direct_read
import main
import quota


PIPELINE_WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "pipeline.yml"


class ReaderServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.url = "https://example.com/private?token=secret"
        self.client = AsyncMock()
        self.client.__aenter__.return_value = self.client
        self.client.__aexit__.return_value = None
        self.client_patch = patch("main.httpx.AsyncClient", return_value=self.client)
        self.client_patch.start()
        self.addCleanup(self.client_patch.stop)
        jina_pool_patch = patch("main._jina_pool", main.JinaKeyPool([]))
        jina_pool_patch.start()
        self.addCleanup(jina_pool_patch.stop)
        tavily_pool_patch = patch("main._tavily_pool", main.TavilyKeyPool([]))
        tavily_pool_patch.start()
        self.addCleanup(tavily_pool_patch.stop)
        firecrawl_pool_patch = patch("main._firecrawl_pool", main.FirecrawlKeyPool([]))
        firecrawl_pool_patch.start()
        self.addCleanup(firecrawl_pool_patch.stop)
        # 每个用例一份不限额、不落盘的计数；额度用例自己换
        self.quota = quota.DailyQuota({})
        quota_patch = patch("main._quota", self.quota)
        quota_patch.start()
        self.addCleanup(quota_patch.stop)
        # 这组用例覆盖 Tavily/Jina 链路；直接读取另见 DirectReadTests。
        direct_patch = patch("main.read_direct", new=AsyncMock(return_value=None))
        self.read_direct = direct_patch.start()
        self.addCleanup(direct_patch.stop)
        dns_patch = patch("url_safety.resolves_to_private", new=AsyncMock(return_value=False))
        dns_patch.start()
        self.addCleanup(dns_patch.stop)

    @staticmethod
    async def _hang(*_args, **_kwargs):
        await asyncio.Event().wait()

    @staticmethod
    def _status_error(status_code: int) -> httpx.HTTPStatusError:
        request = httpx.Request("GET", "https://r.jina.ai/https://example.com")
        response = httpx.Response(status_code, request=request)
        return httpx.HTTPStatusError(
            f"上游返回 {status_code}", request=request, response=response
        )

    async def test_timeout_retries_once_and_returns_structured_error(self):
        self.client.get.side_effect = [
            httpx.ReadTimeout("第一次超时"),
            httpx.ReadTimeout("第二次超时"),
        ]

        with patch("main.asyncio.sleep", new=AsyncMock()) as sleep:
            with self.assertRaises(HTTPException) as raised:
                await main.read_url(self.url)

        self.assertEqual(raised.exception.status_code, 504)
        self.assertEqual(
            raised.exception.detail,
            {
                "kind": "timeout",
                "message": "Jina Reader 请求超时",
                "retryable": True,
                "upstream_status": None,
                "attempts": 2,
                "duration_ms": unittest.mock.ANY,
            },
        )
        self.assertEqual(self.client.get.await_count, 2)
        sleep.assert_awaited_once()

    async def test_upstream_auth_does_not_retry(self):
        for status_code in (401, 402, 403):
            with self.subTest(status_code=status_code):
                self.client.get.reset_mock()
                self.client.get.side_effect = self._status_error(status_code)

                with self.assertRaises(HTTPException) as raised:
                    await main.read_url(self.url)

                self.assertEqual(raised.exception.status_code, 502)
                self.assertEqual(raised.exception.detail["kind"], "upstream_auth")
                self.assertFalse(raised.exception.detail["retryable"])
                self.assertEqual(
                    raised.exception.detail["upstream_status"], status_code
                )
                self.assertEqual(raised.exception.detail["attempts"], 1)
                self.assertEqual(self.client.get.await_count, 1)

    def _jina_keys_used(self) -> list[str | None]:
        return [
            call.kwargs["headers"].get("Authorization", "").removeprefix("Bearer ") or None
            for call in self.client.get.await_args_list
        ]

    async def test_without_jina_keys_requests_anonymously(self):
        self.client.get.return_value = self._jina_success()

        response = await main.read_url(self.url)

        self.assertEqual(response.provider, "jina")
        self.assertEqual(self._jina_keys_used(), [None])

    async def test_jina_pool_rotates_keys_across_requests(self):
        self.client.get.return_value = self._jina_success()
        with patch("main._jina_pool", main.JinaKeyPool(["j1", "j2", "j3"])):
            for _ in range(4):
                await main.read_url(self.url)

        self.assertEqual(self._jina_keys_used(), ["j1", "j2", "j3", "j1"])

    async def test_jina_account_failure_switches_key_without_backoff(self):
        for status_code in (401, 402, 403, 429):
            with self.subTest(status_code=status_code):
                self.client.get.reset_mock()
                self.client.get.side_effect = [
                    self._status_error(status_code),
                    self._jina_success(),
                ]
                pool = main.JinaKeyPool(["j1", "j2"])

                with (
                    patch("main._jina_pool", pool),
                    patch("main.asyncio.sleep", new=AsyncMock()) as sleep,
                ):
                    response = await main.read_url(self.url)

                self.assertEqual(response.provider, "jina")
                self.assertEqual(response.attempts, 2)
                self.assertEqual(self._jina_keys_used(), ["j1", "j2"])
                self.assertEqual(pool.available_count(), 1)
                sleep.assert_not_awaited()

    async def test_jina_page_failure_retries_without_burning_key(self):
        self.client.get.side_effect = [self._status_error(503), self._jina_success()]
        pool = main.JinaKeyPool(["j1", "j2"])

        with (
            patch("main._jina_pool", pool),
            patch("main.asyncio.sleep", new=AsyncMock()),
        ):
            response = await main.read_url(self.url)

        self.assertEqual(response.provider, "jina")
        self.assertEqual(self._jina_keys_used(), ["j1", "j1"])
        self.assertEqual(pool.available_count(), 2)

    async def test_all_jina_keys_unavailable_degrades_health_until_cooldown(self):
        self.assertEqual(await main.health(), {"status": "ok"})
        pool = main.JinaKeyPool(["j1", "j2"])
        self.client.get.side_effect = [self._status_error(402), self._status_error(402)]

        with (
            patch("main._jina_pool", pool),
            patch("main._wall_time", return_value=1000.0),
        ):
            with self.assertRaises(HTTPException) as raised:
                await main.read_url(self.url)
            self.assertEqual(raised.exception.detail["upstream_status"], 402)
            self.assertEqual(raised.exception.detail["message"], "Jina Reader 账户余额不足")

            degraded = await main.health()
            self.assertEqual(degraded.status_code, 503)
            body = json.loads(degraded.body)
            self.assertEqual(body["jina_account"]["key_statuses"], {"1": 402, "2": 402})
            self.assertIn("Jina", body["jina_account"]["message"])
            self.assertNotIn("j1", degraded.body.decode())

            self.client.get.reset_mock()
            with self.assertRaises(HTTPException) as raised:
                await main.read_url(self.url)
            self.assertEqual(raised.exception.detail["message"], "Jina 号池全部 key 不可用")
            self.client.get.assert_not_awaited()

        self.client.get.side_effect = None
        self.client.get.return_value = self._jina_success()
        with (
            patch("main._jina_pool", pool),
            patch("main._wall_time", return_value=1000.0 + 86401),
        ):
            self.assertEqual(await main.health(), {"status": "ok"})
            response = await main.read_url(self.url)
        self.assertEqual(response.provider, "jina")

    async def test_page_level_failures_do_not_degrade_health(self):
        for status_code in (400, 404, 429, 500):
            with self.subTest(status_code=status_code):
                self.client.get.side_effect = self._status_error(status_code)
                with (
                    patch("main.asyncio.sleep", new=AsyncMock()),
                    self.assertRaises(HTTPException),
                ):
                    await main.read_url(self.url)
                self.assertEqual(await main.health(), {"status": "ok"})

    async def test_rate_limit_retries_once(self):
        self.client.get.side_effect = [
            self._status_error(429),
            self._status_error(429),
        ]

        with patch("main.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(HTTPException) as raised:
                await main.read_url(self.url)

        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.detail["kind"], "rate_limited")
        self.assertTrue(raised.exception.detail["retryable"])
        self.assertEqual(raised.exception.detail["upstream_status"], 429)
        self.assertEqual(raised.exception.detail["attempts"], 2)
        self.assertEqual(self.client.get.await_count, 2)

    async def test_upstream_5xx_retries_once(self):
        self.client.get.side_effect = [
            self._status_error(503),
            self._status_error(503),
        ]

        with patch("main.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(HTTPException) as raised:
                await main.read_url(self.url)

        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(raised.exception.detail["kind"], "upstream_error")
        self.assertTrue(raised.exception.detail["retryable"])
        self.assertEqual(raised.exception.detail["upstream_status"], 503)
        self.assertEqual(raised.exception.detail["attempts"], 2)

    async def test_fast_request_error_retries_once(self):
        request = httpx.Request("GET", "https://r.jina.ai/https://example.com")
        self.client.get.side_effect = httpx.ConnectError(
            "连接失败 token=secret", request=request
        )

        with patch("main.asyncio.sleep", new=AsyncMock()) as sleep:
            with self.assertRaises(HTTPException) as raised:
                await main.read_url(self.url)

        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(raised.exception.detail["kind"], "request_error")
        self.assertTrue(raised.exception.detail["retryable"])
        self.assertIsNone(raised.exception.detail["upstream_status"])
        self.assertEqual(raised.exception.detail["attempts"], 2)
        self.assertEqual(raised.exception.detail["message"], "Jina Reader 请求失败")
        self.assertNotIn("secret", str(raised.exception.detail))
        self.assertEqual(self.client.get.await_count, 2)
        sleep.assert_awaited_once()

    async def test_unknown_error_is_structured_and_does_not_leak_message(self):
        self.client.get.side_effect = RuntimeError(
            "意外失败 https://example.com/private?token=secret"
        )

        with self.assertLogs("reader_service", level=logging.WARNING) as logs:
            with self.assertRaises(HTTPException) as raised:
                await main.read_url(self.url)

        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(raised.exception.detail["kind"], "request_error")
        self.assertEqual(raised.exception.detail["message"], "Jina Reader 请求失败")
        self.assertFalse(raised.exception.detail["retryable"])
        self.assertEqual(raised.exception.detail["attempts"], 1)
        self.assertNotIn("secret", str(raised.exception.detail))
        self.assertNotIn("secret", "\n".join(logs.output))
        self.assertEqual(self.client.get.await_count, 1)

    async def test_invalid_url_does_not_echo_input(self):
        invalid_url = "javascript:alert('secret')"

        with self.assertRaises(HTTPException) as raised:
            await main.read_url(invalid_url)

        self.assertEqual(raised.exception.status_code, 422)
        self.assertEqual(raised.exception.detail, "URL 格式无效")
        self.assertNotIn("secret", raised.exception.detail)
        self.client.get.assert_not_awaited()

    async def test_malformed_ipv6_returns_fixed_422_without_echo(self):
        invalid_url = "https://[::1/private?token=secret"

        with self.assertRaises(HTTPException) as raised:
            await main.read_url(invalid_url)

        self.assertEqual(raised.exception.status_code, 422)
        self.assertEqual(raised.exception.detail, "URL 格式无效")
        self.assertNotIn("secret", raised.exception.detail)
        self.client.get.assert_not_awaited()

    async def test_invalid_port_returns_fixed_422_without_upstream_request(self):
        invalid_url = "https://example.com:not-a-port/private?token=secret"

        with self.assertRaises(HTTPException) as raised:
            await main.read_url(invalid_url)

        self.assertEqual(raised.exception.status_code, 422)
        self.assertEqual(raised.exception.detail, "URL 格式无效")
        self.assertNotIn("secret", raised.exception.detail)
        self.client.get.assert_not_awaited()

    async def test_other_upstream_4xx_does_not_retry(self):
        self.client.get.side_effect = self._status_error(400)

        with self.assertRaises(HTTPException) as raised:
            await main.read_url(self.url)

        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(raised.exception.detail["kind"], "upstream_error")
        self.assertFalse(raised.exception.detail["retryable"])
        self.assertEqual(raised.exception.detail["upstream_status"], 400)
        self.assertEqual(raised.exception.detail["attempts"], 1)
        self.assertEqual(self.client.get.await_count, 1)

    async def test_retry_success_reports_attempts(self):
        request = httpx.Request("GET", "https://r.jina.ai/https://example.com")
        success = httpx.Response(
            200,
            text="# 示例标题\n正文",
            headers={"x-title": "Example Title"},
            request=request,
        )
        self.client.get.side_effect = [httpx.ReadTimeout("超时"), success]

        with patch("main.asyncio.sleep", new=AsyncMock()):
            response = await main.read_url(self.url)

        self.assertEqual(response.attempts, 2)
        self.assertEqual(response.title, "Example Title")
        self.assertEqual(response.content, "# 示例标题\n正文")

    async def test_failure_log_does_not_contain_full_url_or_query(self):
        self.client.get.side_effect = self._status_error(401)

        with self.assertLogs("reader_service", level=logging.WARNING) as logs:
            with self.assertRaises(HTTPException):
                await main.read_url(self.url)

        joined = "\n".join(logs.output)
        self.assertIn("domain=example.com", joined)
        self.assertIn("kind=upstream_auth", joined)
        self.assertNotIn("private", joined)
        self.assertNotIn("secret", joined)

    def test_container_disables_access_log_and_keeps_port_8091(self):
        dockerfile = Path(__file__).with_name("Dockerfile").read_text()

        self.assertIn("EXPOSE 8091", dockerfile)
        self.assertIn('"--port", "8091", "--no-access-log"', dockerfile)

    def test_workflow_runs_explicit_tests_before_deploy(self):
        workflow = PIPELINE_WORKFLOW.read_text()

        explicit_test_command = "python -m unittest -v test_main test_mcp"
        self.assertIn(explicit_test_command, workflow)
        self.assertNotIn("python -m unittest discover", workflow)
        self.assertLess(
            workflow.index(explicit_test_command),
            workflow.index('deploy-from-acr.sh" reader'),
        )

    def test_workflow_runs_real_read_smoke_after_liveness_check(self):
        workflow = PIPELINE_WORKFLOW.read_text()

        smoke_command = 'docker exec -i reader-service python - < "$DEPLOY_DIR/services/reader/scripts/smoke_read.py"'
        self.assertIn(smoke_command, workflow)
        self.assertLess(
            workflow.index("urlopen('http://localhost:8091/health'"),
            workflow.index(smoke_command),
        )

    def test_smoke_script_validates_content_and_attempts_without_leaking_target(self):
        script_path = Path(__file__).with_name("scripts") / "smoke_read.py"
        self.assertTrue(script_path.is_file())
        spec = importlib.util.spec_from_file_location("reader_smoke_read", script_path)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        smoke_read = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(smoke_read)

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self, _limit):
                return b'{"content":"ok","attempts":1}'

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(smoke_read.request, "urlopen", return_value=FakeResponse()),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            exit_code = smoke_read.main()

        self.assertEqual(exit_code, 0)
        self.assertIn("reader smoke passed", stdout.getvalue())
        self.assertNotIn(smoke_read.SMOKE_TARGET, stdout.getvalue())
        self.assertNotIn(smoke_read.SMOKE_TARGET, stderr.getvalue())

    def test_smoke_script_failure_only_outputs_safe_diagnostics(self):
        script_path = Path(__file__).with_name("scripts") / "smoke_read.py"
        self.assertTrue(script_path.is_file())
        spec = importlib.util.spec_from_file_location(
            "reader_smoke_read_failure", script_path
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        smoke_read = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(smoke_read)

        secret_target = "https://example.com/private?token=secret"
        upstream_error = smoke_read.error.HTTPError(
            secret_target,
            502,
            "JINA_API_KEY=secret",
            {},
            io.BytesIO(
                b'{"detail":{"kind":"upstream_auth","upstream_status":401,'
                b'"message":"JINA_API_KEY=secret"}}'
            ),
        )
        stderr = io.StringIO()
        with (
            patch.object(smoke_read, "SMOKE_TARGET", secret_target),
            patch.object(smoke_read.request, "urlopen", side_effect=upstream_error),
            redirect_stderr(stderr),
        ):
            exit_code = smoke_read.main()

        output = stderr.getvalue()
        self.assertEqual(exit_code, 1)
        self.assertIn("http_status=502", output)
        self.assertIn("kind=upstream_auth", output)
        self.assertIn("upstream_status=401", output)
        self.assertNotIn(secret_target, output)
        self.assertNotIn("secret", output)
        self.assertNotIn("JINA_API_KEY", output)

    def test_key_check_script_never_prints_keys(self):
        script_path = Path(__file__).with_name("scripts") / "check_tavily_keys.py"
        spec = importlib.util.spec_from_file_location("check_tavily_keys", script_path)
        check = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(check)
        request = httpx.Request("GET", check.TAVILY_USAGE_URL)
        responses = {
            "tvly-good": httpx.Response(
                200,
                json={"account": {"current_plan": "Researcher", "plan_usage": 6,
                                  "plan_limit": 1000}},
                request=request,
            ),
            "tvly-full": httpx.Response(
                200,
                json={"account": {"plan_usage": 1000, "plan_limit": 1000}},
                request=request,
            ),
            "tvly-bad": httpx.Response(401, request=request),
        }

        class FakeClient:
            def __init__(self, *_args, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def get(self, _url, headers):
                return responses[headers["Authorization"].removeprefix("Bearer ")]

        stdout = io.StringIO()
        with (
            patch.dict(
                "os.environ",
                {"TAVILY_API_KEYS": "tvly-good, tvly-full,tvly-bad,tvly-good"},
            ),
            patch.object(check.httpx, "Client", FakeClient),
            redirect_stdout(stdout),
        ):
            exit_code = check.main()

        output = stdout.getvalue()
        self.assertEqual(exit_code, 0)
        self.assertIn("key#1 ok plan=Researcher usage=6/1000", output)
        self.assertIn("key#2 exhausted", output)
        self.assertIn("key#3 http_status=401", output)
        self.assertIn("key#4 duplicate", output)
        self.assertIn("usable=1/4", output)
        self.assertNotIn("tvly-", output)

    def test_container_ships_scripts_and_loads_keys_from_untracked_env(self):
        dockerfile = Path(__file__).with_name("Dockerfile").read_text()
        compose = Path(__file__).with_name("docker-compose.yml").read_text()
        gitignore = Path(__file__).with_name(".gitignore").read_text().splitlines()

        self.assertIn("COPY scripts/ scripts/", dockerfile)
        self.assertIn("env_file: .env", compose)
        self.assertIn(".env", gitignore)

    def test_jina_key_check_script_never_prints_keys(self):
        script_path = Path(__file__).with_name("scripts") / "check_jina_keys.py"
        spec = importlib.util.spec_from_file_location("check_jina_keys", script_path)
        check = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(check)
        request = httpx.Request("GET", check.JINA_BALANCE_URL)
        responses = {
            "jina_good": httpx.Response(
                200,
                json={"user_id": "u1", "wallet": {"total_balance": 9999971}},
                request=request,
            ),
            "jina_empty": httpx.Response(
                200, json={"user_id": "u2", "wallet": {"total_balance": 0}}, request=request
            ),
            "jina_bad": httpx.Response(401, request=request),
        }

        class FakeClient:
            def __init__(self, *_args, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def get(self, _url, params):
                return responses[params["api_key"]]

        stdout = io.StringIO()
        with (
            patch.dict(
                "os.environ",
                {"JINA_API_KEYS": "jina_good, jina_empty,jina_bad,jina_good"},
            ),
            patch.object(check.httpx, "Client", FakeClient),
            redirect_stdout(stdout),
        ):
            exit_code = check.main()

        output = stdout.getvalue()
        self.assertEqual(exit_code, 0)
        self.assertIn("key#1 ok balance=9999971 account=", output)
        self.assertIn("key#2 exhausted", output)
        self.assertIn("key#3 http_status=401", output)
        self.assertIn("key#4 duplicate", output)
        self.assertIn("usable=1/4", output)
        self.assertNotIn("jina_", output)

    def test_firecrawl_key_check_script_never_prints_keys(self):
        script_path = Path(__file__).with_name("scripts") / "check_firecrawl_keys.py"
        spec = importlib.util.spec_from_file_location("check_firecrawl_keys", script_path)
        check = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(check)
        request = httpx.Request("GET", check.FIRECRAWL_CREDIT_URL)
        responses = {
            "fc-good": httpx.Response(
                200,
                json={"data": {"remainingCredits": 76000, "planCredits": 1000}},
                request=request,
            ),
            "fc-empty": httpx.Response(
                200, json={"data": {"remainingCredits": 0}}, request=request
            ),
            "fc-bad": httpx.Response(401, request=request),
        }

        class FakeClient:
            def __init__(self, *_args, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def get(self, _url, headers):
                return responses[headers["Authorization"].removeprefix("Bearer ")]

        stdout = io.StringIO()
        with (
            patch.dict(
                "os.environ",
                {"FIRECRAWL_API_KEYS": "fc-good, fc-empty,fc-bad,fc-good"},
            ),
            patch.object(check.httpx, "Client", FakeClient),
            redirect_stdout(stdout),
        ):
            exit_code = check.main()

        output = stdout.getvalue()
        self.assertEqual(exit_code, 0)
        self.assertIn("key#1 ok remaining=76000 plan=1000", output)
        self.assertIn("key#2 exhausted", output)
        self.assertIn("key#3 http_status=401", output)
        self.assertIn("key#4 duplicate", output)
        self.assertIn("usable=1/4", output)
        self.assertNotIn("fc-", output)

    async def test_failure_without_retry_window_does_not_retry(self):
        self.client.get.side_effect = httpx.ReadTimeout("超时")

        with (
            patch("main.READ_TOTAL_TIMEOUT", 0.5),
            patch("main.asyncio.sleep", new=AsyncMock()) as sleep,
        ):
            with self.assertRaises(HTTPException) as raised:
                await main.read_url(self.url)

        self.assertEqual(raised.exception.detail["kind"], "timeout")
        self.assertEqual(raised.exception.detail["attempts"], 1)
        self.assertEqual(self.client.get.await_count, 1)
        sleep.assert_not_awaited()

    async def test_total_deadline_expired_during_backoff_does_not_start_second_attempt(
        self,
    ):
        request = httpx.Request("GET", "https://r.jina.ai/https://example.com")
        success = httpx.Response(200, text="不应被读取", request=request)
        self.client.get.side_effect = [httpx.ReadTimeout("第一次超时"), success]

        with (
            patch("main.READ_TOTAL_TIMEOUT", 0.2),
            patch("main.JINA_MIN_RETRY_WINDOW", -1.0),
            patch("main.JINA_RETRY_BACKOFF", 0.5),
        ):
            with self.assertRaises(HTTPException) as raised:
                await main.read_url(self.url)

        self.assertEqual(raised.exception.status_code, 504)
        self.assertEqual(raised.exception.detail["kind"], "timeout")
        self.assertEqual(raised.exception.detail["attempts"], 1)
        self.assertEqual(self.client.get.await_count, 1)

    async def test_slow_jina_is_abandoned_at_total_deadline(self):
        self.client.get.side_effect = self._hang

        started = asyncio.get_running_loop().time()
        with patch("main.READ_TOTAL_TIMEOUT", 0.2):
            with self.assertRaises(HTTPException) as raised:
                await main.read_url(self.url)

        self.assertLess(asyncio.get_running_loop().time() - started, 1.0)
        self.assertEqual(raised.exception.status_code, 504)
        self.assertEqual(raised.exception.detail["kind"], "timeout")
        self.assertEqual(raised.exception.detail["attempts"], 1)

    @staticmethod
    def _tavily_response(results: list, status_code: int = 200) -> httpx.Response:
        request = httpx.Request("POST", main.TAVILY_EXTRACT_URL)
        return httpx.Response(
            status_code, json={"results": results, "failed_results": []}, request=request
        )

    @staticmethod
    def _jina_success(text: str = "# Jina 标题\n正文") -> httpx.Response:
        request = httpx.Request("GET", "https://r.jina.ai/https://example.com")
        return httpx.Response(200, text=text, request=request)

    async def test_tavily_success_wins_while_jina_still_reading(self):
        self.client.post.return_value = self._tavily_response(
            [{"url": self.url, "title": "Tavily 标题", "raw_content": "正文内容"}]
        )
        self.client.get.side_effect = self._hang

        with patch("main._tavily_pool", main.TavilyKeyPool(["tvly-test"])):
            response = await main.read_url(self.url)

        self.assertEqual(response.provider, "tavily")
        self.assertEqual(response.content, "正文内容")
        self.assertEqual(response.title, "Tavily 标题")
        self.assertEqual(response.attempts, 1)
        call = self.client.post.await_args
        self.assertEqual(call.args[0], main.TAVILY_EXTRACT_URL)
        self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer tvly-test")
        self.assertEqual(call.kwargs["json"]["urls"], [self.url])
        self.assertEqual(call.kwargs["json"]["extract_depth"], "basic")

    async def test_tavily_without_title_uses_first_heading(self):
        self.client.post.return_value = self._tavily_response(
            [{"url": self.url, "raw_content": "# 页面标题\n正文"}]
        )
        self.client.get.side_effect = self._hang

        with patch("main._tavily_pool", main.TavilyKeyPool(["tvly-test"])):
            response = await main.read_url(self.url)

        self.assertEqual(response.title, "页面标题")

    async def test_tavily_empty_content_falls_back_to_jina(self):
        for results in ([], [{"url": self.url, "raw_content": "  "}]):
            with self.subTest(results=results):
                self.client.post.reset_mock()
                self.client.get.reset_mock()
                self.client.post.return_value = self._tavily_response(results)
                self.client.get.return_value = self._jina_success()

                with (
                    patch("main._tavily_pool", main.TavilyKeyPool(["tvly-test"])),
                    self.assertLogs("reader_service", level=logging.WARNING) as logs,
                ):
                    response = await main.read_url(self.url)

                self.assertEqual(response.provider, "jina")
                self.assertEqual(response.title, "Jina 标题")
                self.assertEqual(response.attempts, 2)
                self.assertEqual(self.client.get.await_count, 1)
                joined = "\n".join(logs.output)
                self.assertIn("reader_tavily_fallback", joined)
                self.assertIn("kind=empty_content", joined)
                self.assertNotIn("secret", joined)

    async def test_tavily_errors_fall_back_to_jina(self):
        errors = {
            "timeout": httpx.ReadTimeout("超时"),
            "upstream_error": self._status_error(500),
            "request_error": httpx.ConnectError("连不上"),
        }
        for kind, exc in errors.items():
            with self.subTest(kind=kind):
                self.client.post.reset_mock()
                self.client.get.reset_mock()
                self.client.post.side_effect = exc
                self.client.get.return_value = self._jina_success()

                with (
                    patch("main._tavily_pool", main.TavilyKeyPool(["tvly-test"])),
                    self.assertLogs("reader_service", level=logging.WARNING) as logs,
                ):
                    response = await main.read_url(self.url)

                self.assertEqual(response.provider, "jina")
                self.assertIn(f"kind={kind}", "\n".join(logs.output))
                self.assertEqual(await main.health(), {"status": "ok"})

    async def test_slow_direct_read_hedges_to_providers(self):
        async def slow_direct(*_args):
            await asyncio.sleep(5)

        self.read_direct.side_effect = slow_direct
        self.client.get.return_value = self._jina_success()

        started = asyncio.get_running_loop().time()
        with patch("main.DIRECT_HEDGE_DELAY", 0.05):
            response = await main.read_url(self.url)

        self.assertLess(asyncio.get_running_loop().time() - started, 1.0)
        self.assertEqual(response.provider, "jina")

    async def test_failed_direct_read_starts_providers_without_waiting(self):
        self.client.get.return_value = self._jina_success()

        started = asyncio.get_running_loop().time()
        with patch("main.DIRECT_HEDGE_DELAY", 5.0):
            response = await main.read_url(self.url)

        self.assertLess(asyncio.get_running_loop().time() - started, 1.0)
        self.assertEqual(response.provider, "jina")

    async def test_direct_read_finishing_after_hedge_can_still_win(self):
        async def late_direct(*_args):
            await asyncio.sleep(0.1)
            return direct_read.DirectPage(content="直接读取的正文", title="直接标题")

        self.read_direct.side_effect = late_direct
        self.client.get.side_effect = self._hang

        with patch("main.DIRECT_HEDGE_DELAY", 0.01):
            response = await main.read_url(self.url)

        self.assertEqual(response.provider, "direct")
        self.assertEqual(response.content, "直接读取的正文")

    async def test_jina_fast_error_waits_for_tavily(self):
        async def slow_tavily(*_args, **_kwargs):
            await asyncio.sleep(0.1)
            return self._tavily_response([{"url": self.url, "raw_content": "正文"}])

        self.client.post.side_effect = slow_tavily
        self.client.get.side_effect = self._status_error(404)

        with patch("main._tavily_pool", main.TavilyKeyPool(["tvly-test"])):
            response = await main.read_url(self.url)

        self.assertEqual(response.provider, "tavily")

    async def test_all_providers_failing_reports_jina_error(self):
        self.client.post.return_value = self._tavily_response([])
        self.client.get.side_effect = self._status_error(404)

        with patch("main._tavily_pool", main.TavilyKeyPool(["tvly-test"])):
            with self.assertRaises(HTTPException) as raised:
                await main.read_url(self.url)

        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(raised.exception.detail["upstream_status"], 404)
        self.assertEqual(raised.exception.detail["attempts"], 2)

    def _tavily_ok(self) -> httpx.Response:
        return self._tavily_response([{"url": self.url, "raw_content": "正文"}])

    def _used_keys(self) -> list[str]:
        return [
            call.kwargs["headers"]["Authorization"].removeprefix("Bearer ")
            for call in self.client.post.await_args_list
        ]

    async def test_pool_rotates_keys_across_requests(self):
        self.client.post.return_value = self._tavily_ok()
        self.client.get.side_effect = self._hang
        pool = main.TavilyKeyPool(["k1", "k2", "k3"])

        with patch("main._tavily_pool", pool):
            for _ in range(4):
                await main.read_url(self.url)

        self.assertEqual(self._used_keys(), ["k1", "k2", "k3", "k1"])

    async def test_account_failure_switches_key_within_same_request(self):
        for status_code in (401, 429, 432, 433):
            with self.subTest(status_code=status_code):
                self.client.post.reset_mock()
                self.client.post.side_effect = [
                    self._status_error(status_code),
                    self._tavily_ok(),
                ]
                self.client.get.side_effect = self._hang
                pool = main.TavilyKeyPool(["k1", "k2"])

                with patch("main._tavily_pool", pool):
                    response = await main.read_url(self.url)

                self.assertEqual(response.provider, "tavily")
                self.assertEqual(self._used_keys(), ["k1", "k2"])
                self.assertEqual(pool.available_count(), 1)

    async def test_unavailable_key_is_skipped_until_cooldown_expires(self):
        pool = main.TavilyKeyPool(["k1", "k2"])
        self.client.post.side_effect = [self._status_error(429), self._tavily_ok()]
        self.client.get.side_effect = self._hang

        with (
            patch("main._tavily_pool", pool),
            patch("main._wall_time", return_value=1000.0),
        ):
            await main.read_url(self.url)
            self.client.post.reset_mock()
            self.client.post.side_effect = None
            self.client.post.return_value = self._tavily_ok()
            await main.read_url(self.url)
            await main.read_url(self.url)
            self.assertEqual(self._used_keys(), ["k2", "k2"])

        self.client.post.reset_mock()
        with (
            patch("main._tavily_pool", pool),
            patch("main._wall_time", return_value=1061.0),
        ):
            await main.read_url(self.url)
            await main.read_url(self.url)
        self.assertEqual(sorted(self._used_keys()), ["k1", "k2"])

    async def test_invalid_key_stays_disabled(self):
        pool = main.TavilyKeyPool(["k1", "k2"])
        self.client.post.side_effect = [self._status_error(401), self._tavily_ok()]
        self.client.get.side_effect = self._hang

        with (
            patch("main._tavily_pool", pool),
            patch("main._wall_time", return_value=1000.0),
        ):
            await main.read_url(self.url)

        self.client.post.reset_mock()
        self.client.post.side_effect = None
        self.client.post.return_value = self._tavily_ok()
        with (
            patch("main._tavily_pool", pool),
            patch("main._wall_time", return_value=10**9),
        ):
            for _ in range(3):
                await main.read_url(self.url)
        self.assertEqual(self._used_keys(), ["k2", "k2", "k2"])

    async def test_all_keys_unavailable_degrades_health_and_falls_back(self):
        pool = main.TavilyKeyPool(["k1", "k2"])
        self.client.post.side_effect = [self._status_error(432), self._status_error(401)]
        self.client.get.return_value = self._jina_success()

        with patch("main._tavily_pool", pool):
            response = await main.read_url(self.url)
            self.assertEqual(response.provider, "jina")
            degraded = await main.health()

            self.assertEqual(degraded.status_code, 503)
            body = json.loads(degraded.body)
            self.assertEqual(body["tavily_account"]["total"], 2)
            self.assertEqual(body["tavily_account"]["available"], 0)
            self.assertEqual(
                body["tavily_account"]["key_statuses"], {"1": 432, "2": 401}
            )
            self.assertNotIn("jina_account", body)
            self.assertNotIn("k1", degraded.body.decode())

            self.client.post.reset_mock()
            self.client.get.reset_mock()
            self.client.get.return_value = self._jina_success()
            with self.assertLogs("reader_service", level=logging.WARNING) as logs:
                response = await main.read_url(self.url)
            self.assertEqual(response.provider, "jina")
            self.client.post.assert_not_awaited()
            self.assertIn("kind=no_available_key", "\n".join(logs.output))

    async def test_page_level_tavily_failure_does_not_burn_other_keys(self):
        pool = main.TavilyKeyPool(["k1", "k2"])
        self.client.post.side_effect = self._status_error(500)
        self.client.get.return_value = self._jina_success()

        with patch("main._tavily_pool", pool):
            response = await main.read_url(self.url)

        self.assertEqual(response.provider, "jina")
        self.assertEqual(self._used_keys(), ["k1"])
        self.assertEqual(pool.available_count(), 2)

    def _firecrawl_response(
        self, markdown: str = "# 页面标题\n正文", page_status: int = 200, title=None
    ) -> httpx.Response:
        request = httpx.Request("POST", main.FIRECRAWL_SCRAPE_URL)
        metadata = {"statusCode": page_status}
        if title is not None:
            metadata["title"] = title
        return httpx.Response(
            200,
            json={"success": True, "data": {"markdown": markdown, "metadata": metadata}},
            request=request,
        )

    async def test_firecrawl_success_skips_jina(self):
        self.client.post.return_value = self._firecrawl_response(title="Firecrawl 标题")
        self.client.get.side_effect = self._hang

        with patch("main._firecrawl_pool", main.FirecrawlKeyPool(["fc-test"])):
            response = await main.read_url(self.url)

        self.assertEqual(response.provider, "firecrawl")
        self.assertEqual(response.title, "Firecrawl 标题")
        self.client.get.assert_not_awaited()
        self.assertEqual(response.content, "# 页面标题\n正文")
        call = self.client.post.await_args
        self.assertEqual(call.args[0], main.FIRECRAWL_SCRAPE_URL)
        self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer fc-test")
        self.assertEqual(call.kwargs["json"]["url"], self.url)
        self.assertEqual(call.kwargs["json"]["formats"], ["markdown"])
        self.assertTrue(call.kwargs["json"]["onlyMainContent"])

    async def test_firecrawl_full_mode_requests_whole_page(self):
        self.client.post.return_value = self._firecrawl_response()
        self.client.get.side_effect = self._hang

        with patch("main._firecrawl_pool", main.FirecrawlKeyPool(["fc-test"])):
            response = await main.read_url(self.url, full=True)

        self.assertEqual(response.provider, "firecrawl")
        self.assertFalse(self.client.post.await_args.kwargs["json"]["onlyMainContent"])

    @staticmethod
    def _jina_error_page(status: int) -> httpx.Response:
        return httpx.Response(
            200,
            text=(
                "Title: 404 Not Found\n\nURL Source: https://example.com/a\n\n"
                f"Warning: Target URL returned error {status}: Not Found\n\n"
                "Markdown Content:\n页面不存在"
            ),
            request=httpx.Request("GET", "https://r.jina.ai/https://example.com/a"),
        )

    async def test_firecrawl_page_gone_ends_read_without_jina(self):
        for page_status in (404, 410):
            with self.subTest(page_status=page_status):
                self.client.get.reset_mock()
                self.client.post.return_value = self._firecrawl_response("找不到页面", page_status)
                self.client.get.return_value = self._jina_success()

                with (
                    patch("main._firecrawl_pool", main.FirecrawlKeyPool(["fc-test"])),
                    self.assertLogs("reader_service", level=logging.WARNING) as logs,
                    self.assertRaises(HTTPException) as raised,
                ):
                    await main.read_url(self.url)

                self.assertEqual(raised.exception.status_code, 404)
                detail = raised.exception.detail
                self.assertEqual(detail["kind"], "page_not_found")
                self.assertEqual(detail["upstream_status"], page_status)
                self.assertFalse(detail["retryable"])
                self.client.get.assert_not_awaited()
                self.assertIn(
                    f"reader_firecrawl_page_error domain=example.com page_status={page_status}",
                    "\n".join(logs.output),
                )

    async def test_firecrawl_other_error_page_falls_back_to_jina(self):
        self.client.post.return_value = self._firecrawl_response("禁止访问", 403)
        self.client.get.return_value = self._jina_success()

        with patch("main._firecrawl_pool", main.FirecrawlKeyPool(["fc-test"])):
            response = await main.read_url(self.url)

        self.assertEqual(response.provider, "jina")
        self.assertEqual(response.attempts, 2)

    async def test_thin_direct_page_starts_jina_without_waiting_for_firecrawl(self):
        """直接抓取打开了页面但提不出正文（脚本渲染的页面）：Jina 和 Firecrawl 一起读，不等 Firecrawl 报错。"""
        self.read_direct.return_value = direct_read.DirectThin()
        self.client.post.side_effect = self._hang
        self.client.get.return_value = self._jina_success()

        with patch("main._firecrawl_pool", main.FirecrawlKeyPool(["fc-test"])):
            response = await asyncio.wait_for(main.read_url(self.url), 1.0)

        self.assertEqual(response.provider, "jina")
        self.assertEqual(response.attempts, 2)
        self.client.post.assert_awaited_once()

    async def test_thin_direct_page_found_after_hedge_still_starts_jina(self):
        async def late_thin(*_args):
            await asyncio.sleep(0.05)
            return direct_read.DirectThin()

        self.read_direct.side_effect = late_thin
        self.client.post.side_effect = self._hang
        self.client.get.return_value = self._jina_success()

        with (
            patch("main.DIRECT_HEDGE_DELAY", 0.01),
            patch("main._firecrawl_pool", main.FirecrawlKeyPool(["fc-test"])),
        ):
            response = await asyncio.wait_for(main.read_url(self.url), 1.0)

        self.assertEqual(response.provider, "jina")

    async def test_unopened_direct_page_still_waits_for_firecrawl_before_jina(self):
        """直接抓取没打开页面（出错、4xx、不是 HTML）：照旧等 Firecrawl 失败了才用 Jina，Jina 分不清错误页。"""
        self.client.post.side_effect = self._hang
        self.client.get.return_value = self._jina_success()

        with (
            patch("main.READ_TOTAL_TIMEOUT", 0.2),
            patch("main._firecrawl_pool", main.FirecrawlKeyPool(["fc-test"])),
            self.assertRaises(HTTPException),
        ):
            await main.read_url(self.url)

        self.client.get.assert_not_awaited()

    async def test_thin_direct_page_reads_jina_once_when_firecrawl_fails_too(self):
        self.read_direct.return_value = direct_read.DirectThin()
        self.client.post.return_value = self._firecrawl_response("禁止访问", 403)

        async def slow_jina(*_args, **_kwargs):
            await asyncio.sleep(0.05)
            return self._jina_success()

        self.client.get.side_effect = slow_jina

        with patch("main._firecrawl_pool", main.FirecrawlKeyPool(["fc-test"])):
            response = await main.read_url(self.url)

        self.assertEqual(response.provider, "jina")
        self.assertEqual(self.client.get.await_count, 1)

    async def test_jina_error_page_is_not_used_as_content(self):
        self.client.post.return_value = self._firecrawl_response("禁止访问", 403)
        self.client.get.return_value = self._jina_error_page(403)

        with (
            patch("main._firecrawl_pool", main.FirecrawlKeyPool(["fc-test"])),
            self.assertRaises(HTTPException) as raised,
        ):
            await main.read_url(self.url)

        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(raised.exception.detail["kind"], "page_error")
        self.assertEqual(raised.exception.detail["upstream_status"], 403)
        self.assertEqual(self.client.get.await_count, 1)

    async def test_jina_page_gone_reports_not_found(self):
        self.client.get.return_value = self._jina_error_page(404)

        with self.assertRaises(HTTPException) as raised:
            await main.read_url(self.url)

        self.assertEqual(raised.exception.status_code, 404)
        self.assertEqual(raised.exception.detail["kind"], "page_not_found")
        self.assertEqual(raised.exception.detail["upstream_status"], 404)

    def test_jina_page_status_only_reads_header(self):
        self.assertEqual(main._jina_page_status(self._jina_error_page(404).text), 404)
        self.assertIsNone(
            main._jina_page_status(
                "Title: t\n\nMarkdown Content:\nWarning: Target URL returned error 404: x"
            )
        )
        self.assertIsNone(main._jina_page_status("# 正文\n没有头部"))

    async def test_tavily_and_firecrawl_race_together(self):
        async def slow_tavily(*_args, **_kwargs):
            await asyncio.sleep(0.2)
            return self._tavily_response([{"url": self.url, "raw_content": "正文"}])

        async def post(target, **kwargs):
            if target == main.FIRECRAWL_SCRAPE_URL:
                return self._firecrawl_response()
            return await slow_tavily()

        self.client.post.side_effect = post
        self.client.get.side_effect = self._hang

        with (
            patch("main._tavily_pool", main.TavilyKeyPool(["tvly-test"])),
            patch("main._firecrawl_pool", main.FirecrawlKeyPool(["fc-test"])),
        ):
            response = await main.read_url(self.url)

        self.assertEqual(response.provider, "firecrawl")
        self.assertEqual(response.attempts, 2)

    async def test_firecrawl_uses_keys_in_order_and_falls_over_on_rate_limit(self):
        pool = main.FirecrawlKeyPool(["k1", "k2", "k3"])
        self.client.get.side_effect = self._hang

        with (
            patch("main._firecrawl_pool", pool),
            patch("main._wall_time", return_value=1000.0),
        ):
            self.client.post.return_value = self._firecrawl_response()
            await main.read_url(self.url)
            await main.read_url(self.url)
            self.assertEqual(self._used_keys(), ["k1", "k1"])

            self.client.post.reset_mock()
            self.client.post.return_value = None
            self.client.post.side_effect = [
                self._status_error(429),
                self._firecrawl_response(),
                self._firecrawl_response(),
            ]
            response = await main.read_url(self.url)
            self.assertEqual(response.provider, "firecrawl")
            await main.read_url(self.url)
            self.assertEqual(self._used_keys(), ["k1", "k2", "k2"])

        self.client.post.reset_mock()
        self.client.post.side_effect = None
        self.client.post.return_value = self._firecrawl_response()
        with (
            patch("main._firecrawl_pool", pool),
            patch("main._wall_time", return_value=1031.0),
        ):
            await main.read_url(self.url)
        self.assertEqual(self._used_keys(), ["k1"])

    async def test_firecrawl_page_level_failures_do_not_burn_keys(self):
        for status_code in (403, 408, 500):
            with self.subTest(status_code=status_code):
                pool = main.FirecrawlKeyPool(["k1", "k2"])
                self.client.post.reset_mock()
                self.client.post.side_effect = self._status_error(status_code)
                self.client.get.return_value = self._jina_success()

                with patch("main._firecrawl_pool", pool):
                    response = await main.read_url(self.url)

                self.assertEqual(response.provider, "jina")
                self.assertEqual(self._used_keys(), ["k1"])
                self.assertEqual(pool.available_count(), 2)

    async def test_all_firecrawl_keys_unavailable_degrades_health(self):
        pool = main.FirecrawlKeyPool(["k1", "k2"])
        self.client.post.side_effect = [self._status_error(402), self._status_error(401)]
        self.client.get.return_value = self._jina_success()

        with patch("main._firecrawl_pool", pool):
            response = await main.read_url(self.url)
            self.assertEqual(response.provider, "jina")
            degraded = await main.health()

        self.assertEqual(degraded.status_code, 503)
        body = json.loads(degraded.body)
        self.assertEqual(body["firecrawl_account"]["key_statuses"], {"1": 402, "2": 401})
        self.assertIn("Firecrawl", body["firecrawl_account"]["message"])
        self.assertNotIn("tavily_account", body)
        self.assertNotIn("k1", degraded.body.decode())

    async def test_client_uses_split_timeout_configuration(self):
        request = httpx.Request("GET", "https://r.jina.ai/https://example.com")
        self.client.get.return_value = httpx.Response(200, text="正文", request=request)

        await main.read_url(self.url)

        timeout = main.httpx.AsyncClient.call_args.kwargs["timeout"]
        self.assertEqual(timeout.connect, main.JINA_CONNECT_TIMEOUT)
        self.assertLessEqual(timeout.read, main.READ_TOTAL_TIMEOUT)
        self.assertGreater(timeout.read, main.READ_TOTAL_TIMEOUT - 1)
        self.assertEqual(timeout.write, main.JINA_WRITE_TIMEOUT)
        self.assertEqual(timeout.pool, main.JINA_POOL_TIMEOUT)
        self.assertLessEqual(main.READ_TOTAL_TIMEOUT, 10)

    # --- 每日上游额度 ---------------------------------------------------------

    def _limit(self, **limits: int) -> None:
        self.quota.limits = limits

    def _usage(self, provider: str) -> tuple[int, int]:
        row = next(
            p for p in self.quota.summary(quota.beijing_today())["providers"] if p["provider"] == provider
        )
        return row["used"], row["rejected"]

    async def test_firecrawl_over_quota_goes_straight_to_jina(self):
        self._limit(firecrawl=0)
        self.client.get.return_value = self._jina_success()

        with patch("main._firecrawl_pool", main.FirecrawlKeyPool(["fc-test"])):
            response = await main.read_url(self.url)

        self.assertEqual(response.provider, "jina")
        self.client.post.assert_not_awaited()
        self.assertEqual(self._usage("firecrawl"), (0, 1))
        self.assertEqual(self._usage("jina"), (1, 0))

    async def test_tavily_over_quota_is_not_requested(self):
        self._limit(tavily=0)
        self.client.get.return_value = self._jina_success()

        with patch("main._tavily_pool", main.TavilyKeyPool(["tvly-test"])):
            response = await main.read_url(self.url)

        self.assertEqual(response.provider, "jina")
        self.client.post.assert_not_awaited()
        self.assertEqual(self._usage("tavily"), (0, 1))

    async def test_jina_over_quota_returns_non_retryable_429(self):
        self._limit(jina=0)

        with self.assertRaises(HTTPException) as raised:
            await main.read_url(self.url)

        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(raised.exception.detail["kind"], "daily_quota_exceeded")
        self.assertFalse(raised.exception.detail["retryable"])
        self.client.get.assert_not_awaited()

    async def test_switching_firecrawl_key_counts_once(self):
        self._limit(firecrawl=1)
        self.client.post.side_effect = [self._status_error(429), self._firecrawl_response()]
        self.client.get.side_effect = self._hang

        with patch("main._firecrawl_pool", main.FirecrawlKeyPool(["k1", "k2"])):
            first = await main.read_url(self.url)
            self.client.get.side_effect = None
            self.client.get.return_value = self._jina_success()
            second = await main.read_url(self.url)

        self.assertEqual(first.provider, "firecrawl")
        self.assertEqual(self.client.post.await_count, 2)
        # 第二次读取 Firecrawl 已用满，直接走 Jina
        self.assertEqual(second.provider, "jina")
        self.assertEqual(self._usage("firecrawl"), (1, 1))

    async def test_jina_retry_counts_once(self):
        self.client.get.side_effect = [httpx.ReadTimeout("第一次超时"), self._jina_success()]

        with patch("main.asyncio.sleep", new=AsyncMock()):
            response = await main.read_url(self.url)

        self.assertEqual(response.attempts, 2)
        self.assertEqual(self._usage("jina"), (1, 0))

    async def test_no_available_key_does_not_use_quota(self):
        pool = main.FirecrawlKeyPool(["k1"])
        pool.mark_unavailable(0, 401)
        self.client.get.return_value = self._jina_success()

        with patch("main._firecrawl_pool", pool):
            await main.read_url(self.url)

        self.assertEqual(self._usage("firecrawl"), (0, 0))

    async def test_usage_daily_reports_counts(self):
        self._limit(jina=10)
        self.client.get.return_value = self._jina_success()
        await main.read_url(self.url)

        today = await main.daily_usage()
        past = await main.daily_usage(quota.beijing_today().replace(year=2020))

        self.assertEqual(
            today,
            {
                "day": quota.beijing_today().isoformat(),
                "available": True,
                "providers": [
                    {"provider": "firecrawl", "limit": None, "used": 0, "rejected": 0},
                    {"provider": "tavily", "limit": None, "used": 0, "rejected": 0},
                    {"provider": "jina", "limit": 10, "used": 1, "rejected": 0},
                ],
            },
        )
        self.assertTrue(all(p["used"] == 0 for p in past["providers"]))



ARTICLE_HTML = (
    "<html><head><title>测试文章标题</title>"
    '<meta property="og:site_name" content="测试站">'
    '<meta property="article:published_time" content="2026-10-01T08:00:00+08:00">'
    "</head><body>"
    "<nav>" + "".join(f'<a href="/c/{i}">栏目{i}</a>' for i in range(200)) + "</nav>"
    "<article><h1>测试文章标题</h1>"
    + "".join(
        f"<p>第{i}段正文：铁路部门预计今日发送旅客两千万人次，热门方向余票紧张，建议旅客合理安排出行时间并使用候补购票功能。</p>"
        for i in range(8)
    )
    + "</article><footer>版权所有</footer></body></html>"
)


class DirectReadTests(unittest.IsolatedAsyncioTestCase):
    """直接读取：只连 DoH 核验过的公网 IP，每一跳重新核验，任何不满足都回退。"""

    def setUp(self):
        self.dns = {"news.example.com": ["93.184.216.34"]}
        self.pages = {}
        self.requests = []
        real_client = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if request.url.host == "223.5.5.5":
                name = request.url.params["name"]
                rtype = request.url.params["type"]
                answers = [
                    {"type": 28 if ":" in ip else 1, "data": ip}
                    for ip in self.dns.get(name, [])
                    if (":" in ip) == (rtype == "AAAA")
                ]
                return httpx.Response(200, json={"Answer": answers})
            key = (request.headers["host"], request.url.path)
            return self.pages.get(key) or httpx.Response(404, text="missing")

        def make_client(*args, **kwargs):
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        client_patch = patch("direct_read.httpx.AsyncClient", side_effect=make_client)
        client_patch.start()
        self.addCleanup(client_patch.stop)

    def _html(self, host: str, path: str, body: str = ARTICLE_HTML, **headers):
        self.pages[(host, path)] = httpx.Response(
            200, content=body.encode(), headers={"content-type": "text/html; charset=utf-8", **headers}
        )

    def _page_requests(self):
        return [r for r in self.requests if r.url.host != "223.5.5.5"]

    async def test_extracts_article_via_pinned_public_ip(self):
        self._html("news.example.com", "/a")

        page = await direct_read.read_direct("https://news.example.com/a?x=1#frag", "news.example.com")

        self.assertIsNotNone(page)
        self.assertIn("第0段正文", page.content)
        self.assertNotIn("栏目199", page.content)
        self.assertEqual(page.title, "测试文章标题")
        [request] = self._page_requests()
        self.assertEqual(request.url.host, "93.184.216.34")
        self.assertEqual(request.url.query, b"x=1")
        self.assertEqual(request.headers["host"], "news.example.com")
        self.assertEqual(request.extensions["sni_hostname"], "news.example.com")

    async def test_private_dns_answer_is_not_fetched(self):
        self.dns["news.example.com"] = ["192.168.1.11"]
        self._html("news.example.com", "/a")

        page = await direct_read.read_direct("https://news.example.com/a", "news.example.com")

        self.assertIsNone(page)
        self.assertEqual(self._page_requests(), [])

    async def test_any_private_record_rejects_host(self):
        self.dns["news.example.com"] = ["93.184.216.34", "10.0.0.5"]
        self._html("news.example.com", "/a")

        self.assertIsNone(await direct_read.read_direct("https://news.example.com/a", "d"))
        self.assertEqual(self._page_requests(), [])

    async def test_clash_fake_ip_range_is_not_trusted(self):
        self.dns["news.example.com"] = ["198.18.1.15"]

        self.assertIsNone(await direct_read.read_direct("https://news.example.com/a", "d"))
        self.assertEqual(self._page_requests(), [])

    async def test_private_ip_literal_skips_dns_and_fetch(self):
        self.assertIsNone(await direct_read.read_direct("http://192.168.1.11/admin", "d"))
        self.assertIsNone(await direct_read.read_direct("http://[::1]/admin", "d"))
        self.assertEqual(self.requests, [])

    async def test_redirect_to_private_host_is_rejected(self):
        self.dns["internal.example.com"] = ["127.0.0.1"]
        self.pages[("news.example.com", "/a")] = httpx.Response(
            302, headers={"location": "http://internal.example.com/secret"}
        )
        self._html("internal.example.com", "/secret")

        self.assertIsNone(await direct_read.read_direct("https://news.example.com/a", "d"))
        self.assertEqual([r.url.path for r in self._page_requests()], ["/a"])

    async def test_redirect_to_public_host_is_verified_again(self):
        self.dns["www.example.org"] = ["93.184.216.35"]
        self.pages[("news.example.com", "/a")] = httpx.Response(
            301, headers={"location": "https://www.example.org/b"}
        )
        self._html("www.example.org", "/b")

        page = await direct_read.read_direct("https://news.example.com/a", "d")

        self.assertIsNotNone(page)
        resolved = [r.url.params["name"] for r in self.requests if r.url.host == "223.5.5.5"]
        self.assertIn("www.example.org", resolved)
        self.assertEqual(self._page_requests()[-1].url.host, "93.184.216.35")

    async def test_redirect_loop_gives_up(self):
        self.pages[("news.example.com", "/a")] = httpx.Response(302, headers={"location": "/a"})

        self.assertIsNone(await direct_read.read_direct("https://news.example.com/a", "d"))
        self.assertEqual(len(self._page_requests()), direct_read.DIRECT_READ_MAX_REDIRECTS + 1)

    async def test_non_default_port_and_credentials_are_skipped(self):
        self.assertIsNone(await direct_read.read_direct("https://news.example.com:8443/a", "d"))
        self.assertIsNone(await direct_read.read_direct("https://u:p@news.example.com/a", "d"))
        self.assertEqual(self.requests, [])

    async def test_non_html_error_status_and_short_text_fall_back(self):
        self.pages[("news.example.com", "/pdf")] = httpx.Response(
            200, content=b"%PDF", headers={"content-type": "application/pdf"}
        )
        self.pages[("news.example.com", "/blocked")] = httpx.Response(
            403, text="<html>Enable JavaScript</html>", headers={"content-type": "text/html"}
        )
        self._html("news.example.com", "/short", "<html><body><p>Enable JavaScript and cookies</p></body></html>")

        for path in ("/pdf", "/blocked"):
            with self.subTest(path=path):
                self.assertIsNone(await direct_read.read_direct(f"https://news.example.com{path}", "d"))
        # 打开了、只是提不出正文：告诉调用方，好让 Jina 不等 Firecrawl
        self.assertIsInstance(await direct_read.read_direct("https://news.example.com/short", "d"), direct_read.DirectThin)

    async def test_oversized_body_is_abandoned(self):
        self._html("news.example.com", "/big")
        with patch("direct_read.DIRECT_READ_MAX_BYTES", 1024):
            self.assertIsNone(await direct_read.read_direct("https://news.example.com/big", "d"))

    async def test_disabled_flag_makes_no_requests(self):
        with patch("direct_read.DIRECT_READ_ENABLED", False):
            self.assertIsNone(await direct_read.read_direct("https://news.example.com/a", "d"))
        self.assertEqual(self.requests, [])

    async def test_read_url_uses_direct_result_and_skips_providers(self):
        self._html("news.example.com", "/a")
        with patch("main._tavily_pool", main.TavilyKeyPool(["tvly-test"])), patch(
            "main._read_with_tavily", new=AsyncMock()
        ) as tavily, patch("main._fetch_jina", new=AsyncMock()) as jina:
            response = await main.read_url("https://news.example.com/a")

        self.assertEqual(response.provider, "direct")
        self.assertEqual(response.attempts, 1)
        self.assertEqual(response.title, "测试文章标题")
        # 入口预检与直连首跳共用一次并发 A/AAAA DoH，不再重复发 4 次 DoH
        doh_calls = [r for r in self.requests if r.url.host == "223.5.5.5"]
        self.assertEqual(len(doh_calls), 2)
        tavily.assert_not_awaited()
        jina.assert_not_awaited()

    async def test_full_mode_skips_direct_read(self):
        self._html("news.example.com", "/a")
        with patch("main._tavily_pool", main.TavilyKeyPool(["tvly-test"])), patch(
            "main._read_with_tavily", new=AsyncMock(return_value=("# 整页\n导航 正文", "整页"))
        ) as tavily, patch("main._fetch_jina", side_effect=ReaderServiceTests._hang):
            response = await main.read_url("https://news.example.com/a", full=True)

        self.assertEqual(response.provider, "tavily")
        tavily.assert_awaited_once()
        self.assertEqual(self._page_requests(), [])

    def test_container_ships_direct_read_module(self):
        dockerfile = Path(__file__).with_name("Dockerfile").read_text()
        self.assertIn("direct_read.py", dockerfile)
        self.assertIn("code_blocks.py", dockerfile)

    async def test_read_url_rejects_private_hosts_and_aborts_on_private_redirect(self):
        for unsafe_url in (
            "http://127.0.0.1/admin",
            "http://search-service:8080/search",
            "http://[64:ff9b::7f00:1]/a",
            "https://user:pass@news.example.com/a",
        ):
            with self.subTest(url=unsafe_url):
                with self.assertRaises(HTTPException) as raised:
                    await main.read_url(unsafe_url)
                self.assertEqual(raised.exception.status_code, 422)
        self.assertEqual(self.requests, [])

        self.dns["internal.example.com"] = ["10.0.0.8"]
        self.pages[("news.example.com", "/jump")] = httpx.Response(
            302, headers={"location": "http://internal.example.com/secret"}
        )
        with patch("main._tavily_pool", main.TavilyKeyPool(["tvly-test"])), patch(
            "main._read_with_tavily", new=AsyncMock()
        ) as tavily, patch("main._fetch_jina", new=AsyncMock()) as jina:
            with self.assertRaises(HTTPException) as raised:
                await main.read_url("https://news.example.com/jump")
            self.assertEqual(raised.exception.status_code, 422)
            self.assertEqual(raised.exception.detail["kind"], "unsafe_url")
            tavily.assert_not_awaited()
            jina.assert_not_awaited()

        # full=true 跳过直连时，解析到私网的域名同样在发往第三方前被 422 拦下
        with patch("main._tavily_pool", main.TavilyKeyPool(["tvly-test"])), patch(
            "main._read_with_tavily", new=AsyncMock()
        ) as tavily:
            with self.assertRaises(HTTPException) as raised:
                await main.read_url("https://internal.example.com/doc", full=True)
            self.assertEqual(raised.exception.status_code, 422)
            tavily.assert_not_awaited()

        # 跳转到 weixin:// / intent:// 等非 HTTP 协议不是私网地址，不应误判为 unsafe_url，保持回退第三方行为
        self.pages[("news.example.com", "/app-scheme")] = httpx.Response(
            302, headers={"location": "weixin://dl/business/?t=abc"}
        )
        with patch("main._tavily_pool", main.TavilyKeyPool(["tvly-test"])), patch(
            "main._read_with_tavily", new=AsyncMock(return_value=("# 落地页正文", "落地页"))
        ) as tavily, patch("main._fetch_jina", side_effect=ReaderServiceTests._hang):
            fallback_res = await main.read_url("https://news.example.com/app-scheme")
        self.assertEqual(fallback_res.provider, "tavily")
        tavily.assert_awaited_once()


def _doc(body: str) -> bytes:
    """一篇文档页：前后几段说明，中间放要测的代码块。"""
    prose = "".join(
        f"<p>第{i}段说明：中间件可以在模型调用前后插入自己的逻辑，比如限制消息条数、记录模型返回的内容，或者在满足条件时提前结束。</p>"
        for i in range(4)
    )
    return (
        "<html><head><title>自定义中间件</title></head><body>"
        "<nav>" + "".join(f'<a href="/docs/{i}">目录{i}</a>' for i in range(30)) + "</nav>"
        f"<main><article><h1>自定义中间件</h1>{prose}{body}{prose}</article></main>"
        "<footer>版权所有</footer></body></html>"
    ).encode()


class CodeBlockTests(unittest.TestCase):
    """直接读取保住代码块：文档站包代码的那几层常被 trafilatura 当噪声去掉（见 code_blocks）。"""

    def extract(self, body: str) -> str:
        return direct_read._extract(_doc(body), "https://docs.example.com/middleware").content

    def test_code_in_a_scrollbar_wrapper_is_kept_with_language_indentation_and_blank_lines(self):
        # Mintlify（docs.langchain.com）：class 里的 scrollbar 让 trafilatura 当成导航栏
        content = self.extract(
            '<div class="base-ui-disable-scrollbar"><div class="code-block"><button>Copy</button>'
            '<pre class="shiki" language="python"><code>'
            '<span class="line">def check(state):</span>\n'
            '<span class="line">    return state["messages"]</span>\n'
            '<span class="line"></span>\n'
            '<span class="line">limit = 50</span>'
            "</code></pre></div></div>"
        )

        self.assertIn('```python\ndef check(state):\n    return state["messages"]\n\nlimit = 50\n```', content)
        self.assertIn("第3段说明", content)
        self.assertNotIn("Copy", content)
        self.assertNotIn("AGENTTOOLSCODE", content)

    def test_code_in_a_button_group_wrapper_keeps_its_file_name(self):
        # Next.js 文档：外层 class 有 group/copy，含 button；文件名在代码上面一行
        content = self.extract(
            '<div class="my-4 rounded-lg group/copy relative overflow-hidden" data-agent-language="tsx">'
            '<div class="flex"><span class="truncate">app/page.tsx</span><button aria-label="Copy">'
            "<svg></svg></button></div>"
            "<div><pre><code>export default function Page() {\n  return &lt;h1&gt;Hello&lt;/h1&gt;\n}</code></pre></div></div>"
        )

        self.assertIn("app/page.tsx\n```\nexport default function Page() {\n  return <h1>Hello</h1>\n}\n```", content)

    def test_code_inside_a_list_item_keeps_lines_and_is_not_escaped(self):
        # docs.python.org：列表项里的代码以前被压成一行、下划线被转义
        content = self.extract(
            "<ol><li><p>先定义一个协程：</p>"
            '<div class="highlight-python3"><div class="highlight"><pre>'
            "<span></span><span class=\"kn\">import</span> asyncio\n\n"
            "<span class=\"k\">async</span> <span class=\"k\">def</span> say_after(delay):\n"
            "    <span class=\"k\">await</span> asyncio.sleep(delay)\n"
            "</pre></div></div></li></ol>"
        )

        self.assertIn("```\nimport asyncio\n\nasync def say_after(delay):\n    await asyncio.sleep(delay)\n```", content)
        self.assertNotIn("say\\_after", content)

    def test_every_tab_panel_is_shown_under_its_label_and_the_tab_strip_is_removed(self):
        content = self.extract(
            '<div role="tablist"><button role="tab" aria-controls="p-dec" aria-selected="true">Decorator</button>'
            '<button role="tab" aria-controls="p-cls">Class</button></div>'
            '<div role="tabpanel" id="p-dec"><pre><code class="language-python">@before_model\ndef check(state): ...</code></pre></div>'
            '<div role="tabpanel" id="p-cls" class="hidden" hidden>'
            '<pre><code class="language-python">class Check(AgentMiddleware):\n    def before_model(self, state): ...</code></pre></div>'
        )

        self.assertIn("Decorator:\n\n```python\n@before_model\ndef check(state): ...\n```", content)
        self.assertIn("Class:\n\n```python\nclass Check(AgentMiddleware):\n    def before_model(self, state): ...\n```", content)
        self.assertEqual(content.count("Decorator"), 1)

    def test_an_empty_tab_panel_gets_no_label(self):
        # 只渲染选中那一页的站：别的页是空的
        content = self.extract(
            '<div role="tablist"><button role="tab" aria-controls="p-ts">TypeScript</button>'
            '<button role="tab" aria-controls="p-js">JavaScript</button></div>'
            '<div role="tabpanel" id="p-ts"><pre><code>const x: number = 1</code></pre></div>'
            '<div role="tabpanel" id="p-js" hidden></div>'
        )

        self.assertIn("TypeScript:\n\n```\nconst x: number = 1\n```", content)
        self.assertNotIn("JavaScript", content)

    def test_lines_split_by_br_or_divs_get_single_newlines_and_line_numbers_are_dropped(self):
        content = self.extract(
            "<pre>x = 1<br>y = 2<br/>z = x + y</pre>"
            '<pre><code><div class="line-numbers"><span>1</span><span>2</span></div>'
            '<div class="line">a = 1</div>\n<div class="line">b&nbsp;=&nbsp;2</div></code></pre>'
        )

        self.assertIn("```\nx = 1\ny = 2\nz = x + y\n```", content)
        self.assertIn("```\na = 1\nb = 2\n```", content)

    def test_backticks_in_code_get_a_longer_fence(self):
        content = self.extract("<pre><code>doc = '''\n```python\nprint(1)\n```\n'''</code></pre>")

        self.assertIn("````\ndoc = '''\n```python\nprint(1)\n```\n'''\n````", content)

    def test_prose_next_to_code_keeps_its_links_and_is_not_moved(self):
        # react.dev：说明和代码在同一层 div 里，说明不能被当成代码上面的标签
        content = self.extract(
            '<div class="intro"><p><code>useState</code> 是一个 Hook，用来给组件加'
            '<a href="https://docs.example.com/state">状态变量</a>。</p>'
            "<pre><code>const [state, setState] = useState(initialState)</code></pre></div>"
        )

        self.assertIn("`useState` 是一个 Hook，用来给组件加[状态变量](https://docs.example.com/state)。", content)
        self.assertIn("```\nconst [state, setState] = useState(initialState)\n```", content)

    def test_link_buttons_around_an_editable_example_are_not_text(self):
        # react.dev 可以改的示例：代码旁边是“Fork”链接
        content = self.extract(
            '<div class="sandpack"><div class="sp-tabs"><a href="https://codesandbox.io/s/x">Fork</a></div>'
            '<div class="sp-editor"><pre class="sp-cm"><code>'
            '<div class="cm-line">export default function Counter() {</div>'
            '<div class="cm-line">  return null</div><div class="cm-line">}</div>'
            "</code></pre></div></div>"
        )

        self.assertIn("```\nexport default function Counter() {\n  return null\n}\n```", content)
        self.assertNotIn("Fork", content)

    def test_a_page_code_blocks_cannot_handle_is_still_read_the_old_way(self):
        with patch("direct_read.code_blocks.take_code_blocks", side_effect=ValueError("odd page")), self.assertLogs(
            "reader_service", level="ERROR"
        ) as logs:
            content = self.extract("<pre><code>x = 1</code></pre>")

        self.assertIn("第3段说明", content)
        self.assertNotIn("AGENTTOOLSCODE", content)
        self.assertIn("reader_code_blocks_failed domain=docs.example.com", logs.output[0])

    def test_adjacent_code_blocks_are_separated_by_one_blank_line(self):
        content = self.extract(
            '<p>解构之后：</p><div class="code"><pre><code class="language-js">const { id } = object</code></pre></div>'
            '<div class="code"><pre><code class="language-template">{{ id + 1 }}</code></pre></div>'
        )

        self.assertIn("```js\nconst { id } = object\n```\n\n```template\n{{ id + 1 }}\n```", content)


class QuotaTests(unittest.TestCase):
    """每日上游额度：状态文件、北京时间日界、告警、配置校验。"""

    def setUp(self):
        self.dir = Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        self.path = str(self.dir / "storage" / "quota_state.json")
        self.alerts: list[str] = []

    def make(self, **limits: int) -> quota.DailyQuota:
        return quota.DailyQuota(limits, self.path, 0.8, self.alerts.append)

    def test_alerts_once_at_ratio_and_once_when_exhausted_across_restarts(self):
        first = self.make(jina=5)
        self.assertEqual([first.try_use("jina") for _ in range(4)], [True] * 4)
        second = self.make(jina=5)  # 重启：从状态文件接着算
        self.assertEqual([second.try_use("jina") for _ in range(3)], [True, False, False])
        third = self.make(jina=5)
        self.assertFalse(third.try_use("jina"))

        self.assertEqual(len(self.alerts), 2)
        self.assertIn("jina 今日上游已调用 4 次", self.alerts[0])
        self.assertIn("80%", self.alerts[0])
        self.assertIn("jina 今日上游调用已达每日上限 5 次", self.alerts[1])
        summary = third.summary(quota.beijing_today())
        self.assertEqual(summary["providers"][2], {"provider": "jina", "limit": 5, "used": 5, "rejected": 3})

    def test_counters_follow_beijing_days_and_keep_three_days(self):
        q = self.make(tavily=1)
        before = quota.datetime(2026, 11, 1, 15, 59, tzinfo=quota.ZoneInfo("UTC"))  # 北京 11-01 23:59
        after = quota.datetime(2026, 11, 1, 16, 0, tzinfo=quota.ZoneInfo("UTC"))  # 北京 11-02 00:00
        self.assertTrue(q.try_use("tavily", before))
        self.assertFalse(q.try_use("tavily", before))
        self.assertTrue(q.try_use("tavily", after))
        q.try_use("tavily", quota.datetime(2026, 11, 4, 1, tzinfo=quota.BEIJING))

        stored = json.loads(Path(self.path).read_text())["days"]
        self.assertEqual(sorted(stored), ["2026-11-02", "2026-11-04"])
        self.assertEqual(q.summary(quota.date(2026, 11, 1))["providers"][1]["used"], 0)

    def test_corrupt_state_starts_from_zero_without_blocking(self):
        Path(self.path).parent.mkdir(parents=True)
        Path(self.path).write_text("not json")

        with self.assertLogs("reader_service", "WARNING") as logs:
            q = self.make(jina=1)
        self.assertIn("reader_quota_state_load_failed", logs.output[0])
        self.assertTrue(q.try_use("jina"))
        self.assertEqual(json.loads(Path(self.path).read_text())["days"][quota.beijing_today().isoformat()]["jina"]["calls"], 1)

    def test_save_failure_keeps_counting_in_memory(self):
        (self.dir / "storage").write_text("文件占了目录名")

        with self.assertLogs("reader_service", "WARNING") as logs:
            q = self.make(jina=1)
            self.assertTrue(q.try_use("jina"))
            self.assertFalse(q.try_use("jina"))
        self.assertTrue(any("reader_quota_state_save_failed" in line for line in logs.output))

    def test_without_state_path_counts_in_memory(self):
        q = quota.DailyQuota({"jina": 1})
        self.assertTrue(q.try_use("jina"))
        self.assertFalse(q.try_use("jina"))
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_limits_are_validated(self):
        self.assertEqual(quota.parse_limits(" Jina=10, tavily=0 ,"), {"jina": 10, "tavily": 0})
        for raw in ("jina", "jina=-1", "jina=lots", "=3", "brave=5"):
            with self.assertRaises(ValueError):
                quota.parse_limits(raw)
        self.assertEqual(quota.parse_limits(quota.DEFAULT_LIMITS), {"firecrawl": 300, "tavily": 300, "jina": 300})
        with patch.dict("os.environ", {"QUOTA_ALERT_RATIO": "1.5"}), self.assertRaises(ValueError):
            quota.from_env()

    def test_feishu_alert_is_signed_and_failures_never_log_the_webhook(self):
        webhook = "https://open.feishu.cn/open-apis/bot/v2/hook/patrol-token"
        posted: list[dict] = []

        class Client:
            fail = False

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def post(self, url: str, json: dict):
                if Client.fail:
                    raise httpx.ConnectError(f"cannot reach {url}")
                posted.append(json)
                return httpx.Response(200, json={"code": 0})

        async def run():
            alert = quota.feishu_alert(webhook, "patrol-secret")
            alert("第一条")
            await asyncio.gather(*quota._alert_tasks)
            Client.fail = True
            alert("第二条")
            await asyncio.gather(*quota._alert_tasks)

        self.assertIsNone(quota.feishu_alert("  ", "x"))
        with patch("quota._feishu_client", Client), self.assertLogs("reader_service", "WARNING") as logs:
            asyncio.run(run())

        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["content"]["text"], "第一条")
        self.assertTrue(posted[0]["sign"])
        self.assertEqual(logs.output, ["WARNING:reader_service:reader_quota_alert_failed error=ConnectError"])

    def test_usage_daily_validates_day(self):
        client = TestClient(main.app)
        self.assertEqual(client.get("/usage/daily", params={"day": "11/01"}).status_code, 422)
        ok = client.get("/usage/daily", params={"day": "2026-11-01"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["day"], "2026-11-01")

    def test_container_persists_quota_state(self):
        dockerfile = Path(__file__).with_name("Dockerfile").read_text()
        compose = Path(__file__).with_name("docker-compose.yml").read_text()
        gitignore = Path(__file__).with_name(".gitignore").read_text().splitlines()

        self.assertIn("quota.py", dockerfile)
        self.assertIn("./storage:/app/storage", compose)
        self.assertIn("QUOTA_STATE_PATH: /app/storage/quota_state.json", compose)
        self.assertIn("storage/", gitignore)


if __name__ == "__main__":
    unittest.main()

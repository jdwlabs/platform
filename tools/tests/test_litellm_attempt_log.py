#!/usr/bin/env python3
"""Tests for the lines LiteLLM's callback prints for failed model attempts.

Loki alert rules read these lines, and they are printed for requests carrying
prompts and keys, so both its exact shape and what it leaves out matter.
The source is extracted from the ConfigMap, as in the guardrail's tests.
"""
import contextlib
import io
import unittest

from test_litellm_max_tokens_guardrail import GuardrailHarness

FAKE_PROMPT = "PROMPT-CANARY summarise my payroll"
FAKE_KEY = "sk-FAKE-KEY-CANARY"


class ProviderError(Exception):
    def __init__(self, status_code=None):
        super().__init__(f"{FAKE_PROMPT} {FAKE_KEY} https://provider.invalid/v1")
        if status_code is not None:
            self.status_code = status_code


def _failure(status=404, model_group="pr-reviewer"):
    metadata = {} if model_group is None else {"model_group": model_group}
    metadata["user_api_key"] = FAKE_KEY
    return {
        "exception": ProviderError(status),
        "model": "vendor/model",
        "api_key": FAKE_KEY,
        "messages": [{"role": "user", "content": FAKE_PROMPT}],
        "litellm_params": {"metadata": metadata, "api_base": "https://provider.invalid"},
    }


class AttemptLogHarness(GuardrailHarness):
    async def printed(self, kwargs):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            await self.module["guardrail_instance"].async_log_failure_event(
                kwargs=kwargs, response_obj=None, start_time=None, end_time=None
            )
        return out.getvalue()


class TestLine(AttemptLogHarness):
    async def test_retired_and_missing_models(self):
        for status in (404, 410):
            self.assertEqual(
                await self.printed(_failure(status)),
                f"litellm_attempt_failed status={status} model_group=pr-reviewer\n",
            )

    async def test_other_statuses(self):
        for status in (400, 429, 500, 503):
            self.assertEqual(
                await self.printed(_failure(status)),
                f"litellm_attempt_failed status={status} model_group=pr-reviewer\n",
            )

    async def test_unusable_status(self):
        for status in (None, "410", 99, 600, True, 410.0, "410\nforged"):
            self.assertEqual(
                await self.printed(_failure(status)),
                "litellm_attempt_failed status=none model_group=pr-reviewer\n",
                repr(status),
            )

    async def test_hostile_model_names(self):
        for name in (
            "a\nlitellm_attempt_failed status=410 model_group=forged",
            "a\n",
            "a b",
            "a\x1b[31m",
            "x" * 65,
            "",
            "-leading",
            "model-\u00e9",
            ["list"],
            {"dict": FAKE_PROMPT},
        ):
            self.assertEqual(
                await self.printed(_failure(410, name)),
                "litellm_attempt_failed status=410 model_group=invalid\n",
                repr(name),
            )

    async def test_provider_model_string_is_a_valid_name(self):
        self.assertIn(
            "model_group=hosted_vllm/local-chat\n",
            await self.printed(_failure(404, "hosted_vllm/local-chat")),
        )

    async def test_nothing_from_the_request_or_error_appears(self):
        line = await self.printed(_failure(404))
        for secret in ("CANARY", "payroll", "provider.invalid", "vendor/model"):
            self.assertNotIn(secret, line)


class TestOnceForARequest(AttemptLogHarness):
    async def test_later_attempts_on_the_same_request_print_nothing(self):
        kwargs = _failure(410)
        self.assertNotEqual(await self.printed(kwargs), "")
        kwargs["litellm_params"]["metadata"]["model_group"] = "pr-reviewer-fb1"
        self.assertEqual(await self.printed(kwargs), "")

    async def test_refused_before_routing_prints_nothing(self):
        self.assertEqual(await self.printed(_failure(400, None)), "")


class TestOtherEndpoints(AttemptLogHarness):
    async def test_route_name_under_litellm_metadata(self):
        # The shape of a /v1/messages or /v1/responses failure.
        kwargs = _failure(404, None)
        kwargs["litellm_params"] = {
            "metadata": None,
            "litellm_metadata": {"model_group": "pr-reviewer"},
        }
        self.assertEqual(
            await self.printed(kwargs),
            "litellm_attempt_failed status=404 model_group=pr-reviewer\n",
        )

    async def test_a_caller_cannot_rename_the_route(self):
        kwargs = _failure(404)
        kwargs["litellm_params"]["litellm_metadata"] = {"model_group": "forged"}
        self.assertEqual(
            await self.printed(kwargs),
            "litellm_attempt_failed status=404 model_group=pr-reviewer\n",
        )


class TestCooldown(AttemptLogHarness):
    async def test_a_cooling_primary_names_no_route(self):
        class RouterRateLimitError(ValueError):
            pass

        kwargs = _failure(None, "pr-reviewer-fb1")
        kwargs["exception"] = RouterRateLimitError("no deployments available")
        self.assertEqual(await self.printed(kwargs), "")
        # A streaming request calls the hook again for the fallback itself.
        kwargs["exception"] = ProviderError(404)
        self.assertEqual(await self.printed(kwargs), "")


class TestNeverRaises(AttemptLogHarness):
    async def test_malformed_input(self):
        class Explodes:
            @property
            def status_code(self):
                raise RuntimeError("boom")

        for kwargs in (
            {},
            {"litellm_params": None},
            {"litellm_params": "text"},
            {"litellm_params": {"metadata": "text"}},
            {**_failure(), "exception": Explodes()},
            None,
        ):
            await self.printed(kwargs)


class FallbackHarness(AttemptLogHarness):
    async def fallback(self, status=404, model_group="pr-reviewer-fb1", depth=1, request=None):
        if request is None:
            request = {
                "model": "vendor/model",
                "messages": [{"role": "user", "content": FAKE_PROMPT}],
                "metadata": {"model_group": model_group, "user_api_key": FAKE_KEY},
            }
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            await self.module["guardrail_instance"].async_post_call_failure_deployment_hook(
                request, ProviderError(status), None, fallback_depth=depth
            )
        return out.getvalue()


class TestFallbackLine(FallbackHarness):
    async def test_a_gone_fallback_is_named(self):
        for status in (404, 410):
            for depth in (1, 3):
                self.assertEqual(
                    await self.fallback(status, depth=depth),
                    f"litellm_fallback_failed status={status} model_group=pr-reviewer-fb1\n",
                )

    async def test_the_first_model_tried_is_left_to_the_attempt_line(self):
        for depth in (None, 0):
            self.assertEqual(await self.fallback(depth=depth), "", depth)

    async def test_other_failures_add_no_lines(self):
        for status in (None, 400, 401, 403, 429, 500, 503):
            self.assertEqual(await self.fallback(status), "", status)

    async def test_route_name_under_litellm_metadata(self):
        request = {"litellm_metadata": {"model_group": "pr-reviewer-fb1"}}
        self.assertEqual(
            await self.fallback(request=request),
            "litellm_fallback_failed status=404 model_group=pr-reviewer-fb1\n",
        )

    async def test_hostile_model_names(self):
        for name in ("a\nforged", "a b", "x" * 65, None, {"dict": FAKE_PROMPT}):
            self.assertEqual(
                await self.fallback(410, name),
                "litellm_fallback_failed status=410 model_group=invalid\n",
                repr(name),
            )

    async def test_malformed_input(self):
        for request in ({"metadata": "text"}, "text"):
            self.assertEqual(await self.fallback(request=request), "")


if __name__ == "__main__":
    unittest.main()

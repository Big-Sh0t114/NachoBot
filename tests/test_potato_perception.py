"""Offline regression tests for Core perception routing across runtime profiles."""

from __future__ import annotations

import base64
import importlib
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
MEDIA = base64.b64encode(b"test media payload").decode("ascii")


class ModelCandidateUnavailable(Exception):
    """Stand-in for the scheduler's skip-without-penalty protocol."""


class FakeLLM:
    """Exercise the real router's candidate executor without importing Core config or contacting providers."""

    def __init__(self, *, model_set, request_type, config):
        self.model_set = model_set
        self.request_type = request_type
        self.config = config

    async def _execute(self, executor):
        for name in self.model_set.model_list:
            model = self.config.get_model_info(name)
            provider = self.config.get_provider(model.api_provider)
            try:
                response = await executor(model, provider, self.config.remote_calls[name])
            except (ModelCandidateUnavailable, self.config.attempt_failed):
                continue
            return response.content, name
        raise RuntimeError("all test candidates exhausted")

    async def generate_response_for_voice_with_model(self, data, *, candidate_executor):
        return await self._execute(candidate_executor)

    async def generate_response_for_image(self, prompt, data, media_format, *, candidate_executor, **kwargs):
        text, name = await self._execute(candidate_executor)
        return text, ("", name, None)

    async def generate_response_for_video(self, prompt, data, media_format, *, candidate_executor, **kwargs):
        text, name = await self._execute(candidate_executor)
        return text, ("", name, None)


def module_stub(name, **attributes):
    module = ModuleType(name)
    module.__dict__.update(attributes)
    return module


class PotatoPerceptionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Keep the real router, contracts and profile; replace only boundaries
        # that would load the application, its configuration, or external I/O.
        self.enterContext(patch.object(sys, "path", [
            str(ROOT / "NachoBot"),
            str(ROOT / "NachoBot/ncnk_message"),
            *sys.path,
        ]))
        self.enterContext(patch.dict(sys.modules))
        from message_base import Seg
        from src.llm_models.exceptions import ModelAttemptFailed

        self.attempt_failed = ModelAttemptFailed
        sys.modules["ncnk_message"] = module_stub("ncnk_message", Seg=Seg)
        name = "src.llm_models.utils_model"
        sys.modules[name] = module_stub(name, LLMRequest=FakeLLM, ModelCandidateUnavailable=ModelCandidateUnavailable)
        name = "src.llm_models.model_client.base_client"
        sys.modules[name] = module_stub(name, APIResponse=SimpleNamespace)
        self.router_module = importlib.import_module("src.multimodal.router")
        self.Seg = Seg

    def make_router(self, profile, candidates=("local", "remote")):
        module = self.router_module
        self.local = SimpleNamespace(
            health=AsyncMock(return_value={
                "ready": True,
                "operations": [module.IMAGE_DESCRIBE_V1, module.AUDIO_TRANSCRIBE_V1],
                "models": {
                    module.IMAGE_DESCRIBE_V1: "local",
                    module.AUDIO_TRANSCRIBE_V1: "local",
                },
            }),
            perceive=AsyncMock(return_value=SimpleNamespace(text="local result")),
            tts_health=AsyncMock(),
            synthesize_tts=AsyncMock(),
            synthesize_tts_stream=AsyncMock(),
        )
        models = {
            name: SimpleNamespace(name=name, model_identifier=name, api_provider=name)
            for name in ("local", "remote")
        }
        providers = {
            "local": SimpleNamespace(base_url="http://127.0.0.1:9874/v1"),
            "remote": SimpleNamespace(base_url="https://provider.example/v1"),
        }
        self.remote_calls = {
            name: AsyncMock(return_value=SimpleNamespace(content="remote result"))
            for name in models
        }
        config = SimpleNamespace(
            model_task_config=SimpleNamespace(**{
                task: SimpleNamespace(model_list=list(candidates))
                for task in ("vlm", "vlm_fast", "video", "voice")
            }),
            get_model_info=models.__getitem__,
            get_provider=providers.__getitem__,
            remote_calls=self.remote_calls,
            attempt_failed=self.attempt_failed,
        )
        return module.CoreMultimodalRouter(profile=profile, local=self.local, model_config=config)

    def assert_no_local_perception(self):
        self.local.health.assert_not_awaited()
        self.local.perceive.assert_not_awaited()
        self.remote_calls["local"].assert_not_awaited()

    async def test_potato_remote_perception_by_task(self):
        for method, task in (
            ("describe_image", "vlm"),
            ("describe_emoji", "vlm"),
            ("describe_image_fast", "vlm_fast"),
            ("understand_video", "video"),
            ("transcribe", "voice"),
        ):
            with self.subTest(method=method):
                router = self.make_router("potato")
                result = await getattr(router, method)(MEDIA)
                self.assertFalse(result.degraded)
                self.assertEqual(result.provider, "remote")
                self.assertEqual(result.text, "remote result")
                self.assertEqual(result.attempted, ("local", "remote"))
                self.assertEqual(result.metadata, {"model": "remote", "task": task})
                self.remote_calls["remote"].assert_awaited_once()
                self.assert_no_local_perception()

    async def test_potato_remote_only(self):
        router = self.make_router("potato", ("remote",))
        result = await router.describe_image(MEDIA)
        self.assertEqual(result.attempted, ("remote",))
        self.assertFalse(result.degraded)
        self.remote_calls["remote"].assert_awaited_once()
        self.assert_no_local_perception()

    async def test_potato_local_only_degrades(self):
        router = self.make_router("potato", ("local",))
        with self.assertLogs("core.multimodal", "WARNING"):
            result = await router.describe_image(MEDIA)
        self.assertTrue(result.degraded)
        self.assertEqual(result.text, "[图片(解析失败)]")
        self.assertEqual(result.attempted, ("local",))
        self.remote_calls["remote"].assert_not_awaited()
        self.assert_no_local_perception()

    async def test_potato_unconfigured_or_failed_remote_degrades(self):
        for candidates in ((), ("remote",)):
            with self.subTest(candidates=candidates):
                router = self.make_router("potato", candidates)
                self.remote_calls["remote"].side_effect = self.attempt_failed("remote unavailable")
                with self.assertLogs("core.multimodal", "WARNING"):
                    result = await router.understand_video(MEDIA)
                self.assertTrue(result.degraded)
                self.assertEqual(result.text, "[视频(解析失败)]")
                self.assertEqual(result.attempted, candidates)
                self.assert_no_local_perception()

    async def test_lite_still_skips_local(self):
        router = self.make_router("lite")
        result = await router.describe_image(MEDIA)
        self.assertEqual(result.provider, "remote")
        self.assertFalse(result.degraded)
        self.remote_calls["remote"].assert_awaited_once()
        self.assert_no_local_perception()

    async def test_full_still_uses_local(self):
        router = self.make_router("full")
        result = await router.describe_image(MEDIA)
        self.assertEqual(result.provider, "local")
        self.assertEqual(result.text, "local result")
        self.assertEqual(result.attempted, ("local",))
        self.local.health.assert_awaited_once()
        self.local.perceive.assert_awaited_once()
        self.remote_calls["remote"].assert_not_awaited()

    async def test_full_still_falls_back_to_remote(self):
        router = self.make_router("full")
        self.local.health.return_value = {"ready": False}
        result = await router.describe_image(MEDIA)
        self.assertEqual(result.provider, "remote")
        self.assertEqual(result.attempted, ("local", "remote"))
        self.local.perceive.assert_not_awaited()
        self.remote_calls["remote"].assert_awaited_once()

    async def test_potato_health_tts_and_local_streaming_unchanged(self):
        router = self.make_router("potato")
        health = await router.health()
        self.assertTrue(health["ready"])
        self.assertFalse(health["perception"]["required"])
        self.assertFalse(health["tts"]["required"])
        self.local.tts_health.assert_not_awaited()

        tts = await router.synthesize_tts("hello", prepare_text=True)
        self.assertEqual(tts.text, "hello")
        self.assertEqual(tts.provider, "text-only")
        self.assertIsNone(tts.audio_base64)
        self.local.synthesize_tts.assert_not_awaited()
        with self.assertRaises(self.router_module.TTSStreamError):
            await anext(router.synthesize_tts_stream("hello"))
        self.local.synthesize_tts_stream.assert_not_awaited()

        segment = await router.materialize_reply(self.Seg(type="tts_text", data="hello"))
        self.assertEqual((segment.type, segment.data), ("text", "hello"))
        with self.assertRaises(self.router_module.AudioStreamError) as error:
            await router.start_audio_stream()
        self.assertEqual(str(error.exception), "local_asr_streaming_unavailable")
        self.assert_no_local_perception()


if __name__ == "__main__":
    unittest.main(verbosity=2)

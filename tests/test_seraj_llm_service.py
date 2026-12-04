"""
Unit tests for Seraj LLM Service (OpenRouter 27B+ integration).
"""

import unittest
from copy import deepcopy
from io import BytesIO
from unittest.mock import MagicMock, patch
from urllib.error import URLError

from seraj_llm_service import SerajLLMService


class TestSerajLLMService(unittest.TestCase):
    def setUp(self):
        self.service = SerajLLMService(api_key="sk-or-v1-testmockkey")

    @patch("llm_config_manager.check_local_health", return_value={"available": True})
    def test_is_configured(self, _mock_health):
        self.assertTrue(self.service.is_configured())
        with patch("llm_config_manager.check_local_health", return_value={"available": False}):
            with patch("llm_config_manager.load_llm_config", return_value={"mode": "auto", "cloud": {"api_key": ""}}):
                empty_service = SerajLLMService(api_key="")
                self.assertFalse(empty_service.is_configured())

    @patch("llm_config_manager.check_local_health", return_value={"available": True})
    @patch("seraj_llm_service.SerajLLMService._call_llm")
    def test_generate_grounded_response_success(self, mock_call, _mock_health):
        mock_call.return_value = "تستحق إجازة سنوية قدرها 21 يوماً وفق المادة 109."

        resp = self.service.generate_grounded_response(
            user_query="كم رصيد إجازاتي؟",
            user_name="خالد",
        )
        self.assertIsNotNone(resp)
        self.assertIn("المادة 109", resp)
        mock_call.assert_called_once()

    def test_generate_grounded_response_fallback_on_model_error(self):
        from llm_config_manager import DEFAULT_CONFIG

        config = deepcopy(DEFAULT_CONFIG)
        config.update(mode="auto", active_provider="cloud")
        config["cloud"].update(base_url="https://llm.invalid/v1", api_key="fixture-key")
        response = BytesIO('{"choices":[{"message":{"content":"رد بديل بنجاح"}}]}'.encode())
        with (
            patch("llm_config_manager.load_llm_config", return_value=config),
            patch("llm_config_manager.check_local_health", return_value={"available": True}),
            patch("llm_config_manager._provider_opener.open", side_effect=URLError("provider unavailable")) as cloud,
            patch("urllib.request.urlopen", return_value=response) as local,
        ):
            answer = self.service.generate_grounded_response(user_query="استفسار", user_name="سالم")

        self.assertEqual(answer, "رد بديل بنجاح")
        cloud.assert_called_once()
        local.assert_called_once()
        self.assertEqual([cloud.call_args.args[0].host, local.call_args.args[0].host], ["llm.invalid", "localhost:11434"])



if __name__ == "__main__":
    unittest.main()

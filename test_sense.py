import io
import json
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

from sense_filter import DEFAULT_MODEL, SenseFilter


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def reply(content):
    body = {"choices": [{"message": {"role": "assistant", "content": content}}]}
    return FakeResponse(json.dumps(body).encode("utf-8"))


class SenseFilterTests(unittest.IsolatedAsyncioTestCase):
    def test_disabled_without_key(self):
        with patch.dict("os.environ", {}, clear=True):
            sense = SenseFilter()
        self.assertFalse(sense.enabled)
        self.assertEqual(sense.model, DEFAULT_MODEL)

    def test_parse_answer(self):
        self.assertTrue(SenseFilter.parse_answer("Да."))
        self.assertTrue(SenseFilter.parse_answer("«да»"))
        self.assertTrue(SenseFilter.parse_answer("Yes"))
        self.assertFalse(SenseFilter.parse_answer("Нет, это дверная ручка"))
        self.assertIsNone(SenseFilter.parse_answer("Возможно"))
        self.assertIsNone(SenseFilter.parse_answer(None))

    async def test_request_shape_and_yes(self):
        sense = SenseFilter(api_key="secret-key", model="openai/gpt-4o-mini")
        with patch("urllib.request.urlopen", return_value=reply("да")) as urlopen:
            verdict, reason = await sense.check("ручка для письма", "ручк*", "Продам Parker")
        self.assertEqual((verdict, reason), (True, ""))
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://nano-gpt.com/api/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer secret-key")
        body = json.loads(request.data)
        self.assertEqual(body["model"], "openai/gpt-4o-mini")
        self.assertEqual(body["temperature"], 0)
        self.assertIn("Продам Parker", body["messages"][1]["content"])

    async def test_long_text_is_cut(self):
        sense = SenseFilter(api_key="k")
        content = sense.messages("смысл", "слово", "а" * 5000)[1]["content"]
        self.assertLess(len(content), 2300)

    async def test_http_errors_give_reasons_and_never_raise(self):
        sense = SenseFilter(api_key="k")
        for code, reason in ((401, "неверный ключ"), (402, "закончились деньги"), (500, "ошибкой 500")):
            error = urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(b"{}"))
            with patch("urllib.request.urlopen", side_effect=error):
                verdict, text = await sense.check("s", "t", "m")
            self.assertIsNone(verdict)
            self.assertIn(reason, text)
        self.assertEqual(sense.failed, 3)

    async def test_bad_json_and_unclear_answer(self):
        sense = SenseFilter(api_key="k")
        sense.post = MagicMock(return_value={"oops": 1})
        self.assertEqual(await sense.check("s", "t", "m"), (None, "непонятный ответ NanoGPT"))
        sense.post = MagicMock(return_value={"choices": [{"message": {"content": "не знаю"}}]})
        verdict, reason = await sense.check("s", "t", "m")
        self.assertIsNone(verdict)
        self.assertIn("не ответила", reason)


if __name__ == "__main__":
    unittest.main()

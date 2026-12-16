"""No audio service, user content or Telegram credentials required."""

import unittest

from voice_text import spoken_text


class VoiceTextTests(unittest.TestCase):
    def test_markdown_lists_links_and_numbers(self):
        source = (
            "## **Sales**\n\n- Revenue was [3.14 million](https://example.org/item).\n"
            "- The rate was ~~30%~~ **15%** in 2026.\n- Use `version 2`."
        )
        self.assertEqual(
            spoken_text(source, "en"),
            "Sales. Revenue was 3.14 million. The rate was 15% in 2026. Use version 2.",
        )

    def test_chinese_text_and_punctuation(self):
        text = "### 今日天气\n\n上海有**小雨**，气温为 16.5 度。详情见[天气预报](https://example.org)。"
        self.assertEqual(spoken_text(text, "zh"), "今日天气。上海有小雨，气温为 16.5 度。详情见天气预报。")

    def test_raw_links_and_footer(self):
        source = (
            "Ready by 14:30. (https://example.org/a?q=1) See the report.\n\n"
            "Tools called · web_search, fetch_page\n\nTool access unavailable for this service or model."
        )
        self.assertEqual(spoken_text(source, "en"), "Ready by 14:30. See the report.")
        self.assertEqual(
            spoken_text("结果见https://example.org/page。请查看附件。", "zh"), "结果见。请查看附件。"
        )
        self.assertNotIn("www.", spoken_text("Read www.example.org. Next step.", "en"))

    def test_code_and_table_omitted(self):
        text = (
            "The answer is 42.\n\n```python\nprint('hidden')\n```\n\n"
            "| X | Y |\n|---|---|\n| 100 | 900 |\n\nDone."
        )
        self.assertEqual(spoken_text(text, "en"), "The answer is 42. Done.")
        self.assertEqual(spoken_text("    print('hidden')", "en"), "See the text reply for details.")
        self.assertEqual(spoken_text("~~~bash\nls\n~~~", "zh"), "请查看文字回复。")

    def test_no_spoken_protocol(self):
        for marker in (
            "<｜DSML｜ calls>",
            "&lt; | DSML | invoke&gt;",
            "<tool_call>",
            "<untrusted_page_content>",
        ):
            with self.subTest(marker=marker):
                self.assertEqual(spoken_text("Ordinary opening. " + marker + "private", "en"), "")

    def test_sentence_limits(self):
        for language, sentence, maximum, suffix in (
            ("en", "Prices rose 3.14 percent this year. ", 600, "See the text reply for details."),
            ("zh", "今年价格上涨了3.14%。", 260, "请查看文字回复。"),
        ):
            with self.subTest(language=language):
                spoken = spoken_text(sentence * 150, language)
                self.assertLessEqual(len(spoken), maximum)
                self.assertTrue(spoken.endswith(suffix))
                self.assertEqual(spoken.removesuffix(suffix).replace(sentence, ""), "")

    def test_single_long_sentence(self):
        for text, language, limit in [("word " * 200, "en", 600), ("听我说" * 160, "zh", 260)]:
            result = spoken_text(text, language)
            self.assertLessEqual(len(result), limit)
            self.assertIn("…", result)

    def test_ordinary_short_numeric_answer(self):
        self.assertEqual(spoken_text("1024", "en"), "1024.")
        self.assertEqual(spoken_text("¥1,234.50", "zh"), "¥1,234.50。")
        self.assertEqual(spoken_text("", "en"), "")

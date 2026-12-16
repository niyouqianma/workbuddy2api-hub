"""模型目录「备注」列的数据源：/v1/models 条目带中英说明。

WorkBuddy 上游目录每个模型有 descriptionZh / descriptionEn 两句；网关原先只把
其中一句压进 description（英文优先），面板拿不到中文。这里钉住 model_entry()
新输出的 description_zh / description_en：有值才输出、去首尾空白、原 description
不变。
"""
import unittest

import wb_proxy


class ModelDescriptionFieldsTests(unittest.TestCase):
    def test_both_languages_are_exposed(self):
        entry = wb_proxy.model_entry("hy3-x", {
            "descriptionZh": "混元思考模型，具有增强的推理能力",
            "descriptionEn": "Hunyuan's thinking model with enhanced reasoning capabilities",
        }, "cn")
        self.assertEqual(entry["description_zh"], "混元思考模型，具有增强的推理能力")
        self.assertEqual(entry["description_en"],
                         "Hunyuan's thinking model with enhanced reasoning capabilities")
        # 老字段仍是英文优先，客户端照旧读它。
        self.assertEqual(entry["description"],
                         "Hunyuan's thinking model with enhanced reasoning capabilities")

    def test_missing_languages_are_not_emitted(self):
        entry = wb_proxy.model_entry("x", {}, "intl")
        self.assertNotIn("description_zh", entry)
        self.assertNotIn("description_en", entry)
        self.assertNotIn("description", entry)

    def test_blank_values_are_dropped(self):
        entry = wb_proxy.model_entry("x", {"descriptionZh": "  ",
                                           "descriptionEn": ""}, "intl")
        self.assertNotIn("description_zh", entry)
        self.assertNotIn("description_en", entry)

    def test_whitespace_is_trimmed(self):
        entry = wb_proxy.model_entry("x", {"descriptionZh": "  中文说明 \n",
                                           "descriptionEn": "\tEnglish copy "}, "intl")
        self.assertEqual(entry["description_zh"], "中文说明")
        self.assertEqual(entry["description_en"], "English copy")

    def test_only_one_language_is_emitted(self):
        entry = wb_proxy.model_entry("x", {"descriptionZh": "只有中文"}, "intl")
        self.assertEqual(entry["description_zh"], "只有中文")
        self.assertNotIn("description_en", entry)


if __name__ == "__main__":
    unittest.main()

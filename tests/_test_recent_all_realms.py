"""「最近请求」跨出口开关（recent_list_all_realms）回归测试。

验证默认关闭时默认出口仍是 CURRENT_REALM（老行为），打开后返回 None
（= 所有出口），以及设置读写与坏值处理。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_TMP = tempfile.mkdtemp(prefix="wb-recent-realms-")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "accounts")
os.environ["WB_PROXY_USAGE_DIR"] = _TMP
os.makedirs(os.environ["ACCOUNTS_DIR"], exist_ok=True)

import wb_proxy
import wb_settings


class RecentAllRealmsTests(unittest.TestCase):
    def setUp(self):
        wb_settings.set_recent_list_all_realms(os.environ["ACCOUNTS_DIR"], False)
        wb_proxy.CURRENT_REALM = "cn"

    def test_default_off_uses_current_realm(self):
        self.assertFalse(wb_settings.recent_list_all_realms(os.environ["ACCOUNTS_DIR"]))
        self.assertEqual(wb_proxy.recent_default_realm(), "cn")

    def test_enabled_returns_all(self):
        wb_settings.set_recent_list_all_realms(os.environ["ACCOUNTS_DIR"], True)
        self.assertIsNone(wb_proxy.recent_default_realm())

    def test_setter_coerces_truthiness(self):
        self.assertTrue(wb_settings.set_recent_list_all_realms(os.environ["ACCOUNTS_DIR"], 1))
        self.assertTrue(wb_settings.recent_list_all_realms(os.environ["ACCOUNTS_DIR"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)

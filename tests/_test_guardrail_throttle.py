# -*- coding: utf-8 -*-
"""保号护栏：请求体量告警 + 每 key/账号分钟节流（wb_guardrail.py）。

护栏默认全关（guardrail_enabled=false），开启后把超预算的请求挡在派发入口
（429 + Retry-After），不再经过任何账号。这里钉住：

  1. 默认配置：默认关、模式与各预算的默认值、settings 优先于环境变量、坏值回落；
  2. 估算口径：CJK 每字 1、其余 /3.6（与 estimate_tokens 同公式），递归含
     dict 键与列表；
  3. 窗口判定：key/账号的 rpm、tpm 超限触发、窗口滑走恢复、0 = 关闭该项；
  4. 单请求体量只告警不拦截；
  5. 入口闸 handle_gate：reject 拦截走 429（OpenAI 与 Anthropic 两种信封）、
     warn 放行、护栏自身出错一律放行；
  6. install() 包装：chat/messages 入口标记、超限在入口被挡（原函数不被触碰）、
     pick_for_session 按线程本地 pending 记账到实际账号。

Run with the current interpreter (python tests/run_all.py guardrail).
"""
import os
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_guardrail
import wb_settings


ENV_KEYS = sorted(wb_guardrail.ENV_MAP.values())


def clear_guardrail_env():
    saved = {}
    for name in ENV_KEYS:
        saved[name] = os.environ.pop(name, None)
    return saved


def restore_guardrail_env(saved):
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


class FakeApp(object):
    """handle_gate 需要的最小 app 面：key 归属、429 信封、错误记账。"""

    class RateLimited(object):
        def __init__(self, http_error=None, detail="", wait=60, message="",
                     reset_at=None, error_code=None):
            self.http_error = http_error
            self.detail = detail or ""
            self.wait = wait
            self.message = message
            self.reset_at = reset_at
            self.error_code = error_code

    def __init__(self):
        self.recorded = []

    def key_label(self, key_id):
        return {"tk": "key-name"}.get(key_id)

    def record_error(self, model, status, message, **kwargs):
        self.recorded.append((model, status, message))


class FakeHandler(object):
    headers = {}

    def __init__(self, key="tk"):
        self._k = key
        self.calls = []

    def _key_id(self):
        return self._k

    def _rate_limited(self, exc):
        self.calls.append(("openai", exc))
        return "blocked"

    def _anthropic_rate_limited(self, exc):
        self.calls.append(("anthropic", exc))
        return "anthropic-blocked"


class EstTokensTests(unittest.TestCase):
    def test_cjk_and_ascii_weighting(self):
        # 与 wb_classic_sse._estimate_local 同公式：CJK 每字 1、其余 /3.6。
        self.assertEqual(wb_guardrail.est_tokens({"a": "12345678"}), 3)
        self.assertEqual(wb_guardrail.est_tokens("abcd"), 1)
        self.assertEqual(wb_guardrail.est_tokens(None), 0)
        self.assertEqual(wb_guardrail.est_tokens("中" * 10), 11)
        # 字符/4 会把 400 个汉字估成 100；CJK 口径不再少算。
        self.assertGreaterEqual(wb_guardrail.est_tokens("中" * 400), 400)

    def test_counts_dict_keys_and_list_items(self):
        plain = wb_guardrail.est_tokens({"tools": []})
        with_tool = wb_guardrail.est_tokens({"tools": [{"name": "x"}]})
        self.assertGreater(with_tool, plain)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.saved = clear_guardrail_env()

    def tearDown(self):
        restore_guardrail_env(self.saved)

    def test_defaults(self):
        cfg = wb_guardrail.config(None)
        self.assertFalse(cfg["guardrail_enabled"])
        self.assertEqual(cfg["guardrail_mode"], "reject")
        self.assertEqual(cfg["guardrail_key_rpm"], 30)
        self.assertEqual(cfg["guardrail_key_tpm"], 2000000)
        self.assertEqual(cfg["guardrail_acct_rpm"], 20)
        self.assertEqual(cfg["guardrail_acct_tpm"], 1000000)
        self.assertEqual(cfg["guardrail_max_request_tokens"], 250000)

    def test_env_override_and_bad_values(self):
        os.environ["WB_GUARDRAIL_ENABLED"] = "1"
        os.environ["WB_GUARDRAIL_KEY_RPM"] = "5"
        cfg = wb_guardrail.config(None)
        self.assertTrue(cfg["guardrail_enabled"])
        self.assertEqual(cfg["guardrail_key_rpm"], 5)
        os.environ["WB_GUARDRAIL_KEY_RPM"] = "abc"
        os.environ["WB_GUARDRAIL_MODE"] = "bogus"
        cfg = wb_guardrail.config(None)
        self.assertEqual(cfg["guardrail_key_rpm"], 30)
        self.assertEqual(cfg["guardrail_mode"], "reject")

    def test_settings_win_over_env(self):
        tmp = tempfile.mkdtemp(prefix="wb-guardrail-")
        wb_settings.save(tmp, {"guardrail_key_rpm": 7})
        os.environ["WB_GUARDRAIL_KEY_RPM"] = "5"
        self.assertEqual(wb_guardrail.config(tmp)["guardrail_key_rpm"], 7)


class WindowTests(unittest.TestCase):
    def setUp(self):
        self.saved = clear_guardrail_env()
        self.now = [1000.0]
        self.logs = []

    def tearDown(self):
        restore_guardrail_env(self.saved)

    def engine(self):
        return wb_guardrail.Guardrail(
            accounts_dir=None,
            log=lambda m, level=None: self.logs.append(m),
            clock=lambda: self.now[0])

    def test_key_rpm_trip_and_slide(self):
        os.environ["WB_GUARDRAIL_ENABLED"] = "1"
        os.environ["WB_GUARDRAIL_KEY_RPM"] = "1"
        os.environ["WB_GUARDRAIL_KEY_TPM"] = "0"
        os.environ["WB_GUARDRAIL_MAX_REQUEST_TOKENS"] = "0"
        eng = self.engine()
        self.assertEqual(eng.observe(key="k1", account_uid=None, est=10), (None, None))
        size, rate = eng.observe(key="k1", account_uid=None, est=10)
        self.assertEqual(rate.kind, "key_rpm")
        self.now[0] += 61.0
        self.assertEqual(eng.observe(key="k1", account_uid=None, est=10), (None, None))

    def test_key_tpm_trip(self):
        os.environ["WB_GUARDRAIL_ENABLED"] = "1"
        os.environ["WB_GUARDRAIL_KEY_TPM"] = "100"
        eng = self.engine()
        size, rate = eng.observe(key="k2", account_uid=None, est=200)
        self.assertEqual(rate.kind, "key_tpm")

    def test_account_rpm_and_tpm_trip(self):
        os.environ["WB_GUARDRAIL_ENABLED"] = "1"
        os.environ["WB_GUARDRAIL_KEY_RPM"] = "0"
        os.environ["WB_GUARDRAIL_KEY_TPM"] = "0"
        os.environ["WB_GUARDRAIL_ACCT_RPM"] = "1"
        os.environ["WB_GUARDRAIL_ACCT_TPM"] = "0"
        os.environ["WB_GUARDRAIL_MAX_REQUEST_TOKENS"] = "0"
        eng = self.engine()
        eng.charge_account("u1", 1)
        eng.charge_account("u1", 1)
        size, rate = eng.observe(key="k3", account_uid="u1", est=1)
        self.assertEqual(rate.kind, "acct_rpm")

        os.environ["WB_GUARDRAIL_ACCT_RPM"] = "0"
        os.environ["WB_GUARDRAIL_ACCT_TPM"] = "100"
        eng2 = self.engine()
        for _ in range(3):
            eng2.charge_account("u2", 50)
        size, rate = eng2.observe(key="k4", account_uid="u2", est=1)
        self.assertEqual(rate.kind, "acct_tpm")
        self.assertIsNone(size)

    def test_size_warn_never_blocks(self):
        os.environ["WB_GUARDRAIL_ENABLED"] = "1"
        os.environ["WB_GUARDRAIL_MAX_REQUEST_TOKENS"] = "10"
        os.environ["WB_GUARDRAIL_KEY_RPM"] = "0"
        os.environ["WB_GUARDRAIL_KEY_TPM"] = "0"
        eng = self.engine()
        size, rate = eng.observe(key="k5", account_uid=None, est=100)
        self.assertEqual(size.kind, "request_size")
        self.assertIsNone(rate)

    def test_off_modes_pass_everything(self):
        os.environ["WB_GUARDRAIL_ENABLED"] = "1"
        os.environ["WB_GUARDRAIL_MODE"] = "off"
        eng = self.engine()
        self.assertEqual(eng.observe(key="k6", account_uid=None, est=10 ** 6), (None, None))
        self.assertEqual(eng.mode(), "off")
        os.environ["WB_GUARDRAIL_MODE"] = "reject"
        os.environ["WB_GUARDRAIL_ENABLED"] = "0"
        self.assertEqual(eng.observe(key="k6", account_uid=None, est=10 ** 6), (None, None))

    def test_pending_is_one_shot_and_expires(self):
        eng = self.engine()
        eng.begin(5)
        self.assertEqual(eng.take_pending(), 5)
        self.assertIsNone(eng.take_pending())
        eng.begin(7)
        self.now[0] += 200.0
        self.assertIsNone(eng.take_pending())

    def test_log_cooldown(self):
        os.environ["WB_GUARDRAIL_ENABLED"] = "1"
        os.environ["WB_GUARDRAIL_KEY_RPM"] = "0"
        os.environ["WB_GUARDRAIL_KEY_TPM"] = "1"
        os.environ["WB_GUARDRAIL_MAX_REQUEST_TOKENS"] = "0"
        eng = self.engine()
        for _ in range(5):
            eng.observe(key="k8", account_uid=None, est=100)
        self.assertEqual(len(self.logs), 1)


class GateTests(unittest.TestCase):
    def setUp(self):
        self.saved = clear_guardrail_env()
        self.now = [1000.0]
        self.app = FakeApp()
        self.big = {"model": "m",
                    "messages": [{"role": "user", "content": "x" * 400}]}

    def tearDown(self):
        restore_guardrail_env(self.saved)

    def engine(self):
        return wb_guardrail.Guardrail(
            accounts_dir=None, log=None, clock=lambda: self.now[0])

    def test_reject_returns_429(self):
        os.environ["WB_GUARDRAIL_ENABLED"] = "1"
        os.environ["WB_GUARDRAIL_KEY_TPM"] = "1"
        handler = FakeHandler()
        out = wb_guardrail.handle_gate(self.engine(), handler, self.big, self.app)
        self.assertEqual(out, "blocked")
        self.assertEqual(handler.calls[0][0], "openai")
        exc = handler.calls[0][1]
        self.assertTrue(exc.message.startswith("guardrail:"))
        self.assertEqual(exc.error_code, "guardrail")
        self.assertEqual(exc.wait, 30)
        self.assertEqual(self.app.recorded[0][1], 429)

    def test_warn_mode_passes(self):
        os.environ["WB_GUARDRAIL_ENABLED"] = "1"
        os.environ["WB_GUARDRAIL_KEY_TPM"] = "1"
        os.environ["WB_GUARDRAIL_MODE"] = "warn"
        handler = FakeHandler()
        out = wb_guardrail.handle_gate(self.engine(), handler, self.big, self.app)
        self.assertIsNone(out)
        self.assertEqual(handler.calls, [])

    def test_anthropic_envelope(self):
        os.environ["WB_GUARDRAIL_ENABLED"] = "1"
        os.environ["WB_GUARDRAIL_KEY_TPM"] = "1"
        handler = FakeHandler()
        out = wb_guardrail.handle_gate(self.engine(), handler, self.big, self.app,
                                       anthropic=True)
        self.assertEqual(out, "anthropic-blocked")
        self.assertEqual(handler.calls[0][0], "anthropic")

    def test_gate_failures_pass_through(self):
        os.environ["WB_GUARDRAIL_ENABLED"] = "1"
        os.environ["WB_GUARDRAIL_KEY_TPM"] = "1"

        class Boom(object):
            headers = {}

            def _key_id(self):
                raise RuntimeError("boom")

        self.assertIsNone(
            wb_guardrail.handle_gate(self.engine(), Boom(), self.big, self.app))


class InstallTests(unittest.TestCase):
    """install() 包装：注入假的 wb_classic_chat / wb_classic_messages_http /
    wb_accounts 模块，钉住包装标记与「超限在入口被挡、原函数不被触碰」。"""

    def setUp(self):
        self.saved = clear_guardrail_env()
        self._sys_saved = {}
        for name in ("wb_accounts", "wb_classic_chat", "wb_classic_messages_http"):
            self._sys_saved[name] = sys.modules.get(name)

    def tearDown(self):
        restore_guardrail_env(self.saved)
        for name, mod in self._sys_saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod

    @staticmethod
    def fake_modules(touched):
        chat = types.ModuleType("wb_classic_chat")

        class ChatRoutes(object):
            def _dispatch_chat_post(self, path, payload):
                touched.append("chat-orig")
                return "orig-chat"

        chat.ChatRoutes = ChatRoutes

        messages = types.ModuleType("wb_classic_messages_http")

        class MessagesRoutes(object):
            def _handle_messages(self, payload):
                touched.append("messages-orig")
                return "orig-messages"

        messages.MessagesRoutes = MessagesRoutes

        accounts = types.ModuleType("wb_accounts")

        class Account(object):
            uid = "acct-1"

        class AccountPool(object):
            def pick_for_session(self, *args, **kwargs):
                touched.append("pick")
                return Account()

        accounts.AccountPool = AccountPool
        return chat, messages, accounts

    def test_install_wraps_and_blocks_at_entry(self):
        touched = []
        chat, messages, accounts = self.fake_modules(touched)
        sys.modules["wb_classic_chat"] = chat
        sys.modules["wb_classic_messages_http"] = messages
        sys.modules["wb_accounts"] = accounts

        app = FakeApp()
        app.ACCOUNTS_DIR = None
        app.log = lambda *a, **k: None
        os.environ["WB_GUARDRAIL_ENABLED"] = "1"
        os.environ["WB_GUARDRAIL_KEY_TPM"] = "1"

        wb_guardrail.install(app)
        self.assertTrue(hasattr(app, "_guardrail"))
        self.assertTrue(getattr(chat.ChatRoutes._dispatch_chat_post,
                                "_wb_guardrail_wrapped", False))
        self.assertTrue(getattr(messages.MessagesRoutes._handle_messages,
                                "_wb_guardrail_wrapped", False))
        self.assertTrue(getattr(accounts.AccountPool.pick_for_session,
                                "_wb_guardrail_wrapped", False))

        handler = chat.ChatRoutes()
        handler._key_id = lambda: "tk"
        handler.headers = {}
        handler._rate_limited = lambda exc: "blocked"
        big = {"model": "m", "messages": [{"role": "user", "content": "x" * 400}]}
        self.assertEqual(handler._dispatch_chat_post("/v1/chat/completions", big),
                         "blocked")
        self.assertEqual(touched, [])

        wrapped = chat.ChatRoutes._dispatch_chat_post
        wb_guardrail.install(app)  # 幂等：不重复包装
        self.assertIs(chat.ChatRoutes._dispatch_chat_post, wrapped)

    def test_pick_wrap_charges_account(self):
        touched = []
        chat, messages, accounts = self.fake_modules(touched)
        sys.modules["wb_classic_chat"] = chat
        sys.modules["wb_classic_messages_http"] = messages
        sys.modules["wb_accounts"] = accounts

        app = FakeApp()
        app.ACCOUNTS_DIR = None
        app.log = lambda *a, **k: None
        os.environ["WB_GUARDRAIL_ENABLED"] = "1"
        os.environ["WB_GUARDRAIL_ACCT_RPM"] = "1"
        os.environ["WB_GUARDRAIL_ACCT_TPM"] = "0"
        wb_guardrail.install(app)

        engine = app._guardrail
        engine.begin(5)
        pool = accounts.AccountPool()
        account = pool.pick_for_session()
        self.assertEqual(account.uid, "acct-1")
        self.assertEqual(touched, ["pick"])
        self.assertIsNone(engine.take_pending())
        count, tokens = engine._window("acct:acct-1").sums(engine.clock(), 60)
        self.assertEqual((count, tokens), (1, 5))


if __name__ == "__main__":
    unittest.main()

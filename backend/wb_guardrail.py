# -*- coding: utf-8 -*-
"""保号护栏（默认关）：请求体量告警 + 每 key / 每账号分钟节流。

为什么需要
----------
上游按【请求体量 × 节奏】做风控：失控的 agent 循环每几秒重发一次全量历史，
单请求从几万 token 一路涨到几十万、请求体上 MB，短时间烧掉巨量配额；被这种
流量承载的账号会在服务中被批量吊销 refresh token（12153 invalid_grant）。
报头对齐、会话绑定都拦不住这种形态——需要在请求碰账号之前，按体量和节奏
上闸。护栏把超预算的请求挡在入口（429 + Retry-After），不再经过任何账号。

规则（全部可调，见 DEFAULTS）
-----------------------------
  * 单请求估算 token 超过 guardrail_max_request_tokens：只记警告，**不拦截**
    （正常的大上下文任务也会长；告警用于观察流量形态）；
  * 同一 API key 或同一账号在 guardrail_window_secs 秒窗口内的请求数 / 估算
    token 数超预算：guardrail_mode=reject 时回 429 + Retry-After，warn 时只
    记警告；
  * 估算口径：CJK 每字 1 token、其余字符 /3.6（与 wb_classic_sse 的
    estimate_tokens 同公式；递归含 dict 键与工具定义——大量工具定义本身就是
    请求体量的大头）。

开关与配置
----------
**默认全关**（guardrail_enabled=false，老安装行为完全不变）。开启方式：

    settings.json -> {"guardrail_enabled": true}
    或环境变量 WB_GUARDRAIL_ENABLED=1

阈值走 settings.json 的 guardrail_* 键 + WB_GUARDRAIL_* 环境变量（settings
优先），0 = 关闭该项检查。违规日志关键字 "guardrail:"（同 scope 带
guardrail_log_cooldown 秒限频，防刷屏）。

布线
----
wb_proxy.py 在模块就绪前调用 ``install(_management_runtime)``：

  * chat / responses / messages 三个入口共用 handle_gate（引擎按 key 记账，
    会话已绑定账号时按账号判定）；
  * AccountPool.pick_for_session 包装把实际接单账号记账进 per-account 窗口
    （估算 token 经线程本地 pending 传递，一请求只记一次）。

护栏自身绝不抛异常：出错一律放行，不能反过来把网关打挂。
"""

import os
import re
import threading
import time
from collections import deque

import wb_settings


MODE_OFF = "off"
MODE_WARN = "warn"
MODE_REJECT = "reject"

#: 单请求体量告警阈值（估算 token）。0 = 关闭。
DEFAULT_MAX_REQUEST_TOKENS = 250000
#: 每 API key 每窗口请求数预算。0 = 关闭。
DEFAULT_KEY_RPM = 30
#: 每 API key 每窗口估算 token 预算。0 = 关闭。
DEFAULT_KEY_TPM = 2000000
#: 每账号每窗口请求数预算。0 = 关闭。
DEFAULT_ACCT_RPM = 20
#: 每账号每窗口估算 token 预算。0 = 关闭。
DEFAULT_ACCT_TPM = 1000000
DEFAULT_WINDOW_SECS = 60
DEFAULT_RETRY_AFTER = 30
#: 同一 (kind, scope) 两条告警日志之间的最短间隔。
DEFAULT_LOG_COOLDOWN = 30

DEFAULTS = {
    # 默认关：开启后才改变派发行为（超预算 429），老安装保持原样。
    "guardrail_enabled": False,
    "guardrail_mode": MODE_REJECT,
    "guardrail_window_secs": DEFAULT_WINDOW_SECS,
    "guardrail_retry_after": DEFAULT_RETRY_AFTER,
    "guardrail_max_request_tokens": DEFAULT_MAX_REQUEST_TOKENS,
    "guardrail_key_rpm": DEFAULT_KEY_RPM,
    "guardrail_key_tpm": DEFAULT_KEY_TPM,
    "guardrail_acct_rpm": DEFAULT_ACCT_RPM,
    "guardrail_acct_tpm": DEFAULT_ACCT_TPM,
    "guardrail_log_cooldown": DEFAULT_LOG_COOLDOWN,
}

ENV_MAP = {
    "guardrail_enabled": "WB_GUARDRAIL_ENABLED",
    "guardrail_mode": "WB_GUARDRAIL_MODE",
    "guardrail_window_secs": "WB_GUARDRAIL_WINDOW_SECS",
    "guardrail_retry_after": "WB_GUARDRAIL_RETRY_AFTER",
    "guardrail_max_request_tokens": "WB_GUARDRAIL_MAX_REQUEST_TOKENS",
    "guardrail_key_rpm": "WB_GUARDRAIL_KEY_RPM",
    "guardrail_key_tpm": "WB_GUARDRAIL_KEY_TPM",
    "guardrail_acct_rpm": "WB_GUARDRAIL_ACCT_RPM",
    "guardrail_acct_tpm": "WB_GUARDRAIL_ACCT_TPM",
    "guardrail_log_cooldown": "WB_GUARDRAIL_LOG_COOLDOWN",
}

_MARK = "_wb_guardrail_wrapped"
_MAX_SCOPE_KEYS = 512
_PENDING_MAX_AGE = 120


def _coerce(key, raw, default):
    if raw is None or raw == "":
        return default
    if key == "guardrail_mode":
        mode = str(raw).strip().lower()
        return mode if mode in (MODE_OFF, MODE_WARN, MODE_REJECT) else default
    if key == "guardrail_enabled":
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() not in ("0", "false", "no", "off")
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


def config(accounts_dir):
    """生效配置：settings.json 键优先，其次环境变量，最后默认值。"""
    data = {}
    if accounts_dir:
        try:
            data = wb_settings.load(accounts_dir) or {}
        except Exception:
            data = {}
    cfg = {}
    for key, default in DEFAULTS.items():
        raw = data.get(key)
        if raw is None:
            raw = os.environ.get(ENV_MAP.get(key, ""), None)
        cfg[key] = _coerce(key, raw, default)
    return cfg


# 与 wb_classic_sse.app.CJK_RE 同口径：估 token 时 CJK 每字 1、其余 /3.6。
_CJK_RE = re.compile(u"[一-鿿㐀-䶿]")


def _str_tokens(text):
    """与 wb_classic_sse._estimate_local 同公式的单串估算。"""
    if not text:
        return 0
    cjk = len(text) - len(_CJK_RE.sub("", text))
    other = len(text) - cjk
    return cjk + max(1, int(other / 3.6))


def _text_tokens(obj):
    """递归估算 token（含 dict 键）：工具定义也是请求体量的一部分。"""
    if obj is None:
        return 0
    if isinstance(obj, str):
        return _str_tokens(obj)
    if isinstance(obj, dict):
        total = 0
        for key, value in obj.items():
            total += _text_tokens(key) + _text_tokens(value)
        return total
    if isinstance(obj, (list, tuple)):
        return sum(_text_tokens(item) for item in obj)
    return 0


def est_tokens(payload):
    """估算 token 数：CJK 每字 1、其余字符 /3.6（与 estimate_tokens 同公式）。

    字符/4 对中文为主的请求会少算 2 倍以上（实测真实 in=18 万 token 的请求
    只估出 7~12 万），预算窗口因此永远差一点不到线；CJK 口径与上游
    wb_classic_sse._estimate_local 一致，对中英混合略偏保守（宁可早拦）。
    """
    return max(0, int(_text_tokens(payload)))


class Violation(object):
    __slots__ = ("kind", "scope", "message", "wait")

    def __init__(self, kind, scope, message, wait):
        self.kind = kind
        self.scope = scope
        self.message = message
        self.wait = wait

    def __repr__(self):  # pragma: no cover - debug aid
        return "Violation(%s, %s)" % (self.kind, self.scope)


class _Window(object):
    __slots__ = ("entries",)

    def __init__(self):
        self.entries = deque()

    def add(self, now, est):
        self.entries.append((now, est))

    def sums(self, now, window):
        cutoff = now - window
        entries = self.entries
        while entries and entries[0][0] <= cutoff:
            entries.popleft()
        return len(entries), sum(est for _, est in entries)


class Guardrail(object):
    """滑动窗口计量 + 违规判定。线程安全；配置每次现读（settings.load 有缓存）。"""

    def __init__(self, accounts_dir=None, log=None, clock=time.time):
        # accounts_dir 可以是字符串或无参可调用（后者总是读取当前的
        # ACCOUNTS_DIR，主程序解析完命令行后无需重建引擎）。
        self._accounts_dir = accounts_dir
        self._log = log
        self._clock = clock
        self._windows = {}
        self._lock = threading.Lock()
        self._last_log = {}
        self._tls = threading.local()

    # ---- 配置 ----

    def cfg(self):
        directory = self._accounts_dir
        if callable(directory):
            try:
                directory = directory()
            except Exception:
                directory = None
        return config(directory)

    def mode(self):
        cfg = self.cfg()
        if not cfg["guardrail_enabled"]:
            return MODE_OFF
        return cfg["guardrail_mode"]

    def clock(self):
        return self._clock()

    # ---- 计量 ----

    def _window(self, scope):
        win = self._windows.get(scope)
        if win is None:
            win = _Window()
            self._windows[scope] = win
        return win

    def _prune_locked(self, now, window):
        if len(self._windows) <= _MAX_SCOPE_KEYS:
            return
        for scope in list(self._windows):
            win = self._windows[scope]
            win.sums(now, window)  # 顺手清掉过期条目
            if not win.entries:
                del self._windows[scope]

    def begin(self, est):
        """请求入口登记估算 token，供 pick_for_session 包装记账到实际账号。"""
        self._tls.pending = (self._clock(), est)

    def take_pending(self, max_age=_PENDING_MAX_AGE):
        """取走本线程未记账的估算值（一请求只记一次）。"""
        item = getattr(self._tls, "pending", None)
        self._tls.pending = None
        if not item:
            return None
        ts, est = item
        if self._clock() - ts > max_age:
            return None
        return est

    def charge_account(self, uid, est):
        """把一次已派发请求记到账号窗口（实际接单的账号）。"""
        cfg = self.cfg()
        if not cfg["guardrail_enabled"] or cfg["guardrail_mode"] == MODE_OFF:
            return
        if not uid:
            return
        now = self._clock()
        window = cfg["guardrail_window_secs"]
        with self._lock:
            self._window("acct:%s" % uid).add(now, est)
            self._prune_locked(now, window)

    def observe(self, key, account_uid, est):
        """记账一次请求并判定违规。返回 (size_warn, rate_violation)。

        * size_warn：单请求体量超阈值，永远只告警不拦截；
        * rate_violation：key/账号窗口超预算；reject 模式下由调用方回 429。
        """
        cfg = self.cfg()
        if not cfg["guardrail_enabled"] or cfg["guardrail_mode"] == MODE_OFF:
            return None, None
        now = self._clock()
        window = cfg["guardrail_window_secs"]
        key_scope = "key:%s" % (key or "-")
        with self._lock:
            self._window(key_scope).add(now, est)
            key_count, key_tokens = self._window(key_scope).sums(now, window)
            acct_count = acct_tokens = 0
            acct_scope = None
            if account_uid:
                acct_scope = "acct:%s" % account_uid
                acct_count, acct_tokens = self._window(acct_scope).sums(now, window)
            self._prune_locked(now, window)

        size = None
        if cfg["guardrail_max_request_tokens"] and est > cfg["guardrail_max_request_tokens"]:
            size = Violation(
                "request_size", key_scope,
                "guardrail: oversized request key=%s est_tokens=%d > %d - passed "
                "through, but sustained shapes this large are what gets accounts "
                "revoked upstream"
                % (key or "-", est, cfg["guardrail_max_request_tokens"]),
                cfg["guardrail_retry_after"])

        rate = None
        if acct_scope and cfg["guardrail_acct_rpm"] and acct_count > cfg["guardrail_acct_rpm"]:
            rate = Violation(
                "acct_rpm", acct_scope,
                "guardrail: account %s served %d requests in the last %ds "
                "(budget %d/min) - this traffic shape is what gets accounts "
                "revoked upstream; retry in %ds"
                % (account_uid, acct_count, window, cfg["guardrail_acct_rpm"],
                   cfg["guardrail_retry_after"]),
                cfg["guardrail_retry_after"])
        elif acct_scope and cfg["guardrail_acct_tpm"] and acct_tokens > cfg["guardrail_acct_tpm"]:
            rate = Violation(
                "acct_tpm", acct_scope,
                "guardrail: account %s served ~%d est tokens in the last %ds "
                "(budget %d/min) - this traffic shape is what gets accounts "
                "revoked upstream; retry in %ds"
                % (account_uid, acct_tokens, window, cfg["guardrail_acct_tpm"],
                   cfg["guardrail_retry_after"]),
                cfg["guardrail_retry_after"])
        elif cfg["guardrail_key_rpm"] and key_count > cfg["guardrail_key_rpm"]:
            rate = Violation(
                "key_rpm", key_scope,
                "guardrail: key %s sent %d requests in the last %ds "
                "(budget %d/min) - runaway agent loops in this shape burn "
                "accounts; retry in %ds"
                % (key or "-", key_count, window, cfg["guardrail_key_rpm"],
                   cfg["guardrail_retry_after"]),
                cfg["guardrail_retry_after"])
        elif cfg["guardrail_key_tpm"] and key_tokens > cfg["guardrail_key_tpm"]:
            rate = Violation(
                "key_tpm", key_scope,
                "guardrail: key %s sent ~%d est tokens in the last %ds "
                "(budget %d/min) - runaway agent loops in this shape burn "
                "accounts; retry in %ds"
                % (key or "-", key_tokens, window, cfg["guardrail_key_tpm"],
                   cfg["guardrail_retry_after"]),
                cfg["guardrail_retry_after"])

        for violation in (size, rate):
            if violation is not None:
                self._log_violation(violation, cfg)
        return size, rate

    def _log_violation(self, violation, cfg):
        if self._log is None:
            return
        key = (violation.kind, violation.scope)
        now = self._clock()
        with self._lock:
            last = self._last_log.get(key)
            if last is not None and now - last < cfg["guardrail_log_cooldown"]:
                return
            self._last_log[key] = now
        try:
            self._log(violation.message, level="WARN")
        except TypeError:
            try:
                self._log(violation.message)
            except Exception:
                pass
        except Exception:
            pass


def handle_gate(engine, handler, payload, app, anthropic=False):
    """chat / responses / messages 共用的入口闸。放行返回 None；拦截返回
    handler 已发出的 429 应答（由调用方直接 return）。

    护栏自身绝不抛异常：出错一律放行，不能反过来把网关打挂。
    """
    try:
        est = est_tokens(payload)
        key_id = None
        try:
            key_id = handler._key_id()
        except Exception:
            key_id = None
        key = "-"
        try:
            key = app.key_label(key_id) or key_id or "-"
        except Exception:
            key = str(key_id or "-")
        session_key = None
        extract = getattr(app, "extract_session_key", None)
        if extract is not None:
            try:
                session_key = extract(handler.headers, payload)
            except Exception:
                session_key = None
        bound = None
        pool = getattr(app, "POOL", None)
        if session_key and pool is not None:
            try:
                bound = pool.affinity.get(session_key)
            except Exception:
                bound = None
        engine.begin(est)
        _size, rate = engine.observe(key=key, account_uid=bound, est=est)
        if rate is None:
            return None
        if engine.mode() != MODE_REJECT:
            return None
        try:
            app.record_error((payload or {}).get("model") or "unknown", 429,
                             rate.message[:200],
                             stream=(payload or {}).get("stream"), key=key_id)
        except Exception:
            pass
        exc = app.RateLimited(None, rate.message, wait=rate.wait,
                              message=rate.message,
                              reset_at=engine.clock() + rate.wait,
                              error_code="guardrail")
        if anthropic:
            return handler._anthropic_rate_limited(exc)
        return handler._rate_limited(exc)
    except Exception:
        return None


def install(app):
    """把护栏挂到派发入口与选号上（幂等；目标缺失时跳过对应包装）。

    由 wb_proxy.py 在模块就绪前调用一次。chat / responses 入口是
    ChatRoutes._dispatch_chat_post（responses 在其中翻译成 chat 上游），
    Anthropic 入口是 MessagesRoutes._handle_messages，两者共用 handle_gate；
    AccountPool.pick_for_session 包装经线程本地 pending 把估算 token 记账到
    实际接单的账号。
    """
    engine = Guardrail(accounts_dir=lambda: getattr(app, "ACCOUNTS_DIR", None),
                       log=app.log)
    app._guardrail = engine

    import wb_accounts
    import wb_classic_chat
    import wb_classic_messages_http

    def _make_guard(orig, anthropic):
        def guarded(self, *args, **kwargs):
            payload = args[-1] if args else kwargs.get("payload")
            blocked = handle_gate(engine, self, payload, app,
                                  anthropic=anthropic)
            if blocked is not None:
                return blocked
            return orig(self, *args, **kwargs)

        guarded._wb_orig = orig
        setattr(guarded, _MARK, True)
        return guarded

    targets = (
        (wb_classic_chat.ChatRoutes, "_dispatch_chat_post", False),
        (wb_classic_messages_http.MessagesRoutes, "_handle_messages", True),
    )
    for cls, name, anthropic in targets:
        orig = getattr(cls, name, None)
        if orig is None or getattr(orig, _MARK, False):
            continue
        setattr(cls, name, _make_guard(orig, anthropic))

    orig_pick = getattr(wb_accounts.AccountPool, "pick_for_session", None)
    if orig_pick is not None and not getattr(orig_pick, _MARK, False):
        def pick_guarded(self, *args, **kwargs):
            account = orig_pick(self, *args, **kwargs)
            uid = getattr(account, "uid", None)
            if uid:
                est = engine.take_pending()
                if est is not None:
                    engine.charge_account(uid, est)
            return account

        pick_guarded._wb_orig = orig_pick
        setattr(pick_guarded, _MARK, True)
        wb_accounts.AccountPool.pick_for_session = pick_guarded

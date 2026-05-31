import atexit
import json
import os
import time
import datetime
import pathlib
import re
from itertools import cycle
from typing import Dict, List, Optional
from urllib.parse import urlparse
from scrapy import signals
from twisted.internet import defer, reactor

class AccountState:
    def __init__(self, account: str, cookie: str):
        self.account = account
        self.cookie = cookie
        self.fail_streak = 0
        self.cooldown_until = 0
        self.cooldown_times = 0
        self.status = 'active'  # active / cooldown / dead
        self.assigned_proxy = None
        self.proxy_assigned_at = 0
        self.xsrf_token = self._extract_xsrf(cookie)

    def is_available(self) -> bool:
        if self.status == 'dead':
            return False
        if self.status == 'cooldown' and time.time() < self.cooldown_until:
            return False
        if self.status == 'cooldown' and time.time() >= self.cooldown_until:
            # 恢复
            self.status = 'active'
            self.fail_streak = 0
        return self.status == 'active'

    def mark_failure(self, spider_logger):
        self.fail_streak += 1
        if self.fail_streak > 10:
            self.cooldown_times += 1
            self.fail_streak = 0
            if self.cooldown_times >= 3:
                self.status = 'dead'
                spider_logger.warning(f"[CookiePool] 账号 {self.account} 连续失败 3 轮，永久下线")
            else:
                self.status = 'cooldown'
                self.cooldown_until = time.time() + 5 * 60
                spider_logger.warning(
                    f"[CookiePool] 账号 {self.account} 连续 401/403 超过 10 次，进入冷却 {self.cooldown_times}/3，5 分钟后再试"
                )

    def mark_success(self):
        self.fail_streak = 0

    @staticmethod
    def _extract_xsrf(cookie: str) -> Optional[str]:
        for part in cookie.split(';'):
            part = part.strip()
            if part.startswith('XSRF-TOKEN='):
                return part.split('=', 1)[1]
        return None


class ProxyConfig:
    def __init__(self, config: Dict):
        self.api_url = config.get('api_url')
        self.rotate_interval = int(config.get('rotate_interval_seconds', 180))
        self.proxy_list = []

        # 支持隧道代理/固定代理格式
        # 拆开存储，便于后续按账号生成不同通道URL
        self._tunnel_scheme = None
        self._tunnel_host = None
        self._tunnel_port = None
        self._tunnel_user = None
        self._tunnel_pwd = None
        self.is_tunnel = False

        if config.get('host') and config.get('port'):
            self._tunnel_scheme = config.get('scheme', 'http')
            self._tunnel_host = config.get('host')
            self._tunnel_port = config.get('port')
            self._tunnel_user = config.get('username')
            self._tunnel_pwd = config.get('password')
            self.is_tunnel = True

    def get_tunnel_proxy_for_account(self, account_index: int) -> Optional[str]:
        """
        隧道代理多通道支持：为每个账号生成独立通道URL。
        根据快代理文档，在 password 后追加 :{通道号} 可锁定到固定通道，
        不同通道号对应不同的出口代理IP，避免所有账号共用同一IP。
        通道号使用账号序号（1-based），系统会均匀分配到各通道。
        """
        if not self.is_tunnel:
            return None
        channel = account_index + 1  # 1-based 通道号
        if self._tunnel_user and self._tunnel_pwd:
            pwd_with_channel = f"{self._tunnel_pwd}:{channel}"
            return f"{self._tunnel_scheme}://{self._tunnel_user}:{pwd_with_channel}@{self._tunnel_host}:{self._tunnel_port}"
        return f"{self._tunnel_scheme}://{self._tunnel_host}:{self._tunnel_port}"

    def get_proxy(self) -> Optional[str]:
        # 对隧道代理：返回不带通道号的默认URL（向后兼容，实际应优先用 get_tunnel_proxy_for_account）
        if self.is_tunnel:
            if self._tunnel_user and self._tunnel_pwd:
                return f"{self._tunnel_scheme}://{self._tunnel_user}:{self._tunnel_pwd}@{self._tunnel_host}:{self._tunnel_port}"
            return f"{self._tunnel_scheme}://{self._tunnel_host}:{self._tunnel_port}"

        if not self.api_url:
            return None
        if not self.proxy_list:
            self._fetch_proxies()
        if self.proxy_list:
            return self.proxy_list.pop(0)
        return None

    def _fetch_proxies(self):
        import urllib.request
        try:
            req = urllib.request.Request(self.api_url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=10) as response:
                if response.status == 200:
                    text = response.read().decode('utf-8').strip()
                    # 过滤快代理可能报错的情况（例如白名单未加的话会返回含有 ERROR 的文本）
                    if text and 'ERROR' not in text and '{"code' not in text:
                        for ip in text.replace('\r', '').split('\n'):
                            ip = ip.strip()
                            if ip:
                                self.proxy_list.append(f"http://{ip}")
        except Exception:
            pass


class AccountSessionMiddleware:
    """
    负责：
    - 轮询 Cookie 池并绑定代理
    - 按账号绑定代理，超过 rotate_interval_seconds 重新分配
    - 401/403 失败策略：>10 连续 -> 冷却 5 分钟，重复 3 轮后永久下线
    - 记录日志：冷却事件、代理分配、请求计数
    """

    cookies_path = os.path.join(os.path.dirname(__file__), 'cookies.json')
    proxy_config_path = os.path.join(os.path.dirname(__file__), 'proxy_config.json')

    def __init__(self):
        self.accounts: List[AccountState] = []
        self.account_iter = None
        self.proxy_config: Optional[ProxyConfig] = None
        self.account_request_count: Dict[str, int] = {}
        self.log_dir = os.path.join(os.path.dirname(__file__), 'logs')
        os.makedirs(self.log_dir, exist_ok=True)
        self._atexit_registered = False
        self._register_atexit()
        self._load_cookies()
        self._load_proxy_config()

    @classmethod
    def from_crawler(cls, crawler):
        mw = cls()
        crawler.signals.connect(mw.spider_closed, signal=signals.spider_closed)
        # 捕获引擎停止（例如 Ctrl+C），尽量落盘统计
        crawler.signals.connect(mw.engine_stopped, signal=signals.engine_stopped)
        return mw

    def _load_cookies(self):
        if not os.path.exists(self.cookies_path):
            self.accounts = []
            return
        try:
            with open(self.cookies_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            self.accounts = []
            return
        self.accounts = [AccountState(item.get('account', f'acct_{idx}'), item.get('cookie', ''))
                         for idx, item in enumerate(data) if item.get('cookie')]
        self.account_iter = cycle(self.accounts) if self.accounts else None
        for acc in self.accounts:
            self.account_request_count[acc.account] = 0

    def _load_proxy_config(self):
        if not os.path.exists(self.proxy_config_path):
            self.proxy_config = None
            return
        try:
            with open(self.proxy_config_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            self.proxy_config = ProxyConfig(data)
        except Exception:
            self.proxy_config = None

    def _pick_account(self, spider):
        if not self.account_iter:
            return None
        for _ in range(len(self.accounts)):
            acc = next(self.account_iter)
            if acc.is_available():
                return acc
        return None

    def _earliest_cooldown_end(self) -> float:
        """返回所有账号中最早解除冷却的时间戳（秒）。"""
        now = time.time()
        earliest = now + 60  # 默认最多等 60s
        for acc in self.accounts:
            if hasattr(acc, 'cooldown_until') and acc.cooldown_until:
                earliest = min(earliest, acc.cooldown_until)
        return earliest

    def _ensure_proxy(self, acc: AccountState) -> Optional[str]:
        if not self.proxy_config:
            return None

        # 隧道代理：每个账号固定绑定自己的通道，无需轮换（隧道服务端自动换IP）
        if self.proxy_config.is_tunnel:
            acc_index = next(
                (i for i, a in enumerate(self.accounts) if a.account == acc.account),
                0
            )
            proxy_url = self.proxy_config.get_tunnel_proxy_for_account(acc_index)
            if proxy_url and acc.assigned_proxy != proxy_url:
                acc.assigned_proxy = proxy_url
                acc.proxy_assigned_at = time.time()
                self._log_proxy_assignment(acc.account, proxy_url)
            return acc.assigned_proxy

        # 非隧道代理（API拉取型）：按时间轮换
        now = time.time()
        if acc.assigned_proxy and now - acc.proxy_assigned_at < self.proxy_config.rotate_interval:
            return acc.assigned_proxy
        proxy_url = self.proxy_config.get_proxy()
        if not proxy_url:
            return acc.assigned_proxy
        acc.assigned_proxy = proxy_url
        acc.proxy_assigned_at = now
        self._log_proxy_assignment(acc.account, proxy_url)
        return proxy_url

    # 无可用账号时单次最长等待（秒），超过则放行让后续 302 处理
    MAX_WAIT_SECONDS = 180

    def process_request(self, request, spider):
        acc = self._pick_account(spider)
        if acc is None:
            # ★ 所有账号都在冷却：计算需要等待的秒数，非阻塞挂起请求
            waited = request.meta.get('_cookie_wait_total', 0)
            if waited >= self.MAX_WAIT_SECONDS:
                spider.logger.error(
                    f"[CookiePool] 🚨 熔断：等待账号超过 {self.MAX_WAIT_SECONDS}s 仍无可用账号，"
                    f"代表所有账号已被深度封禁或限流，提前结束爬虫以保护数据安全。"
                )
                from scrapy.exceptions import CloseSpider
                raise CloseSpider('cookie_exhausted')

            earliest = self._earliest_cooldown_end()
            wait_sec = max(3.0, min(earliest - time.time(), 30.0))  # 3~30s 一次
            request.meta['_cookie_wait_total'] = waited + wait_sec
            spider.logger.warning(
                f"[CookiePool] 所有账号冷却中，等待 {wait_sec:.0f}s 后重试请求 "
                f"(已等待 {waited:.0f}s / 上限 {self.MAX_WAIT_SECONDS}s)"
            )
            d = defer.Deferred()
            reactor.callLater(wait_sec, d.callback, None)
            return d.addCallback(lambda _: self.process_request(request, spider))

        # ---- 有可用账号，正常绑定 ----
        # 绑定 Cookie
        request.headers['Cookie'] = acc.cookie
        request.meta['account'] = acc.account
        self.account_request_count[acc.account] = self.account_request_count.get(acc.account, 0) + 1

        # 如果有 XSRF token，则附加到请求头
        if acc.xsrf_token:
            request.headers['X-XSRF-TOKEN'] = acc.xsrf_token
            # 部分接口要求 XMLHttpRequest 头
            request.headers.setdefault('X-Requested-With', 'XMLHttpRequest')

        # 绑定代理
        proxy_url = self._ensure_proxy(acc)
        if proxy_url:
            request.meta['proxy'] = proxy_url
            request.meta['bound_proxy'] = proxy_url
            # 有代理时，将下载槽切换为以账号为粒度。
            # 这是因为隧道代理的 proxy_url 在字符串层面都是一样的（但底层是多通道/多IP），
            # 如果把 proxy_url 写进槽名，会导致 Scrapy 将所有使用该隧道代理的账号
            # 合并为 1 个槽去执行 0.7 秒的限速，导致速度严重变慢。
            request.meta['download_slot'] = f"tunnel_slot_{acc.account}"
        else:
            # 无代理时，不指定 download_slot，使用 Scrapy 默认基于 IP/域名的全局槽控制，避免单 IP 过载引发 418
            pass

    # 418/429 冷却时长（秒）
    # 收到限流后需等待足够时间让隧道切换IP；过短会导致立即重试又被拒绝
    RATELIMIT_COOLDOWN = 30

    def process_response(self, request, response, spider):
        account_name = request.meta.get('account')
        acc = next((a for a in self.accounts if a.account == account_name), None)

        if acc and response.status in (302, 418, 429):
            # ★ 限流信号：302重定向也视为限流，不计入 Cookie 失败次数，清代理 + 账号短冷却
            spider.logger.warning(
                f"[CookiePool] 账号 {acc.account} 收到 {response.status} 限流/重定向，"
                f"清代理并短冷却 {self.RATELIMIT_COOLDOWN}s"
            )
            acc.assigned_proxy = None
            acc.proxy_assigned_at = 0
            acc.status = 'cooldown'
            acc.cooldown_until = time.time() + self.RATELIMIT_COOLDOWN
            self._log_cooldown_event(acc)
        elif acc and response.status in (401, 403):
            acc.mark_failure(spider.logger)
            self._log_cooldown_event(acc)
        elif acc:
            acc.mark_success()
        return response

    def process_exception(self, request, exception, spider):
        # 区分「代理通道错误」和「账号自身错误」
        # TunnelError 是代理 IP 本身的问题，不应计入 Cookie 的 fail_streak
        from scrapy.core.downloader.handlers.http11 import TunnelError
        account_name = request.meta.get('account')
        acc = next((a for a in self.accounts if a.account == account_name), None)
        if acc:
            if isinstance(exception, TunnelError):
                # 代理通道失败：强制清除该账号绑定的已失效代理，下次请求会重新拉取新 IP
                spider.logger.debug(
                    f"[CookiePool] 账号 {acc.account} 代理通道失败（不计入账号失败次数）: {exception}"
                )
                acc.assigned_proxy = None
                acc.proxy_assigned_at = 0
            else:
                # 其他网络异常（连接超时等）才计入账号失败次数
                acc.mark_failure(spider.logger)
                spider.logger.debug(f"[CookiePool] 账号 {acc.account} 出现网络异常 {exception}")
        return None

    def spider_closed(self, spider):
        self._flush_request_counts(reason="spider_closed")

    def engine_stopped(self):
        # spider 参数不可用时也尝试落盘
        self._flush_request_counts(reason="engine_stopped")

    # ---- logging helpers ----
    def _append_log(self, filename: str, content: str):
        path = os.path.join(self.log_dir, filename)
        with open(path, 'a', encoding='utf-8') as f:
            f.write(content)

    @staticmethod
    def _now():
        return datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    def _log_cooldown_event(self, acc: AccountState):
        # 只在进入冷却或死亡时写入；在 mark_failure 中状态已更新
        status = acc.status
        if status in ('cooldown', 'dead'):
            ts = self._now()
            line = (
                f"{ts}\taccount={acc.account}\tstatus={status}\t"
                f"cooldown_times={acc.cooldown_times}\tfail_streak={acc.fail_streak}"
            )
            self._append_log('cooldown.log', line + '\n')

    def _log_proxy_assignment(self, account: str, proxy_url: Optional[str]):
        if not proxy_url:
            return
        ts = self._now()
        line = f"{ts}\taccount={account}\tproxy={proxy_url}"
        self._append_log('proxy_assignment.log', line + '\n')

    def _flush_request_counts(self, reason: str = ""):
        if not self.account_request_count:
            return
        ts = self._now()
        lines = []
        for account, cnt in sorted(self.account_request_count.items()):
            if reason:
                lines.append(f"{ts}\taccount={account}\trequest_count={cnt}\treason={reason}")
            else:
                lines.append(f"{ts}\taccount={account}\trequest_count={cnt}")
        if lines:
            self._append_log('request_counts.log', '\n'.join(lines) + '\n')

    def _register_atexit(self):
        if self._atexit_registered:
            return

        def _cleanup():
            try:
                self._flush_request_counts(reason="atexit")
            except Exception:
                pass

        atexit.register(_cleanup)
        self._atexit_registered = True


class FullResponseDumpMiddleware:
    """
    当设置环境变量 DUMP_FULL_RESPONSE=1 时，将所有响应落地到
    weibospider/output/debug_responses，便于排查接口/数据问题。
    """

    def __init__(self):
        self.enabled = os.environ.get("DUMP_FULL_RESPONSE") == "1"
        if self.enabled:
            base_dir = pathlib.Path(__file__).resolve().parent.parent / "output" / "debug_responses"
            base_dir.mkdir(parents=True, exist_ok=True)
            self.debug_dir = base_dir

    @classmethod
    def from_crawler(cls, crawler):
        return cls()

    def process_response(self, request, response, spider):
        if not getattr(self, "enabled", False):
            return response
        mblogid = request.meta.get('mblogin') or request.meta.get('item', {}).get('mblogid') or "unknown"
        spider_name = getattr(spider, "name", "spider")
        label = request.meta.get('debug_label')
        if not label:
            parsed = urlparse(request.url)
            path_part = parsed.path.strip('/').replace('/', '_')
            host_part = (parsed.netloc or 'unknown').replace('.', '_')
            label = "_".join([p for p in [host_part, path_part] if p]) or "response"
            label = re.sub(r'[^A-Za-z0-9_\\-]+', '_', label)
            if len(label) > 80:
                label = label[:80]
        filename = f"{spider_name}_{label}_{mblogid}_{response.status}.txt"
        path = self.debug_dir / filename
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"URL: {response.url}\n")
                f.write(f"Status: {response.status}\n")
                f.write("Headers:\n")
                for k, v in response.headers.items():
                    key = k.decode('utf-8', 'ignore') if isinstance(k, (bytes, bytearray)) else str(k)
                    if isinstance(v, (list, tuple)):
                        for vv in v:
                            val = vv.decode('utf-8', 'ignore') if isinstance(vv, (bytes, bytearray)) else str(vv)
                            f.write(f"{key}: {val}\n")
                    else:
                        val = v.decode('utf-8', 'ignore') if isinstance(v, (bytes, bytearray)) else str(v)
                        f.write(f"{key}: {val}\n")
                f.write("\nBody:\n")
                f.write(response.text)
        except Exception as exc:
            spider.logger.warning(f"[debug_dump] 写入响应失败: {exc}")
        return response


class RetryDelayMiddleware:
    """
    支持请求级别的非阻塞退避延迟。

    当 request.meta 中含有 'retry_delay'（秒数，浮点）时，
    通过 Twisted reactor.callLater 实现非阻塞等待后再进行下载。
    其他并发 slot 的请求不受影响。
    """

    @classmethod
    def from_crawler(cls, crawler):
        return cls()

    def process_request(self, request, spider):
        delay = request.meta.pop('retry_delay', 0)
        if not delay:
            return None
        spider.logger.debug(
            f"[RetryDelay] 等待 {delay:.0f}s 后重试: {request.url[:80]}"
        )
        d = defer.Deferred()
        reactor.callLater(delay, d.callback, None)
        return d.addCallback(lambda _: None)

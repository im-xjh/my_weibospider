import json
import os
import re
import time
from typing import Any, Optional, Set

from scrapy import Spider
from scrapy.http import Request
from parsel import Selector

from run_audit_logger import RunAuditLogger
from spiders.common import parse_tweet_info, parse_user_info, extract_longtext_from_mobile


class TweetSpiderByTweetID(Spider):
    """
    根据微博 mblogid 抓取推文详情及发布者基本信息。

    升级内容（对标 aisearch.py 对 tweet detail 的处理方式）：
    1. cookie+proxy 感知：dont_redirect + handle_httpstatus_list + 退避重试
    2. mid/bid 双 ID 规范化：mid（数字）和 bid（字母）均显式保留
    3. isLongText/longTextExpanded 对齐 aisearch 鲁棒逻辑
    4. 结构化审计日志（RunAuditLogger）：issue_events / entity_status / retry_candidates
    5. 保留发布者基本信息（parse_user_info）
    """

    name = "tweet_spider_by_tweet_id"

    # =========================================================================
    # ★ HTTP 状态码：需在 spider 级捕获（不交由 RedirectMiddleware 自动处理）
    # 302 表示微博不可访问（被重定向到登录页），在回调里单独处理
    # =========================================================================
    handle_httpstatus_list = [
        301, 302, 400, 401, 403, 404, 418, 429,
        500, 502, 503, 504,
    ]

    # =========================================================================
    # ★ 核心限速配置（同步自 tweet_mblogid_spider.py / aisearch.py）
    # 每个 cookie/代理 通道作为独立 download_slot 处理
    # =========================================================================
    PER_COOKIE_CONCURRENT = 1
    PER_COOKIE_DELAY = 0.7  # 每个通道 0.7 秒发一个请求

    # =========================================================================
    # ★ 退避重试配置（对标 aisearch._BACKOFF_DELAYS）
    # =========================================================================
    _BACKOFF_DELAYS = [5, 15, 30]  # 秒
    max_tweet_retry = 2

    # =========================================================================
    # ★ 输入文件配置（与 aisearch 统一的 load_inputs 接口）
    # =========================================================================
    CUSTOM_SETTINGS_INPUT = {
        "file_path": "",
        "field_name": "mblogid",
    }

    @classmethod
    def _count_cookies(cls):
        """读取 cookies.json 计算有效账号数量，用于自动设置总并发数"""
        cookies_path = os.path.join(os.path.dirname(__file__), '..', 'cookies.json')
        if not os.path.exists(cookies_path):
            return 1
        try:
            with open(cookies_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            return max(1, len([x for x in data if x.get('cookie')]))
        except Exception:
            return 1

    @classmethod
    def update_settings(cls, settings):
        """启动时动态计算总并发，无需手动填写 CONCURRENT_REQUESTS。"""
        super().update_settings(settings)
        n_cookies = cls._count_cookies()
        total_concurrent = n_cookies * cls.PER_COOKIE_CONCURRENT

        settings.setdict({
            # 总并发 = cookie数 × 每cookie并发（动态）
            "CONCURRENT_REQUESTS": total_concurrent,
            "CONCURRENT_REQUESTS_PER_DOMAIN": total_concurrent,
            # 关闭 AutoThrottle：让 per-slot delay 直接生效，无需自适应干扰
            "AUTOTHROTTLE_ENABLED": False,
            # delay 生效于每个 tunnel_slot_{account}，即每 cookie 独立计时
            "DOWNLOAD_DELAY": cls.PER_COOKIE_DELAY,
            "DOWNLOAD_TIMEOUT": 30,
        }, priority='spider')

    @classmethod
    def load_inputs(cls, file_path=None):
        """自定义输入读取逻辑（对标 aisearch.load_inputs）"""
        target_file = file_path or cls.CUSTOM_SETTINGS_INPUT.get("file_path")
        target_field = cls.CUSTOM_SETTINGS_INPUT.get("field_name", "mblogid")

        ids = []
        if not target_file or not os.path.isfile(target_file):
            return ids

        with open(target_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    if isinstance(data, dict):
                        val = data.get(target_field) or data.get("mblogid")
                        if val:
                            ids.append(val)
                            continue
                except json.JSONDecodeError:
                    pass
                # 非 JSON 行也尝试当作 mblogid
                if line and not line.startswith('{'):
                    ids.append(line)
        return ids

    def __init__(self, ids_to_process=None, is_single=False, single_id=None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ids_to_process = ids_to_process or []
        self.is_single = is_single
        self.single_id = single_id

        # ── 审计日志 ──
        self.run_id = time.strftime("%Y%m%d%H%M%S", time.localtime())
        self.logs_base_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), '..', 'logs')
        )
        self.audit_logger = RunAuditLogger(
            base_dir=self.logs_base_dir,
            spider_name=self.name,
            run_id=self.run_id,
        )
        self.audit_started = False
        self.audit_finalized = False

        # ── 统计 ──
        self.stats = {
            "tweet_count": 0,
            "user_count": 0,
        }

        # ── 去重：防止重试路径重复落盘 ──
        self._final_tweet_entities: Set[str] = set()

    # =========================================================================
    # 审计日志启动（懒初始化，第一次请求前才开文件句柄）
    # =========================================================================
    def _start_audit_once(self):
        if self.audit_started:
            return
        settings = getattr(getattr(self, "crawler", None), "settings", None)
        meta = {
            "run_id": self.run_id,
            "input_id_count": len(self.ids_to_process or []),
            "input_id_preview": (self.ids_to_process or [])[:5],
            "cookie_count": self._count_cookies(),
        }
        if settings:
            meta.update({
                "settings_snapshot": {
                    "CONCURRENT_REQUESTS": settings.getint("CONCURRENT_REQUESTS"),
                    "CONCURRENT_REQUESTS_PER_DOMAIN": settings.getint("CONCURRENT_REQUESTS_PER_DOMAIN"),
                    "DOWNLOAD_DELAY": settings.getfloat("DOWNLOAD_DELAY"),
                    "DOWNLOAD_TIMEOUT": settings.getint("DOWNLOAD_TIMEOUT"),
                }
            })
        self.audit_logger.start(meta)
        self.audit_started = True

    # =========================================================================
    # Scrapy 生命周期
    # =========================================================================
    def start_requests(self):
        self._start_audit_once()

        if not self.ids_to_process:
            # 默认示例
            self.ids_to_process = ['PgmT6gng3']

        for idx, mblogid in enumerate(self.ids_to_process):
            url = f"https://weibo.com/ajax/statuses/show?id={mblogid}&is_all=1&ajwvr=6"
            headers = {
                'Referer': 'https://weibo.com/',
                'X-Requested-With': 'XMLHttpRequest',
            }
            yield Request(
                url,
                callback=self.parse,
                errback=self._handle_tweet_error,
                meta={
                    'mblogid': mblogid,
                    'debug_label': 'show_api',
                    'tweet_retry_times': 0,
                    'run_id': self.run_id,
                    # dont_redirect=True: 捕获 302 在回调里处理，防止被 RedirectMiddleware
                    # 跟进到登录页导致 json.loads 报错
                    'dont_redirect': True,
                    'handle_httpstatus_list': [
                        301, 302, 400, 401, 403, 404, 418, 429,
                        500, 502, 503, 504,
                    ],
                },
                headers=headers,
                priority=100000 - idx,
            )

    async def start(self):
        """兼容 Scrapy 2.13+，避免 start_requests() 弃用告警。"""
        for req in self.start_requests():
            yield req

    def closed(self, reason):
        if self.audit_finalized:
            return
        self.audit_finalized = True
        self.audit_logger.finalize({
            "close_reason": reason,
            "spider_stats": dict(self.stats),
        })

    # =========================================================================
    # 请求构建辅助（用于退避重试）
    # =========================================================================
    def _build_tweet_request(self, mblogid: str, retry_times: int = 0):
        """构建微博详情请求（对标 aisearch._build_tweet_request）"""
        url = f"https://weibo.com/ajax/statuses/show?id={mblogid}&is_all=1&ajwvr=6"
        headers = {
            'Referer': 'https://weibo.com/',
            'X-Requested-With': 'XMLHttpRequest',
        }
        return Request(
            url,
            callback=self.parse,
            errback=self._handle_tweet_error,
            meta={
                'mblogid': mblogid,
                'debug_label': 'show_api',
                'tweet_retry_times': retry_times,
                'run_id': self.run_id,
                'dont_redirect': True,
                'handle_httpstatus_list': [
                    301, 302, 400, 401, 403, 404, 418, 429,
                    500, 502, 503, 504,
                ],
            },
            headers=headers,
            priority=100,
        )

    # =========================================================================
    # ★ 主解析回调
    # =========================================================================
    def parse(self, response, **kwargs):
        """
        解析微博详情。
        对标 aisearch.parse_tweet_detail 的分层错误处理逻辑。
        """
        mblogid = response.meta.get('mblogid')
        retry_times = response.meta.get('tweet_retry_times', 0)

        # ── 1. 限流退避重试（418/429）──
        if response.status in (418, 429) and retry_times < self.max_tweet_retry:
            delay = self._BACKOFF_DELAYS[min(retry_times, len(self._BACKOFF_DELAYS) - 1)]
            self._log_issue(
                event_code="TWEET_RATELIMIT",
                entity_type="tweet",
                entity_id=mblogid,
                stage="show",
                status_code=response.status,
                error_message="tweet API ratelimited",
                retry_times=retry_times,
                retryable=True,
                final_action="retrying",
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            new_req = self._build_tweet_request(mblogid, retry_times + 1)
            new_req = new_req.replace(
                meta={**new_req.meta, "retry_delay": delay},
                dont_filter=True,
            )
            yield new_req
            return

        if response.status in (418, 429):
            self._log_issue(
                event_code="TWEET_RATELIMIT_GIVEUP",
                entity_type="tweet",
                entity_id=mblogid,
                stage="show",
                status_code=response.status,
                error_message="tweet API ratelimited and retry exhausted",
                retry_times=retry_times,
                retryable=True,
                final_action="skip_tweet",
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            self._mark_tweet_failure(
                mblogid=mblogid,
                status_code=response.status,
                error_message="tweet API ratelimited and retry exhausted",
                retry_times=retry_times,
                retryable=True,
                event_code="TWEET_RATELIMIT_GIVEUP",
            )
            return

        # ── 2. 5xx 服务端错误退避重试 ──
        if response.status >= 500:
            if retry_times < self.max_tweet_retry:
                delay = self._BACKOFF_DELAYS[min(retry_times, len(self._BACKOFF_DELAYS) - 1)]
                self._log_issue(
                    event_code="TWEET_HTTP_5XX",
                    entity_type="tweet",
                    entity_id=mblogid,
                    stage="show",
                    status_code=response.status,
                    error_message="tweet API server error",
                    retry_times=retry_times,
                    retryable=True,
                    final_action="retrying",
                    account=response.meta.get("account"),
                    proxy_channel=self._extract_proxy_channel(response.meta),
                )
                new_req = self._build_tweet_request(mblogid, retry_times + 1)
                new_req = new_req.replace(
                    meta={**new_req.meta, "retry_delay": delay},
                    dont_filter=True,
                )
                yield new_req
                return
            self._log_issue(
                event_code="TWEET_HTTP_5XX_GIVEUP",
                entity_type="tweet",
                entity_id=mblogid,
                stage="show",
                status_code=response.status,
                error_message=response.text[:200],
                retry_times=retry_times,
                retryable=True,
                final_action="skip_tweet",
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            self._mark_tweet_failure(
                mblogid=mblogid,
                status_code=response.status,
                error_message=response.text[:200],
                retry_times=retry_times,
                retryable=True,
                event_code="TWEET_HTTP_5XX_GIVEUP",
            )
            return

        # ── 3. JSON 解析（含 302 重定向处理）──
        try:
            data = json.loads(response.text)
        except json.JSONDecodeError:
            msg = response.text[:300]
            if response.status in (301, 302):
                location = response.headers.get(b"Location", b"").decode("utf-8", "ignore")
                self.logger.debug(
                    f"Tweet {mblogid} redirected to {location!r} (inaccessible), skipping"
                )
                msg = f"redirected to {location!r}"
            else:
                self.logger.warning(
                    f"Failed to parse tweet JSON for {mblogid} "
                    f"(status={response.status}): {msg!r}"
                )
            self._log_issue(
                event_code="TWEET_JSON_PARSE_FAIL",
                entity_type="tweet",
                entity_id=mblogid,
                stage="show",
                status_code=response.status,
                error_message=msg,
                retry_times=retry_times,
                retryable=response.status in (301, 302, 500, 502, 503, 504),
                final_action="skip_tweet",
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            self._mark_tweet_failure(
                mblogid=mblogid,
                status_code=response.status,
                error_message=msg,
                retry_times=retry_times,
                retryable=response.status in (301, 302, 500, 502, 503, 504),
                event_code="TWEET_JSON_PARSE_FAIL",
            )
            return

        # ── 4. 业务校验（必须含 mblogid 字段）──
        if not data or "mblogid" not in data:
            error_code = data.get("error_code") if isinstance(data, dict) else None
            error_message = data.get("message") if isinstance(data, dict) else None
            self.logger.warning(
                f"Invalid/empty tweet data for {mblogid} (status={response.status}): "
                f"keys={list(data.keys()) if isinstance(data, dict) else type(data).__name__!r}"
            )
            retryable = self._is_retryable_business_error(error_code, error_message)
            self._log_issue(
                event_code="TWEET_BIZ_ERROR",
                entity_type="tweet",
                entity_id=mblogid,
                stage="show",
                status_code=response.status,
                error_code=error_code,
                error_message=error_message or str(
                    list(data.keys()) if isinstance(data, dict) else type(data).__name__
                ),
                retry_times=retry_times,
                retryable=retryable,
                final_action="skip_tweet",
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            self._mark_tweet_failure(
                mblogid=mblogid,
                status_code=response.status,
                error_code=error_code,
                error_message=error_message,
                retry_times=retry_times,
                retryable=retryable,
                event_code="TWEET_BIZ_ERROR",
            )
            return

        # ── 5. 解析 tweet ──
        try:
            item = parse_tweet_info(data)
        except Exception as e:
            self.logger.error(
                f"Failed to parse tweet info for mblogid={mblogid}: {e}"
            )
            self.logger.error(
                f"Data received: {json.dumps(data, ensure_ascii=False)[:500]}"
            )
            self._log_issue(
                event_code="TWEET_PARSE_EXCEPTION",
                entity_type="tweet",
                entity_id=mblogid,
                stage="show",
                status_code=response.status,
                error_message=repr(e)[:300],
                retry_times=retry_times,
                retryable=False,
                final_action="skip_tweet",
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            self._mark_tweet_failure(
                mblogid=mblogid,
                status_code=response.status,
                error_message=repr(e)[:300],
                retry_times=retry_times,
                retryable=False,
                event_code="TWEET_PARSE_EXCEPTION",
            )
            return

        # ── 6. 规范化 mid/bid 双 ID（对标 aisearch._compact_tweet_info）──
        item['mid'] = str(data.get('mid', ''))      # 数字型 ID
        item['bid'] = data.get('mblogid', '')        # 字母型 ID（同 mblogid）

        # ── 7. longText 展开判断（对标 aisearch._compact_tweet_info）──
        #    优先直接使用 API 返回的长文本字段；若无则标记为待 fallback
        long_text = data.get('longText') or {}
        if isinstance(long_text, dict) and long_text.get('longTextContent'):
            item['content'] = long_text['longTextContent'].replace('\u200b', '').strip()
            item['longTextExpanded'] = True
        elif data.get('longTextContent'):
            item['content'] = str(data['longTextContent']).replace('\u200b', '').strip()
            item['longTextExpanded'] = True

        # ── 8. isLongText 对齐 aisearch 判断逻辑 ──
        #    API 返回 isLongText=True 且存在 continue_tag 时，才认定为平台标注的长文本
        item['isLongText'] = bool(data.get('isLongText') and 'continue_tag' in data)

        # ── 9. 保留 crawl_source 标记 ──
        item['crawl_source'] = 'tweet_by_tweet_id'

        # ── 10. longText fallback：API 未直返完整内容时，请求 mobile 端获取 ──
        if item['isLongText'] and not item.get('longTextExpanded'):
            bid = item.get('bid') or item.get('mblogid')
            if bid:
                mobile_url = f"https://m.weibo.cn/detail/{bid}"
                mobile_headers = {
                    'Referer': 'https://m.weibo.cn/',
                    'User-Agent': (
                        'Mozilla/5.0 (iPhone; CPU iPhone OS 15_0 like Mac OS X) '
                        'AppleWebKit/605.1.15 (KHTML, like Gecko) '
                        'Version/15.0 Mobile/15E148 Safari/604.1'
                    ),
                }
                yield Request(
                    mobile_url,
                    callback=self.parse_longtext_mobile,
                    errback=self._handle_longtext_error,
                    meta={
                        'item': item,
                        'mblogid': mblogid,
                        'debug_label': 'longtext_mobile',
                    },
                    headers=mobile_headers,
                    priority=200,
                    dont_filter=True,
                )
                return  # 等 parse_longtext_mobile 完成后再 yield item

            # 无 bid 时直接尝试 longtext API（避免长文本分支漏发）
            yield self._build_longtext_api_request(
                item=item,
                mblogid=mblogid,
                longtext_id=item.get('mblogid') or mblogid,
                allow_html_fallback=True,
            )
            return

        yield from self._emit_tweet(item, mblogid)

    # =========================================================================
    # ★ 长文本回调链
    # =========================================================================
    def _build_longtext_api_request(
        self,
        item,
        mblogid: str,
        longtext_id: str,
        allow_html_fallback: bool = True,
    ):
        """构造 longtext API 请求。"""
        url = "https://weibo.com/ajax/statuses/longtext?id=" + str(longtext_id)
        return Request(
            url,
            callback=self.parse_longtext_api,
            errback=self._handle_longtext_error,
            meta={
                'item': item,
                'mblogid': mblogid,
                'debug_label': 'longtext_api',
                'allow_html_fallback': allow_html_fallback,
            },
            priority=200,
            dont_filter=True,
        )

    def _build_longtext_html_request(self, item, mblogid: str):
        """构造 PC HTML 兜底请求；无法构造时返回 None。"""
        uid = item.get('user', {}).get('_id') or item.get('user', {}).get('user_id')
        bid = item.get('bid') or item.get('mblogid')
        if not (uid and bid):
            return None
        detail_url = f"https://weibo.com/{uid}/{bid}"
        return Request(
            detail_url,
            callback=self.parse_longtext_html,
            errback=self._handle_longtext_error,
            meta={
                'item': item,
                'mblogid': mblogid,
                'debug_label': 'longtext_html',
            },
            headers={'Referer': detail_url},
            priority=200,
            dont_filter=True,
        )

    def parse_longtext_mobile(self, response):
        """mobile 端长文本解析（对标 aisearch._parse_longtext_mobile）"""
        item = response.meta['item']
        mblogid = response.meta.get('mblogid') or item.get('mblogid', 'unknown')
        content = extract_longtext_from_mobile(response.text)
        if content:
            item['content'] = content
            item['longTextExpanded'] = True
            yield from self._emit_tweet(item, mblogid)
            return

        # mobile 解析失败：先尝试 longtext API，再考虑 HTML 兜底
        longtext_id = item.get('bid') or item.get('mblogid') or mblogid
        yield self._build_longtext_api_request(
            item=item,
            mblogid=mblogid,
            longtext_id=longtext_id,
            allow_html_fallback=True,
        )

    def parse_longtext_html(self, response):
        """PC HTML 兜底长文本解析"""
        item = response.meta['item']
        mblogid = response.meta.get('mblogid') or item.get('mblogid', 'unknown')
        selector = Selector(response.text)
        text_nodes = selector.xpath(
            '//article//div[contains(@class,"RichText") or '
            '@node-type="feed_list_content_full"]//text()'
        ).getall()
        if not text_nodes:
            text_nodes = selector.xpath(
                '//div[@node-type="feed_list_content"]//text()'
            ).getall()
        if text_nodes:
            content = ''.join(text_nodes).replace('\u200b', '').strip()
            if content:
                item['content'] = content
                item['longTextExpanded'] = True
        yield from self._emit_tweet(item, mblogid)

    def parse_longtext_api(self, response):
        """longtext API 兜底"""
        item = response.meta['item']
        mblogid = response.meta.get('mblogid') or item.get('mblogid', 'unknown')
        allow_html_fallback = bool(response.meta.get('allow_html_fallback', True))
        try:
            data = json.loads(response.text).get('data', {})
            if data.get('longTextContent'):
                item['content'] = str(data['longTextContent']).replace('\u200b', '').strip()
                item['longTextExpanded'] = True
        except Exception as e:
            self.logger.warning(f"[longtext_api] JSON 解析失败 for {mblogid}: {e}")

        if not item.get('longTextExpanded') and allow_html_fallback:
            html_req = self._build_longtext_html_request(item, mblogid)
            if html_req is not None:
                yield html_req
                return

        yield from self._emit_tweet(item, mblogid)

    # =========================================================================
    # ★ 统一 emit：输出 item + 统计
    # =========================================================================
    def _emit_tweet(self, item, mblogid: str):
        """输出 tweet item 并更新统计 / 审计日志"""
        self.stats["tweet_count"] += 1
        self._mark_tweet_success(
            mblogid=mblogid,
            mid=item.get("mid"),
            bid=item.get("bid"),
            user_id=item.get("user", {}).get("_id"),
        )
        yield item

    # =========================================================================
    # ★ errback 处理
    # =========================================================================
    def _handle_tweet_error(self, failure):
        """tweet 请求网络错误 errback（对标 aisearch._handle_tweet_error）"""
        mblogid = failure.request.meta.get('mblogid', '?')
        reason = repr(getattr(failure, "value", failure))
        self.logger.warning(f"[tweet] network error for {mblogid}: {reason}")
        self._log_issue(
            event_code=self._network_event_code(reason, stage="show"),
            entity_type="tweet",
            entity_id=mblogid,
            stage="show",
            error_message=reason[:300],
            retryable=True,
            final_action="skip_tweet_network_error",
            account=failure.request.meta.get("account"),
            proxy_channel=self._extract_proxy_channel(failure.request.meta),
        )
        self._mark_tweet_failure(
            mblogid=mblogid,
            error_message=reason[:300],
            retryable=True,
            event_code=self._network_event_code(reason, stage="show"),
        )

    def _handle_longtext_error(self, failure):
        """longtext 请求网络错误 errback，确保失败时仍然 yield item"""
        item = failure.request.meta.get('item', {})
        mblogid = failure.request.meta.get('mblogid', '?')
        stage = failure.request.meta.get('debug_label', 'longtext')
        reason = repr(getattr(failure, "value", failure))
        self.logger.warning(f"[longtext] fetch failed for {mblogid}: {reason}")
        final_action = "fallback_emit_partial_tweet"
        if stage == "longtext_mobile":
            final_action = "fallback_to_longtext_api"
        elif stage == "longtext_api":
            final_action = "fallback_to_longtext_html_or_emit"
        self._log_issue(
            event_code=self._network_event_code(reason, stage="longtext"),
            entity_type="tweet",
            entity_id=mblogid,
            mid=item.get("mid"),
            bid=item.get("bid"),
            stage=stage,
            error_message=reason[:300],
            retryable=True,
            final_action=final_action,
            account=failure.request.meta.get("account"),
            proxy_channel=self._extract_proxy_channel(failure.request.meta),
        )
        if stage == "longtext_mobile":
            longtext_id = item.get('bid') or item.get('mblogid') or mblogid
            yield self._build_longtext_api_request(
                item=item,
                mblogid=mblogid,
                longtext_id=longtext_id,
                allow_html_fallback=True,
            )
            return

        if stage == "longtext_api" and failure.request.meta.get("allow_html_fallback", True):
            html_req = self._build_longtext_html_request(item, mblogid)
            if html_req is not None:
                yield html_req
                return

        # 最终兜底：即使长文本获取失败，也要输出 tweet（longTextExpanded 保持 False）
        yield from self._emit_tweet(item, mblogid)

    # =========================================================================
    # ★ 审计日志辅助方法（对标 aisearch）
    # =========================================================================
    def _log_issue(self, **payload):
        if not self.audit_started:
            self._start_audit_once()
        self.audit_logger.log_issue(payload)

    def _mark_tweet_success(
        self,
        mblogid: str,
        mid: Optional[str] = None,
        bid: Optional[str] = None,
        user_id: Optional[str] = None,
    ):
        key = mblogid
        if key in self._final_tweet_entities:
            return
        self._final_tweet_entities.add(key)
        self.audit_logger.log_entity_status({
            "entity_type": "tweet",
            "entity_id": mblogid,
            "status": "success",
            "mid": mid,
            "bid": bid,
            "user_id": user_id,
            "stage": "tweet_emit",
        })

    def _mark_tweet_failure(
        self,
        mblogid: str,
        status_code: Optional[int] = None,
        error_code: Optional[Any] = None,
        error_message: Optional[str] = None,
        retry_times: int = 0,
        retryable: bool = False,
        event_code: Optional[str] = None,
        mid: Optional[str] = None,
        bid: Optional[str] = None,
    ):
        key = mblogid
        if key in self._final_tweet_entities:
            return
        self._final_tweet_entities.add(key)
        self.audit_logger.log_entity_status({
            "entity_type": "tweet",
            "entity_id": mblogid,
            "status": "failed",
            "mid": mid,
            "bid": bid,
            "stage": "tweet_finalize",
            "status_code": status_code,
            "error_code": error_code,
            "error_message": error_message,
            "retry_times": retry_times,
        })
        if retryable:
            self.audit_logger.log_retry_candidate({
                "candidate_type": "tweet_retry",
                "entity_type": "tweet",
                "entity_id": mblogid,
                "mid": mid,
                "bid": bid,
                "last_event_code": event_code,
                "status_code": status_code,
                "error_code": error_code,
                "error_message": error_message,
            })

    # =========================================================================
    # ★ 工具方法（对标 aisearch）
    # =========================================================================
    def _extract_proxy_channel(self, meta) -> Optional[str]:
        """从 request.meta 中提取代理通道号（用于日志）"""
        proxy_url = (meta or {}).get("bound_proxy") or (meta or {}).get("proxy")
        if not proxy_url or not isinstance(proxy_url, str):
            return None
        match = re.search(r":(\d+)@", proxy_url)
        if not match:
            return None
        return match.group(1)

    def _network_event_code(self, reason: str, stage: str) -> str:
        """根据异常信息生成结构化事件码"""
        reason = reason or ""
        stage_prefix = (stage or "network").upper()
        if "Proxy Setup Failed" in reason or "TunnelError" in reason:
            return f"{stage_prefix}_PROXY_TUNNEL_ERROR"
        return f"{stage_prefix}_NETWORK_ERROR"

    def _is_retryable_business_error(self, error_code, error_message) -> bool:
        """判断业务错误是否可以重试（对标 aisearch）"""
        transient_codes = {100001, 100002, 200002, 200003}
        try:
            if error_code is not None and int(error_code) in transient_codes:
                return True
        except Exception:
            pass
        message = (error_message or "").lower()
        if any(k in message for k in ["频繁", "稍后", "繁忙", "timeout", "too many"]):
            return True
        return False

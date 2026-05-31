import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Set
from urllib.parse import parse_qs, unquote, urlparse

from parsel import Selector
from scrapy import FormRequest, Request, Spider

from run_audit_logger import RunAuditLogger
from spiders.common import url_to_mid, extract_longtext_from_mobile


class AISearchSpider(Spider):
    """
    增强版微博智搜（AI Search）爬虫。

    功能：
    1. 抓取 AI 生成的总结（Summary）、思维链（Think）以及引用来源
    2. 抓取引用微博的详细信息（正文、图片、视频、互动数据等）
    3. 抓取引用微博发布者的用户信息

    输出三文件（JSONL格式）：
    1. aisearch_center_{timestamp}.jsonl - 智搜中心文件（含引用ID列表）
    2. tweet_details_{timestamp}.jsonl - 微博详情文件
    3. user_details_{timestamp}.jsonl - 用户详情文件
    """

    name = "aisearch_spider"
    # modules API 就是用 302 返回 JSON 体，必须在类级拦截
    # tweet/user API 的 302 表示微博不可访问，在回调里单独处理
    handle_httpstatus_list = [
        301,
        302,
        400,
        401,
        403,
        404,
        418,
        429,
        500,
        502,
        503,
        504,
    ]
    show_api_url = "https://ai.s.weibo.com/api/wis/show.json"
    modules_api_url = "https://s.weibo.com/ajax_Aidata/search"
    tweet_api_url = "https://weibo.com/ajax/statuses/show"
    user_api_url = "https://weibo.com/ajax/profile/info"
    max_show_loops = 30

    # modules / tweet / user 请求的退避重试配置
    _BACKOFF_DELAYS = [5, 15, 30]  # 秒
    max_modules_retry = 3
    max_tweet_retry = 2
    max_user_retry = 2

    # =========================================================================
    # ★ 核心限速配置（与 TweetMblogidSpider 对齐）
    # 计算逻辑：每个 cookie 账号独占一个 download_slot，各自独立计时。
    # 总 QPS = n_cookies / PER_COOKIE_DELAY
    # =========================================================================
    PER_COOKIE_CONCURRENT = 1
    PER_COOKIE_DELAY = 0.7

    # 自定义输入配置
    CUSTOM_SETTINGS_INPUT = {
        "file_path": "",
        "field_name": "aisearch_url",
    }

    def __init__(
        self,
        ids_to_process=None,
        is_single=False,
        single_id=None,
        fetch_tweet_details=True,
        fetch_user_details=True,
        deduplicate_output=True,
        *args,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.aisearch_urls = ids_to_process or []
        self.is_single = is_single
        self.single_id = single_id
        self.fetch_tweet_details = fetch_tweet_details
        self.fetch_user_details = fetch_user_details
        self.deduplicate_output = deduplicate_output

        # 状态管理
        self.pending_results: Dict[str, Dict] = {}
        self.tweet_details_cache: Dict[str, Dict] = {}
        self.user_details_cache: Dict[str, Dict] = {}
        self.processed_tweets: Set[str] = set()
        self.processed_users: Set[str] = set()
        # per-url in-flight counter: emits center item when it reaches 0
        self.pending_counts: Dict[str, int] = {}

        # 统计
        self.stats = {
            "aisearch_count": 0,
            "tweet_count": 0,
            "user_count": 0,
        }
        self.run_id = datetime_id = time.strftime("%Y%m%d%H%M%S", time.localtime())
        self.logs_base_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "logs")
        )
        self.audit_logger = RunAuditLogger(
            base_dir=self.logs_base_dir,
            spider_name=self.name,
            run_id=datetime_id,
        )
        self.audit_started = False
        self.audit_finalized = False

        # entity-final status 仅记录一次，避免重试路径重复落盘
        self._final_tweet_entities: Set[str] = set()
        self._final_user_entities: Set[str] = set()
        self._final_center_entities: Set[str] = set()

        # center 级汇总，用于 run 结束后复盘
        self.center_progress: Dict[str, Dict[str, Any]] = {}

    @classmethod
    def _count_cookies(cls):
        """读取 cookies.json 计算有效账号数量，用于自动设置总并发数"""
        import os, json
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
        """启动时动态计算总并发，确保与 Cookie 账号数对齐。"""
        super().update_settings(settings)
        n_cookies = cls._count_cookies()
        total_concurrent = n_cookies * cls.PER_COOKIE_CONCURRENT

        settings.setdict({
            'ITEM_PIPELINES': {
                'pipelines_aisearch.AISearchMultiFilePipeline': 300,
            },
            # 总并发 = cookie 数 × 每 cookie 并发（动态）
            'CONCURRENT_REQUESTS': total_concurrent,
            'CONCURRENT_REQUESTS_PER_DOMAIN': total_concurrent,
            # 关闭 AutoThrottle：让 per-slot delay 直接生效，无需自适应干扰
            'AUTOTHROTTLE_ENABLED': False,
            # delay 生效于每个 tunnel_slot_{account}，即每 cookie 独立计时
            'DOWNLOAD_DELAY': cls.PER_COOKIE_DELAY,
            'DOWNLOAD_TIMEOUT': 30,
        }, priority='spider')

    @classmethod
    def load_inputs(cls, file_path=None):
        """自定义输入读取逻辑"""
        target_file = file_path or cls.CUSTOM_SETTINGS_INPUT.get("file_path")
        target_field = cls.CUSTOM_SETTINGS_INPUT.get("field_name", "ai_url")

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
                        url = (
                            data.get(target_field)
                            or data.get("url")
                            or data.get("aisearch_url")
                        )
                        if url:
                            ids.append(url)
                            continue
                except json.JSONDecodeError:
                    pass

                if line.startswith("http"):
                    ids.append(line)
        return ids

    def _start_audit_once(self):
        if self.audit_started:
            return
        settings = getattr(getattr(self, "crawler", None), "settings", None)
        meta = {
            "run_id": self.run_id,
            "input_url_count": len(self.aisearch_urls or []),
            "input_url_preview": (self.aisearch_urls or [])[:5],
            "fetch_tweet_details": bool(self.fetch_tweet_details),
            "fetch_user_details": bool(self.fetch_user_details),
            "deduplicate_output": bool(self.deduplicate_output),
            "cookie_count": self._count_cookies(),
        }
        if settings:
            meta.update(
                {
                    "settings_snapshot": {
                        "CONCURRENT_REQUESTS": settings.getint("CONCURRENT_REQUESTS"),
                        "CONCURRENT_REQUESTS_PER_DOMAIN": settings.getint("CONCURRENT_REQUESTS_PER_DOMAIN"),
                        "DOWNLOAD_DELAY": settings.getfloat("DOWNLOAD_DELAY"),
                        "DOWNLOAD_TIMEOUT": settings.getint("DOWNLOAD_TIMEOUT"),
                    }
                }
            )
        self.audit_logger.start(meta)
        self.audit_started = True

    def register_output_files(self, output_files: Dict[str, str]):
        self._start_audit_once()
        for label, path in (output_files or {}).items():
            self.audit_logger.set_output_file(label, path)

    def register_pipeline_stats(self, stats: Dict[str, Any]):
        self._start_audit_once()
        self.audit_logger.update_meta(pipeline_stats=stats or {})

    def closed(self, reason):
        if self.audit_finalized:
            return
        self.audit_finalized = True
        self.audit_logger.finalize(
            {
                "close_reason": reason,
                "spider_stats": dict(self.stats),
            }
        )

    def start_requests(self):
        if not self.aisearch_urls:
            self.aisearch_urls = [
                "https://s.weibo.com/aisearch?q=%23%E6%BB%91%E9%9B%AA%E5%9C%BA%E4%BC%A0%E9%80%81%E5%B8%A6%E9%AA%A4%E5%81%9C%E6%9C%89%E4%BA%BA%E7%9B%B4%E6%8E%A5%E6%91%94%E5%87%BA%E5%8E%BB%23&Refer=weibo_aisearch"
            ]
        self._start_audit_once()

        for url in self.aisearch_urls:
            yield Request(
                url,
                callback=self.parse_aisearch_page,
                errback=self._handle_aisearch_page_error,
                meta={"aisearch_url": url, "run_id": self.run_id},
                dont_filter=True,
            )

    async def start(self):
        """
        兼容 Scrapy 2.13+，避免 start_requests() 弃用告警。
        """
        for req in self.start_requests():
            yield req

    # ===== 第一阶段：解析智搜页面 =====
    def parse_aisearch_page(self, response):
        selector = Selector(response.text)
        aisearch_url = response.meta.get("aisearch_url", response.url)

        context = self._extract_query_context(selector, aisearch_url)
        summary_data = self._extract_ai_summary(selector)
        if summary_data:
            summary_data["source"] = "html"

        reference_cards = selector.css('div.card-wrap[action-type="feed_list_item"]')
        references = [
            self._build_reference_stub(card, idx)
            for idx, card in enumerate(reference_cards, start=1)
        ]

        item = {
            "aisearch_url": aisearch_url,
            "query": context.get("query"),
            "ai_summary": summary_data,
            "references": references,
        }

        self.pending_results[aisearch_url] = item
        self._ensure_center_progress(aisearch_url, context.get("query"))

        if not context.get("query"):
            self._log_issue(
                event_code="CENTER_QUERY_MISSING",
                entity_type="ai_center",
                entity_id=aisearch_url,
                aisearch_url=aisearch_url,
                query=None,
                stage="entry",
                error_message="query is missing from aisearch page context",
                final_action="skip_center",
                retryable=False,
            )
            yield from self._finalize_aisearch_item(aisearch_url)
            return

        request_id = int(time.time())
        yield self._build_show_request(
            aisearch_url,
            context,
            loop_num=1,
            request_id=request_id,
            request_time=0,
            model="",
        )

    def parse_ai_summary(self, response):
        aisearch_url = response.meta.get("aisearch_url", response.url)
        context = response.meta.get("context", {})
        loop_num = response.meta.get("loop_num", 1)
        request_id = response.meta.get("request_id")
        request_time = response.meta.get("request_time", 0)
        model = response.meta.get("model", "")

        item = self.pending_results.get(aisearch_url)
        if not item:
            return

        data = self._parse_show_payload(response)
        if not data:
            self._log_issue(
                event_code="SHOW_PAYLOAD_INVALID",
                entity_type="ai_center",
                entity_id=aisearch_url,
                aisearch_url=aisearch_url,
                query=context.get("query") or item.get("query"),
                stage="show",
                status_code=response.status,
                error_message="show payload parse failed or empty",
                retryable=True,
                final_action="fallback_modules",
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            yield from self._schedule_modules_request(
                aisearch_url, context, item.get("ai_summary")
            )
            return

        response_status = data.get("status")
        next_request_time = (
            request_time
            or data.get("current_time")
            or data.get("request_time")
            or request_time
        )
        if response_status == 1 and loop_num < self.max_show_loops:
            next_model = data.get("model") or model
            yield self._build_show_request(
                aisearch_url,
                context,
                loop_num=loop_num + 1,
                request_id=request_id,
                request_time=next_request_time,
                model=next_model,
            )
            return

        summary = self._build_ai_summary(data, context)
        summary["source"] = "api"
        item["ai_summary"] = summary
        if data.get("page_id"):
            context = dict(context)
            context["page_id"] = data.get("page_id")

        citation_ids = summary.get("citation_mblogids") or []
        yield self._build_modules_request(aisearch_url, context, citation_ids)

    def parse_reference_modules(self, response):
        aisearch_url = response.meta.get("aisearch_url", response.url)
        context = response.meta.get("context", {})
        citation_ids = response.meta.get("citation_mblogids") or []
        retry_times = response.meta.get("modules_retry_times", 0)
        item = self.pending_results.get(aisearch_url)
        if not item:
            return

        # ★ 限流退避重试
        if response.status in (418, 429):
            self._log_issue(
                event_code="MODULES_RATELIMIT",
                entity_type="ai_center",
                entity_id=aisearch_url,
                aisearch_url=aisearch_url,
                query=context.get("query") or item.get("query"),
                stage="modules",
                status_code=response.status,
                error_message="modules API ratelimited",
                retryable=True,
                final_action="retrying" if retry_times < self.max_modules_retry else "skip_center",
                retry_times=retry_times,
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            retry = self._retry_modules(response.request, retry_times, is_ratelimit=True)
            if retry:
                yield retry
            else:
                yield from self._finalize_aisearch_item(aisearch_url)
            return

        # ★ 服务器错误退避重试
        if response.status >= 500:
            self._log_issue(
                event_code="MODULES_HTTP_5XX",
                entity_type="ai_center",
                entity_id=aisearch_url,
                aisearch_url=aisearch_url,
                query=context.get("query") or item.get("query"),
                stage="modules",
                status_code=response.status,
                error_message="modules API server error",
                retryable=True,
                final_action="retrying" if retry_times < self.max_modules_retry else "skip_center",
                retry_times=retry_times,
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            retry = self._retry_modules(response.request, retry_times)
            if retry:
                yield retry
            else:
                yield from self._finalize_aisearch_item(aisearch_url)
            return

        html = self._parse_modules_html(response)

        # ★ 如果返回的是 HTML 登录页（JSON 解析失败），记录日志后降级
        if html is None and "<html" in (response.text or "").lower()[:200]:
            self.logger.warning(
                f"[modules] 疑似 Cookie 失效，响应为 HTML（status={response.status}）: "
                f"{aisearch_url[:80]}"
            )
            self._log_issue(
                event_code="MODULES_HTML_LOGIN",
                entity_type="ai_center",
                entity_id=aisearch_url,
                aisearch_url=aisearch_url,
                query=context.get("query") or item.get("query"),
                stage="modules",
                status_code=response.status,
                error_message="modules returned html login page",
                retryable=True,
                final_action="degrade_to_cached_refs",
                retry_times=retry_times,
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )

        # ── 合并策略：citation_ids（全量）为基础 + HTML 卡片补充 bid ──
        card_stubs = []
        if html:
            selector = Selector(text=html)
            source_link = selector.css("a.zhisou_more_9000::attr(href)").get()
            if source_link and isinstance(item.get("ai_summary"), dict):
                item["ai_summary"]["source_link"] = source_link
            cards = selector.css('div.card-wrap[action-type="feed_list_item"]')
            card_stubs = [
                self._build_reference_stub(card, idx)
                for idx, card in enumerate(cards, start=1)
            ]

        references = []
        if citation_ids:
            # 1. 以 citation_ids（全量）为基础构建 references
            for idx, cid in enumerate(citation_ids, start=1):
                references.append({
                    "order": idx,
                    "mid": str(cid),
                    "bid": None,
                })
            # 2. 用卡片数据补充 bid / weibo_url / user_id
            if card_stubs:
                mid_to_stub = {}
                for stub in card_stubs:
                    if stub.get("mid"):
                        mid_to_stub[stub["mid"]] = stub
                for ref in references:
                    stub = mid_to_stub.get(ref.get("mid"))
                    if stub:
                        ref["bid"] = stub.get("bid")
                        ref["weibo_url"] = stub.get("weibo_url")
                        ref["user_id"] = stub.get("user_id")
                # 3. 追加卡片中 citation_ids 未覆盖的条目
                existing_mids = {r["mid"] for r in references if r.get("mid")}
                for stub in card_stubs:
                    if stub.get("mid") and stub["mid"] not in existing_mids:
                        references.append(stub)
        elif card_stubs:
            # 没有 citation_ids 时，卡片为唯一来源
            references = card_stubs
        elif item.get("references"):
            # 兜底：使用 item 中已有的 references
            references = item["references"]

        self._apply_citation_mapping(references, citation_ids)
        item["references"] = references

        # 进入第二阶段：抓取微博详情
        if self.fetch_tweet_details and references:
            tweet_requests = []
            for ref in references:
                # 优先使用 bid（字母 ID，可直接构造 API URL）
                # 没有 bid 时降级使用 mid（数字 ID，部分接口支持）
                req_id = ref.get("bid") or ref.get("mid")
                if req_id and req_id not in self.processed_tweets:
                    self.processed_tweets.add(req_id)
                    tweet_requests.append(self._build_tweet_request(req_id, aisearch_url, ref_context=ref))
            if tweet_requests:
                self.pending_counts[aisearch_url] = len(tweet_requests)
                progress = self._ensure_center_progress(aisearch_url, item.get("query"))
                progress["tweet_expected"] = len(tweet_requests)
                for req in tweet_requests:
                    yield req
            else:
                yield from self._finalize_aisearch_item(aisearch_url)
        else:
            if not references:
                self._log_issue(
                    event_code="CENTER_NO_REFERENCES",
                    entity_type="ai_center",
                    entity_id=aisearch_url,
                    aisearch_url=aisearch_url,
                    query=item.get("query"),
                    stage="modules",
                    error_message="no references after modules merge",
                    retryable=False,
                    final_action="emit_center_only",
                )
            yield from self._finalize_aisearch_item(aisearch_url)

    def handle_ai_summary_error(self, failure):
        aisearch_url = failure.request.meta.get("aisearch_url")
        context = failure.request.meta.get("context", {})
        if not aisearch_url:
            return
        self._log_issue(
            event_code="SHOW_NETWORK_ERROR",
            entity_type="ai_center",
            entity_id=aisearch_url,
            aisearch_url=aisearch_url,
            query=context.get("query"),
            stage="show",
            error_message=repr(getattr(failure, "value", failure))[:300],
            retryable=True,
            final_action="fallback_modules",
            account=failure.request.meta.get("account"),
            proxy_channel=self._extract_proxy_channel(failure.request.meta),
        )
        yield from self._schedule_modules_request(aisearch_url, context, None)

    def handle_modules_error(self, failure):
        """modules API 网络错误回调"""
        aisearch_url = failure.request.meta.get("aisearch_url")
        retry_times = failure.request.meta.get("modules_retry_times", 0)
        context = failure.request.meta.get("context", {})
        if not aisearch_url:
            return
        reason = repr(getattr(failure, "value", failure))
        self._log_issue(
            event_code=self._network_event_code(reason, stage="modules"),
            entity_type="ai_center",
            entity_id=aisearch_url,
            aisearch_url=aisearch_url,
            query=context.get("query"),
            stage="modules",
            error_message=reason[:300],
            retryable=True,
            final_action="retrying" if retry_times < self.max_modules_retry else "skip_center",
            retry_times=retry_times,
            account=failure.request.meta.get("account"),
            proxy_channel=self._extract_proxy_channel(failure.request.meta),
        )
        retry = self._retry_modules(failure.request, retry_times)
        if retry:
            yield retry
        else:
            self.logger.warning(
                f"[modules] network error, giving up: {aisearch_url[:80]} "
                f"reason={reason}"
            )
            self._add_retry_candidate(
                candidate_type="center_retry",
                entity_type="ai_center",
                entity_id=aisearch_url,
                aisearch_url=aisearch_url,
                query=context.get("query"),
                last_event_code=self._network_event_code(reason, stage="modules"),
                error_message=reason[:300],
            )
            yield from self._finalize_aisearch_item(aisearch_url)

    # ===== 第二阶段：抓取微博详情 =====
    def _build_tweet_request(
        self,
        mblogid: str,
        aisearch_url: str,
        retry_times: int = 0,
        ref_context: Optional[Dict[str, Any]] = None,
    ):
        """构建微博详情请求"""
        ref_context = ref_context or {}
        center_item = self.pending_results.get(aisearch_url) or {}
        url = f"{self.tweet_api_url}?id={mblogid}&is_all=1&ajwvr=6"
        headers = {
            "Referer": "https://weibo.com/",
            "X-Requested-With": "XMLHttpRequest",
        }
        return Request(
            url,
            callback=self.parse_tweet_detail,
            errback=self._handle_tweet_error,  # ★ 修复：防止网络错误导致 pending_counts 永不归零
            meta={
                "mblogid": mblogid,
                "aisearch_url": aisearch_url,
                "query": center_item.get("query"),
                "ref_mid": ref_context.get("mid"),
                "ref_bid": ref_context.get("bid"),
                "citation_order": ref_context.get("citation_order"),
                "tweet_retry_times": retry_times,
                "run_id": self.run_id,
                # dont_redirect=True: capture 302 in callback instead of RedirectMiddleware
                # following it to a login/HTML page that breaks json.loads
                "dont_redirect": True,
                "handle_httpstatus_list": [301, 302, 400, 401, 403, 404, 418, 429, 500, 502, 503, 504],
            },
            headers=headers,
            priority=100,
        )

    def parse_tweet_detail(self, response):
        """解析微博详情"""
        mblogid = response.meta.get("mblogid")
        aisearch_url = response.meta.get("aisearch_url")
        retry_times = response.meta.get("tweet_retry_times", 0)
        query = response.meta.get("query")
        ref_mid = response.meta.get("ref_mid")
        ref_bid = response.meta.get("ref_bid")
        citation_order = response.meta.get("citation_order")
        ref_context = {
            "mid": ref_mid,
            "bid": ref_bid,
            "citation_order": citation_order,
        }

        # ★ 限流退避重试
        if response.status in (418, 429) and retry_times < self.max_tweet_retry:
            delay = self._BACKOFF_DELAYS[min(retry_times, len(self._BACKOFF_DELAYS) - 1)]
            self._log_issue(
                event_code="TWEET_RATELIMIT",
                entity_type="tweet",
                entity_id=mblogid,
                aisearch_url=aisearch_url,
                query=query,
                citation_order=citation_order,
                mid=ref_mid if not (ref_bid and ref_bid == mblogid) else None,
                bid=ref_bid if ref_bid else (mblogid if mblogid and not str(mblogid).isdigit() else None),
                stage="tweet",
                status_code=response.status,
                error_message="tweet API ratelimited",
                retry_times=retry_times,
                retryable=True,
                final_action="retrying",
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            new_req = self._build_tweet_request(mblogid, aisearch_url, retry_times + 1, ref_context=ref_context)
            new_req = new_req.replace(meta={**new_req.meta, "retry_delay": delay}, dont_filter=True)
            yield new_req
            return
        if response.status in (418, 429):
            self._log_issue(
                event_code="TWEET_RATELIMIT_GIVEUP",
                entity_type="tweet",
                entity_id=mblogid,
                aisearch_url=aisearch_url,
                query=query,
                citation_order=citation_order,
                mid=ref_mid,
                bid=ref_bid,
                stage="tweet",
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
                aisearch_url=aisearch_url,
                query=query,
                mid=ref_mid,
                bid=ref_bid,
                citation_order=citation_order,
                status_code=response.status,
                error_message="tweet API ratelimited and retry exhausted",
                retry_times=retry_times,
                retryable=True,
                event_code="TWEET_RATELIMIT_GIVEUP",
            )
            yield from self._check_and_finalize(aisearch_url)
            return

        if response.status >= 500:
            if retry_times < self.max_tweet_retry:
                delay = self._BACKOFF_DELAYS[min(retry_times, len(self._BACKOFF_DELAYS) - 1)]
                self._log_issue(
                    event_code="TWEET_HTTP_5XX",
                    entity_type="tweet",
                    entity_id=mblogid,
                    aisearch_url=aisearch_url,
                    query=query,
                    citation_order=citation_order,
                    mid=ref_mid,
                    bid=ref_bid,
                    stage="tweet",
                    status_code=response.status,
                    error_message="tweet API server error",
                    retry_times=retry_times,
                    retryable=True,
                    final_action="retrying",
                    account=response.meta.get("account"),
                    proxy_channel=self._extract_proxy_channel(response.meta),
                )
                new_req = self._build_tweet_request(mblogid, aisearch_url, retry_times + 1, ref_context=ref_context)
                new_req = new_req.replace(meta={**new_req.meta, "retry_delay": delay}, dont_filter=True)
                yield new_req
                return
            self._log_issue(
                event_code="TWEET_HTTP_5XX_GIVEUP",
                entity_type="tweet",
                entity_id=mblogid,
                aisearch_url=aisearch_url,
                query=query,
                citation_order=citation_order,
                mid=ref_mid,
                bid=ref_bid,
                stage="tweet",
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
                aisearch_url=aisearch_url,
                query=query,
                mid=ref_mid,
                bid=ref_bid,
                citation_order=citation_order,
                status_code=response.status,
                error_message=response.text[:200],
                retry_times=retry_times,
                retryable=True,
                event_code="TWEET_HTTP_5XX_GIVEUP",
            )
            yield from self._check_and_finalize(aisearch_url)
            return

        try:
            data = json.loads(response.text)
        except json.JSONDecodeError:
            msg = response.text[:300]
            if response.status in (301, 302):
                location = response.headers.get(b"Location", b"").decode("utf-8", "ignore")
                self.logger.debug(f"Tweet {mblogid} redirected to {location!r} (inaccessible), skipping")
                msg = f"redirected to {location!r}"
            else:
                self.logger.warning(
                    f"Failed to parse tweet JSON for {mblogid} (status={response.status}): "
                    f"{msg!r}"
                )
            self._log_issue(
                event_code="TWEET_JSON_PARSE_FAIL",
                entity_type="tweet",
                entity_id=mblogid,
                aisearch_url=aisearch_url,
                query=query,
                citation_order=citation_order,
                mid=ref_mid,
                bid=ref_bid,
                stage="tweet",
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
                aisearch_url=aisearch_url,
                query=query,
                mid=ref_mid,
                bid=ref_bid,
                citation_order=citation_order,
                status_code=response.status,
                error_message=msg,
                retry_times=retry_times,
                retryable=response.status in (301, 302, 500, 502, 503, 504),
                event_code="TWEET_JSON_PARSE_FAIL",
            )
            yield from self._check_and_finalize(aisearch_url)
            return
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
                aisearch_url=aisearch_url,
                query=query,
                citation_order=citation_order,
                mid=ref_mid,
                bid=ref_bid,
                stage="tweet",
                status_code=response.status,
                error_code=error_code,
                error_message=error_message or str(list(data.keys()) if isinstance(data, dict) else type(data).__name__),
                retry_times=retry_times,
                retryable=retryable,
                final_action="skip_tweet",
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            self._mark_tweet_failure(
                mblogid=mblogid,
                aisearch_url=aisearch_url,
                query=query,
                mid=ref_mid,
                bid=ref_bid,
                citation_order=citation_order,
                status_code=response.status,
                error_code=error_code,
                error_message=error_message,
                retry_times=retry_times,
                retryable=retryable,
                event_code="TWEET_BIZ_ERROR",
            )
            yield from self._check_and_finalize(aisearch_url)
            return

        try:
            tweet = self._compact_tweet_info(data)
            tweet["crawl_source"] = "aisearch_reference"

            # ── 长文本 fallback：API 未直返完整内容时，请求 mobile 端获取 ──
            if tweet.get("isLongText") and not tweet.get("longTextExpanded"):
                bid = tweet.get("bid")
                if bid:
                    mobile_url = f"https://m.weibo.cn/detail/{bid}"
                    mobile_headers = {
                        "Referer": "https://m.weibo.cn/",
                        "User-Agent": (
                            "Mozilla/5.0 (iPhone; CPU iPhone OS 15_0 like Mac OS X) "
                            "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                            "Version/15.0 Mobile/15E148 Safari/604.1"
                        ),
                    }
                    yield Request(
                        mobile_url,
                        callback=self._parse_longtext_mobile,
                        errback=self._handle_longtext_error,
                        meta={
                            "tweet": tweet,
                            "aisearch_url": aisearch_url,
                            "mblogid": mblogid,
                        },
                        headers=mobile_headers,
                        priority=200,
                        dont_filter=True,
                    )
                    return  # pending_counts 不变，等 _parse_longtext_mobile 完成后 finalize

            # 正常输出流程
            yield from self._emit_tweet_and_finalize(tweet, aisearch_url, mblogid)
        except Exception as e:
            self.logger.error(f"Error parsing tweet {mblogid}: {e}")
            self._log_issue(
                event_code="TWEET_PARSE_EXCEPTION",
                entity_type="tweet",
                entity_id=mblogid,
                aisearch_url=aisearch_url,
                query=query,
                citation_order=citation_order,
                mid=ref_mid,
                bid=ref_bid,
                stage="tweet",
                status_code=response.status,
                error_message=repr(e)[:300],
                retry_times=retry_times,
                retryable=True,
                final_action="skip_tweet",
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            self._mark_tweet_failure(
                mblogid=mblogid,
                aisearch_url=aisearch_url,
                query=query,
                mid=ref_mid,
                bid=ref_bid,
                citation_order=citation_order,
                status_code=response.status,
                error_message=repr(e)[:300],
                retry_times=retry_times,
                retryable=True,
                event_code="TWEET_PARSE_EXCEPTION",
            )
            yield from self._check_and_finalize(aisearch_url)

    def _emit_tweet_and_finalize(self, tweet, aisearch_url, mblogid):
        """输出 tweet item + 可选 user 请求 + finalize 归零"""
        cache_key = tweet.get("bid") or tweet.get("mid") or mblogid
        query = (self.pending_results.get(aisearch_url) or {}).get("query")
        self.tweet_details_cache[cache_key] = tweet
        self.stats["tweet_count"] += 1
        self._mark_tweet_success(
            mblogid=mblogid,
            aisearch_url=aisearch_url,
            query=query,
            mid=tweet.get("mid"),
            bid=tweet.get("bid"),
            user_id=tweet.get("user_id"),
        )

        yield {"_output_type": "tweet_detail", "_compact": True, **tweet}

        if self.fetch_user_details:
            user_id = tweet.get("user_id")
            if user_id and user_id not in self.processed_users:
                self.processed_users.add(user_id)
                self.pending_counts[aisearch_url] = (
                    self.pending_counts.get(aisearch_url, 1) + 1
                )
                yield self._build_user_request(
                    user_id,
                    aisearch_url,
                    query=query,
                    source_mid=tweet.get("mid"),
                    source_bid=tweet.get("bid"),
                )

        yield from self._check_and_finalize(aisearch_url)

    def _parse_longtext_mobile(self, response):
        """mobile 端长文本解析回调（参照 tweet_by_tweet_id.py）"""
        tweet = response.meta["tweet"]
        aisearch_url = response.meta["aisearch_url"]
        mblogid = response.meta["mblogid"]
        content = extract_longtext_from_mobile(response.text)
        if content:
            tweet["content"] = content
            tweet["longTextExpanded"] = True
        yield from self._emit_tweet_and_finalize(tweet, aisearch_url, mblogid)

    def _handle_longtext_error(self, failure):
        """longtext 请求网络错误 errback，确保 pending_counts 正确归零"""
        tweet = failure.request.meta.get("tweet", {})
        aisearch_url = failure.request.meta.get("aisearch_url")
        mblogid = failure.request.meta.get("mblogid", "?")
        reason = repr(getattr(failure, "value", failure))
        self.logger.warning(f"[longtext] mobile fetch failed for {mblogid}: {reason}")
        self._log_issue(
            event_code=self._network_event_code(reason, stage="longtext"),
            entity_type="tweet",
            entity_id=mblogid,
            aisearch_url=aisearch_url,
            query=(self.pending_results.get(aisearch_url) or {}).get("query"),
            mid=tweet.get("mid"),
            bid=tweet.get("bid"),
            user_id=tweet.get("user_id"),
            stage="longtext",
            error_message=reason[:300],
            retryable=True,
            final_action="fallback_emit_partial_tweet",
            account=failure.request.meta.get("account"),
            proxy_channel=self._extract_proxy_channel(failure.request.meta),
        )
        # 即使长文本获取失败，也要输出 tweet（只是 longTextExpanded 为 false）
        yield from self._emit_tweet_and_finalize(tweet, aisearch_url, mblogid)

    def _handle_tweet_error(self, failure):
        """★ tweet 请求网络错误 errback，防止 pending_counts 永不归零"""
        mblogid = failure.request.meta.get("mblogid", "?")
        aisearch_url = failure.request.meta.get("aisearch_url")
        retry_times = failure.request.meta.get("tweet_retry_times", 0)
        query = failure.request.meta.get("query")
        ref_mid = failure.request.meta.get("ref_mid")
        ref_bid = failure.request.meta.get("ref_bid")
        citation_order = failure.request.meta.get("citation_order")
        ref_context = {
            "mid": ref_mid,
            "bid": ref_bid,
            "citation_order": citation_order,
        }
        reason = repr(getattr(failure, "value", failure))
        event_code = self._network_event_code(reason, stage="tweet")
        self._log_issue(
            event_code=event_code,
            entity_type="tweet",
            entity_id=mblogid,
            aisearch_url=aisearch_url,
            query=query,
            citation_order=citation_order,
            mid=ref_mid,
            bid=ref_bid,
            stage="tweet",
            error_message=reason[:300],
            retry_times=retry_times,
            retryable=True,
            final_action="retrying" if retry_times < self.max_tweet_retry else "skip_tweet",
            account=failure.request.meta.get("account"),
            proxy_channel=self._extract_proxy_channel(failure.request.meta),
        )
        if retry_times < self.max_tweet_retry:
            delay = self._BACKOFF_DELAYS[min(retry_times, len(self._BACKOFF_DELAYS) - 1)]
            new_req = self._build_tweet_request(
                mblogid, aisearch_url, retry_times + 1, ref_context=ref_context
            )
            new_req = new_req.replace(meta={**new_req.meta, "retry_delay": delay}, dont_filter=True)
            yield new_req
        else:
            self.logger.warning(f"[tweet] network error giving up mblogid={mblogid}: {reason[:80]}")
            self._mark_tweet_failure(
                mblogid=mblogid,
                aisearch_url=aisearch_url,
                query=query,
                mid=ref_mid,
                bid=ref_bid,
                citation_order=citation_order,
                error_message=reason[:300],
                retry_times=retry_times,
                retryable=True,
                event_code=event_code,
            )
            yield from self._check_and_finalize(aisearch_url)

    # ===== 第三阶段：抓取用户详情 =====
    def _build_user_request(
        self,
        user_id: str,
        aisearch_url: str,
        retry_times: int = 0,
        query: Optional[str] = None,
        source_mid: Optional[str] = None,
        source_bid: Optional[str] = None,
    ):
        """构建用户详情请求"""
        url = f"{self.user_api_url}?uid={user_id}"
        headers = {
            "Referer": f"https://weibo.com/u/{user_id}",
            "X-Requested-With": "XMLHttpRequest",
        }
        return Request(
            url,
            callback=self.parse_user_detail,
            errback=self._handle_user_error,  # ★ 修复：防止网络错误导致 pending_counts 永不归零
            meta={
                "user_id": user_id,
                "aisearch_url": aisearch_url,
                "query": query or (self.pending_results.get(aisearch_url) or {}).get("query"),
                "source_mid": source_mid,
                "source_bid": source_bid,
                "user_retry_times": retry_times,
                "run_id": self.run_id,
                # dont_redirect=True: capture 302 in callback instead of following to login page
                "dont_redirect": True,
                "handle_httpstatus_list": [301, 302, 400, 401, 403, 404, 418, 429, 500, 502, 503, 504],
            },
            headers=headers,
            priority=50,
        )

    def parse_user_detail(self, response):
        """解析用户详情"""
        user_id = response.meta.get("user_id")
        aisearch_url = response.meta.get("aisearch_url")
        retry_times = response.meta.get("user_retry_times", 0)
        query = response.meta.get("query")
        source_mid = response.meta.get("source_mid")
        source_bid = response.meta.get("source_bid")

        # ★ 限流退避重试
        if response.status in (418, 429) and retry_times < self.max_user_retry:
            delay = self._BACKOFF_DELAYS[min(retry_times, len(self._BACKOFF_DELAYS) - 1)]
            self._log_issue(
                event_code="USER_RATELIMIT",
                entity_type="user",
                entity_id=user_id,
                aisearch_url=aisearch_url,
                query=query,
                mid=source_mid,
                bid=source_bid,
                user_id=user_id,
                stage="user",
                status_code=response.status,
                error_message="user API ratelimited",
                retry_times=retry_times,
                retryable=True,
                final_action="retrying",
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            new_req = self._build_user_request(
                user_id,
                aisearch_url,
                retry_times + 1,
                query=query,
                source_mid=source_mid,
                source_bid=source_bid,
            )
            new_req = new_req.replace(meta={**new_req.meta, "retry_delay": delay}, dont_filter=True)
            yield new_req
            return
        if response.status in (418, 429):
            self._log_issue(
                event_code="USER_RATELIMIT_GIVEUP",
                entity_type="user",
                entity_id=user_id,
                aisearch_url=aisearch_url,
                query=query,
                mid=source_mid,
                bid=source_bid,
                user_id=user_id,
                stage="user",
                status_code=response.status,
                error_message="user API ratelimited and retry exhausted",
                retry_times=retry_times,
                retryable=True,
                final_action="skip_user",
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            self._mark_user_failure(
                user_id=user_id,
                aisearch_url=aisearch_url,
                query=query,
                mid=source_mid,
                bid=source_bid,
                status_code=response.status,
                error_message="user API ratelimited and retry exhausted",
                retry_times=retry_times,
                retryable=True,
                event_code="USER_RATELIMIT_GIVEUP",
            )
            yield from self._check_and_finalize(aisearch_url)
            return

        if response.status >= 500:
            if retry_times < self.max_user_retry:
                delay = self._BACKOFF_DELAYS[min(retry_times, len(self._BACKOFF_DELAYS) - 1)]
                self._log_issue(
                    event_code="USER_HTTP_5XX",
                    entity_type="user",
                    entity_id=user_id,
                    aisearch_url=aisearch_url,
                    query=query,
                    mid=source_mid,
                    bid=source_bid,
                    user_id=user_id,
                    stage="user",
                    status_code=response.status,
                    error_message="user API server error",
                    retry_times=retry_times,
                    retryable=True,
                    final_action="retrying",
                    account=response.meta.get("account"),
                    proxy_channel=self._extract_proxy_channel(response.meta),
                )
                new_req = self._build_user_request(
                    user_id,
                    aisearch_url,
                    retry_times + 1,
                    query=query,
                    source_mid=source_mid,
                    source_bid=source_bid,
                )
                new_req = new_req.replace(meta={**new_req.meta, "retry_delay": delay}, dont_filter=True)
                yield new_req
                return
            self._log_issue(
                event_code="USER_HTTP_5XX_GIVEUP",
                entity_type="user",
                entity_id=user_id,
                aisearch_url=aisearch_url,
                query=query,
                mid=source_mid,
                bid=source_bid,
                user_id=user_id,
                stage="user",
                status_code=response.status,
                error_message=response.text[:200],
                retry_times=retry_times,
                retryable=True,
                final_action="skip_user",
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            self._mark_user_failure(
                user_id=user_id,
                aisearch_url=aisearch_url,
                query=query,
                mid=source_mid,
                bid=source_bid,
                status_code=response.status,
                error_message=response.text[:200],
                retry_times=retry_times,
                retryable=True,
                event_code="USER_HTTP_5XX_GIVEUP",
            )
            yield from self._check_and_finalize(aisearch_url)
            return

        try:
            data = json.loads(response.text)
        except json.JSONDecodeError:
            msg = response.text[:300]
            if response.status in (301, 302):
                location = response.headers.get(b"Location", b"").decode("utf-8", "ignore")
                self.logger.debug(f"User {user_id} redirected to {location!r} (inaccessible), skipping")
                msg = f"redirected to {location!r}"
            else:
                self.logger.warning(
                    f"Failed to parse user JSON for {user_id} (status={response.status}): "
                    f"{msg!r}"
                )
            self._log_issue(
                event_code="USER_JSON_PARSE_FAIL",
                entity_type="user",
                entity_id=user_id,
                aisearch_url=aisearch_url,
                query=query,
                mid=source_mid,
                bid=source_bid,
                user_id=user_id,
                stage="user",
                status_code=response.status,
                error_message=msg,
                retry_times=retry_times,
                retryable=response.status in (301, 302, 500, 502, 503, 504),
                final_action="skip_user",
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            self._mark_user_failure(
                user_id=user_id,
                aisearch_url=aisearch_url,
                query=query,
                mid=source_mid,
                bid=source_bid,
                status_code=response.status,
                error_message=msg,
                retry_times=retry_times,
                retryable=response.status in (301, 302, 500, 502, 503, 504),
                event_code="USER_JSON_PARSE_FAIL",
            )
            yield from self._check_and_finalize(aisearch_url)
            return
        user_block = data.get("data", {})
        if not user_block or "user" not in user_block:
            error_code = data.get("error_code") if isinstance(data, dict) else None
            error_message = data.get("message") if isinstance(data, dict) else None
            retryable = self._is_retryable_business_error(error_code, error_message)
            self.logger.warning(
                f"Invalid/empty user data for {user_id} (status={response.status}): "
                f"keys={list(data.keys()) if isinstance(data, dict) else type(data).__name__!r}"
            )
            self._log_issue(
                event_code="USER_BIZ_ERROR",
                entity_type="user",
                entity_id=user_id,
                aisearch_url=aisearch_url,
                query=query,
                mid=source_mid,
                bid=source_bid,
                user_id=user_id,
                stage="user",
                status_code=response.status,
                error_code=error_code,
                error_message=error_message or str(list(data.keys()) if isinstance(data, dict) else type(data).__name__),
                retry_times=retry_times,
                retryable=retryable,
                final_action="skip_user",
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            self._mark_user_failure(
                user_id=user_id,
                aisearch_url=aisearch_url,
                query=query,
                mid=source_mid,
                bid=source_bid,
                status_code=response.status,
                error_code=error_code,
                error_message=error_message,
                retry_times=retry_times,
                retryable=retryable,
                event_code="USER_BIZ_ERROR",
            )
            yield from self._check_and_finalize(aisearch_url)
            return

        try:
            user_data = user_block["user"]
            user = self._compact_user_info(user_data)
            user["crawl_source"] = "aisearch_reference"
            self.user_details_cache[user_id] = user
            self.stats["user_count"] += 1
            self._mark_user_success(
                user_id=user_id,
                aisearch_url=aisearch_url,
                query=query,
                mid=source_mid,
                bid=source_bid,
            )

            # 输出用户详情
            yield {"_output_type": "user_detail", "_compact": True, **user}

        except Exception as e:
            self.logger.error(f"Error parsing user {user_id}: {e}")
            self._log_issue(
                event_code="USER_PARSE_EXCEPTION",
                entity_type="user",
                entity_id=user_id,
                aisearch_url=aisearch_url,
                query=query,
                mid=source_mid,
                bid=source_bid,
                user_id=user_id,
                stage="user",
                status_code=response.status,
                error_message=repr(e)[:300],
                retry_times=retry_times,
                retryable=True,
                final_action="skip_user",
                account=response.meta.get("account"),
                proxy_channel=self._extract_proxy_channel(response.meta),
            )
            self._mark_user_failure(
                user_id=user_id,
                aisearch_url=aisearch_url,
                query=query,
                mid=source_mid,
                bid=source_bid,
                status_code=response.status,
                error_message=repr(e)[:300],
                retry_times=retry_times,
                retryable=True,
                event_code="USER_PARSE_EXCEPTION",
            )

        yield from self._check_and_finalize(aisearch_url)

    def _handle_user_error(self, failure):
        """★ user 请求网络错误 errback，防止 pending_counts 永不归零"""
        user_id = failure.request.meta.get("user_id", "?")
        aisearch_url = failure.request.meta.get("aisearch_url")
        retry_times = failure.request.meta.get("user_retry_times", 0)
        query = failure.request.meta.get("query")
        source_mid = failure.request.meta.get("source_mid")
        source_bid = failure.request.meta.get("source_bid")
        reason = repr(getattr(failure, "value", failure))
        event_code = self._network_event_code(reason, stage="user")
        self._log_issue(
            event_code=event_code,
            entity_type="user",
            entity_id=user_id,
            aisearch_url=aisearch_url,
            query=query,
            mid=source_mid,
            bid=source_bid,
            user_id=user_id,
            stage="user",
            error_message=reason[:300],
            retry_times=retry_times,
            retryable=True,
            final_action="retrying" if retry_times < self.max_user_retry else "skip_user",
            account=failure.request.meta.get("account"),
            proxy_channel=self._extract_proxy_channel(failure.request.meta),
        )
        if retry_times < self.max_user_retry:
            delay = self._BACKOFF_DELAYS[min(retry_times, len(self._BACKOFF_DELAYS) - 1)]
            new_req = self._build_user_request(
                user_id,
                aisearch_url,
                retry_times + 1,
                query=query,
                source_mid=source_mid,
                source_bid=source_bid,
            )
            new_req = new_req.replace(meta={**new_req.meta, "retry_delay": delay}, dont_filter=True)
            yield new_req
        else:
            self.logger.warning(f"[user] network error giving up user_id={user_id}: {reason[:80]}")
            self._mark_user_failure(
                user_id=user_id,
                aisearch_url=aisearch_url,
                query=query,
                mid=source_mid,
                bid=source_bid,
                error_message=reason[:300],
                retry_times=retry_times,
                retryable=True,
                event_code=event_code,
            )
            yield from self._check_and_finalize(aisearch_url)

    # ===== 完成处理 =====
    def _check_and_finalize(self, aisearch_url: str):
        """减少在途计数，归零后输出中心文件"""
        if aisearch_url not in self.pending_results:
            return
        count = self.pending_counts.get(aisearch_url, 1) - 1
        if count <= 0:
            self.pending_counts.pop(aisearch_url, None)
            yield from self._finalize_aisearch_item(aisearch_url)
        else:
            self.pending_counts[aisearch_url] = count

    def _finalize_aisearch_item(self, aisearch_url: str):
        """完成智搜条目的处理，输出中心文件"""
        item = self.pending_results.get(aisearch_url)
        if not item:
            return

        # 构建精简的中心文件条目
        center_item = self._build_center_item(item)
        self.stats["aisearch_count"] += 1

        progress = self._ensure_center_progress(aisearch_url, item.get("query"))
        progress["ref_count"] = center_item.get("ref_count", 0)
        center_key = f"{aisearch_url}"
        if center_key not in self._final_center_entities:
            self._final_center_entities.add(center_key)

            tweet_expected = int(progress.get("tweet_expected", 0))
            tweet_success = int(progress.get("tweet_success", 0))
            tweet_failed = int(progress.get("tweet_failed", 0))
            user_success = int(progress.get("user_success", 0))
            user_failed = int(progress.get("user_failed", 0))
            issue_count = int(progress.get("issue_count", 0))

            if (
                tweet_failed == 0
                and user_failed == 0
                and (not self.fetch_tweet_details or tweet_expected == 0 or tweet_success >= tweet_expected)
            ):
                final_status = "success"
            elif tweet_success > 0 or user_success > 0:
                final_status = "partial"
            else:
                final_status = "failed"

            self.audit_logger.log_entity_status(
                {
                    "entity_type": "ai_center",
                    "entity_id": aisearch_url,
                    "status": final_status,
                    "aisearch_url": aisearch_url,
                    "query": item.get("query"),
                    "stage": "center_finalize",
                    "metrics": {
                        "ref_count": center_item.get("ref_count", 0),
                        "tweet_expected": tweet_expected,
                        "tweet_success": tweet_success,
                        "tweet_failed": tweet_failed,
                        "user_success": user_success,
                        "user_failed": user_failed,
                        "issue_count": issue_count,
                    },
                }
            )

        yield {"_output_type": "aisearch_center", "_compact": True, **center_item}

        self._cleanup_state(aisearch_url)

    def _build_center_item(self, item: Dict) -> Dict:
        """构建精简的智搜中心条目"""
        ai_summary = item.get("ai_summary", {})
        references = item.get("references", [])

        # 精简ai_summary
        compact_summary = {
            "query": ai_summary.get("query"),
            "status": ai_summary.get("status"),
            "model": ai_summary.get("model"),
            "text": ai_summary.get("text"),
            "think": ai_summary.get("think"),
            "reference_num": ai_summary.get("reference_num"),
        }

        # 只保留引用ID列表和引用顺序
        # mid = 数字型ID（直接来自 API 或 citation scheme）
        # bid = 字母型ID（来自 HTML 卡片解析，可能为 None）
        compact_refs = []
        for ref in references:
            compact_ref = {
                "mid": ref.get("mid"),
                "bid": ref.get("bid"),
                "citation_order": ref.get("citation_order"),
                "is_cited": ref.get("is_cited", False),
            }
            compact_refs.append(compact_ref)

        return {
            "aisearch_url": item.get("aisearch_url"),
            "query": item.get("query"),
            "ai_summary": compact_summary,
            "references": compact_refs,
            "ref_count": len(compact_refs),
        }

    # ===== 运行级审计日志 =====
    def _handle_aisearch_page_error(self, failure):
        aisearch_url = failure.request.meta.get("aisearch_url", failure.request.url)
        query = parse_qs(urlparse(aisearch_url).query).get("q", [None])[0]
        if query:
            query = unquote(query)
        reason = repr(getattr(failure, "value", failure))
        event_code = self._network_event_code(reason, stage="entry")
        self._log_issue(
            event_code=event_code,
            entity_type="ai_center",
            entity_id=aisearch_url,
            aisearch_url=aisearch_url,
            query=query,
            stage="entry",
            error_message=reason[:300],
            retryable=True,
            final_action="skip_center",
            account=failure.request.meta.get("account"),
            proxy_channel=self._extract_proxy_channel(failure.request.meta),
        )
        self.audit_logger.log_entity_status(
            {
                "entity_type": "ai_center",
                "entity_id": aisearch_url,
                "status": "failed",
                "aisearch_url": aisearch_url,
                "query": query,
                "stage": "entry",
                "error_message": reason[:300],
            }
        )
        self._add_retry_candidate(
            candidate_type="center_retry",
            entity_type="ai_center",
            entity_id=aisearch_url,
            aisearch_url=aisearch_url,
            query=query,
            last_event_code=event_code,
            error_message=reason[:300],
        )

    def _ensure_center_progress(self, aisearch_url: str, query: Optional[str] = None) -> Dict[str, Any]:
        progress = self.center_progress.get(aisearch_url)
        if not progress:
            progress = {
                "query": query,
                "tweet_expected": 0,
                "tweet_success": 0,
                "tweet_failed": 0,
                "user_success": 0,
                "user_failed": 0,
                "issue_count": 0,
                "ref_count": 0,
            }
            self.center_progress[aisearch_url] = progress
        elif query and not progress.get("query"):
            progress["query"] = query
        return progress

    def _extract_proxy_channel(self, meta: Dict[str, Any]) -> Optional[str]:
        proxy_url = (meta or {}).get("bound_proxy") or (meta or {}).get("proxy")
        if not proxy_url or not isinstance(proxy_url, str):
            return None
        match = re.search(r":(\d+)@", proxy_url)
        if not match:
            return None
        return match.group(1)

    def _network_event_code(self, reason: str, stage: str) -> str:
        reason = reason or ""
        stage_prefix = (stage or "network").upper()
        if "Proxy Setup Failed" in reason or "TunnelError" in reason:
            return f"{stage_prefix}_PROXY_TUNNEL_ERROR"
        return f"{stage_prefix}_NETWORK_ERROR"

    def _is_retryable_business_error(self, error_code, error_message) -> bool:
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

    def _log_issue(self, **payload):
        if not self.audit_started:
            self._start_audit_once()
        aisearch_url = payload.get("aisearch_url")
        query = payload.get("query")
        if aisearch_url:
            progress = self._ensure_center_progress(aisearch_url, query)
            if not payload.get("query") and progress.get("query"):
                payload["query"] = progress.get("query")
            progress["issue_count"] = int(progress.get("issue_count", 0)) + 1
        self.audit_logger.log_issue(payload)

    def _add_retry_candidate(self, **payload):
        if not self.audit_started:
            self._start_audit_once()
        self.audit_logger.log_retry_candidate(payload)

    def _mark_tweet_success(
        self,
        mblogid: str,
        aisearch_url: str,
        query: Optional[str],
        mid: Optional[str],
        bid: Optional[str],
        user_id: Optional[str],
    ):
        progress = self._ensure_center_progress(aisearch_url, query)
        progress["tweet_success"] = int(progress.get("tweet_success", 0)) + 1

        key = f"{aisearch_url}|{mblogid}"
        if key in self._final_tweet_entities:
            return
        self._final_tweet_entities.add(key)
        self.audit_logger.log_entity_status(
            {
                "entity_type": "tweet",
                "entity_id": mblogid,
                "status": "success",
                "aisearch_url": aisearch_url,
                "query": query,
                "mid": mid,
                "bid": bid,
                "user_id": user_id,
                "stage": "tweet_emit",
            }
        )

    def _mark_tweet_failure(
        self,
        mblogid: str,
        aisearch_url: str,
        query: Optional[str],
        mid: Optional[str],
        bid: Optional[str],
        citation_order: Optional[int],
        status_code: Optional[int] = None,
        error_code: Optional[Any] = None,
        error_message: Optional[str] = None,
        retry_times: int = 0,
        retryable: bool = False,
        event_code: Optional[str] = None,
    ):
        progress = self._ensure_center_progress(aisearch_url, query)
        progress["tweet_failed"] = int(progress.get("tweet_failed", 0)) + 1

        key = f"{aisearch_url}|{mblogid}"
        if key in self._final_tweet_entities:
            return
        self._final_tweet_entities.add(key)

        self.audit_logger.log_entity_status(
            {
                "entity_type": "tweet",
                "entity_id": mblogid,
                "status": "failed",
                "aisearch_url": aisearch_url,
                "query": query,
                "citation_order": citation_order,
                "mid": mid,
                "bid": bid,
                "stage": "tweet_finalize",
                "status_code": status_code,
                "error_code": error_code,
                "error_message": error_message,
                "retry_times": retry_times,
            }
        )

        if retryable:
            self._add_retry_candidate(
                candidate_type="tweet_retry",
                entity_type="tweet",
                entity_id=mblogid,
                aisearch_url=aisearch_url,
                query=query,
                citation_order=citation_order,
                mid=mid,
                bid=bid,
                last_event_code=event_code,
                status_code=status_code,
                error_code=error_code,
                error_message=error_message,
            )

    def _mark_user_success(
        self,
        user_id: str,
        aisearch_url: str,
        query: Optional[str],
        mid: Optional[str],
        bid: Optional[str],
    ):
        progress = self._ensure_center_progress(aisearch_url, query)
        progress["user_success"] = int(progress.get("user_success", 0)) + 1

        key = f"{aisearch_url}|{user_id}"
        if key in self._final_user_entities:
            return
        self._final_user_entities.add(key)
        self.audit_logger.log_entity_status(
            {
                "entity_type": "user",
                "entity_id": user_id,
                "status": "success",
                "aisearch_url": aisearch_url,
                "query": query,
                "mid": mid,
                "bid": bid,
                "user_id": user_id,
                "stage": "user_emit",
            }
        )

    def _mark_user_failure(
        self,
        user_id: str,
        aisearch_url: str,
        query: Optional[str],
        mid: Optional[str],
        bid: Optional[str],
        status_code: Optional[int] = None,
        error_code: Optional[Any] = None,
        error_message: Optional[str] = None,
        retry_times: int = 0,
        retryable: bool = False,
        event_code: Optional[str] = None,
    ):
        progress = self._ensure_center_progress(aisearch_url, query)
        progress["user_failed"] = int(progress.get("user_failed", 0)) + 1

        key = f"{aisearch_url}|{user_id}"
        if key in self._final_user_entities:
            return
        self._final_user_entities.add(key)

        self.audit_logger.log_entity_status(
            {
                "entity_type": "user",
                "entity_id": user_id,
                "status": "failed",
                "aisearch_url": aisearch_url,
                "query": query,
                "mid": mid,
                "bid": bid,
                "user_id": user_id,
                "stage": "user_finalize",
                "status_code": status_code,
                "error_code": error_code,
                "error_message": error_message,
                "retry_times": retry_times,
            }
        )

        if retryable:
            self._add_retry_candidate(
                candidate_type="user_retry",
                entity_type="user",
                entity_id=user_id,
                aisearch_url=aisearch_url,
                query=query,
                mid=mid,
                bid=bid,
                user_id=user_id,
                last_event_code=event_code,
                status_code=status_code,
                error_code=error_code,
                error_message=error_message,
            )

    # ===== 数据精简方法 =====
    def _compact_tweet_info(self, data: Dict) -> Dict:
        """精简微博信息，去除冗余字段"""
        # ── ID 字段：mid（数字）和 bid（字母），均直接取自 API 返回值 ──
        mid_val = str(data.get("mid", ""))
        bid_val = data.get("mblogid", "")

        # ── longText 展开：先判断是否有长文本，若有则覆盖 content 并标记 expanded ──
        long_text = data.get("longText") or {}
        if isinstance(long_text, dict) and long_text.get("longTextContent"):
            content_val = long_text["longTextContent"].replace("\u200b", "").strip()
            long_text_expanded = True
        elif data.get("longTextContent"):
            content_val = str(data["longTextContent"]).replace("\u200b", "").strip()
            long_text_expanded = True
        else:
            content_val = self._extract_content(data)
            long_text_expanded = False

        # isLongText：API 返回 True 且存在 continue_tag 时表示平台认定为长文本
        is_long_text = bool(data.get("isLongText") and "continue_tag" in data)

        tweet = {
            "mid": mid_val,
            "bid": bid_val,
            "created_at": self._parse_time_compact(data.get("created_at")),
            "content": content_val,
            "isLongText": is_long_text,
            "longTextExpanded": long_text_expanded,
            "is_retweet": False,
            "ip_location": data.get("region_name"),
            "reposts_count": data.get("reposts_count", 0),
            "comments_count": data.get("comments_count", 0),
            "attitudes_count": data.get("attitudes_count", 0),
            "reads_count": data.get("reads_count"),
            "source": self._extract_source(data.get("source", "")),
            "pic_num": data.get("pic_num", 0),
            "user_id": str(data.get("user", {}).get("id", "")),
        }

        # 图片URL（精简格式）
        pic_ids = data.get("pic_ids", [])
        if pic_ids:
            tweet["pic_urls"] = [
                f"https://wx1.sinaimg.cn/orj960/{pic_id}" for pic_id in pic_ids[:9]
            ]

        # 视频信息（精简）
        page_info = data.get("page_info", {})
        if page_info and page_info.get("object_type") == "video":
            media_info = page_info.get("media_info", {})
            if media_info:
                tweet["video_url"] = media_info.get("stream_url")

        # 转发信息：同时保留数字 mid 和字母 bid
        if "retweeted_status" in data:
            retweet = data["retweeted_status"]
            tweet["is_retweet"] = True
            tweet["retweet_mid"] = str(retweet.get("mid", ""))
            tweet["retweet_bid"] = retweet.get("mblogid", "")

        # 移除空值（布尔值 False 保留，数字 0 保留）
        return {
            k: v for k, v in tweet.items()
            if v is not None and v != ""
        }

    def _compact_user_info(self, data: Dict) -> Dict:
        """精简用户信息，去除冗余字段"""
        user = {
            "user_id": str(data.get("id", "")),
            "screen_name": data.get("screen_name"),
            "avatar_hd": data.get("avatar_hd"),
            "description": data.get("description"),
            "verified": data.get("verified", False),
            "followers_count": data.get("followers_count", 0),
            "friends_count": data.get("friends_count", 0),
            "statuses_count": data.get("statuses_count", 0),
            "gender": data.get("gender"),
            "location": data.get("location"),
        }

        if user["verified"]:
            user["verified_type"] = data.get("verified_type")
            user["verified_reason"] = data.get("verified_reason")

        # 移除空值
        return {k: v for k, v in user.items() if v is not None and v != ""}

    def _parse_time_compact(self, time_str) -> Optional[str]:
        """精简时间解析"""
        if not time_str:
            return None
        try:
            from dateutil.parser import parse

            return parse(time_str).strftime("%Y-%m-%d %H:%M:%S")
        except:
            return str(time_str)

    def _extract_content(self, data: Dict) -> str:
        """提取微博正文，优先使用长文本"""
        # 优先使用长文本
        long_text = data.get("longText", {})
        if isinstance(long_text, dict) and long_text.get("longTextContent"):
            return long_text["longTextContent"].replace("\u200b", "").strip()

        if data.get("longTextContent"):
            return data["longTextContent"].replace("\u200b", "").strip()

        # 使用原始文本
        text_raw = data.get("text_raw", "")
        if text_raw:
            return text_raw.replace("\u200b", "").strip()

        # 清理HTML标签
        text = data.get("text", "")
        if text:
            text = re.sub(r"<br\s*/?>", "\n", text)
            text = re.sub(r"<[^>]+>", "", text)
            import html

            text = html.unescape(text).replace("\u200b", "").strip()
            return text

        return ""

    def _extract_source(self, source: str) -> str:
        """提取来源文本"""
        if not source:
            return ""
        match = re.search(r">(.*?)</a>", source)
        return match.group(1) if match else source

    # ===== 辅助方法（保留原有逻辑） =====
    def _cleanup_state(self, aisearch_url: str):
        self.pending_results.pop(aisearch_url, None)
        self.pending_counts.pop(aisearch_url, None)
        self.center_progress.pop(aisearch_url, None)

    def _extract_query_context(self, selector: Selector, aisearch_url: str) -> Dict:
        context = {
            "query": None,
            "page_id": "",
            "query_id": "",
            "uid": "",
            "feed_cate": "",
            "conversation_id": "",
        }
        node = selector.css("ai-tab")
        if node:
            node = node[0]
        else:
            node = selector.css("div.zhisou_tab")
            node = node[0] if node else None
        if node:
            context["query"] = unquote(node.attrib.get("data-q", "")).strip() or None
            context["page_id"] = node.attrib.get("data-pageid", "") or ""
            context["query_id"] = node.attrib.get("data-queryid", "") or ""
            context["uid"] = node.attrib.get("data-uid", "") or ""
            context["feed_cate"] = node.attrib.get("data-feedcate", "") or ""
        if not context["query"]:
            parsed = urlparse(aisearch_url)
            query_value = parse_qs(parsed.query).get("q")
            if query_value:
                context["query"] = unquote(query_value[0]).strip()
        parsed = urlparse(aisearch_url)
        context["conversation_id"] = parse_qs(parsed.query).get(
            "conversation_id", [""]
        )[0]
        return context

    def _build_show_request(
        self,
        aisearch_url: str,
        context: Dict,
        loop_num: int,
        request_id: int,
        request_time: int,
        model: str,
    ):
        params = {
            "query": context.get("query", ""),
            "content_type": "loop",
            "request_id": str(request_id),
            "request_time": str(request_time),
            "search_source": "default_init",
            "sid": "pc_search",
            "vstyle": "1",
            "cot": "1",
            "loop_num": str(loop_num),
        }
        if context.get("page_id"):
            params["page_id"] = context["page_id"]
        if context.get("query_id"):
            params["query_id"] = context["query_id"]
        if model:
            params["model"] = model
        headers = {
            "Referer": aisearch_url,
            "Origin": "https://s.weibo.com",
            "X-Requested-With": "XMLHttpRequest",
        }
        return FormRequest(
            self.show_api_url,
            formdata=params,
            callback=self.parse_ai_summary,
            errback=self.handle_ai_summary_error,
            headers=headers,
            meta={
                "aisearch_url": aisearch_url,
                "context": dict(context),
                "loop_num": loop_num,
                "request_id": request_id,
                "request_time": request_time,
                "model": model,
                "run_id": self.run_id,
            },
            dont_filter=True,
        )

    def _build_modules_request(
        self, aisearch_url: str, context: Dict, citation_mblogids: List[str],
        retry_times: int = 0,
    ):
        params = {"q": context.get("query", ""), "page_id": context.get("page_id", "")}
        if context.get("conversation_id"):
            params["conversation_id"] = context["conversation_id"]
        headers = {
            "Referer": aisearch_url,
            "Origin": "https://s.weibo.com",
            "X-Requested-With": "XMLHttpRequest",
        }
        return FormRequest(
            self.modules_api_url,
            formdata=params,
            callback=self.parse_reference_modules,
            errback=self.handle_modules_error,  # ★ 新增 errback
            headers=headers,
            meta={
                "aisearch_url": aisearch_url,
                "context": dict(context),
                "citation_mblogids": citation_mblogids,
                "modules_retry_times": retry_times,
                "run_id": self.run_id,
            },
            dont_filter=True,
        )

    def _retry_modules(self, request, retry_times: int, is_ratelimit: bool = False):
        """构建 modules API 退避重试请求，超限返回 None"""
        if retry_times >= self.max_modules_retry:
            return None
        delay = 30.0 if is_ratelimit else self._BACKOFF_DELAYS[min(retry_times, len(self._BACKOFF_DELAYS) - 1)]
        new_meta = dict(request.meta)
        new_meta["modules_retry_times"] = retry_times + 1
        new_meta["retry_delay"] = delay
        self.logger.debug(
            f"[modules] retry {retry_times + 1}/{self.max_modules_retry} "
            f"delay={delay:.0f}s {'(ratelimit)' if is_ratelimit else ''}"
        )
        return request.replace(meta=new_meta, dont_filter=True)

    def _schedule_modules_request(
        self, aisearch_url: str, context: Dict, summary: Optional[Dict]
    ):
        if not context.get("query"):
            self._log_issue(
                event_code="CENTER_QUERY_MISSING",
                entity_type="ai_center",
                entity_id=aisearch_url,
                aisearch_url=aisearch_url,
                query=None,
                stage="modules",
                error_message="query missing when scheduling modules",
                retryable=False,
                final_action="skip_center",
            )
            item = self.pending_results.get(aisearch_url)
            if item:
                yield from self._finalize_aisearch_item(aisearch_url)
            self._cleanup_state(aisearch_url)
            return
        citation_ids = []
        if isinstance(summary, dict):
            citation_ids = summary.get("citation_mblogids") or []
        yield self._build_modules_request(aisearch_url, context, citation_ids)

    def _parse_show_payload(self, response) -> Optional[Dict]:
        try:
            payload = json.loads(response.text)
        except Exception:
            self.logger.warning(
                f"failed to parse aisearch summary json. url: {response.url}"
            )
            return None
        if not isinstance(payload, dict):
            return None
        if any(
            key in payload
            for key in ("msg", "msg_format", "reference_num", "link_list", "mid_list")
        ):
            return payload
        data = payload.get("data")
        if isinstance(data, dict):
            return data
        return None

    def _parse_modules_html(self, response) -> Optional[str]:
        try:
            payload = json.loads(response.text)
        except Exception:
            self.logger.warning(
                f"failed to parse aisearch module json. url: {response.url}"
            )
            return None
        if not isinstance(payload, dict):
            return None
        data = payload.get("data") or {}
        if isinstance(data, dict):
            nested = data.get("data") or {}
            if isinstance(nested, dict) and nested.get("html"):
                return nested.get("html")
            if data.get("html"):
                return data.get("html")
        if payload.get("html"):
            return payload.get("html")
        return None

    def _build_ai_summary(self, data: Dict, context: Dict) -> Dict:
        msg = data.get("msg")
        citations, citation_mblogids = self._extract_citations(data)
        return {
            "query": context.get("query"),
            "status": data.get("status"),
            "status_stage": data.get("status_stage"),
            "model": data.get("model"),
            "version": data.get("version"),
            "page_id": data.get("page_id"),
            "analysis_time": data.get("analysis_time"),
            "apply_info": data.get("apply_info"),
            "msg_format": data.get("msg_format"),
            "raw": msg,
            "text": self._extract_plain_text(msg),
            "think": self._extract_think_text(msg),
            "reference_num": data.get("reference_num"),
            "link_list": data.get("link_list"),
            "mid_list": data.get("mid_list"),
            "citations": citations,
            "citation_mblogids": citation_mblogids,
        }

    def _extract_plain_text(self, msg: Optional[str]) -> Optional[str]:
        if not msg:
            return None
        cleaned = re.sub(r"<think>.*?</think>", "", msg, flags=re.S)
        cleaned = cleaned.replace("<think>", "").replace("</think>", "")
        if "<" in cleaned and ">" in cleaned:
            text = Selector(text=cleaned).xpath("string(.)").get()
        else:
            text = cleaned
        return text.strip() if text else None

    def _extract_think_text(self, msg: Optional[str]) -> Optional[str]:
        if not msg:
            return None
        match = re.search(r"<think>(.*?)</think>", msg, flags=re.S)
        if not match:
            return None
        text = Selector(text=match.group(1)).xpath("string(.)").get()
        return text.strip() if text else None

    def _extract_citations(self, data: Dict) -> (List[Dict], List[str]):
        citations = []
        mblogids = []
        show_ctrl = data.get("show_ctrl") or {}
        quote_filter = show_ctrl.get("quote") if isinstance(show_ctrl, dict) else {}
        msg_citations, msg_ids = self._extract_citations_from_msg(
            data.get("msg"), quote_filter
        )
        citations.extend(msg_citations)
        mblogids.extend(msg_ids)
        link_list = data.get("link_list")
        if isinstance(link_list, list):
            for entry in link_list:
                scheme = None
                if isinstance(entry, dict):
                    scheme = (
                        entry.get("scheme") or entry.get("url") or entry.get("link")
                    )
                elif isinstance(entry, str):
                    scheme = entry
                mblogid = self._extract_mblogid_from_scheme(scheme)
                if mblogid:
                    mblogids.append(str(mblogid))
        mid_list = data.get("mid_list")
        if isinstance(mid_list, list):
            for mid in mid_list:
                if mid:
                    mblogids.append(str(mid))
        mblogids.extend(self._extract_mblogids_from_msg(data.get("msg")))
        return citations, self._dedupe_keep_order(mblogids)

    def _extract_citations_from_msg(
        self, msg: Optional[str], quote_filter: Optional[Dict]
    ) -> (List[Dict], List[str]):
        if not msg:
            return [], []
        citations = []
        mblogids = []
        blocks = re.findall(r"```wbCustomBlock\s*({.*?)\s*```", msg, flags=re.S)
        for block in blocks:
            try:
                data = json.loads(block)
            except Exception:
                continue
            block_type = data.get("type")
            block_data = data.get("data") or {}
            if block_type == "quoted":
                quote_list = block_data.get("quote_list") or []
                if not isinstance(quote_list, list):
                    continue
                for entry in quote_list:
                    if not isinstance(entry, dict):
                        continue
                    scheme = entry.get("scheme")
                    mblogid = self._extract_mblogid_from_scheme(scheme)
                    if mblogid and self._is_quote_blocked(mblogid, quote_filter):
                        continue
                    citations.append(
                        {
                            "scheme": scheme,
                            "mblogid": str(mblogid) if mblogid else None,
                            "name": entry.get("name"),
                            "index": entry.get("index"),
                            "label": entry.get("label"),
                        }
                    )
                    if mblogid:
                        mblogids.append(str(mblogid))
            elif block_type == "midquoted":
                scheme = block_data.get("scheme")
                mblogid = self._extract_mblogid_from_scheme(scheme)
                if mblogid and self._is_quote_blocked(mblogid, quote_filter):
                    continue
                citations.append(
                    {
                        "scheme": scheme,
                        "mblogid": str(mblogid) if mblogid else None,
                        "name": block_data.get("name"),
                    }
                )
                if mblogid:
                    mblogids.append(str(mblogid))
        return citations, mblogids

    def _is_quote_blocked(self, mblogid: str, quote_filter: Optional[Dict]) -> bool:
        if not quote_filter:
            return False
        info = quote_filter.get(str(mblogid)) or quote_filter.get(mblogid) or {}
        try:
            return int(info.get("blacked", 0)) == 1
        except Exception:
            return False

    def _extract_mblogids_from_msg(self, msg: Optional[str]) -> List[str]:
        if not msg:
            return []
        return re.findall(r"mblogid=([A-Za-z0-9]+)", msg)

    def _dedupe_keep_order(self, values: List[str]) -> List[str]:
        seen = set()
        result = []
        for value in values:
            if not value:
                continue
            value = str(value)
            if value in seen:
                continue
            seen.add(value)
            result.append(value)
        return result

    def _apply_citation_mapping(self, references: List[Dict], citation_ids: List[str]):
        if not references or not citation_ids:
            return
        # citation_ids 中的值可能是数字 mid（来自 AI summary link_list）
        citation_index = {
            str(cid): idx for idx, cid in enumerate(citation_ids, start=1) if cid
        }
        for ref in references:
            # 优先用 mid（数字）匹配；其次用 bid（字母）转换后匹配
            ref_mid = ref.get("mid")
            ref_bid = ref.get("bid")

            # 1. 用 mid 直接命中
            if ref_mid and str(ref_mid) in citation_index:
                ref["is_cited"] = True
                ref["citation_order"] = citation_index[str(ref_mid)]
                continue

            # 2. 用 bid 直接命中（citation_ids 里也可能含字母 bid）
            if ref_bid and str(ref_bid) in citation_index:
                ref["is_cited"] = True
                ref["citation_order"] = citation_index[str(ref_bid)]
                continue

            # 3. 将 bid 转换为数字 mid 后尝试命中
            if ref_bid and ref_bid.isalnum() and not ref_bid.isdigit():
                try:
                    numeric_mid = str(url_to_mid(ref_bid))
                except Exception:
                    numeric_mid = None
                if numeric_mid and numeric_mid in citation_index:
                    ref["is_cited"] = True
                    ref["citation_order"] = citation_index[numeric_mid]

    def _extract_ai_summary(self, selector: Selector) -> Dict:
        container = selector.css(".ai_module") or selector.css(".card-ai-search_box")
        summary_node = selector.css("div.card-ai-search_content")
        content_html = summary_node.get() if summary_node else None
        content_text = (
            summary_node.xpath("string(.)").get().strip() if summary_node else None
        )
        time_text = self._search_time_text(container)
        cot_text = self._extract_cot(content_text)
        source_link = selector.css("a.zhisou_more_9000::attr(href)").get()
        return {
            "generated_at": time_text,
            "cot": cot_text,
            "content_html": content_html,
            "content_text": content_text,
            "source_link": source_link,
        }

    def _extract_cot(self, content_text: Optional[str]) -> Optional[List[str]]:
        if not content_text:
            return None
        parts = [p.strip() for p in re.split(r"\s{2,}|\n+", content_text) if p.strip()]
        if len(parts) <= 1:
            return None
        return parts

    def _search_time_text(self, container_selection) -> Optional[str]:
        if not container_selection:
            return None
        html = "".join(container_selection.xpath(".//text()").getall())
        match = re.search(r"20\d{2}[年\-]\d{1,2}[月\-]\d{1,2}\s*\d{0,2}:?\d{0,2}", html)
        return match.group(0) if match else None

    def _build_reference_stub(self, card: Selector, order: int) -> Dict:
        status_url = self._extract_status_url(card)
        uid = self._extract_uid_from_card(card, status_url)
        # bid：字母型 ID（从 HTML 卡片 URL 中直接解析，来源可靠）
        bid = self._extract_mblogid_from_url(status_url)
        # mid：由 bid 算法转换，仅作备用（优先以 API 直接返回的数字 mid 为准）
        mid = None
        if bid:
            try:
                mid = str(url_to_mid(bid))
            except Exception:
                pass
        return {
            "order": order,
            "weibo_url": status_url,
            "bid": bid,
            "mid": mid,
            "user_id": uid,
        }

    def _extract_status_url(self, card: Selector) -> Optional[str]:
        hrefs = card.xpath(".//a/@href").getall()
        for href in hrefs:
            match = re.search(r"(?:https?:)?//weibo.com/(\d+)/(\w+)", href)
            if match:
                url = match.group(0)
                return f"https:{url}" if url.startswith("//") else url
        return None

    def _extract_mblogid_from_url(self, url: Optional[str]) -> Optional[str]:
        if not url:
            return None
        match = re.search(r"weibo.com/\d+/([A-Za-z0-9]+)", url)
        return match.group(1) if match else None

    def _extract_mblogid_from_scheme(self, scheme: Optional[str]) -> Optional[str]:
        if not scheme:
            return None
        match = re.search(r"mblogid=([A-Za-z0-9]+)", scheme)
        return match.group(1) if match else None

    def _extract_uid_from_card(
        self, card: Selector, status_url: Optional[str]
    ) -> Optional[str]:
        if status_url:
            match = re.search(r"weibo.com/(\d+)/", status_url)
            if match:
                return match.group(1)
        name_link = card.css("a.name::attr(href)").get()
        if name_link:
            uid_match = re.search(r"/(\d+)", name_link)
            if uid_match:
                return uid_match.group(1)
        return None

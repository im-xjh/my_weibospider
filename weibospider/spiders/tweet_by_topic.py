"""
微博话题热门微博爬虫

目标URL格式：https://s.weibo.com/weibo?q=%23话题名%23&xsort=hot
（%23 为 # 的 URL 编码，微博用 #话题# 标识话题搜索）

功能：
- 按热门顺序抓取话题下的微博，并记录每条微博的 rank（热门排序位置）
- 支持在代码中直接写入话题列表（DEFAULT_TOPICS）
- 支持从外部文件（纯文本 / JSONL）批量读取话题
- 抓取微博详情 + 发布者用户信息
- 长文本自动补全（先尝试 API，再 fallback 到移动端页面）
- ★ 断点续爬：基于 SQLite checkpoint，重启后自动跳过已完成话题
- ★ 正确完成判定：搜索页翻完 + 所有微博详情处理完 → 才算 done
- ★ 指数退避重试 + 418/429 限流专项处理
- ★ 失败日志拆分为话题级和微博详情级

输出字段说明（tweet item）：
  rank           - 该微博在整个话题热门排序中的位置（从 1 开始）
  topic          - 所属话题名（不含 # 号）
  _id / mblogid  - 微博 ID
  content        - 正文
  user           - 发布者信息（来自 parse_user_info）
  ... 其余字段同 common.parse_tweet_info
"""

import json
import os
import re
import datetime
from pathlib import Path
from urllib.parse import quote

from scrapy import Spider, Request

from spiders.common import parse_tweet_info, extract_longtext_from_mobile
from checkpoint import CrawlCheckpoint

# 指数退避延迟表（秒）：第1次重试2s，第2次5s，依此类推
_BACKOFF_DELAYS = [2, 5, 10, 20, 30]


class TweetSpiderByTopic(Spider):
    """话题热门微博爬虫（含 rank 字段、断点续爬、退避重试）"""

    name = "tweet_spider_by_topic"
    handle_httpstatus_list = [
        301, 302, 400, 401, 403, 404, 418, 429, 500, 502, 503, 504,
    ]

    # 微博搜索每个话题最多 50 页
    max_page = 50
    max_search_retry = 5
    max_api_retry = 1     # 删除/私密微博重试无效，减少无谓等待
    max_empty_retry = 4   # 空页重试（middleware 已负责 Cookie 冷却等待）

    # =====================================================================
    # ★ 在此处直接填写话题名（支持有/无 # 号，支持中英文）
    # =====================================================================
    DEFAULT_TOPICS = [
        "蔡磊渐冻症病情接近终末期",
    ]

    CUSTOM_SETTINGS_INPUT = {
        "file_path": "",
        "field_name": "topic",
    }

    custom_settings = {
        "ITEM_PIPELINES": {
            "pipelines_topic.TopicSpiderPipeline": 300,
        }
    }

    # -----------------------------------------------------------------
    # 初始化
    # -----------------------------------------------------------------
    def __init__(
        self, ids_to_process=None, is_single=False, single_id=None, *args, **kwargs
    ):
        super().__init__(*args, **kwargs)
        self.topics: list = ids_to_process or []
        self.is_single = is_single
        self.single_id = single_id

        # 每个话题的全局 rank 计数器
        self._rank_counter: dict[str, int] = {}

        # 并行话题窗口
        self._pending_topics: list = []
        self._active_topic_count: int = 0
        self.max_concurrent_topics = 12  # 并行话题窗口（同时处理的话题数）

        # ★ 完成判定：search_done 标记搜索页是否翻完，pending_detail_count 记录待处理详情数
        self._search_done: dict[str, bool] = {}
        self._pending_detail_count: dict[str, int] = {}

        # 失败记录
        self._failed_topics: dict[str, dict] = {}
        self._failed_details: list[dict] = []   # ★ 新增：微博详情级失败
        self._succeeded_topics: set[str] = set()

        # 进度
        self._topics_done_count: int = 0
        self._total_topics: int = 0
        self._start_time = None

        # ★ Checkpoint（路径：output/crawl_checkpoint.db）
        db_path = os.path.join(
            os.path.dirname(__file__), '..', 'output', 'crawl_checkpoint.db'
        )
        self.checkpoint = CrawlCheckpoint(db_path)

    # -----------------------------------------------------------------
    # 外部文件加载（由 run_topic_spider.py 调用）
    # -----------------------------------------------------------------
    @classmethod
    def load_inputs(cls, file_path=None):
        """从外部文件读取话题列表（纯文本 / JSONL）。"""
        target_file = file_path or cls.CUSTOM_SETTINGS_INPUT.get("file_path", "")
        target_field = cls.CUSTOM_SETTINGS_INPUT.get("field_name", "topic")

        if not target_file or not os.path.isfile(target_file):
            return []

        seen: set[str] = set()
        topics: list = []

        with open(target_file, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                try:
                    data = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    data = None

                if isinstance(data, dict):
                    topic_name = (
                        data.get(target_field)
                        or data.get("title")
                        or data.get("name")
                        or data.get("keyword")
                        or data.get("topic")
                    )
                    if topic_name:
                        topic_name = str(topic_name).strip().strip("#").strip()
                    if not topic_name or topic_name in seen:
                        continue
                    seen.add(topic_name)
                    topics.append(topic_name)
                else:
                    topic_name = line.strip().strip("#").strip()
                    if topic_name and topic_name not in seen:
                        seen.add(topic_name)
                        topics.append(topic_name)

        return topics

    # -----------------------------------------------------------------
    # 辅助：动态读取 Cookie 数量
    # -----------------------------------------------------------------
    @staticmethod
    def _count_cookies() -> int:
        cookies_path = os.path.join(os.path.dirname(__file__), '..', 'cookies.json')
        try:
            with open(cookies_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            count = sum(1 for item in data if item.get('cookie'))
            return max(count, 1)
        except Exception:
            return 5

    # -----------------------------------------------------------------
    # 起始请求
    # -----------------------------------------------------------------
    def start_requests(self):
        if not self.topics:
            self.topics = list(self.DEFAULT_TOPICS)

        all_topics = list(self.topics)

        # ★ 断点续爬：过滤已完成话题
        done_topics = self.checkpoint.get_done_topics()
        filtered = [
            entry for entry in all_topics
            if (entry if isinstance(entry, str) else entry.get('topic', ''))
            not in done_topics
        ]
        skipped = len(all_topics) - len(filtered)
        if skipped > 0:
            self.logger.info(
                f"[checkpoint] 断点恢复：跳过已完成 {skipped} 个话题，"
                f"剩余 {len(filtered)} 个待抓取"
            )

        # ★ 将所有待处理话题预标记为 running（崩溃后可识别未完成）
        for entry in filtered:
            topic = entry if isinstance(entry, str) else entry.get('topic', '')
            if topic:
                self.checkpoint.mark_running(topic)

        initial_batch = filtered[:self.max_concurrent_topics]
        self._pending_topics = filtered[self.max_concurrent_topics:]
        self._active_topic_count = len(initial_batch)
        self._total_topics = len(filtered)
        self._topics_done_count = 0

        import time as _time
        self._start_time = _time.time()

        self.logger.info(
            f"[topic] 并行话题窗口={self.max_concurrent_topics}，"
            f"共 {self._total_topics} 个话题待抓取"
        )

        for idx, entry in enumerate(initial_batch):
            yield from self._make_topic_start_request(entry, idx)

    def _make_topic_start_request(self, entry, idx: int = 0):
        """为单个话题生成第一页请求。"""
        if isinstance(entry, dict):
            topic = entry.get("topic", "").strip().strip("#").strip()
            start_url = entry.get("url", "")
            if not start_url:
                start_url = self._build_topic_url(topic, page=1)
            else:
                if "page=" not in start_url:
                    start_url += "&page=1"
        else:
            topic = str(entry).strip().strip("#").strip()
            start_url = self._build_topic_url(topic, page=1)

        if not topic:
            return

        # 初始化话题状态
        self._rank_counter[topic] = 0
        self._search_done[topic] = False
        self._pending_detail_count[topic] = 0

        short = topic[:20] + '...' if len(topic) > 20 else topic
        self.logger.info(
            f"[topic] ▶ 开始: {short!r}  "
            f"({self._topics_done_count}/{self._total_topics} 已完成，"
            f"队列剩余 {len(self._pending_topics)})"
        )
        yield Request(
            start_url,
            callback=self.parse,
            meta={
                "topic": topic,
                "page": 1,
                "search_retry_times": 0,
                "empty_retry_times": 0,
            },
            errback=self._handle_search_error,
            priority=1000 - idx,
        )

    # -----------------------------------------------------------------
    # 话题搜索结果页解析
    # -----------------------------------------------------------------
    def parse(self, response, **kwargs):
        topic = response.meta.get("topic", "")
        page = response.meta.get("page", 1)

        # ★ 418/429 限流：长退避，不计入普通重试次数
        if response.status in (418, 429):
            retry = self._retry_search(
                response.request,
                f"http_status={response.status}",
                is_ratelimit=True,
            )
            if retry:
                yield retry
            else:
                yield from self._on_search_done(
                    topic, success=False, reason=f"http_status={response.status}"
                )
            return

        if response.status >= 400:
            retry = self._retry_search(
                response.request, f"http_status={response.status}"
            )
            if retry:
                yield retry
            else:
                yield from self._on_search_done(
                    topic, success=False, reason=f"http_status={response.status}"
                )
            return

        html = response.text

        if "<p>抱歉，未找到相关结果。</p>" in html:
            self.logger.info(f"[topic] no result: topic={topic!r} page={page}")
            yield from self._on_search_done(topic, success=True)
            return

        from_blocks = re.findall(r'<div class="from"\s+>(.*?)</div>', html, re.DOTALL)
        tweet_ids: list[str] = []
        for block in from_blocks:
            ids = re.findall(r'weibo\.com/\d+/(.+?)\?refer_flag=1001030103_" ', block)
            tweet_ids.extend(ids)

        if not tweet_ids:
            yield from self._handle_empty_page(response)
            return

        # ★ 先 yield 下一页请求（高优先级），确保翻页不被详情请求阻塞
        next_anchor = re.search(r'<a href="(.*?)" class="next">下一页</a>', html)
        next_page_num = page + 1
        if next_anchor and next_page_num <= self.max_page:
            next_url = "https://s.weibo.com" + next_anchor.group(1)
            next_meta = dict(response.meta)
            next_meta["page"] = next_page_num
            next_meta["search_retry_times"] = 0
            next_meta["empty_retry_times"] = 0
            yield Request(
                next_url,
                callback=self.parse,
                meta=next_meta,
                errback=self._handle_search_error,
                priority=1000,
            )
        elif next_page_num > self.max_page:
            self.logger.info(f"[topic] max_page reached, search done. topic={topic!r}")
            yield from self._on_search_done(topic, success=True)
        else:
            # 无下一页按钮：最后一页
            self.logger.info(
                f"[topic] last page reached, search done. topic={topic!r} page={page}"
            )
            yield from self._on_search_done(topic, success=True)

        # ★ 先记录待处理详情数，再 yield 请求（保证计数不会出现 0 的瞬间）
        for tweet_id in tweet_ids:
            self._rank_counter[topic] = self._rank_counter.get(topic, 0) + 1
            rank = self._rank_counter[topic]
            self._pending_detail_count[topic] = (
                self._pending_detail_count.get(topic, 0) + 1
            )

            api_url = (
                f"https://weibo.com/ajax/statuses/show?id={tweet_id}&is_all=1&ajwvr=6"
            )
            api_meta = dict(response.meta)
            api_meta["rank"] = rank
            api_meta["debug_label"] = "show_api"
            api_meta["api_retry_times"] = 0
            yield Request(
                api_url,
                callback=self.parse_tweet,
                meta=api_meta,
                priority=100,
                headers={
                    "Referer": "https://weibo.com/",
                    "X-Requested-With": "XMLHttpRequest",
                },
                errback=self._handle_api_error,
            )

    # -----------------------------------------------------------------
    # 微博详情解析
    # -----------------------------------------------------------------
    def parse_tweet(self, response):
        topic = response.meta.get("topic", "")
        rank = response.meta.get("rank", 0)

        # ★ 418/429 限流
        if response.status in (418, 429):
            retry = self._retry_api(
                response.request,
                f"http_status={response.status}",
                is_ratelimit=True,
            )
            if retry:
                yield retry
            else:
                self._log_failed_detail(
                    topic, response.request.url, rank,
                    f"http_status={response.status}"
                )
                yield from self._on_detail_done(topic)
            return

        if response.status >= 400:
            retry = self._retry_api(response.request, f"http_status={response.status}")
            if retry:
                yield retry
            else:
                self._log_failed_detail(
                    topic, response.request.url, rank,
                    f"http_status={response.status}"
                )
                yield from self._on_detail_done(topic)
            return

        try:
            data = json.loads(response.text)
        except Exception as exc:
            retry = self._retry_api(response.request, f"json_error={exc}")
            if retry:
                yield retry
            else:
                self._log_failed_detail(
                    topic, response.request.url, rank, f"json_error={exc}"
                )
                yield from self._on_detail_done(topic)
            return

        item = parse_tweet_info(data)
        item["topic"] = topic
        item["rank"] = rank

        if topic:
            self._succeeded_topics.add(topic)
            self._failed_topics.pop(topic, None)

        # 长文本补全（API 优先）
        long_text = data.get("longText") or {}
        if isinstance(long_text, dict) and long_text.get("longTextContent"):
            item["content"] = long_text["longTextContent"]
            item["longTextExpanded"] = True
        elif data.get("longTextContent"):
            item["content"] = data["longTextContent"]
            item["longTextExpanded"] = True

        if item["isLongText"] and not item.get("longTextExpanded"):
            # fallback：移动端长文本页
            mobile_url = f"https://m.weibo.cn/detail/{item['mblogid']}"
            yield Request(
                mobile_url,
                callback=self.parse_longtext_mobile,
                meta={
                    **response.meta,
                    "item": item,
                    "debug_label": "longtext_mobile",
                    "longtext_retry_times": 0,
                },
                headers={
                    "Referer": "https://m.weibo.cn/",
                    "User-Agent": (
                        "Mozilla/5.0 (iPhone; CPU iPhone OS 15_0 like Mac OS X) "
                        "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                        "Version/15.0 Mobile/15E148 Safari/604.1"
                    ),
                },
                priority=200,
                errback=self._handle_longtext_error,
            )
            # ★ 不在此处调用 _on_detail_done，等长文本处理完再调
        else:
            yield item
            yield from self._on_detail_done(topic)  # ★

    # -----------------------------------------------------------------
    # 移动端长文本页解析
    # -----------------------------------------------------------------
    def parse_longtext_mobile(self, response):
        topic = response.meta.get("topic", "")

        if response.status >= 400:
            retry = self._retry_api(
                response.request,
                f"http_status={response.status}",
                retry_key="longtext_retry_times",
            )
            if retry:
                yield retry
            else:
                # 降级：直接输出截断文本
                yield response.meta["item"]
                yield from self._on_detail_done(topic)  # ★
            return

        item = response.meta["item"]
        content = extract_longtext_from_mobile(response.text)
        if content:
            item["content"] = content
            item["longTextExpanded"] = True
        yield item
        yield from self._on_detail_done(topic)  # ★

    # -----------------------------------------------------------------
    # 辅助：URL 构造
    # -----------------------------------------------------------------
    def _build_topic_url(self, topic: str, page: int = 1) -> str:
        encoded = quote(topic, safe="")
        return f"https://s.weibo.com/weibo?q=%23{encoded}%23&xsort=hot&page={page}"

    # -----------------------------------------------------------------
    # ★ 核心：完成判定逻辑
    # -----------------------------------------------------------------
    def _on_search_done(self, topic: str, success: bool = True, reason: str = ""):
        """话题搜索页全部翻完（或失败放弃）后调用。"""
        if not success and topic not in self._succeeded_topics:
            existing = self._failed_topics.get(topic)
            if existing:
                existing.setdefault('reasons', []).append(reason)
            else:
                self._failed_topics[topic] = {
                    'topic': topic,
                    'reason': reason[:200],
                    'reasons': [reason],
                }

        self._search_done[topic] = True

        # 如果已无待处理详情（话题无数据 or 全部已处理完），立刻标记完成
        if self._pending_detail_count.get(topic, 0) == 0:
            yield from self._do_topic_fully_done(topic)
        # 否则等待最后一个 _on_detail_done 触发

    def _on_detail_done(self, topic: str):
        """一条微博详情（含长文本补全）处理完成后调用。"""
        if topic not in self._pending_detail_count:
            return
        self._pending_detail_count[topic] = max(
            0, self._pending_detail_count[topic] - 1
        )
        if (
            self._pending_detail_count[topic] == 0
            and self._search_done.get(topic, False)
        ):
            yield from self._do_topic_fully_done(topic)

    def _do_topic_fully_done(self, topic: str):
        """话题真正完成（搜索结束 + 所有详情处理完）时调用。"""
        self._active_topic_count -= 1
        self._topics_done_count += 1

        # ★ 持久化完成状态
        self.checkpoint.mark_done(topic)

        # ★ 释放已完成话题的内存
        self._rank_counter.pop(topic, None)
        self._search_done.pop(topic, None)
        self._pending_detail_count.pop(topic, None)

        # 进度日志
        import time as _time
        elapsed = _time.time() - (self._start_time or _time.time())
        elapsed_min = elapsed / 60
        speed = self._topics_done_count / elapsed_min if elapsed_min > 0 else 0
        remaining = self._total_topics - self._topics_done_count
        eta_min = remaining / speed if speed > 0 else float('inf')

        if eta_min == float('inf'):
            eta_str = "--"
        elif eta_min > 60:
            eta_str = f"{eta_min/60:.1f}h"
        else:
            eta_str = f"{eta_min:.0f}min"

        self.logger.info(
            f"[topic] ✓ 完成: {self._topics_done_count}/{self._total_topics}  "
            f"速度 {speed:.1f} 话题/min  预计剩余 {eta_str}"
        )

        # 启动下一个话题
        if self._pending_topics:
            next_entry = self._pending_topics.pop(0)
            self._active_topic_count += 1
            yield from self._make_topic_start_request(next_entry)

    # -----------------------------------------------------------------
    # 辅助：退避延迟
    # -----------------------------------------------------------------
    @staticmethod
    def _backoff_delay(retry_times: int) -> float:
        return _BACKOFF_DELAYS[min(retry_times, len(_BACKOFF_DELAYS) - 1)]

    # -----------------------------------------------------------------
    # 辅助：重试
    # -----------------------------------------------------------------
    def _retry_search(
        self, request, reason: str, is_ratelimit: bool = False
    ):
        times = request.meta.get("search_retry_times", 0)
        if times >= self.max_search_retry:
            self.logger.debug(
                f"[search] retries exhausted, reason={reason}, url={request.url}"
            )
            return None
        meta = dict(request.meta)
        meta["search_retry_times"] = times + 1
        delay = 30.0 if is_ratelimit else self._backoff_delay(times)
        meta["retry_delay"] = delay
        self.logger.debug(
            f"[search] retry {meta['search_retry_times']}/{self.max_search_retry}"
            f" delay={delay:.0f}s reason={reason[:60]}"
        )
        return request.replace(meta=meta, dont_filter=True)

    def _retry_api(
        self,
        request,
        reason: str,
        retry_key: str = "api_retry_times",
        is_ratelimit: bool = False,
    ):
        times = request.meta.get(retry_key, 0)
        if times >= self.max_api_retry:
            self.logger.debug(
                f"[api] retries exhausted, reason={reason}, url={request.url}"
            )
            return None
        meta = dict(request.meta)
        meta[retry_key] = times + 1
        delay = 30.0 if is_ratelimit else self._backoff_delay(times)
        meta["retry_delay"] = delay
        self.logger.debug(
            f"[api] retry {meta[retry_key]}/{self.max_api_retry}"
            f" delay={delay:.0f}s reason={reason[:60]}"
        )
        return request.replace(meta=meta, dont_filter=True)

    # 空页退避序列（秒）——middleware 已处理 Cookie 冷却，spider 层只需短暂停
    _EMPTY_PAGE_DELAYS = [3, 5, 10, 15]

    def _handle_empty_page(self, response):
        meta = dict(response.meta)
        topic = meta.get("topic", "")
        empty_times = meta.get("empty_retry_times", 0)
        if empty_times < self.max_empty_retry:
            delay = self._EMPTY_PAGE_DELAYS[min(empty_times, len(self._EMPTY_PAGE_DELAYS) - 1)]
            meta["empty_retry_times"] = empty_times + 1
            meta["search_retry_times"] = 0
            meta["retry_delay"] = delay
            self.logger.debug(
                f"[search] empty page retry {meta['empty_retry_times']}/{self.max_empty_retry}"
                f" delay={delay}s topic={topic} page={meta.get('page')}"
            )
            yield response.request.replace(meta=meta, dont_filter=True)
        else:
            self.logger.info(
                f"[search] empty page limit reached, search done."
                f" topic={topic} page={meta.get('page')}"
            )
            yield from self._on_search_done(topic, success=True)

    def _handle_search_error(self, failure):
        retry = self._retry_search(
            failure.request, repr(getattr(failure, "value", failure))
        )
        if retry:
            yield retry
        else:
            topic = failure.request.meta.get('topic', '?')
            reason = repr(getattr(failure, "value", failure))
            self.logger.warning(
                f"[topic] search errback exhausted. topic={topic!r} reason={reason[:80]}"
            )
            yield from self._on_search_done(topic, success=False, reason=reason)

    def _handle_api_error(self, failure):
        retry = self._retry_api(
            failure.request, repr(getattr(failure, "value", failure))
        )
        if retry:
            yield retry
        else:
            topic = failure.request.meta.get('topic', '')
            rank = failure.request.meta.get('rank', 0)
            reason = repr(getattr(failure, 'value', failure))
            self._log_failed_detail(topic, failure.request.url, rank, reason)
            yield from self._on_detail_done(topic)

    def _handle_longtext_error(self, failure):
        retry = self._retry_api(
            failure.request,
            repr(getattr(failure, "value", failure)),
            retry_key="longtext_retry_times",
        )
        if retry:
            yield retry
        else:
            topic = failure.request.meta.get("topic", "")
            item = failure.request.meta.get("item")
            if item:
                yield item
            yield from self._on_detail_done(topic)

    # -----------------------------------------------------------------
    # 辅助：记录详情级失败
    # -----------------------------------------------------------------
    def _log_failed_detail(self, topic: str, url: str, rank: int, reason: str):
        self._failed_details.append({
            "topic": topic,
            "url": url,
            "rank": rank,
            "reason": reason[:200],
        })

    # -----------------------------------------------------------------
    # Spider 关闭时落盘
    # -----------------------------------------------------------------
    def closed(self, reason):
        # 未启动的话题标记为 failed（下次重启自动重跑）
        for entry in self._pending_topics:
            topic = entry if isinstance(entry, str) else entry.get('topic', '')
            if topic and not self.checkpoint.is_done(topic):
                self.checkpoint.mark_failed(topic)
                if topic not in self._succeeded_topics:
                    self._failed_topics[topic] = {
                        'topic': topic,
                        'reason': 'not_reached',
                    }

        self.checkpoint.close()

        output_dir = getattr(self, 'output_dir', None) or 'output'
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime('%Y%m%d%H%M%S')

        # ---- 话题级失败 ----
        if self._failed_topics:
            fail_path = Path(output_dir) / f'failed_topics_{ts}.jsonl'
            with open(fail_path, 'w', encoding='utf-8') as f:
                for item in self._failed_topics.values():
                    f.write(json.dumps(item, ensure_ascii=False) + '\n')
            self.logger.warning(
                f"[topic] 共 {len(self._failed_topics)} 个话题失败/未完成，"
                f"已保存到 {fail_path}"
            )
        else:
            self.logger.info("[topic] 所有话题均成功完成，无失败记录。")

        # ---- 微博详情级失败 ----
        if self._failed_details:
            detail_fail_path = Path(output_dir) / f'failed_tweet_details_{ts}.jsonl'
            with open(detail_fail_path, 'w', encoding='utf-8') as f:
                for item in self._failed_details:
                    f.write(json.dumps(item, ensure_ascii=False) + '\n')
            self.logger.warning(
                f"[topic] 共 {len(self._failed_details)} 条微博详情请求失败，"
                f"已保存到 {detail_fail_path}"
            )

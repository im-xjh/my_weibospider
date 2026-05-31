"""
轻量化微博话题爬虫 V2 — 仅抓取 mblogid + user_id + 分页位置

策略：
- 所有 title 均构造为话题搜索：https://s.weibo.com/weibo?q=%23{title}%23&page=N
- 组内并发：第一组 pages 1~30 全部同时发出，等全部响应后判断
- 组间顺序：第一组结果有连续 ≥ PHASE1_STOP_EMPTY 个空页时停止，不进入第二组；
           第一组全部有内容（page 30 有内容）则进入第二组 pages 31~50
- 第二组结果有连续 ≥ PHASE2_STOP_EMPTY 个空页时停止
- 从搜索 HTML 直接提取（零额外请求）：mblogid、user_id、page、pos
- rank 事后由 sort_rank.py 整理

输出字段（topic_mblogids_{ts}.jsonl）：
  topic    - 话题名
  page     - 页码
  pos      - 页内位置（从 1 开始）
  mblogid  - 微博字母 ID（如 OxxxxA）
  user_id  - 发布者用户 ID
"""

import re
import json
import os
import datetime
from pathlib import Path
from urllib.parse import quote

from scrapy import Spider, Request


# 连续空页停止阈值
PHASE1_STOP_EMPTY = 5   # 第一组（pages 1-30）：连续 5 页空则停
PHASE2_STOP_EMPTY = 3   # 第二组（pages 31-50）：连续 3 页空则停

# 页码分组
PHASE1_PAGES = list(range(1, 31))   # 1 ~ 30
PHASE2_PAGES = list(range(31, 51))  # 31 ~ 50

# 指数退避（秒）
_BACKOFF_DELAYS = [2, 5, 10, 20, 30]

# 提取 mblogid 和 user_id 的正则
# HTML 中 <a href="https://weibo.com/{user_id}/{mblogid}?refer_flag=..." ...>
_RE_FROM = re.compile(r'weibo\.com/(\d+)/([A-Za-z0-9]+)\?refer_flag=1001030103_"', re.DOTALL)


def _build_url(title: str, page: int) -> str:
    """统一构造话题搜索 URL（全部使用 #话题# 格式）"""
    encoded = quote(title, safe="")
    return f"https://s.weibo.com/weibo?q=%23{encoded}%23&page={page}"


def _find_last_valid_page(page_results: dict, threshold: int) -> int:
    """
    给定 {page: [mblogid列表]} 结果，找连续空页起始处之前的最后一个有内容的页码。
    threshold：连续多少页空则认定已结束。
    返回最后一个有内容的页码（0 表示全都空）。
    """
    pages = sorted(page_results.keys())
    consecutive_empty = 0
    last_valid = 0

    for p in pages:
        if page_results[p]:
            consecutive_empty = 0
            last_valid = p
        else:
            consecutive_empty += 1
            if consecutive_empty >= threshold:
                break  # 已确认结束，后续页不再考虑

    return last_valid


def _should_enter_phase2(phase1_results: dict) -> bool:
    """
    第一组完成后，判断是否进入第二组的条件：
    - 连续 PHASE1_STOP_EMPTY 页空 → 不进入
    - 否则（page 30 有内容 or 未达连续阈值）→ 进入
    """
    last_valid = _find_last_valid_page(phase1_results, PHASE1_STOP_EMPTY)
    # 如果第一组的最后一页（30）有内容，则进入第二组
    return phase1_results.get(30, []) != []


class TweetMblogidSpider(Spider):
    """轻量化话题微博爬虫（仅抓 mblogid/user_id，零详情请求）"""

    name = "tweet_mblogid_spider"
    handle_httpstatus_list = [301, 302, 400, 401, 403, 404, 418, 429, 500, 502, 503, 504]

    max_search_retry = 3

    # 并发话题数（外部可由 run_mblogid_spider.py 覆写）
    max_concurrent_topics = 1

    # =========================================================================
    # ★ 核心限速配置
    # 计算逻辑：隧道默认购买的并发数是“1秒5次”，
    # 7个cookie各走独立通道，每个并发数为1，每请1.5s delay。
    # 总 QPS = 7 / 1.5 ≈ 4.7 次/秒 < 隧道默认限制 5 次/秒。
    # 如果你购买了更高并发数（如 10 次/秒），可将 PER_COOKIE_DELAY 降低。
    # =========================================================================
    PER_COOKIE_CONCURRENT = 1
    PER_COOKIE_DELAY = 0.7     # 每个通道 1.5秒发一个请求，7账号总计≈4.7次/秒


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
        """启动时动态计算总并发，无需手动填写 CONCURRENT_REQUESTS。"""
        super().update_settings(settings)
        n_cookies = cls._count_cookies()
        total_concurrent = n_cookies * cls.PER_COOKIE_CONCURRENT
        
        settings.setdict({
            "ITEM_PIPELINES": {
                "pipelines_mblogid.MblogidPipeline": 300,
            },
            # 总并发 = cookie数 × 每cookie并发（动态）
            "CONCURRENT_REQUESTS": total_concurrent,
            "CONCURRENT_REQUESTS_PER_DOMAIN": total_concurrent,
            # 关闭 AutoThrottle：让 per-slot delay 直接生效，无需自适应干扰
            "AUTOTHROTTLE_ENABLED": False,
            # delay 生效于每个 tunnel_slot_{account}，即每 cookie 独立计时
            "DOWNLOAD_DELAY": cls.PER_COOKIE_DELAY,
            "DOWNLOAD_TIMEOUT": 30,
        }, priority="spider")

    def __init__(self, topics=None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # topics: list of str（话题名）
        self._all_topics: list = list(topics or [])

        # ★ 动态确定并发话题数：有几个 Cookie，就同时跑几个话题
        self.max_concurrent_topics = self._count_cookies()

        # 话题窗口控制
        self._pending_topics: list = []
        self._active_topic_count: int = 0

        # 每个话题的第一组结果收集：{topic: {page: [mblogid, ...]}}
        self._phase1_results: dict = {}
        self._phase1_pending: dict = {}   # {topic: 剩余未返回页数}

        # 第二组结果收集
        self._phase2_results: dict = {}
        self._phase2_pending: dict = {}

        # 失败记录
        self._failed_topics: dict = {}

        # 进度
        self._topics_done = 0
        self._total_topics = 0
        self._start_time = None

    # -------------------------------------------------------------------------
    # 起始请求
    # -------------------------------------------------------------------------
    def start_requests(self):
        import time as _time
        self._start_time = _time.time()
        self._total_topics = len(self._all_topics)

        initial_batch = self._all_topics[:self.max_concurrent_topics]
        self._pending_topics = self._all_topics[self.max_concurrent_topics:]
        self._active_topic_count = len(initial_batch)

        self.logger.info(
            f"[mblogid] 并发话题窗口={self.max_concurrent_topics}，"
            f"共 {self._total_topics} 个话题"
        )

        for topic in initial_batch:
            yield from self._start_phase1(topic)

    # -------------------------------------------------------------------------
    # 第一组：发出 pages 1~30
    # -------------------------------------------------------------------------
    def _start_phase1(self, topic: str):
        self._phase1_results[topic] = {}
        self._phase1_pending[topic] = len(PHASE1_PAGES)

        short = topic[:20] + '…' if len(topic) > 20 else topic
        self.logger.info(f"[mblogid] ▶ Phase1 开始: {short!r}")

        for page in PHASE1_PAGES:
            url = _build_url(topic, page)
            yield Request(
                url,
                callback=self._parse_phase1,
                errback=self._errback_phase1,
                meta={
                    "topic": topic,
                    "page": page,
                    "phase": 1,
                    "search_retry_times": 0,
                },
                priority=100,
            )

    # -------------------------------------------------------------------------
    # 第一组响应解析
    # -------------------------------------------------------------------------
    def _parse_phase1(self, response):
        topic = response.meta["topic"]
        page = response.meta["page"]

        # 限流/错误处理
        if response.status in (418, 429):
            retry = self._retry(response.request, is_ratelimit=True)
            if retry:
                yield retry
                return
        elif response.status >= 400:
            retry = self._retry(response.request)
            if retry:
                yield retry
                return

        # 解析页面
        items = self._extract_items(response.text, topic, page)
        self._phase1_results[topic][page] = items

        # yield 每个轻量 item
        yield from items

        # 减少待处理计数
        self._phase1_pending[topic] -= 1

        # 全部第一组页面返回后，决定是否进入第二组
        if self._phase1_pending[topic] == 0:
            yield from self._on_phase1_complete(topic)

    def _errback_phase1(self, failure):
        topic = failure.request.meta.get("topic", "?")
        page = failure.request.meta.get("page", 0)

        retry = self._retry(failure.request)
        if retry:
            yield retry
            return

        # 记录为空页（网络错误视为空）
        self.logger.warning(f"[mblogid] Phase1 errback: topic={topic!r} page={page}")
        self._phase1_results.setdefault(topic, {})[page] = []
        self._phase1_pending[topic] = self._phase1_pending.get(topic, 1) - 1
        if self._phase1_pending.get(topic, 0) == 0:
            yield from self._on_phase1_complete(topic)

    # -------------------------------------------------------------------------
    # 第一组完成后决策
    # -------------------------------------------------------------------------
    def _on_phase1_complete(self, topic: str):
        results = self._phase1_results.get(topic, {})

        if _should_enter_phase2(results):
            self.logger.info(f"[mblogid] Phase1 完成，page30 有内容，进入 Phase2: {topic!r}")
            yield from self._start_phase2(topic)
        else:
            last_valid = _find_last_valid_page(results, PHASE1_STOP_EMPTY)
            self.logger.info(
                f"[mblogid] Phase1 完成，连续 {PHASE1_STOP_EMPTY} 页空，"
                f"最后有效页={last_valid}，跳过 Phase2: {topic!r}"
            )
            yield from self._on_topic_done(topic)

    # -------------------------------------------------------------------------
    # 第二组：发出 pages 31~50
    # -------------------------------------------------------------------------
    def _start_phase2(self, topic: str):
        self._phase2_results[topic] = {}
        self._phase2_pending[topic] = len(PHASE2_PAGES)

        for page in PHASE2_PAGES:
            url = _build_url(topic, page)
            yield Request(
                url,
                callback=self._parse_phase2,
                errback=self._errback_phase2,
                meta={
                    "topic": topic,
                    "page": page,
                    "phase": 2,
                    "search_retry_times": 0,
                },
                priority=50,
            )

    # -------------------------------------------------------------------------
    # 第二组响应解析
    # -------------------------------------------------------------------------
    def _parse_phase2(self, response):
        topic = response.meta["topic"]
        page = response.meta["page"]

        if response.status in (418, 429):
            retry = self._retry(response.request, is_ratelimit=True)
            if retry:
                yield retry
                return
        elif response.status >= 400:
            retry = self._retry(response.request)
            if retry:
                yield retry
                return

        items = self._extract_items(response.text, topic, page)
        self._phase2_results[topic][page] = items
        yield from items

        self._phase2_pending[topic] -= 1
        if self._phase2_pending[topic] == 0:
            yield from self._on_phase2_complete(topic)

    def _errback_phase2(self, failure):
        topic = failure.request.meta.get("topic", "?")
        page = failure.request.meta.get("page", 0)

        retry = self._retry(failure.request)
        if retry:
            yield retry
            return

        self.logger.warning(f"[mblogid] Phase2 errback: topic={topic!r} page={page}")
        self._phase2_results.setdefault(topic, {})[page] = []
        self._phase2_pending[topic] = self._phase2_pending.get(topic, 1) - 1
        if self._phase2_pending.get(topic, 0) == 0:
            yield from self._on_phase2_complete(topic)

    # -------------------------------------------------------------------------
    # 第二组完成
    # -------------------------------------------------------------------------
    def _on_phase2_complete(self, topic: str):
        results = self._phase2_results.get(topic, {})
        last_valid = _find_last_valid_page(results, PHASE2_STOP_EMPTY)
        self.logger.info(
            f"[mblogid] Phase2 完成，最后有效页={last_valid}: {topic!r}"
        )
        yield from self._on_topic_done(topic)

    # -------------------------------------------------------------------------
    # 话题完成
    # -------------------------------------------------------------------------
    def _on_topic_done(self, topic: str):
        import time as _time
        self._topics_done += 1
        self._active_topic_count -= 1

        # 释放内存
        self._phase1_results.pop(topic, None)
        self._phase1_pending.pop(topic, None)
        self._phase2_results.pop(topic, None)
        self._phase2_pending.pop(topic, None)

        # 进度日志
        elapsed = _time.time() - (self._start_time or _time.time())
        elapsed_min = elapsed / 60
        speed = self._topics_done / elapsed_min if elapsed_min > 0 else 0
        remaining = self._total_topics - self._topics_done
        eta_min = remaining / speed if speed > 0 else float("inf")
        eta_str = "--" if eta_min == float("inf") else (
            f"{eta_min/60:.1f}h" if eta_min > 60 else f"{eta_min:.0f}min"
        )
        self.logger.info(
            f"[mblogid] ✓ {self._topics_done}/{self._total_topics}  "
            f"速度 {speed:.1f} 话题/min  预计剩余 {eta_str}"
        )

        # 启动下一个话题
        if self._pending_topics:
            next_topic = self._pending_topics.pop(0)
            self._active_topic_count += 1
            yield from self._start_phase1(next_topic)

    # -------------------------------------------------------------------------
    # HTML 解析：从搜索结果提取轻量字段
    # -------------------------------------------------------------------------
    @staticmethod
    def _extract_items(html: str, topic: str, page: int) -> list:
        """
        从搜索结果 HTML 提取 mblogid 和 user_id。
        HTML 中的 from 块格式：
          <div class="from" >
            <a href="https://weibo.com/{user_id}/{mblogid}?refer_flag=1001030103_" ...>
        返回 item dict 列表（已含 pos）。
        """
        if "<p>抱歉，未找到相关结果。</p>" in html:
            return []

        matches = _RE_FROM.findall(html)
        items = []
        for pos, (user_id, mblogid) in enumerate(matches, 1):
            items.append({
                "topic": topic,
                "page": page,
                "pos": pos,
                "mblogid": mblogid,
                "user_id": user_id,
            })
        return items

    # -------------------------------------------------------------------------
    # 重试
    # -------------------------------------------------------------------------
    def _retry(self, request, is_ratelimit: bool = False):
        times = request.meta.get("search_retry_times", 0)
        if times >= self.max_search_retry:
            return None
        meta = dict(request.meta)
        meta["search_retry_times"] = times + 1
        delay = 30.0 if is_ratelimit else _BACKOFF_DELAYS[min(times, len(_BACKOFF_DELAYS) - 1)]
        meta["retry_delay"] = delay
        self.logger.debug(
            f"[mblogid] retry {meta['search_retry_times']}/{self.max_search_retry} "
            f"delay={delay:.0f}s url={request.url[:80]}"
        )
        return request.replace(meta=meta, dont_filter=True)

    # -------------------------------------------------------------------------
    # 关闭时写失败记录
    # -------------------------------------------------------------------------
    def closed(self, reason):
        output_dir = os.path.join(os.path.dirname(__file__), '..', 'output')
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime('%Y%m%d%H%M%S')

        # 未完成话题（仍在 pending_topics 中）记为失败
        for topic in self._pending_topics:
            self._failed_topics[topic] = {"topic": topic, "reason": "not_reached"}

        if self._failed_topics:
            fail_path = Path(output_dir) / f"failed_mblogid_topics_{ts}.jsonl"
            with open(fail_path, "w", encoding="utf-8") as f:
                for item in self._failed_topics.values():
                    f.write(json.dumps(item, ensure_ascii=False) + "\n")
            self.logger.warning(
                f"[mblogid] {len(self._failed_topics)} 个话题失败，已保存到 {fail_path}"
            )

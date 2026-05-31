BOT_NAME = 'spider'

SPIDER_MODULES = ['spiders']
NEWSPIDER_MODULE = 'spiders'

ROBOTSTXT_OBEY = False

DEFAULT_REQUEST_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10.13; rv:61.0) Gecko/20100101 Firefox/61.0',
    'Referer': 'https://weibo.com/',
}

CONCURRENT_REQUESTS = 7     # 默认值=Cookie账号数；Spider会在update_settings里动态覆写
CONCURRENT_REQUESTS_PER_IP = 0
CONCURRENT_REQUESTS_PER_DOMAIN = 7
DOWNLOAD_DELAY = 1.0        # 每个download_slot（=每个账号通道）的限速，Spider会动态覆写

DOWNLOADER_MIDDLEWARES = {
    'scrapy.downloadermiddlewares.cookies.CookiesMiddleware': None,
    'scrapy.downloadermiddlewares.redirect.RedirectMiddleware': None,
    'middlewares.AccountSessionMiddleware': 90,
    'scrapy.downloadermiddlewares.httpproxy.HttpProxyMiddleware': 95,
    # ★ 退避延迟中间件（处理 request.meta['retry_delay']）
    'middlewares.RetryDelayMiddleware': 85,
    # 可通过环境变量 DUMP_FULL_RESPONSE=1 开启全量响应调试
    'middlewares.FullResponseDumpMiddleware': 200,
}

ITEM_PIPELINES = {
    'pipelines.JsonWriterPipeline': 300,
}

# ---- 日志配置 ----
LOG_LEVEL = 'INFO'
LOGSTATS_INTERVAL = 300

# ---- 下载超时 ----
DOWNLOAD_TIMEOUT = 30

# ---- 明确禁用全局 RetryMiddleware（spider 内部已有分层重试，避免双重重试） ----
RETRY_ENABLED = False

# ---- DNS 缓存（减少 DNS 查询开销） ----
DNSCACHE_ENABLED = True
DNSCACHE_SIZE = 10000

# ---- AutoThrottle ----
# 已在 Spider.update_settings() 里关闭（AUTOTHROTTLE_ENABLED=False）
# 全局设为 False，避免与按账号 download_slot 的 per-slot delay 冲突
AUTOTHROTTLE_ENABLED = False

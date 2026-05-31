"""
MblogidPipeline：将 tweet_mblogid_spider 的轻量 item 写入 JSONL 文件
"""
import json
import os
import datetime
from pathlib import Path


class MblogidPipeline:
    def __init__(self):
        self._file = None
        self._path = None
        self._count = 0

    def open_spider(self, spider):
        output_dir = os.path.join(os.path.dirname(__file__), 'output')
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime('%Y%m%d%H%M%S')
        self._path = os.path.join(output_dir, f'topic_mblogids_{ts}.jsonl')
        self._file = open(self._path, 'w', encoding='utf-8')
        spider.logger.info(f"[MblogidPipeline] 输出文件: {self._path}")

    def process_item(self, item, spider):
        # 只处理 dict 类型（忽略 Scrapy Item 对象等）
        if isinstance(item, dict):
            self._file.write(json.dumps(item, ensure_ascii=False) + '\n')
            self._count += 1
        return item

    def close_spider(self, spider):
        if self._file:
            self._file.close()
        spider.logger.info(
            f"[MblogidPipeline] 共写入 {self._count} 条记录 → {self._path}"
        )

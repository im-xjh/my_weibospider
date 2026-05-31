"""
话题爬虫专用 Pipeline

输出两个 JSONL 文件：
  1. topic_tweets_{timestamp}.jsonl  — 微博详情（含 rank、topic）
  2. topic_users_{timestamp}.jsonl   — 发布者用户信息（去重）

设计要点：
- 微博按 rank 从小到大写入，保证文件中的顺序反映热门程度
- 同一条微博（mblogid）只写入一次（去重）
- 同一用户（user._id）只写入一次（去重）
- 每写入一条立即 flush，防止崩溃丢数据
"""

import json
import os
import datetime
from pathlib import Path


class TopicSpiderPipeline:
    """话题微博双文件输出 Pipeline"""

    def __init__(self):
        self.tweet_file = None
        self.user_file = None
        self.tweet_written: set[str] = set()  # mblogid 去重
        self.user_written: set[str] = set()  # user _id 去重
        self.stats = {
            "tweet_count": 0,
            "user_count": 0,
            "duplicate_tweet": 0,
            "duplicate_user": 0,
        }

    def open_spider(self, spider):
        output_dir = getattr(spider, "output_dir", None) or "output"
        Path(output_dir).mkdir(parents=True, exist_ok=True)

        ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
        tweet_path = Path(output_dir) / f"topic_tweets_{ts}.jsonl"
        user_path = Path(output_dir) / f"topic_users_{ts}.jsonl"

        # buffering=1 → 行缓冲，每行立即落盘
        self.tweet_file = open(tweet_path, "w", encoding="utf-8", buffering=1)
        self.user_file = open(user_path, "w", encoding="utf-8", buffering=1)

        spider.logger.info(f"[TopicPipeline] Tweet output: {tweet_path}")
        spider.logger.info(f"[TopicPipeline] User output:  {user_path}")

    def close_spider(self, spider):
        if self.tweet_file:
            self.tweet_file.close()
        if self.user_file:
            self.user_file.close()

        spider.logger.info("[TopicPipeline] Final statistics:")
        spider.logger.info(f"  tweets written : {self.stats['tweet_count']}")
        spider.logger.info(f"  users  written : {self.stats['user_count']}")
        spider.logger.info(
            f"  duplicate tweets skipped: {self.stats['duplicate_tweet']}"
        )
        spider.logger.info(
            f"  duplicate users  skipped: {self.stats['duplicate_user']}"
        )

    def process_item(self, item, spider):
        if not isinstance(item, dict):
            return item

        mblogid = item.get("mblogid")

        # ---- 微博去重写入 ----
        if not mblogid or mblogid in self.tweet_written:
            if mblogid:
                self.stats["duplicate_tweet"] += 1
            return item
        self.tweet_written.add(mblogid)

        # 提取用户信息，单独写入 user 文件
        user_data = item.get("user")
        if isinstance(user_data, dict):
            user_id = str(user_data.get("_id", ""))
            if user_id and user_id not in self.user_written:
                self.user_written.add(user_id)
                user_line = json.dumps(user_data, ensure_ascii=False) + "\n"
                self.user_file.write(user_line)
                self.stats["user_count"] += 1
            elif user_id:
                self.stats["duplicate_user"] += 1

        # 写入微博记录（保留 user 内嵌字段，同时也有独立的 user 文件）
        # 将 rank 放在最前，便于排序查阅
        ordered = {
            "rank": item.get("rank", 0),
            "topic": item.get("topic", ""),
            "mblogid": mblogid,
        }
        ordered.update({k: v for k, v in item.items() if k not in ordered})

        tweet_line = json.dumps(ordered, ensure_ascii=False) + "\n"
        self.tweet_file.write(tweet_line)
        self.stats["tweet_count"] += 1

        return item

import json
import os
import datetime
from pathlib import Path


class AISearchMultiFilePipeline:
    """
    增强版AISearch多文件输出Pipeline

    输出三个JSONL文件：
    1. aisearch_center_{timestamp}.jsonl - 智搜中心文件
    2. tweet_details_{timestamp}.jsonl - 微博详情文件
    3. user_details_{timestamp}.jsonl - 用户详情文件

    特点：
    - 自动去重（同一mblogid/user_id只写入一次）
    - 实时写入（每收到一个item立即写入，非缓存批量写入）
    - 精简数据格式（移除空值和冗余字段）
    """

    def __init__(self):
        self.output_dir = None
        self.center_file = None
        self.tweet_file = None
        self.user_file = None
        self.timestamp = None

        # 去重记录（基于文件级去重，非内存缓存）
        self.center_written = set()  # aisearch_url
        self.tweet_written = set()  # mblogid
        self.user_written = set()  # user_id

        # 统计
        self.stats = {
            "center_count": 0,
            "tweet_count": 0,
            "user_count": 0,
            "duplicate_center": 0,
            "duplicate_tweet": 0,
            "duplicate_user": 0,
        }

    def open_spider(self, spider):
        """初始化输出文件"""
        # 从spider获取输出目录，或使用默认
        self.output_dir = getattr(spider, "output_dir", None) or "output"

        # 确保输出目录存在
        Path(self.output_dir).mkdir(parents=True, exist_ok=True)

        # 与 spider.run_id 对齐，便于日志与输出互相定位
        self.timestamp = getattr(spider, "run_id", None) or datetime.datetime.now().strftime("%Y%m%d%H%M%S")

        # 打开三个文件
        center_path = Path(self.output_dir) / f"aisearch_center_{self.timestamp}.jsonl"
        tweet_path = Path(self.output_dir) / f"tweet_details_{self.timestamp}.jsonl"
        user_path = Path(self.output_dir) / f"user_details_{self.timestamp}.jsonl"

        self.center_file = open(center_path, "w", encoding="utf-8", buffering=1)
        self.tweet_file = open(tweet_path, "w", encoding="utf-8", buffering=1)
        self.user_file = open(user_path, "w", encoding="utf-8", buffering=1)

        if hasattr(spider, "register_output_files"):
            spider.register_output_files(
                {
                    "center": str(center_path.resolve()),
                    "tweet": str(tweet_path.resolve()),
                    "user": str(user_path.resolve()),
                }
            )

        spider.logger.info(f"[Pipeline] Output files initialized:")
        spider.logger.info(f"  - Center: {center_path}")
        spider.logger.info(f"  - Tweets: {tweet_path}")
        spider.logger.info(f"  - Users: {user_path}")

    def close_spider(self, spider):
        """关闭文件并输出统计"""
        if self.center_file:
            self.center_file.close()
        if self.tweet_file:
            self.tweet_file.close()
        if self.user_file:
            self.user_file.close()

        spider.logger.info("[Pipeline] Final statistics:")
        spider.logger.info(f"  - Center items: {self.stats['center_count']}")
        spider.logger.info(f"  - Tweet items: {self.stats['tweet_count']}")
        spider.logger.info(f"  - User items: {self.stats['user_count']}")
        spider.logger.info(
            f"  - Duplicates skipped: center={self.stats['duplicate_center']}, "
            f"tweet={self.stats['duplicate_tweet']}, user={self.stats['duplicate_user']}"
        )
        if hasattr(spider, "register_pipeline_stats"):
            spider.register_pipeline_stats(dict(self.stats))

    def process_item(self, item, spider):
        """处理item并根据类型写入对应文件"""
        if not isinstance(item, dict):
            return item

        # 获取输出类型标记
        output_type = item.get("_output_type")
        is_compact = item.get("_compact", False)

        # 移除内部标记字段
        clean_item = {k: v for k, v in item.items() if not k.startswith("_")}

        if output_type == "aisearch_center":
            self._write_center_item(clean_item)
        elif output_type == "tweet_detail":
            self._write_tweet_item(clean_item)
        elif output_type == "user_detail":
            self._write_user_item(clean_item)
        else:
            # 默认写入中心文件（兼容旧逻辑）
            self._write_center_item(clean_item)

        return item

    def _write_center_item(self, item):
        """写入智搜中心文件"""
        aisearch_url = item.get("aisearch_url")
        if aisearch_url in self.center_written:
            self.stats["duplicate_center"] += 1
            return

        self.center_written.add(aisearch_url)
        line = json.dumps(item, ensure_ascii=False) + "\n"
        self.center_file.write(line)
        self.center_file.flush()
        self.stats["center_count"] += 1

    def _write_tweet_item(self, item):
        """写入微博详情文件"""
        # 使用 bid（字母型 ID）作为去重键，与 aisearch.py 中 _compact_tweet_info 的输出字段一致
        bid = item.get("bid")
        if not bid or bid in self.tweet_written:
            if bid:
                self.stats["duplicate_tweet"] += 1
            return

        self.tweet_written.add(bid)
        line = json.dumps(item, ensure_ascii=False) + "\n"
        self.tweet_file.write(line)
        self.tweet_file.flush()
        self.stats["tweet_count"] += 1

    def _write_user_item(self, item):
        """写入用户详情文件"""
        user_id = item.get("user_id")
        if not user_id or user_id in self.user_written:
            if user_id:
                self.stats["duplicate_user"] += 1
            return

        self.user_written.add(user_id)
        line = json.dumps(item, ensure_ascii=False) + "\n"
        self.user_file.write(line)
        self.user_file.flush()
        self.stats["user_count"] += 1

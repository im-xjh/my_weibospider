"""
话题爬虫专用入口脚本

用法：
  # 使用代码中写死的默认话题（DEFAULT_TOPICS）
  uv run python weibospider/run_topic_spider.py

  # 命令行直接传入话题名（可多个）
  uv run python weibospider/run_topic_spider.py --topics "蔡磊渐冻症病情接近终末期" "春晚"

  # 从外部文件批量读取话题（纯文本或 JSONL）
  uv run python weibospider/run_topic_spider.py --topics_file topics.txt

  # 组合：外部文件 + 命令行追加（文件优先，命令行追加在后）
  uv run python weibospider/run_topic_spider.py --topics_file topics.txt --topics "额外话题"

外部文件格式（任选其一）：
  [纯文本] 每行一个话题名，# 开头为注释
  [JSONL]  每行一个 JSON 对象，含 topic / name / keyword 字段之一

输出目录：weibospider/output/
  topic_tweets_{timestamp}.jsonl  — 微博详情（含 rank 字段）
  topic_users_{timestamp}.jsonl   — 发布者用户信息
"""

import os
import sys
import argparse

from scrapy.crawler import CrawlerProcess
from scrapy.utils.project import get_project_settings
from scrapy.utils.ossignal import install_shutdown_handlers

# 让 Scrapy 可以找到 spiders/、pipelines_topic.py 等模块
sys.path.insert(0, os.path.dirname(__file__))

install_shutdown_handlers(lambda: None)

from spiders.tweet_by_topic import TweetSpiderByTopic  # noqa: E402


def parse_args():
    parser = argparse.ArgumentParser(
        description="微博话题热门微博爬虫",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--topics",
        nargs="+",
        metavar="TOPIC",
        default=[],
        help="在命令行直接传入话题名（可多个，用空格分隔）",
    )
    parser.add_argument(
        "--topics_file",
        metavar="FILE",
        default="",
        help="从外部文件批量读取话题（纯文本 / JSONL）",
    )
    return parser.parse_args()


def main():
    args = parse_args()

    # ----------------------------------------------------------------
    # 话题来源优先级：外部文件 > 命令行 > DEFAULT_TOPICS
    # ----------------------------------------------------------------
    topics: list = []

    # 1. 外部文件
    if args.topics_file:
        file_topics = TweetSpiderByTopic.load_inputs(args.topics_file)
        if file_topics:
            topics.extend(file_topics)
            print(
                f"[run_topic_spider] 从文件 {args.topics_file!r} 加载了 {len(file_topics)} 个话题"
            )
        else:
            print(
                f"[run_topic_spider] 警告：文件 {args.topics_file!r} 未读取到有效话题"
            )

    # 2. 命令行追加（纯话题名字符串）
    existing_names = {
        (t["topic"] if isinstance(t, dict) else t) for t in topics
    }
    for t in args.topics:
        t = t.strip().strip("#").strip()
        if t and t not in existing_names:
            existing_names.add(t)
            topics.append(t)

    # 3. 如果两者都没指定，使用 spider 内默认列表
    if not topics:
        topics = list(TweetSpiderByTopic.DEFAULT_TOPICS)
        print(f"[run_topic_spider] 使用默认话题列表：{topics}")
    else:
        # 仅打印前 10 条，避免超长输出
        preview = [
            (t["topic"] if isinstance(t, dict) else t) for t in topics[:10]
        ]
        suffix = f" ... 共 {len(topics)} 个" if len(topics) > 10 else f"，共 {len(topics)} 个"
        print(f"[run_topic_spider] 即将抓取话题：{preview}{suffix}")

    # ----------------------------------------------------------------
    # 启动爬虫
    # ----------------------------------------------------------------
    os.environ["SCRAPY_SETTINGS_MODULE"] = "settings"
    settings = get_project_settings()
    process = CrawlerProcess(settings)

    is_single = len(topics) == 1
    process.crawl(
        TweetSpiderByTopic,
        ids_to_process=topics,
        is_single=is_single,
        single_id=topics[0] if is_single else None,
    )
    process.start()


if __name__ == "__main__":
    main()

"""
话题 mblogid 爬虫入口脚本

用法：
  # 从 selected_weibo_daily_top20_score50.jsonl 读取所有话题
  uv run python weibospider/run_mblogid_spider.py

  # 限制话题数量（调试用）
  uv run python weibospider/run_mblogid_spider.py --limit 10

  # 指定输入文件
  uv run python weibospider/run_mblogid_spider.py --input /path/to/topics.jsonl

  # 命令行直接传入话题名
  uv run python weibospider/run_mblogid_spider.py --topics "月全食" "西藏地震"

输入文件格式：JSONL，每行含 title 字段（话题名）

输出（weibospider/output/）：
  topic_mblogids_{ts}.jsonl   — 轻量数据（topic/page/pos/mblogid/user_id）
  failed_mblogid_topics_{ts}.jsonl — 失败话题记录
"""

import os
import sys
import json
import argparse

from scrapy.crawler import CrawlerProcess
from scrapy.utils.project import get_project_settings
from scrapy.utils.ossignal import install_shutdown_handlers

sys.path.insert(0, os.path.dirname(__file__))
install_shutdown_handlers(lambda: None)

from spiders.tweet_mblogid_spider import TweetMblogidSpider  # noqa: E402

# 默认输入文件（相对于项目根目录）
DEFAULT_INPUT = os.path.join(
    os.path.dirname(__file__), '..', 'topics_need_recrawl.jsonl'
)


def load_topics_from_jsonl(path: str, limit: int = 0) -> list[str]:
    """从 JSONL 文件读取 title 字段，去重，返回话题名列表。"""
    if not os.path.isfile(path):
        print(f"[run_mblogid_spider] 错误：输入文件不存在: {path}")
        return []

    seen: set[str] = set()
    topics: list[str] = []

    with open(path, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            title = data.get('title', '').strip()
            if title and title not in seen:
                seen.add(title)
                topics.append(title)
                if limit > 0 and len(topics) >= limit:
                    break

    return topics


def load_done_topics(output_dir: str) -> set[str]:
    """
    扫描 output 目录下所有 topic_mblogids_*.jsonl，
    读取已抓取过的 topic 字段，返回已完成话题集合。
    """
    done: set[str] = set()
    if not os.path.isdir(output_dir):
        return done

    import glob
    pattern = os.path.join(output_dir, 'topic_mblogids_*.jsonl')
    for fpath in glob.glob(pattern):
        try:
            with open(fpath, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                        topic = data.get('topic', '').strip()
                        if topic:
                            done.add(topic)
                    except json.JSONDecodeError:
                        continue
        except OSError:
            continue

    return done


def parse_args():
    parser = argparse.ArgumentParser(description="轻量化微博话题 mblogid 爬虫")
    parser.add_argument(
        '--input', default=DEFAULT_INPUT,
        help='JSONL 输入文件路径（含 title 字段）'
    )
    parser.add_argument(
        '--topics', nargs='+', default=[],
        metavar='TOPIC',
        help='直接在命令行传入话题名（与 --input 结果合并）'
    )
    parser.add_argument(
        '--limit', type=int, default=0,
        help='最多处理前 N 个话题（0 表示全部，调试时可设小值）'
    )
    parser.add_argument(
        '--no-resume', dest='resume', action='store_false', default=True,
        help='禁用断点续传，强制从头抓取所有话题'
    )
    return parser.parse_args()


def main():
    args = parse_args()

    # 1. 从文件加载
    topics = load_topics_from_jsonl(args.input, limit=0)  # 先不限制，等过滤后再截断
    if topics:
        print(f"[run_mblogid_spider] 从文件加载 {len(topics)} 个话题: {args.input}")

    # 2. 合并命令行传入
    existing = set(topics)
    for t in args.topics:
        t = t.strip().strip('#').strip()
        if t and t not in existing:
            existing.add(t)
            topics.append(t)

    # 3. 断点续传：过滤掉已完成的话题
    output_dir = os.path.join(os.path.dirname(__file__), 'output')
    if args.resume:
        done = load_done_topics(output_dir)
        if done:
            before = len(topics)
            topics = [t for t in topics if t not in done]
            skipped = before - len(topics)
            print(f"[run_mblogid_spider] 断点续传：跳过 {skipped} 个已完成话题，剩余 {len(topics)} 个")
        else:
            print(f"[run_mblogid_spider] 断点续传：未找到历史记录，从头开始抓取")
    else:
        print(f"[run_mblogid_spider] 断点续传已禁用（--no-resume），将重新抓取所有话题")

    # 4. --limit 截断（在过滤后生效）
    if args.limit > 0:
        topics = topics[:args.limit]

    if not topics:
        print("[run_mblogid_spider] 无话题可抓（全部已完成或列表为空），退出。")
        return

    preview = topics[:5]
    suffix = f" ... 共 {len(topics)} 个" if len(topics) > 5 else f"，共 {len(topics)} 个"
    print(f"[run_mblogid_spider] 即将抓取话题: {preview}{suffix}")

    # 5. 启动爬虫
    os.environ['SCRAPY_SETTINGS_MODULE'] = 'settings'
    settings = get_project_settings()
    process = CrawlerProcess(settings)
    process.crawl(TweetMblogidSpider, topics=topics)
    process.start()


if __name__ == '__main__':
    main()

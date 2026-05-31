"""
后处理脚本：对 topic_mblogids_{ts}.jsonl 按 (page, pos) 排序，赋全局 rank

用法：
  uv run python weibospider/sort_rank.py
  uv run python weibospider/sort_rank.py --input output/topic_mblogids_20260303.jsonl
  uv run python weibospider/sort_rank.py --input output/topic_mblogids_20260303.jsonl --output output/ranked.jsonl

输出字段（在原有字段基础上新增）：
  global_rank  - 该话题下的全局热门排名（从 1 开始）
"""

import os
import sys
import json
import argparse
import glob
from collections import defaultdict
from pathlib import Path


def find_latest_mblogid_file(output_dir: str) -> str | None:
    """自动找到 output/ 下最新的 topic_mblogids_*.jsonl 文件"""
    pattern = os.path.join(output_dir, 'topic_mblogids_*.jsonl')
    files = sorted(glob.glob(pattern), reverse=True)
    return files[0] if files else None


def parse_args():
    output_dir = os.path.join(os.path.dirname(__file__), 'output')
    parser = argparse.ArgumentParser(description="对 mblogid 数据按 (page, pos) 排序赋 global_rank")
    parser.add_argument(
        '--input', default='',
        help='输入文件路径（默认：自动选择 output/ 下最新的 topic_mblogids_*.jsonl）'
    )
    parser.add_argument(
        '--output', default='',
        help='输出文件路径（默认：在 output/ 下生成 topic_mblogids_ranked.jsonl）'
    )
    return parser.parse_args(), output_dir


def main():
    args, output_dir = parse_args()

    # 确定输入文件
    input_path = args.input
    if not input_path:
        input_path = find_latest_mblogid_file(output_dir)
        if not input_path:
            print(f"[sort_rank] 错误：在 {output_dir} 下找不到 topic_mblogids_*.jsonl 文件")
            sys.exit(1)
        print(f"[sort_rank] 自动选择最新文件: {input_path}")

    # 确定输出文件
    output_path = args.output
    if not output_path:
        output_path = os.path.join(output_dir, 'topic_mblogids_ranked.jsonl')

    # 读取所有 records
    print(f"[sort_rank] 读取中: {input_path}")
    topic_data: dict[str, list] = defaultdict(list)
    total_in = 0

    with open(input_path, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            topic = item.get('topic', '')
            topic_data[topic].append(item)
            total_in += 1

    print(f"[sort_rank] 共读取 {total_in} 条记录，{len(topic_data)} 个话题")

    # 对每个话题按 (page, pos) 排序，赋 global_rank
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    total_out = 0

    with open(output_path, 'w', encoding='utf-8') as out_f:
        for topic in sorted(topic_data.keys()):
            items = topic_data[topic]
            # 去重（同一 (page, pos) 可能因重试导致重复写入）
            seen_keys: set = set()
            deduped = []
            for item in items:
                key = (item.get('page', 0), item.get('pos', 0), item.get('mblogid', ''))
                if key not in seen_keys:
                    seen_keys.add(key)
                    deduped.append(item)

            # 按 (page, pos) 升序排列
            deduped.sort(key=lambda x: (x.get('page', 0), x.get('pos', 0)))

            # 赋全局 rank
            for rank, item in enumerate(deduped, 1):
                item['global_rank'] = rank
                out_f.write(json.dumps(item, ensure_ascii=False) + '\n')
                total_out += 1

    print(f"[sort_rank] 完成！共写入 {total_out} 条（含 global_rank）→ {output_path}")


if __name__ == '__main__':
    main()

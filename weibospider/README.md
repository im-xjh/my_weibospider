# 微博爬虫快速使用指南

本项目集成了多种微博数据抓取模式。以下是常用的命令行执行指令。

> [!IMPORTANT]
> **第一步：进入项目目录**
>
> ```bash
> cd /Users/jhx/Documents/xjh_obsidian/algorithm-gatekeeper/Data/my_weibospider_AI/weibospider
> ```

> [!IMPORTANT]
> **执行前准备**：
>
> 1. 请确保已安装 `uv`（用于快速运行）。
> 2. 请确保 `weibospider/cookies.json` 中已填入有效的 Cookie。
> 3. 所有命令建议在 `weibospider` 目录下运行。

---

## 1. 智搜 (AI Search) 爬虫

用于抓取微博智搜生成的总结（Summary）及其引用的原始微博和用户信息。

**从 JSONL 文件读取 URL 批量抓取**：

```bash
uv run python run_spider.py aisearch --user_ids_file ../test.jsonl
```

*说明：脚本会自动搜索文件中的 `ai_url` 或 `url` 字段进行处理。*

---

## 2. 话题 mblogid 抓取

用于获取指定话题下的微博 ID 列表（轻量级，包含话题内排名、正文预览等）。

**命令行指定话题**：

```bash
uv run python run_mblogid_spider.py --topics "话题名1" "话题名2"
```

**从文件批量读取话题**：

```bash
uv run python run_mblogid_spider.py --input ../topics.jsonl
```

**限制抓取话题数量（调试用）**：

```bash
uv run python run_mblogid_spider.py --limit 10
```

---

## 3. 其他通用抓取模式

通过 `run_spider.py` 配合不同 `mode` 实现：

| 模式         | 指令示例                                                                 | 说明                   |
| :----------- | :----------------------------------------------------------------------- | :--------------------- |
| **用户信息** | `uv run python run_spider.py user --user_ids_file ids.jsonl`             | 抓取用户详细资料       |
| **博主推文** | `uv run python run_spider.py tweet_by_user_id --user_ids_file ids.jsonl` | 抓取指定用户的所有微博 |
| **微博评论** | `uv run python run_spider.py comment --user_ids_file ids.jsonl`          | 抓取指定微博的所有评论 |
| **微博转发** | `uv run python run_spider.py repost --user_ids_file ids.jsonl`           | 抓取指定微博的转发列表 |

---

## 输出结果

所有抓取结果默认存放在 `weibospider/output/` 目录下，以 `模式名_时间戳.jsonl` 格式保存。

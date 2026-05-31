import datetime
import json
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


class RunAuditLogger:
    """
    运行级结构化日志组件。

    目录结构：
      logs/runs/{run_id}/
        - run_meta.json
        - issue_events.jsonl
        - entity_status.jsonl
        - retry_candidates.jsonl
        - summary.json
        - summary.md
    """

    ISSUE_DEFAULTS = {
        "run_id": None,
        "timestamp": None,
        "event_code": None,
        "severity": "WARN",
        "entity_type": None,  # ai_center / tweet / user
        "entity_id": None,
        "aisearch_url": None,
        "query": None,
        "citation_order": None,
        "mid": None,
        "bid": None,
        "user_id": None,
        "stage": None,  # show/modules/tweet/user/longtext/entry
        "status_code": None,
        "error_code": None,
        "error_message": None,
        "retry_times": 0,
        "account": None,
        "proxy_channel": None,
        "retryable": False,
        "final_action": None,  # retried / skipped / emitted / fallback
    }

    ENTITY_DEFAULTS = {
        "run_id": None,
        "timestamp": None,
        "entity_type": None,
        "entity_id": None,
        "status": None,  # success / partial / failed / skipped
        "aisearch_url": None,
        "query": None,
        "citation_order": None,
        "mid": None,
        "bid": None,
        "user_id": None,
        "stage": None,
        "status_code": None,
        "error_code": None,
        "error_message": None,
        "retry_times": 0,
        "account": None,
        "proxy_channel": None,
        "metrics": None,
    }

    RETRY_DEFAULTS = {
        "run_id": None,
        "timestamp": None,
        "candidate_type": None,  # tweet_retry / user_retry / center_retry
        "entity_type": None,
        "entity_id": None,
        "aisearch_url": None,
        "query": None,
        "citation_order": None,
        "mid": None,
        "bid": None,
        "user_id": None,
        "last_event_code": None,
        "status_code": None,
        "error_code": None,
        "error_message": None,
    }

    def __init__(
        self,
        base_dir: str = "logs",
        spider_name: str = "spider",
        run_id: Optional[str] = None,
    ):
        self.base_dir = Path(base_dir)
        self.spider_name = spider_name
        self.run_id = run_id or datetime.datetime.now().strftime("%Y%m%d%H%M%S")

        self.run_dir = self.base_dir / "runs" / self.run_id
        self._meta_path = self.run_dir / "run_meta.json"
        self._issue_path = self.run_dir / "issue_events.jsonl"
        self._entity_path = self.run_dir / "entity_status.jsonl"
        self._retry_path = self.run_dir / "retry_candidates.jsonl"
        self._summary_json_path = self.run_dir / "summary.json"
        self._summary_md_path = self.run_dir / "summary.md"

        self._issue_file = None
        self._entity_file = None
        self._retry_file = None

        self.started_at = _now_iso()
        self.ended_at = None

        self.meta: Dict[str, Any] = {
            "run_id": self.run_id,
            "spider_name": self.spider_name,
            "started_at": self.started_at,
            "ended_at": None,
            "run_dir": str(self.run_dir.resolve()),
            "output_files": {},
            "pipeline_stats": {},
            "spider_stats": {},
        }

        self.issue_event_counts = Counter()
        self.issue_by_query = Counter()
        self.issue_by_entity = Counter()
        self.entity_status_counts = Counter()
        self.retry_candidate_counts = Counter()
        self._retry_seen = set()

    def start(self, initial_meta: Optional[Dict[str, Any]] = None):
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self._issue_file = open(self._issue_path, "a", encoding="utf-8", buffering=1)
        self._entity_file = open(self._entity_path, "a", encoding="utf-8", buffering=1)
        self._retry_file = open(self._retry_path, "a", encoding="utf-8", buffering=1)
        if initial_meta:
            self.meta.update(initial_meta)
        self._flush_meta()

    def update_meta(self, **kwargs):
        self.meta.update(kwargs)
        self._flush_meta()

    def set_output_file(self, label: str, path: str):
        output_files = self.meta.setdefault("output_files", {})
        output_files[label] = path
        self._flush_meta()

    def log_issue(self, payload: Dict[str, Any]):
        row = dict(self.ISSUE_DEFAULTS)
        row.update(payload or {})
        row["run_id"] = self.run_id
        row["timestamp"] = _now_iso()

        self._write_jsonl(self._issue_file, row)

        event_code = row.get("event_code") or "UNKNOWN"
        self.issue_event_counts[event_code] += 1
        if row.get("query"):
            self.issue_by_query[row["query"]] += 1
        entity_key = f"{row.get('entity_type') or 'unknown'}:{row.get('entity_id') or '-'}"
        self.issue_by_entity[entity_key] += 1

    def log_entity_status(self, payload: Dict[str, Any]):
        row = dict(self.ENTITY_DEFAULTS)
        row.update(payload or {})
        row["run_id"] = self.run_id
        row["timestamp"] = _now_iso()

        self._write_jsonl(self._entity_file, row)
        et = row.get("entity_type") or "unknown"
        st = row.get("status") or "unknown"
        self.entity_status_counts[f"{et}:{st}"] += 1

    def log_retry_candidate(self, payload: Dict[str, Any]):
        row = dict(self.RETRY_DEFAULTS)
        row.update(payload or {})
        row["run_id"] = self.run_id
        row["timestamp"] = _now_iso()

        dedupe_key = self._retry_dedupe_key(row)
        if dedupe_key in self._retry_seen:
            return
        self._retry_seen.add(dedupe_key)

        self._write_jsonl(self._retry_file, row)
        ctype = row.get("candidate_type") or "unknown"
        self.retry_candidate_counts[ctype] += 1

    def finalize(self, end_meta: Optional[Dict[str, Any]] = None):
        self.ended_at = _now_iso()
        self.meta["ended_at"] = self.ended_at
        if end_meta:
            self.meta.update(end_meta)
        self._flush_meta()

        summary = {
            "run_id": self.run_id,
            "spider_name": self.spider_name,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_seconds": self._duration_seconds(),
            "issue_event_counts": dict(self.issue_event_counts),
            "entity_status_counts": dict(self.entity_status_counts),
            "retry_candidate_counts": dict(self.retry_candidate_counts),
            "top_issue_queries": self.issue_by_query.most_common(20),
            "top_issue_entities": self.issue_by_entity.most_common(20),
            "run_dir": str(self.run_dir.resolve()),
        }
        self._write_json(self._summary_json_path, summary)
        self._write_summary_md(summary)

        self._close_files()

    def _retry_dedupe_key(self, row: Dict[str, Any]) -> Tuple[str, str, str]:
        return (
            str(row.get("candidate_type") or ""),
            str(row.get("entity_id") or ""),
            str(row.get("aisearch_url") or ""),
        )

    def _flush_meta(self):
        self._write_json(self._meta_path, self.meta)

    def _write_json(self, path: Path, data: Dict[str, Any]):
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def _write_jsonl(self, fp, row: Dict[str, Any]):
        if fp is None:
            return
        fp.write(json.dumps(row, ensure_ascii=False) + "\n")
        fp.flush()

    def _duration_seconds(self) -> Optional[int]:
        if not self.started_at or not self.ended_at:
            return None
        try:
            s = datetime.datetime.fromisoformat(self.started_at)
            e = datetime.datetime.fromisoformat(self.ended_at)
            return int((e - s).total_seconds())
        except Exception:
            return None

    def _write_summary_md(self, summary: Dict[str, Any]):
        self._summary_md_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            f"# AISearch 运行复盘 - {summary['run_id']}",
            "",
            f"- Spider: `{summary.get('spider_name')}`",
            f"- 开始: `{summary.get('started_at')}`",
            f"- 结束: `{summary.get('ended_at')}`",
            f"- 耗时(秒): `{summary.get('duration_seconds')}`",
            "",
            "## 实体状态",
        ]
        if summary["entity_status_counts"]:
            for k, v in sorted(summary["entity_status_counts"].items()):
                lines.append(f"- `{k}`: {v}")
        else:
            lines.append("- 无")

        lines.append("")
        lines.append("## 问题事件")
        if summary["issue_event_counts"]:
            for k, v in sorted(summary["issue_event_counts"].items(), key=lambda x: (-x[1], x[0])):
                lines.append(f"- `{k}`: {v}")
        else:
            lines.append("- 无")

        lines.append("")
        lines.append("## 可补抓候选")
        if summary["retry_candidate_counts"]:
            for k, v in sorted(summary["retry_candidate_counts"].items()):
                lines.append(f"- `{k}`: {v}")
        else:
            lines.append("- 无")

        lines.append("")
        lines.append("## 问题查询 Top 20")
        if summary["top_issue_queries"]:
            for query, cnt in summary["top_issue_queries"]:
                lines.append(f"- `{query}`: {cnt}")
        else:
            lines.append("- 无")

        lines.append("")
        lines.append(f"运行目录: `{summary.get('run_dir')}`")

        with open(self._summary_md_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    def _close_files(self):
        if self._issue_file:
            self._issue_file.close()
            self._issue_file = None
        if self._entity_file:
            self._entity_file.close()
            self._entity_file = None
        if self._retry_file:
            self._retry_file.close()
            self._retry_file = None

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
import unicodedata
from urllib.parse import quote


PREFERENCE_FIELDS = ("briefing_date", "topics", "keywords", "identity")
SOURCE_FIELDS = ("url", "title", "source", "published_at", "summary")
CALL_ID_PATTERN = re.compile(r"(?:call|tool)[_-][A-Za-z0-9_-]{1,100}")
TEXT_ARGUMENTS = {
    "list_dir": ("path",),
    "read_file": ("path",),
    "search_content": ("dir", "keyword"),
    "write_file": ("path", "content"),
    "search_news": ("query",),
    "finish_briefing": ("headline", "overview"),
}
RESULT_COUNTS = {
    "list_dir": ("entries", "entry_count"),
    "read_file": ("content", "characters_read"),
    "search_content": ("matches", "match_count"),
    "write_file": ("bytes_written", "bytes_written"),
    "bash": ("stdout", "output_characters"),
    "search_news": ("articles", "article_count"),
    "finish_briefing": ("items", "item_count"),
}


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_reparse_point(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _require_directory(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or _is_reparse_point(info):
        raise OSError("运行产物路径必须是真实目录。")


def _argument_metadata(tool_name: str, arguments: dict | None) -> dict | None:
    if arguments is None:
        return None
    metadata = {}
    for field in TEXT_ARGUMENTS.get(tool_name, ()):
        value = arguments.get(field)
        if isinstance(value, str):
            if field in {"path", "dir"} and value == ".":
                metadata[field] = "workspace_root"
            else:
                metadata[f"{field}_characters"] = len(value)
    command = arguments.get("command")
    if tool_name == "bash" and isinstance(command, str):
        words = command.split(maxsplit=1)
        metadata["command_family"] = words[0] if words and words[0] in {"ls", "cat", "wc"} else "unknown"
    if tool_name == "search_news":
        for field, maximum in (("limit", 12), ("lookback_days", 7)):
            value = arguments.get(field)
            if type(value) is int and 1 <= value <= maximum:
                metadata[field] = value
    items = arguments.get("items")
    if tool_name == "finish_briefing" and isinstance(items, list):
        metadata["item_count"] = len(items)
    return metadata


def _result_metrics(tool_name: str, result: dict) -> dict:
    if tool_name not in RESULT_COUNTS or "error" in result:
        return {}
    field, metric = RESULT_COUNTS[tool_name]
    value = result.get(field)
    metrics = {}
    if isinstance(value, (str, list)):
        metrics[metric] = len(value)
    elif type(value) is int:
        metrics[metric] = value
    if tool_name == "bash":
        metrics["exit_code"] = 0
    truncated = result.get("truncated")
    if isinstance(truncated, bool):
        metrics["truncated"] = truncated
    return metrics


def _markdown_text(value: str) -> str:
    text = " ".join(value.split())
    text = "".join(char for char in text if unicodedata.category(char) not in {"Cc", "Cf", "Cs"})
    return re.sub(r"([\\`*_\[\]<>#!|])", r"\\\1", text)


def _briefing_markdown(result: dict) -> str:
    lines = [f"# {_markdown_text(result['headline'])}", "", _markdown_text(result["overview"])]
    for item in result["items"]:
        link = re.sub(r"[\ud800-\udfff]", "\ufffd", item["url"])
        url = quote(link, safe=":/?#[]@!$&'()*+,;=%-._~")
        source = _markdown_text(item["source"])
        published = _markdown_text(item["published_at"])
        lines.extend([
            "", f"## {_markdown_text(item['title'])}", "", _markdown_text(item["summary"]), "",
            f"**入选理由** {_markdown_text(item['reason'])}", "",
            f"**来源** {source} · {published} · [阅读原文](<{url}>)",
        ])
    return "\n".join(lines) + "\n"


class RunArtifacts:
    """Persist one attempt's input, evidence, tool metadata, result and status."""

    def __init__(self, work_dir: Path):
        self.directory = Path(work_dir) / "artifacts"
        self.started_at: str | None = None

    def start(self, preferences: dict, *, job_id: int | None, tool_demo: bool) -> None:
        _require_directory(self.directory.parent)
        self.directory.mkdir(mode=0o700)
        self.started_at = _timestamp()
        inputs = {field: preferences[field] for field in PREFERENCE_FIELDS if field in preferences}
        inputs.update(job_id=job_id, tool_demo=tool_demo)
        self._write_json("input.json", inputs)
        self.save_sources([])
        with (self.directory / "tool_calls.jsonl").open("x", encoding="utf-8"):
            pass
        self._write_status("running")

    def save_sources(self, articles: list[dict]) -> None:
        by_url = {}
        for article in articles:
            url = article.get("url")
            if isinstance(url, str) and url and url not in by_url:
                by_url[url] = {field: article[field] for field in SOURCE_FIELDS if field in article}
        self._write_json("sources.json", list(by_url.values()))

    def record_tool(self, *, tool_name: str, round_number: int, call_number: int, call_id: str,
                    arguments: dict | None, result: dict, elapsed_ms: float) -> None:
        self._require_started()
        trace_path = self.directory / "tool_calls.jsonl"
        trace_info = trace_path.lstat()
        if not stat.S_ISREG(trace_info.st_mode) or trace_info.st_nlink != 1 or _is_reparse_point(trace_info):
            raise OSError("工具记录路径必须是独立的普通文件。")
        succeeded = "error" not in result
        known_tool = tool_name if tool_name in RESULT_COUNTS else "unknown"
        record = {
            "timestamp": _timestamp(),
            "tool_name": known_tool,
            "round_number": round_number,
            "call_number": call_number,
            "call_id": call_id if CALL_ID_PATTERN.fullmatch(call_id) else None,
            "arguments": _argument_metadata(known_tool, arguments),
            "success": succeeded,
            "error": None if succeeded else result["error"],
            "result": _result_metrics(known_tool, result),
            "elapsed_ms": round(elapsed_ms, 3),
        }
        with trace_path.open("a", encoding="utf-8", errors="backslashreplace", newline="\n") as trace:
            trace.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")

    def complete(self, result: dict) -> None:
        self._write_json("briefing.json", result)
        self._write_text("briefing.md", _briefing_markdown(result))
        self._write_status("completed")

    def fail(self, message: str) -> None:
        if self.started_at is not None:
            self._write_status("failed", error=message)

    def _require_started(self) -> None:
        if self.started_at is None:
            raise RuntimeError("运行产物目录尚未初始化。")
        _require_directory(self.directory.parent)
        _require_directory(self.directory)

    def _write_status(self, status: str, *, error: str | None = None) -> None:
        self._write_json("status.json", {
            "status": status,
            "started_at": self.started_at,
            "finished_at": None if status == "running" else _timestamp(),
            "error": error,
        })

    def _write_json(self, filename: str, value: object) -> None:
        self._write_text(filename, json.dumps(value, ensure_ascii=False, indent=2) + "\n")

    def _write_text(self, filename: str, value: str) -> None:
        self._require_started()
        temporary = NamedTemporaryFile(dir=self.directory, mode="w", encoding="utf-8", errors="backslashreplace",
                                       newline="\n", delete=False)
        temp_path = Path(temporary.name)
        try:
            with temporary:
                temporary.write(value)
            os.replace(temp_path, self.directory / filename)
        finally:
            temp_path.unlink(missing_ok=True)

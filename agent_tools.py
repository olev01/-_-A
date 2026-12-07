import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import tempfile


MAX_FILE_BYTES = 32_768
MAX_SCAN_ENTRIES = 240
MAX_HITS = 40
RESERVED_NAMES = re.compile(r"(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])", re.I)
PATH_SEGMENT = re.compile(r"[\w. -]{1,80}")


class ToolError(ValueError):
    """A recoverable tool invocation error reported to the model."""


def tool_schema(name, description, properties, required=None):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": list(properties) if required is None else required,
                "additionalProperties": False,
            },
        },
    }


def string_field(description):
    return {"type": "string", "description": description}


PATH_FIELD = string_field("工作目录下的相对路径，使用 / 分隔，. 表示根目录")
FILE_SCHEMAS = [
    tool_schema("list_dir", "列出工作目录中的文件和子目录。", {"path": PATH_FIELD}),
    tool_schema("read_file", "读取工作目录里的 UTF-8 文本。", {"path": PATH_FIELD}),
    tool_schema("search_content", "递归按关键词搜索工作目录内的文本。", {
        "keyword": string_field("用于匹配文件内容的关键词"), "dir": PATH_FIELD,
    }),
    tool_schema("write_file", "将 UTF-8 文本写入工作目录，可用于保存候选线索。artifacts/ 由程序记录，只可读取。", {
        "path": PATH_FIELD, "content": string_field("要保存的文本"),
    }),
    tool_schema("bash", "执行一个只读 Shell 命令。支持 ls、cat 相对路径、wc -l 相对路径。", {
        "command": string_field("单条命令。路径中的空格可用引号包住，路径分隔符使用 /"),
    }),
]


def _entry_status(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ToolError("工作目录内的链接不可访问。")
    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        return "file"
    if stat.S_ISDIR(info.st_mode):
        return "directory"
    raise ToolError("只能访问普通文件和目录。")


class WorkspaceTools:
    def __init__(self, work_dir):
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        if _entry_status(work_dir) != "directory":
            raise ToolError("工作目录无效。")
        self.root = work_dir.resolve()
        self.functions = {
            "list_dir": self.list_dir,
            "read_file": self.read_file,
            "search_content": self.search_content,
            "write_file": self.write_file,
            "bash": self.bash,
        }

    def _path(self, value):
        if not isinstance(value, str) or not value or len(value) > 240:
            raise ToolError("请提供有效的工作目录相对路径。")
        normalized = value.replace("\\", "/")
        if normalized.startswith("/"):
            raise ToolError("请使用工作目录相对路径。")
        parts = [part for part in normalized.split("/") if part not in {"", "."}]
        if len(parts) > 8:
            raise ToolError("目录层级过多。")
        path = self.root
        for part in parts:
            if (not PATH_SEGMENT.fullmatch(part) or part != part.strip() or part.endswith(".")
                    or RESERVED_NAMES.fullmatch(part.split(".", 1)[0].rstrip())):
                raise ToolError("路径包含无效目录或文件名。")
            path = path / part
            _entry_status(path)
        return path

    def _file(self, value):
        path = self._path(value)
        if _entry_status(path) != "file":
            raise ToolError("文件不存在或无法读取。")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ToolError("文件超过 32 KiB。")
        return path

    def _relative(self, path):
        return path.relative_to(self.root).as_posix()

    def list_dir(self, path):
        directory = self._path(path)
        if _entry_status(directory) != "directory":
            raise ToolError("目录不存在。")
        entries = []
        for index, entry in enumerate(directory.iterdir()):
            if index >= MAX_SCAN_ENTRIES:
                return {"entries": entries, "truncated": True}
            try:
                kind = _entry_status(entry)
            except ToolError:
                continue
            if kind:
                entries.append({"path": self._relative(entry), "type": kind})
        return {"entries": sorted(entries, key=lambda entry: entry["path"]), "truncated": False}

    def read_file(self, path):
        file = self._file(path)
        with file.open("rb") as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise ToolError("文件超过 32 KiB。")
        try:
            return {"path": self._relative(file), "content": data.decode("utf-8-sig")}
        except UnicodeDecodeError:
            raise ToolError("只支持 UTF-8 文本。") from None

    def search_content(self, keyword, dir):
        if not isinstance(keyword, str) or not keyword.strip() or len(keyword) > 120:
            raise ToolError("请提供 1 到 120 个字符的关键词。")
        directory = self._path(dir)
        if _entry_status(directory) != "directory":
            raise ToolError("目录不存在。")
        needle = keyword.casefold()
        queue = [directory]
        matches = []
        scanned = 0
        for folder in queue:
            for entry in folder.iterdir():
                scanned += 1
                if scanned > MAX_SCAN_ENTRIES:
                    return {"matches": matches, "truncated": True}
                relative = self._relative(entry)
                try:
                    kind = _entry_status(entry)
                    if kind == "directory":
                        queue.append(entry)
                    if kind != "file":
                        continue
                    content = self.read_file(relative)["content"]
                except (OSError, ToolError):
                    continue
                for line_number, line in enumerate(content.splitlines(), start=1):
                    if needle in line.casefold():
                        matches.append({"path": relative, "line": line_number, "text": line[:240]})
                        if len(matches) >= MAX_HITS:
                            return {"matches": matches, "truncated": True}
        return {"matches": matches, "truncated": False}

    def write_file(self, path, content):
        if not isinstance(content, str):
            raise ToolError("文件内容必须是文本。")
        data = content.encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise ToolError("文件超过 32 KiB。")
        destination = self._path(path)
        relative_parts = destination.relative_to(self.root).parts
        if relative_parts and relative_parts[0].casefold() == "artifacts":
            raise ToolError("artifacts/ 用于保存任务记录，请把笔记写入其他路径。")
        if _entry_status(destination) == "directory":
            raise ToolError("文件路径指向目录。")
        destination.parent.mkdir(parents=True, exist_ok=True)
        stream = tempfile.NamedTemporaryFile(dir=destination.parent, delete=False)
        temporary = Path(stream.name)
        try:
            with stream:
                stream.write(data)
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
        return {"path": self._relative(destination), "bytes_written": len(data)}

    def bash(self, command):
        if not isinstance(command, str) or not command.strip() or len(command) > 300:
            raise ToolError("请提供有效的只读 Shell 命令。")
        try:
            args = shlex.split(command)
        except ValueError:
            raise ToolError("命令中的引号无效。") from None
        file = None
        if args == ["ls"]:
            name = "ls"
        elif len(args) == 2 and args[0] == "cat":
            name, file = "cat", self._file(args[1])
        elif len(args) == 3 and args[:2] == ["wc", "-l"]:
            name, file = "wc", self._file(args[2])
        else:
            raise ToolError("仅支持 ls、cat 相对路径、wc -l 相对路径。")

        # Only these fixed scripts reach a shell. File paths are data in a subprocess environment variable.
        env = {"BRIEFING_INPUT_FILE": str(file)} if file else {}
        if os.name == "nt":
            system_root = os.environ.get("SystemRoot", r"C:\Windows")
            env.update({"SystemRoot": system_root, "WINDIR": system_root})
            shell = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            script = {
                "ls": "Get-ChildItem -Force -Name | Select-Object -First 100",
                "cat": "[Console]::Write([IO.File]::ReadAllText($env:BRIEFING_INPUT_FILE))",
                "wc": "[regex]::Matches([IO.File]::ReadAllText($env:BRIEFING_INPUT_FILE), '\\n').Count",
            }[name]
            setup = "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
            invocation = [str(shell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", setup + script]
        else:
            env.update({"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"})
            script = {
                "ls": "ls -1A | head -n 100",
                "cat": 'cat -- "$BRIEFING_INPUT_FILE"',
                "wc": 'wc -l < "$BRIEFING_INPUT_FILE"',
            }[name]
            invocation = ["/bin/sh", "-c", script]
        try:
            result = subprocess.run(invocation, cwd=self.root, env=env, stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=12, encoding="utf-8", errors="replace",
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise ToolError("命令超时。") from None
        if result.returncode:
            raise ToolError("命令执行失败。")
        output = result.stdout
        return {"stdout": output[:12_000], "truncated": len(output) > 12_000}


def decode_arguments(value):
    if not isinstance(value, str) or len(value) > 100_000:
        raise ToolError("工具参数过长或格式无效。")
    try:
        arguments = json.loads(value)
    except (ValueError, RecursionError):
        raise ToolError("工具参数必须是有效的 JSON 对象。") from None
    if not isinstance(arguments, dict):
        raise ToolError("工具参数必须是 JSON 对象。")
    return arguments

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
codezh —— 开源工程中文化与代码职责标注工具

只做三件事：
  1. 把工程复制一份到输出目录，原始工程一个字节都不改；
  2. 文档（Markdown / Notebook）里的自然语言逐条翻成中文，
     代码块、链接地址、命令、路径、变量名、版本号原样保留；
  3. 给每个代码文件生成一句中文职责说明，汇总到 FILEMAP.md，
     并把说明以注释形式加到副本文件的头部。

只用 Python 标准库，兼容任意 OpenAI 接口（/chat/completions）。

示例：
  python3 codezh.py https://github.com/owner/repo \
      --api-base https://api.deepseek.com/v1 --api-key sk-xxx --model deepseek-chat
  python3 codezh.py ./project --out ./project-zh
  python3 codezh.py ./project --mock        # 离线自检，不调用模型
  python3 codezh.py ./project --dry-run     # 只列出会处理哪些文件
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

PROMPT_VERSION = "cz1"

# 调试钩子：宿主（如本地控制台）可以挂一个回调，把内部细节接出去。
DEBUG_HOOK = None


def dbg(msg: str, level: str = "info") -> None:
    hook = DEBUG_HOOK
    if hook is None:
        return
    try:
        hook(level, msg)
    except Exception:
        pass

TARGET_NAMES = {
    "zh": "简体中文",
    "zh-cn": "简体中文",
    "zh-tw": "繁体中文",
    "ja": "日语",
    "en": "英语",
}

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "bower_components", ".venv", "venv", "env",
    "dist", "build", ".next", ".nuxt", "target", "out", "coverage", ".idea", ".vscode",
    "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".gradle",
    ".terraform", "vendor", "Pods", ".cache", ".turbo", ".svelte-kit",
}

DOC_EXTS = {".md", ".markdown", ".mdx", ".mdown", ".mkd"}
DOC_STEMS = {
    "readme", "changelog", "changes", "contributing", "code_of_conduct",
    "security", "support", "faq", "install", "usage", "authors", "governance",
}

CODE_EXTS = {
    ".py", ".pyx", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".java", ".kt", ".kts",
    ".go", ".rs", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".cs", ".rb", ".php",
    ".swift", ".dart", ".scala", ".lua", ".m", ".mm", ".pl", ".r", ".ex", ".exs",
    ".hs", ".clj", ".sh", ".bash", ".zsh", ".ps1", ".sql", ".vue", ".svelte",
    ".html", ".htm", ".css", ".scss", ".less", ".gradle", ".groovy",
}

# 注释风格：前缀、后缀
COMMENT_STYLE = {
    ".py": ("# ", ""), ".pyx": ("# ", ""), ".sh": ("# ", ""), ".bash": ("# ", ""),
    ".zsh": ("# ", ""), ".rb": ("# ", ""), ".pl": ("# ", ""), ".r": ("# ", ""),
    ".ex": ("# ", ""), ".exs": ("# ", ""), ".ps1": ("# ", ""), ".yml": ("# ", ""),
    ".yaml": ("# ", ""),
    ".js": ("// ", ""), ".jsx": ("// ", ""), ".ts": ("// ", ""), ".tsx": ("// ", ""),
    ".mjs": ("// ", ""), ".cjs": ("// ", ""), ".java": ("// ", ""), ".kt": ("// ", ""),
    ".kts": ("// ", ""), ".go": ("// ", ""), ".rs": ("// ", ""), ".c": ("// ", ""),
    ".h": ("// ", ""), ".cc": ("// ", ""), ".cpp": ("// ", ""), ".cxx": ("// ", ""),
    ".hh": ("// ", ""), ".hpp": ("// ", ""), ".cs": ("// ", ""), ".swift": ("// ", ""),
    ".dart": ("// ", ""), ".scala": ("// ", ""), ".m": ("// ", ""), ".mm": ("// ", ""),
    ".groovy": ("// ", ""), ".goto": ("// ", ""), ".gradle": ("// ", ""),
    ".php": ("// ", ""), ".clj": (";; ", ""), ".hs": ("-- ", ""),
    ".sql": ("-- ", ""), ".lua": ("-- ", ""),
    ".css": ("/* ", " */"), ".scss": ("/* ", " */"), ".less": ("/* ", " */"),
    ".html": ("<!-- ", " -->"), ".htm": ("<!-- ", " -->"), ".vue": ("<!-- ", " -->"),
    ".svelte": ("<!-- ", " -->"),
}

SKIP_FILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "cargo.lock",
    "go.sum", "composer.lock", "gemfile.lock", "uv.lock", "bun.lockb",
}

DOC_SYSTEM = """你是一名严谨的技术文档翻译引擎，把 {src} 技术文档逐条翻译成 {tgt}。

必须遵守：
1. 逐条对应：输入 N 条，输出 N 条，编号一一对应，不合并、不拆分、不增删条目。
2. 忠实原文：不总结、不改写、不解释、不补充背景、不省略从句，原文说什么就译什么。
3. 占位符 ⟦数字⟧ 必须原样保留，编号不得修改、不得删除、不得移动错位。
4. 保留行内 Markdown 标记：**粗体**、*斜体*、~~删除线~~、[文字](链接) 中的文字部分要翻，标记要留。
5. 代码、命令、参数、路径、文件名、变量名、函数名、产品名、协议名保留英文原样。
6. 数字、版本号、单位、日期、百分比不得改动。
7. 译文通顺自然，符合中文技术文档习惯；不加「译文：」之类前缀，不加括号注释原文。
8. 某条若只是符号或没有可翻译内容，原样返回该条。

只输出 JSON 数组，形如 [{"i":0,"t":"译文"},{"i":1,"t":"译文"}]。
不要输出代码块标记，不要输出任何解释文字。"""

CODE_SYSTEM = """你是一名代码阅读助手。根据给出的文件片段，用一句简体中文说明该文件在项目中承担的职责。

要求：
1. 只写一句，不超过 40 个字。
2. 只描述能从片段里确认的事实，不罗列函数名，不猜测没出现的业务逻辑。
3. 说「做什么」，不评价代码好坏，不写「本文件是一个」这类废话开头。
4. 如果是配置文件或入口文件，直接点明它负责什么。

只输出 JSON 数组，形如 [{"p":"路径","s":"说明"}]，不要输出其它内容。"""

SUMMARY_SYSTEM = """你是一名资深工程师，要把一份英文技术文档用简体中文介绍给读者。

要求：
1. 只写原文里确实有的信息，不补充、不推测、不评价，宁少勿编。
2. 3-5 条要点，每条一行，以 "- " 开头，每条不超过 40 个字。
3. 直接说内容，不要用「本文档」「该文档」开头，不要复述目录结构。
4. 命令、参数、路径、版本号、专有名词保留英文原样。
5. 原文信息不足就少写几条，不要凑数。
6. 只输出这些要点，不要标题、不要代码块、不要解释。"""

DEF_PATTERNS = [
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+\w+",
    r"^\s*(?:export\s+)?(?:abstract\s+|final\s+)?class\s+\w+",
    r"^\s*(?:export\s+)?(?:interface|type|enum)\s+\w+",
    r"^\s*(?:export\s+)?(?:const|let|var)\s+\w+\s*=\s*(?:require|async|\(|function)",
    r"^\s*def\s+\w+",
    r"^\s*class\s+\w+\s*[\(:]",
    r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+\w+",
    r"^\s*(?:pub\s+)?(?:struct|enum|trait|impl)\s+\w+",
    r"^\s*func\s+(?:\([^)]*\)\s*)?\w+",
    r"^\s*(?:public|private|protected|internal|static|final|abstract|\s)*\s*(?:class|interface|enum|record)\s+\w+",
    r"^\s*module\.exports",
    r"^\s*(?:export\s+)?default\s+\w+",
]


# --------------------------------------------------------------------------- #
# 统计
# --------------------------------------------------------------------------- #

class Stats:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.files_done = 0
        self.files_skipped = 0
        self.files_failed = 0
        self.units = 0
        self.units_failed = 0
        self.chars = 0
        self.calls = 0
        self.docs: list[dict] = []
        self.codes: list[dict] = []
        self.skips: list[dict] = []

    def add(self, **kw) -> None:
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, getattr(self, k) + v)


# --------------------------------------------------------------------------- #
# 模型调用
# --------------------------------------------------------------------------- #

class LLM:
    def __init__(self, base_url: str, api_key: str, model: str,
                 timeout: int = 180, retries: int = 4, verbose: bool = False) -> None:
        self.url = self._normalize(base_url)
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.retries = retries
        self.verbose = verbose

    @staticmethod
    def _normalize(url: str) -> str:
        u = (url or "").strip().rstrip("/")
        if not u:
            u = "https://api.openai.com/v1"
        if u.endswith("/chat/completions"):
            return u
        return u + "/chat/completions"

    def complete(self, system: str, user: str, temperature: float = 0.2,
                 max_tokens: int = 4096) -> str:
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer %s" % self.api_key,
        }
        last_err = ""
        for attempt in range(self.retries):
            req = urllib.request.Request(self.url, data=data, headers=headers, method="POST")
            t0 = time.time()
            dbg("POST %s · %d 字符 · 第 %d 次" % (self.url, len(data), attempt + 1))
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8", "replace"))
                content = payload["choices"][0]["message"]["content"]
                usage = payload.get("usage") or {}
                tok = ""
                if usage.get("prompt_tokens") is not None:
                    tok = " · token in/out %s/%s" % (
                        usage.get("prompt_tokens"), usage.get("completion_tokens", "?"))
                dbg("← %d 字符 · %.1fs%s" % (len(content), time.time() - t0, tok), "ok")
                return content
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:400]
                last_err = "HTTP %s %s" % (exc.code, detail)
                if exc.code in (408, 409, 425, 429) or exc.code >= 500:
                    dbg("HTTP %s，%.0fs 后重试：%s" % (exc.code, min(2 ** attempt + random.random(), 20),
                                                    detail[:160]), "warn")
                    time.sleep(min(2 ** attempt + random.random(), 20))
                    continue
                dbg("HTTP %s 不可重试：%s" % (exc.code, detail[:160]), "err")
                raise RuntimeError(last_err)
            except (urllib.error.URLError, TimeoutError, OSError, KeyError) as exc:
                last_err = "%s: %s" % (type(exc).__name__, exc)
                dbg("请求异常 %s，准备重试" % last_err[:160], "warn")
                time.sleep(min(2 ** attempt + random.random(), 20))
                continue
        raise RuntimeError("模型调用失败：%s" % last_err)


def load_json_array(text: str) -> list:
    s = text.strip()
    s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    try:
        val = json.loads(s)
        if isinstance(val, list):
            return val
        if isinstance(val, dict):
            for key in ("results", "data", "items", "output"):
                if isinstance(val.get(key), list):
                    return val[key]
    except Exception:
        pass
    match = re.search(r"\[[\s\S]*\]", s)
    if match:
        try:
            val = json.loads(match.group(0))
            if isinstance(val, list):
                return val
        except Exception:
            pass
    raise ValueError("返回内容不是合法 JSON 数组：%s" % s[:200].replace("\n", " "))


# --------------------------------------------------------------------------- #
# 缓存
# --------------------------------------------------------------------------- #

class Cache:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.data: dict[str, str] = {}
        if path and path.exists():
            try:
                self.data = json.loads(path.read_text("utf-8"))
            except Exception:
                self.data = {}

    @staticmethod
    def key(*parts: str) -> str:
        return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()

    def get(self, key: str) -> str | None:
        with self.lock:
            return self.data.get(key)

    def put(self, key: str, val: str) -> None:
        with self.lock:
            self.data[key] = val

    def save(self) -> None:
        if not self.path:
            return
        with self.lock:
            snapshot = dict(self.data)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(snapshot, ensure_ascii=False), "utf-8")
            tmp.replace(self.path)
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# 行内保护：把不该翻译的东西换成占位符
# --------------------------------------------------------------------------- #

def protect(text: str) -> tuple[str, list[str]]:
    tokens: list[str] = []

    def tok(value: str) -> str:
        tokens.append(value)
        return "⟦%d⟧" % (len(tokens) - 1)

    t = text
    t = re.sub(r"`[^`\n]+`", lambda m: tok(m.group(0)), t)          # 行内代码
    t = re.sub(r"!\[[^\]]*\]\([^)\s]*(?:\s+\"[^\"]*\")?\)",
               lambda m: tok(m.group(0)), t)                        # 图片整体
    t = re.sub(r"\]\(([^)\n]+)\)", lambda m: "](" + tok(m.group(1)) + ")", t)  # 链接地址
    t = re.sub(r"\]\[([^\]\n]*)\]", lambda m: "][" + tok(m.group(1)) + "]", t)  # 引用式链接
    t = re.sub(r"</?[A-Za-z][^>\n]{0,200}>", lambda m: tok(m.group(0)), t)      # HTML / JSX
    t = re.sub(r"(?:https?|ftp)://[^\s<>()\]`]+", lambda m: tok(m.group(0)), t)  # 裸链接
    t = re.sub(r"\$[^$\n]{1,200}\$", lambda m: tok(m.group(0)), t)              # 行内公式
    return t, tokens


def restore(text: str, tokens: list[str]) -> str:
    def sub(match: re.Match) -> str:
        idx = int(match.group(1))
        return tokens[idx] if 0 <= idx < len(tokens) else match.group(0)

    return re.sub(r"⟦(\d+)⟧", sub, text)


PLACEHOLDER_RE = re.compile(r"⟦\d+⟧")


def cjk_ratio(text: str) -> float:
    total = sum(1 for c in text if not c.isspace())
    if not total:
        return 0.0
    return len(re.findall(r"[\u4e00-\u9fff]", text)) / total


# --------------------------------------------------------------------------- #
# Markdown 结构解析
# --------------------------------------------------------------------------- #

@dataclass
class Unit:
    index: int
    src: str
    masked: str = ""
    tokens: list[str] = field(default_factory=list)


@dataclass
class Doc:
    nodes: list = field(default_factory=list)
    units: list[Unit] = field(default_factory=list)


FENCE_OPEN = re.compile(r"^(\s*)(`{3,}|~{3,})(.*)$")
HEADING = re.compile(r"^(#{1,6})[ \t]+(.*?)(?:[ \t]+(#+))?[ \t]*$")
SETEXT = re.compile(r"^\s*(=+|-{3,})\s*$")
LIST_ITEM = re.compile(r"^(\s*)([-*+]|\d{1,3}[.)])[ \t]+(.*)$")
QUOTE = re.compile(r"^(\s*(?:>[ \t]?)+)(.*)$")
REFDEF = re.compile(r"^\[[^\]]+\]:[ \t]*\S+")
FOOTNOTE = re.compile(r"^\[\^([^\]]+)\]:[ \t]*(.*)$")
HRULE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
SEP_CELL = re.compile(r"^:?-{2,}:?$")


def _is_block_start(line: str) -> bool:
    if not line.strip():
        return True
    return bool(
        FENCE_OPEN.match(line) or HEADING.match(line) or LIST_ITEM.match(line)
        or QUOTE.match(line) or line.lstrip().startswith("|")
        or line.lstrip().startswith("<") or REFDEF.match(line) or HRULE.match(line)
        or re.match(r"^\s*=+\s*$", line)
    )


def _is_media_only(line: str) -> bool:
    """整行只有图片、链接或标签，没有可译文字（徽章、封面图等）。"""
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", line)
    s = re.sub(r"\[[^\]]*\]\([^)]*\)", "", s)
    s = re.sub(r"<[^>]+>", "", s)
    return not s.strip()


def _join_lines(parts: list[str]) -> str:
    if not parts:
        return ""
    out = parts[0].rstrip()
    for nxt in parts[1:]:
        nxt = nxt.strip()
        if not nxt:
            continue
        cjk_tail = cjk_ratio(out[-2:]) > 0
        cjk_head = cjk_ratio(nxt[:2]) > 0
        out += ("" if (cjk_tail or cjk_head) else " ") + nxt
    return out


def parse_markdown(text: str) -> Doc:
    doc = Doc()
    lines = text.split("\n")
    n = len(lines)
    i = 0

    def add_unit(body: str) -> int:
        doc.units.append(Unit(index=len(doc.units), src=body))
        return len(doc.units) - 1

    # 头部 frontmatter 原样保留
    if n >= 2 and lines[0].strip() == "---":
        j = 1
        while j < n and lines[j].strip() not in ("---", "..."):
            j += 1
        if j < n:
            for k in range(j + 1):
                doc.nodes.append(("raw", lines[k]))
            i = j + 1

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            doc.nodes.append(("blank", ""))
            i += 1
            continue

        # 围栏代码块：整体原样保留
        m = FENCE_OPEN.match(line)
        if m and (m.group(2).startswith("```") or m.group(2).startswith("~~~")):
            fence_char = m.group(2)[0]
            fence_len = len(m.group(2))
            closer = re.compile(r"^\s*" + re.escape(fence_char) + "{" + str(fence_len) + r",}\s*$")
            doc.nodes.append(("raw", line))
            i += 1
            while i < n:
                doc.nodes.append(("raw", lines[i]))
                if closer.match(lines[i]):
                    i += 1
                    break
                i += 1
            continue

        # 注释块
        if stripped.startswith("<!--"):
            doc.nodes.append(("raw", line))
            i += 1
            while i < n:
                doc.nodes.append(("raw", lines[i]))
                if "-->" in lines[i]:
                    i += 1
                    break
                i += 1
            continue

        # HTML 块整段保留
        if stripped.startswith("<"):
            while i < n and lines[i].strip():
                doc.nodes.append(("raw", lines[i]))
                i += 1
            continue

        # 分割线
        if HRULE.match(line):
            doc.nodes.append(("raw", line))
            i += 1
            continue

        # 孤立的下划线（没有标题文字时原样保留）
        if SETEXT.match(line):
            doc.nodes.append(("raw", line))
            i += 1
            continue

        # 链接引用定义
        if REFDEF.match(line):
            doc.nodes.append(("raw", line))
            i += 1
            continue

        # 脚注
        fm = FOOTNOTE.match(line)
        if fm:
            doc.nodes.append(("line", "[^%s]: " % fm.group(1), add_unit(fm.group(2)), ""))
            i += 1
            continue

        # 表格
        if stripped.startswith("|"):
            rows = []
            while i < n and lines[i].lstrip().startswith("|"):
                row_line = lines[i].strip()
                lead = row_line.startswith("|")
                tail = row_line.endswith("|") and len(row_line) > 1
                inner = row_line[1:] if lead else row_line
                inner = inner[:-1] if tail else inner
                cells = [c.strip() for c in inner.split("|")]
                if cells and all(SEP_CELL.match(c) for c in cells if c):
                    rows.append(("raw", lines[i]))
                else:
                    uids = [add_unit(c) if c else "" for c in cells]
                    rows.append(("row", lead, tail, uids))
                i += 1
            doc.nodes.append(("table", rows))
            continue

        # 标题
        hm = HEADING.match(line)
        if hm:
            suffix = (" " + hm.group(3)) if hm.group(3) else ""
            doc.nodes.append(("line", hm.group(1) + " ", add_unit(hm.group(2)), suffix))
            i += 1
            continue

        # 列表项（含缩进续行）
        lm = LIST_ITEM.match(line)
        if lm:
            indent, marker, body = lm.group(1), lm.group(2), lm.group(3)
            parts = [body]
            i += 1
            while i < n:
                nxt = lines[i]
                if not nxt.strip():
                    break
                if LIST_ITEM.match(nxt) or HEADING.match(nxt) or FENCE_OPEN.match(nxt) \
                        or nxt.lstrip().startswith("|") or HRULE.match(nxt):
                    break
                if len(nxt) - len(nxt.lstrip()) <= len(indent):
                    break
                parts.append(nxt)
                i += 1
            doc.nodes.append(("line", indent + marker + " ", add_unit(_join_lines(parts)), ""))
            continue

        # 引用
        qm = QUOTE.match(line)
        if qm:
            prefix, body = qm.group(1), qm.group(2)
            inner_list = LIST_ITEM.match(body)
            inner_head = HEADING.match(body)
            if inner_list:
                prefix += inner_list.group(1) + inner_list.group(2) + " "
                body = inner_list.group(3)
            elif inner_head:
                prefix += inner_head.group(1) + " "
                body = inner_head.group(2)
            doc.nodes.append(("line", prefix, add_unit(body), ""))
            i += 1
            continue

        # 缩进代码块
        if line.startswith("    ") or line.startswith("\t"):
            while i < n and (lines[i].startswith("    ") or lines[i].startswith("\t") or not lines[i].strip()):
                doc.nodes.append(("raw", lines[i]))
                i += 1
            continue

        # 下划线式标题：标题行 + ====
        if stripped and i + 1 < n and re.match(r"^\s*=+\s*$", lines[i + 1]):
            doc.nodes.append(("line", "", add_unit(stripped), ""))
            doc.nodes.append(("raw", lines[i + 1]))
            i += 2
            continue

        # 整行只有徽章 / 图片：单独成行，不和后面的段落合并
        if _is_media_only(line):
            doc.nodes.append(("line", "", add_unit(line.rstrip()), ""))
            i += 1
            continue

        # 段落
        parts = [line]
        i += 1
        while i < n and not _is_block_start(lines[i]) and not _is_media_only(lines[i]):
            parts.append(lines[i])
            i += 1
        doc.nodes.append(("line", "", add_unit(_join_lines(parts)), ""))

    return doc


def render_doc(doc: Doc, translated: dict[int, str]) -> str:
    out: list[str] = []
    for node in doc.nodes:
        kind = node[0]
        if kind in ("raw", "blank"):
            out.append(node[1])
        elif kind == "line":
            _, prefix, uid, suffix = node
            body = translated.get(uid)
            if body is None:
                body = doc.units[uid].src
            out.append(prefix + body + suffix)
        elif kind == "table":
            for row in node[1]:
                if row[0] == "raw":
                    out.append(row[1])
                    continue
                _, lead, tail, uids = row
                cells = []
                for cell in uids:
                    if cell == "":
                        cells.append("")
                    else:
                        cells.append(translated.get(cell) or doc.units[cell].src)
                joined = " | ".join(cells)
                if lead and tail:
                    out.append("| " + joined + " |")
                elif lead:
                    out.append("| " + joined)
                elif tail:
                    out.append(joined + " |")
                else:
                    out.append(joined)
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# 文档翻译
# --------------------------------------------------------------------------- #

def make_batches(units: list[Unit], max_chars: int, max_units: int = 40) -> list[list[Unit]]:
    batches: list[list[Unit]] = []
    cur: list[Unit] = []
    size = 0
    for u in units:
        length = len(u.masked)
        if cur and (size + length > max_chars or len(cur) >= max_units):
            batches.append(cur)
            cur, size = [], 0
        cur.append(u)
        size += length
    if cur:
        batches.append(cur)
    return batches


def _check_unit(u: Unit, text: str) -> str | None:
    """校验单条译文，合格返回还原后的文本，不合格返回 None。"""
    if not isinstance(text, str):
        return None
    t = text.replace("\r", " ").replace("\n", " ").strip()
    if not t:
        return None
    t = t.strip("\"“”")
    src_ph = sorted(PLACEHOLDER_RE.findall(u.masked))
    out_ph = sorted(PLACEHOLDER_RE.findall(t))
    if src_ph != out_ph:
        return None
    if "```" in t and "```" not in u.masked:
        return None
    slen = len(u.masked)
    if slen >= 30:
        if len(t) > slen * 3 + 80 or len(t) < slen * 0.15:
            return None
    return restore(t, u.tokens)


def translate_batch(batch: list[Unit], ctx: dict, llm: LLM, args,
                    stats: Stats, strict: bool = False) -> tuple[dict[int, str], list[Unit]]:
    payload = {
        "文档": ctx["doc"],
        "标题": ctx["title"],
        "待翻译": [{"i": u.index, "t": u.masked} for u in batch],
    }
    if ctx.get("glossary"):
        payload["术语"] = ctx["glossary"]
    system = DOC_SYSTEM.replace("{src}", args.source_lang) \
                       .replace("{tgt}", TARGET_NAMES.get(args.target, args.target))
    if strict:
        system += "\n\n注意：上一条结果不合格。请严格保持条目数量与占位符，逐条重译，只输出 JSON。"
    user = json.dumps(payload, ensure_ascii=False)
    raw = llm.complete(system, user, temperature=0.0 if strict else 0.2,
                       max_tokens=args.max_tokens)
    stats.add(calls=1, chars=len(user))
    got: dict[int, str] = {}
    for item in load_json_array(raw):
        if not isinstance(item, dict):
            continue
        idx, text = item.get("i"), item.get("t")
        if isinstance(idx, int) and isinstance(text, str):
            got[idx] = text

    ok: dict[int, str] = {}
    bad: list[Unit] = []
    for u in batch:
        res = _check_unit(u, got.get(u.index, ""))
        if res is None:
            bad.append(u)
        else:
            ok[u.index] = res
    return ok, bad


def _clip_for_summary(text: str, head: int = 9000, tail: int = 2500) -> str:
    if len(text) <= head + tail:
        return text
    return text[:head] + "\n\n…（中间省略）…\n\n" + text[-tail:]


def summarize_doc(text: str, rel: str, llm: LLM, cache: Cache | None,
                  args, stats: Stats) -> str | None:
    """为一篇文档生成中文要点。失败返回 None，绝不阻塞正文。"""
    if not text.strip():
        return None
    body = _clip_for_summary(text)
    key = Cache.key("summary", getattr(args, "model", ""), getattr(args, "target", "zh"),
                    PROMPT_VERSION, hashlib.sha1(body.encode("utf-8")).hexdigest())
    if cache is not None and not getattr(args, "mock", False):
        hit = cache.get(key)
        if hit:
            dbg("%s：AI 总结命中缓存" % rel, "ok")
            return hit
    if getattr(args, "mock", False):
        return "- （离线自检，未调用模型）\n- 原文 %d 字符" % len(text)

    user = json.dumps({"文件": rel, "原文": body}, ensure_ascii=False)
    try:
        raw = llm.complete(SUMMARY_SYSTEM, user, temperature=0.2, max_tokens=600)
    except Exception as exc:
        dbg("%s：AI 总结失败 %s" % (rel, str(exc)[:120]), "warn")
        return None
    stats.add(calls=1, chars=len(user))

    points: list[str] = []
    for line in raw.strip().splitlines():
        s = line.strip()
        if not s or s.startswith(("```", "#", ">", "|")):
            continue
        s = re.sub(r"^(?:[•·*+]|\d+[.、)])\s*", "", s)
        s = s.lstrip("-").strip()
        if not s:
            continue
        if len(s) > 120:
            s = s[:118] + "…"
        points.append("- " + s)
        if len(points) >= 5:
            break
    if not points:
        dbg("%s：AI 总结为空，跳过" % rel, "warn")
        return None
    out = "\n".join(points)
    dbg("%s：AI 总结 %d 条" % (rel, len(points)), "ok")
    if cache is not None:
        cache.put(key, out)
    return out


def append_summary(text: str, summary: str) -> str:
    """把总结接到 Markdown 末尾，用分隔线隔开，不碰正文一个字符。"""
    return text.rstrip("\n") + "\n\n---\n\n## AI 总结\n\n" + summary.strip() + "\n"


def translate_doc(text: str, rel: str, llm: LLM, cache: Cache | None,
                  args, stats: Stats, with_summary: bool | None = None) -> tuple[str, dict]:
    doc = parse_markdown(text)
    info = {"units": len(doc.units), "failed": 0}
    if not doc.units:
        return text, info

    for u in doc.units:
        u.masked, u.tokens = protect(u.src)

    title = rel
    for u in doc.units[:12]:
        if u.src and len(u.src) < 120:
            title = u.src
            break

    ctx = {"doc": rel, "title": title, "glossary": args.glossary_map}

    translated: dict[int, str] = {}
    pending: list[Unit] = []
    for u in doc.units:
        if not re.search(r"[A-Za-z]", u.masked):
            translated[u.index] = u.src  # 纯符号 / 纯图片，没有可译内容
            continue
        hit = None
        if cache is not None and not args.mock:
            hit = cache.get(Cache.key(args.model, args.target, PROMPT_VERSION, u.src))
        if hit is not None:
            translated[u.index] = hit
        else:
            pending.append(u)

    failed_units: list[Unit] = []

    if args.mock:
        for u in pending:
            translated[u.index] = u.src
        pending = []

    dbg("%s：%d 条，缓存命中 %d，待译 %d" % (
        rel, len(doc.units), len(doc.units) - len(pending), len(pending)))

    for batch in make_batches(pending, args.batch_chars):
        dbg("%s：请求 %d 条 / %d 字符" % (rel, len(batch), sum(len(u.masked) for u in batch)))
        try:
            ok, bad = translate_batch(batch, ctx, llm, args, stats)
        except Exception as exc:  # 整批失败
            ok, bad = {}, list(batch)
            dbg("%s：整批失败 %s" % (rel, str(exc)[:120]), "warn")
            if args.verbose:
                print("    ! 批次失败 %s：%s" % (rel, exc), file=sys.stderr)

        if bad:
            dbg("%s：%d 条未通过校验，重译一次" % (rel, len(bad)), "warn")
            try:
                ok2, bad = translate_batch(bad, ctx, llm, args, stats, strict=True)
                ok.update(ok2)
            except Exception:
                pass

        if bad and len(bad) <= 20:
            for u in list(bad):
                try:
                    ok3, still = translate_batch([u], ctx, llm, args, stats, strict=True)
                    ok.update(ok3)
                    if still:
                        failed_units.append(u)
                except Exception:
                    failed_units.append(u)
        elif bad:
            failed_units.extend(bad)

        for idx, val in ok.items():
            translated[idx] = val
            if cache is not None and not args.mock:
                cache.put(Cache.key(args.model, args.target, PROMPT_VERSION,
                                    doc.units[idx].src), val)

    info["failed"] = len(failed_units)
    if failed_units:
        for u in failed_units[:3]:
            dbg("%s：保留英文原句「%s」" % (rel, u.src[:50]), "err")
    if failed_units and args.verbose:
        for u in failed_units[:5]:
            print("    ! 未通过校验，保留原文：%s" % u.src[:60], file=sys.stderr)

    out_text = render_doc(doc, translated)
    want = getattr(args, "summary", False) if with_summary is None else with_summary
    if want:
        summary = summarize_doc(text, rel, llm, cache, args, stats)
        if summary:
            out_text = append_summary(out_text, summary)
            info["summary"] = True
    return out_text, info


def translate_notebook(text: str, rel: str, llm: LLM, cache: Cache | None,
                       args, stats: Stats) -> tuple[str, dict]:
    nb = json.loads(text)
    total = {"units": 0, "failed": 0}
    markdown_bodies: list[str] = []
    for cell in nb.get("cells", []):
        if cell.get("cell_type") != "markdown":
            continue
        src = "".join(cell.get("source", []))
        if not src.strip():
            continue
        markdown_bodies.append(src)
        out, info = translate_doc(src, rel, llm, cache, args, stats, with_summary=False)
        total["units"] += info["units"]
        total["failed"] += info["failed"]
        cell["source"] = out.splitlines(keepends=True)

    if getattr(args, "summary", False) and markdown_bodies:
        summary = summarize_doc("\n\n".join(markdown_bodies), rel, llm, cache, args, stats)
        if summary:
            body = "## AI 总结\n\n" + summary.strip() + "\n"
            nb.setdefault("cells", []).append({
                "cell_type": "markdown",
                "metadata": {},
                "source": body.splitlines(keepends=True),
            })
            total["summary"] = True
    return json.dumps(nb, ensure_ascii=False, indent=1) + "\n", total


# --------------------------------------------------------------------------- #
# 代码文件说明
# --------------------------------------------------------------------------- #

def build_synopsis(path: Path, rel: str, limit: int = 40) -> str | None:
    try:
        text = path.read_text("utf-8", "replace")
    except Exception:
        return None
    if not text.strip():
        return None
    lines = text.split("\n")
    head = lines[:limit]
    defs: list[str] = []
    for ln in lines[:600]:
        s = ln.strip()
        if not s or s.startswith(("#", "//", "/*", "*", "--")):
            continue
        for pat in DEF_PATTERNS:
            if re.match(pat, ln):
                defs.append(s[:90])
                break
        if len(defs) >= 10:
            break
    body = "\n".join(head)
    if len(body) > 1400:
        body = body[:1400] + "\n…"
    parts = ["路径: %s" % rel, "行数: %d" % len(lines), "开头片段:\n" + body]
    if defs:
        parts.append("主要定义: " + " ; ".join(defs[:8]))
    return "\n".join(parts)


def annotate_header(text: str, summary: str, ext: str) -> str:
    style = COMMENT_STYLE.get(ext)
    if not style:
        return text
    line = "%s文件说明：%s%s" % (style[0], summary, style[1])
    lines = text.split("\n")
    idx = 0
    if ext in (".py", ".pyx"):
        if idx < len(lines) and lines[idx].startswith("#!"):
            idx += 1
        if idx < len(lines) and re.match(r"^#.*coding[:=]", lines[idx]):
            idx += 1
    elif ext in (".sh", ".bash", ".zsh", ".rb", ".pl"):
        if lines and lines[0].startswith("#!"):
            idx = 1
    elif ext == ".php":
        for j, ln in enumerate(lines[:5]):
            if ln.strip().startswith("<?php"):
                idx = j + 1
                break
    return "\n".join(lines[:idx] + [line] + lines[idx:])


def summarize_files(files: list[tuple[str, str]], llm: LLM, cache: Cache | None,
                    args, stats: Stats) -> dict[str, str]:
    """files: [(rel, synopsis)]，返回 rel -> 一句说明。"""
    result: dict[str, str] = {}
    pending: list[tuple[str, str]] = []
    for rel, syn in files:
        hit = None
        if cache is not None and not args.mock:
            hit = cache.get(Cache.key("code", args.model, PROMPT_VERSION, syn))
        if hit:
            result[rel] = hit
        else:
            pending.append((rel, syn))

    if args.mock:
        for rel, _ in pending:
            result[rel] = "（离线自检，未调用模型）"
        return result

    for start in range(0, len(pending), 6):
        chunk = pending[start:start + 6]
        payload = {"文件": [{"p": rel, "代码": syn} for rel, syn in chunk]}
        system = CODE_SYSTEM
        if args.project_hint:
            system += "\n\n项目背景（仅供参考，不要照抄）：" + args.project_hint
        try:
            raw = llm.complete(system, json.dumps(payload, ensure_ascii=False),
                               temperature=0.1, max_tokens=1200)
            stats.add(calls=1)
            dbg("代码说明：第 %d 批 %d 个文件" % (start // 6 + 1, len(chunk)))
            for item in load_json_array(raw):
                if not isinstance(item, dict):
                    continue
                p, s = item.get("p"), item.get("s")
                if isinstance(p, str) and isinstance(s, str) and s.strip():
                    s = re.sub(r"\s+", "", s.strip())[:80]
                    result[p] = s
                    if cache is not None:
                        syn = dict(chunk).get(p, "")
                        if syn:
                            cache.put(Cache.key("code", args.model, PROMPT_VERSION, syn), s)
        except Exception as exc:
            dbg("代码说明第 %d 批失败：%s" % (start // 6 + 1, str(exc)[:120]), "warn")
            if args.verbose:
                print("    ! 代码说明生成失败：%s" % exc, file=sys.stderr)
    return result


def write_filemap(out_root: Path, summary: dict[str, str]) -> None:
    groups: dict[str, list[tuple[str, str]]] = {}
    for rel in sorted(summary):
        parent = str(Path(rel).parent).replace("\\", "/")
        if parent == ".":
            parent = "（根目录）"
        groups.setdefault(parent, []).append((rel, summary[rel]))

    lines = ["# 文件地图", "",
             "> 每个代码文件在项目里的职责，一句话说明；代码本身未做任何改动。", ""]
    for parent in sorted(groups):
        lines.append("## " + parent)
        lines.append("")
        for rel, desc in groups[parent]:
            lines.append("- `%s` — %s" % (Path(rel).name, desc))
        lines.append("")
    (out_root / "FILEMAP.md").write_text("\n".join(lines), "utf-8")


# --------------------------------------------------------------------------- #
# 仓库获取 / 文件扫描 / 复制
# --------------------------------------------------------------------------- #

def parse_repo(spec: str) -> tuple[str, str]:
    m = re.search(r"github\.com[/:]([^/\s]+)/([^/#?\s]+)", spec)
    if m:
        return m.group(1), re.sub(r"\.git$", "", m.group(2))
    m = re.match(r"^([\w.-]+)/([\w.-]+)$", spec.strip())
    if m:
        return m.group(1), re.sub(r"\.git$", "", m.group(2))
    raise ValueError("无法识别仓库地址：%s" % spec)


def fetch_repo(spec: str, workdir: Path, ref: str | None, token: str | None,
               verbose: bool = False) -> Path:
    owner, name = parse_repo(spec)
    if shutil.which("git"):
        url = "https://github.com/%s/%s.git" % (owner, name)
        if token:
            url = "https://%s@github.com/%s/%s.git" % (token, owner, name)
        cmd = ["git", "clone", "--depth", "1", "--single-branch"]
        if ref:
            cmd += ["--branch", ref]
        cmd += [url, str(workdir / name)]
        if verbose:
            print("$ " + " ".join(cmd))
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode == 0:
            return workdir / name
        if verbose:
            print(proc.stderr[-800:], file=sys.stderr)

    # 没有 git 时走压缩包
    branch = ref or "HEAD"
    zip_url = "https://codeload.github.com/%s/%s/zip/%s" % (owner, name, branch)
    req = urllib.request.Request(zip_url, headers={"User-Agent": "codezh"})
    if token:
        req.add_header("Authorization", "Bearer %s" % token)
    archive = workdir / "repo.zip"
    with urllib.request.urlopen(req, timeout=180) as resp, open(archive, "wb") as fh:
        shutil.copyfileobj(resp, fh)
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(workdir)
    dirs = [p for p in workdir.iterdir() if p.is_dir()]
    if not dirs:
        raise RuntimeError("压缩包解压后没有目录")
    return dirs[0]


def classify(path: Path, rel: str) -> str:
    name = path.name
    low = name.lower()
    ext = path.suffix.lower()
    if low.startswith(("license", "copying", "notice", "patents")):
        return "skip"
    if low in SKIP_FILES:
        return "skip"
    if re.search(r"\.min\.(js|css)$", low):
        return "skip"
    if ext in DOC_EXTS:
        return "doc"
    if ext == ".ipynb":
        return "doc"
    stem = Path(low).stem
    if stem in DOC_STEMS and ext in ("", ".txt"):
        return "doc"
    if ext == ".txt" and ("docs/" in rel or rel.startswith("docs")):
        return "doc"
    if ext in CODE_EXTS:
        return "code"
    return "skip"


def scan(root: Path) -> tuple[list[str], list[str]]:
    docs: list[str] = []
    codes: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            if p.is_symlink() or not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            kind = classify(p, rel)
            if kind == "doc":
                docs.append(rel)
            elif kind == "code":
                codes.append(rel)
    return docs, codes


def copy_tree(src: Path, dst: Path) -> None:
    def ignore(dirpath, names):
        return {n for n in names if n in SKIP_DIRS or n == ".git"}

    shutil.copytree(src, dst, ignore=ignore, dirs_exist_ok=True)


# --------------------------------------------------------------------------- #
# 报告
# --------------------------------------------------------------------------- #

def write_report(out_root: Path, args, stats: Stats, started: float,
                 docs_ok: int, docs_skip: int, code_ok: int, code_skip: int) -> None:
    elapsed = time.time() - started
    lines = [
        "# 翻译报告",
        "",
        "- 来源：`%s`" % args.source,
        "- 目标语言：%s" % args.target,
        "- 模型：%s%s" % (args.model, "（离线自检模式）" if args.mock else ""),
        "- 文末 AI 总结：%s" % ("已生成（每篇末尾追加，不是原文内容）"
                              if getattr(args, "summary", False) else "未生成"),
        "- 耗时：%.1f 秒" % elapsed,
        "",
        "## 统计",
        "",
        "| 项目 | 数量 |",
        "| --- | --- |",
        "| 文档已翻译 | %d |" % docs_ok,
        "| 文档跳过（已是中文/无正文） | %d |" % docs_skip,
        "| 文档处理失败 | %d |" % stats.files_failed,
        "| 代码文件已生成说明 | %d |" % code_ok,
        "| 代码文件未生成说明 | %d |" % code_skip,
        "| 翻译条目 | %d |" % stats.units,
        "| 未通过校验（保留原文） | %d |" % stats.units_failed,
        "| 模型请求 | %d |" % stats.calls,
        "| 输入字符 | %d |" % stats.chars,
        "",
        "## 文档明细",
        "",
        "| 文件 | 条目 | 失败 |",
        "| --- | --- | --- |",
    ]
    for row in stats.docs:
        lines.append("| `%s` | %d | %d |" % (row["path"], row["units"], row["failed"]))
    if not stats.docs:
        lines.append("| （无） | 0 | 0 |")

    if stats.skips:
        lines.extend(["", "## 跳过的文件", "", "| 文件 | 原因 |", "| --- | --- |"])
        for row in stats.skips:
            lines.append("| `%s` | %s |" % (row["path"], row["reason"]))

    (out_root / "TRANSLATION_REPORT.md").write_text("\n".join(lines) + "\n", "utf-8")


# --------------------------------------------------------------------------- #
# 术语表
# --------------------------------------------------------------------------- #

def build_glossary(root: Path, docs: list[str], out: Path) -> int:
    counter: dict[str, int] = {}
    for rel in docs:
        try:
            text = (root / rel).read_text("utf-8", "replace")
        except Exception:
            continue
        for term in re.findall(r"`([A-Za-z][A-Za-z0-9_.\-]{2,30})`", text):
            counter[term] = counter.get(term, 0) + 1
        for term in re.findall(r"\b([A-Z][a-z]+(?:[A-Z][a-z]+)+)\b", text):
            counter[term] = counter.get(term, 0) + 1
        for term in re.findall(r"\b([A-Z]{2,8})\b", text):
            counter[term] = counter.get(term, 0) + 1
    top = sorted(counter.items(), key=lambda kv: -kv[1])[:80]
    rows = ["# 术语表：左侧英文保持原样，右侧填写你希望统一的中文译法",
            "# 用法：python3 codezh.py <repo> --glossary glossary.tsv", ""]
    for term, count in top:
        rows.append("%s\t\t# %d" % (term, count))
    out.write_text("\n".join(rows) + "\n", "utf-8")
    return len(top)


def load_glossary(path: str | None) -> dict[str, str]:
    if not path:
        return {}
    p = Path(path).expanduser()
    if not p.exists():
        print("! 术语表不存在：%s" % p, file=sys.stderr)
        return {}
    mapping: dict[str, str] = {}
    for raw in p.read_text("utf-8").split("\n"):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = re.split(r"\t+|\s*=\s*|\s{2,}", line)
        if len(parts) >= 2 and parts[1].strip():
            mapping[parts[0].strip()] = parts[1].strip()
    return mapping


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="codezh",
        description="把开源工程文档翻成中文，并给每个代码文件写一句中文说明。原工程不做任何改动。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""示例：
  python3 codezh.py https://github.com/owner/repo --api-base https://api.deepseek.com/v1 \\
      --api-key sk-xxx --model deepseek-chat
  python3 codezh.py ./project --out ./project-zh
  python3 codezh.py ./project --mock        # 不调用模型，只验证流程与结构
  python3 codezh.py ./project --dry-run     # 只列出会处理哪些文件""",
    )
    p.add_argument("source", nargs="?", help="GitHub 仓库地址（URL 或 owner/repo），或本地目录")
    p.add_argument("--out", help="输出目录，默认在工程同级生成 <名字>-zh")
    p.add_argument("--api-base", default=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
                   help="OpenAI 兼容接口地址，默认取环境变量 OPENAI_BASE_URL")
    p.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY", ""),
                   help="接口密钥，默认取环境变量 OPENAI_API_KEY")
    p.add_argument("--model", default=os.environ.get("CODEZH_MODEL", "gpt-4o-mini"),
                   help="模型名，默认取环境变量 CODEZH_MODEL")
    p.add_argument("--target", default="zh", help="目标语言，默认 zh（简体中文）")
    p.add_argument("--source-lang", default="English", help="原文语言，默认 English")
    p.add_argument("--ref", help="指定分支或标签，默认仓库默认分支")
    p.add_argument("--token", help="GitHub 访问令牌，用于克隆私有仓库")
    p.add_argument("--glossary", help="术语表文件，每行「英文<Tab>中文」")
    p.add_argument("--concurrency", type=int, default=4, help="并发文件数，默认 4")
    p.add_argument("--batch-chars", type=int, default=2400, help="单次请求最大字符数，默认 2400")
    p.add_argument("--max-tokens", type=int, default=4096, help="单次输出上限，默认 4096")
    p.add_argument("--include", action="append", default=[], help="只处理匹配的路径，可重复，支持通配符")
    p.add_argument("--limit", type=int, default=0, help="最多处理几个文档，便于先试跑")
    p.add_argument("--docs-only", action="store_true", help="只翻文档，不生成代码说明")
    p.add_argument("--no-annotate", action="store_true", help="不在代码文件头加说明注释")
    p.add_argument("--no-filemap", action="store_true", help="不生成 FILEMAP.md")
    p.add_argument("--summary", action="store_true", help="在每篇文档末尾追加「AI 总结」")
    p.add_argument("--no-cache", action="store_true", help="不使用缓存")
    p.add_argument("--dry-run", action="store_true", help="只列出处理计划，不动文件、不调模型")
    p.add_argument("--make-glossary", action="store_true", help="只扫描术语候选并写出 glossary.tsv")
    p.add_argument("--mock", action="store_true", help="离线自检：不调用模型，只跑通流程与结构校验")
    p.add_argument("--force", action="store_true", help="输出目录非空时覆盖")
    p.add_argument("--verbose", "-v", action="store_true", help="输出详细日志")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.source:
        build_parser().print_help()
        return 2

    started = time.time()
    stats = Stats()
    args.glossary_map = load_glossary(args.glossary)

    tmpdir: Path | None = None
    is_remote = bool(re.search(r"github\.com|^[\w.-]+/[\w.-]+$", args.source)) and not Path(args.source).exists()
    try:
        if is_remote:
            tmpdir = Path(tempfile.mkdtemp(prefix="codezh-"))
            print("· 拉取仓库 %s" % args.source)
            root = fetch_repo(args.source, tmpdir, args.ref, args.token, args.verbose)
        else:
            root = Path(args.source).expanduser().resolve()
            if not root.is_dir():
                print("× 目录不存在：%s" % root, file=sys.stderr)
                return 1

        docs, codes = scan(root)
        if args.include:
            import fnmatch
            docs = [d for d in docs if any(fnmatch.fnmatch(d, pat) for pat in args.include)]
            codes = [c for c in codes if any(fnmatch.fnmatch(c, pat) for pat in args.include)]
        if args.limit:
            docs = docs[:args.limit]

        if args.make_glossary:
            out = Path(args.out or "glossary.tsv")
            count = build_glossary(root, docs, out)
            print("· 术语候选 %d 条，已写入 %s" % (count, out))
            return 0

        print("· 工程：%s" % root)
        print("· 文档 %d 个，代码文件 %d 个" % (len(docs), len(codes)))

        if args.dry_run:
            print("\n[文档]")
            for rel in docs:
                print("  " + rel)
            print("\n[代码]")
            for rel in codes:
                print("  " + rel)
            return 0

        if not args.mock and not args.api_key and docs:
            print("× 没有 API Key：加 --api-key，或设置环境变量 OPENAI_API_KEY", file=sys.stderr)
            return 1

        out_root = Path(args.out).expanduser().resolve() if args.out \
            else (root.parent / (root.name + "-zh")).resolve()
        if out_root == root:
            print("× 输出目录不能是源目录本身", file=sys.stderr)
            return 1
        if root in out_root.parents:
            print("× 输出目录不能放在源工程内部：%s" % out_root, file=sys.stderr)
            return 1
        if out_root.exists() and any(out_root.iterdir()):
            if not args.force:
                print("× 输出目录已存在且非空：%s\n  换个 --out，或加 --force 覆盖" % out_root,
                      file=sys.stderr)
                return 1
            shutil.rmtree(out_root)

        print("· 复制工程到 %s" % out_root)
        copy_tree(root, out_root)

        cache = None
        if not args.no_cache:
            cache_dir = Path(os.environ.get("CODEZH_CACHE_DIR",
                                            str(Path.home() / ".cache" / "codezh")))
            tag = hashlib.sha1(str(root).encode("utf-8")).hexdigest()[:16]
            cache = Cache(cache_dir / (tag + ".json"))

        llm = LLM(args.api_base, args.api_key, args.model, verbose=args.verbose)
        args.project_hint = ""
        readme = out_root / "README.md"
        if readme.exists():
            try:
                args.project_hint = readme.read_text("utf-8", "replace")[:300].replace("\n", " ")
            except Exception:
                pass

        total_docs = len(docs)
        done = 0
        docs_ok = docs_skip = 0
        doc_lock = threading.Lock()

        def handle_doc(rel: str) -> tuple[str, str, dict]:
            src_path = out_root / rel
            try:
                text = src_path.read_text("utf-8")
            except UnicodeDecodeError:
                return rel, "skip", {"units": 0, "failed": 0, "reason": "不是 UTF-8 编码"}
            if cjk_ratio(text) > 0.2:
                return rel, "skip", {"units": 0, "failed": 0, "reason": "已是中文"}
            if src_path.suffix.lower() == ".ipynb":
                out_text, info = translate_notebook(text, rel, llm, cache, args, stats)
            else:
                out_text, info = translate_doc(text, rel, llm, cache, args, stats)
            src_path.write_text(out_text, "utf-8")
            stats.add(units=info["units"])
            if info["failed"]:
                stats.add(units_failed=info["failed"])
            return rel, "ok", info

        with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
            futures = {pool.submit(handle_doc, rel): rel for rel in docs}
            for fut in as_completed(futures):
                rel = futures[fut]
                done += 1
                try:
                    rel, status, info = fut.result()
                except Exception as exc:
                    print("[%d/%d] × %s：%s" % (done, total_docs, rel, exc))
                    stats.docs.append({"path": rel, "units": 0, "failed": 0})
                    stats.add(files_failed=1)
                    continue
                if status == "skip":
                    docs_skip += 1
                    stats.skips.append({"path": rel, "reason": info.get("reason", "")})
                    print("[%d/%d] 跳过 %s（%s）" % (done, total_docs, rel, info.get("reason", "")))
                    continue
                docs_ok += 1
                stats.docs.append({"path": rel, "units": info["units"], "failed": info["failed"]})
                flag = "" if not info["failed"] else "  ⚠ %d 条保留原文" % info["failed"]
                print("[%d/%d] ✓ %s  %d 条%s" % (done, total_docs, rel, info["units"], flag))
                if cache:
                    cache.save()

        code_ok = code_skip = 0
        if not args.docs_only and codes:
            print("· 生成代码说明（%d 个文件）" % len(codes))
            items: list[tuple[str, str]] = []
            for rel in codes:
                syn = build_synopsis(out_root / rel, rel)
                if syn:
                    items.append((rel, syn))
            summary = summarize_files(items, llm, cache, args, stats)
            code_ok = len(summary)
            code_skip = len(codes) - code_ok

            if not args.no_annotate:
                for rel, desc in summary.items():
                    p = out_root / rel
                    ext = p.suffix.lower()
                    if ext not in COMMENT_STYLE:
                        continue
                    try:
                        text = p.read_text("utf-8")
                    except Exception:
                        continue
                    if len(text) > 400_000:
                        continue
                    p.write_text(annotate_header(text, desc, ext), "utf-8")

            if not args.no_filemap:
                write_filemap(out_root, summary)
            print("· 代码说明完成：%d 个" % code_ok)

        if cache:
            cache.save()
        write_report(out_root, args, stats, started, docs_ok, docs_skip, code_ok, code_skip)

        print("\n完成：%s" % out_root)
        print("  文档 %d 个已翻译，%d 个跳过；代码 %d 个已说明" % (docs_ok, docs_skip, code_ok))
        if stats.units_failed:
            print("  ⚠ %d 条未通过保真校验，已保留原文，明细见 TRANSLATION_REPORT.md"
                  % stats.units_failed)
        print("  报告：%s" % (out_root / "TRANSLATION_REPORT.md"))
        if not args.no_filemap and code_ok:
            print("  文件地图：%s" % (out_root / "FILEMAP.md"))
        return 0
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
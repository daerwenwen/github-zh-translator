#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
codezh 本地控制台：在浏览器里选工程、配模型、看进度。

启动后自动打开 http://127.0.0.1:8760
只监听本机，不对局域网开放；密钥只存在你自己的浏览器里。
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import traceback
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import codezh as core  # noqa: E402

ROOT = Path(__file__).resolve().parent
INDEX = ROOT / "web" / "index.html"
DEFAULT_OUT_BASE = Path.home() / "Documents" / "codezh"

APP_NAME = "github-zh-translator"


class Job:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.q: queue.Queue = queue.Queue()
        self.cancel = threading.Event()
        self.running = False
        self.state = {
            "status": "idle",
            "stage": "",
            "total": 0,
            "done": 0,
            "files": [],
            "debug": [],
            "summary": None,
            "out": "",
        }
        self.root: Path | None = None
        self.tmp: Path | None = None
        self.name = ""


JOB = Job()
SESSION: dict = {"root": None, "tmp": None, "name": "", "source": ""}

DEBUG_MAX = 600


def emit(event: dict) -> None:
    JOB.q.put(event)


def set_state(**kw) -> None:
    with JOB.lock:
        JOB.state.update(kw)


def dbg_line(level: str, msg: str) -> None:
    """引擎内部的调试日志：存一份给页面回放，同时推给 SSE。"""
    line = {"t": time.strftime("%H:%M:%S"), "level": level or "info", "msg": str(msg)[:600]}
    with JOB.lock:
        JOB.state["debug"].append(line)
        if len(JOB.state["debug"]) > DEBUG_MAX:
            del JOB.state["debug"][:-DEBUG_MAX]
    JOB.q.put({"type": "debug", "line": line})


core.DEBUG_HOOK = dbg_line


def emit_file(event: dict) -> None:
    with JOB.lock:
        JOB.state["files"].append(event)
        if len(JOB.state["files"]) > 800:
            del JOB.state["files"][:-800]
    JOB.q.put(event)


# --------------------------------------------------------------------------- #
# 任务执行
# --------------------------------------------------------------------------- #

def run_job(cfg: dict) -> None:
    started = time.time()
    stats = core.Stats()
    try:
        root = Path(SESSION["root"])
        out_root = Path(cfg["out"]).expanduser().resolve()
        if out_root == root or root in out_root.parents:
            raise RuntimeError("输出目录不能是源工程本身，也不能放在源工程里面")
        if out_root.exists():
            shutil.rmtree(out_root)
        out_root.parent.mkdir(parents=True, exist_ok=True)

        set_state(status="running", out=str(out_root))
        emit({"type": "stage", "stage": "copy", "text": "复制工程到输出目录"})
        docs, codes = core.scan(root)
        limit = int(cfg.get("limit") or 0)

        # 用户在文件树里勾选的集合；没传就是全选
        include = cfg.get("include")
        if isinstance(include, list):
            picked = set(str(x) for x in include)
            docs = [d for d in docs if d in picked]
            codes = [c for c in codes if c in picked]
            if not docs and not codes:
                raise RuntimeError("文件树里没有勾选任何文件")
        if limit:
            docs = docs[:limit]
        if cfg.get("docsOnly"):
            codes = []
        dbg_line("info", "开始处理：文档 %d 个、代码 %d 个（limit=%s, docsOnly=%s）"
                 % (len(docs), len(codes), limit or "无", bool(cfg.get("docsOnly"))))
        emit({"type": "total", "docs": len(docs), "codes": len(codes)})
        set_state(total=len(docs) + (1 if codes else 0))
        if not docs and not codes:
            raise RuntimeError("工程里没有找到可处理的文档或代码文件")

        core.copy_tree(root, out_root)

        cache = None
        if not cfg.get("noCache"):
            cache_dir = Path(os.environ.get("CODEZH_CACHE_DIR",
                                            str(Path.home() / ".cache" / "codezh")))
            tag = core.Cache.key(str(root))[:16]
            cache = core.Cache(cache_dir / (tag + ".json"))

        llm = core.LLM(cfg["apiBase"], cfg["apiKey"], cfg["model"])
        hint = ""
        readme = out_root / "README.md"
        if readme.exists():
            try:
                hint = readme.read_text("utf-8", "replace")[:300].replace("\n", " ")
            except Exception:
                hint = ""

        args = types.SimpleNamespace(
            model=cfg["model"], target=cfg.get("target") or "zh", mock=False,
            batch_chars=int(cfg.get("batchChars") or 2400), max_tokens=4096,
            verbose=False, glossary_map=core.load_glossary(cfg.get("glossary")),
            project_hint=hint, source_lang="English",
            summary=bool(cfg.get("summary", True)),
        )

        # ---- 文档 ----
        emit({"type": "stage", "stage": "docs", "text": "翻译文档"})
        docs_ok = docs_skip = 0
        done = 0

        def work(rel: str):
            if JOB.cancel.is_set():
                return rel, "skip", {"units": 0, "failed": 0, "reason": "已取消"}
            path = out_root / rel
            try:
                text = path.read_text("utf-8")
            except UnicodeDecodeError:
                return rel, "skip", {"units": 0, "failed": 0, "reason": "不是 UTF-8 编码"}
            if core.cjk_ratio(text) > 0.2:
                return rel, "skip", {"units": 0, "failed": 0, "reason": "已是中文"}
            if path.suffix.lower() == ".ipynb":
                out_text, info = core.translate_notebook(text, rel, llm, cache, args, stats)
            else:
                out_text, info = core.translate_doc(text, rel, llm, cache, args, stats)
            path.write_text(out_text, "utf-8")
            return rel, "ok", info

        with ThreadPoolExecutor(max_workers=max(1, int(cfg.get("concurrency") or 4))) as pool:
            futures = {pool.submit(work, rel): rel for rel in docs}
            for fut in as_completed(futures):
                rel = futures[fut]
                done += 1
                try:
                    rel, status, info = fut.result()
                except Exception as exc:
                    emit_file({"type": "file", "path": rel, "status": "fail",
                          "reason": str(exc)[:200]})
                    done_evt = {"type": "progress", "done": done, "total": len(docs)}
                    emit(done_evt)
                    set_state(done=done)
                    continue
                if status == "ok":
                    docs_ok += 1
                    stats.docs.append({"path": rel, "units": info["units"],
                                       "failed": info["failed"]})
                    stats.add(units=info["units"])
                    if info["failed"]:
                        stats.add(units_failed=info["failed"])
                    emit_file({"type": "file", "path": rel, "status": "ok",
                          "units": info["units"], "failed": info["failed"],
                          "summary": bool(info.get("summary"))})
                else:
                    docs_skip += 1
                    stats.skips.append({"path": rel, "reason": info.get("reason", "")})
                    emit_file({"type": "file", "path": rel, "status": "skip",
                          "reason": info.get("reason", "")})
                emit({"type": "progress", "done": done, "total": len(docs)})
                set_state(done=done)
                if cache:
                    cache.save()

        # ---- 代码说明 ----
        code_ok = 0
        if codes and not JOB.cancel.is_set():
            emit({"type": "stage", "stage": "code",
                  "text": "给 %d 个代码文件写说明" % len(codes)})
            items = []
            for rel in codes:
                if JOB.cancel.is_set():
                    break
                syn = core.build_synopsis(out_root / rel, rel)
                if syn:
                    items.append((rel, syn))
            summary = core.summarize_files(items, llm, cache, args, stats)
            code_ok = len(summary)

            if cfg.get("annotate", True):
                for rel, desc in summary.items():
                    p = out_root / rel
                    ext = p.suffix.lower()
                    if ext not in core.COMMENT_STYLE:
                        continue
                    try:
                        text = p.read_text("utf-8")
                    except Exception:
                        continue
                    if len(text) > 400_000:
                        continue
                    p.write_text(core.annotate_header(text, desc, ext), "utf-8")

            if cfg.get("filemap", True):
                core.write_filemap(out_root, summary)
            emit({"type": "log",
                  "text": "FILEMAP.md 已生成，共 %d 个代码文件" % code_ok})
            set_state(done=len(docs) + 1)

        if cache:
            cache.save()

        core.write_report(out_root, types.SimpleNamespace(
            source=SESSION.get("source", ""), target=args.target,
            model=cfg["model"], mock=False), stats, started,
            docs_ok, docs_skip, code_ok, len(codes) - code_ok)

        summary = {
            "docs": docs_ok, "skipped": docs_skip, "codes": code_ok,
            "units": stats.units, "failedUnits": stats.units_failed,
            "calls": stats.calls, "seconds": round(time.time() - started, 1),
            "out": str(out_root), "cancelled": JOB.cancel.is_set(),
            "artifacts": {
                "filemap": (out_root / "FILEMAP.md").exists(),
                "report": (out_root / "TRANSLATION_REPORT.md").exists(),
            },
        }
        dbg_line("info", "任务结束：%s" % json.dumps(summary, ensure_ascii=False))
        set_state(status="done", summary=summary, done=JOB.state["total"])
        emit({"type": "done", "summary": summary})
    except Exception as exc:
        traceback.print_exc()
        dbg_line("err", "任务异常：%s" % str(exc)[:300])
        set_state(status="error")
        emit({"type": "error", "message": str(exc)[:400]})
    finally:
        JOB.running = False
        if JOB.tmp:
            shutil.rmtree(JOB.tmp, ignore_errors=True)
            JOB.tmp = None


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

def looks_remote(text: str) -> bool:
    t = text.strip()
    return bool(t.startswith("http")) or bool(
        len(t.split("/")) == 2 and not Path(t).expanduser().exists())


TREE_LIMIT = 6000


def build_tree(root: Path, docs: list[str], codes: list[str], title: str = "") -> dict:
    """把文档和代码的相对路径拼成一棵树，目录/文件都带类型，供页面渲染勾选。"""
    kind = {}
    for p in docs:
        kind[p] = "doc"
    for p in codes:
        kind.setdefault(p, "code")

    tree = {"type": "d", "name": title or root.name, "path": "", "children": []}
    index: dict[str, dict] = {"": tree}
    for rel in sorted(kind):
        parts = rel.split("/")
        cur = tree
        acc: list[str] = []
        for part in parts[:-1]:
            acc.append(part)
            p = "/".join(acc)
            node = index.get(p)
            if node is None:
                node = {"type": "d", "name": part, "path": p, "children": []}
                index[p] = node
                cur["children"].append(node)
            cur = node
        size = 0
        try:
            size = (root / rel).stat().st_size
        except OSError:
            pass
        cur["children"].append({"type": "f", "name": parts[-1], "path": rel,
                                "kind": kind[rel], "size": size})

    def sort_node(n: dict) -> None:
        n["children"].sort(key=lambda c: (0 if c["type"] == "d" else 1, c["name"].lower()))
        for c in n["children"]:
            if c["type"] == "d":
                sort_node(c)

    sort_node(tree)
    return tree


class Handler(BaseHTTPRequestHandler):
    server_version = "codezh"

    def log_message(self, fmt, *args):
        pass

    # ---- 工具 ----
    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _file(self, path: Path, ctype="text/html; charset=utf-8"):
        if not path.exists():
            self._json({"ok": False, "error": "页面文件缺失：%s" % path}, 500)
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def _safe_out(self) -> Path | None:
        out = JOB.state.get("out")
        return Path(out) if out else None

    # ---- GET ----
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._file(INDEX)
            return
        if path == "/api/state":
            self._json({"ok": True, "state": JOB.state,
                        "source": SESSION.get("source", ""),
                        "name": SESSION.get("name", "")})
            return
        if path == "/api/tree":
            payload = SESSION.get("payload")
            if not payload:
                self._json({"ok": False, "error": "还没有读取工程"}, 400)
                return
            self._json(payload)
            return
        if path == "/api/progress":
            self._sse()
            return
        if path == "/api/preview":
            self._preview(query.get("path", [""])[0])
            return
        if path == "/api/text":
            self._text_file(query.get("kind", ["report"])[0])
            return
        if path == "/api/zip":
            self._zip()
            return
        self._json({"ok": False, "error": "not found"}, 404)

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            while True:
                try:
                    event = JOB.q.get(timeout=12)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                payload = json.dumps(event, ensure_ascii=False)
                self.wfile.write(("data: %s\n\n" % payload).encode("utf-8"))
                self.wfile.flush()
                if event.get("type") in ("done", "error"):
                    break
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _preview(self, rel: str):
        out = self._safe_out()
        if not out or not rel:
            self._json({"ok": False, "error": "还没有输出结果"}, 400)
            return
        target = (out / unquote(rel)).resolve()
        try:
            target.relative_to(out)
        except ValueError:
            self._json({"ok": False, "error": "路径非法"}, 400)
            return
        src = None
        if SESSION.get("root"):
            candidate = Path(SESSION["root"]) / unquote(rel)
            if candidate.exists():
                try:
                    src = candidate.read_text("utf-8")
                except Exception:
                    src = None
        try:
            dst = target.read_text("utf-8")
        except Exception as exc:
            self._json({"ok": False, "error": str(exc)}, 400)
            return
        self._json({"ok": True, "source": src, "translated": dst, "path": rel})

    def _text_file(self, kind: str):
        out = self._safe_out()
        if not out:
            self._json({"ok": False, "error": "还没有输出结果"}, 400)
            return
        name = "TRANSLATION_REPORT.md" if kind == "report" else "FILEMAP.md"
        target = out / name
        if not target.exists():
            if kind == "filemap":
                msg = ("这次没有生成 FILEMAP.md：可能是没勾选「生成 FILEMAP.md」，"
                       "或者工程里没有代码文件，或者勾选的文件里没有代码。")
            else:
                msg = "这次没有生成 TRANSLATION_REPORT.md。"
            self._json({"ok": False, "error": msg}, 404)
            return
        self._json({"ok": True, "text": target.read_text("utf-8"), "name": name})

    def _zip(self):
        out = self._safe_out()
        if not out or not out.exists():
            self._json({"ok": False, "error": "还没有输出结果"}, 400)
            return
        buf = BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for file in out.rglob("*"):
                if file.is_file():
                    zf.write(file, file.relative_to(out).as_posix())
        data = buf.getvalue()
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition",
                         'attachment; filename="%s.zip"' % out.name)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # ---- POST ----
    def do_POST(self):
        path = urlparse(self.path).path
        body = self._body()
        try:
            if path == "/api/inspect":
                self._inspect(body)
            elif path == "/api/start":
                self._start(body)
            elif path == "/api/cancel":
                JOB.cancel.set()
                emit({"type": "log", "text": "正在停止，已发出的请求会自然返回"})
                self._json({"ok": True})
            elif path == "/api/reveal":
                self._reveal(body)
            else:
                self._json({"ok": False, "error": "not found"}, 404)
        except Exception as exc:
            traceback.print_exc()
            self._json({"ok": False, "error": str(exc)[:300]}, 500)

    def _inspect(self, body):
        source = (body.get("source") or "").strip()
        if not source:
            self._json({"ok": False, "error": "请填写仓库地址或本地目录"}, 400)
            return
        if JOB.running:
            self._json({"ok": False, "error": "正在处理中，先等这次跑完"}, 409)
            return

        if SESSION.get("tmp"):
            shutil.rmtree(SESSION["tmp"], ignore_errors=True)

        tmp = None
        try:
            if looks_remote(source):
                tmp = Path(tempfile.mkdtemp(prefix="codezh-web-"))
                emit({"type": "log", "text": "正在拉取 %s" % source})
                root = core.fetch_repo(source, tmp, body.get("ref") or None,
                                       body.get("token") or None)
                try:
                    display_name = core.parse_repo(source)[1] or root.name
                except Exception:
                    display_name = root.name
                default_out = DEFAULT_OUT_BASE / (display_name + "-zh")
            else:
                root = Path(source).expanduser().resolve()
                if not root.is_dir():
                    self._json({"ok": False, "error": "目录不存在：%s" % root}, 400)
                    return
                display_name = root.name
                default_out = root.parent / (display_name + "-zh")
        except Exception as exc:
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)
            self._json({"ok": False, "error": "拉取失败：%s" % str(exc)[:200]}, 400)
            return

        docs, codes = core.scan(root)
        SESSION.update({"root": str(root), "tmp": str(tmp) if tmp else None,
                        "name": display_name, "source": source})
        shown_docs, shown_codes = docs[:TREE_LIMIT], codes[:TREE_LIMIT]
        truncated = len(docs) > TREE_LIMIT or len(codes) > TREE_LIMIT
        dbg_line("info", "读取工程 %s：文档 %d、代码 %d，输出默认 %s"
                 % (root, len(docs), len(codes), default_out))
        payload = {
            "ok": True, "name": display_name, "root": str(root),
            "docs": shown_docs, "codes": shown_codes,
            "docCount": len(docs), "codeCount": len(codes),
            "truncated": truncated, "treeLimit": TREE_LIMIT,
            "shownCount": len(shown_docs) + len(shown_codes),
            "totalCount": len(docs) + len(codes),
            "tree": build_tree(root, shown_docs, shown_codes, display_name),
            "defaultOut": str(default_out),
        }
        SESSION["payload"] = payload
        self._json(payload)

    def _start(self, body):
        if JOB.running:
            self._json({"ok": False, "error": "已经有一个任务在跑"}, 409)
            return
        if not SESSION.get("root"):
            self._json({"ok": False, "error": "先读取一个工程"}, 400)
            return
        if not (body.get("apiKey") or "").strip():
            self._json({"ok": False, "error": "请填写接口密钥"}, 400)
            return

        while not JOB.q.empty():
            try:
                JOB.q.get_nowait()
            except queue.Empty:
                break
        JOB.cancel.clear()
        JOB.running = True
        JOB.tmp = Path(SESSION["tmp"]) if SESSION.get("tmp") else None
        JOB.name = SESSION.get("name", "")
        set_state(status="running", stage="start", total=0, done=0,
                  files=[], debug=[], summary=None, out=body.get("out", ""))
        dbg_line("info", "启动任务：源 %s → 输出 %s" % (SESSION.get("root"), body.get("out", "")))

        threading.Thread(target=run_job, args=(body,), daemon=True).start()
        self._json({"ok": True})

    def _reveal(self, body):
        out = self._safe_out()
        if not out or not out.exists():
            self._json({"ok": False, "error": "输出目录还不存在"}, 400)
            return
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(out)])
        elif os.name == "nt":
            subprocess.Popen(["explorer", str(out)])
        else:
            subprocess.Popen(["xdg-open", str(out)])
        self._json({"ok": True})


def pick_port(start: int = 8760) -> int:
    for port in range(start, start + 40):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return 0


def main() -> int:
    port = pick_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    url = "http://127.0.0.1:%d" % port
    print("· %s 已启动：%s" % (APP_NAME, url))
    print("· 关闭这个窗口即停止服务")
    if "--no-open" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n· 已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
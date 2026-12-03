"""Standalone loopback GUI for in-place MCAP operator annotations."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import hashlib
import os
from pathlib import Path
import re
import secrets
import threading
from urllib.parse import parse_qs, unquote, urlsplit
import uuid
import webbrowser

from . import media
from .model import atomic_write, document, encoded, read_json, save

STATIC = Path(__file__).parent / "static"


def local_path(value):
    """Accept a local path or an already-mounted GNOME SFTP location."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("请输入文件夹路径")
    if value.startswith("sftp://"):
        url = urlsplit(value)
        if not url.hostname or url.password or url.query or url.fragment:
            raise ValueError("SFTP 地址格式无效；请先在文件管理器中连接服务器")
        suffix = ",user=" + unquote(url.username) if url.username else ""
        port = ",port=" + str(url.port) if url.port else ""
        mount = Path(f"/run/user/{os.getuid()}/gvfs/sftp:host={url.hostname}{port}{suffix}")
        if not mount.is_dir():
            raise ValueError("尚未挂载该 SFTP 位置，请先用文件管理器连接，或填写已有挂载路径")
        return (mount / unquote(url.path).lstrip("/")).resolve()
    return Path(value).expanduser().resolve()


class Library:
    def __init__(self, roots, cache):
        self.cache = Path(cache).expanduser().resolve()
        self.cache.mkdir(parents=True, exist_ok=True)
        self.roots, self.entries, self.media = [], {}, {}
        self.lock = threading.RLock()
        config = self.cache / "folders.json"
        saved = read_json(config) if config.exists() else []
        for value in list(dict.fromkeys([*saved, *map(str, roots)])):
            path = local_path(value)
            if path.is_dir():
                self.add_root(path, persist=False)

    def add_root(self, root, *, persist=True):
        root = local_path(str(root))
        if not root.is_dir():
            raise ValueError("文件夹不存在或当前无法访问")
        found = {}
        for directory, dirs, files in os.walk(root, followlinks=False):
            path = Path(directory)
            dirs[:] = sorted(d for d in dirs if not d.startswith((".", "_")) and d != "assets"
                             and not (path / d).is_symlink() and (path / d).resolve() != self.cache)
            if len(path.relative_to(root).parts) >= 8:
                dirs[:] = []
            if "episode.json" not in files or not any(f.endswith(".mcap") for f in files):
                continue
            dirs[:] = []
            id_ = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:24]
            try:
                info = read_json(path / "episode.json")
                q = info.get("quality") or {}
                found[id_] = dict(id=id_, path=str(path.resolve()), name=path.name, root=str(root),
                                  relative=str(path.relative_to(root)), grade=q.get("grade"),
                                  annotated=bool(q.get("annotation")), error=None)
            except (OSError, ValueError) as exc:
                found[id_] = dict(id=id_, path=str(path.resolve()), name=path.name, root=str(root),
                                  relative=str(path.relative_to(root)), grade=None, annotated=False, error=str(exc))
        if not found:
            raise ValueError("该文件夹下未找到包含 episode.json 和 MCAP 的样本")
        with self.lock:
            if str(root) not in self.roots:
                self.roots.append(str(root))
            # Refresh vanished entries without invalidating overlapping roots.
            self.entries = {k: v for k, v in self.entries.items() if v["root"] != str(root)} | found
            if persist:
                atomic_write(self.cache / "folders.json", encoded(self.roots))
        return self.catalog()

    def catalog(self):
        with self.lock:
            entries = sorted(self.entries.values(), key=lambda e: (
                e["root"], e["relative"].rsplit("/", 1)[0],
                int(re.search(r"(\d+)$", e["name"]).group(1)) if re.search(r"(\d+)$", e["name"]) else -1,
                e["name"],
            ))
            return dict(roots=self.roots[:], episodes=entries)

    def path(self, id_):
        with self.lock:
            if id_ not in self.entries:
                raise ValueError("样本不在当前目录列表中")
            return Path(self.entries[id_]["path"])


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, roots, cache):
        self.library = Library(roots, cache)
        self.token = secrets.token_urlsafe(32)
        self.jobs, self.jobs_lock = {}, threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="legacy-preview")
        super().__init__(address, Handler)

    def load(self, id_):
        path = self.library.path(id_)
        with self.jobs_lock:
            for job_id, job in self.jobs.items():
                if job["id"] == id_ and job["state"] in ("queued", "running"):
                    return dict(job=job_id)
            if sum(j["state"] in ("queued", "running") for j in self.jobs.values()) >= 2:
                raise ValueError("已有样本正在准备，请等待当前预览完成")
            job_id = uuid.uuid4().hex
            self.jobs[job_id] = dict(id=id_, state="queued")

        def progress(value):
            with self.jobs_lock:
                self.jobs[job_id]["progress"] = value

        def run():
            with self.jobs_lock:
                self.jobs[job_id]["state"] = "running"
            try:
                data = media.build(path, self.library.cache, progress)
                result = document(path, data)
                with self.library.lock:
                    self.library.media[id_] = data
                with self.jobs_lock:
                    self.jobs[job_id].update(state="completed", result=result)
            except Exception as exc:
                with self.jobs_lock:
                    self.jobs[job_id].update(state="failed", error=str(exc))
        self.pool.submit(run)
        return dict(job=job_id)

    def server_close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)
        super().server_close()



class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def host_ok(self):
        return self.headers.get("Host") in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}")

    def send(self, value, status=200, mime="application/json; charset=utf-8"):
        data = value if isinstance(value, bytes) else encoded(value)
        self.send_response(status)
        for key, val in {
            "Content-Type": mime, "Content-Length": str(len(data)), "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'self'; style-src 'self'; media-src 'self'; img-src 'self' data:; frame-ancestors 'none'",
        }.items():
            self.send_header(key, val)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.host_ok():
            return self.send({"error": "Invalid host"}, 403)
        route = urlsplit(self.path)
        q = parse_qs(route.query)
        library = self.server.library
        try:
            if route.path == "/api/bootstrap":
                return self.send(dict(token=self.server.token, home=str(Path.home()), **library.catalog()))
            if route.path == "/api/browse":
                path = local_path(q.get("path", [str(Path.home())])[0])
                folders = []
                for child in sorted(path.iterdir(), key=lambda p: p.name.lower()):
                    if not child.name.startswith(".") and child.is_dir():
                        folders.append(dict(name=child.name, path=str(child)))
                return self.send(dict(path=str(path), parent=str(path.parent), folders=folders))
            if route.path == "/api/job":
                with self.server.jobs_lock:
                    return self.send(dict(self.server.jobs[q["job"][0]]))
            if route.path in ("/api/video", "/api/times"):
                id_, role = q["id"][0], q["camera"][0]
                library.path(id_)
                data = library.media[id_]
                if q.get("v", [data["cache_key"]])[0] != data["cache_key"]:
                    raise ValueError("原包已经改变，请重新加载样本")
                if role not in data["videos"]:
                    raise ValueError("未知相机")
                base = library.cache / "previews" / data["cache_key"]
                if route.path == "/api/times":
                    return self.send(read_json(base / (role + "-times.json")))
                return self.video(base / data["videos"][role]["file"])
            files = {"/": ("index.html", "text/html; charset=utf-8"),
                     "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                     "/style.css": ("style.css", "text/css; charset=utf-8")}
            if route.path in files:
                name, mime = files[route.path]
                return self.send((STATIC / name).read_bytes(), mime=mime)
            return self.send({"error": "Not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            self.send({"error": str(exc)}, 400)

    def video(self, path):
        # Same range-serving behavior as the existing subtask review player.
        with path.open("rb") as stream:
            size = path.stat().st_size
            start, end, status = 0, size - 1, 200
            header = self.headers.get("Range")
            if header:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", header)
                if not match or not any(match.groups()):
                    return self.send({"error": "Invalid range"}, 416)
                a, b = match.groups()
                if a:
                    start, end = int(a), min(int(b), size - 1) if b else size - 1
                else:
                    start = max(0, size - int(b))
                if not 0 <= start <= end < size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = 206
            self.send_response(status)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            stream.seek(start)
            remaining = end - start + 1
            while remaining:
                block = stream.read(min(256 * 1024, remaining))
                if not block:
                    break
                self.wfile.write(block)
                remaining -= len(block)

    def do_POST(self):
        if not self.host_ok() or self.headers.get("X-Review-Token") != self.server.token:
            return self.send({"error": "请求校验失败，请刷新页面"}, 403)
        origin = self.headers.get("Origin")
        if origin and origin not in (f"http://127.0.0.1:{self.server.server_port}", f"http://localhost:{self.server.server_port}"):
            return self.send({"error": "Cross-origin request refused"}, 403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 1_000_000:
                raise ValueError("请求大小无效")
            body = json.loads(self.rfile.read(length))
            route, library = urlsplit(self.path).path, self.server.library
            if route == "/api/folder":
                return self.send(library.add_root(body["path"]))
            if route == "/api/load":
                return self.send(self.server.load(body["id"]))
            if route == "/api/save":
                path = library.path(body["id"])
                with library.lock:
                    data = library.media.get(body["id"])
                    if data is None:
                        raise ValueError("请先完成样本加载")
                    result = save(path, data, body, library.cache)
                    library.entries[body["id"]]["annotated"] = True
                return self.send(result)
            return self.send({"error": "Not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            self.send({"error": str(exc)}, 400)


def main(argv=None):
    parser = argparse.ArgumentParser(description="旧样本字段补全：三路 MCAP 回看与原位标注保存")
    parser.add_argument("--root", action="append", default=[], help="原始 MCAP 父目录或单个样本目录，可重复")
    parser.add_argument("--cache", type=Path, default=Path.home() / ".cache/convest/legacy-review")
    parser.add_argument("--port", type=int, default=8772)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)
    server = Server(("127.0.0.1", args.port), args.root, args.cache)
    url = f"http://127.0.0.1:{server.server_port}"
    print(f"旧样本字段补全 GUI：{url}", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

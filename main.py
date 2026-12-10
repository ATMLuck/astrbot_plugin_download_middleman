import asyncio
import base64
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
import zipfile
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from threading import Lock
from uuid import uuid4
from weakref import WeakValueDictionary

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, register
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

PLUGIN_NAME = "astrbot_plugin_download_middleman"

EXPIRE_DAYS = 3  # 下载目录中文件的保留天数
CACHE_DB_NAME = "DownloadCache.sqlite3"

# GitHub 仓库 URL
GITHUB_REPO_RE = re.compile(
    r"^https?://github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$", re.IGNORECASE
)

# 净化文件名，防止路径穿越
_FILENAME_BAD = re.compile(r"[^\w.\-]")


@register(PLUGIN_NAME, "ATMLuck", "下载中间商：下载文件或克隆 GitHub 仓库并压缩发送", "1.1.2")
class DownloadMiddleman(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self._request_locks = WeakValueDictionary()
        self._cache_lock = Lock()

    # ---------- 路径 ----------

    @property
    def plugin_data_dir(self) -> Path:
        """插件数据目录 data/plugin_data/{plugin_name}/"""
        return Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME

    def _get_download_dir(self) -> Path:
        """解析可配置下载目录，为空时回退到默认目录。"""
        cfg = (self.config.get("download_dir") or "").strip()
        d = Path(cfg) if cfg else self.plugin_data_dir / "DownloadFiles"
        if cfg and not d.is_absolute():
            d = self.plugin_data_dir / d
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _max_send_size(self) -> int:
        """直接发送文件的大小上限（字节），取配置 max_send_size_mb，非法时回退 50MB。"""
        try:
            mb = int(self.config.get("max_send_size_mb") or 0)
        except (TypeError, ValueError):
            mb = 0
        return mb * 1024 * 1024 if mb > 0 else 50 * 1024 * 1024

    # ---------- 指令 ----------

    @filter.command("DW")
    async def dw(self, event: AstrMessageEvent, url: str = ""):
        '''下载文件或克隆 GitHub 仓库。'''
        url = (url or "").strip()
        if not url or not re.match(r"^https?://", url):
            logger.warning(f"网址无效: {url!r}")
            yield event.plain_result("网址无效")
            return

        logger.info(f"收到下载请求: {url}")

        await event.send(event.plain_result("开始处理，请稍候..."))

        try:
            download_dir = self._get_download_dir().resolve()
            request_lock = self._request_locks.setdefault((download_dir, url), asyncio.Lock())
            async with request_lock:
                file_path = await asyncio.to_thread(self._find_cached_file, download_dir, url)
                cached = file_path is not None
                if cached:
                    logger.info(f"命中下载缓存并续期: {file_path.name}")
                elif GITHUB_REPO_RE.match(url):
                    logger.info(f"识别为 GitHub 仓库，开始克隆: {url}")
                    await event.send(event.plain_result("识别为 GitHub 仓库，开始克隆并压缩为 zip..."))
                    file_path = await self._clone_and_zip(url, download_dir)
                elif await self._is_downloadable(url):
                    logger.info(f"开始下载文件: {url}")
                    await event.send(event.plain_result("开始下载文件，请稍候..."))
                    file_path = await self._download_file(url, download_dir)
                else:
                    logger.warning(f"网址不可下载: {url}")
                    yield event.plain_result("网址无效")
                    return

                if file_path is not None and not cached:
                    await asyncio.to_thread(self._remember_download, file_path, url)

            if not file_path or not file_path.exists():
                logger.warning(f"下载失败: {url}")
                self._log(url, "", 0, False, "下载失败")
                yield event.plain_result("下载失败")
                return

            size = file_path.stat().st_size
            filename = file_path.name
            status = "命中缓存" if cached else "下载完成"
            note = "缓存命中，" if cached else ""

            prefix = (self.config.get("download_url_prefix") or "").strip()
            below_threshold = size < self._max_send_size()
            if prefix:
                logger.info(f"{status} {filename} ({size} B)，发送国内下载地址")
                # 先单独回复链接，避免附件发送失败影响下载入口。
                yield event.plain_result(f"国内下载地址：{prefix.rstrip('/')}/{filename}")
                if not below_threshold:
                    self._log(url, filename, size, True, f"{note}大文件，发送下载链接")
                    return
                note += "发送下载链接，"

            if below_threshold:
                logger.info(f"{status} {filename} ({size} B)，通过 Onebot 发送")
                await event.send(event.plain_result(f"{status}，正在发送文件..."))
                yield await self._file_result(event, file_path)
                self._log(url, filename, size, True, f"{note}通过 Onebot 发送")
            else:
                logger.info(f"{status} {filename} ({size} B)，未配置下载前缀，回退 Onebot 发送")
                yield event.plain_result("无下载地址，请联系管理员配置！文件将通过Onebot发送！")
                yield await self._file_result(event, file_path)
                self._log(url, filename, size, True, f"{note}大文件，回退 Onebot 发送")
        except Exception as e:
            logger.error(f"下载异常: {url} - {e}")
            self._log(url, "", 0, False, str(e))
            yield event.plain_result(f"下载失败：{e}")

    # ---------- 下载 ----------

    async def _is_downloadable(self, url: str) -> bool:
        """探测 URL 是否可访问（2xx），优先 HEAD，失败回退 Range GET。"""
        if await self._run_curl_status(url):
            return True
        # HEAD 失败时回退 Range GET 探测
        proc = await asyncio.create_subprocess_exec(
            "curl", "-sL", "-r", "0-0", "-o", "/dev/null", "-w", "%{http_code}",
            "--connect-timeout", "10", "--max-time", "30", url,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        code = out.decode(errors="replace").strip() if proc.returncode == 0 else None
        return bool(code and code.startswith("2"))

    async def _run_curl_status(self, url: str) -> str | None:
        """返回 HTTP 状态码；网络错误等返回 None。"""
        proc = await asyncio.create_subprocess_exec(
            "curl", "-sIL", "-o", "/dev/null", "-w", "%{http_code}",
            "--connect-timeout", "10", "--max-time", "30", url,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        return out.decode(errors="replace").strip() if proc.returncode == 0 else None

    async def _download_file(self, url: str, download_dir: Path) -> Path | None:
        """用 curl 将文件下载到下载目录，成功返回文件路径。"""
        filename = self._safe_name(self._filename_from_url(url))
        with tempfile.TemporaryDirectory(prefix=".tmp_download_", dir=download_dir) as tmp_dir:
            staged_file = Path(tmp_dir) / "file"
            proc = await asyncio.create_subprocess_exec(
                "curl", "-L", "-f", "--connect-timeout", "15", "--max-time", "600",
                "-o", str(staged_file), url,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0:
                logger.error(f"curl 下载失败: {stderr.decode(errors='replace')}")
                return None
            if not staged_file.exists() or staged_file.stat().st_size == 0:
                return None
            return self._publish_download(staged_file, download_dir / filename)

    async def _clone_and_zip(self, url: str, download_dir: Path) -> Path | None:
        """克隆 GitHub 仓库，压缩为 .zip，随后删除原文件夹。"""
        m = GITHUB_REPO_RE.match(url)
        repo_name = self._safe_name(m.group(2))
        with tempfile.TemporaryDirectory(prefix=".tmp_clone_", dir=download_dir) as tmp_dir:
            repo_dir = Path(tmp_dir) / "repo"
            proc = await asyncio.create_subprocess_exec(
                "git", "clone", "--depth", "1", url, str(repo_dir),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0 or not repo_dir.is_dir():
                logger.error(f"git clone 失败: {stderr.decode(errors='replace')}")
                return None

            staged_zip = Path(tmp_dir) / "archive.zip"
            await asyncio.to_thread(self._zip_dir, repo_dir, staged_zip, repo_name)
            return self._publish_download(staged_zip, download_dir / f"{repo_name}.zip")

    @staticmethod
    def _publish_download(staged_file: Path, destination: Path) -> Path:
        """完整产物才进入下载目录。同名文件使用独立路径，避免覆盖缓存。"""
        if destination.exists():
            destination = destination.with_name(
                f"{destination.stem}_{uuid4().hex}{destination.suffix}"
            )
        return staged_file.replace(destination)

    def _zip_dir(self, src_dir: Path, zip_path: Path, top_folder: str):
        """压缩目录（排除 .git），zip 内以 top_folder/ 为根目录。"""
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, dirs, files in os.walk(src_dir):
                dirs[:] = [d for d in dirs if d != ".git"]
                for name in files:
                    full = os.path.join(root, name)
                    arc = os.path.join(top_folder, os.path.relpath(full, src_dir))
                    zf.write(full, arc)

    # ---------- 缓存、清理与日志 ----------

    @contextmanager
    def _open_download_cache(self):
        cache_path = self.plugin_data_dir / CACHE_DB_NAME
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(cache_path)) as cache, cache:
            cache.execute("""
                CREATE TABLE IF NOT EXISTS downloads (
                    directory TEXT NOT NULL,
                    url TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    PRIMARY KEY (directory, url),
                    UNIQUE (directory, filename)
                )
            """)
            yield cache

    def _find_cached_file(self, download_dir: Path, url: str) -> Path | None:
        """清理过期文件和失效记录，命中时刷新文件修改时间。"""
        with self._cache_lock:
            retained = self._cleanup_old_files(download_dir)
            directory = str(download_dir)
            try:
                with self._open_download_cache() as cache:
                    records = dict(cache.execute(
                        "SELECT url, filename FROM downloads WHERE directory = ?", (directory,)
                    ))
                    cache.executemany(
                        "DELETE FROM downloads WHERE directory = ? AND url = ?",
                        ((directory, key) for key, name in records.items() if name not in retained),
                    )
                    filename = records.get(url)
                    if filename is None or filename not in retained:
                        return None
                    path = download_dir / filename
                    os.utime(path, None)
                    return path
            except (OSError, sqlite3.Error) as e:
                logger.warning(f"读取或续期下载缓存失败: {e}")
                return None

    def _remember_download(self, path: Path, url: str):
        """记录成功落盘的产物，供后续请求和插件重载使用。"""
        with self._cache_lock:
            try:
                with self._open_download_cache() as cache:
                    cache.execute(
                        "INSERT OR REPLACE INTO downloads (directory, url, filename) VALUES (?, ?, ?)",
                        (str(path.parent), url, path.name),
                    )
            except (OSError, sqlite3.Error) as e:
                logger.warning(f"写入下载缓存失败: {e}")

    def _cleanup_old_files(self, download_dir: Path) -> set[str]:
        """删除过期项，返回可以继续使用的文件名。"""
        retained = set()
        cutoff = time.time() - EXPIRE_DAYS * 24 * 3600
        cache_path = self.plugin_data_dir.resolve() / CACHE_DB_NAME
        for entry in download_dir.iterdir():
            if entry == cache_path:
                continue
            try:
                info = entry.stat()
                if info.st_mtime < cutoff:
                    if entry.is_dir():
                        shutil.rmtree(entry, ignore_errors=True)
                    else:
                        entry.unlink(missing_ok=True)
                elif stat.S_ISREG(info.st_mode) and info.st_size > 0 and not entry.is_symlink():
                    retained.add(entry.name)
            except OSError:
                continue
        return retained

    def _log(self, url: str, filename: str, size: int, success: bool, note: str = ""):
        """记录下载日志到 data/plugin_data/{plugin_name}/Downloads.log。"""
        try:
            log_path = self.plugin_data_dir / "Downloads.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            status = "成功" if success else "失败"
            line = f"{now} | {url} | {filename} | {size} | {status}"
            if note:
                line += f" | {note}"
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception as e:
            logger.error(f"写入日志失败: {e}")

    # ---------- 工具 ----------

    @staticmethod
    def _safe_name(name: str) -> str:
        """净化文件/目录名，防止路径穿越。"""
        name = _FILENAME_BAD.sub("_", name).strip("._")
        return name or "download"

    @staticmethod
    def _filename_from_url(url: str) -> str:
        """从 URL 中提取文件名。"""
        path = url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
        name = os.path.basename(path)
        return name or f"download_{int(time.time())}"

    async def _file_result(self, event: AstrMessageEvent, file_path: Path):
        """构造文件消息段；未配置 callback_api_base 时以 base64 内联发送。"""
        result = event.make_result()
        try:
            from astrbot.core import astrbot_config
            use_file_service = bool(astrbot_config.get("callback_api_base"))
        except Exception:
            use_file_service = False

        if use_file_service:
            logger.info(f"发送文件 {file_path.name} 走文件服务（callback_api_base）")
            result.chain = [Comp.File(name=file_path.name, file=str(file_path))]
            return result

        def _encode() -> str:
            with open(file_path, "rb") as f:
                return base64.b64encode(f.read()).decode("ascii")

        logger.info(f"发送文件 {file_path.name} 走 base64 内联")
        bs64 = await asyncio.to_thread(_encode)
        result.chain = [Comp.File(name=file_path.name, url=f"base64://{bs64}")]
        return result

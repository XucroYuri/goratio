"""自包含研究快照和只读本地工作台。"""

import hashlib
import html
import json
from concurrent.futures import Future
from functools import cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from threading import Lock
from typing import Mapping
from urllib.parse import urlsplit

from .cache import CacheError, DataUnavailableError
from .dashboard import render_report, render_stamp
from .dataset import DataQualityError
from .providers import ProviderError


@cache
def _asset(name: str) -> str:
    return files("goratio").joinpath(name).read_text(encoding="utf-8")


def render_dashboard_html(
    payload: Mapping | None,
    *,
    refresh_seconds: int | None = None,
    context: str = "",
    error: str = "",
) -> str:
    """导出文件默认完全离线。只有本地服务的实时视图会请求新数据。"""
    live = bool(refresh_seconds and refresh_seconds > 0)
    ready = payload is not None
    controls = ""
    status = ""
    interval = f' data-interval="{int(refresh_seconds) * 1000}"' if live else ""
    script = f'<script{interval}>{_asset("dashboard.js")}</script>' if live or ready else ""
    connect = "'self'" if live else "'none'"
    if live:
        controls = '''<div class="refresh-controls" hidden>
<button type="button" class="refresh-button" id="refresh-button">立即刷新</button>
<button type="button" class="auto-refresh" id="auto-refresh" aria-pressed="true">自动刷新</button>
</div>'''
        status = f'''<div class="page status-area" id="status-area" data-state="idle" hidden>
<p id="refresh-status" class="refresh-status" role="status"></p>
<p id="refresh-context" class="refresh-context"{' hidden' if ready or not context else ''}>{html.escape(context)}</p>
</div><noscript><p class="page"><a href="/snapshot">查看最新静态快照</a></p></noscript>'''
    elif error:
        status = f'''<section class="page status-area" data-state="error"><h2>暂时无法读取研究数据</h2>
<p>{html.escape(error)}</p><a href="/snapshot">重新读取快照</a></section>'''
    return f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="light dark"><title>黄金与原油的历史比值 · goratio 只读研究工作台</title>
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; connect-src {connect}; base-uri 'none'; form-action 'none'">
<link rel="icon" href="data:,"><style>{_asset("dashboard.css")}</style></head><body>
<a class="skip" href="#main">跳到研究数据</a>
<header class="topbar"><div class="wrap topbar-inner"><div class="brand-group">
<span class="wordmark" translate="no"><span class="brand-mark" aria-hidden="true"><i></i></span>goratio</span>
<span class="chip">{'本地工作台' if live else '静态快照'}</span></div>{render_stamp(payload)}</div></header>
<div class="wrap refresh-bar">{controls}{status}</div>
<main id="main" class="wrap sheet report" tabindex="-1" data-ready="{str(ready).lower()}">{render_report(payload)}</main>
<footer class="footer"><div class="wrap footer-inner"><p><strong>goratio</strong> {'本地只读研究工作台' if live else '离线快照，读取本文件保存的数据。'}</p><p>仅供历史统计研究与方法复现，不构成投资建议。</p></div></footer>
{script}</body></html>
'''


def make_dashboard_server(
    payload: Mapping | None = None,
    *,
    payload_factory=None,
    host: str = "127.0.0.1",
    port: int = 0,
    source_id: str = "",
    period: str = "",
    cache_only: bool = False,
):
    """并发打开的标签页共享正在执行的读取。健康检查和页面外壳无需等待数据源。"""
    lock = Lock()
    pending = None
    source_name = {"cn_public": "新浪全球期货", "yahoo_futures": "Yahoo 期货"}.get(source_id, source_id)
    period_name = {"3y": "近 3 年", "5y": "近 5 年", "10y": "近 10 年"}.get(period, period)
    if cache_only:
        source_name = f"本地缓存 {source_id}".strip()
    context = " · ".join(filter(None, [source_name, period_name]))

    def load():
        nonlocal pending
        if payload_factory is None:
            return payload
        with lock:
            owner = pending is None
            if owner:
                pending = Future()
            result = pending
        if owner:
            try:
                result.set_result(payload_factory())
            except Exception as exc:
                result.set_exception(exc)
            finally:
                with lock:
                    pending = None
        return result.result()

    class DashboardHandler(BaseHTTPRequestHandler):
        def reply(self, status, body, content_type="text/html; charset=utf-8", etag=None):
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if status != 304:
                self.send_header("Content-Length", str(len(data)))
            if etag:
                self.send_header("ETag", etag)
            self.end_headers()
            if data:
                self.wfile.write(data)

        def do_GET(self):
            path = urlsplit(self.path).path
            try:
                if path == "/health":
                    self.reply(200, '{"status":"ok"}', "application/json")
                elif path in ("/", "/index.html"):
                    self.reply(200, render_dashboard_html(payload, refresh_seconds=60, context=context))
                elif path in ("/snapshot", "/report"):
                    self.send_report(path)
                else:
                    self.reply(404, "页面不存在", "text/plain; charset=utf-8")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # 标签页被关闭或用户取消了请求。
                pass

        def send_report(self, path):
            try:
                current = load()
            except (CacheError, DataQualityError, DataUnavailableError, ProviderError, ValueError, OSError) as exc:
                if path == "/snapshot":
                    self.reply(503, render_dashboard_html(None, error=str(exc)))
                else:
                    self.reply(503, json.dumps({"error": str(exc)}, ensure_ascii=False), "application/json")
                return
            if path == "/snapshot":
                self.reply(200, render_dashboard_html(current))
                return
            fragment = render_stamp(current) + render_report(current)
            tag = '"' + hashlib.sha256(fragment.encode()).hexdigest() + '"'
            if self.headers.get("If-None-Match") == tag:
                self.reply(304, "", etag=tag)
            else:
                self.reply(200, fragment, etag=tag)

        def log_message(self, fmt, *args):
            return

    return ThreadingHTTPServer((host, port), DashboardHandler)


def serve_dashboard(
    payload: Mapping | None = None,
    *,
    payload_factory=None,
    host: str = "127.0.0.1",
    port: int = 8765,
    source_id: str = "",
    period: str = "",
    cache_only: bool = False,
    on_start=None,
) -> None:
    """运行只读本地服务，在绑定端口后通知调用方。"""
    with make_dashboard_server(
        payload, payload_factory=payload_factory, host=host, port=port,
        source_id=source_id, period=period, cache_only=cache_only,
    ) as server:
        if on_start is not None:
            on_start(*server.server_address[:2])
        server.serve_forever()

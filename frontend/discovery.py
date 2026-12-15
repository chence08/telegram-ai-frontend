"""Read-only local discovery. A GPU PID is a hint, never a model identity."""

from __future__ import annotations

import hashlib
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import httpx
import psutil

import comfy_client


def model_key(model):
    """Stable Telegram button payload, independent of ordering and server churn."""
    value = "\0".join((model["base"], model["id"], model.get("kind", "chat")))
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def gpu_ports():
    """Find this user's local listeners in GPU process groups, including vLLM API siblings."""
    if not hasattr(os, "getpgid"):
        return set()
    try:
        output = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=3,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    groups = set()
    for line in output.splitlines():
        if line.strip().isdigit():
            try:
                pid = int(line)
                if psutil.Process(pid).uids().effective == os.geteuid():
                    groups.add(os.getpgid(pid))
            except (OSError, psutil.Error):
                continue
    ports = set()
    if groups:
        for proc in psutil.process_iter():
            try:
                if os.getpgid(proc.pid) not in groups or proc.uids().effective != os.geteuid():
                    continue
                for conn in proc.net_connections(kind="tcp4"):
                    if conn.status == psutil.CONN_LISTEN and conn.laddr.ip in {"127.0.0.1", "0.0.0.0"}:
                        ports.add(conn.laddr.port)
            except (OSError, psutil.Error):
                continue
    return ports


def local_base(value):
    value = value.rstrip("/")
    u = urlsplit(value)
    if (
        u.scheme != "http"
        or u.hostname not in {"127.0.0.1", "localhost"}
        or u.username is not None
        or u.query
        or u.fragment
        or not u.port
    ):
        raise ValueError("Model endpoints require http://127.0.0.1:PORT with an optional API path")
    return value


def candidates(cfg):
    api = {local_base(b) for b in [cfg["default_endpoint"], *cfg.get("endpoints", [])] if b}
    comfy = {local_base(b) for b in cfg.get("comfy_endpoints", [])}
    for lo, hi in cfg.get("scan_ports", []):
        if not 1 <= lo <= hi <= 65535 or hi - lo > 127:
            raise ValueError("Use a local scan range of at most 128 ports")
        api.update(f"http://127.0.0.1:{p}/v1" for p in range(lo, hi + 1))
    if cfg.get("detect_gpu", True):
        for port in gpu_ports():
            base = f"http://127.0.0.1:{port}"
            api.add(base + "/v1")
            comfy.add(base)
    return sorted(api), sorted(comfy)


class Catalog:
    def __init__(self, cfg, http):
        self.cfg, self.http = cfg, http
        self.lock = threading.Lock()
        self.models = []
        self.checked = None

    def probe(self, base):
        try:
            response = self.http.get(base + "/models")
            response.raise_for_status()
            models = []
            for item in response.json()["data"]:
                if not isinstance(item, dict):
                    continue
                name = item.get("id")
                if not isinstance(name, str) or not name.strip() or len(name) > 512:
                    continue
                ctx = str(item.get("max_model_len", ""))
                models.append(
                    {"base": base, "id": name, "ctx": int(ctx) if ctx.isdecimal() and len(ctx) < 12 else 0}
                )
            return models
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return []

    def probe_comfy(self, base):
        try:
            response = self.http.get(base + "/system_stats")
            response.raise_for_status()
            if not isinstance(response.json().get("devices"), list):
                return []
            info = self.http.get(base + "/object_info", timeout=8)
            info.raise_for_status()
            return [
                {"base": base, "id": "comfy:" + family, "ctx": 0, "kind": "comfy"}
                for family in comfy_client.families(info.json(), self.cfg)
            ]
        except (httpx.HTTPError, ValueError, TypeError, AttributeError, IndexError, KeyError):
            return []

    def refresh(self, force=False):
        with self.lock:
            if not force and self.checked is not None and time.monotonic() - self.checked < 15:
                return self.models
            api, comfy = candidates(self.cfg)
            with ThreadPoolExecutor(max_workers=12) as pool:
                probes = [pool.submit(self.probe, b) for b in api]
                probes += [pool.submit(self.probe_comfy, b) for b in comfy]
                unique = {model_key(m): m for job in probes for m in job.result()}
            self.models = list(unique.values())
            self.checked = time.monotonic()
            return self.models


class Changes:
    """Require two consecutive observations before notifying about arrivals or departures."""

    def __init__(self, initial):
        self.known = {model_key(m): m for m in initial}
        self.previous = self.known

    def update(self, models):
        current = {model_key(m): m for m in models}
        added = sorted((current.keys() & self.previous.keys()) - self.known.keys())
        gone = sorted(self.known.keys() - (current.keys() | self.previous.keys()))
        removed = [self.known.pop(k) for k in gone]
        self.known.update((k, current[k]) for k in added)
        self.previous = current
        return [current[k] for k in added], removed

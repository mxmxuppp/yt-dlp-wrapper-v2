# -*- coding: utf-8 -*-
"""
network/sync_worker.py
Isolated Zero-Downtime Proxy Sync Worker (--proxy-sync-worker):
- Runs in a lightweight child Python process with its own _libbox.pyd instance on ephemeral ports.
- NEVER interrupts the resident Daemon's live sing-box on 12211 (downloads) or 10808 (YouTube Music).
- Supports two operating profiles:
  * mode="manual":     NORMAL priority, turbo funnel (150 TCP sockets, 48 ping workers, 16 egress workers, 512 KB CDN speed test).
  * mode="background": BELOW_NORMAL priority, gentle zero-load funnel (35 TCP sockets, 10 ping workers, 4 egress workers, 256 KB CDN speed test).
- Communicates purely over stdin/stdout JSON lines (zero temp files on disk).
"""

from __future__ import annotations

import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from core.config import DEFAULT_PROXY_FILTERS, normalize_proxy_filters
from .models import ProxyNode
from .proxy_probe import (
    DEEP_FILTER_KEYS,
    check_outbound_egress,
    create_probe_session,
    probe_cdn_speed,
    run_node_deep_filters,
    tcp_prefilter_nodes,
)
from .singbox_config import build_node_outbound
from .singbox_runner import SingboxRunner, alloc_free_ports

logger = logging.getLogger("network.sync_worker")

# Windows process creation flags
_CREATE_NO_WINDOW = 0x08000000
_BELOW_NORMAL_PRIORITY_CLASS = 0x00004000

MANUAL_TUNING = {
    "tcp_concurrency": 250,
    "tcp_timeout": 0.85,
    "tcp_batch_sleep": 0.0,
    "ping_workers": 56,
    "ping_max_candidates": 1200,
    "ping_early_stop_base": 80,
    "ping_early_stop_deep": 180,
    "max_passes": 2,
    "min_clean_for_stop": 12,
    "egress_workers": 18,
    "max_deep_candidates": 180,
    "max_egress_candidates": 70,
    "target_pool_size": 30,
    "speed_top_n": 15,
    "speed_sample_bytes": 524288,
    "speed_max_read_s": 1.6,
    "pacing_sleep": 0.0,
}

BACKGROUND_TUNING = {
    "tcp_concurrency": 30,
    "tcp_timeout": 1.2,
    "tcp_batch_sleep": 0.025,
    "ping_workers": 6,
    "ping_max_candidates": 240,
    "ping_early_stop_base": 40,
    "ping_early_stop_deep": 70,
    "max_passes": 1,
    "min_clean_for_stop": 8,
    "egress_workers": 3,
    "max_deep_candidates": 65,
    "max_egress_candidates": 40,
    "target_pool_size": 25,
    "speed_top_n": 6,
    "speed_sample_bytes": 262144,
    "speed_max_read_s": 1.4,
    "pacing_sleep": 0.05,
}


def _required_services(filters: Dict[str, Any]) -> Set[str]:
    req: Set[str] = set()
    if filters.get("check_yt_ping", True):
        req.add("youtube")
    if filters.get("check_ytm_ping", True):
        req.add("youtube_music")
    return req or {"youtube"}


def _has_deep_filters(filters: Dict[str, Any]) -> bool:
    return any(bool(filters.get(k, False)) for k in DEEP_FILTER_KEYS)


def _select_diverse_candidates(nodes: List[ProxyNode], limit: int) -> List[ProxyNode]:
    """
    Stratified round-robin selection by (country, /16 IP prefix) while preserving TCP RTT order
    inside each bucket. Prevents 5000-node public lists from filling the Stage-2 cap with one
    nearby spammy hosting provider while starving clean US/EU/IE/SG nodes.
    """
    if len(nodes) <= limit:
        return list(nodes)
    buckets: Dict[str, List[ProxyNode]] = {}
    bucket_order: List[str] = []
    for n in nodes:
        srv = (n.server or "").strip()
        parts = srv.split(".")
        net_key = f"{parts[0]}.{parts[1]}" if len(parts) == 4 and all(p.isdigit() for p in parts) else srv.lower()
        bkey = f"{(n.country or 'XX').upper()}:{net_key}"
        if bkey not in buckets:
            buckets[bkey] = []
            bucket_order.append(bkey)
        buckets[bkey].append(n)

    selected: List[ProxyNode] = []
    depth = 0
    while len(selected) < limit:
        added_any = False
        for bkey in bucket_order:
            items = buckets[bkey]
            if depth < len(items):
                selected.append(items[depth])
                added_any = True
                if len(selected) >= limit:
                    break
        if not added_any:
            break
        depth += 1
    return selected


def run_sync_funnel(
    nodes: List[ProxyNode],
    filters: Dict[str, Any],
    mode: str = "manual",
    host_country: Optional[str] = None,
    host_ip: Optional[str] = None,
    resolve_egress: bool = True,
    timeout_ms: Optional[int] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[str, int, int, int], None]] = None,
) -> Dict[str, Any]:
    """
    Executes the full 4-stage proxy filtering & speed-ranking funnel inside an isolated SingboxRunner
    on ephemeral loopback ports. Can run inside --proxy-sync-worker subprocess or directly in tests.
    """
    t_start = time.perf_counter()
    norm_filters = normalize_proxy_filters(filters)
    tuning = BACKGROUND_TUNING if mode == "background" else MANUAL_TUNING
    eff_timeout_ms = int(timeout_ms) if timeout_ms is not None else int(norm_filters.get("max_latency_ms", 1500))
    req_services = _required_services(norm_filters)
    has_deep = _has_deep_filters(norm_filters)
    exclude_host = bool(norm_filters.get("exclude_host_country", True))
    want_speed = bool(norm_filters.get("measure_speed", True))
    need_workers = bool(resolve_egress or has_deep or want_speed)

    def _emit(stage: str, cur: int, tot: int, wrk: int) -> None:
        if callable(progress_cb):
            try:
                progress_cb(stage, int(cur), int(tot), int(wrk))
            except Exception:
                pass

    total_raw = len(nodes)
    if total_raw == 0:
        return {"success": True, "checked": 0, "working": 0, "filtered_out": 0, "nodes": []}

    # Drop sing-box-incompatible nodes BEFORE spending TCP sockets on them
    compatible_nodes = [n for n in nodes if build_node_outbound(n) is not None]
    if not compatible_nodes:
        return {
            "success": True,
            "checked": total_raw,
            "tcp_alive": 0,
            "working": 0,
            "filtered_out": total_raw,
            "elapsed_ms": int((time.perf_counter() - t_start) * 1000),
            "nodes": [],
        }

    # --- Stage 1: Ultra-fast Async TCP Pre-Filter ---
    _emit("tcp", 0, len(compatible_nodes), 0)
    tcp_survivors, _ = tcp_prefilter_nodes(
        compatible_nodes,
        concurrency=int(tuning["tcp_concurrency"]),
        timeout=float(tuning["tcp_timeout"]),
        batch_sleep=float(tuning["tcp_batch_sleep"]),
        cancel_event=cancel_event,
        progress_callback=lambda c, t, w: _emit("tcp", c, t, w),
    )
    if cancel_event and cancel_event.is_set():
        return {"success": False, "cancelled": True, "error": "Синхронизация отменена", "nodes": []}
    if not tcp_survivors:
        return {
            "success": True,
            "checked": total_raw,
            "tcp_alive": 0,
            "working": 0,
            "filtered_out": 0,
            "elapsed_ms": int((time.perf_counter() - t_start) * 1000),
            "nodes": [],
        }

    # Multi-pass adaptive sampling: on huge 5000+ node public lists with strict YTM+403 filters,
    # if pass 1 yields fewer than `min_clean_for_stop` clean nodes, automatically scan pass 2 from
    # the remaining diverse TCP survivors!
    ping_cap = int(tuning.get("ping_max_candidates", 1200))
    max_passes = int(tuning.get("max_passes", 1))
    min_clean_stop = int(tuning.get("min_clean_for_stop", 12))
    target_pool = int(tuning["target_pool_size"])
    pacing = float(tuning["pacing_sleep"])

    diverse_all = _select_diverse_candidates(tcp_survivors, ping_cap * max_passes)
    batches: List[List[ProxyNode]] = [
        diverse_all[i:i + ping_cap]
        for i in range(0, len(diverse_all), ping_cap)
    ][:max_passes]

    worker_cnt = min(int(tuning["egress_workers"]), max(1, len(batches[0]))) if need_workers else 0
    free_ports = alloc_free_ports(2 + worker_cnt)
    listen_p = free_ports[0]
    api_p = free_ports[1]
    worker_ports = free_ports[2:]

    runner = SingboxRunner(listen_port=listen_p, api_port=api_p)
    clean_nodes: List[ProxyNode] = []
    filtered_out = 0
    stream_urls: Dict[str, str] = {}
    visitor_tokens: Dict[str, str] = {}
    last_start_err: Optional[str] = None

    try:
        for batch_idx, ping_candidates in enumerate(batches):
            if cancel_event and cancel_event.is_set():
                return {"success": False, "cancelled": True, "error": "Синхронизация отменена", "nodes": []}
            if batch_idx > 0:
                if len(clean_nodes) >= min_clean_stop:
                    break
                # Protect against exceeding subprocess hard_timeout on huge 5k+ subscriptions:
                # only start a second pass if Pass 1 finished with enough time budget left.
                if (time.perf_counter() - t_start) >= 65.0:
                    break

            start_fn = runner.restart if batch_idx > 0 else runner.start
            if not start_fn(
                nodes=ping_candidates,
                current_tag=ping_candidates[0].tag,
                worker_count=worker_cnt,
                shared_port=None,
                worker_ports=worker_ports,
            ):
                last_start_err = runner.last_error or "Не удалось запустить изолированный sing-box"
                if batch_idx == 0:
                    return {"success": False, "error": last_start_err, "nodes": []}
                break

            clash = runner.clash_client

            # --- Stage 2: High-Concurrency Keep-Alive Clash Ping (with early stop) ---
            p_total = len(ping_candidates)
            p_done = 0
            p_working = 0
            ping_early_stop = int(
                tuning["ping_early_stop_deep"] if has_deep else tuning["ping_early_stop_base"]
            )
            stop_ping = threading.Event()
            _emit("pinging", 0, p_total, 0)

            def _ping_one(node: ProxyNode) -> bool:
                if stop_ping.is_set() or (cancel_event and cancel_event.is_set()):
                    node.is_alive = False
                    node.is_active = False
                    return False
                if pacing > 0:
                    time.sleep(pacing)
                if req_services == {"youtube", "youtube_music"}:
                    # Background mode fast-fails dead nodes on YouTube before testing YTM,
                    # cutting proxy TLS handshakes roughly in half without inner thread fan-out.
                    delays = clash.ping_services(
                        node.tag,
                        timeout_ms=eff_timeout_ms,
                        parallel=(mode != "background"),
                    )
                    yt = delays.get("youtube")
                    ytm = delays.get("youtube_music")
                elif "youtube" in req_services:
                    yt = clash.ping_youtube(node.tag, timeout_ms=eff_timeout_ms)
                    ytm = None
                else:
                    yt = None
                    ytm = clash.ping_youtube_music(node.tag, timeout_ms=eff_timeout_ms)

                node.latency_yt = yt if (yt is not None and 0 < yt <= eff_timeout_ms) else None
                node.latency_ytm = ytm if (ytm is not None and 0 < ytm <= eff_timeout_ms) else None
                svcs = []
                if node.latency_yt is not None:
                    svcs.append("youtube")
                if node.latency_ytm is not None:
                    svcs.append("youtube_music")
                node.available_services = svcs
                node.is_alive = req_services.issubset(set(svcs))
                node.is_active = node.is_alive
                if node.is_alive:
                    node.last_ok_ts = int(time.time())
                return node.is_alive

            ping_pool = min(int(tuning["ping_workers"]), max(1, p_total))
            ex_ping = ThreadPoolExecutor(max_workers=ping_pool)
            try:
                futs = {ex_ping.submit(_ping_one, n): n for n in ping_candidates}
                for fut in as_completed(futs):
                    if cancel_event and cancel_event.is_set():
                        for f in futs:
                            f.cancel()
                        return {"success": False, "cancelled": True, "error": "Синхронизация отменена", "nodes": []}
                    node = futs[fut]
                    try:
                        ok = fut.result()
                    except Exception:
                        node.is_alive = False
                        node.is_active = False
                        ok = False
                    p_done += 1
                    if ok:
                        p_working += 1
                        if p_working >= ping_early_stop:
                            stop_ping.set()
                    _emit("pinging", p_done, p_total, p_working)
            finally:
                ex_ping.shutdown(wait=True, cancel_futures=True)

            ping_survivors = [n for n in ping_candidates if n.is_alive and n.is_active]
            ping_survivors.sort(key=lambda n: n.latency_ms or 99999)
            if not ping_survivors:
                continue

            max_deep = int(tuning["max_deep_candidates"] if has_deep else tuning["max_egress_candidates"])
            candidates = ping_survivors[:max_deep] if (resolve_egress or has_deep) else ping_survivors[:target_pool]

            # --- Stage 3: Isolated Worker Egress GeoIP + Parallel Deep YTM Filters ---
            if (resolve_egress or has_deep) and candidates and worker_ports:
                pool_size = min(len(worker_ports), len(candidates))
                w_queue: "queue.Queue[int]" = queue.Queue()
                for i in range(pool_size):
                    w_queue.put(i)

                accepted_count = len(clean_nodes)
                stop_early = threading.Event()
                stage_name = "filters" if has_deep else "egress"
                e_total = len(candidates)
                e_done = 0
                _emit(stage_name, 0, e_total, accepted_count)

                def _check_node(node: ProxyNode) -> Tuple[Optional[str], Optional[str], Optional[str], bool, Optional[str]]:
                    if stop_early.is_set() or (cancel_event and cancel_event.is_set()):
                        return None, None, None, False, None
                    wid = w_queue.get()
                    sess = None
                    try:
                        if stop_early.is_set() or (cancel_event and cancel_event.is_set()):
                            return None, None, None, False, None
                        if pacing > 0:
                            time.sleep(pacing)
                        sel = f"WORKER_{wid}"
                        w_url = f"http://127.0.0.1:{worker_ports[wid]}"
                        if not clash.select_proxy(node.tag, selector=sel):
                            return None, None, None, not has_deep, None

                        # Fresh keep-alive session PER NODE so CONNECT tunnels never leak across proxy switches!
                        sess = create_probe_session(w_url, pool_size=8)

                        country: Optional[str] = None
                        real_ip: Optional[str] = None
                        v_data: Optional[str] = None
                        if resolve_egress:
                            country, real_ip, v_data = check_outbound_egress(
                                proxy_url=w_url,
                                timeout=3.5,
                                session=sess,
                                allow_non_google_geo=False,
                            )
                            cc_tmp = country.strip().upper() if country else None
                            if exclude_host and (
                                (host_country and cc_tmp == host_country)
                                or (host_ip and real_ip and real_ip == host_ip)
                            ):
                                return country, real_ip, v_data, False, None

                        deep_ok = True
                        s_url: Optional[str] = None
                        if has_deep:
                            deep_ok, details = run_node_deep_filters(
                                w_url,
                                norm_filters,
                                stop_on_fail=True,
                                timeout=4.0,
                                session=sess,
                                visitor_data=v_data,
                            )
                            pb_res = details.get("check_ytm_videoplayback")
                            if isinstance(pb_res, dict) and pb_res.get("stream_url"):
                                s_url = str(pb_res["stream_url"])
                        return country, real_ip, v_data, deep_ok, s_url
                    finally:
                        if sess is not None:
                            try:
                                sess.close()
                            except Exception:
                                pass
                        w_queue.put(wid)

                ex = ThreadPoolExecutor(max_workers=pool_size)
                try:
                    futs = {ex.submit(_check_node, n): n for n in candidates}
                    for fut in as_completed(futs):
                        if cancel_event and cancel_event.is_set():
                            for f in futs:
                                f.cancel()
                            return {"success": False, "cancelled": True, "error": "Синхронизация отменена", "nodes": []}
                        node = futs[fut]
                        try:
                            country, real_ip, v_data, deep_ok, s_url = fut.result()
                        except Exception:
                            country, real_ip, v_data, deep_ok, s_url = None, None, None, not has_deep, None

                        if stop_early.is_set() and country is None and real_ip is None and not deep_ok:
                            node.is_alive = False
                            node.is_active = False
                            e_done += 1
                            continue

                        if country or real_ip:
                            cc = country.strip().upper() if country else None
                            if exclude_host and (
                                (host_country and cc == host_country)
                                or (host_ip and real_ip and real_ip == host_ip)
                            ):
                                node.is_alive = False
                                node.is_active = False
                                node.pool_status = "host_egress_match"
                            elif cc:
                                node.actual_country = cc
                                node.country = cc
                                node.egress_verified = True
                        if v_data:
                            visitor_tokens[node.tag] = v_data
                        if s_url:
                            stream_urls[node.tag] = s_url

                        if node.is_alive and has_deep:
                            if deep_ok:
                                node.ytm_verified = True
                            else:
                                node.is_alive = False
                                node.is_active = False
                                node.pool_status = "filter_failed"
                                filtered_out += 1

                        if node.is_alive:
                            accepted_count += 1
                            if accepted_count >= target_pool:
                                stop_early.set()
                        e_done += 1
                        _emit(stage_name, e_done, e_total, accepted_count)
                finally:
                    ex.shutdown(wait=True, cancel_futures=True)

            batch_clean = [
                n for n in candidates
                if n.is_alive and n.is_active and n.pool_status not in ("host_egress_match", "filter_failed")
            ]
            clean_nodes.extend(batch_clean)

        if not clean_nodes:
            return {
                "success": True,
                "checked": total_raw,
                "tcp_alive": len(tcp_survivors),
                "working": 0,
                "filtered_out": filtered_out,
                "elapsed_ms": int((time.perf_counter() - t_start) * 1000),
                "nodes": [],
            }

        clean_nodes.sort(key=lambda n: n.latency_ms or 99999)

        # If we collected clean nodes across >1 batch, reload runner once with clean_nodes so Stage 4 can benchmark all of them!
        if want_speed and clean_nodes and worker_ports:
            speed_targets = clean_nodes[: int(tuning["speed_top_n"])]
            if len(batches) > 1:
                runner.restart(
                    nodes=speed_targets,
                    current_tag=speed_targets[0].tag,
                    worker_count=worker_cnt,
                    shared_port=None,
                    worker_ports=worker_ports,
                )
            clash = runner.clash_client
            sp_pool = min(len(worker_ports), len(speed_targets))
            sw_queue: "queue.Queue[int]" = queue.Queue()
            for i in range(sp_pool):
                sw_queue.put(i)
            s_done = 0
            s_total = len(speed_targets)
            _emit("speed", 0, s_total, len(clean_nodes))

            def _bench_one(node: ProxyNode) -> Optional[int]:
                if cancel_event and cancel_event.is_set():
                    return None
                wid = sw_queue.get()
                sess = None
                try:
                    sel = f"WORKER_{wid}"
                    w_url = f"http://127.0.0.1:{worker_ports[wid]}"
                    if not clash.select_proxy(node.tag, selector=sel):
                        return None
                    # Fresh session per node so speed test always traverses the selected node
                    sess = create_probe_session(w_url, pool_size=4)
                    res = probe_cdn_speed(
                        proxy_url=w_url,
                        sample_bytes=int(tuning["speed_sample_bytes"]),
                        max_read_seconds=float(tuning["speed_max_read_s"]),
                        timeout=3.5,
                        session=sess,
                        stream_url=stream_urls.get(node.tag),
                        visitor_data=visitor_tokens.get(node.tag),
                    )
                    if res.get("ok") and int(res.get("speed_kbps") or 0) > 0:
                        return int(res["speed_kbps"])
                    return None
                finally:
                    if sess is not None:
                        try:
                            sess.close()
                        except Exception:
                            pass
                    sw_queue.put(wid)

            with ThreadPoolExecutor(max_workers=sp_pool) as ex:
                futs = {ex.submit(_bench_one, n): n for n in speed_targets}
                for fut in as_completed(futs):
                    if cancel_event and cancel_event.is_set():
                        for f in futs:
                            f.cancel()
                        return {"success": False, "cancelled": True, "error": "Синхронизация отменена", "nodes": []}
                    node = futs[fut]
                    try:
                        kbps = fut.result()
                    except Exception:
                        kbps = None
                    if kbps and kbps > 0:
                        node.speed_kbps = kbps
                        node.last_ok_ts = int(time.time())
                    s_done += 1
                    _emit("speed", s_done, s_total, len(clean_nodes))

        # Sort final pool by download_score descending (fastest real speed + low latency first)
        clean_nodes.sort(key=lambda n: (-n.download_score(), n.latency_ms or 99999))
        clean_nodes = clean_nodes[:target_pool]

        return {
            "success": True,
            "checked": total_raw,
            "tcp_alive": len(tcp_survivors),
            "working": len(clean_nodes),
            "filtered_out": filtered_out,
            "elapsed_ms": int((time.perf_counter() - t_start) * 1000),
            "nodes": [n.to_compact_dict() for n in clean_nodes],
        }
    finally:
        try:
            runner.stop()
        except Exception:
            pass
        try:
            runner.clash_client.close()
        except Exception:
            pass


# ==========================================
# Isolated Subprocess Launcher & CLI Entrypoint
# ==========================================

def _build_sync_worker_cmd() -> Optional[List[str]]:
    from core.paths import get_project_root, is_frozen

    if is_frozen():
        return [sys.executable, "--proxy-sync-worker"]

    root_dir = get_project_root()
    main_py = root_dir / "main.py"
    if not main_py.is_file():
        main_py = Path("main.py").resolve()
    if not main_py.is_file():
        return None
    return [sys.executable, str(main_py), "--proxy-sync-worker"]


def run_sync_worker_cli() -> int:
    """Entrypoint executed inside child process: `python main.py --proxy-sync-worker`."""
    try:
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    raw_line = sys.stdin.readline()
    if not raw_line:
        return 2

    try:
        req = json.loads(raw_line)
    except Exception as e:
        sys.stdout.write(json.dumps({"event": "done", "success": False, "error": f"Bad request JSON: {e}"}) + "\n")
        sys.stdout.flush()
        return 2

    raw_nodes = req.get("nodes") or []
    nodes = [ProxyNode.from_compact_dict(item) for item in raw_nodes if isinstance(item, dict)]
    filters = req.get("filters") or dict(DEFAULT_PROXY_FILTERS)
    mode = str(req.get("mode") or "manual")
    host_country = req.get("host_country")
    host_ip = req.get("host_ip")
    resolve_egress = bool(req.get("resolve_egress", True))
    timeout_ms = req.get("timeout_ms")

    out_lock = threading.Lock()
    last_emit = {"t": 0.0, "stage": ""}

    def _emit_progress(stage: str, cur: int, tot: int, wrk: int) -> None:
        now = time.monotonic()
        with out_lock:
            # Throttle noisy stdout writes while always emitting stage transitions and final counts
            if stage == last_emit["stage"] and cur < tot and (now - last_emit["t"]) < 0.12:
                return
            last_emit["t"] = now
            last_emit["stage"] = stage
            sys.stdout.write(
                json.dumps(
                    {"event": "progress", "stage": stage, "current": cur, "total": tot, "working": wrk},
                    separators=(",", ":"),
                ) + "\n"
            )
            sys.stdout.flush()

    try:
        res = run_sync_funnel(
            nodes=nodes,
            filters=filters,
            mode=mode,
            host_country=host_country,
            host_ip=host_ip,
            resolve_egress=resolve_egress,
            timeout_ms=int(timeout_ms) if timeout_ms is not None else None,
            progress_cb=_emit_progress,
        )
    except Exception as e:
        res = {"success": False, "error": str(e), "nodes": []}

    payload = {"event": "done", **res}
    with out_lock:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    return 0 if res.get("success") else 1


class IsolatedSyncProcess:
    """
    Manages one isolated --proxy-sync-worker child process.
    Allows instant race-free cancellation via cancel() without touching live sing-box.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()
        with self._lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    def run(
        self,
        nodes: List[ProxyNode],
        filters: Dict[str, Any],
        mode: str = "manual",
        host_country: Optional[str] = None,
        host_ip: Optional[str] = None,
        resolve_egress: bool = True,
        timeout_ms: Optional[int] = None,
        progress_cb: Optional[Callable[[str, int, int, int], None]] = None,
        hard_timeout: float = 180.0,
    ) -> Dict[str, Any]:
        cmd = _build_sync_worker_cmd()
        if not cmd:
            return run_sync_funnel(
                nodes=nodes,
                filters=filters,
                mode=mode,
                host_country=host_country,
                host_ip=host_ip,
                resolve_egress=resolve_egress,
                timeout_ms=timeout_ms,
                cancel_event=self._cancelled,
                progress_cb=progress_cb,
            )

        creationflags = 0
        if sys.platform == "win32":
            creationflags = _CREATE_NO_WINDOW
            if mode == "background":
                creationflags |= _BELOW_NORMAL_PRIORITY_CLASS

        # Override daemon's tight GOGC=20/GOMEMLIMIT=24MiB inside the short-lived sync worker
        # so loading 200-1200 outbounds never triggers Go GC thrashing, while capping GOMAXPROCS
        # so background sync stays quiet on multi-core CPUs.
        worker_env = os.environ.copy()
        if mode == "background":
            worker_env["GOGC"] = "100"
            worker_env["GOMEMLIMIT"] = "128MiB"
            worker_env["GOMAXPROCS"] = "2"
        else:
            worker_env["GOGC"] = "100"
            worker_env["GOMEMLIMIT"] = "192MiB"
            worker_env["GOMAXPROCS"] = str(max(2, min(4, (os.cpu_count() or 4) // 2)))

        req_payload = {
            "nodes": [n.to_compact_dict() for n in nodes],
            "filters": normalize_proxy_filters(filters),
            "mode": mode,
            "host_country": host_country,
            "host_ip": host_ip,
            "resolve_egress": bool(resolve_egress),
            "timeout_ms": timeout_ms,
        }

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=worker_env,
                creationflags=creationflags,
            )
        except Exception as e:
            logger.error("Не удалось запустить --proxy-sync-worker (%s): %s", mode, e)
            return {"success": False, "error": f"Не удалось запустить воркер синка: {e}", "nodes": []}

        # Drain stderr into a small bounded tail so child crashes/tracebacks are never lost
        stderr_tail: deque[str] = deque(maxlen=25)

        def _drain_stderr() -> None:
            err_pipe = getattr(proc, "stderr", None)
            if err_pipe is None:
                return
            try:
                for err_line in err_pipe:
                    s_err = err_line.rstrip()
                    if s_err:
                        stderr_tail.append(s_err)
            except Exception:
                pass

        stderr_thread = threading.Thread(target=_drain_stderr, name="ProxySyncStderr", daemon=True)
        stderr_thread.start()

        with self._lock:
            self._proc = proc
            if self._cancelled.is_set():
                try:
                    proc.kill()
                except Exception:
                    pass
                return {"success": False, "cancelled": True, "error": "Синхронизация отменена", "nodes": []}

        # Watchdog timer so a hung worker can never live forever
        timed_out = threading.Event()

        def _timeout_killer() -> None:
            timed_out.set()
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass

        timer = threading.Timer(max(15.0, float(hard_timeout)), _timeout_killer)
        timer.daemon = True
        timer.start()

        final_res: Optional[Dict[str, Any]] = None
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps(req_payload, ensure_ascii=False, separators=(",", ":")) + "\n")
            proc.stdin.flush()
            proc.stdin.close()

            for line in proc.stdout:
                if self._cancelled.is_set():
                    break
                s = line.strip()
                if not s:
                    continue
                try:
                    msg = json.loads(s)
                except Exception:
                    continue
                ev = msg.get("event")
                if ev == "progress":
                    if callable(progress_cb):
                        try:
                            progress_cb(
                                str(msg.get("stage") or "pinging"),
                                int(msg.get("current") or 0),
                                int(msg.get("total") or 0),
                                int(msg.get("working") or 0),
                            )
                        except Exception:
                            pass
                elif ev == "done":
                    final_res = msg
                    break
        except Exception as e:
            if not self._cancelled.is_set():
                final_res = {"success": False, "error": f"Ошибка связи с воркером синка: {e}", "nodes": []}
        finally:
            timer.cancel()
            try:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=1.5)
            except Exception:
                pass
            stderr_thread.join(timeout=0.3)
            with self._lock:
                self._proc = None

        if self._cancelled.is_set():
            return {"success": False, "cancelled": True, "error": "Синхронизация отменена", "nodes": []}
        if timed_out.is_set():
            logger.warning("Воркер синка (%s) превысил hard_timeout=%.0fs", mode, hard_timeout)
            return {"success": False, "error": "Превышено время обновления пула прокси", "nodes": []}
        if final_res is None:
            tail_txt = " | ".join(stderr_tail)
            if tail_txt:
                logger.error("Воркер синка (%s) завершился без результата (rc=%s): %s", mode, proc.poll(), tail_txt[-800:])
            else:
                logger.error("Воркер синка (%s) завершился без результата (rc=%s)", mode, proc.poll())
            return {"success": False, "error": "Воркер обновления прокси завершился без результата", "nodes": []}
        if not final_res.get("success") and stderr_tail:
            logger.warning("Воркер синка (%s) вернул ошибку (%s); stderr: %s", mode, final_res.get("error"), " | ".join(stderr_tail)[-600:])
        return final_res

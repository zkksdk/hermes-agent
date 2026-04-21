#!/usr/bin/env python3
"""
Hermes CLI Dashboard -- Rich-based live console dashboard.

Displays a dark-theme, live-updating terminal dashboard with multiple panels:
  Header, System, Subagents, Tasks, Cron, Usage, Sessions, Footer.

Toggle with the ``/dashboard`` slash command inside the Hermes CLI.

Layout uses ``rich.live.Live`` to refresh every 5 seconds.
All data fetching is wrapped in try/except with N/A fallbacks.
Thread-safe data collection is used throughout.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich.layout import Layout
from rich.measure import Measurement

try:
    import psutil
    HAS_PSUTIL = True
except ImportError:
    HAS_PSUTIL = False

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

try:
    from hermes_constants import get_hermes_home
    HERMES_HOME = get_hermes_home()
except Exception:
    HERMES_HOME = Path.home() / ".hermes"

STATE_DB = HERMES_HOME / "state.db"
SUBAGENT_RUNS_FILE = HERMES_HOME / "subagent-runs.json"
CRON_JOBS_FILE = HERMES_HOME / "cron" / "jobs.json"

# ---------------------------------------------------------------------------
# Theme
# ---------------------------------------------------------------------------

_DARK_THEME = {
    "header": "bold cyan",
    "system": "bold green",
    "subagents": "bold magenta",
    "tasks": "bold yellow",
    "cron": "bold blue",
    "usage": "bold red",
    "sessions": "bold white",
    "footer": "dim",
    "label": "bold",
    "ok": "green",
    "warn": "yellow",
    "error": "red",
    "dim": "dim",
    "info": "cyan",
}

_NA = Text("N/A", style="dim")
_EXECUTOR = ThreadPoolExecutor(max_workers=6, thread_name_prefix="dashboard_")


# ---------------------------------------------------------------------------
# Data collectors (all return safe strings / N/A on error)
# ---------------------------------------------------------------------------

def _cpu_percent() -> str:
    if not HAS_PSUTIL:
        return _NA
    try:
        return f"{psutil.cpu_percent(interval=0.1):.1f}%"
    except Exception:
        return _NA


def _memory_info() -> tuple[str, str, str]:
    """Returns (used, total, percent_str)."""
    if not HAS_PSUTIL:
        return (_NA, _NA, _NA)
    try:
        mem = psutil.virtual_memory()
        used = _human_bytes(mem.used)
        total = _human_bytes(mem.total)
        pct = f"{mem.percent:.1f}%"
        return used, total, pct
    except Exception:
        return (_NA, _NA, _NA)


def _disk_info() -> tuple[str, str, str]:
    try:
        du = shutil.disk_usage("/")
        used = _human_bytes(du.used)
        total = _human_bytes(du.total)
        pct = f"{du.percent:.1f}%"
        return used, total, pct
    except Exception:
        return (_NA, _NA, _NA)


def _human_bytes(b: int) -> str:
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if abs(b) < 1024:
            return f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} PB"


def _uptime() -> str:
    try:
        uptime_sec = time.time() - psutil.boot_time()
        return _fmt_duration(uptime_sec)
    except Exception:
        return _NA


def _fmt_duration(seconds: float) -> str:
    if seconds < 0:
        return str(_NA)
    days = int(seconds // 86400)
    hours = int((seconds % 86400) // 3600)
    mins = int((seconds % 3600) // 60)
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{mins}m"


def _load_averages() -> str:
    try:
        load1, load5, load15 = os.getloadavg()
        return f"{load1:.2f} / {load5:.2f} / {load15:.2f}"
    except Exception:
        return _NA


def _platform_info() -> str:
    try:
        return f"{platform.system()} {platform.release()} {platform.machine()}"
    except Exception:
        return _NA


def _python_version() -> str:
    try:
        return platform.python_version()
    except Exception:
        return _NA


def _collect_system() -> Dict[str, Any]:
    mem_used, mem_total, mem_pct = _memory_info()
    disk_used, disk_total, disk_pct = _disk_info()
    return {
        "Hostname": platform.node() or _NA,
        "OS": _platform_info(),
        "Python": _python_version(),
        "Uptime": _uptime(),
        "CPU": _cpu_percent(),
        "Load (1/5/15m)": _load_averages(),
        "Mem": f"{mem_used} / {mem_total} ({mem_pct})",
        "Disk": f"{disk_used} / {disk_total} ({disk_pct})",
    }


def _collect_subagent_runs() -> List[Dict[str, Any]]:
    """Load subagent run records from JSON file."""
    try:
        if not SUBAGENT_RUNS_FILE.exists():
            return []
        with open(SUBAGENT_RUNS_FILE, "r") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            records = list(raw.values())
        elif isinstance(raw, list):
            records = raw
        else:
            return []

        def fmt_time(t: Any) -> str:
            try:
                return datetime.fromtimestamp(float(t)).strftime("%H:%M:%S")
            except Exception:
                return str(t)

        def fmt_duration(start: Any, end: Any) -> str:
            try:
                return _fmt_duration(float(end) - float(start))
            except Exception:
                return "-"

        out = []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            start = rec.get("startedAt", rec.get("startTime", 0))
            end = rec.get("endedAt", rec.get("endTime", 0))
            status = rec.get("status", "unknown")
            duration = fmt_duration(start, end) if end else "running"
            out.append({
                "id": str(rec.get("runId", ""))[:12],
                "task": str(rec.get("task", rec.get("description", "")))[:30],
                "status": status,
                "duration": duration,
                "started": fmt_time(start),
            })
        # Sort: running first, then most recent
        out.sort(key=lambda x: (x["status"] == "running", -float(start or 0)), reverse=True)
        return out[:20]
    except Exception as exc:
        logger.debug("Could not load subagent runs: %s", exc)
        return []


def _collect_cron_jobs() -> List[Dict[str, Any]]:
    """Load cron jobs from JSON file."""
    try:
        if not CRON_JOBS_FILE.exists():
            return []
        with open(CRON_JOBS_FILE, "r") as f:
            jobs = json.load(f)
        if not isinstance(jobs, list):
            return []
        now = time.time()
        out = []
        for job in jobs:
            if not isinstance(job, dict):
                continue
            job_id = str(job.get("id", ""))[:12]
            name = str(job.get("name", job.get("description", "")))[:28]
            schedule = str(job.get("schedule", job.get("cron", "")))[:20]
            enabled = job.get("enabled", True)
            last_run = job.get("lastRun", job.get("last_run"))
            next_run = job.get("nextRun", job.get("next_run"))
            if isinstance(next_run, (int, float)):
                try:
                    next_str = datetime.fromtimestamp(next_run).strftime("%m-%d %H:%M")
                except Exception:
                    next_str = str(next_run)
            else:
                next_str = "-"
            status = "active" if enabled else "paused"
            if last_run and isinstance(last_run, (int, float)):
                try:
                    last_str = datetime.fromtimestamp(last_run).strftime("%m-%d %H:%M")
                except Exception:
                    last_str = "-"
            else:
                last_str = "-"
            out.append({
                "id": job_id,
                "name": name,
                "schedule": schedule,
                "status": status,
                "last": last_str,
                "next": next_str,
            })
        return out[:20]
    except Exception as exc:
        logger.debug("Could not load cron jobs: %s", exc)
        return []


def _collect_sessions() -> List[Dict[str, Any]]:
    """Load recent sessions from SQLite state.db."""
    try:
        if not STATE_DB.exists():
            return []
        con = sqlite3.connect(str(STATE_DB), timeout=5)
        con.row_factory = sqlite3.Row
        cur = con.execute(
            """
            SELECT id, source, model, started_at, ended_at, end_reason,
                   message_count, input_tokens, output_tokens, estimated_cost_usd, title
            FROM sessions
            ORDER BY started_at DESC
            LIMIT 30
            """,
        )
        rows = cur.fetchall()
        con.close()
        now = time.time()
        out = []
        for r in rows:
            ended = r["ended_at"]
            active = ended is None or ended == 0
            duration_str = "-"
            if r["started_at"]:
                end_t = ended if ended else now
                duration_str = _fmt_duration(end_t - r["started_at"])
            title = (r["title"] or r["id"] or "")[:28]
            model = (r["model"] or "")[:22]
            msgs = r["message_count"] or 0
            cost = r["estimated_cost_usd"]
            cost_str = f"${cost:.4f}" if cost is not None else "-"
            status = "active" if active else (r["end_reason"] or "done")
            out.append({
                "id": str(r["id"] or "")[:12],
                "title": title,
                "model": model,
                "msgs": msgs,
                "duration": duration_str,
                "cost": cost_str,
                "status": status,
            })
        return out
    except Exception as exc:
        logger.debug("Could not load sessions: %s", exc)
        return []


def _collect_tasks() -> List[Dict[str, Any]]:
    """Load tasks (open todos) from hermes tasks.json if present."""
    try:
        tasks_file = HERMES_HOME / "tasks.json"
        if not tasks_file.exists():
            return []
        with open(tasks_file, "r") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            tasks = raw.get("tasks", raw.get("open", []))
        elif isinstance(raw, list):
            tasks = raw
        else:
            return []
        out = []
        for t in tasks:
            if not isinstance(t, dict):
                continue
            status = t.get("status", "open")
            priority = t.get("priority", "-")
            title = str(t.get("title", t.get("description", "")))[:40]
            created = t.get("created", t.get("created_at"))
            if isinstance(created, (int, float)):
                try:
                    created_str = datetime.fromtimestamp(created).strftime("%m-%d")
                except Exception:
                    created_str = "-"
            else:
                created_str = "-"
            out.append({
                "title": title,
                "priority": priority,
                "status": status,
                "created": created_str,
            })
        return out[:20]
    except Exception as exc:
        logger.debug("Could not load tasks: %s", exc)
        return []


def _collect_usage() -> Dict[str, Any]:
    """Return aggregated usage stats from state.db."""
    try:
        if not STATE_DB.exists():
            return {}
        con = sqlite3.connect(str(STATE_DB), timeout=5)
        con.row_factory = sqlite3.Row
        cur = con.execute(
            """
            SELECT
                COUNT(*) as total_sessions,
                SUM(message_count) as total_messages,
                SUM(input_tokens) as total_in_tokens,
                SUM(output_tokens) as total_out_tokens,
                SUM(cache_read_tokens) as total_cache_read,
                SUM(cache_write_tokens) as total_cache_write,
                SUM(estimated_cost_usd) as total_cost
            FROM sessions
            """
        )
        row = cur.fetchone()
        con.close()
        if not row:
            return {}
        return {
            "sessions": row["total_sessions"] or 0,
            "messages": row["total_messages"] or 0,
            "in_tokens": row["total_in_tokens"] or 0,
            "out_tokens": row["total_out_tokens"] or 0,
            "cache_read": row["total_cache_read"] or 0,
            "cache_write": row["total_cache_write"] or 0,
            "cost": row["total_cost"] or 0.0,
        }
    except Exception as exc:
        logger.debug("Could not collect usage: %s", exc)
        return {}


# ---------------------------------------------------------------------------
# Collectors cache + lock
# ---------------------------------------------------------------------------

_CACHE: Dict[str, Any] = {}
_CACHE_LOCK = threading.RLock()
_LAST_COLLECT = 0.0
_COLLECT_INTERVAL = 5.0  # seconds


def _refresh_cache() -> None:
    global _LAST_COLLECT, _CACHE
    with _CACHE_LOCK:
        now = time.time()
        if _CACHE and (now - _LAST_COLLECT < _COLLECT_INTERVAL):
            return
        _LAST_COLLECT = now

        def collect():
            return {
                "system": _collect_system(),
                "subagents": _collect_subagent_runs(),
                "cron": _collect_cron_jobs(),
                "sessions": _collect_sessions(),
                "tasks": _collect_tasks(),
                "usage": _collect_usage(),
                "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }

        try:
            _CACHE = collect()
        except Exception as exc:
            logger.debug("Dashboard collect error: %s", exc)


def _get_cached(key: str, default: Any = None) -> Any:
    _refresh_cache()
    with _CACHE_LOCK:
        return _CACHE.get(key, default)


# ---------------------------------------------------------------------------
# Panel builders
# ---------------------------------------------------------------------------

def _status_badge(status: str) -> Text:
    s = status.lower()
    if s in ("running", "active"):
        return Text("●", style="green")
    if s in ("paused", "idle"):
        return Text("●", style="yellow")
    if s in ("error", "failed", "dead"):
        return Text("●", style="red")
    return Text("○", style="dim")


def _make_header() -> Panel:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    title = Text.assemble(
        (" Hermes Agent Dashboard ", "bold cyan"),
        (" · ", "dim"),
        (now, "cyan"),
    )
    return Panel(
        Text(
            "Press Ctrl+C to exit dashboard  ·  Updates every 5s  ·  /dashboard to toggle",
            style="dim",
        ),
        title=title,
        border_style="cyan",
        padding=(0, 1),
    )


def _make_system_panel() -> Panel:
    data = _get_cached("system", {})
    rows = []
    for key, val in data.items():
        rows.append(f"[bold]{key}:[/] {val}")
    content = Text("\n".join(rows) if rows else "No data", style="dim")
    return Panel(
        content,
        title="[bold]System[/]",
        border_style="green",
        padding=(0, 1),
        width=42,
    )


def _make_subagents_panel() -> Panel:
    records = _get_cached("subagents", [])
    if not records:
        content = Text("No subagent runs recorded", style="dim")
    else:
        table = Table(show_header=True, header_style="bold magenta", box=None,
                      pad_edge=False, border_style="magenta", leading=0)
        table.add_column("ID", style="dim", width=12)
        table.add_column("Task", style="white", max_width=20)
        table.add_column("Status", style="green", width=8)
        table.add_column("Duration", style="cyan", width=8)
        for rec in records[:10]:
            status = rec.get("status", "unknown")
            badge = _status_badge(status)
            table.add_row(
                rec.get("id", _NA),
                rec.get("task", _NA),
                f"{badge} {status}",
                rec.get("duration", _NA),
            )
        content = Group(table)
    return Panel(
        content,
        title="[bold]Subagents[/]",
        border_style="magenta",
        padding=(0, 1),
        width=60,
    )


def _make_tasks_panel() -> Panel:
    tasks = _get_cached("tasks", [])
    if not tasks:
        content = Text("No tasks recorded", style="dim")
    else:
        table = Table(show_header=True, header_style="bold yellow", box=None,
                      pad_edge=False, border_style="yellow", leading=0)
        table.add_column("Priority", style="red", width=4)
        table.add_column("Title", style="white", max_width=30)
        table.add_column("Status", style="green", width=8)
        table.add_column("Created", style="dim", width=9)
        for t in tasks[:10]:
            prio = str(t.get("priority", "-"))
            status = t.get("status", "open")
            badge = _status_badge(status)
            table.add_row(
                prio,
                t.get("title", _NA),
                f"{badge} {status}",
                t.get("created", _NA),
            )
        content = Group(table)
    return Panel(
        content,
        title="[bold]Tasks[/]",
        border_style="yellow",
        padding=(0, 1),
        width=55,
    )


def _make_cron_panel() -> Panel:
    jobs = _get_cached("cron", [])
    if not jobs:
        content = Text("No cron jobs configured", style="dim")
    else:
        table = Table(show_header=True, header_style="bold blue", box=None,
                      pad_edge=False, border_style="blue", leading=0)
        table.add_column("ID", style="dim", width=12)
        table.add_column("Name", style="white", max_width=20)
        table.add_column("Schedule", style="cyan", width=16)
        table.add_column("Status", style="green", width=8)
        table.add_column("Last", style="dim", width=10)
        table.add_column("Next", style="dim", width=10)
        for job in jobs[:10]:
            status = job.get("status", "active")
            badge = _status_badge(status)
            table.add_row(
                job.get("id", _NA),
                job.get("name", _NA),
                job.get("schedule", _NA),
                f"{badge} {status}",
                job.get("last", _NA),
                job.get("next", _NA),
            )
        content = Group(table)
    return Panel(
        content,
        title="[bold]Cron Jobs[/]",
        border_style="blue",
        padding=(0, 1),
        width=80,
    )


def _make_usage_panel() -> Panel:
    usage = _get_cached("usage", {})
    if not usage:
        content = Text("No usage data available", style="dim")
    else:
        def htok(n: int) -> str:
            if n >= 1_000_000:
                return f"{n / 1_000_000:.2f}M"
            if n >= 1_000:
                return f"{n / 1_000:.1f}K"
            return str(n)

        rows = [
            f"[bold]Sessions:[/]    {usage.get('sessions', 0)}",
            f"[bold]Messages:[/]   {usage.get('messages', 0)}",
            f"[bold]In Tokens:[/]  {htok(usage.get('in_tokens', 0))}",
            f"[bold]Out Tokens:[/] {htok(usage.get('out_tokens', 0))}",
            f"[bold]Cache Read:[/] {htok(usage.get('cache_read', 0))}",
            f"[bold]Cache Write:[/]{htok(usage.get('cache_write', 0))}",
            f"[bold]Est. Cost:[/]  ${usage.get('cost', 0.0):.4f}",
        ]
        content = Text("\n".join(rows), style="white")
    return Panel(
        content,
        title="[bold]Usage[/]",
        border_style="red",
        padding=(0, 1),
        width=30,
    )


def _make_sessions_panel() -> Panel:
    sessions = _get_cached("sessions", [])
    if not sessions:
        content = Text("No sessions found", style="dim")
    else:
        table = Table(show_header=True, header_style="bold white", box=None,
                      pad_edge=False, border_style="white", leading=0)
        table.add_column("ID", style="dim", width=12)
        table.add_column("Title / Model", style="white", max_width=22)
        table.add_column("Msgs", style="cyan", width=5)
        table.add_column("Duration", style="cyan", width=8)
        table.add_column("Cost", style="yellow", width=9)
        table.add_column("Status", style="green", width=8)
        for s in sessions[:10]:
            status = s.get("status", "active")
            badge = _status_badge(status)
            title = s.get("title", _NA)
            model = s.get("model", "")
            title_model = f"{title} [dim]({model})[/]" if model else str(title)
            table.add_row(
                s.get("id", _NA),
                title_model,
                str(s.get("msgs", 0)),
                s.get("duration", _NA),
                s.get("cost", _NA),
                f"{badge} {status}",
            )
        content = Group(table)
    return Panel(
        content,
        title="[bold]Sessions[/]",
        border_style="white",
        padding=(0, 1),
        width=85,
    )


def _make_footer() -> Panel:
    ts = _get_cached("ts", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    return Panel(
        Text(f"Last updated: {ts}  ·  hermes-agent dashboard", style="dim"),
        border_style="dim",
        padding=(0, 1),
    )


# ---------------------------------------------------------------------------
# Layout builder
# ---------------------------------------------------------------------------

def _build_dashboard() -> Layout:
    layout = Layout()
    layout.split_column(
        Layout(name="header", size=3),
        Layout(name="main"),
        Layout(name="footer", size=3),
    )
    layout["main"].split_row(
        Layout(name="left_col", size=44),
        Layout(name="right_col"),
    )
    layout["left_col"].split_column(
        Layout(name="system", size=13),
        Layout(name="tasks"),
        Layout(name="cron"),
    )
    layout["right_col"].split_column(
        Layout(name="subagents"),
        Layout(name="usage", size=11),
        Layout(name="sessions"),
    )
    return layout


def _populate_layout(layout: Layout) -> None:
    try:
        layout["header"].update(_make_header())
    except Exception:
        layout["header"].update(Panel("Header", border_style="cyan"))
    try:
        layout["system"].update(_make_system_panel())
    except Exception:
        layout["system"].update(Panel("System", border_style="green"))
    try:
        layout["subagents"].update(_make_subagents_panel())
    except Exception:
        layout["subagents"].update(Panel("Subagents", border_style="magenta"))
    try:
        layout["tasks"].update(_make_tasks_panel())
    except Exception:
        layout["tasks"].update(Panel("Tasks", border_style="yellow"))
    try:
        layout["cron"].update(_make_cron_panel())
    except Exception:
        layout["cron"].update(Panel("Cron Jobs", border_style="blue"))
    try:
        layout["usage"].update(_make_usage_panel())
    except Exception:
        layout["usage"].update(Panel("Usage", border_style="red"))
    try:
        layout["sessions"].update(_make_sessions_panel())
    except Exception:
        layout["sessions"].update(Panel("Sessions", border_style="white"))
    try:
        layout["footer"].update(_make_footer())
    except Exception:
        layout["footer"].update(Panel("", border_style="dim"))


# ---------------------------------------------------------------------------
# Dashboard runner
# ---------------------------------------------------------------------------

def run_dashboard(stop_event: threading.Event, refresh_interval: float = 5.0) -> None:
    """Run the live dashboard until stop_event is set.

    Args:
        stop_event: Threading event to signal dashboard shutdown.
        refresh_interval: Seconds between refreshes (default 5).
    """
    console = Console(theme=None, force_terminal=True, color_system="256")

    # Initial cache warm
    _refresh_cache()

    layout = _build_dashboard()
    _populate_layout(layout)

    try:
        with Live(
            layout,
            console=console,
            refresh_per_second=0.5,
            transient=False,
        ) as live:
            while not stop_event.is_set():
                _refresh_cache()
                _populate_layout(layout)
                live.update(layout)
                # Wait with early-exit check
                stop_event.wait(timeout=refresh_interval)
    except KeyboardInterrupt:
        pass
    finally:
        console.print("\n[cyan]Dashboard closed.[/cyan]")


# ---------------------------------------------------------------------------
# Entry point (also runnable directly)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    stop = threading.Event()
    try:
        run_dashboard(stop)
    except KeyboardInterrupt:
        stop.set()

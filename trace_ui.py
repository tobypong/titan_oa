"""CLI entry point for the Research Agent Trace Visualizer Web UI."""

from __future__ import annotations

import argparse
import sys
import threading
from typing import Sequence
import webbrowser

from research_agent.trace_ui import TraceRepository, create_trace_ui_server


def _configure_stdio_utf8() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="trace_ui.py",
        description="Launch the local Trace Visualizer Web UI for Research Agent run traces.",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host address to bind (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Port to bind (default: 8765)",
    )
    parser.add_argument(
        "--traces-dir",
        default="traces",
        help="Directory containing traces.db and trace JSON files (default: traces)",
    )
    parser.add_argument(
        "--sample-dir",
        default="outputs/sample_traces",
        help="Directory containing sample trace JSON files (default: outputs/sample_traces)",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open the browser on startup",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Start the Trace Visualizer HTTP server and block until Ctrl+C."""
    _configure_stdio_utf8()
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1

    if args.port < 0 or args.port > 65535:
        print(f"Error: --port must be between 0 and 65535, got {args.port}", file=sys.stderr)
        return 1

    server = create_trace_ui_server(
        host=args.host,
        port=args.port,
        traces_dir=args.traces_dir,
        sample_dir=args.sample_dir,
    )
    bound_host, bound_port = server.server_address[:2]
    display_host = "127.0.0.1" if bound_host in {"0.0.0.0", ""} else bound_host
    url = f"http://{display_host}:{bound_port}"

    health = TraceRepository(
        traces_dir=args.traces_dir,
        sample_dir=args.sample_dir,
    ).health()
    trace_count = health["trace_count"]

    print(f"Trace Visualizer running at {url}")
    print(
        f"Loaded {trace_count} trace(s) "
        f"(db={health['db_trace_count']}, sample={health['sample_trace_count']})"
    )
    print("Press Ctrl+C to stop.")

    browser_timer: threading.Timer | None = None
    if not args.no_browser:
        browser_timer = threading.Timer(0.25, webbrowser.open, args=(url,))
        browser_timer.daemon = True
        browser_timer.start()

    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\nShutting down Trace Visualizer...")
    finally:
        if browser_timer is not None:
            browser_timer.cancel()
        server.shutdown()
        server.server_close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

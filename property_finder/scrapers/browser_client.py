"""
Headless browser rendering adapter supporting Playwright CLI, Playwright, and Selenium.

Provides a standard, unified interface for rendering JavaScript-driven pages
on authorized targets, local development servers, or public record portals.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Literal

try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    sync_playwright = None  # type: ignore[assignment]
    PLAYWRIGHT_AVAILABLE = False

try:
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options as ChromeOptions
    SELENIUM_AVAILABLE = True
except ImportError:
    webdriver = None  # type: ignore[assignment]
    ChromeOptions = None  # type: ignore[assignment]
    SELENIUM_AVAILABLE = False

Engine = Literal["auto", "playwright_cli", "playwright", "selenium"]


def _resolve_playwright_cli() -> str | None:
    """Locate the playwright CLI executable in the active environment or PATH."""
    exe_dir = Path(sys.executable).resolve().parent
    for name in ("playwright.exe", "playwright"):
        candidate = exe_dir / name
        if candidate.is_file():
            return str(candidate)
    return shutil.which("playwright")


def _run_cli_json(cli_exe: str, args: list[str], cwd: str, timeout_s: int) -> Dict[str, Any]:
    """Execute a `playwright cli` command with `--json` and parse its output."""
    proc = subprocess.run(
        [cli_exe, "cli", *args, "--json"],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"playwright cli {' '.join(args)} failed: {detail}")
    stdout = proc.stdout.strip()
    return json.loads(stdout) if stdout else {}


class BrowserClient:
    """Unified headless browser client backed by Playwright CLI, Playwright, or Selenium."""

    @staticmethod
    def check_availability() -> Dict[str, bool]:
        """Return availability flags for installed browser automation backends."""
        return {
            "playwright_cli": _resolve_playwright_cli() is not None,
            "playwright": PLAYWRIGHT_AVAILABLE,
            "selenium": SELENIUM_AVAILABLE,
        }

    @classmethod
    def fetch_rendered_html(
        cls,
        url: str,
        engine: Engine = "auto",
        wait_ms: int = 1500,
        timeout_ms: int = 30000,
    ) -> Dict[str, Any]:
        """Load a URL in a headless browser and return its rendered HTML and metadata."""
        if engine == "auto":
            errors = []
            for name, fn in (
                ("playwright", cls._fetch_with_playwright),
                ("playwright_cli", cls._fetch_with_playwright_cli),
                ("selenium", cls._fetch_with_selenium),
            ):
                try:
                    return fn(url, wait_ms=wait_ms, timeout_ms=timeout_ms)
                except Exception as exc:
                    errors.append(f"{name}: {exc}")
            raise RuntimeError("All browser engines failed: " + " | ".join(errors))
        if engine == "playwright_cli":
            return cls._fetch_with_playwright_cli(url, wait_ms=wait_ms, timeout_ms=timeout_ms)
        if engine == "playwright":
            return cls._fetch_with_playwright(url, wait_ms=wait_ms, timeout_ms=timeout_ms)
        if engine == "selenium":
            return cls._fetch_with_selenium(url, wait_ms=wait_ms, timeout_ms=timeout_ms)
        raise ValueError(f"Unsupported browser engine: {engine!r}")

    @staticmethod
    def _fetch_with_playwright_cli(url: str, wait_ms: int, timeout_ms: int) -> Dict[str, Any]:
        cli_exe = _resolve_playwright_cli()
        if not cli_exe:
            raise RuntimeError("playwright CLI executable is not available in PATH or this venv.")

        session = f"pf-{uuid.uuid4().hex[:8]}"
        timeout_s = max(10, timeout_ms // 1000)

        with tempfile.TemporaryDirectory(prefix="pwcli_") as tmpdir:
            try:
                _run_cli_json(cli_exe, [f"-s={session}", "open", url], cwd=tmpdir, timeout_s=timeout_s)
                if wait_ms > 0:
                    time.sleep(wait_ms / 1000.0)
                eval_resp = _run_cli_json(
                    cli_exe,
                    [
                        f"-s={session}",
                        "eval",
                        "() => ({ url: location.href, title: document.title, html: document.documentElement.outerHTML })",
                    ],
                    cwd=tmpdir,
                    timeout_s=timeout_s,
                )
            finally:
                try:
                    _run_cli_json(cli_exe, [f"-s={session}", "close"], cwd=tmpdir, timeout_s=15)
                except (RuntimeError, subprocess.TimeoutExpired, OSError):
                    pass

        raw_result = eval_resp.get("result", "{}")
        payload = json.loads(raw_result) if isinstance(raw_result, str) else raw_result
        return {
            "engine": "playwright_cli",
            "url": url,
            "final_url": payload.get("url", url),
            "title": payload.get("title", ""),
            "html": payload.get("html", ""),
        }

    @staticmethod
    def _fetch_with_playwright(url: str, wait_ms: int, timeout_ms: int) -> Dict[str, Any]:
        if not PLAYWRIGHT_AVAILABLE or sync_playwright is None:
            raise RuntimeError("playwright is not installed in the active environment.")

        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(headless=True)
            except Exception:
                browser = p.chromium.launch(headless=True, channel="chrome")
            try:
                page = browser.new_page()
                page.set_default_timeout(timeout_ms)
                page.goto(url, wait_until="domcontentloaded")
                if wait_ms > 0:
                    page.wait_for_timeout(wait_ms)
                return {
                    "engine": "playwright",
                    "url": url,
                    "final_url": page.url,
                    "title": page.title(),
                    "html": page.content(),
                }
            finally:
                browser.close()

    @staticmethod
    def _fetch_with_selenium(url: str, wait_ms: int, timeout_ms: int) -> Dict[str, Any]:
        if not SELENIUM_AVAILABLE or webdriver is None or ChromeOptions is None:
            raise RuntimeError("selenium is not installed in the active environment.")

        options = ChromeOptions()
        options.add_argument("--headless=new")
        options.add_argument("--disable-gpu")

        driver = webdriver.Chrome(options=options)
        try:
            driver.set_page_load_timeout(max(1, timeout_ms // 1000))
            if wait_ms > 0:
                driver.implicitly_wait(wait_ms / 1000.0)
            driver.get(url)
            return {
                "engine": "selenium",
                "url": url,
                "final_url": driver.current_url,
                "title": driver.title,
                "html": driver.page_source,
            }
        finally:
            driver.quit()


def main() -> int:
    parser = argparse.ArgumentParser(description="Render a URL with Playwright CLI, Playwright, or Selenium.")
    parser.add_argument("url", help="URL to open and render")
    parser.add_argument(
        "--engine",
        choices=("playwright_cli", "playwright", "selenium"),
        default="playwright_cli",
        help="Browser backend to use (default: playwright_cli)",
    )
    parser.add_argument("--wait-ms", type=int, default=1500, help="Wait time after load in ms")
    parser.add_argument("--timeout-ms", type=int, default=30000, help="Navigation timeout in ms")
    parser.add_argument("--json", action="store_true", help="Print full JSON result including HTML")
    args = parser.parse_args()

    result = BrowserClient.fetch_rendered_html(
        args.url,
        engine=args.engine,
        wait_ms=args.wait_ms,
        timeout_ms=args.timeout_ms,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"engine={result['engine']} title={result['title']!r} final_url={result['final_url']} html_len={len(result['html'])}")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    raise SystemExit(main())

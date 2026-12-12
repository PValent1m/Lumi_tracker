#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
app.py
Desktop launcher for Lumi Tracker.
Uses pywebview to create a lightweight standalone native window on Windows,
with an embedded HTTP server and localStorage persistence in %APPDATA%/LumiTracker.
"""

import os
import shutil
import sys
import webview

from i18n_cli import (
    get_storage_dir,
    load_saved_lang,
    load_saved_state,
    resolve_cli_lang,
    save_lang,
    save_state,
    t,
)
import save_sync

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

APP_TITLE = "Lumi Tracker"


class LumiDesktopApi:
    """JS API bridge exposed to index.html for unified language and state persistence."""

    def get_lang(self):
        return load_saved_lang()

    def set_lang(self, lang):
        return save_lang(lang)

    def get_state(self):
        return load_saved_state()

    def set_state(self, state):
        return save_state(state)

    def detect_saves(self):
        return save_sync.detect_ryujinx_saves()

    def check_save_status(self, save_path=""):
        return save_sync.get_save_file_status(save_path)

    def sync_save(self, save_path=""):
        return save_sync.parse_save_via_worker(save_path)

    def pick_save_file(self, current_path=""):
        if not webview.windows:
            return {"ok": False, "error": "Desktop window is not ready."}

        initial_dir = ""
        if isinstance(current_path, str) and current_path.strip():
            candidate = os.path.abspath(os.path.expanduser(current_path.strip()))
            if os.path.isfile(candidate):
                initial_dir = os.path.dirname(candidate)
            elif os.path.isdir(candidate):
                initial_dir = candidate

        if not initial_dir:
            ryujinx_root = os.path.join(
                os.environ.get("APPDATA", os.path.expanduser("~")),
                "Ryujinx",
                "bis",
                "user",
                "save",
            )
            if os.path.isdir(ryujinx_root):
                initial_dir = ryujinx_root

        dialog_type = (
            webview.FileDialog.OPEN
            if hasattr(webview, "FileDialog")
            else webview.OPEN_DIALOG
        )
        try:
            selected = webview.windows[0].create_file_dialog(
                dialog_type,
                directory=initial_dir,
                allow_multiple=False,
                file_types=("Save Data (*.bin)", "All files (*.*)"),
            )
            if selected and len(selected) > 0:
                return {"ok": True, "path": selected[0]}
            return {"ok": False, "cancelled": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


def get_base_dir():
    """Return the application base directory (compatible with PyInstaller and script mode)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return sys._MEIPASS
    return os.path.dirname(os.path.abspath(__file__))


def clear_webview_http_cache(storage_path):
    """
    Remove stale WebView2 HTTP/code cache directories while preserving
    Local Storage, Session Storage, and user progress data.
    """
    default_profile = os.path.join(storage_path, "EBWebView", "Default")
    for cache_dir_name in ("Cache", "Code Cache"):
        cache_dir = os.path.join(default_profile, cache_dir_name)
        if os.path.isdir(cache_dir):
            shutil.rmtree(cache_dir, ignore_errors=True)


def disable_bottle_static_cache():
    """
    Ensure pywebview's BottleServer attaches no-store cache headers directly to
    HTTPResponse objects returned by bottle.static_file (bottle.response headers
    are otherwise bypassed when static_file returns a new HTTPResponse).
    """
    try:
        import bottle
    except ImportError:
        return

    if getattr(bottle.static_file, "_lumi_no_cache", False):
        return

    orig_static_file = bottle.static_file

    def no_cache_static_file(*args, **kwargs):
        kwargs.setdefault("etag", False)
        resp = orig_static_file(*args, **kwargs)
        if hasattr(resp, "set_header"):
            resp.set_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            resp.set_header("Pragma", "no-cache")
            resp.set_header("Expires", "0")
        return resp

    no_cache_static_file._lumi_no_cache = True
    bottle.static_file = no_cache_static_file


def main():
    if "--parse-save" in sys.argv:
        sys.exit(save_sync.main_cli(sys.argv[1:]))

    lang = resolve_cli_lang()
    base_dir = get_base_dir()
    os.chdir(base_dir)

    storage_path = get_storage_dir()
    # Keep WebView2 HTTP cache intact so remote Pokémon sprites stay cached across sessions.
    # Local app assets (index.html / JSON) already receive Cache-Control: no-store below.
    disable_bottle_static_cache()

    if sys.stdout:
        print(t("app_starting", lang, app_name=APP_TITLE, lang_code=lang.upper()))

    # Enable file downloads (required for the JSON Backup button)
    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.settings["ALLOW_FILE_URLS"] = True

    # Create native Desktop window
    webview.create_window(
        title=APP_TITLE,
        url="index.html",
        js_api=LumiDesktopApi(),
        width=1200,
        height=800,
        resizable=True,
        min_size=(800, 600),
    )

    # Start the app with:
    # - http_server=True: serves assets over secure local HTTP (avoids fetch CORS issues)
    # - private_mode=False: ensures localStorage persists across sessions
    # - storage_path: dedicated folder in %APPDATA%/LumiTracker
    webview.start(
        http_server=True,
        private_mode=False,
        storage_path=storage_path,
    )


if __name__ == "__main__":
    main()

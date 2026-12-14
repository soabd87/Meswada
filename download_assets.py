# download_assets.py
"""Standalone CLI utility and startup verifier for local offline fonts and Editor.js bundles."""

import os
import re
import socket
import ssl
import sys
import urllib.error
import urllib.request

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
FONTS_DIR = os.path.join(BASE_DIR, "app", "static", "fonts")
EDITORJS_DIR = os.path.join(BASE_DIR, "app", "static", "editorjs")

REQUEST_TIMEOUT = 30
VALID_FONT_SIGNATURES = (b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1")
MIN_FONT_BYTES = 10240
MIN_SCRIPT_BYTES = 512

FONT_ASSETS = [
    {
        "filename": "Zain-Regular.ttf",
        "css_url": "https://fonts.googleapis.com/css2?family=Zain:wght@400&display=swap",
        "fallback_url": "https://raw.githubusercontent.com/google/fonts/main/ofl/zain/Zain-Regular.ttf",
    },
    {
        "filename": "Zain-Bold.ttf",
        "css_url": "https://fonts.googleapis.com/css2?family=Zain:wght@700&display=swap",
        "fallback_url": "https://raw.githubusercontent.com/google/fonts/main/ofl/zain/Zain-Bold.ttf",
    },
]

EDITORJS_ASSETS = [
    ("editorjs.js", "https://cdn.jsdelivr.net/npm/@editorjs/editorjs@latest"),
    ("header.js", "https://cdn.jsdelivr.net/npm/@editorjs/header@latest"),
    ("code.js", "https://cdn.jsdelivr.net/npm/@editorjs/code@latest"),
    ("raw.js", "https://cdn.jsdelivr.net/npm/@editorjs/raw@latest"),
    ("image.js", "https://cdn.jsdelivr.net/npm/@editorjs/image@latest"),
    ("list.js", "https://cdn.jsdelivr.net/npm/@editorjs/list@latest"),
    ("table.js", "https://cdn.jsdelivr.net/npm/@editorjs/table@latest"),
    ("quote.js", "https://cdn.jsdelivr.net/npm/@editorjs/quote@latest"),
    ("embed.js", "https://cdn.jsdelivr.net/npm/@editorjs/embed@latest"),
]


def fetch_bytes(url, user_agent="Mozilla/5.0"):
    """Fetch raw bytes from a URL using a custom User-Agent header."""
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as response:
        return response.read()


def is_valid_font_binary(data):
    """Verify TrueType/OpenType magic bytes and minimum file size."""
    if not data or len(data) < MIN_FONT_BYTES:
        return False
    return data[:4] in VALID_FONT_SIGNATURES


def is_valid_js_bundle(data):
    """Verify JavaScript payload size and ensure it is not an HTML error page."""
    if not data or len(data) < MIN_SCRIPT_BYTES:
        return False
    head = data.lstrip()[:32].lower()
    if head.startswith(b"<!doctype") or head.startswith(b"<html"):
        return False
    return True


def is_local_font_valid(filepath):
    """Check whether a local font file exists on disk and passes binary validation."""
    if not os.path.isfile(filepath):
        return False
    try:
        with open(filepath, "rb") as f:
            data = f.read()
        return is_valid_font_binary(data)
    except OSError:
        return False


def is_local_script_valid(filepath):
    """Check whether a local JavaScript bundle exists on disk and passes validation."""
    if not os.path.isfile(filepath):
        return False
    try:
        with open(filepath, "rb") as f:
            data = f.read()
        return is_valid_js_bundle(data)
    except OSError:
        return False


def classify_download_error(err, url):
    """Classify HTTP, timeout, SSL, network/DNS, payload, or disk errors into English diagnostics."""
    if isinstance(err, urllib.error.HTTPError):
        reason_text = err.reason if getattr(err, "reason", None) else "HTTP Error"
        return (
            f"HTTP {err.code} ({reason_text}) at '{url}' - "
            f"Broken, moved, or inaccessible asset URL."
        )

    reason = getattr(err, "reason", None)

    if isinstance(err, (TimeoutError, socket.timeout)) or isinstance(
        reason, (TimeoutError, socket.timeout)
    ):
        return (
            f"Connection timed out after {REQUEST_TIMEOUT} seconds while requesting '{url}' - "
            f"Slow network connection or unresponsive remote server."
        )

    if isinstance(err, ssl.SSLError) or isinstance(reason, ssl.SSLError):
        ssl_detail = reason if isinstance(reason, ssl.SSLError) else err
        return f"SSL/TLS certificate verification failed for '{url}' ({ssl_detail})."

    if isinstance(err, (urllib.error.URLError, socket.gaierror, ConnectionError)):
        net_detail = reason if reason is not None else err
        return (
            f"No internet connection, DNS resolution failure, or network unreachable "
            f"while accessing '{url}' ({net_detail})."
        )

    if isinstance(err, ValueError):
        return (
            f"Unexpected or invalid content received from '{url}' ({err}) - "
            f"Source URL structure may have changed and requires updating."
        )

    if isinstance(err, (PermissionError, OSError)):
        return f"Local filesystem error: unable to write asset file to local disk ({err})."

    return f"Unexpected error while retrieving '{url}' ({err})."


def download_font(asset):
    """Download a Zain font weight via Google Fonts CSS with GitHub raw fallback."""
    dest_path = os.path.join(FONTS_DIR, asset["filename"])
    primary_url = asset["css_url"]

    try:
        css_bytes = fetch_bytes(asset["css_url"], user_agent="Mozilla/5.0")
        css_text = css_bytes.decode("utf-8", errors="replace")
        match = re.search(
            r"""url\(['"]?(https://fonts\.gstatic\.com/[^)'"]+\.ttf)['"]?\)""",
            css_text,
        )
        if not match:
            raise ValueError("Could not extract .ttf URL from Google Fonts CSS response.")

        primary_url = match.group(1)
        font_data = fetch_bytes(primary_url, user_agent="Mozilla/5.0")
        if not is_valid_font_binary(font_data):
            raise ValueError("Invalid font binary header or file too small from primary source.")

        with open(dest_path, "wb") as f:
            f.write(font_data)
        print(
            f"[OK] Font saved: app/static/fonts/{asset['filename']} "
            f"({len(font_data)} bytes) [Primary]"
        )
        return True, None
    except Exception as primary_err:
        primary_diag = classify_download_error(primary_err, primary_url)
        print(f"[WARN] Primary source failed for {asset['filename']}: {primary_diag}")
        print(f"[INFO] Trying fallback source for {asset['filename']}...")

    fallback_url = asset["fallback_url"]
    try:
        font_data = fetch_bytes(fallback_url, user_agent="Mozilla/5.0")
        if not is_valid_font_binary(font_data):
            raise ValueError("Invalid font binary header or file too small from fallback source.")

        with open(dest_path, "wb") as f:
            f.write(font_data)
        print(
            f"[OK] Font saved: app/static/fonts/{asset['filename']} "
            f"({len(font_data)} bytes) [Fallback]"
        )
        return True, None
    except Exception as fallback_err:
        fallback_diag = classify_download_error(fallback_err, fallback_url)
        print(f"[ERROR] Fallback source failed for {asset['filename']}: {fallback_diag}")
        return False, {
            "asset": f"app/static/fonts/{asset['filename']}",
            "primary_url": primary_url,
            "primary_diagnosis": primary_diag,
            "fallback_url": fallback_url,
            "fallback_diagnosis": fallback_diag,
        }


def download_script(filename, url):
    """Download an Editor.js UMD script from jsDelivr CDN."""
    dest_path = os.path.join(EDITORJS_DIR, filename)
    try:
        script_data = fetch_bytes(url, user_agent="Mozilla/5.0")
        if not is_valid_js_bundle(script_data):
            raise ValueError("Invalid JavaScript bundle response or file too small.")

        with open(dest_path, "wb") as f:
            f.write(script_data)
        print(f"[OK] Script saved: app/static/editorjs/{filename} ({len(script_data)} bytes)")
        return True, None
    except Exception as err:
        diag = classify_download_error(err, url)
        print(f"[ERROR] Failed to download {filename}: {diag}")
        return False, {
            "asset": f"app/static/editorjs/{filename}",
            "url": url,
            "diagnosis": diag,
        }


def ensure_offline_assets(force_download=False, abort_on_error=True):
    """Verify all local fonts and Editor.js bundles, downloading missing files or aborting on error."""
    try:
        os.makedirs(FONTS_DIR, exist_ok=True)
        os.makedirs(EDITORJS_DIR, exist_ok=True)
    except OSError as dir_err:
        print("=" * 72)
        print("[FATAL] OFFLINE ASSET DIRECTORY INITIALIZATION FAILED")
        print("=" * 72)
        print(f"Local filesystem error: unable to create asset directories ({dir_err}).")
        print("Please verify write permissions for 'app/static/' and restart the application.")
        print("=" * 72)
        if abort_on_error:
            sys.exit(1)
        return False

    total_assets = len(FONT_ASSETS) + len(EDITORJS_ASSETS)

    if force_download:
        fonts_to_download = list(FONT_ASSETS)
        scripts_to_download = list(EDITORJS_ASSETS)
    else:
        fonts_to_download = [
            asset
            for asset in FONT_ASSETS
            if not is_local_font_valid(os.path.join(FONTS_DIR, asset["filename"]))
        ]
        scripts_to_download = [
            (name, url)
            for name, url in EDITORJS_ASSETS
            if not is_local_script_valid(os.path.join(EDITORJS_DIR, name))
        ]

    if not fonts_to_download and not scripts_to_download:
        if os.environ.get("WERKZEUG_RUN_MAIN") != "true":
            print(
                f"[OK] Offline assets verified: all {total_assets} local files "
                f"({len(FONT_ASSETS)} Zain fonts, {len(EDITORJS_ASSETS)} Editor.js bundles) are valid."
            )
        return True

    pending_count = len(fonts_to_download) + len(scripts_to_download)
    if force_download:
        print(f"[INFO] Force-downloading all {pending_count} offline assets for Meswada...")
    else:
        print(
            f"[INFO] Detected {pending_count} missing or corrupted offline asset(s). "
            f"Starting automatic download..."
        )

    failures = []

    if fonts_to_download:
        print(f"\n--- Downloading Zain Fonts ({len(fonts_to_download)} file(s)) ---")
        for font_asset in fonts_to_download:
            ok, err_info = download_font(font_asset)
            if not ok:
                failures.append(err_info)

    if scripts_to_download:
        print(f"\n--- Downloading Editor.js UMD Bundles ({len(scripts_to_download)} file(s)) ---")
        for script_name, script_url in scripts_to_download:
            ok, err_info = download_script(script_name, script_url)
            if not ok:
                failures.append(err_info)

    if failures:
        print("\n" + "=" * 72)
        print("[FATAL] OFFLINE ASSET INITIALIZATION FAILED")
        print("=" * 72)
        print(f"Failed to prepare {len(failures)} of {pending_count} required asset(s):\n")
        for idx, item in enumerate(failures, start=1):
            print(f"{idx}. Asset: {item['asset']}")
            if "primary_url" in item:
                print(f"   - Primary URL:  {item['primary_url']}")
                print(f"     Diagnosis:    {item['primary_diagnosis']}")
                print(f"   - Fallback URL: {item['fallback_url']}")
                print(f"     Diagnosis:    {item['fallback_diagnosis']}")
            else:
                print(f"   - Failed URL:   {item['url']}")
                print(f"     Diagnosis:    {item['diagnosis']}")
            print("")

        print("ACTION REQUIRED:")
        print(
            "1. Check your internet connection and DNS settings if the diagnosis "
            "indicates a network, DNS, or timeout issue."
        )
        print(
            "2. If your internet connection is active, inspect and update the broken "
            "or outdated download URLs inside 'download_assets.py' ('FONT_ASSETS' / 'EDITORJS_ASSETS')."
        )
        print(
            "3. Once resolved, run 'python download_assets.py' or restart the "
            "application via 'python run.py'."
        )
        print("=" * 72)

        if abort_on_error:
            sys.exit(1)
        return False

    print(
        f"\n[OK] Offline assets ready: {pending_count} file(s) downloaded, "
        f"all {total_assets} local assets verified successfully."
    )
    return True


def main():
    """CLI entry point to verify or force-download offline fonts and Editor.js bundles."""
    args = sys.argv[1:]
    if "-h" in args or "--help" in args:
        print("Usage: python download_assets.py [--force]")
        print("  (default)  Verify local offline assets and download only missing or corrupted files.")
        print("  --force    Force re-download and verification of all fonts and Editor.js bundles.")
        return

    unknown_args = [arg for arg in args if arg != "--force"]
    if unknown_args:
        print(f"[ERROR] Unknown argument(s): {' '.join(unknown_args)}")
        print("Usage: python download_assets.py [--force]")
        sys.exit(1)

    force = "--force" in args
    ensure_offline_assets(force_download=force, abort_on_error=True)


if __name__ == "__main__":
    main()
# utils/file_generator.py

import csv
import json
import os
import hmac
import time
import base64
import hashlib
import uuid
from typing import List, Dict, Any, Optional
from pathlib import Path
import stat

BACKEND_DIR = Path(__file__).resolve().parent.parent
DOWNLOAD_DIR = BACKEND_DIR / "private" / "downloads"
LEGACY_DOWNLOAD_DIR = BACKEND_DIR / "static" / "downloads"


def export_path(filename: str, directory: Path | None = None, *, must_exist: bool = True) -> Path:
    """Resolve only regular, contained exports; never follow symlinks."""
    if not filename or filename in (".", "..") or any(c in filename for c in "/\\:\x00"):
        raise ValueError("Invalid export filename")
    directory = Path(directory) if directory is not None else DOWNLOAD_DIR
    for parent in (directory, *directory.parents):
        if parent.is_symlink() or (hasattr(parent, "is_junction") and parent.is_junction()):
            raise ValueError("Symlink export directory")
    path = directory / filename
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()) or path.resolve().parent != directory.resolve():
        raise ValueError("Invalid export path")
    if must_exist and not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("Export is not a regular file")
    return path


def find_export(filename: str) -> Path:
    for directory in (DOWNLOAD_DIR, LEGACY_DOWNLOAD_DIR):
        try:
            return export_path(filename, directory)
        except FileNotFoundError:
            continue
    raise FileNotFoundError(filename)



def generate_downloadable_file(data_list: List[Dict[str, Any]], format: str = "csv", filename_prefix: str = "Haris_results", session_id: Optional[str] = None) -> str:
    """
    Generate a downloadable file from query results.
    
    Args:
        data_list: List of dictionaries containing the data
        format: Either "csv" or "json"
        filename_prefix: Prefix for the generated filename
        session_id: Optional session ID to associate the file with for cleanup
    
    Returns:
        str: The filename of the generated file
    """    
    # Ensure downloads directory exists
    download_dir = DOWNLOAD_DIR
    export_path("probe", must_exist=False)
    os.makedirs(download_dir, exist_ok=True)
    
    # Generate unique filename
    file_id = str(uuid.uuid4())[:8]  # Use first 8 chars for shorter filename
    
    if format.lower() == "csv":
        filename = f"{filename_prefix}_{file_id}.csv"
        filepath = export_path(filename, must_exist=False)
        
        if data_list:
            # Get all unique keys from all dictionaries
            all_keys = set()
            for item in data_list:
                all_keys.update(item.keys())
            
            fieldnames = sorted(list(all_keys))
            
            with open(filepath, "x", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(data_list)
        else:        # Create empty CSV with headers if no data
            with open(filepath, "x", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["No data found"])
                
    elif format.lower() == "json":
        filename = f"{filename_prefix}_{file_id}.json"
        filepath = export_path(filename, must_exist=False)
        
        with open(filepath, "x", encoding="utf-8") as f:
            json.dump(data_list, f, indent=2, default=str)  # default=str handles non-serializable objects
    else:
        raise ValueError(f"Unsupported format: {format}")
    
    return filename


def _b64url(raw: bytes) -> str:
    """URL-safe base64 without padding."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _download_secret() -> bytes:
    """Resolve the HMAC secret for signing download tokens."""
    secret = os.getenv("DOWNLOAD_TOKEN_SECRET", "") or os.getenv("AUTH_PASSWORD", "")
    if not secret:
        raise RuntimeError("Configure DOWNLOAD_TOKEN_SECRET or AUTH_PASSWORD to sign downloads")
    return secret.encode("utf-8")


def make_download_token(filename: str, ttl_seconds: int | None = None) -> str:
    """Create a signed, time-limited token authorizing download of ``filename``.

    Format: ``<expiry>.<hmac>`` where hmac = HMAC-SHA256(secret, "filename:expiry").
    The token is bound to the exact filename and expires, so it cannot be
    reused for other files or indefinitely.
    """
    if ttl_seconds is None:
        try:
            ttl_seconds = int(os.getenv("DOWNLOAD_TOKEN_TTL_SECONDS", "86400"))
        except ValueError:
            ttl_seconds = 86400
    expiry = int(time.time()) + max(1, ttl_seconds)
    msg = f"{filename}:{expiry}".encode("utf-8")
    sig = hmac.new(_download_secret(), msg, hashlib.sha256).digest()
    return f"{expiry}.{_b64url(sig)}"


def verify_download_token(filename: str, token: str) -> bool:
    """Validate a download token for ``filename`` (signature + expiry)."""
    if not token or "." not in token:
        return False
    expiry_str, _, sig_part = token.partition(".")
    try:
        expiry = int(expiry_str)
    except ValueError:
        return False
    if expiry < int(time.time()):
        return False
    msg = f"{filename}:{expiry}".encode("utf-8")
    try:
        secret = _download_secret()
    except RuntimeError:
        return False
    expected = hmac.new(secret, msg, hashlib.sha256).digest()
    expected_b64 = _b64url(expected)
    return hmac.compare_digest(expected_b64, sig_part)


def get_download_url(filename: str, base_url: str | None = None) -> str:
    """
    Generate a download URL for a file.
    
    Args:
        filename: The filename to download
        base_url: Base URL for the application (optional)
    
    Returns:
        str: The complete download URL
    """
    if base_url:
        root = base_url
    else:
        # Use environment variable for backend URL, with localhost fallback for dev
        root = os.getenv("BACKEND_PUBLIC_URL", "http://localhost:8000")
    token = make_download_token(filename)
    return f"{root}/api/download/{filename}?token={token}"


def cleanup_old_files(max_age_hours: int = 24):
    """
    Clean up old download files to prevent disk space issues.
    
    Args:
        max_age_hours: Maximum age of files to keep in hours
    """
    cutoff = time.time() - max_age_hours * 3600
    for directory in (DOWNLOAD_DIR, LEGACY_DOWNLOAD_DIR):
        if not directory.exists() or directory.is_symlink():
            continue
        for entry in directory.iterdir():
            try:
                path = export_path(entry.name, directory)
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except (OSError, ValueError):
                continue

"""Checks GitHub for a newer release and installs it.

A release is a tag like v1.2.0 with a WatchPartyAudio.zip attached
(the GitHub Action in .github/workflows/release.yml builds it).
Installing = download the zip, unpack it, run its install.ps1.
"""

import json
import os
import subprocess
import tempfile
import urllib.request
import zipfile

from version import REPO, VERSION

API = f"https://api.github.com/repos/{REPO}/releases/latest"
UA = {"User-Agent": "WatchPartyAudio-updater", "Accept": "application/vnd.github+json"}


def _parse(v):
    parts = []
    for x in v.lstrip("vV").split(".")[:3]:
        digits = "".join(ch for ch in x if ch.isdigit())
        parts.append(int(digits or 0))
    return tuple(parts + [0] * (3 - len(parts)))


def check():
    req = urllib.request.Request(API, headers=UA)
    with urllib.request.urlopen(req, timeout=8) as r:
        data = json.load(r)
    tag = data.get("tag_name", "")
    url = None
    for a in data.get("assets", []):
        if a.get("name", "").lower().endswith(".zip"):
            url = a.get("browser_download_url")
            break
    url = url or data.get("zipball_url")
    return {
        "current": VERSION,
        "latest": tag.lstrip("vV"),
        "newer": _parse(tag) > _parse(VERSION),
        "url": url,
        "notes": (data.get("body") or "")[:600],
    }


def apply(url):
    tmp = tempfile.mkdtemp(prefix="wpa-update-")
    zpath = os.path.join(tmp, "update.zip")
    req = urllib.request.Request(url, headers={"User-Agent": UA["User-Agent"]})
    with urllib.request.urlopen(req, timeout=60) as r, open(zpath, "wb") as f:
        f.write(r.read())
    out = os.path.join(tmp, "files")
    with zipfile.ZipFile(zpath) as z:
        z.extractall(out)
    installer = None
    for root, _dirs, files in os.walk(out):
        if "install.ps1" in files:
            installer = os.path.join(root, "install.ps1")
            break
    if not installer:
        raise RuntimeError("The update has no install.ps1")
    subprocess.Popen(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", installer,
         "-Source", os.path.dirname(installer), "-Quiet"],
        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
        close_fds=True,
    )

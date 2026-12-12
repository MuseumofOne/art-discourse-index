"""Create and verify a bounded GitHub Actions handoff containing only Pages files."""

import argparse
import json
import re
import shutil
import stat
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

MAX_ARCHIVE = 16 * 1024 * 1024
MAX_CONTENT = 80 * 1024 * 1024
MAX_FILES = 24_000
MAX_TAR = MAX_CONTENT + MAX_FILES * 4096 + 10_240
ROOT_FILES = {"index.html", "404.html", "robots.txt", "sitemap.xml", "favicon.ico", ".nojekyll", "CNAME"}
IMAGE_FILES = {"assets/criticism-hero.jpg", "assets/criticism-hero-v2.jpg", "assets/criticism-painting.webp", "assets/criticism-canvas.webp", "assets/criticism-canvas-v2.webp", "assets/criticism-canvas-desktop.webp"}
PUBLIC_DIRS = {
    "about", "assets", "contact", "criticism", "data", "export", "fonts", "institutions",
    "methodology", "museums", "narratives", "people", "records", "search", "sources",
}
PUBLIC_SUFFIXES = {
    ".bib", ".css", ".csv", ".html", ".ico", ".js", ".json", ".jsonld", ".mjs",
    ".ris", ".svg", ".txt", ".woff", ".woff2", ".xml",
}


def public_name(name):
    parts = name.split("/")
    if any(not re.fullmatch(r"[A-Za-z0-9_.~:-]{1,255}", part) or part in {".", ".."} for part in parts):
        raise ValueError("Invalid Pages archive pathname")
    if name in ROOT_FILES or name in IMAGE_FILES:
        return
    if (len(parts) < 2 or parts[0] not in PUBLIC_DIRS or any(part.startswith(".") for part in parts)
            or PurePosixPath(name).suffix not in PUBLIC_SUFFIXES):
        raise ValueError("Unexpected file in Pages archive")


def release_metadata(options):
    address = urlsplit(options.origin)
    if (address.scheme != "https" or not address.hostname or address.path or address.query
            or address.fragment or address.username or address.password or address.port
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", address.hostname)):
        raise ValueError("Pages origin must be an HTTPS host without a path or credentials")
    if options.base_path and not re.fullmatch(r"/[A-Za-z0-9][A-Za-z0-9._-]*", options.base_path):
        raise ValueError("Invalid GitHub Pages project base path")
    if not re.fullmatch(r"[0-9]{1,20}", options.run_id):
        raise ValueError("Invalid workflow run identifier")
    return {
        "format": 1,
        "origin": options.origin,
        "basePath": options.base_path,
        "runId": options.run_id,
    }


def check_budget(file_count, total_bytes):
    if file_count > MAX_FILES:
        raise ValueError(f"Pages output has {file_count:,} files; limit is {MAX_FILES:,}")
    if total_bytes > MAX_CONTENT:
        raise ValueError(f"Pages output has {total_bytes:,} expanded bytes; limit is {MAX_CONTENT:,}")


def check_inventory(sizes):
    if "index.html" not in sizes or "sitemap.xml" not in sizes:
        raise ValueError("Missing required Pages output")
    check_budget(len(sizes), sum(sizes.values()))


def pack(site, archive, metadata):
    if not site.is_dir() or site.is_symlink() or archive.exists() or archive.is_symlink():
        raise ValueError("Supply a generated site and unused archive path")
    files = {}
    for entry in site.rglob("*"):
        if entry.is_symlink() or not (entry.is_file() or entry.is_dir()):
            raise ValueError("Pages output can contain only regular files and directories")
        if entry.is_file():
            name = entry.relative_to(site).as_posix()
            public_name(name)
            files[name] = entry.stat().st_size
    check_inventory(files)
    with tempfile.TemporaryDirectory(dir=archive.parent) as directory:
        staged = Path(directory) / "release.zip"
        with ZipFile(staged, "x", compression=ZIP_DEFLATED, compresslevel=6) as release:
            release.writestr("release.json", json.dumps({**metadata, "format": 2}, separators=(",", ":")))
            # Compress the generated site as a stream so repeated page markup shares a dictionary.
            with release.open("site.tar", "w") as payload, tarfile.open(fileobj=payload, mode="w|") as tar:
                for name, size in sorted(files.items()):
                    item = tarfile.TarInfo(name)
                    item.size = size
                    with (site / name).open("rb") as content:
                        tar.addfile(item, content)
        if staged.stat().st_size > MAX_ARCHIVE:
            raise ValueError("Compressed Pages output exceeds its artifact budget")
        staged.rename(archive)


def write_file(staged, name, incoming):
    target = staged / name
    target.parent.mkdir(parents=True, exist_ok=True)
    with incoming, target.open("xb") as output:
        shutil.copyfileobj(incoming, output)


def unpack_stream(release, names, staged):
    if names != {"release.json", "site.tar"} or release.getinfo("site.tar").file_size > MAX_TAR:
        raise ValueError("Invalid compressed Pages stream")
    sizes = {}
    total = 0
    with release.open("site.tar") as payload, tarfile.open(fileobj=payload, mode="r|") as tar:
        for item in tar:
            name = item.name
            public_name(name)
            if item.type not in {tarfile.REGTYPE, tarfile.AREGTYPE} or name in sizes or item.size < 0:
                raise ValueError("Unexpected Pages stream entry")
            total += item.size
            check_budget(len(sizes) + 1, total)
            sizes[name] = item.size
            write_file(staged, name, tar.extractfile(item))
        while payload.read(64 * 1024):
            pass  # Finish the member so the ZIP reader verifies its checksum.
    check_inventory(sizes)


def unpack_files(release, items, envelope, staged):
    files = {}
    for item in items:
        if item is envelope:
            continue
        mode = item.external_attr >> 16
        if not item.filename.startswith("site/") or item.is_dir() or (stat.S_IFMT(mode) not in {0, stat.S_IFREG}):
            raise ValueError("Unexpected Pages archive entry")
        name = item.filename.removeprefix("site/")
        public_name(name)
        files[name] = item
    check_inventory({name: item.file_size for name, item in files.items()})
    for name, item in files.items():
        write_file(staged, name, release.open(item))


def unpack(archive, site, metadata):
    if (archive.is_symlink() or not archive.is_file() or archive.stat().st_size > MAX_ARCHIVE
            or site.exists() or site.is_symlink()):
        raise ValueError("Missing, oversized, or unsafe Pages archive")
    with ZipFile(archive) as release:
        items = release.infolist()
        names = {item.filename for item in items}
        if len(names) != len(items) or "release.json" not in names:
            raise ValueError("Invalid Pages archive inventory")
        envelope = release.getinfo("release.json")
        if envelope.file_size > 1024:
            raise ValueError("Unexpected Pages archive envelope")
        identity = json.loads(release.read(envelope))
        if identity not in (metadata, {**metadata, "format": 2}):
            raise ValueError("Archive identity does not match the configured Pages site and run")
        with tempfile.TemporaryDirectory(dir=site.parent) as directory:
            staged = Path(directory) / "site"
            staged.mkdir()
            if identity["format"] == 2:
                unpack_stream(release, names, staged)
            else:
                unpack_files(release, items, envelope, staged)
            staged.rename(site)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["pack", "unpack"])
    parser.add_argument("--site", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--base-path", default="")
    parser.add_argument("--run-id", required=True)
    options = parser.parse_args()
    metadata = release_metadata(options)
    if options.command == "pack":
        pack(options.site, options.archive, metadata)
    else:
        unpack(options.archive, options.site, metadata)


if __name__ == "__main__":
    main()

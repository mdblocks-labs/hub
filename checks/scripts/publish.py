#!/usr/bin/env python3
"""Upload a built index to one R2 bucket (hub-repo.md §10).

    publish.py OUT --bucket NAME [--dry-run]

OUT holds `hub/v3/`, as `mdb library catalog` writes it. Every file must be
JSON or an image within `block-cards.md` §8's caps and under `hub/v3/`;
nothing in it is executed. Detail files, thumbnails and diagrams go up first,
then the pins, then the listing, so neither names a missing file; keys no longer
built are deleted last. The site keeps no copy of a file, so nothing needs purging.
Without --dry-run it needs AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY and
R2_ENDPOINT.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

PREFIX = "hub/v3/"
LISTING = PREFIX + "listing.json"
HUB_NAME = re.compile(r"^[a-z_][a-z0-9_-]{0,38}$")
COMMIT = re.compile(r"^[0-9a-f]{40}$")
SITE = re.compile(r"^site_[0-9A-Za-z]{22}$")
VERSION = re.compile(r"^[1-9][0-9]{0,15}$")
DIAGRAM = re.compile(r"^[0-9a-f]{16}\.json$")
THUMBNAILS = {"icon.svg", "icon.png", "icon-dark.svg", "icon-dark.png", "cover.png", "cover.jpg", "cover.webp"}
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def valid_key(key):
    """A key the catalog writes (block-cards.md §8), the site Worker's rule:
    the listing, `<owner>/<name>/pin.json`, `<owner>/<name>/<sha>.json`, a diagram at
    `<sha>/diagram/<hash>.json`, a thumbnail whose folders are a member's
    path under libraries.md's rule, or `sites/<site id>/<version>/preview.jpg`."""
    parts = key.removeprefix(PREFIX).split("/")
    if not key.startswith(PREFIX):
        return False
    if parts == ["listing.json"]:
        return True
    if len(parts) == 4 and parts[0] == "sites" and SITE.match(parts[1]):
        return bool(VERSION.match(parts[2])) and parts[3] == "preview.jpg"
    if len(parts) < 3 or not (HUB_NAME.match(parts[0]) and HUB_NAME.match(parts[1])):
        return False
    owner, name, file, *rest = parts
    if not rest:
        return file == "pin.json" or file.endswith(".json") and bool(COMMIT.match(file[:-5]))
    if len(rest) == 2 and rest[0] == "diagram" and DIAGRAM.match(rest[1]):
        return bool(COMMIT.match(file))
    folders = rest[:-1]
    member = all(
        p not in ("", ".", "..") and p[1:2] != ":" and "\\" not in p and not CONTROL.search(p) for p in folders
    )
    return bool(COMMIT.match(file)) and rest[-1] in THUMBNAILS and member
IMAGES = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".webp": "image/webp",
}
MIB = 1024 * 1024


def order(key):
    """0 for a file named by its commit, 1 for a pin, 2 for the listing (block-cards.md §10)."""
    return 2 if key == LISTING else 1 if key.endswith("/pin.json") else 0


def check(key, data):
    """The content type, or an error naming why the file may not go up."""
    if not valid_key(key):
        raise ValueError(f"{key}: not a path the catalog writes under {PREFIX}")
    suffix = Path(key).suffix
    if suffix == ".json":
        cap = 64 * MIB if key == LISTING else MIB
        if len(data) > cap:
            raise ValueError(f"{key}: over its cap")
        json.loads(data)
        return "application/json"
    if suffix in IMAGES:
        if len(data) > 64 * 1024:
            raise ValueError(f"{key}: a thumbnail over 64 KiB")
        signature = {
            ".png": data.startswith(b"\x89PNG\r\n\x1a\n"),
            ".jpg": data.startswith(b"\xff\xd8\xff"),
            ".webp": data[:4] == b"RIFF" and data[8:12] == b"WEBP",
            ".svg": b"<svg" in data[:4096],
        }[suffix]
        if not signature:
            raise ValueError(f"{key}: not the image its name says")
        return IMAGES[suffix]
    raise ValueError(f"{key}: neither JSON nor an image")


def aws(*args):
    done = subprocess.run(
        ["aws", "--endpoint-url", os.environ["R2_ENDPOINT"], "--region", "auto", *args],
        capture_output=True, text=True, check=True,
    )
    return json.loads(done.stdout) if done.stdout.strip() else {}


def remote(bucket):
    """Every key under the prefix with its ETag."""
    keys, token = {}, None
    while True:
        args = ["s3api", "list-objects-v2", "--bucket", bucket, "--prefix", PREFIX]
        if token:
            args += ["--continuation-token", token]
        page = aws(*args)
        for item in page.get("Contents", []):
            keys[item["Key"]] = item["ETag"].strip('"')
        token = page.get("NextContinuationToken")
        if not token:
            return keys


def put(bucket, key, path, content_type, cache):
    aws("s3api", "put-object", "--bucket", bucket, "--key", key, "--body", str(path),
        "--content-type", content_type, "--cache-control", cache)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("out")
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--dry-run", action="store_true")
    opts = parser.parse_args()
    root = Path(opts.out)
    built = {}
    for path in sorted((root / PREFIX).rglob("*")):
        if path.is_symlink() or not path.is_file():
            if path.is_symlink():
                sys.exit(f"{path}: a link")
            continue
        key = str(path.relative_to(root))
        data = path.read_bytes()
        built[key] = (data, check(key, data))
    if LISTING not in built:
        sys.exit("no listing was built")
    have = {} if opts.dry_run else remote(opts.bucket)
    tmp = root / ".upload"
    upload = [k for k, (data, _) in built.items() if have.get(k) != hashlib.md5(data).hexdigest()]
    upload.sort(key=order)
    delete = sorted(set(have) - set(built))
    for key in upload:
        print(f"upload {key}")
        if opts.dry_run:
            continue
        data, content_type = built[key]
        cache = "public, max-age=300, must-revalidate" if order(key) else "public, max-age=31536000, immutable"
        tmp.write_bytes(data)
        put(opts.bucket, key, tmp, content_type, cache)
        tmp.unlink()
    for key in delete:
        print(f"delete {key}")
        if not opts.dry_run:
            aws("s3api", "delete-object", "--bucket", opts.bucket, "--key", key)
    print(f"{len(upload)} uploaded, {len(delete)} deleted" + (" (dry run)" if opts.dry_run else ""))


if __name__ == "__main__":
    main()

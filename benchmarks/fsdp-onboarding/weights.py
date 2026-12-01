"""Stage official, revision-pinned weights on the machine that runs the trial."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.client import HTTPException
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import time
from urllib.parse import quote
from urllib.request import Request, urlopen


MODELS = {
    "minicpm5": ("modelscope", "OpenBMB/MiniCPM5-2B-Base", "de72eb2b90178c4551175d915da4c422375e1035"),
    "lfm3": ("modelscope", "LiquidAI/LFM3-1.7B-Base", "805c7bf38e1c4ea3d94293989b2ad88852663fd2"),
    "minicpmv": ("modelscope", "OpenBMB/MiniCPM-V-4.7-1B", "0b138b17a96c4c66483292107ec2a39b42174802"),
    "lfm-moe": ("hf", "LiquidAI/LFM2.5-24B-A2B-Base", "9156f24"),
}


def fetch_json(url):
    with urlopen(url, timeout=40) as response:
        return json.load(response)


def digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def listing(provider, repo, revision):
    if provider == "modelscope":
        api = f"https://modelscope.cn/api/v1/models/{repo}/repo"
        body = fetch_json(f"{api}/files?Revision={revision}&Recursive=true")
        if body.get("Code") != 200:
            raise ValueError(f"ModelScope refused revision {repo}@{revision}")
        files = [(row["Path"], row["Size"], row.get("Sha256"),
                  f"{api}?Revision={revision}&FilePath={quote(row['Path'], safe='')}")
                 for row in body["Data"]["Files"] if row["Type"] == "blob"]
        return revision, files
    body = fetch_json(f"https://huggingface.co/api/models/{repo}/revision/{revision}?blobs=true")
    if not body["sha"].startswith(revision):
        raise ValueError(f"Unexpected revision for {repo}")
    files = [(row["rfilename"], row.get("size"), (row.get("lfs") or {}).get("sha256"),
              f"https://huggingface.co/{repo}/resolve/{body['sha']}/{quote(row['rfilename'])}")
             for row in body["siblings"]]
    return body["sha"], files


def verified(path, size, expected):
    return path.is_file() and (size is None or path.stat().st_size == size) and (
        not expected or digest(path) == expected)


def download_ranges(partial, size, url):
    """Use bounded ranges so a long proxy reset does not discard the whole shard."""
    size_per_range = 64 * 1024 * 1024
    ranges = partial.with_suffix(".ranges")
    ranges.mkdir(exist_ok=True)
    prefix = partial.stat().st_size if partial.is_file() else 0

    def fetch(start):
        end = min(size, start + size_per_range) - 1
        destination = ranges / str(start)
        if destination.is_file() and destination.stat().st_size == end - start + 1:
            return destination
        temporary = destination.with_suffix(".tmp")
        for retry in range(6):
            try:
                request = Request(url, headers={"Range": f"bytes={start}-{end}"})
                with urlopen(request, timeout=40) as response:
                    if response.status != 206 or response.headers.get("Content-Range") != f"bytes {start}-{end}/{size}":
                        raise ValueError("Weight server did not honor the requested byte range")
                    with temporary.open("wb") as stream:
                        shutil.copyfileobj(response, stream, 1024 * 1024)
                if temporary.stat().st_size != end - start + 1:
                    raise ValueError("Incomplete weight range")
                temporary.replace(destination)
                return destination
            except (OSError, ValueError, HTTPException):
                if retry == 5:
                    raise
                time.sleep(2 ** retry)

    with ThreadPoolExecutor(max_workers=4) as workers:
        pieces = list(workers.map(fetch, range(prefix, size, size_per_range)))
    complete = partial.with_suffix(".assembled")
    with complete.open("wb") as stream:
        for piece in ([partial] if prefix else []) + pieces:
            with piece.open("rb") as source:
                shutil.copyfileobj(source, stream, 8 * 1024 * 1024)
    complete.replace(partial)
    for piece in pieces:
        piece.unlink()
    ranges.rmdir()


def download(path, size, expected, url):
    if not verified(path, size, expected):
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(path.suffix + ".part")
        for attempt in range(5):
            try:
                if verified(partial, size, expected) and (size is not None or expected):
                    partial.replace(path)
                    break
                offset = partial.stat().st_size if partial.is_file() else 0
                if size is not None and offset >= size:
                    partial.unlink()
                    offset = 0
                if size is not None and size >= 512 * 1024 * 1024:
                    download_ranges(partial, size, url)
                else:
                    headers = {"Range": f"bytes={offset}-"} if offset else {}
                    with urlopen(Request(url, headers=headers), timeout=90) as response:
                        append = offset and response.status == 206
                        if append and not response.headers.get("Content-Range", "").startswith(f"bytes {offset}-"):
                            raise ValueError(f"Invalid resume range for {path.name}")
                        with partial.open("ab" if append else "wb") as stream:
                            shutil.copyfileobj(response, stream, 2 * 1024 * 1024)
                if not verified(partial, size, expected):
                    if size is None or partial.stat().st_size >= size:
                        partial.unlink()
                    raise ValueError(f"Size or checksum mismatch for {path.name}")
                partial.replace(path)
                break
            except (OSError, ValueError, HTTPException):
                if attempt == 4:
                    raise
                time.sleep(2 ** attempt)
    print(f"{path.parent.name}/{path.name}: {path.stat().st_size} bytes", flush=True)
    return {"path": path, "size": path.stat().st_size, "sha256": expected or digest(path)}


def stage(root, model):
    provider, repo, revision = MODELS[model]
    resolved, files = listing(provider, repo, revision)
    destination = root / model
    selected = []
    for name, size, expected, url in files:
        relative = PurePosixPath(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"Unsafe model file path {name}")
        if relative.suffix in {".safetensors", ".json", ".model", ".py", ".jinja", ".txt"}:
            selected.append((destination / relative, size, expected, url))
    if not any(path.suffix == ".safetensors" for path, *_ in selected):
        raise ValueError(f"Missing safetensors in {repo}@{resolved}")
    if not any(path.name == "config.json" for path, *_ in selected):
        raise ValueError(f"Missing config.json in {repo}@{resolved}")
    with ThreadPoolExecutor(max_workers=3) as workers:
        records = list(workers.map(lambda args: download(*args), selected))
    for row in records:
        row["path"] = row["path"].relative_to(destination).as_posix()
    manifest = {"provider": provider, "model": repo, "revision": resolved, "files": records}
    temporary = destination / "manifest.tmp"
    temporary.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    temporary.replace(destination / "manifest.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("model", choices=MODELS, nargs="+")
    args = parser.parse_args()
    for model in args.model:
        stage(args.root, model)


if __name__ == "__main__":
    main()

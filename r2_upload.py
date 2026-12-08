#!/usr/bin/env python3
"""Upload Dalamud assets to Cloudflare R2 and purge edge cache."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import boto3
from botocore.config import Config

MANIFEST_CACHE_CONTROL = "public, max-age=60, must-revalidate"
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
ASSET_VERSION_RE = re.compile(r"^assets/(\d+)/")
KEEP_VERSIONS = 5

EXT_TO_CONTENT_TYPE = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".ttc": "font/collection",
    ".txt": "text/plain; charset=utf-8",
}


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def create_s3_client(account_id: str, access_key: str, secret_key: str) -> Any:
    return boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
        config=Config(retries={"max_attempts": 3, "mode": "standard"}, max_pool_connections=16),
    )


def purge_cache(zone_id: str, token: str, urls: list[str]) -> None:
    payload = json.dumps({"files": urls}).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.cloudflare.com/client/v4/zones/{zone_id}/purge_cache",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    if not result.get("success"):
        raise RuntimeError(f"Cloudflare purge_cache failed: {result}")
    for url in urls:
        print(f"[purged] {url}")


def cleanup_old_versions(s3: Any, bucket: str, current_version: int) -> None:
    cutoff = current_version - KEEP_VERSIONS
    if cutoff < 1:
        print(f"[cleanup] not enough versions to clean (current={current_version})")
        return

    stale_keys: list[str] = []
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix="assets/"):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            m = ASSET_VERSION_RE.match(key)
            if m and int(m.group(1)) <= cutoff:
                stale_keys.append(key)

    for i in range(0, len(stale_keys), 1000):
        batch = [{"Key": k} for k in stale_keys[i : i + 1000]]
        s3.delete_objects(Bucket=bucket, Delete={"Objects": batch})
    if stale_keys:
        print(f"[cleanup] deleted {len(stale_keys)} stale objects (version <= {cutoff})")


def main() -> int:
    parser = argparse.ArgumentParser(description="Upload DalamudAssets to R2")
    parser.add_argument("--version", type=int, default=None, help="Asset version (defaults to assetCN.json Version)")
    args = parser.parse_args()

    asset_manifest = Path("assetCN.json")
    if not asset_manifest.is_file():
        raise FileNotFoundError("Missing assetCN.json")

    if args.version is not None:
        version = args.version
    else:
        version = int(json.loads(asset_manifest.read_text(encoding="utf-8"))["Version"])

    uires_dir = Path("UIRes")
    if not uires_dir.is_dir():
        raise FileNotFoundError("Missing UIRes directory")

    account_id = require_env("R2_ACCOUNT_ID")
    access_key = require_env("R2_ACCESS_KEY_ID")
    secret_key = require_env("R2_SECRET_ACCESS_KEY")
    zone_id = require_env("CF_ZONE_ID")
    purge_token = require_env("CF_PURGE_API_TOKEN")
    bucket = os.environ.get("R2_BUCKET_NAME", "dalamud-distribute").strip()
    cdn_base_url = os.environ.get("CDN_BASE_URL", "https://dalamud-dis.atmoomen.top").strip().rstrip("/")

    s3 = create_s3_client(account_id, access_key, secret_key)

    files = sorted(p for p in uires_dir.rglob("*") if p.is_file())

    def upload_uires_file(path: Path) -> str:
        rel = path.as_posix()
        key = f"assets/{version}/files/{rel}"
        ct = EXT_TO_CONTENT_TYPE.get(path.suffix.lower(), "application/octet-stream")
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=path.read_bytes(),
            ContentType=ct,
            CacheControl=IMMUTABLE_CACHE_CONTROL,
        )
        return key

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(upload_uires_file, p) for p in files]
        for fut in as_completed(futs):
            print(f"[uploaded] {fut.result()}")

    s3.put_object(
        Bucket=bucket,
        Key=f"assets/{version}/assetCN.json",
        Body=asset_manifest.read_bytes(),
        ContentType="application/json; charset=utf-8",
        CacheControl=IMMUTABLE_CACHE_CONTROL,
    )
    print(f"[uploaded] assets/{version}/assetCN.json")

    s3.put_object(
        Bucket=bucket,
        Key="assets/RELEASE",
        Body=str(version).encode("utf-8"),
        ContentType="text/plain; charset=utf-8",
        CacheControl=MANIFEST_CACHE_CONTROL,
    )
    print(f"[uploaded] assets/RELEASE ({version})")

    purge_cache(zone_id, purge_token, [f"{cdn_base_url}/assets/RELEASE"])
    cleanup_old_versions(s3, bucket, version)
    return 0


if __name__ == "__main__":
    sys.exit(main())

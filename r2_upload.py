#!/usr/bin/env python3
"""Upload Dalamud assets to Cloudflare R2 using content-addressed blobs and purge manifest cache."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

MANIFEST_KEY = "assets/manifest.json"
BLOBS_PREFIX = "assets/blobs/"
INITIAL_VERSION = 7

MANIFEST_CACHE_CONTROL = "public, max-age=60, must-revalidate"
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"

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


def fetch_existing_manifest(s3: Any, bucket: str) -> dict[str, Any] | None:
    try:
        resp = s3.get_object(Bucket=bucket, Key=MANIFEST_KEY)
        return json.loads(resp["Body"].read().decode("utf-8"))
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in ("NoSuchKey", "404", "NotFound"):
            return None
        raise


def list_existing_blobs(s3: Any, bucket: str) -> set[str]:
    existing: set[str] = set()
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=BLOBS_PREFIX):
        for obj in page.get("Contents", []):
            existing.add(obj["Key"])
    return existing


def cleanup_stale_objects(s3: Any, bucket: str, keep_keys: set[str]) -> None:
    stale_keys: list[str] = []
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix="assets/"):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key not in keep_keys:
                stale_keys.append(key)

    for i in range(0, len(stale_keys), 1000):
        batch = [{"Key": k} for k in stale_keys[i : i + 1000]]
        s3.delete_objects(Bucket=bucket, Delete={"Objects": batch})
    if stale_keys:
        print(f"[cleanup] deleted {len(stale_keys)} stale object(s)")
    else:
        print("[cleanup] no stale objects to delete")


def scan_assets(uires_dir: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for path in sorted(p for p in uires_dir.rglob("*") if p.is_file()):
        data = path.read_bytes()
        entries.append(
            {
                "path": path,
                "data": data,
                "FileName": path.as_posix(),
                "Hash": hashlib.sha256(data).hexdigest().upper(),
                "Size": len(data),
            }
        )
    return entries


def main() -> int:
    parser = argparse.ArgumentParser(description="Upload DalamudAssets to R2 as content-addressed blobs")
    parser.add_argument("--version", type=int, default=None, help="Explicit manifest version override")
    parser.add_argument(
        "--cleanup-legacy",
        action="store_true",
        help="Delete all stale objects under assets/ (legacy paths and unused blobs)",
    )
    args = parser.parse_args()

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

    scanned = scan_assets(uires_dir)
    existing_manifest = fetch_existing_manifest(s3, bucket)
    existing_blobs = list_existing_blobs(s3, bucket)

    if args.version is not None:
        version = args.version
    elif existing_manifest is None:
        version = INITIAL_VERSION
    else:
        old_map = {a["FileName"]: a["Hash"] for a in existing_manifest.get("Assets", [])}
        new_map = {a["FileName"]: a["Hash"] for a in scanned}
        old_version = int(existing_manifest.get("Version", INITIAL_VERSION))
        version = old_version + 1 if old_map != new_map else old_version

    pending: dict[str, dict[str, Any]] = {}
    for item in scanned:
        key = f"{BLOBS_PREFIX}{item['Hash']}"
        if key not in existing_blobs:
            pending[key] = item

    def upload_blob(key: str, item: dict[str, Any]) -> str:
        ct = EXT_TO_CONTENT_TYPE.get(item["path"].suffix.lower(), "application/octet-stream")
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=item["data"],
            ContentType=ct,
            CacheControl=IMMUTABLE_CACHE_CONTROL,
        )
        return f"{key} ({item['FileName']})"

    if pending:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(upload_blob, k, v) for k, v in pending.items()]
            for fut in as_completed(futs):
                print(f"[uploaded] {fut.result()}")
    else:
        print("[blobs] all blobs already exist in R2, skipped upload")

    manifest_obj = {
        "Version": version,
        "Assets": [
            {
                "FileName": item["FileName"],
                "Hash": item["Hash"],
                "Size": item["Size"],
            }
            for item in scanned
        ],
    }
    manifest_bytes = (json.dumps(manifest_obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    s3.put_object(
        Bucket=bucket,
        Key=MANIFEST_KEY,
        Body=manifest_bytes,
        ContentType="application/json; charset=utf-8",
        CacheControl=MANIFEST_CACHE_CONTROL,
    )
    print(f"[uploaded] {MANIFEST_KEY} (version={version}, files={len(scanned)})")

    purge_cache(zone_id, purge_token, [f"{cdn_base_url}/{MANIFEST_KEY}"])

    if args.cleanup_legacy:
        keep_keys = {MANIFEST_KEY, *(f"{BLOBS_PREFIX}{item['Hash']}" for item in scanned)}
        cleanup_stale_objects(s3, bucket, keep_keys)

    return 0


if __name__ == "__main__":
    sys.exit(main())

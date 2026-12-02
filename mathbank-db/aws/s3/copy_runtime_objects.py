"""One-off, idempotent copy of the runtime object bucket from the former Neon S3 endpoint to AWS S3.

    python -m aws.s3.copy_runtime_objects --env dev [--dry-run]

The source is read-only and comes from the process environment or the repository-root .env:
AWS_ENDPOINT_URL_S3, AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_REGION and optionally
MATHBANK_OBJECT_BUCKET (default `mathbank-runtime`). The destination is `mathbank-runtime-<env>-<account>`
(created by `aws.s3.provision`). Keys are copied unchanged, so `object_key` values stored in the
database stay valid. Each object keeps its metadata and is verified by size and, when present, its
`sha256` metadata. Objects already present with the same size are skipped. Nothing is deleted.
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path

from ..common import LOG, Env, client, setup_logging

ROOT = Path(__file__).resolve().parents[3]


def _source():
    import boto3
    from dotenv import dotenv_values

    values = dotenv_values(ROOT / ".env", interpolate=False) if (ROOT / ".env").is_file() else {}

    def get(name: str) -> str:
        return os.environ.get(name) or str(values.get(name) or "")

    missing = [n for n in ("AWS_ENDPOINT_URL_S3", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_REGION")
               if not get(n)]
    if missing:
        raise SystemExit("source storage settings missing: " + ", ".join(missing))
    s3 = boto3.client("s3", endpoint_url=get("AWS_ENDPOINT_URL_S3"), aws_access_key_id=get("AWS_ACCESS_KEY_ID"),
                      aws_secret_access_key=get("AWS_SECRET_ACCESS_KEY"), region_name=get("AWS_REGION"))
    return s3, get("MATHBANK_OBJECT_BUCKET") or "mathbank-runtime"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env", default="dev")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    setup_logging()
    src, src_bucket = _source()
    dst = client("s3")
    dst_bucket = Env(a.env).bucket("runtime")
    copied = skipped = failed = 0
    for page in src.get_paginator("list_objects_v2").paginate(Bucket=src_bucket):
        for item in page.get("Contents", []):
            key, size = item["Key"], item["Size"]
            try:
                head = dst.head_object(Bucket=dst_bucket, Key=key)
                if head["ContentLength"] == size:
                    skipped += 1
                    continue
            except dst.exceptions.ClientError as e:
                if e.response["Error"]["Code"] not in ("404", "NoSuchKey", "NotFound"):
                    raise
            if a.dry_run:
                copied += 1
                continue
            obj = src.get_object(Bucket=src_bucket, Key=key)
            body = obj["Body"].read()
            digest = hashlib.sha256(body).hexdigest()
            expected = (obj.get("Metadata") or {}).get("sha256")
            if len(body) != size or (expected and expected != digest):
                LOG.error("integrity mismatch for %s; not copied", key)
                failed += 1
                continue
            dst.put_object(Bucket=dst_bucket, Key=key, Body=body, ContentType=obj.get("ContentType", "application/octet-stream"),
                           Metadata=obj.get("Metadata") or {}, ChecksumAlgorithm="SHA256")
            copied += 1
    LOG.info("runtime objects: copied=%d skipped=%d failed=%d (dry_run=%s) -> s3://%s",
             copied, skipped, failed, a.dry_run, dst_bucket)
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

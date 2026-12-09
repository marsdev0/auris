# Copyright (c) 2026 marsdev0
# Licensed under the MIT License. See the LICENSE file for details.
"""S3 artifact upload: the pipeline end uploads finished artifacts to object storage.

- Depends only on the S3 protocol (boto3 + endpoint override + path-style), storage impl is swappable;
- Key convention (decision 2): dubbing/{task_id}/{output.mp4|narration.mp3|dub.srt}, no DB column needed;
- Bucket is lazily ensured on first upload (idempotent head-then-create);
- boto3 is synchronous: calls go through asyncio.to_thread (the engine is asyncio-based;
  manifest.S3Store shares one client via asyncio.to_thread — not worth an aioboto3 dependency);
- Failure semantics (decision 5): missing files / network errors propagate -> pipeline _fail()
  marks the task FAILED, no degraded dual path.
"""
import asyncio
from pathlib import Path

import boto3
import botocore.handlers
from botocore.client import Config as BotoConfig
from loguru import logger

from engine.config import DUB, STORAGE

_bucket_ready = False


def client():
    """Construct a client. Two callers, two premises:
    - upload_artifacts (here): a fresh client per call is fine — 1-2 calls per task;
    - manifest.S3Store: holds ONE long-lived client for the whole process — 400+ calls per task,
      a fresh client per call would mean a fresh TCP/TLS handshake per call. Client is thread-safe (botocore docs)."""
    s3 = boto3.client(
        "s3",
        endpoint_url=STORAGE.ENDPOINT,
        aws_access_key_id=STORAGE.ACCESS_KEY,
        aws_secret_access_key=STORAGE.SECRET_KEY,
        region_name=STORAGE.REGION,
        config=BotoConfig(signature_version="s3v4", s3={"addressing_style": "path"}),
    )
    # RustFS 不回 "100 Continue",而 botocore 给每个带请求体的 PUT 无条件加 Expect: 100-continue,
    # 等不到就白等 1 s 才发请求体——实测每次 PUT 1030 ms,去掉后 ~15 ms(2026-12-06 双实例演练定位;
    # 一个任务几百次 PUT,差的是七八分钟)。S3 本尊会回 100,所以 botocore 默认不觉得有问题。
    s3.meta.events.unregister("before-call.s3", botocore.handlers.add_expect_header)
    return s3


def ensure_bucket(s3):
    """Idempotent bucket ensure: head 404 -> create."""
    global _bucket_ready
    if _bucket_ready:
        return
    try:
        s3.head_bucket(Bucket=STORAGE.BUCKET)
    except Exception:
        s3.create_bucket(Bucket=STORAGE.BUCKET)
        logger.info(f"bucket created: {STORAGE.BUCKET}")
    _bucket_ready = True


def _upload_artifacts(task_id: str, kind: str) -> list[str]:
    """Synchronous impl (called via to_thread by upload_artifacts). Returns uploaded keys.

    Artifact list stays strictly aligned with the asset route and the Java signing side:
      video -> output.mp4 + dub.srt; audio -> narration.mp3.
    """
    tdir: Path = DUB.DIR / task_id
    names = ["output.mp4", "dub.srt"] if kind == "video" else ["narration.mp3"]
    s3 = client()
    ensure_bucket(s3)
    keys = []
    for name in names:
        p = tdir / name
        if not p.is_file():
            raise FileNotFoundError(f"artifact missing before upload: {p}")
        key = f"dubbing/{task_id}/{name}"
        # multipart threshold decided by boto3 automatically
        s3.upload_file(str(p), STORAGE.BUCKET, key)
        keys.append(key)
        logger.info(f"artifact uploaded: {key} ({p.stat().st_size}B)")
    return keys


async def upload_artifacts(task_id: str, kind: str) -> list[str]:
    """Async entry: called by the pipeline before save_checkpoint(COMPLETED) —
    upload is part of the completion semantics."""
    return await asyncio.to_thread(_upload_artifacts, task_id, kind)

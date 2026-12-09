# Copyright (c) 2026 marsdev0
# Licensed under the MIT License. See the LICENSE file for details.
"""任务进度
"""
import asyncio
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from engine.config import STORAGE

CONST_MANIFEST = "manifest"

VIDEO_STEPS = ("transcribe", "translate", "resplit", "synth", "align", "mux")
AUDIO_STEPS = ("transcribe", "translate", "chunk", "synth", "concat")


class Store(Protocol):
    def put_record(self, task_id: str, name: str, rec: dict) -> None: ...
    def list_records(self, task_id: str) -> list[dict]: ...
    def list_tasks(self) -> list[str]: ...
    def put_data(self, task_id: str, key: str, src: Path) -> None: ...
    def get_data(self, task_id: str, key: str, dst: Path) -> Path: ...
    def drop_data(self, task_id: str) -> None: ...
    def drop_manifest(self, task_id: str) -> None: ...
    def put_marker(self, key: str, body: bytes = b"") -> None: ...
    def list_markers(self, prefix: str) -> list[tuple[str, float]]: ...
    def drop_marker(self, key: str) -> None: ...


class S3Store:

    def __init__(self, bucket: str):
        from engine.storage import s3 as storage
        self.bucket = bucket
        self._s3 = storage.client()

    def _ready(self):
        from engine.storage import s3 as storage
        storage.ensure_bucket(self._s3)

    @staticmethod
    def _k(task_id: str, *parts: str) -> str:
        return "/".join(("dubbing", task_id, *parts))

    def put_record(self, task_id: str, name: str, rec: dict) -> None:
        self._ready()
        self._s3.put_object(Bucket=self.bucket, Key=self._k(task_id, CONST_MANIFEST, name),
                            Body=json.dumps(rec, ensure_ascii=False).encode())

    def _pages(self, **kw):
        token = None
        while True:
            if token:
                kw["ContinuationToken"] = token
            r = self._s3.list_objects_v2(Bucket=self.bucket, **kw)
            yield r
            token = r.get("NextContinuationToken")
            if not token:
                return

    def list_records(self, task_id: str) -> list[dict]:
        """S3 按 key 的字典序返回(记录名以 epoch、时间戳开头)——归约依赖这个顺序,不要打乱。"""
        out = []
        for page in self._pages(Prefix=self._k(task_id, CONST_MANIFEST) + "/"):
            for o in page.get("Contents", []):
                out.append(json.loads(self._s3.get_object(Bucket=self.bucket, Key=o["Key"])["Body"].read()))
        return out

    def list_tasks(self) -> list[str]:
        """janitor 扫过期记录用:列出 dubbing/ 下有 manifest 的 task_id 前缀(一次 list,Delimiter=/)。"""
        out = []
        for page in self._pages(Prefix="dubbing/", Delimiter="/"):
            out += [p["Prefix"].strip("/").split("/")[-1] for p in page.get("CommonPrefixes", [])
                    if not p["Prefix"].startswith("dubbing/_")]      # _janitor/ 这类标记前缀不是任务
        return out

    def put_data(self, task_id: str, key: str, src: Path) -> None:
        self._ready()
        self._s3.upload_file(str(src), self.bucket, self._k(task_id, "data", key))

    def get_data(self, task_id: str, key: str, dst: Path) -> Path:
        dst.parent.mkdir(parents=True, exist_ok=True)
        self._s3.download_file(self.bucket, self._k(task_id, "data", key), str(dst))
        return dst

    def drop_manifest(self, task_id: str) -> None:
        self._drop_prefix(self._k(task_id, CONST_MANIFEST) + "/")

    def put_marker(self, key: str, body: bytes = b"") -> None:
        """弱锁 / 巡检标记:放在 dubbing/ 下、任务之外的前缀(如 _janitor/lock-…);list_tasks 跳过下划线开头的前缀。"""
        self._ready()
        self._s3.put_object(Bucket=self.bucket, Key=self._k(key), Body=body)

    def list_markers(self, prefix: str) -> list[tuple[str, float]]:
        """[(key, 最后修改的 epoch 秒)] 按字典序——同秒写入靠 key 决胜。"""
        r = self._s3.list_objects_v2(Bucket=self.bucket, Prefix=self._k(prefix))
        return [(o["Key"].split("/", 1)[1], o["LastModified"].timestamp()) for o in r.get("Contents", [])]

    def drop_marker(self, key: str) -> None:
        self._s3.delete_object(Bucket=self.bucket, Key=self._k(key))

    def drop_data(self, task_id: str) -> None:
        self._drop_prefix(self._k(task_id, "data") + "/")

    def _drop_prefix(self, prefix: str) -> None:
        for page in self._pages(Prefix=prefix):          # 一页最多 1000 个 key,一个任务的 unit 记录可过千,要翻页
            for o in page.get("Contents", []):
                self._s3.delete_object(Bucket=self.bucket, Key=o["Key"])


_STORE: Store | None = None


def store() -> Store:
    global _STORE
    if _STORE is None:
        _STORE = S3Store(STORAGE.BUCKET)
    return _STORE


@dataclass
class TaskProgress:
    """任务进度
    done_steps示例:
    "chunk": {
              "epoch": 1,
              "kind": "step-done",
              "step": "chunk",
              "ts": 1796821757.628742,
              "outputs": {
                "units.json": "chunk/e001/units.json"
              }
            }

    done_units示例:
    ("synth", 1): {
                  "epoch": 1,
                  "kind": "unit-done",
                  "step": "synth",
                  "ts": 1796821764.858641,
                  "unit": 0,
                  "key": "synth/e001/0000-mp3"
                }
    """

    done_steps: dict[str, dict] = field(default_factory=dict)          # step → 最新的 step-done 记录(含 outputs)
    done_units: dict[tuple[str, int], dict] = field(default_factory=dict)
    terminal: dict | None = None
    meta: dict = field(default_factory=dict)                           # 记录里顺带写的 url / task_kind(审计)/ title(续跑的实例据此把 title 还原到注册表)

    def next_step(self, steps: tuple[str, ...]) -> int:
        for i, s in enumerate(steps):
            if s not in self.done_steps:
                return i
        return len(steps)

    def unit_done(self, step: str, i: int) -> bool:
        return (step, i) in self.done_units

    def counters(self, step: str, units_total: int) -> dict:
        """心跳负载:当前 step + 该 step 已完成单元计数。"""
        return {"step": step, "units_done": sum(1 for (s, _) in self.done_units if s == step), "units_total": units_total}

    @property
    def last_ts(self) -> float:
        """最新一条记录的时间"""
        return max([r["ts"] for r in self.done_steps.values()]
                   + [r["ts"] for r in self.done_units.values()]
                   + ([self.terminal["ts"]] if self.terminal else []), default=0.0)


# ---------- 同步原语 ----------
def _record_sync(backend: Store, task_id: str, epoch: int, kind: str, step: str, **data) -> None:
    backend.put_record(task_id, f"e{epoch:03d}-{kind}-{step}-{time.time_ns()}.json",
                     {"epoch": epoch, "kind": kind, "step": step, "ts": time.time(),
         **{k: v for k, v in data.items() if v is not None}})      # None 不落盘:title 还不知道就别写 null


def _load_task_progress_sync(backend: Store, task_id: str) -> TaskProgress:
    p = TaskProgress()
    for r in backend.list_records(task_id):
        key = (r["epoch"], r["ts"])
        if r["kind"] == "step-done":
            cur = p.done_steps.get(r["step"])
            if cur is None or key > (cur["epoch"], cur["ts"]):
                p.done_steps[r["step"]] = r            # 同 step 多条取 (epoch, ts) 最大:旧实例的晚写被压掉
        elif r["kind"] == "unit-done":
            p.done_units[(r["step"], r["unit"])] = r
        elif r["kind"] == "terminal":
            p.terminal = r
        for k in ("url", "task_kind"):                                 # 任一记录带了就记住;任务形态叫 task_kind,避开记录自己的 kind
            if k in r and k not in p.meta:
                p.meta[k] = r[k]
        if r.get("title"):                                             # 记录按 (epoch, ts) 序,后到的非空 title 覆盖
            p.meta["title"] = r["title"]
    return p


def data_key(step: str, epoch: int, name: str) -> str:
    return f"{step}/e{epoch:03d}/{name}"                 # 不可变:key 带派代次,不同 attempt 不互相覆盖


def write_segs(path: Path, segs: list) -> None:
    """Seg 列表先落 scratch(本地可读),随后 commit_step 上传。"""
    path.write_text(json.dumps([s.model_dump() for s in segs], ensure_ascii=False))


def read_segs(path: Path) -> list:
    from engine.dubbing.types import Seg
    return [Seg(**d) for d in json.loads(path.read_text())]


def write_json(path: Path, obj) -> None:
    """非 Seg 的 step 产物(音频管线的文本列表)先落 scratch,随后 commit_step 上传。"""
    path.write_text(json.dumps(obj, ensure_ascii=False))


def read_json(path: Path):
    return json.loads(path.read_text())


def step_name(kind: str, index: int) -> str:
    """DubbingTask.step_index → 心跳里的 step 名。download / demux 不记记录,但心跳照样要报;
    超过枚举范围(终态)→ "done"。"""
    local = ("download", "demux") if kind == "video" else ("download",)
    if index < len(local):
        return local[index]
    ext = VIDEO_STEPS if kind == "video" else AUDIO_STEPS
    i = index - len(local)
    return ext[i] if i < len(ext) else "done"


# ---------- 异步接口(管线只用这几个) ----------
async def load_task_progress(task_id: str) -> TaskProgress:
    return await asyncio.to_thread(_load_task_progress_sync, store(), task_id)


async def commit_step(task_id: str, epoch: int, step: str, files: dict[str, Path], **extra) -> None:
    """将每个步骤的产物提交到s3"""
    backend = store()
    outputs = {}
    for name, src in files.items():
        key = data_key(step, epoch, name)
        await asyncio.to_thread(backend.put_data, task_id, key, src)
        outputs[name] = key
    await asyncio.to_thread(_record_sync, backend, task_id, epoch, "step-done", step, outputs=outputs, **extra)


async def fetch_output(task_id: str, progress: TaskProgress, step: str, name: str, dst: Path) -> Path:
    """按记录里引用的 key 把上一步产物拉回 scratch(新实例续跑 / 同机重启都走这里)。"""
    key = progress.done_steps[step]["outputs"][name]
    dst.parent.mkdir(parents=True, exist_ok=True)
    return await asyncio.to_thread(store().get_data, task_id, key, dst)


async def put_unit(task_id: str, epoch: int, step: str, i: int, src: Path, name: str) -> str:
    """单元级:先产物后 unit-done 记录。返回 key:调用方据此就地更新 progress,心跳计数立刻对。"""
    backend = store()
    key = data_key(step, epoch, f"{i:04d}-{name}")
    await asyncio.to_thread(backend.put_data, task_id, key, src)
    await asyncio.to_thread(_record_sync, backend, task_id, epoch, "unit-done", step, unit=i, key=key)
    return key


async def fetch_unit(task_id: str, progress: TaskProgress, step: str, i: int, dst: Path) -> Path:
    key = progress.done_units[(step, i)]["key"]
    dst.parent.mkdir(parents=True, exist_ok=True)
    return await asyncio.to_thread(store().get_data, task_id, key, dst)


async def record_terminal(task_id: str, epoch: int, status: str, step: str, error: str | None = None, **extra) -> None:
    """终态记录。extra(如 title=)原样进记录:重启自扫还原只读条目时靠它,地位等同旧 checkpoint.json 的 title。"""
    await asyncio.to_thread(_record_sync, store(), task_id, epoch, "terminal", step, status=status, error=error, **extra)


async def drop_intermediates(task_id: str) -> None:
    """终态后立刻删中间产物;manifest 留到 TTL(终态记录要给"回调丢失 → 重派"短路用)。"""
    await asyncio.to_thread(store().drop_data, task_id)


async def drop_task(task_id: str) -> None:
    """TTL 到期(janitor):manifest + 中间产物一起删;成品 dubbing/{task_id}/*.mp4|mp3|srt 不在这两个前缀下,不受影响。"""
    backend = store()
    await asyncio.to_thread(backend.drop_manifest, task_id)
    await asyncio.to_thread(backend.drop_data, task_id)

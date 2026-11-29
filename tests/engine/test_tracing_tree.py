"""服务端视角的树形测试(P13-D4 步骤 8 / 规则 4):@observe() 嵌套调用自动挂父节点,从接收端验证。

子进程:本地 HTTP 接收端 → LANGFUSE_* 指向它 → init → 按"根 / stage / generation"的嵌套结构跑
"成功任务 / 失败任务 / 续跑 / 无活动任务" → shutdown。
主进程:接收端收 OTLP protobuf,解码成 span 列表后断言:
  - 所有 stage 直接挂在根下(不是串成链);generation 挂在当前 stage 下
  - 失败时根为 ERROR;stage 的 WARNING 落对位置
  - 续跑:同一 trace_id 出现第二个根(input.resumed = true),续跑起点 stage 带 resumed
  - 没有活动任务的 generation 不产生 observation
  - score 走批量接口,请求体是数组,traceId 正确

跑法(仓库根目录):uv run pytest tests/engine/test_tracing_tree.py -v
"""
import gzip
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from opentelemetry.proto.trace.v1.trace_pb2 import TracesData   # opentelemetry-proto 随 SDK 已装

REPO = Path(__file__).resolve().parents[2]
T1, T2 = "a" * 32, "b" * 32

_SCRIPT = r'''
import asyncio
from engine.telemetry import tracing as shim

T1, T2 = "a" * 32, "b" * 32


@shim.traced_generation("asr.seg")
async def asr_seg(i):
    lf = shim.get_client()
    lf.update_current_generation(name=f"asr.seg#{i}", model="whisper", input={"start_s": 0, "end_s": 5})
    lf.update_current_generation(output={"text": ""}, metadata={"attempts": 1})
    return i


@shim.traced_generation("llm.chat")
async def llm_batch(n):
    lf = shim.get_client()
    lf.update_current_generation(name=f"llm.translate.batch#{n}", model="qwen",
                                 input=[{"role": "user", "content": "x"}],
                                 model_parameters={"temperature": 0.1}, metadata={"segs": 3})
    lf.update_current_generation(output="y", usage_details={"input": 3, "output": 2, "total": 5},
                                 metadata={"attempts": 1})


@shim.observe(name="stage.download", as_type="span", capture_input=False, capture_output=False)
async def stage_download():
    shim.get_client().update_current_span(metadata={"src_bytes": 100})


@shim.observe(name="stage.transcribe", as_type="span", capture_input=False, capture_output=False)
async def stage_transcribe():
    lf = shim.get_client()
    lf.update_current_span(metadata={"path": "vad", "segments": 2, "asr_failed": 0, "asr_empty_ok": 1})
    await asr_seg(0)
    lf.update_current_span(level="WARNING", status_message="1 segment(s) returned empty text")


@shim.observe(name="stage.translate", as_type="span", capture_input=False, capture_output=False)
async def stage_translate(resumed=False):
    await llm_batch(1)
    if resumed:
        shim.get_client().update_current_span(metadata={"resumed": True})


@shim.observe(name="dubbing.video", as_type="chain", capture_input=False, capture_output=False)
async def video_root(task_id, stages, fail=False):
    lf = shim.get_client()
    lf.update_current_span(input={"start_stage": stages[0], "resumed": "download" not in stages})
    for s in stages:
        if s == "download":
            await stage_download()
        elif s == "transcribe":
            await stage_transcribe()
        elif s == "translate":
            await stage_translate(resumed="download" not in stages)
    lf.update_current_span(output={"status": "FAILED" if fail else "COMPLETED", "error": "boom" if fail else None},
                           level="ERROR" if fail else None, status_message="boom" if fail else None,
                           metadata={"title": "hello"})
    lf.create_score(name="l1_window_fit_ratio", value=0.6, trace_id=task_id, data_type="NUMERIC")


async def run(task_id, stages, fail=False):
    shim.active_task.set(task_id)
    try:
        with shim.propagate_attributes(session_id=task_id, tags=["video"], trace_name="dubbing.video"):
            await video_root(task_id, stages, fail=fail, langfuse_trace_id=task_id)
    finally:
        shim.active_task.set(None)


async def main():
    await shim.init()
    await asr_seg(99)                                             # 没有活动任务 → 惰性,接收端收不到
    await run(T1, ("download", "transcribe", "translate"))        # 成功
    await run(T2, ("download", "transcribe", "translate"), fail=True)
    await run(T1, ("translate",))                                 # 续跑:同 trace 第二个根
    await asyncio.sleep(0.3)
    await shim.shutdown()

asyncio.run(main())
print("OK")
'''


# ---------------------------------------------------------------- 接收端 + 解码


def _attr_value(v):
    kind = v.WhichOneof("value")
    if kind == "array_value":
        return [_attr_value(x) for x in v.array_value.values]
    return getattr(v, kind) if kind else None


def decode_spans(body: bytes) -> list[dict]:
    td = TracesData()
    td.ParseFromString(body)
    out = []
    for rs in td.resource_spans:
        for ss in rs.scope_spans:
            for s in ss.spans:
                out.append({
                    "trace_id": s.trace_id.hex(),
                    "span_id": s.span_id.hex(),
                    "parent_span_id": s.parent_span_id.hex(),
                    "name": s.name,
                    "attrs": {kv.key: _attr_value(kv.value) for kv in s.attributes},
                })
    return out


class Receiver(BaseHTTPRequestHandler):
    spans: list[dict] = []
    scores: list[dict] = []

    def log_message(self, *a):  # 静音
        pass

    def _reply(self, code: int, body: bytes = b""):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/public/projects":
            # 响应要完整结构(id / name / organization / metadata),SDK 用 pydantic 解析
            self._reply(200, json.dumps({"data": [{
                "id": "proj-test", "name": "auris-test",
                "organization": {"id": "org-test", "name": "org"},
                "metadata": {}}]}).encode())
        else:
            self._reply(404)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/api/public/otel/v1/traces":
            if self.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            Receiver.spans.extend(decode_spans(raw))
            self._reply(200)                                 # OTLP:200 空体即成功
        else:                                               # /api/public/scores 等批量接口:JSON 数组
            data = json.loads(raw) if raw else []
            Receiver.scores.extend(data if isinstance(data, list) else [data])
            self._reply(200, b'{"message":"Accepted"}')


def _run_child(port: int) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("LANGFUSE_")}
    env.update({
        "PYTHON_DOTENV_DISABLED": "1",
        "LANGFUSE_PUBLIC_KEY": "pk-lf-test",
        "LANGFUSE_SECRET_KEY": "sk-lf-test",
        "LANGFUSE_BASE_URL": f"http://127.0.0.1:{port}",
        "LANGFUSE_TRACING_ENVIRONMENT": "test",
        "LANGFUSE_OTEL_COMPRESSION": "none",
        "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
    })
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(k, None)
    r = subprocess.run([sys.executable, "-c", _SCRIPT], cwd=REPO, env=env,
                       capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}"
    assert "OK" in r.stdout


def test_tree_shape():
    Receiver.spans, Receiver.scores = [], []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        _run_child(srv.server_address[1])
    finally:
        srv.shutdown()

    spans = Receiver.spans

    def by(name, tid=None):
        return [s for s in spans if s["name"] == name and (tid is None or s["trace_id"] == tid)]

    def attrs(s):
        return s["attrs"]

    def meta(s):
        # SDK 把 metadata 摊平成逐键属性 langfuse.observation.metadata.<key>,值一律 JSON 编码
        p = "langfuse.observation.metadata."
        return {k[len(p):]: json.loads(v) for k, v in attrs(s).items() if k.startswith(p)}

    def inout(s, k):
        return json.loads(attrs(s).get(f"langfuse.observation.{k}", "null"))

    # 没有活动任务的 generation 不产生 observation
    assert by("asr.seg#99") == []

    # 根:as_root 不能用(每个 trace_context 建的观测都带),真正的根看 is_app_root
    roots = [s for s in spans if attrs(s).get("langfuse.internal.is_app_root")]
    assert len(roots) == 3, roots
    r1 = [r for r in roots if r["trace_id"] == T1 and not inout(r, "input")["resumed"]][0]
    r2 = [r for r in roots if r["trace_id"] == T2][0]
    r3 = [r for r in roots if r["trace_id"] == T1 and inout(r, "input")["resumed"]][0]

    # 任务 1:所有 stage 直接挂在根下(不是串成链);generation 挂在当前 stage 下
    children = {s["name"] for s in spans if s["trace_id"] == T1 and s["parent_span_id"] == r1["span_id"]}
    assert children == {"stage.download", "stage.transcribe", "stage.translate"}, children
    dl, tr_, tl = by("stage.download", T1)[0], by("stage.transcribe", T1)[0], by("stage.translate", T1)[0]
    assert meta(dl) == {"src_bytes": 100}
    assert attrs(tr_)["langfuse.observation.level"] == "WARNING"
    assert "empty text" in attrs(tr_)["langfuse.observation.status_message"]
    assert meta(tr_) == {"path": "vad", "segments": 2, "asr_failed": 0, "asr_empty_ok": 1}
    g = by("asr.seg#0")[0]
    assert g["trace_id"] == T1 and g["parent_span_id"] == tr_["span_id"]
    assert inout(g, "output") == {"text": ""} and meta(g) == {"attempts": 1}
    g = by("llm.translate.batch#1")[0]
    assert g["trace_id"] == T1 and g["parent_span_id"] == tl["span_id"]
    assert attrs(g)["langfuse.observation.type"] == "generation"
    assert json.loads(attrs(g)["langfuse.observation.usage_details"]) == {"input": 3, "output": 2, "total": 5}
    assert meta(g) == {"segs": 3, "attempts": 1}
    assert attrs(r1)["session.id"] == T1                 # session_id = task_id
    assert meta(r1) == {"title": "hello"}
    assert inout(r1, "output") == {"status": "COMPLETED", "error": None}
    assert "langfuse.observation.level" not in attrs(r1)

    # 任务 2:根 ERROR + 原文
    assert attrs(r2)["langfuse.observation.level"] == "ERROR"
    assert attrs(r2)["langfuse.observation.status_message"] == "boom"
    assert inout(r2, "output")["status"] == "FAILED"

    # 续跑:同 trace 第二个根;起点 stage 带 resumed
    assert r3["span_id"] != r1["span_id"]
    assert inout(r3, "input") == {"start_stage": "translate", "resumed": True}
    assert {s["name"] for s in spans if s["trace_id"] == T1 and s["parent_span_id"] == r3["span_id"]} == {"stage.translate"}
    assert meta(by("stage.translate", T1)[1])["resumed"] is True

    # score:批量接口,数组体,traceId 正确
    assert any(s.get("traceId") in (T1, T2) and s.get("name") == "l1_window_fit_ratio"
               and s.get("dataType") == "NUMERIC" and abs(float(s.get("value")) - 0.6) < 1e-9
               for s in Receiver.scores), Receiver.scores

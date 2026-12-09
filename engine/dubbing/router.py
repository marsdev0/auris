import re

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from engine.dubbing import instance, tasks
from engine.config import DUB
from engine.dubbing.tasks import DubStatus
from engine.dubbing.types import DispatchReq

router = APIRouter(prefix="/v1/dubbing", tags=["dubbing"])

_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


@router.get("/task/{task_id}")
async def get_task(task_id: str):
    t = tasks.get_task(task_id)
    if t is None:
        raise HTTPException(404, "task not found")
    return {"code": 0, "message": "success", "data": t.to_public()}


@router.get("/task/{task_id}/asset")
async def asset(task_id: str, request: Request, kind: str = "audio"):
    """Artifact delivery: kind=audio (narration.mp3) | video (output.mp4) | srt (dub.srt)."""
    from pathlib import Path
    t = tasks.get_task(task_id)
    if t is None or t.status != DubStatus.COMPLETED:
        raise HTTPException(404, "asset not found")
    if kind == "srt":
        p = Path(t.video_path).parent / "dub.srt" if t.video_path else None
    else:
        attr = {"audio": "audio_path", "video": "video_path"}.get(kind)
        p = Path(getattr(t, attr)) if attr and getattr(t, attr) else None
    if p is None or not p.exists():
        raise HTTPException(404, "asset not found")

    media = {"audio": "audio/mpeg", "video": "video/mp4", "srt": "application/x-subrip"}[kind]
    size = p.stat().st_size
    headers = {"accept-ranges": "bytes"}
    rng = request.headers.get("range")
    if rng and (m := _RANGE.match(rng.strip())):
        start_s, end_s = m.group(1), m.group(2)
        if start_s:  # "a-b" / "a-"
            start, end = int(start_s), int(end_s) if end_s else size - 1
        else:  # "-n": last n bytes
            start, end = max(size - int(end_s), 0), size - 1
        end = min(end, size - 1)
        if start > end or start >= size:
            return Response(status_code=416, headers={"content-range": f"bytes */{size}"})
        with open(p, "rb") as f:
            f.seek(start)
            data = f.read(end - start + 1)
        headers["content-range"] = f"bytes {start}-{end}/{size}"
        headers["content-length"] = str(len(data))
        return Response(data, status_code=206, media_type=media, headers=headers)

    with open(p, "rb") as f:
        data = f.read()
    headers["content-length"] = str(len(data))
    return Response(data, media_type=media, headers=headers)


@router.post("/task/dispatch")
async def dispatch(req: DispatchReq):
    running = tasks.running_count()
    if running >= DUB.MAX_CONCURRENT_TASKS:
        return JSONResponse(status_code=503,
                            content={"code": 1, "message": "busy", "data": {"running": running, "capacity": DUB.MAX_CONCURRENT_TASKS}})
    try:
        tasks.accept(req.task_id, req.url, req.kind, req.epoch, req.byok, req.callback_url)
    except tasks.BusyError:  # 路由层判过一次仍可能满(两次派单之间):准入最终权威在 accept
        return JSONResponse(status_code=503, content={"code": 1, "message": "busy", "data": None})
    except ValueError as e:  # 比在跑的派代次还老:这份派单属于被换掉的那一代,控制面该放弃它的响应
        raise HTTPException(409, str(e))
    return {
        "code": 0,
        "message": "success",
        "data": {
            "task_id": req.task_id,
            "epoch": req.epoch
        }
    }


@router.get("/instance")
async def instance_info():
    """控制面选实例的依据:容量 / 在跑 / 空槽。不鉴权——不含用户数据,注册 / 心跳已经把它报过一遍。"""
    return {"code": 0, "message": "success", "data": instance.public_info()}

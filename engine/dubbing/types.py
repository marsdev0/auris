from enum import IntEnum

from pydantic import BaseModel

from engine.byok.schemas import ByokContext


class Step(IntEnum):
    DOWNLOAD = 0
    TRANSCRIBE = 1
    TRANSLATE = 2
    CHUNK = 3
    SYNTH = 4
    CONCAT = 5


class VStep(IntEnum):
    """Video pipeline"""
    DOWNLOAD = 0  # download source video
    DEMUX = 1  # demux audio/video tracks, extract audio track from src.mp4
    TRANSCRIBE = 2  # transcribe, audio into ASR, English segments with sentence-level timestamps out
    TRANSLATE = 3  # translate, batch translation with per-segment window constraint
    RESPLIT = 4  # target-language re-split + window re-assignment, over-window translations split by sentence, sub-windows by char proportion
    SYNTH = 5  # synthesize, TTS at native speed per unit into Chinese speech
    ALIGN = 6  # duration alignment
    MUX = 7  # mux, Chinese audio track merged with original video track

class Seg(BaseModel):
    """Segment with a time window"""
    text: str
    start: float
    end: float

class DubStatus(IntEnum):
    INIT = 0
    RUNNING = 1
    COMPLETED = 2
    FAILED = 3



class DubbingTask(BaseModel):
    task_id: str
    status: DubStatus = DubStatus.INIT
    step_total: int = len(Step)
    step_index: int = 0
    url: str | None = None
    title: str | None = None
    audio_path: str | None = None
    audio_bytes: int | None = None
    video_path: str | None = None
    kind: str = "audio"  # audio or video
    created_at: float
    updated_at: float
    error: str | None = None
    callback_url: str | None = None
    epoch: int = 1  # 派代次(fencing token):控制面派单时下发,回调 / 心跳原样带回
    units_total: int = 0  # 当前单元级 step(synth)的单元总数,心跳负载用

    def to_public(self) -> dict:
        return self.model_dump(exclude={"audio_path", "video_path", "url", "callback_url"})


class DispatchReq(BaseModel):
    task_id: str
    url: str
    kind: str = ""
    epoch: int = 1
    byok: ByokContext | None = None
    callback_url: str | None = None
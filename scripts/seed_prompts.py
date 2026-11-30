from dotenv import load_dotenv

load_dotenv()  # 与 engine/config 同源:.env 只喂 engine 侧

from langfuse import get_client

import engine.dubbing.translate as tr
from engine.dubbing.prompts import (
    PROMPT_AUDIO_BATCH, PROMPT_SINGLE, PROMPT_VIDEO_BATCH, PRODUCTION,
)

SEEDS = [
    (PROMPT_AUDIO_BATCH, tr._SYSTEM_PROMPT, {"temperature": 0.1, "json_mode": True}),
    (PROMPT_SINGLE, tr._SINGLE_SYSTEM_PROMPT, {"temperature": 0.1}),
    (PROMPT_VIDEO_BATCH, tr._SYSTEM_PROMPT_SEG, {"temperature": 0.1, "json_mode": True}),
]


def main() -> None:
    lf = get_client()
    for name, text, cfg in SEEDS:
        assert "{{" not in text, f"{name}: 含 {{{{,会被 Langfuse 当变量"
        try:
            # cache_ttl_seconds=0：seed必须看服务端真值
            cur = lf.get_prompt(name, label="latest", cache_ttl_seconds=0)
        except Exception:
            cur = None
        if cur is not None and cur.prompt == text:
            if PRODUCTION not in (cur.labels or []):
                lf.update_prompt(name=name, version=cur.version, new_labels=[PRODUCTION])
                print(f"{name}: v{cur.version} 内容相同,补 {PRODUCTION} 标签")
            else:
                print(f"{name}: v{cur.version} 已是 {PRODUCTION},跳过")
            continue
        p = lf.create_prompt(name=name, prompt=text, labels=[PRODUCTION], type="text", config=cfg,
                             commit_message="baseline from code")
        print(f"{name}: 创建 v{p.version} + {PRODUCTION}")


if __name__ == "__main__":
    main()

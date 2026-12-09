// Copyright (c) 2026 marsdev0
// Licensed under the MIT License. See the LICENSE file for details.
package com.mars.auris.ai.dubbing.entity;

import com.baomidou.mybatisplus.annotation.IdType;
import com.baomidou.mybatisplus.annotation.TableId;
import com.baomidou.mybatisplus.annotation.TableName;
import lombok.Data;

import java.time.LocalDateTime;

/** Dubbing task (D6): audio/video dual-form; MySQL is the authoritative task state (engine is an execution detail). */
@Data
@TableName("dubbing_task")
public class DubbingTaskDO {

    /** Snowflake ID (external taskId) */
    @TableId(type = IdType.ASSIGN_ID)
    private Long id;

    /**
     * BYOK config snapshot: per-domain config_id/provider/model JSON, no api_key.
     * Answers "which config did this run use" after the user edits/deletes configs.
     */
    private String configSnapshot;

    /** Submitting user, data isolation key */
    private Long userId;

    /** Engine task ID (uuid hex), for tracing */
    private String engineTaskId;

    /** Source URL */
    private String url;

    /** md5 hex of the source url, idempotency dedup key (uk_user_url_hash) */
    private String urlHash;

    /** Display name (backfilled after download completes) */
    private String title;

    /** audio|video (D5 dual-form), see DubbingKind enum */
    private String kind;

    /** 0-init 1-running 2-completed 3-failed, see DubbingTaskStatus enum */
    private Integer status;

    /** Current step (0-based) */
    private Integer stepIndex;

    /** Step total (audio 6 / video 8, calibrated from the engine response on first poll) */
    private Integer stepTotal;

    /** Artifact size (filled on completion; mp4 size for video tasks) */
    private Long audioBytes;

    /** Failure reason (truncated if long) */
    private String errorMsg;

    private LocalDateTime createdAt;

    private LocalDateTime updatedAt;

    private String callbackToken;
    // ---- P13-D2 multi-instance scheduling ----
    /** Engine instance holding this task (engine_instance.id); null = not dispatched / released */
    private String engineInstanceId;
    /** Dispatch generation = fencing token: +1 on every claim; engine echoes it on heartbeat / callback */
    private Integer leaseEpoch;
    /** Lease expiry (UTC). Heartbeat renews; expired rows are reclaimed to INIT by LeaseScanner */
    private LocalDateTime leaseExpiresAt;
    /** Dispatches that actually left the building; >= max_attempt with the lease expired again -> FAILED */
    private Integer attempt;
    /** Last heartbeat / event (observability) */
    private LocalDateTime lastEventAt;
    /** Heartbeat payload {"step":..,"units_done":..,"units_total":..} */
    private String progress;
}

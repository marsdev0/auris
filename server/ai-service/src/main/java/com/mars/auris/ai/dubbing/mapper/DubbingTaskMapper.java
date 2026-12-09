// Copyright (c) 2026 marsdev0
// Licensed under the MIT License. See the LICENSE file for details.
package com.mars.auris.ai.dubbing.mapper;

import com.baomidou.mybatisplus.core.mapper.BaseMapper;
import com.mars.auris.ai.dubbing.entity.DubbingTaskDO;
import org.apache.ibatis.annotations.Mapper;
import org.apache.ibatis.annotations.Param;
import org.apache.ibatis.annotations.Select;
import org.apache.ibatis.annotations.Update;

import java.time.LocalDateTime;
import java.util.List;

@Mapper
public interface DubbingTaskMapper extends BaseMapper<DubbingTaskDO> {

    @Select("SELECT id FROM dubbing_task WHERE status = 0 AND attempt < #{maxAttempt} ORDER BY id LIMIT #{limit}")
    List<Long> selectInitIds(@Param("limit") int limit, @Param("maxAttempt") int maxAttempt);

    /**
     * Claim for dispatch (row-level CAS): INIT -> RUNNING, allocate the next epoch, start the lease. 1 = won.
     */
    @Update("UPDATE dubbing_task SET status = 1, lease_epoch = lease_epoch + 1, lease_expires_at = #{leaseUntil}, "
            + "updated_at = #{now} WHERE id = #{id} AND status = 0")
    int claimDispatch(@Param("id") Long id, @Param("leaseUntil") LocalDateTime leaseUntil, @Param("now") LocalDateTime now);

    @Select("SELECT lease_epoch FROM dubbing_task WHERE id = #{id} AND status = 1")
    Integer leaseEpochOf(@Param("id") Long id);

    @Update("UPDATE dubbing_task SET status = 0, lease_expires_at = NULL WHERE id = #{id} AND status = 1 AND lease_epoch = #{epoch}")
    int releaseToInit(@Param("id") Long id, @Param("epoch") int epoch);

    @Update("UPDATE dubbing_task SET engine_instance_id = #{instanceId}, attempt = attempt + 1 WHERE id = #{id} AND status = 1 AND lease_epoch = #{epoch}")
    int markDispatched(@Param("id") Long id, @Param("instanceId") String instanceId, @Param("epoch") int epoch);

    // ---------- 步骤 5:租约(原语备好,LeaseScanner / onEngineHeartbeat 是你写的地方) ----------

    /**
     * Heartbeat renewal. Fence in WHERE: a beaten generation (epoch already bumped) matches 0 rows -> 409.
     */
    @Update("UPDATE dubbing_task SET lease_expires_at = #{until}, last_event_at = #{now}, progress = #{progress}, "
            + "updated_at = #{now} WHERE id = #{id} AND status = 1 AND lease_epoch = #{epoch}")
    int renewLease(@Param("id") Long id, @Param("epoch") int epoch, @Param("until") LocalDateTime until,
                   @Param("now") LocalDateTime now, @Param("progress") String progress);

    /**
     * Dead holder: RUNNING rows whose lease lapsed go back to INIT; DispatchRetryLoop re-dispatches (epoch +1).
     */
    @Update("UPDATE dubbing_task SET status = 0, lease_expires_at = NULL WHERE status = 1 AND lease_expires_at < #{now}")
    int reclaimExpiredLeases(@Param("now") LocalDateTime now);

    /**
     * INIT rows that already used every attempt.
     */
    @Update("UPDATE dubbing_task SET status = 3, error_msg = 'redispatch limit', updated_at = #{now} "
            + "WHERE status = 0 AND attempt >= #{max}")
    int failExhausted(@Param("max") int max, @Param("now") LocalDateTime now);

    // ---------- 步骤 6:回写(推 = 回调,拉 = 轮询):定向 UPDATE,终态守卫 + epoch fence 都在 WHERE 里 ----------

    @Update("UPDATE dubbing_task SET status = 2, title = COALESCE(#{title}, title), "
            + "audio_bytes = COALESCE(#{audioBytes}, audio_bytes), step_index = step_total, lease_expires_at = NULL, "
            + "updated_at = #{now} WHERE id = #{id} AND status NOT IN (2, 3) AND lease_epoch = #{epoch}")
    int markCompleted(@Param("id") Long id, @Param("epoch") int epoch, @Param("title") String title,
                      @Param("audioBytes") Long audioBytes, @Param("now") LocalDateTime now);

    @Update("UPDATE dubbing_task SET status = 3, error_msg = #{error}, lease_expires_at = NULL, updated_at = #{now} "
            + "WHERE id = #{id} AND status NOT IN (2, 3) AND lease_epoch = #{epoch}")
    int markFailed(@Param("id") Long id, @Param("epoch") int epoch, @Param("error") String error,
                   @Param("now") LocalDateTime now);

    /**
     * step_index 只升不降在 SQL 里保证(GREATEST):两个写者并发时读-改-写的守卫会被绕过。
     */
    @Update("UPDATE dubbing_task SET status = 1, step_index = GREATEST(step_index, #{step}), "
            + "step_total = COALESCE(#{stepTotal}, step_total), title = COALESCE(title, #{title}), "
            + "kind = COALESCE(#{kind}, kind), last_event_at = #{now}, updated_at = #{now} "
            + "WHERE id = #{id} AND status NOT IN (2, 3) AND lease_epoch = #{epoch}")
    int advanceProgress(@Param("id") Long id, @Param("epoch") int epoch, @Param("step") int step,
                        @Param("stepTotal") Integer stepTotal, @Param("title") String title,
                        @Param("kind") String kind, @Param("now") LocalDateTime now);
}

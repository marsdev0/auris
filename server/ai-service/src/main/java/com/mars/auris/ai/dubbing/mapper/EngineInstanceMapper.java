package com.mars.auris.ai.dubbing.mapper;

import com.baomidou.mybatisplus.core.mapper.BaseMapper;
import com.mars.auris.ai.dubbing.entity.EngineInstanceDO;
import org.apache.ibatis.annotations.Mapper;
import org.apache.ibatis.annotations.Param;
import org.apache.ibatis.annotations.Update;

import java.time.LocalDateTime;

/**
 * @author geyan
 * @date 2026/12/6
 */
@Mapper
public interface EngineInstanceMapper extends BaseMapper<EngineInstanceDO> {

    @Update("UPDATE engine_instance SET slots_free = slots_free - 1 WHERE id = #{id} AND slots_free > 0")
    int decSlots(@Param("id") String id);

    @Update("UPDATE engine_instance SET slots_free = slots_free + 1 WHERE id = #{id}")
    int incSlots(@Param("id") String id);

    @Update("UPDATE engine_instance SET slots_free = #{slotsFree}, heartbeat_at = #{heartbeatAt} WHERE id = #{id}")
    int updateHeartbeat(@Param("id") String id,
                        @Param("slotsFree") int slotsFree,
                        @Param("heartbeatAt") LocalDateTime heartbeatAt);
}

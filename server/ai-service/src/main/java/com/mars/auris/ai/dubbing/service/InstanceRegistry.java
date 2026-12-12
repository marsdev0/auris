package com.mars.auris.ai.dubbing.service;

import com.baomidou.mybatisplus.core.toolkit.Wrappers;
import com.mars.auris.ai.dubbing.config.DubbingProperties;
import com.mars.auris.ai.dubbing.entity.EngineInstanceDO;
import com.mars.auris.ai.dubbing.mapper.EngineInstanceMapper;
import lombok.extern.slf4j.Slf4j;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.stereotype.Service;

import java.time.LocalDateTime;
import java.time.ZoneOffset;

/**
 * @author geyan
 * @date 2026/12/6
 */
@Slf4j
@Service
public class InstanceRegistry {

    @Autowired
    private EngineInstanceMapper mapper;

    @Autowired
    private DubbingProperties props;


    public void register(EngineInstanceDO req) {
        EngineInstanceDO row = mapper.selectById(req.getInstanceId());
        if (row == null) {
            if (req.getSlotsFree() == null) {
                req.setSlotsFree(req.getCapacity());   // 表默认 0:不补的话第一次心跳之前这个实例不可派
            }
            req.setHeartbeatAt(nowUtc());
            mapper.insert(req);
            return;
        }
        row.setHost(req.getHost());
        row.setPort(req.getPort());
        row.setCapacity(req.getCapacity());
        row.setVersion(req.getVersion());
        row.setHeartbeatAt(nowUtc());
        if ("STALE".equals(row.getStatus())) {
            row.setStatus("NORMAL");
        }
        mapper.updateById(row);
    }

    public boolean heartbeat(String id, int running, int slotsFree) {  // 返回 false = 不认识的实例(engine 应重注册)
        EngineInstanceDO row = mapper.selectById(id);
        if (row == null) return false;
        mapper.update(null, Wrappers.<EngineInstanceDO>lambdaUpdate()
                .eq(EngineInstanceDO::getInstanceId, id)
                .set(EngineInstanceDO::getSlotsFree, slotsFree)
                .set(EngineInstanceDO::getHeartbeatAt, nowUtc()));
        return true;
    }

    public EngineInstanceDO pick() {
        // TODO 后续可以添加其他策略
        return mapper.selectOne(Wrappers.<EngineInstanceDO>lambdaQuery()
                .eq(EngineInstanceDO::getStatus, "NORMAL")
                .gt(EngineInstanceDO::getHeartbeatAt, nowUtc().minusSeconds(props.getLeaseTtlS()))
                .gt(EngineInstanceDO::getSlotsFree, 0)
                .orderByDesc(EngineInstanceDO::getSlotsFree)
                .last("LIMIT 1"));
    }

    public boolean decSlots(String instanceId) {
        return mapper.decSlots(instanceId) == 1;   // false = 刚被别人填满(乐观扣槽,引擎的 503 是最终权威)
    }

    public void incSlots(String instanceId) {
        mapper.incSlots(instanceId);
    }

    public EngineInstanceDO find(String instanceId) {
        return mapper.selectById(instanceId);
    }

    /** 隔离:pick 不再选它,在途任务照跑(验收场景 6)。心跳照常,所以不会被判 STALE。 */
    public void isolate(String instanceId) {
        setStatus(instanceId, "ISOLATED");
    }

    public void restore(String instanceId) {
        setStatus(instanceId, "NORMAL");
    }

    private void setStatus(String instanceId, String status) {
        mapper.update(null, Wrappers.<EngineInstanceDO>lambdaUpdate()
                .eq(EngineInstanceDO::getInstanceId, instanceId)
                .set(EngineInstanceDO::getStatus, status)
                .set(EngineInstanceDO::getHeartbeatAt, nowUtc()));
    }

    private static LocalDateTime nowUtc() {
        return LocalDateTime.now(ZoneOffset.UTC);   // 不依赖 JVM 默认时区:显式写明,和 dubbing_task 上的时间同一口径
    }
}

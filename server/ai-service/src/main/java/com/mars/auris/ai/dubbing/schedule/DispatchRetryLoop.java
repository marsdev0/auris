package com.mars.auris.ai.dubbing.schedule;

import com.mars.auris.ai.dubbing.config.DubbingProperties;
import com.mars.auris.ai.dubbing.entity.EngineInstanceDO;
import com.mars.auris.ai.dubbing.mapper.DubbingTaskMapper;
import com.mars.auris.ai.dubbing.service.DubbingService;
import com.mars.auris.ai.dubbing.service.InstanceRegistry;
import lombok.extern.slf4j.Slf4j;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Service;

import java.time.LocalDateTime;
import java.time.ZoneOffset;
import java.util.List;

/**
 * @author geyan
 * @date 2026/12/6
 */
@Slf4j
@Service
public class DispatchRetryLoop {

    @Autowired
    private DubbingTaskMapper mapper;
    @Autowired
    private InstanceRegistry registry;
    @Autowired
    private DubbingService dubbingService;
    @Autowired
    private DubbingProperties props;


    // 2 s 一轮:提交后两秒内派出。30 s 一轮会让每个新任务白等半分钟(idx_status_lease 上的查询很便宜)
    @Scheduled(fixedDelayString = "${dubbing.dispatch-interval-ms:2000}")
    public void dispatchPending() {
        List<Long> ids = mapper.selectInitIds(50, props.getMaxAttempt());
        for (Long id : ids) {
            EngineInstanceDO inst = registry.pick();
            if (inst == null) {
                return;
            }
            LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC);
            if (mapper.claimDispatch(id, now.plusSeconds(props.getLeaseTtlS()), now) != 1) {
                log.info("claim: 0 rows, task {} already taken by another ai instance", id);
                continue;
            }
            int epoch = mapper.leaseEpochOf(id);
            if (!registry.decSlots(inst.getInstanceId())) {              // 刚被别的派单填满:放回 INIT,下轮换家
                mapper.releaseToInit(id, epoch);
                continue;
            }
            if (!dubbingService.dispatch(inst, id, epoch)) {
                mapper.releaseToInit(id, epoch);
                continue;
            }
            mapper.markDispatched(id, inst.getInstanceId(), epoch);
        }
    }
}

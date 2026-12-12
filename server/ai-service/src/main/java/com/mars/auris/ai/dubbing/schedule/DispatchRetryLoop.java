package com.mars.auris.ai.dubbing.schedule;

import com.mars.auris.ai.dubbing.config.DubbingProperties;
import com.mars.auris.ai.dubbing.entity.EngineInstanceDO;
import com.mars.auris.ai.dubbing.mapper.DubbingTaskMapper;
import com.mars.auris.ai.dubbing.service.DubbingService;
import com.mars.auris.ai.dubbing.service.InstanceRegistry;
import lombok.extern.slf4j.Slf4j;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Qualifier;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Service;

import java.time.LocalDateTime;
import java.time.ZoneOffset;
import java.util.List;
import java.util.concurrent.Executor;
import java.util.concurrent.RejectedExecutionException;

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
    @Autowired
    @Qualifier("dubbingDispatchExecutor")
    private Executor dispatchExecutor;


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
            Integer epoch = mapper.leaseEpochOf(id);
            if (epoch == null) {
                continue;
            }
            if (!registry.decSlots(inst.getInstanceId())) {
                mapper.releaseToInit(id, epoch);
                continue;
            }
            try {
                dispatchExecutor.execute(() -> doDispatch(inst, id, epoch));
            } catch (RejectedExecutionException e) {
                log.warn("dispatch executor saturated, requeue task {} and stop current round", id);
                mapper.releaseToInit(id, epoch);
                registry.incSlots(inst.getInstanceId());
                return;
            }
        }
    }

    private void doDispatch(EngineInstanceDO inst, Long id, int epoch) {
        try {
            if (!dubbingService.dispatch(inst, id, epoch)) {
                mapper.releaseToInit(id, epoch);
                registry.incSlots(inst.getInstanceId());
                return;
            }
            mapper.markDispatched(id, inst.getInstanceId(), epoch);
        } catch (Exception t) {
            log.error("dispatch task {} to {} unexpected error", id, inst.getInstanceId(), t);
            mapper.releaseToInit(id, epoch);
            registry.incSlots(inst.getInstanceId());
        }
    }
}

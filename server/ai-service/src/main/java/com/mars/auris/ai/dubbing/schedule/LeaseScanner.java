package com.mars.auris.ai.dubbing.schedule;

import com.mars.auris.ai.dubbing.config.DubbingProperties;
import com.mars.auris.ai.dubbing.mapper.DubbingTaskMapper;
import lombok.extern.slf4j.Slf4j;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Service;

import java.time.LocalDateTime;
import java.time.ZoneOffset;

/**
 * 租约到期扫描
 *
 * @author geyan
 * @date 2026/12/6
 */
@Slf4j
@Service
public class LeaseScanner {

    @Autowired
    private DubbingTaskMapper mapper;

    @Autowired
    private DubbingProperties props;

    @Scheduled(fixedDelayString = "${dubbing.lease-scan-interval-ms:10000}")
    public void scan() {
        LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC);
        // 状态是running的任务，已经过期，则将状态改成init
        int reclaimed = mapper.reclaimExpiredLeases(now);
        int failed = mapper.failExhausted(props.getMaxAttempt(), now);
        if (reclaimed + failed > 0) {
            log.info("lease scanner: reclaimed={} failed={}", reclaimed, failed);
        }
    }
}

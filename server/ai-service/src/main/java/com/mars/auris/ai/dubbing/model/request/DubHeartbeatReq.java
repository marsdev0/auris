package com.mars.auris.ai.dubbing.model.request;

import com.fasterxml.jackson.databind.PropertyNamingStrategies;
import com.fasterxml.jackson.databind.annotation.JsonNaming;
import lombok.Data;

/**
 * engine POST /internal/dubbing/heartbeat 的负载(任务心跳,snake_case)。
 *
 * @author geyan
 */
@Data
@JsonNaming(PropertyNamingStrategies.SnakeCaseStrategy.class)
public class DubHeartbeatReq {
    private String taskId;
    private Integer epoch;
    private String step;
    private int unitsDone;
    private int unitsTotal;
}

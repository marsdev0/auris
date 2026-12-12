package com.mars.auris.ai.dubbing.model.request;

import com.fasterxml.jackson.databind.PropertyNamingStrategies;
import com.fasterxml.jackson.databind.annotation.JsonNaming;
import lombok.Data;

/**
 * @author geyan
 */
@Data
@JsonNaming(PropertyNamingStrategies.SnakeCaseStrategy.class)
public class InstanceHeartbeatReq {
    private String instanceId;
    private int running;
    private int slotsFree;
}

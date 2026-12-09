package com.mars.auris.ai.dubbing.model.request;

import com.fasterxml.jackson.databind.PropertyNamingStrategies;
import com.fasterxml.jackson.databind.annotation.JsonNaming;
import lombok.Data;

/**
 * engine POST /internal/dubbing/instance/register 的负载(engine.instance.public_info 的子集,snake_case)。
 *
 * @author geyan
 * @date 2026/12/6
 */
@Data
@JsonNaming(PropertyNamingStrategies.SnakeCaseStrategy.class)
public class InstanceRegisterReq {
    private String instanceId;
    private String host;
    private Integer port;
    private Integer capacity;
    private String version;
}

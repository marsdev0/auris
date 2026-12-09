package com.mars.auris.ai.dubbing.config;

import lombok.Data;
import org.springframework.boot.context.properties.ConfigurationProperties;
import org.springframework.context.annotation.Configuration;

/**
 * @author geyan
 * @date 2026/12/2
 */
@Data
@Configuration
@ConfigurationProperties(prefix = "dubbing")
public class DubbingProperties {

    private String callbackUrl;

    /** Task lease TTL in seconds: engine heartbeats every 30s, two missed beats tolerated */
    private int leaseTtlS = 90;

    private int maxAttempt = 3;

    private String internalToken;
}

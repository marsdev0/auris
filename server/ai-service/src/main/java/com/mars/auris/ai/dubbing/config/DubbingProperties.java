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
}

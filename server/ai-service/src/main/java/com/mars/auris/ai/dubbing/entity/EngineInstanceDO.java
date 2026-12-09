package com.mars.auris.ai.dubbing.entity;

import com.baomidou.mybatisplus.annotation.IdType;
import com.baomidou.mybatisplus.annotation.TableId;
import com.baomidou.mybatisplus.annotation.TableName;
import lombok.Data;

import java.time.LocalDateTime;

/**
 * @author geyan
 * @date 2026/12/6
 */
@Data
@TableName("engine_instance")
public class EngineInstanceDO {
    @TableId(value = "id", type = IdType.INPUT)   // 列名是 id(见 engine_instance.sql),属性名沿用 instanceId
    private String instanceId;
    private String host;
    private Integer port;
    private Integer capacity;
    private Integer slotsFree;
    private String version;
    private String status;
    private LocalDateTime createdAt;
    private LocalDateTime heartbeatAt;
}

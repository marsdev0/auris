package com.mars.auris.ai.dubbing.model.request;

import com.mars.auris.ai.dubbing.model.engine.DubTaskDTO;
import lombok.AllArgsConstructor;
import lombok.Data;
import lombok.NoArgsConstructor;

/**
 * @author geyan
 * @date 2026/12/2
 */
@Data
@NoArgsConstructor
@AllArgsConstructor
public class DubEventReq {

    private String event;

    private DubTaskDTO task;
}

package com.mars.auris.ai.dubbing.controller;

import com.mars.auris.ai.dubbing.model.request.DubEventReq;
import com.mars.auris.ai.dubbing.service.DubbingService;
import com.mars.auris.common.rsp.ApiResponse;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

/**
 * @author geyan
 * @date 2026/12/2
 */
@RestController
@RequestMapping("/internal/dubbing")
public class DubbingInternalController {

    @Autowired
    private DubbingService dubbingService;


    @PostMapping("/event")
    public ApiResponse<Void> event(@RequestParam(required = false) String token,
                                   @RequestBody DubEventReq req) {
        dubbingService.onEngineEvent(token, req.getTask());
        return ApiResponse.ok();
    }
}

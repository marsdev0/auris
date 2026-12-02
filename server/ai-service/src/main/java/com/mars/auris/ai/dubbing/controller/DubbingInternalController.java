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
 * engine → ai 内部端点(P13-D3 推模式)。不经网关(网关只路由 /v1/**),SecurityConfig 对 /internal/** permitAll,
 * 凭据就是 URL 里的 callback_token。路径必须以 /internal/ 开头:/v1/dubbing/internal/** 会被网关路由出去。
 *
 * @author geyan
 * @date 2026/12/2
 */
@RestController
@RequestMapping("/internal/dubbing")
public class DubbingInternalController {

    @Autowired
    private DubbingService dubbingService;

    /**
     * 2xx = 已应用或被单调守卫忽略(幂等,engine 停止重试);404 = token 无效 / 任务不存在(不区分);其他 5xx → engine 退避重试 4 次。
     * required=false:缺 token 时 Spring 默认抛 MissingServletRequestParameterException → 兜底 handler 给 500,engine 会白重试 4 次;自己判空给 404。
     */
    @PostMapping("/event")
    public ApiResponse<Void> event(@RequestParam(required = false) String token,
                                   @RequestBody DubEventReq req) {
        dubbingService.onEngineEvent(token, req.getTask());
        return ApiResponse.ok();
    }
}

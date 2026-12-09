package com.mars.auris.ai.dubbing.controller;

import com.mars.auris.ai.dubbing.config.DubbingProperties;
import com.mars.auris.ai.dubbing.entity.EngineInstanceDO;
import com.mars.auris.ai.dubbing.model.request.DubEventReq;
import com.mars.auris.ai.dubbing.model.request.InstanceRegisterReq;
import com.mars.auris.ai.dubbing.service.DubbingService;
import com.mars.auris.ai.dubbing.service.InstanceRegistry;
import com.mars.auris.common.rsp.ApiResponse;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.util.Map;
import java.util.Objects;

/**
 * engine → ai 的内部入口。两套鉴权,各有理由:
 * - /event、/heartbeat:capability URL(每个任务自己的 callback token,派单时交给 engine)——D3 起就是这样;
 * - /instance/**:共享口令 X-Internal-Token(注册调用没有任务可带 token)。配置为空 = 不校验(仅本机联调)。
 * <p>
 * HTTP 状态码直接用 ResponseEntity:engine 侧只认状态码(2xx 成功 / 404 重注册或放弃 / 409 让位)。
 *
 * @author geyan
 * @date 2026/12/2
 */
@RestController
@RequestMapping("/internal/dubbing")
public class DubbingInternalController {

    @Autowired
    private DubbingService dubbingService;

    @Autowired
    private InstanceRegistry registry;

    @Autowired
    private DubbingProperties props;

    @PostMapping("/event")
    public ApiResponse<Void> event(@RequestParam(required = false) String token,
                                   @RequestBody DubEventReq req) {
        dubbingService.onEngineEvent(token, req.getTask());
        return ApiResponse.ok();
    }

    /**
     * 任务心跳:续租 + 进度。token 定位行 = 鉴权(回调同款)。
     * 409 = 派代次不是当前(engine 应让位);404 = token 查无行(engine 不重试)。
     */
    @PostMapping("/heartbeat")
    public ResponseEntity<Map<String, Object>> heartbeat(@RequestParam(required = false) String token,
                                                         @RequestBody Map<String, Object> body) {
        Map<String, Object> resp = dubbingService.onEngineHeartbeat(token, intOf(body.get("epoch")),
                Objects.toString(body.get("step"), null), intOf(body.get("units_done")), intOf(body.get("units_total")));
        if (resp == null) {
            return ResponseEntity.status(HttpStatus.CONFLICT).build();
        }
        if (resp.isEmpty()) {
            return ResponseEntity.status(HttpStatus.NOT_FOUND).build();
        }
        return ResponseEntity.ok(resp);
    }

    @PostMapping("/instance/register")
    public ResponseEntity<Void> register(@RequestHeader(value = "X-Internal-Token", required = false) String token,
                                         @RequestBody InstanceRegisterReq req) {
        if (!internalOk(token)) {
            return ResponseEntity.status(HttpStatus.UNAUTHORIZED).build();
        }
        EngineInstanceDO row = new EngineInstanceDO();
        row.setInstanceId(req.getInstanceId());
        row.setHost(req.getHost());
        row.setPort(req.getPort());
        row.setCapacity(req.getCapacity());
        row.setVersion(req.getVersion());
        registry.register(row);
        return ResponseEntity.ok().build();
    }

    @PostMapping("/instance/heartbeat")
    public ResponseEntity<Void> instHeartbeat(@RequestHeader(value = "X-Internal-Token", required = false) String token,
                                              @RequestBody Map<String, Object> body) {
        if (!internalOk(token)) {
            return ResponseEntity.status(HttpStatus.UNAUTHORIZED).build();
        }
        boolean ok = registry.heartbeat((String) body.get("instance_id"),
                ((Number) body.getOrDefault("running", 0)).intValue(),
                ((Number) body.getOrDefault("slots_free", 0)).intValue());
        return ok ? ResponseEntity.ok().build() : ResponseEntity.notFound().build();   // 404 → engine 重注册
    }

    /** 隔离:pick 不再选它,在途任务照跑(验收场景 6)。 */
    @PostMapping("/instance/{id}/isolate")
    public ResponseEntity<Void> isolate(@RequestHeader(value = "X-Internal-Token", required = false) String token,
                                        @PathVariable String id) {
        if (!internalOk(token)) {
            return ResponseEntity.status(HttpStatus.UNAUTHORIZED).build();
        }
        registry.isolate(id);
        return ResponseEntity.ok().build();
    }

    @PostMapping("/instance/{id}/restore")
    public ResponseEntity<Void> restore(@RequestHeader(value = "X-Internal-Token", required = false) String token,
                                        @PathVariable String id) {
        if (!internalOk(token)) {
            return ResponseEntity.status(HttpStatus.UNAUTHORIZED).build();
        }
        registry.restore(id);
        return ResponseEntity.ok().build();
    }

    private static int intOf(Object o) {
        return o instanceof Number n ? n.intValue() : 0;
    }

    private boolean internalOk(String token) {
        return props.getInternalToken() == null
                || props.getInternalToken().isBlank()
                || props.getInternalToken().equals(token);
    }
}

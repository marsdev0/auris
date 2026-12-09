// Copyright (c) 2026 marsdev0
// Licensed under the MIT License. See the LICENSE file for details.
package com.mars.auris.ai.dubbing.service;

import com.baomidou.mybatisplus.core.toolkit.Wrappers;
import com.baomidou.mybatisplus.extension.plugins.pagination.Page;
import com.mars.auris.ai.byok.model.DubbingGrant;
import com.mars.auris.ai.byok.service.ByokService;
import com.mars.auris.ai.config.StorageProperties;
import com.mars.auris.ai.dubbing.config.DubbingProperties;
import com.mars.auris.ai.dubbing.entity.DubbingTaskDO;
import com.mars.auris.ai.dubbing.entity.EngineInstanceDO;
import com.mars.auris.ai.dubbing.enums.DubbingKind;
import com.mars.auris.ai.dubbing.enums.DubbingTaskStatus;
import com.mars.auris.ai.dubbing.mapper.DubbingTaskMapper;
import com.mars.auris.ai.dubbing.model.engine.DubTaskDTO;
import com.mars.auris.ai.dubbing.model.response.AssetUrlResp;
import com.mars.auris.ai.dubbing.model.response.DubbingTaskResp;
import com.mars.auris.ai.engine.EngineClient;
import com.mars.auris.ai.error.AIErrorCode;
import com.mars.auris.ai.model.EngineResp;
import com.mars.auris.ai.transcribe.model.PageResp;
import com.mars.auris.ai.transcribe.model.SubmitTaskResp;
import com.mars.auris.common.error.AurisException;
import com.mars.auris.common.error.CommonErrorCode;
import com.mars.auris.common.utils.JsonUtils;
import com.mars.auris.common.utils.UTools;
import jakarta.servlet.http.HttpServletResponse;
import lombok.extern.slf4j.Slf4j;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Qualifier;
import org.springframework.core.ParameterizedTypeReference;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.http.MediaType;
import org.springframework.stereotype.Service;
import org.springframework.util.DigestUtils;
import org.springframework.util.StringUtils;
import org.springframework.web.client.ResourceAccessException;
import org.springframework.web.client.RestClient;
import org.springframework.web.client.RestClientResponseException;
import software.amazon.awssdk.services.s3.presigner.S3Presigner;
import software.amazon.awssdk.services.s3.model.GetObjectRequest;
import software.amazon.awssdk.services.s3.presigner.model.GetObjectPresignRequest;

import java.io.InputStream;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.time.LocalDateTime;
import java.time.ZoneOffset;
import java.util.*;
import java.util.function.Supplier;

/**
 * Dubbing task orchestration (D6/D8 + P13-D2). MySQL is the authoritative task state; the engine is an execution
 * detail. Submit only inserts the INIT row — dispatch is {@link com.mars.auris.ai.dubbing.schedule.DispatchRetryLoop}'s
 * job (claim -> pick -> REST dispatch, the epoch doubles as fencing token). Progress arrives by polling the owning
 * instance and by heartbeat; terminal state by callback. A dead instance is detected by lease expiry
 * ({@link com.mars.auris.ai.dubbing.schedule.LeaseScanner}), never by a constant timeout.
 */
@Slf4j
@Service
public class DubbingService {

    private static final String URL_DUB_TASK_GET = "/v1/dubbing/task/";

    /**
     * For kind rough-guessing (same vocabulary as engine _guess_kind; authoritative value from engine response)
     */
    private static final Set<String> VIDEO_EXT = Set.of(".mp4", ".mkv", ".webm", ".mov");

    @Autowired
    @Qualifier("engineSubmit")
    private RestClient engineSubmit;

    @Autowired
    @Qualifier("enginePoll")
    private RestClient enginePoll;

    @Autowired
    @Qualifier("engineAsset")
    private RestClient engineAsset;

    @Autowired
    private DubbingTaskMapper mapper;

    @Autowired
    private EngineClient engineClient;

    @Autowired
    private S3Presigner s3Presigner;

    @Autowired
    private StorageProperties storageProperties;

    @Autowired
    private ByokService byokService;

    @Autowired
    private DubbingProperties dubbingProperties;

    @Autowired
    private InstanceRegistry registry;

    // ------------------------------------------------------------------ submit / read

    public SubmitTaskResp submitUrl(Long userId, String url) {
        DubbingGrant grant = byokService.resolveForDubbing(userId);

        // The task lifecycle starts at "user submission": the row goes in first (INIT) and waits for DispatchRetryLoop.
        // Oversized url is rejected at the entry by @Size(max=1024); no truncation here so the hash shares the same source as the stored value.
        DubbingKind kind = guessKind(url);
        DubbingTaskDO task = new DubbingTaskDO();
        task.setUserId(userId);
        task.setUrl(url);
        task.setUrlHash(DigestUtils.md5DigestAsHex(url.getBytes(StandardCharsets.UTF_8)));
        task.setKind(kind.getCode());
        task.setStatus(DubbingTaskStatus.INIT.getCode());
        task.setStepIndex(0);
        task.setStepTotal(kind.getStepTotal());
        task.setConfigSnapshot(grant.getSnapshot());
        task.setCallbackToken(UTools.randomUUID());
        return new SubmitTaskResp(String.valueOf(insertOrReuse(userId, task)));
    }

    private Long insertOrReuse(Long userId, DubbingTaskDO task) {
        try {
            // Idempotency by unique-key fallback, no check-then-insert (concurrency window): one row per user+url for life
            mapper.insert(task);
        } catch (DuplicateKeyException e) {
            // uk_user_url_hash hit -> query back and reuse the existing row (in-flight = idempotent return; terminal = reuse, no resubmit)
            DubbingTaskDO existed = mapper.selectOne(Wrappers.<DubbingTaskDO>lambdaQuery()
                    .eq(DubbingTaskDO::getUserId, userId)
                    .eq(DubbingTaskDO::getUrlHash, task.getUrlHash())
                    .last("LIMIT 1"));
            if (existed == null) {
                // key hit but row missing = out-of-model anomaly (same policy as TranscribeRecordService)
                throw new AurisException(CommonErrorCode.INTERNAL_ERROR);
            }
            return existed.getId();
        }
        task.setEngineTaskId(String.valueOf(task.getId()));
        mapper.updateById(task);
        return task.getId();
    }

    public DubbingTaskResp getTask(Long userId, Long id) {
        DubbingTaskDO task = findByUserIdAndId(userId, id);
        if (task == null) {
            throw new AurisException(AIErrorCode.TASK_NOT_FOUND);
        }
        if (!DubbingTaskStatus.isTerminal(task.getStatus()) && task.getEngineInstanceId() != null) {
            // 已派在跑:按归属实例拉一次快照(进度条跟着走);INIT(未派)没有可拉的
            DubTaskDTO data = pollOwned(task);
            if (data != null) {
                applyEngineSnapshot(task, data);
            }
        }
        // 连接失败 / 404 → 返回 DB 快照,不标 FAILED(多实例下"这台不认识这个任务"是瞬态;真相在回调 / 租约)
        return to(task);
    }

    /**
     * Poll the instance that holds this task (absolute URI overrides the fixed base url). Any failure -> null:
     * the DB snapshot is still a valid answer, and the lease mechanism owns "is it dead".
     */
    private DubTaskDTO pollOwned(DubbingTaskDO task) {
        EngineInstanceDO inst = registry.find(task.getEngineInstanceId());
        if (inst == null) {
            return null;
        }
        URI uri = URI.create("http://" + inst.getHost() + ":" + inst.getPort() + URL_DUB_TASK_GET + task.getEngineTaskId());
        try {
            EngineResp<DubTaskDTO> r = callEngine(() -> enginePoll.get().uri(uri).retrieve()
                    .body(new ParameterizedTypeReference<>() {
                    }));
            return r.getData();
        } catch (AurisException e) {
            return null;
        }
    }

    /**
     * Shared write-back for poll (pull) and callback (push): directed UPDATEs, terminal guard + epoch fence live in
     * the WHERE clause. Read-modify-write (updateById) would let two concurrent writers bypass the guard; here the
     * database decides, and rows != 1 simply means "not the current truth".
     */
    boolean applyEngineSnapshot(DubbingTaskDO task, DubTaskDTO data) {
        if (DubbingTaskStatus.isTerminal(task.getStatus())) {
            return false;
        }
        Integer epoch = data.getEpoch();
        if (epoch == null || task.getLeaseEpoch() == null || !epoch.equals(task.getLeaseEpoch())) {
            log.info("stale epoch event ignored: id={} event_epoch={} current={}", task.getId(), epoch, task.getLeaseEpoch());
            return false;   // 旧实例晚到的任何事件:丢弃(engine 每次回调必带 epoch)
        }
        int statusCode = data.getStatus() == null ? DubbingTaskStatus.RUNNING.getCode() : data.getStatus();   // engine oddity fallback: treat as running
        LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC);
        int rows;
        int step = Math.max(nz(task.getStepIndex()), nz(data.getStepIndex()));   // 只升不降
        if (statusCode == DubbingTaskStatus.COMPLETED.getCode()) {
            rows = mapper.markCompleted(task.getId(), epoch, data.getTitle(), data.getAudioBytes(), now);
        } else if (statusCode == DubbingTaskStatus.FAILED.getCode()) {
            rows = mapper.markFailed(task.getId(), epoch, truncate(data.getError()), now);
        } else {
            rows = mapper.advanceProgress(task.getId(), epoch, step, data.getStepTotal(), data.getTitle(), data.getKind(), now);
        }
        if (rows != 1) {
            return false;   // 已终态 / 旧 epoch / 被别人先写:以 DB 为准
        }
        // 把传入的 DO 按 data 同步一份,供 to(task) 返回——不再 updateById
        task.setUpdatedAt(now);
        if (statusCode == DubbingTaskStatus.COMPLETED.getCode()) {
            task.setStatus(DubbingTaskStatus.COMPLETED.getCode());
            if (data.getTitle() != null) {
                task.setTitle(data.getTitle());
            }
            task.setAudioBytes(data.getAudioBytes());
            if (data.getStepTotal() != null && data.getStepTotal() > 0) {
                task.setStepTotal(data.getStepTotal());
            }
            task.setStepIndex(task.getStepTotal());
            task.setLeaseExpiresAt(null);
        } else if (statusCode == DubbingTaskStatus.FAILED.getCode()) {
            task.setStatus(DubbingTaskStatus.FAILED.getCode());
            task.setErrorMsg(truncate(data.getError()));
            task.setLeaseExpiresAt(null);
        } else {
            task.setStatus(DubbingTaskStatus.RUNNING.getCode());
            task.setStepIndex(step);
            if (data.getTitle() != null && task.getTitle() == null) {
                task.setTitle(data.getTitle());   // title exists once download finishes, backfill early
            }
            if (data.getStepTotal() != null && data.getStepTotal() > 0) {
                task.setStepTotal(data.getStepTotal());   // step_total defers to engine (corrects the coarse guess)
            }
            if (data.getKind() != null && !data.getKind().isBlank()) {
                task.setKind(data.getKind());
            }
        }
        return true;
    }

    /**
     * 回调入口(推):token 定位行 = 鉴权(capability URL)。查无 → 404,无 token / 错 token / 任务不存在不区分。
     */
    public void onEngineEvent(String token, DubTaskDTO data) {
        DubbingTaskDO task = StringUtils.hasText(token)
                ? mapper.selectOne(Wrappers.<DubbingTaskDO>lambdaQuery()
                        .eq(DubbingTaskDO::getCallbackToken, token))
                : null;   // 空 token 不进 SQL:eq(column, null) 生成 "= NULL" 永远不命中,不如直接 404
        if (task == null) {
            log.warn("engine event rejected: unknown token");
            throw new AurisException(AIErrorCode.TASK_NOT_FOUND);
        }
        boolean applied = applyEngineSnapshot(task, data);
        log.info("engine event: id={} status={} step={} epoch={} applied={}", task.getId(), data.getStatus(),
                data.getStepIndex(), data.getEpoch(), applied);
    }

    /**
     * 续租(任务心跳):token 定位行 = 鉴权(capability URL,回调同款)。
     * 返回 null = 派代次不是当前(controller 回 409,engine 让位);空 Map = token 查无行(404,engine 不必再试)。
     * fence 在 renewLease 的 WHERE 里:返回 0 行同样算让位(终态了 / 租约刚被翻)。
     * 这里不判"超时"——超时重派是 LeaseScanner 的事,心跳只负责续租和记录进度。
     */
    public Map<String, Object> onEngineHeartbeat(String token, Integer epoch, String step, int done, int total) {
        if (!StringUtils.hasText(token)) {
            return Map.of();     // 和回调同一纪律:空 token 不进 SQL
        }
        DubbingTaskDO task = mapper.selectOne(Wrappers.<DubbingTaskDO>lambdaQuery()
                .eq(DubbingTaskDO::getCallbackToken, token)
                .last("LIMIT 1"));
        if (task == null) {
            return Map.of();     // 任务被用户删了:engine 不必再试
        }
        if (epoch == null || task.getLeaseEpoch() == null || !epoch.equals(task.getLeaseEpoch())) {
            log.info("heartbeat rejected (stale epoch): id={} event_epoch={} current={}", task.getId(), epoch, task.getLeaseEpoch());
            return null;
        }
        LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC);
        LocalDateTime until = now.plusSeconds(dubbingProperties.getLeaseTtlS());
        Map<String, Object> progress = new LinkedHashMap<>();    // step 可能为 null,Map.of 不收 null
        progress.put("step", step);
        progress.put("units_done", done);
        progress.put("units_total", total);
        int rows = mapper.renewLease(task.getId(), epoch, until, now, JsonUtils.toJson(progress));
        if (rows != 1) {
            return null;         // 终态了 / 租约刚被翻:以 DB 为准
        }
        return Map.of("lease_expires_at", until.toString());
    }

    private static int nz(Integer i) {
        return i == null ? 0 : i;
    }

    public PageResp<DubbingTaskResp> list(Long userId, int page, int size) {
        long p = Math.max(page, 1);
        long s = size < 1 ? 10 : Math.min(size, 50);
        Page<DubbingTaskDO> result = mapper.selectPage(
                new Page<>(p, s),
                Wrappers.<DubbingTaskDO>lambdaQuery()
                        .eq(DubbingTaskDO::getUserId, userId)
                        .orderByDesc(DubbingTaskDO::getId));
        List<DubbingTaskResp> items = result.getRecords().stream().map(DubbingService::to).toList();
        return new PageResp<>(result.getTotal(), result.getCurrent(), result.getSize(), items);
    }

    public void delete(Long userId, Long id) {
        if (mapper.delete(Wrappers.<DubbingTaskDO>lambdaQuery()
                .eq(DubbingTaskDO::getUserId, userId)
                .eq(DubbingTaskDO::getId, id)) == 0) {
            throw new AurisException(AIErrorCode.TASK_NOT_FOUND);
        }
        // Artifact cleanup is engine TTL's job (Java is unaware of engine files)
    }

    // ------------------------------------------------------------------ dispatch (P13-D2 step 4)

    /**
     * 派单:绝对 URI 覆盖 RestClient 的 baseUrl;grant 每次重新签发,不落盘
     */
    public boolean dispatch(EngineInstanceDO inst, Long id, int epoch) {
        DubbingTaskDO task = mapper.selectById(id);
        DubbingGrant grant;
        try {
            grant = byokService.resolveForDubbing(task.getUserId());
        } catch (AurisException e) {
            // BYOK 被删 / 失效:任务没救,别无限重派
            mapper.update(null, Wrappers.<DubbingTaskDO>lambdaUpdate().eq(DubbingTaskDO::getId, id)
                    .set(DubbingTaskDO::getStatus, DubbingTaskStatus.FAILED.getCode())
                    .set(DubbingTaskDO::getErrorMsg, truncate(e.getMsg()))
                    .set(DubbingTaskDO::getLeaseExpiresAt, null));
            return true;
        }
        Map<String, Object> body = new LinkedHashMap<>();
        body.put("task_id", String.valueOf(id));
        body.put("url", task.getUrl());
        body.put("kind", task.getKind());
        body.put("epoch", epoch);
        body.put("byok", grant.getEngineByok());
        body.put("callback_url", dubbingProperties.getCallbackUrl() + "/internal/dubbing/event?token=" + task.getCallbackToken());
        URI uri = URI.create("http://" + inst.getHost() + ":" + inst.getPort() + "/v1/dubbing/task/dispatch");
        try {
            engineSubmit.post().uri(uri)
                    .headers(h -> {   // 和注册 / 心跳同一条鉴权规则:engine 配了口令就带上
                        String token = dubbingProperties.getInternalToken();
                        if (token != null && !token.isBlank()) {
                            h.set("X-Internal-Token", token);
                        }
                    })
                    .contentType(MediaType.APPLICATION_JSON).body(body).retrieve().toBodilessEntity();
            return true;
        } catch (RestClientResponseException e) {
            if (e.getStatusCode().value() == 503) {
                log.info("engine {} busy, task {} requeued", inst.getInstanceId(), id);
                return false;
            }
            log.error("dispatch to {} failed {}: {}", inst.getInstanceId(), e.getStatusCode().value(), engineClient.extractDetail(e));
            return false;
        } catch (ResourceAccessException e) {
            // 连接拒绝 / 超时:实例可能刚死,等心跳把它标 STALE
            log.warn("engine {} unreachable, task {} requeued", inst.getInstanceId(), id);
            return false;
        }
    }

    // ------------------------------------------------------------------ assets

    /**
     * Asset streaming proxy (D6): verify ownership + terminal state, then forward to engine, Range/Content-Type passthrough —
     * kind=audio(mp3)|video(mp4)|srt(subtitles); player progress-bar dragging relies on Range passthrough.
     * exchange handles status codes manually: non-2xx passes through the engine status; RestClient exceptions don't interrupt the stream.
     */
    public void streamAsset(Long userId, Long id, String kind, String range, HttpServletResponse resp) {
        DubbingTaskDO task = findByUserIdAndId(userId, id);
        if (task == null || task.getStatus() != DubbingTaskStatus.COMPLETED.getCode() || task.getEngineTaskId() == null) {
            throw new AurisException(AIErrorCode.TASK_NOT_FOUND);
        }
        String safeKind = switch (kind == null ? "audio" : kind) {
            case "video", "srt" -> kind;
            default -> "audio";
        };
        engineAsset.get()
                .uri(URL_DUB_TASK_GET + task.getEngineTaskId() + "/asset?kind=" + safeKind)
                .headers(h -> {
                    if (range != null && !range.isBlank()) {
                        h.set("Range", range);
                    }
                })
                .exchange((req, ersp) -> {
                    resp.setStatus(ersp.getStatusCode().value());
                    resp.setContentType(Objects.requireNonNullElse(
                                    ersp.getHeaders().getContentType(), MediaType.parseMediaType("application/octet-stream"))
                            .toString());
                    passHeader(resp, "Content-Range", ersp.getHeaders().getFirst("Content-Range"));
                    passHeader(resp, "Content-Length", ersp.getHeaders().getFirst("Content-Length"));
                    resp.setHeader("Accept-Ranges", "bytes");
                    try (InputStream in = ersp.getBody()) {
                        in.transferTo(resp.getOutputStream());
                    }
                    return null;
                });
    }

    /**
     * Presigned url issuing (D8): Java goes from "proxying bytes" to "issuing credentials";
     * the browser connects to object storage directly. Pure local computation (SigV4),
     * zero network calls; the key is derived by convention.
     * kind whitelist by task form: presign cannot verify object existence, and a fallback
     * would issue a URL that always 403s on open — surface the error at signing time (404),
     * not playback (deliberately different from streamAsset's fallback semantics).
     */
    public AssetUrlResp signAsset(Long userId, Long id, String kind) {
        DubbingTaskDO task = findByUserIdAndId(userId, id);
        if (task == null || task.getStatus() != DubbingTaskStatus.COMPLETED.getCode() || task.getEngineTaskId() == null) {
            throw new AurisException(AIErrorCode.TASK_NOT_FOUND);
        }
        // map kind to artifact name by task form: video tasks have output.mp4/dub.srt, audio only narration.mp3
        boolean video = DubbingKind.VIDEO.getCode().equals(task.getKind());
        String name = null;
        if (video) {
            if ("video".equals(kind)) {
                name = "output.mp4";
            } else if ("srt".equals(kind)) {
                name = "dub.srt";
            }
        } else if (kind == null || "audio".equals(kind)) {
            name = "narration.mp3";
        }
        if (name == null) {
            throw new AurisException(AIErrorCode.TASK_NOT_FOUND);   // form mismatch, 404 without leaking existence
        }
        String key = "dubbing/" + task.getEngineTaskId() + "/" + name;
        var presigned = s3Presigner.presignGetObject(GetObjectPresignRequest.builder()
                .signatureDuration(storageProperties.getPresignExpire())
                .getObjectRequest(GetObjectRequest.builder()
                        .bucket(storageProperties.getBucket())
                        .key(key)
                        .build())
                .build());
        log.info("signAsset presigned: {}", presigned);
        return new AssetUrlResp(presigned.url().toString(),
                storageProperties.getPresignExpire().toSeconds());
    }

    private static DubbingKind guessKind(String url) {
        String u = url.toLowerCase(Locale.ROOT);
        if (u.contains("bilibili.com") || u.contains("b23.tv")) {
            return DubbingKind.VIDEO;
        }
        int dot = u.lastIndexOf('.');
        String ext = dot >= 0 ? u.substring(dot) : "";
        return VIDEO_EXT.contains(ext) ? DubbingKind.VIDEO : DubbingKind.AUDIO;
    }

    private static void passHeader(HttpServletResponse resp, String name, String value) {
        if (value != null) {
            resp.setHeader(name, value);
        }
    }

    private DubbingTaskDO findByUserIdAndId(Long userId, Long id) {
        return mapper.selectOne(Wrappers.<DubbingTaskDO>lambdaQuery()
                .eq(DubbingTaskDO::getUserId, userId)
                .eq(DubbingTaskDO::getId, id));
    }

    private static String truncate(String s) {
        return s == null ? null : (s.length() > 512 ? s.substring(0, 512) : s);
    }

    private static DubbingTaskResp to(DubbingTaskDO t) {
        DubbingTaskResp r = new DubbingTaskResp();
        r.setId(String.valueOf(t.getId()));
        r.setTitle(t.getTitle());
        r.setUrl(t.getUrl());
        r.setKind(t.getKind());
        r.setStatus(DubbingTaskStatus.of(t.getStatus()).name().toLowerCase());
        r.setStepIndex(t.getStepIndex());
        r.setStepTotal(t.getStepTotal());
        r.setAudioBytes(t.getAudioBytes());
        r.setError(t.getErrorMsg());
        r.setConfigSnapshot(t.getConfigSnapshot());
        r.setCreatedAt(t.getCreatedAt());
        return r;
    }

    // Unified engine call exit (same discipline as TranscribeService.callEngine)
    private <T> EngineResp<T> callEngine(Supplier<EngineResp<T>> call) {
        EngineResp<T> result = engineClient.execute(call, DubbingService::toAurisException);
        if (result == null || !result.isSuccess()) {
            throw new AurisException(AIErrorCode.ENGINE_ERROR);
        }
        return result;
    }

    private static AurisException toAurisException(RestClientResponseException e) {
        String detail = extractDetail(e);
        return switch (e.getStatusCode().value()) {
            case 400 -> new AurisException(CommonErrorCode.BAD_REQUEST, detail);
            case 404 -> new AurisException(AIErrorCode.TASK_NOT_FOUND, detail);
            default -> new AurisException(AIErrorCode.ENGINE_ERROR);
        };
    }

    private static String extractDetail(RestClientResponseException e) {
        String body = e.getResponseBodyAsString();
        return body.length() > 200 ? body.substring(0, 200) : body;
    }
}

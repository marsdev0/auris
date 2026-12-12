// Copyright (c) 2026 marsdev0
// Licensed under the MIT License. See the LICENSE file for details.
package com.mars.auris.ai.dubbing.service;

import com.baomidou.mybatisplus.core.MybatisConfiguration;
import com.baomidou.mybatisplus.core.metadata.TableInfoHelper;
import com.mars.auris.ai.byok.model.DubbingGrant;
import com.mars.auris.ai.byok.service.ByokService;
import com.mars.auris.ai.config.StorageProperties;
import com.mars.auris.ai.dubbing.config.DubbingProperties;
import com.mars.auris.ai.dubbing.entity.DubbingTaskDO;
import com.mars.auris.ai.dubbing.entity.EngineInstanceDO;
import com.mars.auris.ai.dubbing.mapper.DubbingTaskMapper;
import com.mars.auris.ai.dubbing.model.engine.DubTaskDTO;
import com.mars.auris.ai.engine.EngineClient;
import com.mars.auris.ai.error.AIErrorCode;
import com.mars.auris.ai.transcribe.model.SubmitTaskResp;
import com.mars.auris.common.error.AurisException;
import org.apache.ibatis.builder.MapperBuilderAssistant;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.ArgumentCaptor;
import org.mockito.InjectMocks;
import org.mockito.Mock;
import org.mockito.Spy;
import org.mockito.junit.jupiter.MockitoExtension;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.http.MediaType;
import org.springframework.web.client.RestClient;
import org.springframework.web.client.RestClientResponseException;
import software.amazon.awssdk.services.s3.presigner.S3Presigner;

import java.net.URI;
import java.time.Duration;
import java.time.LocalDateTime;
import java.time.ZoneOffset;
import java.util.HashMap;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.ArgumentMatchers.isNull;
import static org.mockito.Mockito.doAnswer;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.verifyNoMoreInteractions;
import static org.mockito.Mockito.when;

/**
 * DubbingService unit test (P13-D3 + P13-D2): submitUrl — BYOK gate ordering, INIT row with callback token,
 * uk idempotent reuse, no engine call; dispatch — byok forwarding, engine busy, BYOK gone; write-back — callback
 * token lookup, epoch fence, directed UPDATEs, step monotonic; heartbeat (P13-D2 step 5) — 404 / 409 / renew.
 *
 * @author geyan
 * @date 2026/11/11
 */
@ExtendWith(MockitoExtension.class)
class DubbingServiceTest {

    private static final Long USER_ID = 7L;

    @Mock
    private DubbingTaskMapper mapper;
    @Mock
    private RestClient engineDispatch;
    @Mock
    private RestClient enginePoll;
    @Mock
    private RestClient engineAsset;
    @Mock
    private S3Presigner s3Presigner;
    @Mock
    private StorageProperties storageProperties;
    @Mock
    private ByokService byokService;
    @Mock
    private DubbingProperties dubbingProperties;
    @Spy
    private EngineClient engineClient = new EngineClient();
    @InjectMocks
    private DubbingService dubbingService;

    @BeforeAll
    static void initMpLambdaCache() {
        // dup-key fallback builds a lambdaQuery on DubbingTaskDO; plain unit test has no SqlSessionFactory
        TableInfoHelper.initTableInfo(
                new MapperBuilderAssistant(new MybatisConfiguration(), ""), DubbingTaskDO.class);
    }

    // ========== gate ordering: 403 must precede the insert (uk semantics: row exists = reuse forever) ==========
    @Test
    void submitUrl_byokGateRejected_noRowNoEngineCall() {
        when(byokService.resolveForDubbing(USER_ID))
                .thenThrow(new AurisException(AIErrorCode.MODEL_CONFIG_REQUIRED, "missing: llm,tts"));
        AurisException ex = assertThrows(AurisException.class,
                () -> dubbingService.submitUrl(USER_ID, "https://example.com/ep.mp3"));
        assertEquals(AIErrorCode.MODEL_CONFIG_REQUIRED.getCode(), ex.getCode());
        verify(mapper, never()).insert(any(DubbingTaskDO.class));
        verifyNoInteractions(engineDispatch);
    }

    // ========== happy path (P13-D2): submit only lands the INIT row; dispatch is the loop's job ==========
    @Test
    void submitUrl_happyPath_rowStaysInitWithCallbackToken() {
        when(byokService.resolveForDubbing(USER_ID))
                .thenReturn(new DubbingGrant(new HashMap<>(), "{\"llm\":{\"config_id\":9}}"));
        doAnswer(inv -> {
            ((DubbingTaskDO) inv.getArgument(0)).setId(123L);
            return 1;
        }).when(mapper).insert(any(DubbingTaskDO.class));
        SubmitTaskResp resp = dubbingService.submitUrl(USER_ID, "https://example.com/ep.mp3");
        assertEquals("123", resp.getRecordId());
        verifyNoInteractions(engineDispatch);   // never calls the engine here
        ArgumentCaptor<DubbingTaskDO> insertCaptor = ArgumentCaptor.forClass(DubbingTaskDO.class);
        verify(mapper).insert(insertCaptor.capture());
        DubbingTaskDO row = insertCaptor.getValue();
        assertEquals(0, row.getStatus());     // INIT: waits for DispatchRetryLoop
        assertEquals("{\"llm\":{\"config_id\":9}}", row.getConfigSnapshot());
        assertEquals(32, row.getCallbackToken().length());   // capability URL token
        ArgumentCaptor<DubbingTaskDO> updateCaptor = ArgumentCaptor.forClass(DubbingTaskDO.class);
        verify(mapper).updateById(updateCaptor.capture());
        assertEquals("123", updateCaptor.getValue().getEngineTaskId());   // engine-side task id = our snowflake id
    }

    // ========== uk idempotency: existing row reused, engine never called ==========
    @Test
    void submitUrl_duplicateUrl_returnsExistingIdWithoutEngineCall() {
        when(byokService.resolveForDubbing(USER_ID))
                .thenReturn(new DubbingGrant(new HashMap<>(), "{}"));
        doAnswer(inv -> {
            throw new DuplicateKeyException("uk_user_url_hash");
        }).when(mapper).insert(any(DubbingTaskDO.class));
        DubbingTaskDO existing = new DubbingTaskDO();
        existing.setId(888L);
        when(mapper.selectOne(any())).thenReturn(existing);
        SubmitTaskResp resp = dubbingService.submitUrl(USER_ID, "https://example.com/ep.mp3");
        assertEquals("888", resp.getRecordId());
        verifyNoInteractions(engineDispatch);
    }

    // ========== dispatch (P13-D2 step 4): byok travels by reference on the inner-network hop ==========
    @Test
    void dispatch_happyPath_forwardsByokAndCallbackUrl() {
        when(mapper.selectById(1L)).thenReturn(row(0, 0));
        Map<String, Object> byokBody = new HashMap<>();
        byokBody.put("user_id", USER_ID);
        when(byokService.resolveForDubbing(USER_ID)).thenReturn(new DubbingGrant(byokBody, "{}"));
        when(dubbingProperties.getCallbackUrl()).thenReturn("http://ai:8081");
        RestClient.RequestBodyUriSpec uriSpec = mock(RestClient.RequestBodyUriSpec.class);
        RestClient.RequestBodySpec bodySpec = mock(RestClient.RequestBodySpec.class);
        when(engineDispatch.post()).thenReturn(uriSpec);
        when(uriSpec.uri(any(URI.class))).thenReturn(bodySpec);
        when(bodySpec.headers(any())).thenReturn(bodySpec);
        when(bodySpec.contentType(MediaType.APPLICATION_JSON)).thenReturn(bodySpec);
        when(bodySpec.body(any(Object.class))).thenReturn(bodySpec);
        when(bodySpec.retrieve()).thenReturn(mock(RestClient.ResponseSpec.class));

        assertTrue(dubbingService.dispatch(inst(), 1L, 2));

        ArgumentCaptor<URI> uriCaptor = ArgumentCaptor.forClass(URI.class);
        ArgumentCaptor<Object> bodyCaptor = ArgumentCaptor.forClass(Object.class);
        verify(uriSpec).uri(uriCaptor.capture());
        verify(bodySpec).body(bodyCaptor.capture());
        assertEquals("http://h:18000/v1/dubbing/task/dispatch", uriCaptor.getValue().toString());
        @SuppressWarnings("unchecked")
        Map<String, Object> body = (Map<String, Object>) bodyCaptor.getValue();
        assertEquals("1", body.get("task_id"));
        assertEquals("https://example.com/ep.mp3", body.get("url"));
        assertEquals("audio", body.get("kind"));
        assertEquals(2, body.get("epoch"));
        assertSame(byokBody, body.get("byok"));
        assertEquals("http://ai:8081/internal/dubbing/event?token=tok", body.get("callback_url"));
        verify(bodySpec, never()).header(eq("X-Internal-Token"), any());   // no token configured -> no header sent
    }

    @Test
    void dispatch_engineBusy_returnsFalseAndLeavesTheRowAlone() {
        when(mapper.selectById(1L)).thenReturn(row(0, 0));
        when(byokService.resolveForDubbing(USER_ID)).thenReturn(new DubbingGrant(new HashMap<>(), "{}"));
        when(dubbingProperties.getCallbackUrl()).thenReturn("http://ai:8081");
        RestClient.RequestBodySpec bodySpec = mockDispatchChain();
        when(bodySpec.retrieve()).thenThrow(new RestClientResponseException(
                "engine 503", 503, "busy", null, null, null));
        assertFalse(dubbingService.dispatch(inst(), 1L, 1));
        verify(mapper, never()).update(any(), any());   // putting it back to INIT is the loop's job (releaseToInit)
    }

    @Test
    void dispatch_byokGone_marksFailedForGood() {
        when(mapper.selectById(1L)).thenReturn(row(0, 0));
        when(byokService.resolveForDubbing(USER_ID))
                .thenThrow(new AurisException(AIErrorCode.MODEL_CONFIG_REQUIRED, "missing"));
        assertTrue(dubbingService.dispatch(inst(), 1L, 1));   // "handled": the loop must not release it back to INIT
        verify(mapper).update(isNull(), any());
        verifyNoInteractions(engineDispatch);
    }

    // ========== P13-D3 callback (push): token locates the row = auth ==========
    @Test
    void onEngineEvent_unknownToken_404WithoutWrite() {
        when(mapper.selectOne(any())).thenReturn(null);
        AurisException ex = assertThrows(AurisException.class,
                () -> dubbingService.onEngineEvent("deadbeef", new DubTaskDTO()));
        assertEquals(AIErrorCode.TASK_NOT_FOUND.getCode(), ex.getCode());
        verify(mapper).selectOne(any());
        verifyNoMoreInteractions(mapper);
    }

    @Test
    void onEngineEvent_blankToken_404WithoutQuery() {
        assertThrows(AurisException.class, () -> dubbingService.onEngineEvent("  ", new DubTaskDTO()));
        verifyNoInteractions(mapper);   // blank token never reaches SQL
    }

    // ========== write-back (P13-D2 step 6): guards live in the directed UPDATEs ==========
    @Test
    void applyEngineSnapshot_dbTerminal_ignoresEverything() {
        DubbingTaskDO task = row(2, 6);   // COMPLETED
        assertFalse(dubbingService.applyEngineSnapshot(task, running(2)));
        assertEquals(2, task.getStatus());
        verifyNoInteractions(mapper);
    }

    @Test
    void applyEngineSnapshot_staleEpoch_ignoredWithoutWrite() {
        DubbingTaskDO task = row(1, 4);
        DubTaskDTO d = running(5);
        d.setEpoch(0);                    // a beaten generation reporting late
        assertFalse(dubbingService.applyEngineSnapshot(task, d));
        assertEquals(4, task.getStepIndex());
        verifyNoInteractions(mapper);
    }

    @Test
    void applyEngineSnapshot_stepIndexNeverDecreases() {
        DubbingTaskDO task = row(1, 4);
        when(mapper.advanceProgress(eq(1L), eq(1), anyInt(), any(), any(), any(), any())).thenReturn(1);
        assertTrue(dubbingService.applyEngineSnapshot(task, running(2)));
        ArgumentCaptor<Integer> step = ArgumentCaptor.forClass(Integer.class);
        verify(mapper).advanceProgress(eq(1L), eq(1), step.capture(), any(), any(), any(), any());
        assertEquals(4, step.getValue());   // 只升不降:旧快照的 2 不写回
        assertEquals(4, task.getStepIndex());
    }

    @Test
    void applyEngineSnapshot_writesUpdatedAtExplicitly() {
        DubbingTaskDO task = row(1, 0);
        LocalDateTime created = LocalDateTime.of(2026, 11, 30, 0, 0);
        task.setUpdatedAt(created);       // an MP updateById would write this old value back, freezing ON UPDATE
        when(mapper.advanceProgress(eq(1L), eq(1), anyInt(), any(), any(), any(), any())).thenReturn(1);
        assertTrue(dubbingService.applyEngineSnapshot(task, running(1)));
        assertNotNull(task.getUpdatedAt());
        assertTrue(task.getUpdatedAt().isAfter(created));
        verify(mapper, never()).updateById(any(DubbingTaskDO.class));
    }

    @Test
    void applyEngineSnapshot_completed_releasesLease() {
        DubbingTaskDO task = row(1, 2);
        DubTaskDTO d = new DubTaskDTO();
        d.setStatus(2);
        d.setEpoch(1);
        d.setTitle("T");
        d.setAudioBytes(9L);
        d.setStepTotal(6);
        when(mapper.markCompleted(eq(1L), eq(1), eq("T"), eq(9L), any())).thenReturn(1);
        assertTrue(dubbingService.applyEngineSnapshot(task, d));
        assertEquals(2, task.getStatus());
        assertEquals(6, task.getStepIndex());
        assertEquals(9L, task.getAudioBytes());
        assertNull(task.getLeaseExpiresAt());
    }

    // ========== step 5: task heartbeat renews the lease under the epoch fence ==========
    @Test
    void onEngineHeartbeat_blankOrUnknownToken_404() {
        assertTrue(dubbingService.onEngineHeartbeat("  ", 1, "synth", 0, 0).isEmpty());
        verifyNoInteractions(mapper);                                 // blank token never reaches SQL
        when(mapper.selectOne(any())).thenReturn(null);
        assertTrue(dubbingService.onEngineHeartbeat("deadbeef", 1, "synth", 0, 0).isEmpty());
    }

    @Test
    void onEngineHeartbeat_staleEpoch_409WithoutRenew() {
        when(mapper.selectOne(any())).thenReturn(row(1, 5));          // leaseEpoch = 1
        assertNull(dubbingService.onEngineHeartbeat("tok", 0, "synth", 2, 9));
        assertNull(dubbingService.onEngineHeartbeat("tok", null, "synth", 2, 9));
        verify(mapper, never()).renewLease(any(), anyInt(), any(), any(), any());
    }

    @Test
    void onEngineHeartbeat_currentEpoch_renewsAndRecordsProgress() {
        when(mapper.selectOne(any())).thenReturn(row(1, 5));
        when(dubbingProperties.getLeaseTtlS()).thenReturn(90);
        ArgumentCaptor<LocalDateTime> until = ArgumentCaptor.forClass(LocalDateTime.class);
        ArgumentCaptor<String> progress = ArgumentCaptor.forClass(String.class);
        when(mapper.renewLease(eq(1L), eq(1), until.capture(), any(), progress.capture())).thenReturn(1);

        Map<String, Object> resp = dubbingService.onEngineHeartbeat("tok", 1, "synth", 12, 40);

        long ttl = Duration.between(LocalDateTime.now(ZoneOffset.UTC), until.getValue()).getSeconds();
        assertTrue(ttl > 85 && ttl <= 90, "lease extended by leaseTtlS, got " + ttl);
        assertTrue(progress.getValue().contains("\"step\":\"synth\""));
        assertTrue(progress.getValue().contains("\"units_done\":12"));
        assertEquals(until.getValue().toString(), resp.get("lease_expires_at"));
    }

    @Test
    void onEngineHeartbeat_rowFlippedUnderUs_409() {
        when(mapper.selectOne(any())).thenReturn(row(1, 5));
        when(dubbingProperties.getLeaseTtlS()).thenReturn(90);
        when(mapper.renewLease(any(), anyInt(), any(), any(), any())).thenReturn(0);   // terminal / lease just flipped
        assertNull(dubbingService.onEngineHeartbeat("tok", 1, "synth", 12, 40));
    }

    // ========== helpers: a dubbing_task row as loaded from DB (epoch 1, lease held) ==========
    private static DubbingTaskDO row(int status, int stepIndex) {
        DubbingTaskDO t = new DubbingTaskDO();
        t.setId(1L);
        t.setUserId(USER_ID);
        t.setEngineTaskId("1");
        t.setStatus(status);
        t.setStepIndex(stepIndex);
        t.setStepTotal(6);
        t.setKind("audio");
        t.setUrl("https://example.com/ep.mp3");
        t.setCallbackToken("tok");
        t.setLeaseEpoch(1);
        t.setLeaseExpiresAt(LocalDateTime.now(ZoneOffset.UTC).plusSeconds(90));
        return t;
    }

    private static DubTaskDTO running(int stepIndex) {
        DubTaskDTO d = new DubTaskDTO();
        d.setStatus(1);
        d.setEpoch(1);
        d.setStepIndex(stepIndex);
        return d;
    }

    private static EngineInstanceDO inst() {
        EngineInstanceDO inst = new EngineInstanceDO();
        inst.setInstanceId("h:18000");
        inst.setHost("h");
        inst.setPort(18000);
        return inst;
    }

    /** mock the dispatch chain: POST → uri(absolute) → contentType → body → retrieve */
    private RestClient.RequestBodySpec mockDispatchChain() {
        RestClient.RequestBodyUriSpec uriSpec = mock(RestClient.RequestBodyUriSpec.class);
        RestClient.RequestBodySpec bodySpec = mock(RestClient.RequestBodySpec.class);
        when(engineDispatch.post()).thenReturn(uriSpec);
        when(uriSpec.uri(any(URI.class))).thenReturn(bodySpec);
        when(bodySpec.headers(any())).thenReturn(bodySpec);
        when(bodySpec.contentType(MediaType.APPLICATION_JSON)).thenReturn(bodySpec);
        when(bodySpec.body(any(Object.class))).thenReturn(bodySpec);
        return bodySpec;
    }
}

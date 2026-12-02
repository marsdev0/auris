// Copyright (c) 2026 marsdev0
// Licensed under the MIT License. See the LICENSE file for details.
package com.mars.auris.ai.dubbing.service;

import com.baomidou.mybatisplus.core.MybatisConfiguration;
import com.baomidou.mybatisplus.core.metadata.TableInfoHelper;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.mars.auris.ai.byok.model.DubbingGrant;
import com.mars.auris.ai.byok.service.ByokService;
import com.mars.auris.ai.config.StorageProperties;
import com.mars.auris.ai.dubbing.config.DubbingProperties;
import com.mars.auris.ai.dubbing.entity.DubbingTaskDO;
import com.mars.auris.ai.dubbing.mapper.DubbingTaskMapper;
import com.mars.auris.ai.dubbing.model.engine.DubTaskDTO;
import com.mars.auris.ai.dubbing.model.request.DubbingSubmitReq;
import com.mars.auris.ai.engine.EngineClient;
import com.mars.auris.ai.error.AIErrorCode;
import com.mars.auris.ai.model.EngineResp;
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
import org.springframework.core.ParameterizedTypeReference;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.http.MediaType;
import org.springframework.web.client.RestClient;
import org.springframework.web.client.RestClientResponseException;
import software.amazon.awssdk.services.s3.presigner.S3Presigner;

import java.time.LocalDateTime;
import java.util.HashMap;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.doAnswer;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;

/**
 * DubbingService unit test (P13 D3): submitUrl — BYOK gate ordering, byok body forwarding, snapshot persistence,
 * uk idempotent reuse, callback_url issuance; P13-D3 write-back — callback token lookup and monotonic guard.
 * Asset paths are not covered.
 *
 * @author geyan
 * @date 2026/11/11
 */
@ExtendWith(MockitoExtension.class)
class DubbingServiceTest {

    private static final Long USER_ID = 7L;

    private static final ObjectMapper JSON = new ObjectMapper();

    @Mock
    private DubbingTaskMapper mapper;

    @Mock
    private RestClient engineSubmit;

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
        verifyNoInteractions(engineSubmit);
    }

    // ========== happy path: byok travels on the engine hop, snapshot lands on the row ==========

    @Test
    void submitUrl_happyPath_sendsByokBodyAndPersistsSnapshot() throws Exception {
        Map<String, Object> byokBody = new HashMap<>();
        byokBody.put("user_id", USER_ID);
        DubbingGrant grant = new DubbingGrant(byokBody, "{\"llm\":{\"config_id\":9}}");
        when(byokService.resolveForDubbing(USER_ID)).thenReturn(grant);
        doAnswer(inv -> {
            ((DubbingTaskDO) inv.getArgument(0)).setId(123L);
            return 1;
        }).when(mapper).insert(any(DubbingTaskDO.class));
        RestClient.RequestBodySpec bodySpec = mockEngineSubmitOk("e123abc");
        when(dubbingProperties.getCallbackUrl()).thenReturn("http://ai:8081");

        SubmitTaskResp resp = dubbingService.submitUrl(USER_ID, "https://example.com/ep.mp3");

        assertEquals("123", resp.getRecordId());
        // byok forwarded by reference on the inner-network hop
        ArgumentCaptor<Object> bodyCaptor = ArgumentCaptor.forClass(Object.class);
        verify(bodySpec).body(bodyCaptor.capture());
        @SuppressWarnings("unchecked")
        Map<String, Object> body = (Map<String, Object>) bodyCaptor.getValue();
        assertEquals("https://example.com/ep.mp3", body.get("url"));
        assertSame(byokBody, body.get("byok"));
        // snapshot persisted on the row
        ArgumentCaptor<DubbingTaskDO> insertCaptor = ArgumentCaptor.forClass(DubbingTaskDO.class);
        verify(mapper).insert(insertCaptor.capture());
        assertEquals("{\"llm\":{\"config_id\":9}}", insertCaptor.getValue().getConfigSnapshot());
        verify(mapper).updateById(any(DubbingTaskDO.class));
        // P13-D3: callback_url carries the row's own token (capability URL), token is 32 hex
        String callbackUrl = (String) body.get("callback_url");
        assertTrue(callbackUrl.startsWith("http://ai:8081/internal/dubbing/event?token="));
        String token = callbackUrl.substring(callbackUrl.indexOf('=') + 1);
        assertEquals(32, token.length());
        assertEquals(token, insertCaptor.getValue().getCallbackToken());
    }

    // ========== engine reject: row marked failed and trace kept ==========

    @Test
    void submitUrl_engineRejects_marksRowFailed() {
        when(byokService.resolveForDubbing(USER_ID)).thenReturn(new DubbingGrant(new HashMap<>(), "{}"));
        doAnswer(inv -> {
            ((DubbingTaskDO) inv.getArgument(0)).setId(555L);
            return 1;
        }).when(mapper).insert(any(DubbingTaskDO.class));
        mockEngineSubmitThrow(new RestClientResponseException(
                "engine 500", 500, "Internal Server Error", null, null, null));

        assertThrows(AurisException.class,
                () -> dubbingService.submitUrl(USER_ID, "https://example.com/ep.mp3"));

        ArgumentCaptor<DubbingTaskDO> captor = ArgumentCaptor.forClass(DubbingTaskDO.class);
        verify(mapper).updateById(captor.capture());
        assertEquals(3, captor.getValue().getStatus());   // FAILED
    }

    // ========== uk idempotency: existing row reused, engine never called again ==========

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
        verifyNoInteractions(engineSubmit);
    }

    // ========== P13-D3 callback (push): token locates the row = auth ==========

    @Test
    void onEngineEvent_unknownToken_404WithoutWrite() {
        when(mapper.selectOne(any())).thenReturn(null);

        AurisException ex = assertThrows(AurisException.class,
                () -> dubbingService.onEngineEvent("deadbeef", new DubTaskDTO()));

        assertEquals(AIErrorCode.TASK_NOT_FOUND.getCode(), ex.getCode());
        verify(mapper, never()).updateById(any(DubbingTaskDO.class));
    }

    @Test
    void onEngineEvent_blankToken_404WithoutQuery() {
        assertThrows(AurisException.class, () -> dubbingService.onEngineEvent("  ", new DubTaskDTO()));
        verifyNoInteractions(mapper);   // blank token never reaches SQL
    }

    // ========== P13-D3 monotonic guard (shared by push and pull) ==========

    @Test
    void applyEngineSnapshot_dbTerminal_ignoresEverything() {
        DubbingTaskDO task = row(2, 6);   // COMPLETED
        DubTaskDTO d = new DubTaskDTO();
        d.setStatus(1);                   // late RUNNING snapshot
        d.setStageIndex(2);

        assertFalse(dubbingService.applyEngineSnapshot(task, d));

        assertEquals(2, task.getStatus());
        verify(mapper, never()).updateById(any(DubbingTaskDO.class));
    }

    @Test
    void applyEngineSnapshot_stageIndexNeverDecreases() {
        DubbingTaskDO task = row(1, 4);
        DubTaskDTO d = new DubTaskDTO();
        d.setStatus(1);
        d.setStageIndex(2);               // replayed / out-of-order old snapshot

        assertTrue(dubbingService.applyEngineSnapshot(task, d));

        assertEquals(4, task.getStageIndex());
    }

    @Test
    void applyEngineSnapshot_writesUpdatedAtExplicitly() {
        DubbingTaskDO task = row(1, 0);
        LocalDateTime created = LocalDateTime.of(2026, 11, 30, 0, 0);
        task.setUpdatedAt(created);       // MP updateById would write this old value back, freezing ON UPDATE
        DubTaskDTO d = new DubTaskDTO();
        d.setStatus(1);
        d.setStageIndex(1);

        dubbingService.applyEngineSnapshot(task, d);

        assertNotNull(task.getUpdatedAt());
        assertTrue(task.getUpdatedAt().isAfter(created));
        verify(mapper).updateById(task);
    }

    // ========== helpers: a dubbing_task row as loaded from DB ==========

    private static DubbingTaskDO row(int status, int stageIndex) {
        DubbingTaskDO t = new DubbingTaskDO();
        t.setId(1L);
        t.setUserId(USER_ID);
        t.setEngineTaskId("e1");
        t.setStatus(status);
        t.setStageIndex(stageIndex);
        t.setStageTotal(6);
        t.setCallbackToken("tok");
        return t;
    }

    // ========== helpers: mock the engine submit chain (JSON body + PTR unwrap) ==========

    private RestClient.RequestBodySpec mockEngineSubmitOk(String engineTaskId) throws Exception {
        RestClient.RequestBodySpec bodySpec = mockEngineSubmitBase();
        RestClient.ResponseSpec responseSpec = mock(RestClient.ResponseSpec.class);
        when(bodySpec.retrieve()).thenReturn(responseSpec);
        JsonNode data = JSON.readTree("{\"task_id\":\"" + engineTaskId + "\"}");
        when(responseSpec.body(any(ParameterizedTypeReference.class)))
                .thenReturn(new EngineResp<>(0, "success", data));
        return bodySpec;
    }

    private void mockEngineSubmitThrow(RuntimeException ex) {
        RestClient.RequestBodySpec bodySpec = mockEngineSubmitBase();
        when(bodySpec.retrieve()).thenThrow(ex);
    }

    private RestClient.RequestBodySpec mockEngineSubmitBase() {
        RestClient.RequestBodyUriSpec uriSpec = mock(RestClient.RequestBodyUriSpec.class);
        RestClient.RequestBodySpec bodySpec = mock(RestClient.RequestBodySpec.class);
        when(engineSubmit.post()).thenReturn(uriSpec);
        when(uriSpec.uri("/v1/dubbing/task")).thenReturn(bodySpec);
        when(bodySpec.contentType(MediaType.APPLICATION_JSON)).thenReturn(bodySpec);
        when(bodySpec.body(any(Object.class))).thenReturn(bodySpec);
        return bodySpec;
    }
}

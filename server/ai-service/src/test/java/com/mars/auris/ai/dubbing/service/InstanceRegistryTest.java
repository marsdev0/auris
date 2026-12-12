// Copyright (c) 2026 marsdev0
// Licensed under the MIT License. See the LICENSE file for details.
package com.mars.auris.ai.dubbing.service;

import com.baomidou.mybatisplus.core.MybatisConfiguration;
import com.baomidou.mybatisplus.core.conditions.Wrapper;
import com.baomidou.mybatisplus.core.metadata.TableInfoHelper;
import com.mars.auris.ai.dubbing.config.DubbingProperties;
import com.mars.auris.ai.dubbing.entity.EngineInstanceDO;
import com.mars.auris.ai.dubbing.mapper.EngineInstanceMapper;
import org.apache.ibatis.builder.MapperBuilderAssistant;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.ArgumentCaptor;
import org.mockito.InjectMocks;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;

import java.time.LocalDateTime;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.ArgumentMatchers.isNull;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

/**
 * InstanceRegistry unit test (P13-D2 step 3): the status column has exactly two values, NORMAL / ISOLATED,
 * written only by isolate / restore; liveness is derived from heartbeat_at at pick time — there is no STALE.
 * <ul>
 *   register first time   → insert, slots_free defaults to capacity, status left to the table default (NORMAL);
 *   register again        → host/port/capacity/version/heartbeat_at refreshed, status untouched (ISOLATED survives);
 *   heartbeat             → only slots_free + heartbeat_at (dedicated UPDATE, cannot touch status); unknown id → false;
 *   pick                  → NORMAL ∧ heartbeat_at within ttl ∧ slots_free > 0, ORDER BY slots_free DESC LIMIT 1;
 *   isolate / restore     → status + heartbeat_at only.
 * </ul>
 *
 * @author geyan
 * @date 2026/12/12
 */
@ExtendWith(MockitoExtension.class)
class InstanceRegistryTest {

    private static final String ID = "127.0.0.1:18000";

    @Mock
    private EngineInstanceMapper mapper;
    @Mock
    private DubbingProperties props;
    @InjectMocks
    private InstanceRegistry registry;

    @BeforeAll
    static void initLambdaCache() {
        // pick / setStatus build lambda wrappers on EngineInstanceDO; plain unit test has no SqlSessionFactory
        TableInfoHelper.initTableInfo(new MapperBuilderAssistant(new MybatisConfiguration(), ""), EngineInstanceDO.class);
    }

    private static EngineInstanceDO request() {
        EngineInstanceDO req = new EngineInstanceDO();
        req.setInstanceId(ID);
        req.setHost("127.0.0.1");
        req.setPort(18000);
        req.setCapacity(2);
        req.setVersion("0.1.0");
        return req;
    }

    @Test
    void register_firstTime_insertsWithCapacityAsSlotsFreeAndLeavesStatusToDefault() {
        when(mapper.selectById(ID)).thenReturn(null);

        registry.register(request());

        ArgumentCaptor<EngineInstanceDO> inserted = ArgumentCaptor.forClass(EngineInstanceDO.class);
        verify(mapper).insert(inserted.capture());
        assertThat(inserted.getValue().getSlotsFree()).isEqualTo(2);        // 表默认 0:不补则第一次心跳前不可派
        assertThat(inserted.getValue().getHeartbeatAt()).isNotNull();
        assertThat(inserted.getValue().getStatus()).isNull();              // 不显式写,取表默认 NORMAL
        verify(mapper, never()).updateById(any(EngineInstanceDO.class));
    }

    @Test
    void register_firstTime_keepsExplicitSlotsFree() {
        when(mapper.selectById(ID)).thenReturn(null);
        EngineInstanceDO req = request();
        req.setSlotsFree(1);

        registry.register(req);

        ArgumentCaptor<EngineInstanceDO> inserted = ArgumentCaptor.forClass(EngineInstanceDO.class);
        verify(mapper).insert(inserted.capture());
        assertThat(inserted.getValue().getSlotsFree()).isEqualTo(1);
    }

    @Test
    void register_existingIsolated_staysIsolatedAndRefreshesContactFields() {
        EngineInstanceDO existing = new EngineInstanceDO();
        existing.setInstanceId(ID);
        existing.setStatus("ISOLATED");
        existing.setHost("10.0.0.9");                                      // 旧地址
        when(mapper.selectById(ID)).thenReturn(existing);

        registry.register(request());                                      // 404 后重注册 / 换地址

        ArgumentCaptor<EngineInstanceDO> updated = ArgumentCaptor.forClass(EngineInstanceDO.class);
        verify(mapper).updateById(updated.capture());
        assertThat(updated.getValue().getStatus()).isEqualTo("ISOLATED"); // 隔离不能被重注册冲掉
        assertThat(updated.getValue().getHost()).isEqualTo("127.0.0.1");
        assertThat(updated.getValue().getPort()).isEqualTo(18000);
        assertThat(updated.getValue().getCapacity()).isEqualTo(2);
        assertThat(updated.getValue().getVersion()).isEqualTo("0.1.0");
        assertThat(updated.getValue().getHeartbeatAt()).isNotNull();
        verify(mapper, never()).insert(any(EngineInstanceDO.class));
    }

    @Test
    void heartbeat_unknownInstance_returnsFalseWithoutWriting() {
        when(mapper.selectById(ID)).thenReturn(null);

        assertThat(registry.heartbeat(ID, 1)).isFalse();                   // 404 → engine 重注册

        verify(mapper, never()).updateHeartbeat(any(), org.mockito.ArgumentMatchers.anyInt(), any());
    }

    @Test
    void heartbeat_knownInstance_writesOnlySlotsAndHeartbeatAt() {
        when(mapper.selectById(ID)).thenReturn(new EngineInstanceDO());

        assertThat(registry.heartbeat(ID, 1)).isTrue();

        verify(mapper).updateHeartbeat(eq(ID), eq(1), any(LocalDateTime.class));   // 定向 UPDATE,碰不到 status
    }

    @Test
    void pick_filtersNormalFreshAndFree_thenMostFreeFirst() {
        when(props.getLeaseTtlS()).thenReturn(90);
        EngineInstanceDO inst = new EngineInstanceDO();
        when(mapper.selectOne(any())).thenReturn(inst);

        assertThat(registry.pick()).isSameAs(inst);

        @SuppressWarnings("unchecked")
        ArgumentCaptor<Wrapper<EngineInstanceDO>> q = ArgumentCaptor.forClass(Wrapper.class);
        verify(mapper).selectOne(q.capture());
        String sql = q.getValue().getSqlSegment();
        assertThat(sql).contains("status").contains("heartbeat_at").contains("slots_free")
                .contains("ORDER BY slots_free DESC").contains("LIMIT 1");
    }

    @Test
    void decSlots_trueOnlyWhenExactlyOneRowAffected() {
        when(mapper.decSlots(ID)).thenReturn(1);
        assertThat(registry.decSlots(ID)).isTrue();
        when(mapper.decSlots(ID)).thenReturn(0);                           // slots_free 已为 0:CAS 失败
        assertThat(registry.decSlots(ID)).isFalse();
    }

    @Test
    void isolate_writesStatusAndHeartbeatAtOnly() {
        registry.isolate(ID);

        @SuppressWarnings("unchecked")
        ArgumentCaptor<Wrapper<EngineInstanceDO>> u = ArgumentCaptor.forClass(Wrapper.class);
        verify(mapper).update(isNull(), u.capture());
        String set = u.getValue().getSqlSet();
        assertThat(set).contains("status=").contains("heartbeat_at=").doesNotContain("slots_free");
    }
}

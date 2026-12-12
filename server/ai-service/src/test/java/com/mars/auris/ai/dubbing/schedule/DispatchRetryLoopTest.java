// Copyright (c) 2026 marsdev0
// Licensed under the MIT License. See the LICENSE file for details.
package com.mars.auris.ai.dubbing.schedule;

import com.mars.auris.ai.dubbing.config.DubbingProperties;
import com.mars.auris.ai.dubbing.entity.EngineInstanceDO;
import com.mars.auris.ai.dubbing.mapper.DubbingTaskMapper;
import com.mars.auris.ai.dubbing.service.DubbingService;
import com.mars.auris.ai.dubbing.service.InstanceRegistry;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.InjectMocks;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;
import org.springframework.test.util.ReflectionTestUtils;

import java.time.LocalDateTime;
import java.util.List;
import java.util.concurrent.Executor;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.atomic.AtomicInteger;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

/**
 * DispatchRetryLoop unit test (P13-D2 step 4 + e0de0f7 async dispatch): the slots_free give-back rule —
 * "扣了没派出去就还,没扣到就别动".
 * <ul>
 *   decSlots failed            → releaseToInit, NO incSlots (nothing was deducted);
 *   dispatch false / throws    → releaseToInit + incSlots;
 *   executor saturated         → releaseToInit + incSlots, stop the round;
 *   dispatch accepted          → markDispatched, NO incSlots.
 * </ul>
 * The slot truth comes from the engine heartbeat (≤30 s); incSlots only shortens the window after a failed dispatch.
 *
 * @author geyan
 * @date 2026/12/12
 */
@ExtendWith(MockitoExtension.class)
class DispatchRetryLoopTest {

    private static final Long TASK_ID = 1001L;
    private static final Long TASK_ID_2 = 1002L;
    private static final int EPOCH = 3;
    private static final String INSTANCE = "127.0.0.1:18000";

    @Mock
    private DubbingTaskMapper mapper;
    @Mock
    private InstanceRegistry registry;
    @Mock
    private DubbingService dubbingService;
    @Mock
    private DubbingProperties props;
    @InjectMocks
    private DispatchRetryLoop loop;

    @BeforeEach
    void setUp() {
        // 同步执行器:dispatch 在当前线程跑,断言不需要等待
        ReflectionTestUtils.setField(loop, "dispatchExecutor", (Executor) Runnable::run);
    }

    private EngineInstanceDO instance() {
        EngineInstanceDO inst = new EngineInstanceDO();
        inst.setInstanceId(INSTANCE);
        return inst;
    }

    /** claim 成功、拿到 epoch 之前的公共桩 */
    private void stubClaim(EngineInstanceDO inst) {
        when(props.getMaxAttempt()).thenReturn(3);
        when(props.getLeaseTtlS()).thenReturn(90);
        when(mapper.selectInitIds(50, 3)).thenReturn(List.of(TASK_ID));
        when(registry.pick()).thenReturn(inst);
        when(mapper.claimDispatch(eq(TASK_ID), any(LocalDateTime.class), any(LocalDateTime.class))).thenReturn(1);
        when(mapper.leaseEpochOf(TASK_ID)).thenReturn(EPOCH);
    }

    @Test
    void decSlotsFails_releasesWithoutInc() {
        stubClaim(instance());
        when(registry.decSlots(INSTANCE)).thenReturn(false);   // 别的 ai 刚拿走最后一个槽

        loop.dispatchPending();

        verify(mapper).releaseToInit(TASK_ID, EPOCH);
        verify(registry, never()).incSlots(any());              // 没扣过,不能还
        verify(dubbingService, never()).dispatch(any(), any(), anyInt());
        verify(mapper, never()).markDispatched(any(), any(), anyInt());
    }

    @Test
    void dispatchReturnsFalse_releasesAndReturnsSlot() {
        stubClaim(instance());
        when(registry.decSlots(INSTANCE)).thenReturn(true);
        when(dubbingService.dispatch(any(), eq(TASK_ID), eq(EPOCH))).thenReturn(false);   // 503 busy / 不可达

        loop.dispatchPending();

        verify(mapper).releaseToInit(TASK_ID, EPOCH);
        verify(registry).incSlots(INSTANCE);
        verify(mapper, never()).markDispatched(any(), any(), anyInt());
    }

    @Test
    void dispatchThrows_releasesAndReturnsSlot() {
        stubClaim(instance());
        when(registry.decSlots(INSTANCE)).thenReturn(true);
        when(dubbingService.dispatch(any(), eq(TASK_ID), eq(EPOCH))).thenThrow(new RuntimeException("boom"));

        loop.dispatchPending();

        verify(mapper).releaseToInit(TASK_ID, EPOCH);
        verify(registry).incSlots(INSTANCE);
        verify(mapper, never()).markDispatched(any(), any(), anyInt());
    }

    @Test
    void executorSaturated_releasesReturnsSlotAndStopsRound() {
        when(props.getMaxAttempt()).thenReturn(3);
        when(props.getLeaseTtlS()).thenReturn(90);
        when(mapper.selectInitIds(50, 3)).thenReturn(List.of(TASK_ID, TASK_ID_2));
        when(registry.pick()).thenReturn(instance());
        when(mapper.claimDispatch(eq(TASK_ID), any(LocalDateTime.class), any(LocalDateTime.class))).thenReturn(1);
        when(mapper.leaseEpochOf(TASK_ID)).thenReturn(EPOCH);
        when(registry.decSlots(INSTANCE)).thenReturn(true);
        ReflectionTestUtils.setField(loop, "dispatchExecutor", (Executor) task -> {
            throw new RejectedExecutionException("queue full");
        });

        loop.dispatchPending();

        verify(mapper).releaseToInit(TASK_ID, EPOCH);
        verify(registry).incSlots(INSTANCE);
        verify(registry, times(1)).pick();                      // return:第二个 id 不再处理
        verify(dubbingService, never()).dispatch(any(), any(), anyInt());
    }

    @Test
    void dispatchAccepted_marksDispatchedWithoutInc() {
        stubClaim(instance());
        when(registry.decSlots(INSTANCE)).thenReturn(true);
        when(dubbingService.dispatch(any(), eq(TASK_ID), eq(EPOCH))).thenReturn(true);      // 202 收下

        loop.dispatchPending();

        verify(mapper).markDispatched(TASK_ID, INSTANCE, EPOCH);
        verify(registry, never()).incSlots(any());              // 槽本就该占
        verify(mapper, never()).releaseToInit(any(), anyInt());
    }

    @Test
    void executorUsedForDispatch_notInline() {
        stubClaim(instance());
        when(registry.decSlots(INSTANCE)).thenReturn(true);
        AtomicInteger submitted = new AtomicInteger();   // 执行器只提交不执行:dispatch 永远不会被调,所以不能给它打桩(严格模式会报 UnnecessaryStubbing)
        ReflectionTestUtils.setField(loop, "dispatchExecutor", (Executor) task -> {
            submitted.incrementAndGet();                        // 只提交不执行:验证派单不阻塞调度循环
        });

        loop.dispatchPending();

        verify(mapper, never()).markDispatched(any(), any(), anyInt());   // 未执行 → 未标记
        org.assertj.core.api.Assertions.assertThat(submitted.get()).isEqualTo(1);
    }
}

package com.mars.auris.ai.dubbing.config;

import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.Executor;
import java.util.concurrent.ThreadFactory;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * @author geyan
 * @date 2026/12/12
 */
@Configuration
public class DubbingExecutorConfig {

    @Bean(value = "dubbingDispatchExecutor", destroyMethod = "shutdown")
    public Executor dubbingDispatchExecutor() {
        AtomicInteger seq = new AtomicInteger(1);
        ThreadPoolExecutor executor = new ThreadPoolExecutor(4, 8, 60, TimeUnit.SECONDS, new ArrayBlockingQueue<>(32), new ThreadFactory() {
            @Override
            public Thread newThread(Runnable r) {
                Thread t = new Thread(r, "dubbing-dispatch-thread" + seq.getAndIncrement());
                t.setDaemon(false);
                return t;
            }
        }, new ThreadPoolExecutor.AbortPolicy());
        executor.allowCoreThreadTimeOut(true);
        return executor;
    }
}

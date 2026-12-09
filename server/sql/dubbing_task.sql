-- P12-D6 配音任务表(D3 A.7 基线 + D4/D5 演化:kind 双形态/动态 step_total)
CREATE TABLE IF NOT EXISTS `dubbing_task`
(
    `id`             BIGINT        NOT NULL COMMENT '雪花ID(对外 taskId)',
    `user_id`        BIGINT        NOT NULL COMMENT '提交用户,数据隔离键',
    `engine_task_id` VARCHAR(64)            DEFAULT NULL COMMENT 'engine 任务ID(uuid hex),追溯用',
    `url`            VARCHAR(1024) NOT NULL COMMENT '来源URL',
    `title`          VARCHAR(256)           DEFAULT NULL COMMENT '展示名(下载完成后回填)',
    `kind`           VARCHAR(8)    NOT NULL DEFAULT 'audio' COMMENT 'audio|video(D5 双形态)',
    `status`         TINYINT       NOT NULL DEFAULT 0 COMMENT '0-init 1-running 2-completed 3-failed',
    `step_index`     INT           NOT NULL DEFAULT 0 COMMENT '当前step(0起)',
    `step_total`     INT           NOT NULL DEFAULT 6 COMMENT '音频6/视频8,首次轮询以engine回包校准',
    `audio_bytes`    BIGINT                 DEFAULT NULL COMMENT '产物大小(完成时填;video任务为mp4大小)',
    `error_msg`      VARCHAR(512)           DEFAULT NULL COMMENT '失败原因(超长截断)',
    `created_at`     DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `updated_at`     DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    KEY `idx_user_created` (`user_id`, `created_at`),
    KEY `idx_user_url_status` (`user_id`, `url`(255), `status`)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4 COMMENT = '配音任务(播客/视频)';

-- ---------------------------------------------------------------------------
-- 存量库迁移(2026-10-26 幂等改造,加 url_hash 唯一键)。
-- 基线之后的演进增量,老表新库都按序执行:回填/去重对空表是空操作;
-- 已执行过的语句重复跑会报 Duplicate column/key exists,跳过该句即可。
-- ---------------------------------------------------------------------------
ALTER TABLE dubbing_task
    ADD COLUMN url_hash CHAR(32) NOT NULL DEFAULT ''
        COMMENT 'url 的 md5 hex,幂等判重键(与存储的截断 url 同源)' AFTER url;
UPDATE dubbing_task
SET url_hash = MD5(url)
WHERE url_hash = '';
-- 存量同 user 同 url 可能有多行(旧判重只挡在途),保留最新一条,否则唯一键建不上
DELETE t1
FROM dubbing_task t1
         JOIN dubbing_task t2 ON t1.user_id = t2.user_id AND t1.url_hash = t2.url_hash AND t1.id < t2.id;
ALTER TABLE dubbing_task
    ADD UNIQUE KEY uk_user_url_hash (user_id, url_hash),
    DROP KEY idx_user_url_status;

-- ---------------------------------------------------------------------------
-- P13 D3 (2026-11-11): BYOK 配置快照——任务记住当时用的配置(config_id+关键参数,无 api_key)。
-- 换 key/换模型后,历史任务的复现与排障不受影响(方案 §2.7)。
-- ---------------------------------------------------------------------------
ALTER TABLE dubbing_task
    ADD COLUMN config_snapshot JSON DEFAULT NULL
        COMMENT 'BYOK 配置快照(P13):各域 config_id/provider/model,排障与复现用' AFTER error_msg;


ALTER TABLE dubbing_task
    ADD COLUMN callback_token CHAR(32) DEFAULT NULL COMMENT 'engine 回调凭据(capability URL),终态后失效',
    ADD INDEX idx_callback_token (callback_token);

-- P13-D2 改名:stage → step(与 engine 枚举 Step/VStep、API 字段 step_index/step_total 对齐)。已有库执行一次;新库由上面的 CREATE 直接建对。
ALTER TABLE dubbing_task
    CHANGE COLUMN stage_index step_index INT NOT NULL DEFAULT 0 COMMENT '当前 step(0 起)',
    CHANGE COLUMN stage_total step_total INT NOT NULL DEFAULT 6 COMMENT '音频 6 / 视频 8,首次轮询以 engine 回包校准';



-- ---------------------------------------------------------------------------
-- P13-D2 多实例调度(2026-12-06):控制面派单需要的六个列。已有库执行一次;新库并进上面的 CREATE。
-- engine_instance 表见 engine_instance.sql。
-- ---------------------------------------------------------------------------
ALTER TABLE dubbing_task
    ADD COLUMN engine_instance_id VARCHAR(64) NULL COMMENT '归属实例(engine_instance.id)' AFTER engine_task_id,
    ADD COLUMN lease_epoch        INT         NOT NULL DEFAULT 0 COMMENT '派代次 = fencing token:派单时 +1,回调 / 心跳带回比对' AFTER engine_instance_id,
    ADD COLUMN lease_expires_at   DATETIME    NULL COMMENT '租约到期;NULL = 未派 / 已放回' AFTER lease_epoch,
    ADD COLUMN attempt            INT         NOT NULL DEFAULT 0 COMMENT '真正派出的次数;>= max_attempt 且租约再过期 → FAILED' AFTER lease_expires_at,
#     ADD COLUMN last_event_at      DATETIME    NULL COMMENT '最近心跳 / 事件(可观测;判卡死看 lease_expires_at)' AFTER attempt,
    ADD COLUMN progress           JSON        NULL COMMENT '{"step":..,"units_done":..,"units_total":..}' AFTER last_event_at,
    ADD INDEX idx_status_lease (status, lease_expires_at);
-- 切到多实例调度那天执行一次:老路径留下的在途任务没有派代次,新路径的回写会把它们的事件当旧代次丢弃,
-- 不清理就会永远卡在 RUNNING。挑没有任务在跑的时候切换,然后清掉残留。
-- UPDATE dubbing_task SET status = 3, error_msg = 'superseded by P13-D2 cutover' WHERE status IN (0, 1);

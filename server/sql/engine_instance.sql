CREATE TABLE IF NOT EXISTS `engine_instance`
(
    `id`           VARCHAR(64) PRIMARY KEY COMMENT 'host:port(engine 自报)',
    `host`         VARCHAR(64) NOT NULL,
    `port`         INT         NOT NULL,
    `capacity`     INT         NOT NULL,
    `slots_free`   INT         NOT NULL DEFAULT 0 COMMENT '乐观扣槽,心跳覆盖回真值',
    `status`       VARCHAR(16) NOT NULL DEFAULT 'NORMAL' COMMENT 'NORMAL / ISOLATED(STALE 由 heartbeat_at 派生,不设列)',
    `heartbeat_at` DATETIME    NOT NULL,
    `version`      VARCHAR(32) NULL,
    `created_at`   DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4 COMMENT = 'engine 实例注册表(控制面持有;engine 注册/心跳,ai pick)';

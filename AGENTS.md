# AGENTS.md

语音转文字工作台。三个模块：`engine/`（Python FastAPI，ASR 推理）、`server/`（Java Spring Boot 3 微服务：gateway/user/ai/push + common）、`frontend/`（Vue 3 + TS + Tailwind）。基础设施（MySQL/Redis/Kafka/Nacos）由 `server/compose.yaml` 提供。

## 常用命令

| 操作 | 命令 |
|---|---|
| 基础设施 | `make infra-up` / `make infra-down` |
| Python engine（:18000） | `make run-engine` |
| Java 各服务 | `make run-gateway`(:8080) / `make run-ai`(:8081) / `make run-user`(:8082) / `make run-push`(:8083) |
| 前端（:5173） | `make run-frontend` / `make stop-frontend` |
| Java 测试 / 构建 | `make test-java` / `make build-java`（等价 `cd server && ./mvnw test` / `./mvnw -q verify`） |
| Python 依赖 | `uv add <pkg>` / `uv sync`（加删依赖后记得提交 uv.lock） |

端口速查：engine 18000（第二个本机实例 18010：`PORT=18010 DUB_DIR=data/dubbing-b make run-engine`，配音多实例演练用）· gateway 8080 · ai 8081 · user 8082 · push 8083 · 前端 5173 · nacos 8848 · kafka 9092 · kafka-ui 9000 · rustfs 9100(api)/9101(console)。

## 硬性规则（踩过的坑）

- **修改任何非前端代码（`engine/`、`server/` 等）前必须先向用户说明意图并获批准，未批准只能读不能改**；前端（`frontend/`）可直接修改。
- **Python 一律走 uv，禁止 `pip install`**——会绕过 `uv.lock` 导致环境漂移。
- **engine 必须用 `make run-engine`（即 `python -m engine.main`），禁止裸 `uvicorn engine.main:app`**——后者绕过 `config.py`，落到默认 8000 端口。且必须在仓库根目录运行。
- **engine/sources/router.py 只是本机排障口，业务流量严禁直达 engine**，一律经 ai-service（P4 §2.6）。
- **Kafka 禁止自动建 topic**（broker 已关 auto-create），新 topic 用 `server/kafka-topics-push.sh` 手动创建。
- compose 的 Kafka INTERNAL listener（kafka:29092）是容器网用的；宿主机服务一律连 `localhost:9092`（HOST listener）。
- **JVM 服务默认时区为 UTC**（PushApplication 等显式设置），时间处理勿按本地时区假设。
- 公共 JSON 序列化用 `common` 的 `JsonUtils`（已注册 JavaTimeModule，支持 LocalDateTime）。

## 代码与提交规范

- 代码注释一律中文；文档、commit message 一律英文（开源项目规范）；面向用户的错误消息保持英文。
- 服务默认按多实例/可水平扩展设计：不得把单实例假设固化进链路（直连地址、本地盘状态、进程内存权威）；状态外置（DB/Redis/S3/Kafka）优先。
- commit 遵循 Conventional Commits，scope 按模块：`ai` / `push` / `user` / `gateway` / `web`（前端）/ `engine` / `asr` / `common`。**message 只写一行 subject，不写 body**（why 写进代码注释或设计文档）。
- 一次提交只做一件事：**同一特性跨服务（engine / ai / common）的改动合一个 commit**，scope 用特性域（如 `dubbing` / `auth`）；只有无关改动才拆开。
- Java：Spring Boot 3 + MyBatis-Plus，DO/Mapper/Service/Controller 分层，参考各服务现有结构。
- engine：ASR provider 插件式（`engine/asr/providers/`），新 provider 实现后注册到 service；来源抓取器放 `engine/sources/`。
- 数据库表结构以 `server/sql/*.sql` 为准，新增表记得补 SQL 文件。

## 设计方案文档规范（auris 专项）

- **任何设计方案一律拆成两份文档，不得混写**（用户 2026-11-30 明确要求，以前混在一起显得乱）：
  1. **选型与比较**（`…调研与选型.md`）：问题 → 候选方案 → 机制核实（每条事实标注怎么核的）→ 对比表 → 否决方案及理由 → 决策与切换条件。**不写实现代码。** 参照 `可观测性/P14-D1-提示词管理调研与选型.md`。
  2. **实施步骤**（`…实施步骤.md`）：按 P13-D4 骨架——头部五项（一句话 / 状态 / 前置 / 纪律 / 基线）→ `做完长什么样` → `步骤 0..N` → `改动明细` → `附录 A 行为矩阵 / B 参考实现 / C 不做清单` → `关联`。**只写怎么做，选型引用第一份。** 参照 `可观测性/P14-D2-提示词迁移到Langfuse实施步骤.md`。
- 落点：维护者个人笔记库（Obsidian vault，**不在本仓库内**）的 `05-projects/auris/<模块目录>/`（配音服务 / 可观测性 / byok …），命名沿用 `P<计划>-D<切片>-<标题>.md`（如 `P14-D1-` / `P14-D2-`）；同时在所在目录的 `TODO.md` 登记簿加条目。vault 根目录是机器相关的，放在**不进 git** 的 `.pi/APPEND_SYSTEM.md`（随系统提示注入）；没有它就问用户，不要猜路径。
- 设计方案用**中文**（与仓库内 README 等英文文档规范是两回事）；实施步骤只是方案，**代码改动仍按「硬性规则」另行批准**。

# RAGFlow 本地开发环境启动指南（免构建 / 无内网私服）

> 适用场景：本机**连不上内网私服 Harbor**（`docker build` 会卡在拉基础镜像），于是**不构建**，
> 改用「从另一台已启动成功的机器拷贝现成镜像 + 手工 `docker compose` 拉起 + 手工灌库」的方式启动 RAGFlow 开发环境。
>
> 本文记录的是**绕过** `deploy/build-and-deploy.sh` / `deploy/deploy.sh` 脚本、直接手工操作的全过程与踩过的坑。
> 标准脚本化部署流程见 [README.md](./README.md)。

---

## 目录

- [为什么走这条路](#为什么走这条路)
- [前置条件](#前置条件)
- [一、拷贝现成镜像](#一拷贝现成镜像)
- [二、确保外部网络存在](#二确保外部网络存在)
- [三、启动基础设施 infra](#三启动基础设施-infra)
- [四、启动 api + web + worker](#四启动-api--web--worker)
- [五、初始化数据库 base.sql](#五初始化数据库-basesql)
- [六、验证](#六验证)
- [七、开发模式：改代码后如何生效](#七开发模式改代码后如何生效)
- [八、已知坑（务必先读）](#八已知坑务必先读)
- [九、端口速查](#九端口速查)
- [十、常用命令](#十常用命令)

---

## 为什么走这条路

- `docker build` 的基础镜像来自内网私服 `container-registry.dev.futurefab.cn`（内网 IP `10.16.2.80`）。
- 本机不在内网 / 未连 VPN 时，拉取该 registry 会 `EOF` 失败，构建无法进行。
- 解决办法：**跳过构建**，直接把另一台机器上已经 build 好的 `ragflow:dev`、`ragflow-web:latest` 两个镜像拷过来复用。
  - infra 组件（ES / PostgreSQL / Redis / MinIO）用的是公共镜像，正常 `docker pull` 即可，不需要私服。

---

## 前置条件

| 依赖 | 说明 |
|------|------|
| Docker Desktop | Compose V2（`docker compose version` 可用） |
| 现成镜像 | `ragflow:dev`（≈11.4GB）、`ragflow-web:latest`（≈480MB），来自另一台已成功启动的机器 |
| 外部网络 | `medlinkai-shared`（见下文，不存在则先创建） |
| 磁盘 | ≥ 20GB（镜像 + 数据卷） |

---

## 一、拷贝现成镜像

在**有镜像的那台机器**上导出：

```bash
docker save ragflow:dev        -o ragflow-dev.tar
docker save ragflow-web:latest -o ragflow-web.tar
```

把两个 `.tar` 拷到本机（U 盘 / 网盘 / 内网传输均可），然后在本机导入：

```bash
docker load -i ragflow-dev.tar
docker load -i ragflow-web.tar
```

验证：

```powershell
docker images --format "{{.Repository}}:{{.Tag}}  {{.Size}}" | Select-String ragflow
# ragflow:dev        11.4GB
# ragflow-web:latest 480MB
```

> 注意：镜像标签要和 `deploy/.env.dev` 里的 `RAGFLOW_IMAGE=ragflow:dev`、`RAGFLOW_WEB_IMAGE=ragflow-web:latest` 一致，
> 否则 compose 会试图从仓库拉取或报找不到镜像。

---

## 二、确保外部网络存在

`deploy/docker-compose.yml` 的 `networks.medlinkai-shared` 是 `external: true`，必须预先存在：

```powershell
docker network ls | Select-String medlinkai-shared
# 不存在则：
docker network create medlinkai-shared
```

---

## 三、启动基础设施 infra

ES + PostgreSQL + Redis + MinIO（公共镜像，首次会正常拉取）：

```powershell
docker compose -f deploy/docker-compose.yml --env-file deploy/.env.dev --profile infra up -d
```

> 必须显式带 `--profile infra`，否则 `ragflow-elasticsearch` 等 infra 服务不会被拉起。

等健康检查通过（`postgres` 是 api/worker 的依赖，必须 healthy）：

```powershell
docker ps --format "{{.Names}}`t{{.Status}}" | Select-String ragflow-dev
# ragflow-dev-elasticsearch   ... (healthy)
# ragflow-dev-postgres        ... (healthy)
# ragflow-dev-redis           ... (healthy)
# ragflow-dev-minio           ... (healthy)
```

---

## 四、启动 api + web + worker

```powershell
docker compose -f deploy/docker-compose.yml --env-file deploy/.env.dev --profile infra --profile api --profile worker up -d
```

角色划分（api 与 worker 共用 `ragflow:dev` 镜像，靠启动参数区分）：

| 服务 | 启动参数 | 职责 |
|------|---------|------|
| `ragflow-api` | `--disable-taskexecutor` | nginx + ragflow_server，不含任务执行器 |
| `ragflow-worker` | `--disable-webserver` | 只跑 task_executor |
| `ragflow-web` | （Dockerfile.web 产物） | 轻量 nginx：静态文件 + 反代到 api |

> ⚠️ **冷启动时 api 可能崩溃循环**（见[第八节坑 2](#82-api-崩溃循环-init_database_tables-抢锁)）。
> 如果 api 没 healthy，**先等 worker healthy**，再对 api 单独 `--force-recreate` 一次即可恢复，别急着反复 `up -d`。

---

## 五、初始化数据库 base.sql

api / worker 启动时只 `init_database_tables` **建表 + 迁移**，不灌任何业务数据（`tenant` / `user` / `knowledgebase` / `tenant_llm` 等全是空的）。
`deploy/sql/base.sql` 是仓库里维护的开发**种子快照**（一份 PostgreSQL 数据 dump），需要手工灌一次：

```powershell
# 1) 把文件拷进 postgres 容器（避免 PowerShell 管道对 2.5MB UTF-8 文件的编码/引号破坏）
docker cp deploy/sql/base.sql ragflow-dev-postgres:/tmp/base.sql

# 2) 用 psql -f 执行（ON_ERROR_STOP=1 保证出错即回滚，原子性）
docker exec -e PGCLIENTENCODING=UTF8 ragflow-dev-postgres `
  psql -U rag_flow -d rag_flow -q -v ON_ERROR_STOP=1 -f /tmp/base.sql

# 3) 清理
docker exec ragflow-dev-postgres rm -f /tmp/base.sql
```

- 文件结构：`BEGIN;` → 一堆 `INSERT INTO ...` → `SELECT pg_catalog.setval('public.tenant_llm_id_seq', ...)` → `COMMIT;`。
- 末尾的 `setval` 很重要：因为种子数据里 `tenant_llm` 显式指定了 `id`，必须把序列推上去，否则之后新建模型会主键冲突。
- **幂等性**：整包在事务里，任一行冲突（重复主键）就会整体回滚、什么都不写入。所以要在**空库**上执行（新建数据卷 / 干净状态）。
- 灌完应看到（大致）：

| 表 | 行数 |
|---|---|
| tenant | 7 |
| user | 7 |
| user_tenant | 7 |
| tenant_llm | 417 |
| knowledgebase | 25 |
| api_token | 5 |
| document | 0（正常：文档正文/向量在 ES/MinIO，不在此快照） |

> ⚠️ `base.sql` 内含真实 API key 与密码哈希等**开发用敏感种子**，仅供本地 / dev 环境，切勿用于生产。

---

## 六、验证

```powershell
# 所有容器 healthy
docker ps --format "{{.Names}}`t{{.Status}}" | Select-String ragflow-dev

# API 健康检查（宿主机端口 19380）
curl.exe -s http://localhost:19380/v1/system/healthz

# Web 前端（宿主机端口 18080）
curl.exe -s -o NUL -w "%{http_code}" http://localhost:18080/
```

浏览器打开 `http://localhost:18080` 即可登录；种子里的 7 个用户邮箱见 `deploy/sql/base.sql` 的 `user` 表（如 `medlinkai@futurefab.ai`、`weixiaofeng@futurefab.ai` 等）。

---

## 七、开发模式：改代码后如何生效

`docker-compose.yml` 把后端源码目录 **bind-mount** 进了 api 和 worker 容器，改代码后**只需重启容器**（不需要重建镜像）：

挂载的后端源码目录（10 个）：

```
../api  ../rag  ../agent  ../deepdoc  ../common
../graphrag  ../agentic_reasoning  ../conf  ../plugin  ../memory
```

外加两个文件挂载：

- `./service_conf.yaml.template:/ragflow/conf/service_conf.yaml.template`（启动时被渲染）
- `./entrypoint.sh:/ragflow/entrypoint.sh:ro`（**修补版 entrypoint**，见第八节坑 1）

生效方式：

```powershell
# 改完后端代码后，重启容器即可（修补版 entrypoint 已让 restart 幂等）
docker restart ragflow-dev-api
docker restart ragflow-dev-worker
```

> ⚠️ **未挂载**、改这些仍需重建镜像：`web/`、`admin/`、`mcp/`、`bin/`、`pyproject.toml`、`uv.lock`。

---

## 八、已知坑（务必先读）

### 8.1 `docker restart` 崩溃：entrypoint 的 `mv` 非幂等

**现象**：容器第一次启动成功，之后每次 `docker restart` 都报
`mv: cannot stat '/etc/nginx/conf.d/ragflow.conf.python'`，`set -e` 直接退出 → 崩溃循环。

**原因**：镜像自带 `docker/entrypoint.sh` 用 `mv -f` 把 `ragflow.conf.python` 移成 `ragflow.conf`。
`docker restart` 复用同一份可写层、文件不还原，第二次就找不到源文件了。

**已解决**：仓库里 `deploy/entrypoint.sh` 把 nginx 配置选择的 `mv -f` 改成了 `cp -f`（幂等），
并已挂载到 api、worker 两个容器（见 docker-compose.yml 注释）。**当前 `docker restart` 已可用**。

> 这只是挂载覆盖，镜像本身未变。根治需在能访问内网私服时，同步改 `docker/entrypoint.sh` 后重建镜像。

### 8.2 api 崩溃循环：`init_database_tables` 抢锁

**现象**：冷启动全栈时 api 报 `acquire postgres lock init_database_tables timeout` 后退出。

**原因**：api 和 worker 同时 `init_database_tables`，靠 Postgres 咨询锁互斥；锁用的是
`pg_try_advisory_lock`（非阻塞）+ 只重试 3 次，抢不到就失败。

**处理**：先等 `ragflow-dev-worker` healthy，再对 api 强制重建：

```powershell
docker compose -f deploy/docker-compose.yml --env-file deploy/.env.dev `
  --profile infra --profile api --profile worker up -d --force-recreate ragflow-api
```

### 8.3 `docker restart` vs `--force-recreate`

- `docker restart`：复用容器可写层，容器内被移走/新建的文件**不会还原**。
- `--force-recreate`：按镜像重建容器，重置可写层。

一般原则：**容器正常运行时改代码用 `restart` 即可；一旦进入崩溃循环 / 状态脏了，用 `--force-recreate`。**

### 8.4 端口冲突 / Windows 保留端口

Windows 上 Hyper-V / WSL 会保留部分动态端口段。若报
`bind: An attempt was made to access a socket in a way forbidden by its access permissions`：

```powershell
netsh interface ipv4 show excludedportrange protocol=tcp
```

把 `deploy/.env.dev` 里对应 `*_HOST_PORT` 改到不在保留区间的值。

### 8.5 改了 `.env.dev` 端口后容器没变

compose 只在 `up -d`（重建）时重算端口映射，`docker restart` 不会重新应用端口。
改端口后需对对应服务 `--force-recreate`（或 `up -d`）。

---

## 九、端口速查

开发环境用 `1xxxx` 前缀端口（与裸金属部署隔离）：

| 服务 | 容器端口 | 宿主机端口 | 环境变量 |
|------|---------|-----------|---------|
| Elasticsearch | 9200 | **11200** | `ES_HOST_PORT` |
| PostgreSQL | 5432 | 15455 | `POSTGRES_HOST_PORT` |
| Redis (Valkey) | 6379 | 16379 | `REDIS_HOST_PORT` |
| MinIO API | 9000 | 19000 | `MINIO_HOST_PORT` |
| MinIO Console | 9001 | 19001 | `MINIO_CONSOLE_HOST_PORT` |
| ragflow-api | 9380 | 19380 | `RAGFLOW_API_HOST_PORT` |
| ragflow-web | 80 | 18080 | `RAGFLOW_WEB_HOST_PORT` |

---

## 十、常用命令

```powershell
# 全栈拉起（对账，幂等）
docker compose -f deploy/docker-compose.yml --env-file deploy/.env.dev `
  --profile infra --profile api --profile worker up -d

# 查看状态
docker ps --format "{{.Names}}`t{{.Status}}" | Select-String ragflow-dev

# 看日志
docker logs -f ragflow-dev-api
docker logs -f ragflow-dev-worker

# 改代码后生效（后端源码已挂载）
docker restart ragflow-dev-api
docker restart ragflow-dev-worker

# 状态脏了 / 崩溃循环 → 强制重建
docker compose -f deploy/docker-compose.yml --env-file deploy/.env.dev `
  --profile infra --profile api --profile worker up -d --force-recreate ragflow-api

# 进 postgres
docker exec -it ragflow-dev-postgres psql -U rag_flow -d rag_flow

# 渲染后的配置
docker exec ragflow-dev-api cat /ragflow/conf/service_conf.yaml
```

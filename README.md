> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 临床受试方案对话检索（`clinical_trial_rag`）

面向医院临床试验协调员（CRC）的多轮入排标准对话检索与权限-版本失效后端引擎，完全基于 Python 3.11 标准库构建，零第三方依赖。

## 核心能力

- **前置盲态权限隔离**：按研究中心、方案编号、角色密级（`PUBLIC_PROTOCOL` / `SITE_BLINDED` / `UNBLINDED_PHARMACY` / `DSMB_RESTRICTED`）在检索打分前过滤条款，双向核验方案-中心授权一致性并通过版本号乐观锁阻断陈旧提交。
- **伦理修订版本截断与时区归一**：统一归一化 `Z` 与 `+08:00` 混用时间戳至 UTC 时间桶，严格按 `as_of` 时刻截断未生效未来草案，避免未来版本条款与 IDF 统计量穿越。
- **多轮追问指代消解与字符级对齐**：追踪前序化验指标、医学条件与方案编号，对中英混排、全角符号、组合字符与医学单位保留原文精确 `[start, end)` 字符偏移。
- **引用作废、校准拒识与审计台账**：方案伦理升版、中心授权撤销或配置哈希变化时即时作废旧会话引用并触发重检；经温度缩放置信度校准与 OOD/越权解盲拒识门限后，写入带哈希链的 SQLite WAL 问答台账并支持原子 JSON 导出。
- **复核驱动置信度校准版本化**：复核样本按批次幂等入账（同批重跑只生效一次、内容冲突即拒绝），拟合 `SITE`/`SHARED` 温度缩放版本；复核结论撤回即时作废来源版本；每张问答回执在锁内绑定单一校准版本并输出判定结果与校准依据；本中心样本不足时由系统逐问裁定哪些问法可沿用共用校准、哪些须暂缓（`REFUSED_DEFERRED_LOCAL_CALIBRATION`）。

## 快速开始（Python 3.11 标准库）

```bash
# 1. 运行全套单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 2. 回放正常多轮入排追问并导出原子 JSON 台账
PYTHONPATH=src python3 -m clinical_trial_rag --data-dir ./data replay-sample --sample-dir ./sample_data --export-json ./data/ledger_normal.json

# 3. 运行脏数据审计套件（孤立引用、乐观锁冲突、未来版本探测、越权盲底、OOD 拒识）
PYTHONPATH=src python3 -m clinical_trial_rag --data-dir ./data audit-dirty --sample-dir ./sample_data --export-json ./data/ledger_dirty.json

# 4. 应用复核样本并查看校准版本，撤回后验证不再放行
PYTHONPATH=src python3 -m clinical_trial_rag --data-dir ./data apply-review --batch-file ./sample_data/calibration_review_batch.json
PYTHONPATH=src python3 -m clinical_trial_rag --data-dir ./data calibration-summary --protocol-id ONCO-2026-III
PYTHONPATH=src python3 -m clinical_trial_rag --data-dir ./data withdraw-review --batch-id B-SH02-20261120 --reason "复核结论撤回"

# 5. 启动 HTTP 服务（默认 127.0.0.1:8000；Compose 映射宿主机 18338:8000）
PYTHONPATH=src python3 -m clinical_trial_rag --data-dir ./data serve --host 127.0.0.1 --port 8000
```

## HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 服务健康状态、配置哈希、DAG 拓扑与台账完整性 |
| `GET` | `/routes` | 返回已注册接口清单 |
| `GET` | `/api/v1/grants` | 查询研究中心与盲态角色授权记录 |
| `POST` | `/api/v1/grants/update` | 带乐观锁版本号的授权更新/撤销（陈旧版本返回 409） |
| `GET` | `/api/v1/protocols` | 查询伦理修订历史与指定时刻生效快照 |
| `POST` | `/api/v1/amendments` | 录入伦理修订方案及条款 |
| `POST` | `/api/v1/ask` | 执行多轮盲态受限入排检索并落盘问答回执 |
| `GET` | `/api/v1/audit/integrity` | 双向授权引用一致性与台账哈希链核验 |
| `GET` | `/api/v1/ledger` | 查询问答审计台账（支持会话/方案/拒识过滤） |
| `GET` | `/api/v1/calibration/versions` | 查询校准版本与复核批次（支持方案/中心过滤） |
| `POST` | `/api/v1/calibration/reviews` | 应用一个复核批次（`batch_id` 幂等，内容冲突 409） |
| `POST` | `/api/v1/calibration/reviews/withdraw` | 撤回复核批次并作废其校准版本（未知批次 404） |

## 容器构建

`Dockerfile` 基于 `python:3.11-slim`，不执行联网装包。通过 `compose.yaml` 映射宿主机 `18338` 端口至容器 `8000` 端口。

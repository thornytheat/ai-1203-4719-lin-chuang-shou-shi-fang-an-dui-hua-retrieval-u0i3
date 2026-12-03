# 临床受试方案对话检索契约与数据规范

## 1. 模块依赖拓扑（严格 DAG）

- Layer 0（无跨模块依赖）：`blinded_role_guard`、`protocol_amend_vault`、`dialog_coref_tracker`
- Layer 1：`eligibility_retriever` -> 仅通过公开门面依赖 Layer 0 三个子包
- Layer 2：`citation_expiry_check` -> 仅通过公开门面依赖 `blinded_role_guard`、`protocol_amend_vault`、`eligibility_retriever`
- Layer 3：`evidence_brief_builder` -> 仅通过公开门面依赖 `eligibility_retriever`、`citation_expiry_check`
- Layer 4：`crc_query_ledger` -> 仅通过公开门面依赖 `evidence_brief_builder`、`citation_expiry_check`
- 编排层：`pipeline.py`、`cli.py`、`server.py` 串联 M1..M7，不引入跨模块反向依赖。

## 2. 盲态访问密级模型

| 密级标识 | 允许角色示例 | 适用条款范围 |
|---|---|---|
| `PUBLIC_PROTOCOL` | 全部已授权中心成员 | 公开方案入排原则、年龄及体能评分 |
| `SITE_BLINDED` | `BLINDED_CRC`、`BLINDED_PI` | 中心盲态化验指标阈值与洗脱窗口细节 |
| `UNBLINDED_PHARMACY` | `UNBLINDED_PHARMACIST` | 非盲药房配药剂量、安慰剂外观与 IWRS 编号规程 |
| `DSMB_RESTRICTED` | `DSMB_STATISTICIAN` | 期中分析揭盲规则与安全委员会触发条件 |

## 3. SQLite WAL 核心表字典

- `protocol_registry(protocol_id PK, study_title, sponsor_code, updated_at)`：试验方案注册元数据。
- `protocol_site_links(protocol_id, site_id, PK)`：方案声明授权的研究中心集合。
- `site_role_grants(grant_id PK, site_id, protocol_id, user_id, role_name, allowed_tiers_json, status, version, updated_at)`：用户中心角色授权，由 `version` 乐观锁保护。
- `acl_audit_events(event_id PK, grant_id, action, old_version, new_version, created_at, detail_json)`：授权变更流水。
- `protocol_amendments(protocol_id, amendment_id, PK, ethics_approval_no, effective_at_utc, effective_epoch, supersedes, summary, revision_digest)`：伦理修订头表，按 `effective_epoch` 索引。
- `protocol_clauses(protocol_id, amendment_id, clause_id, PK, section, blinded_tier, site_scope_json, title, text, text_sha256)`：修订条款表。
- `crc_query_receipts(seq_id PK, receipt_id UNIQUE, session_id, turn_no, ..., revision_digest, acl_digest, config_hash, code_version, cache_key, decision_code, prev_receipt_sha256, receipt_sha256, recorded_at_utc)`：哈希链问答台账表。

## 4. 关键状态码契约

- `GROUNDED_BRIEF_READY`：通过权限过滤、修订校验、OOD 门限与温度校准阈值，输出带逐条原文引证的摘要。
- `REFUSED_BLINDED_PRIVILEGE_PROBE`：检测到盲态角色试探盲底/随机表/揭盲信息，强制拦截。
- `REFUSED_OOD_QUERY`：查询与现行授权条款语义分布偏离（能量或重叠度触发门限），显式拒识。
- `REFUSED_LOW_CALIBRATED_CONFIDENCE`：温度缩放后置信度低于配置阈值，要求补充具体指标。
- `ALL_CANDIDATES_BLINDED_DENIED`：当前账号对生效版本条款全部无权访问。
- `EMPTY_HIT_NO_AUTHORIZED_CLAUSE`：授权条款非空但未检索到超过得分下限的条款。
- `NO_EFFECTIVE_PROTOCOL_AMENDMENT`：所查 `as_of` 时刻尚无生效伦理修订。

## 5. 缓存失效与原子导出

- 缓存键由 `(code_version, config_hash, protocol_id, site_id, user_id, revision_digest, acl_digest, query_key)` 联合生成 SHA-256 截断键；任意一项变更即自动绕过旧缓存。
- 台账导出采用同目录临时文件写入、`fsync` 落盘、`os.replace` 原子替换，确保异常中断不产生半写 JSON。

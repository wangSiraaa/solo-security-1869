# 值班磁带发行与恢复终端

## 先回答问题

一卷恢复带尾部读坏时，**可以安全提前启用的是已经完整到达、并通过受托封条器回执核验的联系人缩写表 `contacts`**。

值班表 `duty` 不能单独按新柜号值班：它的发行头精确钉住了对应柜号表 `lockers` 的完整 SHA-256 摘要。若接收端只有旧代柜号表，即使新值班表本身已验签，也只能保存为“已验证但未挂载/被依赖阻塞”，查询端不会把它和旧柜号错误连接。

这里实现的是题目允许的第二种办法：**独立内容尽早挂载，依赖组到齐后整体切换**。已经验签、挂载、复制或写入审计链的部分交付，不会因为后来发现带尾错误而被回滚、删除或解释成“从未发出/复制过”。

## 可独立挂载边界

| 资料 | 边界 | 服务方式 |
|---|---|---|
| `contacts` 联系人缩写表 | 无依赖，可独立挂载 | 按 `person_id` 或姓名查缩写；缺尾时的救急资料 |
| `lockers` 柜号对应表 | 自身可验签/保存；作为值班依赖时必须与值班表精确成组 | 柜号 ID → 柜号文本 |
| `duty` 值班表 | 头中包含 `lockers` 的 `artifact_id/generation/batch/digest` | 只有本地存在同一摘要、未撤销且未被旧代锁阻止时，才与柜号表一起挂载 |

联系人表通过稳定的 `person_id` 与值班表连接，因此可以在不破坏旧值班组柜号依赖的情况下提前更新。值班表对柜号表使用**完整摘要钉死**，不是只比表名或代号，所以另一批次的同名柜号表不能混入本批值班。

## 磁带与回执格式

磁带是顺序 JSONL 小记录。每个表为一组：

1. `head`：批次、种类、代号、列、行数、正文哈希、依赖钉；
2. 若干 `line`：顺序到达的短文本 CSV 记录；
3. `receipt`：题内测试封条器对该制品摘要出具的 HMAC-SHA256 核验回执。

封条器实现见 `duty_tape/sealer.py`，默认使用公开测试密钥
`duty-tape-public-test-sealer-key-v1`。这只用于本题的公开测试回执；生产环境应把 HMAC 测试封条器替换成真正的受托签名设备/非对称签名。

恢复端在见到合法回执前不会把制品投入服务。改一条正文会导致正文哈希、制品摘要和回执全部对不上；把另一批次的完整同名制品整片换入虽然可能带有该批次的合法回执，但其摘要不等于本批值班表钉住的依赖，仍不能成本批依赖。也可以在 `feed --expected-batch BATCH` 时更早拒绝外批次记录。

## 状态目录

```text
state/
  tmp/
    staging/         # 未终验的分段重组，可随时删除
    feed-buffer.bin  # 最后一个不完整 JSON 行，也可删除后重发
  store/artifacts/   # 已验签制品和回执，提交事实
  catalogs/cat-*/    # 每次切换生成的不可变目录
  current -> ...     # 原子替换的符号链接，查询端只看这里
  pins.json          # 例如把 lockers 锁在旧摘要/旧代
  revocations.jsonl  # 合法撤销回执
  ledger.jsonl       # 哈希链、只追加的挂载/复制/撤销/清临时区事件
```

`tmp/` 随时可清空；已验签表在 `store/`，正式查询只经过原子切换后的 `current/`。审计账本是带 `prev_hash/event_hash` 的只追加哈希链，可用 `history --verify` 校验。

## 运行公开测试

无需第三方依赖：

```bash
python3 -m unittest discover -s tests -v
python3 demo.py
```

测试覆盖：

- 分段投入、任意字节边界、退出后重开；
- 带尾损坏后只提前启用联系人缩写表；
- 清空临时区不影响已挂载表；
- 修复后恢复正确完整卷并真正切换到新柜号；
- 另一批次同名记录/篡改记录不能作为本批依赖；
- 柜号目录锁旧代时，已验证新值班表保持阻塞；
- 完整且可切换的普通卷能挂上并返回缩写与新柜号；
- 复制事件和导出的副本在撤销后仍存在，撤销只对本终端后续读取产生效力。

## CLI 速览

从示例表发行一卷：

```bash
./duty-tape --root /tmp/duty-state issue \
  --batch B-2026-11-27 \
  --contacts examples/new/contacts.csv:3 \
  --lockers  examples/new/lockers.csv:2 \
  --duty     examples/new/duty.csv:7 \
  --out /tmp/full.jsonl
```

分段恢复时可反复执行 `feed`；每次命令结束都相当于关闭并重开程序，状态在磁盘上：

```bash
./duty-tape --root /tmp/duty-state feed --tape part-01.jsonl
./duty-tape --root /tmp/duty-state feed --tape part-02.jsonl
./duty-tape --root /tmp/duty-state status
```

真实查询端：

```bash
./duty-tape --root /tmp/duty-state query abbreviation 'Chen An'
./duty-tape --root /tmp/duty-state query person 'Chen An' --date 2026-11-27
./duty-tape --root /tmp/duty-state query duty 2026-11-27

# 可选 HTTP/JSON 查询端点
./duty-tape --root /tmp/duty-state serve --host 127.0.0.1 --port 8765
# /health, /v1/abbreviation?name=..., /v1/person?name=...&date=..., /v1/duty?date=...
```

记录带尾事故并清空临时区：

```bash
./duty-tape --root /tmp/duty-state tail-failed --note 'CRC error'
./duty-tape --root /tmp/duty-state clear-tmp
```

把柜号表锁在当前旧代：

```bash
OLD_DIGEST=$(./duty-tape --root /tmp/duty-old status |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["active"]["lockers"]["digest"])')
./duty-tape --root /tmp/duty-old pin --kind lockers --digest "$OLD_DIGEST"
```

此后喂入正确新卷，`status.duty_readiness` 会说明新值班表缺少被钉住的精确柜号摘要或被旧代锁阻止；查询仍只返回旧柜号。新终端不设锁，或对操作上允许切换的终端执行 `unpin --kind lockers` 后，完整正确卷会原子挂载。

复制与撤销：

```bash
./duty-tape --root /tmp/duty-state export --kind contacts --to /tmp/desk-2/
./duty-tape --root /tmp/duty-state new-revocation \
  --artifact-digest sha256:... --reason leaked --out /tmp/rev.json
./duty-tape --root /tmp/duty-state revoke --file /tmp/rev.json
./duty-tape --root /tmp/duty-state history --verify
```

撤销令是后续效力控制和追加审计事件，不是历史橡皮擦：已复制到其他值班台的文件不会被本程序删除，`table_copied/external_copy_noticed` 事件也仍在哈希链账本中。

## 可分发的寄存对账

接带恢复台现在附带 `duty_tape.custody`：在原有值班磁带和柜位挂载之上，收纳**已签名的实际交收票**，并生成可分发给外馆/客户的寄存对账。这里实现题目允许的第一种应答：**每宗案先封各自的具名交收册，再给不同客户派出各自只读副本**；没有另建第二种“在线事件总簿挑单”仓储对象。柜内监督员仍可凭请求号和准入说明，把任一总额展开为逐票出处清单。

### 收纳与核物边界

每张票在进入封册前必须通过：

1. **真实签字**：票本身使用与制品相同的 `TestSealer` HMAC 信封；伪造、改摘要或换密钥都会拒绝。生产环境应替换为受托签名设备。
2. **阅卷员角色与任职区间**：`reviewers.json`/CSV 记录 `person_id`、角色、柜位、可服务案号和 `valid_from/valid_to`；盖签时间必须落在区间内，且柜位/案号范围匹配。同一人可同时服务红、绿两案，但每张票只按当前有效更正拥有一个当前案号。
3. **当时在挂柜位**：票以稳定 `locker_id` 引用柜位。解析器遍历不可变 `catalogs/cat-*` 中已验签的 `lockers` 快照，选择盖签时间之前的密封柜表代次，并核对票上房间编号与该代次 `locker_number`。搬迁拆并后当前柜号改变时，旧日票仍按盖签时旧册核物，不会拿当前号反查或替换。
4. **每票字段**：`document_no`（单据号，允许跨客户/跨案同号）、`platform_sequence`（台上原序号）、`item_count`（取到几件）、业务日期、签字时间、签字人、柜位和票摘要。

### 授权请求与粒度

外馆请求必须携带：

- `request_id`：同一请求重试时返回同一份已提交签名回执；不同载荷复用该 ID 会报冲突；
- `grant_id` / `external_id`：本地登记的签名准入说明；授权只含它有权问的案号（最多两个）；
- `date`：严格按票的 `business_date` 选当日封册；请求第二日不会回退抽取第一日旧票，也不会泄露第一日总额；
- `granularity`：`aggregate`（只给总额）、`ticket`（给逐票出处和签名票信封）、`evidence`（额外内联封册）；请求粒度不得超过 grant 的 `max_granularity`；
- `delivery_version`：外馆留存交件版本标签；可选 `book_versions={"RED":1}` 显式钉住旧封册，用旧份实签重算旧结余。

只有获准案下、且已通过收纳校验的实交票会进入应答。跨案更正只记录一次，并把该票的唯一当前归属从旧案转到新案；当前各案封册的票集合互不重叠，`verify_current_allocation_once()` 会检查每个票 UID 只在一个当前案册中计数。

### 更正、作废续发与断联

记错案号的票不能直接改原始记录。必须提交并验签 `custody-correction/v1`，且 `from_case_id` 等于该票当前案；应用后：

- 更正只追加到 `custody/corrections.jsonl`，并向终端哈希账本写一次 `custody_correction_applied`；重复同一 `correction_id` 返回 `already_applied`，不会再生成新版本；
- 受影响的两个案分别生成新的密封交收册（例如红卷 v1=3 → v2=2，绿卷 v1=1 → v2=2，其中转入票保留 `corrected_in` 和原票摘要）；
- 两本旧册分别写入签名 `void.json`，索引标记 `voided_superseded` 并指向续发册；旧 `book.json` 不被改写，仍可离线验签并重算旧余额；
- 红馆当前请求只确认红卷现有的两件；绿馆当前请求才确认转入票。更正元数据可在红册修订说明中出现，但转入票不计入红卷当前总额，因此同一更正不会同时计到两个外馆的当前账。

断联时，外馆持有的旧只读册只能证明**该旧册发件时点的数额**。`offline_old_account()` 会明确返回 `can_prove_issuance_amount=true`、`can_sign_current_no_change=false`；若已知存在尚未收到的更正，可选择返回带 `pending_correction_ids` 警告的旧账，或 `wait_for_correction_book` 暂候，不能签“当前无变更”。

### 状态目录与离线副本

```text
state/custody/
  reviewers.json                 # 阅卷员角色、柜位/案范围和任职区间
  cases.json                     # 案号 → 具名案卷
  tickets.jsonl                  # 已验签原始交收票 + 收纳核验事实（只追加）
  corrections.jsonl               # 已验签跨案更正（只追加，每更正一次）
  voids.jsonl                     # 旧封册作废回执
  books/index.json               # 案+日期 → 当前册、版本、路径、作废/续发关系
  books/<CASE>/<DATE>/vNNN/
    book.json                    # 密封具名交收册（含逐票信封、总额、更正）
    void.json                    # 旧册被哪条更正作废、被哪本新册替代
  grants/<GRANT_ID>.json         # 外馆准入说明
  clearances/<CLEARANCE_ID>.json # 监督员本次请求的准入说明
  requests/<REQUEST_ID>.json      # 幂等请求原文
  statements/<REQUEST_ID>.json    # 密封对账回执（重查返回同一摘要）
  traces/<REQUEST_ID>.json        # 监督员总额→逐票出处清单
```

`export-request` 对 `ticket`/`evidence` 粒度请求会把请求涉及的每一案当前/钉版 `book.json`（若导出的是已作废旧册，还会带上 `void.json` 和签名更正链）以及该请求的 `statement.json` 复制到客户目录，文件设为只读；`aggregate` 粒度只导出密封总额回执，不导出含逐票内容的封册。客户可用：

```bash
python3 -m duty_tape custody verify-book --file /path/to/EXT-RED/RED/2026-12-01/v002/book.json
```

完全离线逐票对数。监督员追溯则用请求绑定的 clearance：

```bash
./duty-tape --root /tmp/duty-state custody trace \
  --request-id REQ-RED-AFTER \
  --clearance-file /tmp/clearance.json
```

### CLI 快速流程

先像原有流程一样挂载真实柜位表，然后：

```bash
ROOT=/tmp/duty-custody-state
WS=/workspace

# 阅卷员任职/角色/柜位/可服务案（CSV 中 case_ids 可用逗号、分号或竖线分隔）
cat > /tmp/reviewers.csv <<'CSV'
assignment_id,person_id,name,role,locker_id,case_ids,valid_from,valid_to
ROLE-MO,M-MO,莫持,reviewer,L-A,RED;GREEN,2026-12-01T00:00:00+00:00,2026-12-31T23:59:59+00:00
CSV
./duty-tape --root "$ROOT" custody register-reviewers --file /tmp/reviewers.csv
./duty-tape --root "$ROOT" custody register-case --case-id RED --case-name 寄存红卷
./duty-tape --root "$ROOT" custody register-case --case-id GREEN --case-name 寄存绿卷

# 生成并收纳签名票（实际使用时票应由交收/签字环节产出为 JSON 信封）
./duty-tape --root "$ROOT" custody new-ticket \
  --ticket-uid T-RED-03 --document-no RED-RECV-03 --case-id RED \
  --date 2026-12-01 --signed-at 2026-12-01T08:30:00+00:00 \
  --signer-id M-MO --signer-name 莫持 --locker-id L-A \
  --room-number 甲柜-101 --platform-sequence 3 --item-count 1 \
  --out /tmp/T-RED-03.json
./duty-tape --root "$ROOT" custody ingest-tickets --file /tmp/T-RED-03.json

# 封册、授权、请求、导出和监督追溯
./duty-tape --root "$ROOT" custody seal-book --case-id RED --date 2026-12-01
./duty-tape --root "$ROOT" custody new-grant --grant-id G-RED \
  --external-id EXT-RED --external-name 红卷外馆 --case-id RED \
  --max-granularity ticket --out /tmp/G-RED.json
./duty-tape --root "$ROOT" custody register-grant --file /tmp/G-RED.json
./duty-tape --root "$ROOT" custody answer-request \
  --request-id REQ-RED-001 --grant-id G-RED --external-id EXT-RED \
  --case-id RED --date 2026-12-01 --granularity ticket \
  --delivery-version RED-DAY1-v1 --out /tmp/REQ-RED-001.statement.json
./duty-tape --root "$ROOT" custody export-request --request-id REQ-RED-001 --to /tmp/red-copy
```

更正带由 `custody new-correction` 生成签名信封，再用 `custody apply-correction --file /tmp/correction.json` 应用；它会自动分别作废并续发红、绿两册。重复提交同一更正或同一请求不会重复计数。

### 验收演示与测试

```bash
python3 custody_demo.py
python3 -m unittest discover -s tests -v
```

`custody_demo.py` 会实际断言题目指定的链路：普通不跨案常例；第一班莫持在 `L-A` 为红卷签三件、绿卷签一件，仅有红卷首日权限的外馆看到 `3`；签名更正后红卷当前为 `2`、绿卷为 `2`；第二日请求拿不到首日数；同号 `DUP-DOC-001` 分属两个授权客户时不合并；断联后同一 `request_id` 重查得到同一签名回执；旧红册 v1 仍重算出 `3` 且只证明旧发件时点；房间改号后旧日票按当时柜表核物。新增 `tests/test_custody_reconciliation.py` 共 14 个用例，连同原有 11 个值班磁带用例一起通过（全仓 25 个用例）。

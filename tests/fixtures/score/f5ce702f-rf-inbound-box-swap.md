## ADDED Requirements

### Requirement: 入库换箱入口与源跟踪号校验

系统 SHALL 新增 RF 菜单「入库 → 换箱入库」，界面与操作流转沿用现有拆箱界面（标签名称按换箱调整）。RF 换箱页面为 H5 实现，SHALL 直接调用 wms-inbound `/api/boxSwap/rf/*` 接口（JSON 请求体、返回 `KhBaseResponse`：`code`/`message`/`result`），SHALL NOT 经 wmsv5-c0001srv 转发。扫描源跟踪号时 SHALL 执行：

1. 越库卡控：源跟踪号命中容器头标用途=入库-越库（INBYK，沿用现网 `anyMatch(startsWith)` 前缀匹配、区分大小写（MDM 为 `startsWith` 原样比较））SHALL 报错「扫描跟踪号为越库箱，不可执行换箱」并终止换箱。
2. 自动化箱判定：源跟踪号在 ① `kh_container_rule` 中满足 `warehouseId = RF 登录仓库`、`useType = OB`、`containerHeader` 前缀命中、`autoBox = 'Y'` 时 SHALL 报错「扫描跟踪号为自动化箱，不可执行换箱」。
3. ASN 可入自动化（仅广州 C0011）：按源跟踪号查库存 `inv_lot_loc_id`（`warehouseId = RF 登录仓库`、`traceId = 源跟踪号`、`locationId = STAGE + 仓库编码`、`qty > 0`）取去重 `lotNum`，按 `organizationId + lotNum` 关联库存属性表 `inv_lot_att` 取 `lotAtt13`（该字段记录 ASN 单号，`inv_lot_att` 无 `warehouseId`，仓库范围由库存表限定）去重为 ASN 集合；`lotAtt13` 为空视为无法判定、按不可入处理。逐个关联 `doc_asn_header.asnType`；在系统代码表 `bsm_code`（`warehouseId = RF 登录仓库`、`codeType = 'ALLOW_IN_DASS_ASNTYPE'`、`activeFlag = 'Y'`，匹配值取 `outerCode`、`codeId` 仅为行序号）的 `outerCode` 集合中逐个命中则继续；存在任一 ASN 类型不在集合内（含该仓无活动配置、`lotAtt13` 为空）SHALL 报错「当前跟踪号存在不可入自动化密集库的ASN！」并终止换箱。上海 C0018 SHALL NOT 执行本项。
4. 待上架库存判定：按源跟踪号查询 WMS 库存，要求 `库位 = STAGE + 仓库编码`（广州仓为 `STAGEC0011`）、`数量 > 0`、`跟踪号 = 本次源跟踪号`；无匹配 SHALL 报错「无待上架库存，请核实」。
5. 点击【@源跟踪号】时文本框为空 SHALL 报错「请录入 源跟踪号」；非空 SHALL 跳转源跟踪号库存展示页，按产品条码汇总展示 SKU 与数量。
6. 每次扫描成功 SHALL 生成操作日志 `kh_service_log`（`menucode='RCV110'`，`action_code='1415'`）。

#### Scenario: 扫描越库箱作为源
- **WHEN** 源跟踪号命中容器头标用途=入库-越库（INBYK）前缀
- **THEN** 报错「扫描跟踪号为越库箱，不可执行换箱」，本次换箱终止

#### Scenario: 扫描自动化箱作为源
- **WHEN** 源跟踪号在 ① `kh_container_rule` 中为自动化箱
- **THEN** 报错「扫描跟踪号为自动化箱，不可执行换箱」

#### Scenario: 源跟踪号存在不可入自动化的 ASN
- **WHEN** 由源跟踪号库存批次 `inv_lot_att.lotAtt13` 还原的一个或多个 ASN，其 `asnType` 不在本仓 `ALLOW_IN_DASS_ASNTYPE` 活动配置的 `outerCode` 集合中
- **THEN** 报错「当前跟踪号存在不可入自动化密集库的ASN！」，本次换箱终止

#### Scenario: 源跟踪号无待上架库存
- **WHEN** 按源跟踪号在 `STAGEC0011` 查不到数量大于 0 的库存
- **THEN** 报错「无待上架库存，请核实」

### Requirement: 目标自动化箱校验

系统 SHALL 在扫描目标自动化箱时执行：

1. 源跟踪号为空 SHALL 报错「请扫描源跟踪号」并将光标定位回源跟踪号框。
2. 目标箱自动化判定：按 ① `kh_container_rule` 匹配 `warehouseId = RF 登录仓库`、`useType = OB`、`containerHeader` 前缀命中（沿用现网 MDM `anyMatch(startsWith)` 口径）、`autoBox = 'Y'` 继续；否则报错「请使用自动化箱」。
3. 设备解析（三层）：按 ① 命中的头标在 ② `kh_equipment_container` 匹配 `warehouse_id` + `container_prefix` + `active='Y'`，取 `equipment_id`、`mix_sku`、`mix_sku_num`、`mix_lot`、`mix_simple`、`mix_bom`、`mix_medical`、`max_weight`；再按 `equipment_id` 在 ③ `bas_equipment` 匹配 `activeFlag='Y'` 且 `equipmentType='DASS'`（存储密集库代码），取 `sup_sys` 与 `storable_sku_field`（KLS 调用地址取 MSE 配置，SHALL NOT 取 `remote_url`）。② 无命中报「容器未关联设备」；② 命中多条指向不同 `equipment_id` 或 ③ 命中多条报「容器重复关联设备错误」；②/③ 必填字段为空报「设备信息维护缺失」。② 无 `autoBox` 字段，SHALL NOT 以 ② 替代 ① 判定自动化箱。
4. 集成系统为 GZKLS 时 SHALL 调用 KLS-2001 周转箱状态查询（入参跟踪号，回告维度=格口级/2）：返回不可用（`enable=N`）报「该箱不可用，箱分类：{格口箱|常规箱}，格口数：{格口数}」（由 `containerType` 0=常规箱/1=格口箱、`cellCount` 填充）；可用时 SHALL 校验箱分类与扫描值一致：格口箱而跟踪号不含 `-` 报「格口箱，请扫描格口码收货」；常规箱而跟踪号含 `-` 报「常规箱，请扫描箱号收货」；一致则继续，WMS 不改写扫描值。响应同时在箱内有库存时返回自动化库存明细 `detailList`（`lotNum` WMS批次号 + `qty` 入库数量，箱级返回，与 `dimension` 取值无关），供箱维度混放与超重判定使用。
5. WMS 可用性：判定 SHALL 按箱维度（箱号前缀）执行——以目标箱号（扫描值为格口号时先解析为箱号）作为前缀，任务 `fmId` 与库存 `traceId` 均以 `like '箱号%'` 匹配，SHALL NOT 以箱号做等值匹配；格口箱的扫描值（格口号，含 `-`）SHALL NOT 用于该判定的等值比较。实现约束：与标准收货目标箱共用同一实现 `GzBoxUsableService`（按箱号前缀），SHALL NOT 修改现网 `IQCReceiptManager#traceIdUsable` 的既有实现与签名（上海/现网链路保持原行为）。判定项仅 3 项：拣货任务占用、非默认收货库位库存 `qty/qtyRpIn/qtyRpOut/qtyMvIn/qtyMvOut` 非 0（默认收货库位取本仓配置 `DFT_RCV_LOC` 的值，广州 C0011 即 `STAGE`+仓，与现网 `IQCReceiptManager#traceIdUsable` 取法一致；库位等于该值不判占用）、未完成上架且已关箱；SHALL NOT 校验不同批次待上架占用（混放关键批次由扫描 SKU 环节按设备 `mix_lot` 与 `MRO_INB_LOTATTR_RULE` 校验）；不可用 SHALL 提示「非空箱（拣货/移动/上架），不可用」，清空目标箱输入框并定位光标。未完成上架仅在箱已关箱（`kh_work_container.close_flag='Y'`）时计入，故换箱确认已累计库存但尚未关箱（此时尚无上架任务，任务统一在关箱时生成）的目标箱不会被拦截，支持同一目标箱多次追加换货；关箱后 SHALL NOT 再换箱，待该箱再次变为空箱后方可循环使用。术语：「已关箱」= `kh_work_container.close_flag='Y'`，表示关箱动作已执行并锁定收货，不代表自动化已受理；「关箱成功」= 任务 `tsk_tasklists.ops_result='Y'`，表示已下发且自动化已受理。二者 SHALL NOT 互相替代；箱可用性/占用判定 SHALL 取「已关箱」。另 SHALL 校验目标箱库存用途不混用：查该箱下 `inv_lot_loc_id`（跟踪号 `like '箱号%'`）已收货待上架库存所在库位，存在以 `MV` 开头的库位库存（移库上架）SHALL 报错「箱库存库位异常」，仅 `STAGE` 开头（入库上架）方可继续；该判定 SHALL 以库存库位前缀为据，SHALL NOT 使用任务表判定用途。
6. 点击【@目标自动化箱】时文本框为空 SHALL 报错「请录入 目标自动化箱号」；非空 SHALL 跳转目标箱库存展示页。
7. 每次扫描成功 SHALL 生成操作日志（`RCV110`，`action_code='1416'`）。

#### Scenario: 已关箱目标箱有未完成上架任务
- **GIVEN** 目标箱已关箱（`kh_work_container.close_flag='Y'`）且存在未完成上架任务
- **WHEN** 扫描该目标箱
- **THEN** 提示「非空箱（上架），不可用」，清空目标箱输入并聚焦

#### Scenario: 格口箱目标箱的占用判定按箱维度生效
- **GIVEN** 目标箱为格口箱（`containerType=1`），该箱存在拣货任务，或非默认收货库位（库位不等于配置 `DFT_RCV_LOC`）库存 `qty/qtyRpIn/qtyRpOut/qtyMvIn/qtyMvOut` 非 0，或已关箱（`kh_work_container.close_flag='Y'`）且存在未完成上架任务
- **WHEN** 扫描该目标箱的格口码（扫描值含 `-`）
- **THEN** 提示「非空箱（拣货/移动/上架），不可用」，清空目标箱输入并聚焦；SHALL NOT 因扫描值与箱号不相等而判定为可用

#### Scenario: 目标箱库存用途不混用校验
- **GIVEN** 目标箱下已收货待上架库存（`inv_lot_loc_id`，跟踪号 `like '箱号%'`）所在库位存在以 `MV` 开头的移库上架库存，或全部为 `STAGE` 开头
- **WHEN** 扫描该目标箱
- **THEN** 前者报错「箱库存库位异常」并终止换箱；后者放行继续换箱

#### Scenario: 目标箱在自动化系统中不可用
- **WHEN** KLS-2001 返回 `enable=N`（不可用），`containerType=1`、`cellCount=4`
- **THEN** 报错「该箱不可用，箱分类：格口箱，格口数：4」

#### Scenario: 目标箱分类与扫描值不符
- **WHEN** KLS-2001 返回可用，但 `containerType=1`（格口箱）而扫描值不含 `-`，或 `containerType=0`（常规箱）而扫描值含 `-`
- **THEN** 分别报错「格口箱，请扫描格口码收货」「常规箱，请扫描箱号收货」，本次换箱终止

#### Scenario: 设备容器规则未维护
- **WHEN** 目标箱 ① 判定为自动化箱，但 ② `kh_equipment_container` 无 `active='Y'` 的匹配行
- **THEN** 报错「容器未关联设备」，本次换箱终止

### Requirement: 扫描 SKU 校验

系统 SHALL 在扫描 SKU 时要求源跟踪号、目标自动化箱、SKU 三个输入均非空，任一为空 SHALL 报错「请重新扫描」并按「源跟踪号 → 目标箱 → SKU」顺序定位到第一个空框。SKU 条码 SHALL 使用 WMS 标准条码解析。校验顺序：

1. 源跟踪号无此 SKU SHALL 报错「源跟踪号中无此 SKU」。
2. SKU 可入校验（广州动态字段口径）：取 ③ `bas_equipment.storable_sku_field`，其**值是 `bas_sku_udf` 表的实际列名**（广州仓 `mro_std_robot_sku`，不写死）；按货主 + SKU 查 `bas_sku_udf` 读取 `bas_sku_udf.<该列>`，等于 `N` SHALL 报错「该 SKU 不可入此设备」，不等于 `N`（含空值、`Y` 等）继续。上海 OEM 既有 `hiRobotSku='Y'` 断言 SHALL 保持原样不变。
3. `bas_sku_udf.kls_result <> 'Y'` SHALL 报错「该 SKU 未同步设备，不可收货到自动化箱」。
4. 目标箱存储规范校验，与标准收货同口径，开关取自 ② `kh_equipment_container`（`mix_sku`/`mix_sku_num`/`mix_lot`/`mix_simple`/`mix_bom`/`mix_medical`）：同 SKU 货主一致、混放 SKU 与 SKU 种类限制、混放关键批次（读 `MRO_INB_LOTATTR_RULE` 本仓配置）、混放相似品（复用现网 RF 上架相似品逻辑）、混放组合件和非组合件（组合件取 `bas_sku.kitFlag`）、混放医疗器械（医疗器械取 `bas_sku.udf01`，有值即判定为医疗器械）。其中混放组合件、混放医疗器械与超重三项 SHALL 按箱维度判定（按目标箱号汇总全部格口），同 SKU 货主、SKU 种类限制、关键批次、相似品按扫描值（跟踪号）判定。箱维度判定 SHALL 统计两部分：本地已收货待上架库存（`inv_lot_loc_id`，跟踪号 `like '箱号%'`）+ KLS-2001 返回的箱内自动化库存（`detailList`，即理货箱既有已上架库存）。后者 SHALL 以 `lotNum` 反查 WMS 本地库存表 `inv_lot_loc_id` 取得对应 SKU（数量以 KLS `qty` 为准，SHALL NOT 兜底查其他表），再按 `bas_sku.kitFlag`、`bas_sku.udf01` 与 `bas_sku` 毛重参与组合件、医疗器械与超重判定；反查不到 SKU SHALL 报错「自动化库存批次无法识别，不可换箱」并终止，SHALL NOT 跳过该项判定。
5. 扫描成功 SHALL 返回并展示源跟踪号该 SKU 库存总件数 `totalQty`（Decimal）、包规 `packageSpec`（String，主单位-内包装-箱，如 1-10-100）、单位 `uom`（String）、产品描述 `productName`（String），并按 `customerIds`（List&lt;String&gt;）返回该源跟踪号该 SKU 涉及的货主（多货主时确认按货主依次处理）。
6. 每次扫描成功 SHALL 生成操作日志（`RCV110`，`action_code='1417'`）。

#### Scenario: SKU 不可入自动化
- **WHEN** 设备 SKU 可入标识对应产品档案值为 N
- **THEN** 报错「该 SKU 不可入此设备」

#### Scenario: 目标箱混放超限
- **WHEN** 目标箱该扫描值（跟踪号/格口号）已收货待上架 SKU 种类（含本次）超过设备 `mix_sku_num`（非空时）
- **THEN** 报错「超出 SKU 种类限制」

#### Scenario: 目标箱已有自动化库存纳入箱维度校验
- **GIVEN** 目标箱为自动化箱，KLS-2001 返回 `detailList` 非空（箱内已有 KLS 上架库存）
- **WHEN** 按 `lotNum` 反查出的 SKU 与本次 SKU 的组合件或医疗器械属性不一致（设备对应开关为禁止），或本地存量与 `detailList` 数量合计重量超过 `max_weight`（非 0）
- **THEN** 分别报错「组合件和非组合件不可混放」「医疗器械和非医疗器械不可混放」「超重，无法收货」，本次换箱终止

#### Scenario: 箱内自动化库存批次无法识别
- **WHEN** KLS-2001 `detailList` 中某 `lotNum` 在 `inv_lot_loc_id`（organizationId+warehouseId+lotNum）查无记录
- **THEN** 报错「自动化库存批次无法识别，不可换箱」，终止且不落库

#### Scenario: 扫描 SKU 前存在空输入
- **GIVEN** 源跟踪号、目标自动化箱、SKU 三个输入中任一为空（如源跟踪号与目标箱已录入、SKU 为空）
- **WHEN** 执行扫描 SKU
- **THEN** 报错「请重新扫描」，并按「源跟踪号 → 目标箱 → SKU」顺序将光标定位到第一个空框

### Requirement: 确认数量与库存、事务、任务处理

系统 SHALL 在录入数量时要求三个输入非空（否则报错「请重新扫描」），数量只允许正整数；录入数量大于源跟踪号库存数量 SHALL 报错超量收货并清空数量框、定位光标。源跟踪号同 SKU 多货主时 SHALL 按货主 + SKU 依次处理。

超重校验 SHALL 以目标箱箱号为维度：按箱号汇总全部格口的已收货待上架数量（扫格口号时解析为箱号，仅统计本地已收货待上架库存与 KLS-2001 `detailList` 返回的箱内自动化库存数量，后者按 `lotNum` 反查 SKU 取毛重）× 毛重 + 本次换箱数量 × 毛重，超过 ② `kh_equipment_container.max_weight`（容器承重）SHALL 报错「超重，无法收货」；`max_weight = 0` SHALL 视为不限承重，跳过超重校验。

确认后 SHALL 完成：

1. 库存移动：将 `源跟踪号 + 货主 + SKU + STAGE 库位` 的指定数量移动到 `目标自动化箱 + 货主 + SKU + STAGE 库位`，并生成移库事务日志。目标箱无同批次库存行需新增时，新增行 SHALL 按上海 OEM 自动化收货写库存口径显式赋值全部非空列、SHALL NOT 依赖数据库默认值：`qty`=本次换箱数量；`qtyAllocated`、`qtyPa`、`qtyRpIn`、`qtyRpOut`、`qtyMvIn`、`qtyMvOut`、`qtyOnHold`、`onHoldLocker` 均写 0；`cubic`、`grossWeight`、`netWeight`、`price`=本次数量 × `bas_sku` 对应单位值（与上海收货总体积/总毛重/总净重/总金额同口径，`bas_sku` 无值按 0）；`lpn` 取源行值；`addWho`=操作人、`addTime`=当前时间；`organizationId`、`warehouseId`、`locationId`、`lotNum`、`traceId`（目标箱）、`customerId`、`sku` 按源行写入。
2. 收货事务日志：按源跟踪号该 SKU 的收货事务日志 COPY 一行到目标箱，数量=本次换箱数量，跟踪号=目标箱号，**收货人 SHALL 保持原收货员不变**（保证原收货员计件不受影响），并把该行 `自定义01` 更新为本次换箱人员 WMS 账号（用于换箱计件统计）。
3. 源跟踪号收货事务日志 SHALL 按换箱数量扣减。
4. 上架任务：源跟踪号该 SKU 若存在上架任务，按换箱数量扣减，扣减后为 0 SHALL 删除该任务；目标自动化箱 SHALL NOT 在换箱确认环节生成或累加上架任务（本环节仅完成库存移动、收货事务复制与源任务扣减），目标箱上架任务 SHALL 统一在关箱（「换箱完成」）时按存在性口径生成（已存在沿用、未创建生成，不累加，数量取关箱时该箱待上架库存合计）；同一目标箱 SHALL 可被多次追加换货；源任务扣减与库存移动同事务落库，目标箱任务在关箱短事务内生成。
5. 源跟踪号已无已收货待上架库存 SHALL 提示「源跟踪号已换完」。
6. 每次确认 SHALL 生成操作日志（`RCV110`，`action_code='1418'`）。

#### Scenario: 部分换箱
- **WHEN** 源跟踪号某 SKU 库存 10 件，本次换箱 8 件到目标箱
- **THEN** 源跟踪号剩余 2 件、目标箱新增 8 件；收货事务日志拆为 2 件原箱 + 8 件目标箱（收货人不变，自定义01=换箱人）；源箱上架任务扣减至 2 件，目标箱本环节不生成任务，关箱时按箱下待上架库存合计生成上架任务

#### Scenario: 同一目标箱多次追加换货
- **GIVEN** 目标箱尚未关箱，且已通过换箱确认累计库存（尚未生成上架任务）
- **WHEN** 再次扫描该目标箱执行换货
- **THEN** 可用性校验放行（`上架/未完成` 仅对已关箱箱体拦截），继续累加库存，上架任务待关箱时统一生成

#### Scenario: 数量超限
- **WHEN** 录入数量大于源跟踪号该 SKU 库存
- **THEN** 报错超量收货，清空数量框并聚焦

#### Scenario: 源跟踪号已换完
- **GIVEN** 本次换箱确认后，源跟踪号该 SKU 已无已收货待上架库存
- **WHEN** 完成确认
- **THEN** 提示「源跟踪号已换完」，本次换箱结束

### Requirement: 换箱完成

系统 SHALL 在点击换箱完成时：

1. 查询目标箱箱级库存，无库存 SHALL 报错「目标箱为空箱」。
2. 按目标箱头标执行 ② `kh_equipment_container` → ③ `bas_equipment`（`activeFlag='Y'`、`equipmentType='DASS'`（存储密集库代码））解析（无关联报「容器未关联设备」，多关联报「容器重复关联设备错误」）。
3. 随后调用 rf-standard-receipt「关箱」定义的同一公共关箱方法执行「本地短事务 → 接口 → 状态回写」：先提交本地短事务——目标箱置「待下发」并锁定收货、按入库上架任务存在性口径判断（`PA` + 跟踪号 like 箱号% + 状态 not in (90,99)）：已创建则沿用、未创建则按箱下待上架库存合计生成，SHALL NOT 累加数量、写操作日志（`RCV110`，`action_code='1419'`）；再经 kunhe-webservice 调用 KLS-2002（`mainOrder` = interfaceId，发送时生成、任务表 `udf03` 已有则复用）下发此前多次换箱累计的全部库存；收到响应后先回写任务表 `ops_result`（成功 `Y`、失败 `N`）及任务 `udf03`（成败均写），仅成功再回写 `kh_work_container.udf03`。成功以 KLS 响应 `code='0000'` 判定（`result` 可空，为空时 `mainOrder` 取本地已生成的 interfaceId），SHALL NOT 以 `result` 非空作为成功前置条件；成功 SHALL 回写「已下发」，失败或超时 SHALL 保持「待下发」并提示可重发。重复调用「换箱完成」SHALL 幂等：目标箱本周期已关箱（`close_flag='Y'` 且存在未完成 PA 任务）时 SHALL NOT 再次执行关箱、SHALL NOT 重插关箱记录；任务 `ops_result='Y'` 直接返回「入库换箱完成！」，`ops_result≠'Y'` 直接调用公共下发方法 `sendInboundDetail` 复用任务 `udf03` 重发（重发前按 interfaceId 查 EDI 日志，已 SUCCESS SHALL NOT 重复下发、仅回写状态），SHALL NOT 因已关箱报「该箱已关闭，无需再次关箱」。调用公共关箱 SHALL 传入 `sourceScene=BOX_SWAP_COMPLETE`（服务端据此推导日志 RCV110/1419，SHALL NOT 传 menucode/action_code）；入口差异仅空箱文案「目标箱为空箱」由本界面传入；SHALL NOT 另写关箱下发与幂等重发逻辑。
4. 清空界面上的源跟踪号、目标箱、SKU、数量、单位、包规、产品描述，光标定位回源跟踪号。
5. 提示「入库换箱完成！」。
6. 生成操作日志（`RCV110`，`action_code='1419'`）。

#### Scenario: 目标箱为空
- **WHEN** 目标箱箱级无库存
- **THEN** 报错「目标箱为空箱」，不发送 KLS-2002

#### Scenario: 换箱完成成功
- **WHEN** 目标箱非空且设备解析成功
- **THEN** 目标箱关箱并生成（或沿用）上架任务，发送 KLS-2002、清空界面并提示「入库换箱完成！」

### Requirement: 库存查看页面

系统 SHALL 提供源跟踪号库存查看页与目标箱库存查看页：箱号/跟踪号为只读且从主界面继承，库存列表按产品条码汇总数量展示；返回主界面 SHALL 保留当前录入信息。查看入参 SHALL 为 `warehouseId`（String 必填）+ `traceId`（String 必填，RF 当前跟踪号/箱号扫描值，由主界面传入、页面只读）；出参 SHALL 为 `traceId`（String，回显入参）+ `rows`（List），每行含 `sku`（String，产品条码）、`productName`（String，产品描述）、`qty`（Decimal，按产品条码汇总数量）。

#### Scenario: 从库存页返回
- **WHEN** 用户在库存查看页点击返回
- **THEN** 回到换箱主界面，源跟踪号、目标箱、SKU、数量等录入信息保持不变

### 主数据字段与接口口径

① `kh_container_rule`（现网表，MDM 维护）：`warehouseId` String 必填，匹配 RF 登录仓库；`useType` String 必填，取值为代码：`OB`(入库)/`MVIN`(移库上架，本需求在 wms-inbound `ContainerUseType` 新增，换箱不使用)/`GZKLS`/`INBYK`(入库-越库)；`INBYK` 仅用于源跟踪号越库卡控（见本需求越库校验），不参与自动化箱判定（自动化箱取 `useType=OB` + `autoBox='Y'`）；`containerHeader` String 必填，前缀匹配跟踪号，区分大小写（MDM 为 `startsWith` 原样比较）；`autoBox` String 必填，`Y`/`N`，自动化箱判定唯一依据。

`bsm_code`（现网系统代码表，按 `warehouseId` 分仓）：`codeType` String 必填，本需求固定取 `ALLOW_IN_DASS_ASNTYPE`；`codeId` String 仅行序号，SHALL NOT 用作匹配值；`outerCode` String 为实际 ASN 类型编码；`activeFlag` Char(1) `Y`/`N`，活动项方生效；`customerId='*'` 表示全货主适用。UAT 广州 C0011 现配 `outerCode`=100、101，上海 C0018 无配置。

`inv_lot_loc_id`（现网库存表）：`organizationId` String 必填；`warehouseId` String 必填；`locationId` String 必填；`lotNum` String 必填（批次键）；`traceId` String 必填（跟踪号/箱号）；`customerId` String 必填（货主）；`sku` String 必填；`qty` Decimal 必填；按 `warehouseId + traceId + locationId(STAGE+仓) + qty>0` 取源跟踪号待上架库存。KLS-2001 `detailList.lotNum` 反查 SKU：按 `organizationId='KH' + warehouseId + lotNum` 查 `inv_lot_loc_id` 取 `customerId + sku`（同一 `lotNum` 对应唯一 货主+SKU）；`inv_lot_loc_id` 必须存在，查无记录 SHALL 直接报「自动化库存批次无法识别，不可换箱」，SHALL NOT 兜底查 `inv_lot_att` 或其他表。`inv_lot_att`（现网库存属性表，**无 `warehouseId`**）：`organizationId` String 必填；`lotNum` String 必填；`customerId` String 必填；`sku` String 必填；`lotAtt13` String 可空（**记录 ASN 单号**）；按 `organizationId + lotNum` 与库存表关联，仅用于 ASN 还原（`lotAtt13`），SHALL NOT 用于 KLS-2001 `lotNum` 反查 SKU。`doc_asn_header`（现网表）：`warehouseId` String 必填；`asnNo` String 必填（主键）；`asnType` String 必填（ASN 类型编码）；按 `warehouseId + asnNo` 关联取类型。

`act_transaction_log`（现网收货/移库事务日志表，本期写入）：`organizationId` 固定 `KH`；`warehouseId` String 必填；`transactionId` String 必填（新生成）；`transactionType`/`docType`/`docNo`/`docLineNo`/`status` 从源行 COPY；`fmId` 源跟踪号；`toId` 目标箱号（格口箱为扫描格口号）；`fmId/toId` 均 String；`fmQty`/`toQty` Decimal（换箱行 `toQty`=本次换箱数量）；`addWho` String（收货人，COPY 时保持原收货员不变）；`operator` String（原样 COPY）；`udf01` String（自定义01，置为本次换箱人员 WMS 账号，现网同列亦存预 DN 号）；`cancelledQty` Decimal（新行固定 0）；`addTime` 取 `now()`。源跟踪号收货事务行按换箱数量扣减 `toQty`（更新条件 `toQty >= 扣减量`）；移库日志 `transactionType='MV'`、`docType='MOVE'`、`status='99'`，`fmId`=源跟踪号、`toId`=目标箱号，`addWho`/`operator` 均为本次操作人。事务行 SHALL 显式赋值全部 NOT NULL 列、SHALL NOT 依赖数据库默认值：COPY 行与移库行的 `totalCubic`/`totalGrossWeight`/`totalNetWeight`/`totalPrice`=本次换箱数量 × `bas_sku` 对应单位值（`bas_sku` 无值按 0）；COPY 行 SHALL COPY 源行 `fmPackId`/`fmUom`/`fmQty_Each`/`toPackId`/`toUom`/`transactionTime`/`callModule`/`callWorkStation`/`fmLpn`/`toLpn`，`toQty_Each`=本次换箱数量；移库行 `fmUom`/`toUom`=`EA`、`fmQty_Each`/`toQty_Each`=本次换箱数量。上述赋值列类型：`fmPackId`/`fmUom`/`toPackId`/`toUom`/`callModule`/`callWorkStation`/`fmLpn`/`toLpn` String；`fmQty_Each`/`toQty_Each`/`totalCubic`/`totalGrossWeight`/`totalNetWeight`/`totalPrice` Decimal；`transactionTime` DateTime（源行 COPY）。

② `kh_equipment_container`（本期 MDM 新建，他人实现维护，本需求只读）：`warehouse_id` String 必填；`container_prefix` String 必填，按 ① 命中头标匹配；`equipment_id` String 必填，指向 `bas_equipment.equipmentId`；`active` Char(1) 必填 `Y`/`N`；`mix_sku` Char(1) 必填 `Y` 允许/`N` 禁止；`mix_sku_num` Integer 可空，空=不限；`mix_lot`/`mix_simple`/`mix_bom`/`mix_medical` Char(1) 必填 `Y`/`N`；`max_weight` Decimal 必填，容器承重；取值 `0` 表示不限承重（超重校验跳过，同超重校验口径）。最终以 MDM DDL 为准。

③ `bas_equipment`（现网表）：`equipmentId` String 主键；`warehouseId` String 必填；`activeFlag`（列 `active_flag`）Char(1) 必填，`Y` 启用/`N` 停用；`equipmentType` String 必填，本需求要求 `DASS`（存储密集库的设备类型代码，库里存代码、不存中文名）；`sup_sys` String 必填，集成系统，`GZKLS` 走自动化分支；`remote_url` String 可空，现网列，本需求不用于 KLS 路由；`maxWeight` String 设备级承重（本需求承重取 ② `max_weight`）；`storable_sku_field` String 必填（现网列，UAT 已存在；即「SKU 可入标识」）：其值为 `bas_sku_udf` 的实际列名（广州仓 `mro_std_robot_sku`），判定读 `bas_sku_udf.<该列>`。

`bas_sku_udf`（现网表，按 货主 + SKU 查询）：`kls_result` String 可空，值为 `Y` 表示该 SKU 已同步自动化设备，非 `Y`（含空值）视为未同步；设备级「SKU 可入标识」由 ③ `bas_equipment.storable_sku_field` 指定实际列名（广州仓 `mro_std_robot_sku`），SHALL NOT 写死。

`bas_sku`（现网产品档案，按 货主 + SKU 查询，本期只读、不新增字段）：`udf01` String 可空，有值即判定医疗器械；`kitFlag` String 可空，`Y` 为组合件，`N` 或空为非组合件；`grossWeight` Decimal 可空，单件毛重；`cube` Decimal 可空，单件体积；`netWeight` Decimal 可空，单件净重；`price` Decimal 可空，单件金额（超重校验取 `grossWeight`；换箱涉及的 SKU 均已在收货环节完成重体采集，正常不为空，为空 SHALL 按 0 计、SHALL NOT 跳转采集界面）。上述字段用于三类：混放判定（`udf01`/`kitFlag`）、超重判定（`grossWeight`×数量）、库存与事务总量计算（`cube`/`grossWeight`/`netWeight`/`price`×本次数量，见本 spec 库存移动与 `act_transaction_log` 段）。

`kh_work_container`（现网表，关箱短事务更新）：`warehouse_id` String 必填；`container_id` String 必填（箱号）；`doc_no` String 可空（ASN 或移库单号）；`close_flag` Char(1) 必填，`Y`=已关箱，`N` 或空=未关箱，用于「目标箱可用性」中 `上架/未完成` 仅对已关箱箱体拦截的判定口径；`udf03` String 可空，仅 KLS-2002 下发成功时回写 `interfaceId`（=mainOrder），失败保持为空；下发状态统一以任务表 `tsk_tasklists.ops_result` 判定（`Y`=已下发，非 `Y`=待下发）。

`tsk_tasklists`（现网任务表，本期写入/更新）：`taskType` String 必填，`PA`=上架 / `MV`=移库；`docNo` String（ASN 或移库单号）；`docLineNo` String 可空；`customerId` String；`sku` String；`fmId` String（跟踪号/箱号，存在性判定按 `like 箱号%`）；`taskProcess` String（任务状态，`90`/`99` 为终态，存在性判定取 `not in (90,99)`）；`fmQty_Each` Decimal（任务数量，关箱生成或沿用取箱下待上架库存合计）；`ops_result` String 可空，`Y`=下发成功、`N`=下发失败、空或非 `Y`=待下发；`udf03` String 可空，发送时回写 `interfaceId`（=`mainOrder`），成败均写、重发复用。

`kh_edi_log`（kunhe-webservice 表，WMS 只读查询）：`interface_id` String 必填，幂等键（=`mainOrder`）；`interface_type` String 必填（`KLS_2002`/`KLS_2004`/`KLS_3204` 等）；`warehouse_id` String；`order_no` String；`trace_id` String；`status` Integer（0=待发送、1=成功、-1=失败）；`retry_times` Integer；`req` String。重发判定：`status=1` SHALL NOT 重发，`0/-1` 可重发。

KLS 接口经 kunhe-webservice 转发（WMS 不直连 KLS，地址取 MSE）。统一响应体 `KhBaseResponse`：`code` String（`0000` 为成功，其余为失败）、`message` String（失败原因，透传凯乐士返回）、`result` Object（成功时的业务结果，按接口反序列化）；WMS SHALL 以 `code='0000'` 判定成功，其余一律按失败处理。

KLS-2001 周转箱状态查询（`POST /automation/container/status`）：请求=公共头（WMS 调用方填齐：interfaceId 按 `MD5(接口类型+厂商+warehouseId+containerNo+毫秒)` 生成（厂商取 `OrganizationEnum.KLS`）并随报文上送、warehouseId=C0011、fm/to=KH/KLS、operator=SYS；kunhe-webservice 仅校验非空并覆盖 interfaceType/operateTime，SHALL NOT 代为生成或补默认值，interfaceId 为空返回 `9001`）+ `containerNo`（String 必填）+ `dimension`（String 必填，换箱固定传 `2` 格口级）；响应 result=`containerType` String（1 格口箱/0 常规箱）+ `cellCount` Integer（1/2/4/6）+ `enable` String（`Y`=可用、`N`=不可用，原字段 `emptyFlag` 已更名，webservice 仅透传）；webservice 写 `kh_edi_log`（`status` 0=INIT → 1=SUCCESS / -1=FAIL），非 `0000` 码或异常统一转失败并透传 KLS `message`，WMS 终止换箱；`enable=N` 报「该箱不可用，箱分类：{格口箱|常规箱}，格口数：{格口数}」（由 `containerType`、`cellCount` 填充）；响应另含 `detailList`（箱内有库存时必填、箱级返回）：`lotNum` String WMS批次号 + `qty` Decimal 入库数量，仅供箱维度混放与超重判定（WMS 按 `lotNum` 反查本地 SKU），`detailList` 为空表示箱内无自动化库存。

KLS-2002 品种入库任务下发（POST /putawayTask/send）：请求=公共头 + `containerNo`(目标箱) + `mainOrder`（由 webservice 强制赋值为 `interfaceId`，调用侧传入不采用）+ `detailList`；KLS-2002 与 KLS-3204 共用同一出站报文结构，ASN 已由 kunhe-webservice 下沉至每条明细，字段名 `docNo`（2002=ASN 单号，必填），使同一目标箱合并多个 ASN 的库存后仍可一次关箱下发。明细必填：`docNo`(ASN 单号)、`cellNo`（常规箱=箱号，格口箱=格口号）、`customerId`、`sku`、`lotNum`；可选：`docLineNo`、`qty`、`lotAtt01/02/03/04/07/08/09/10/11/15/18`、`lotAtt04Desc`/`lotAtt07Desc`（质量中文，仅 2002）、`lotAttXX`。响应 result=`mainOrder`（幂等键）。本地「待下发」事务 SHALL 在调用前提交（含任务与日志）；调用失败或超时 SHALL NOT 回滚本地数据、SHALL NOT 重复生成任务或日志，保持「待下发」由重发流程补齐；重发前 EDI 日志已 SUCCESS SHALL NOT 重复下发。

### 仓间隔离约束

换箱按仓隔离，上海仓链路零改动：

1. 编排层隔离：换箱 SHALL 新建独立的 RF Controller 与 Manager，SHALL NOT 修改或复用上海 PC IQC 链路的编排实现（`IQCReceiptController`、`IQCReceiptManager#closeContainer`、`validateContainerHeader` 等），其行为 SHALL 保持与改造前完全一致。
2. 底层复用不复制：库存移动、收货事务日志、上架任务处理 SHALL 调用现有 Proxy/Service 的原子能力，SHALL NOT 复制其实现另存一份；确需扩展时 SHALL 新增方法或重载，SHALL NOT 修改既有方法签名与实现。
3. 改动面硬约束：本模块改动文件清单 SHALL NOT 包含上海链路类；代码评审与流水线 SHALL 以该清单核对，出现即阻断。

## ADDED Requirements

### Requirement: 自动化箱识别与设备解析

系统 SHALL 以三层主数据判定自动化收货，三层语义 SHALL NOT 混用：

1. **自动化箱定义（① 容器规则）**：`kh_container_rule`（kunhe-mdm 维护）中 `warehouseId = RF 登录仓库`、`use_type = OB（入库）`、跟踪号按 `container_header` 前缀命中、且 `auto_box = 'Y'` 即为自动化箱。前缀匹配 SHALL 沿用现网 MDM 实现口径（对跟踪号 `anyMatch(startsWith)`，区分大小写（MDM 为 `startsWith` 原样比较）；格口箱按 `-` 前箱号部分判定），SHALL NOT 在 wms 侧重写匹配逻辑、SHALL NOT 新增多前缀优先级或前缀排序。`container_header` SHALL 仅用于前缀命中与「容器头标类型卡控」中绿通/动销/EVM 分支的收货去向判定，SHALL NOT 参与自动化箱判定。
2. **设备容器规则（②）**：按 ① 命中的 `container_header`，在 `kh_equipment_container` 中匹配 `warehouse_id = RF 登录仓库`、`container_prefix` 命中、`active = 'Y'` 的行，取得 `equipment_id` 及容器级参数：`mix_sku`（Y 允许 / N 不允许）、`mix_sku_num`（SKU 种类限制）、`mix_lot`（混放关键批次）、`mix_simple`（混放相似品）、`mix_bom`（混放组合件）、`mix_medical`（混放医疗器械）、`max_weight`（容器承重）。该表 SHALL NOT 承载自动化箱定义（其无 `auto_box` 字段），是否自动化箱只由 ① 决定。
3. **设备（③）**：按 ② 的 `equipment_id` 取 `bas_equipment`，要求 `activeFlag = 'Y'`、`equipmentType = 'DASS'`（存储密集库代码），取得 `sup_sys`（集成系统）与 `storable_sku_field`（其值为 `bas_sku_udf` 实际列名，如广州仓 `mro_std_robot_sku`）。KLS 接口通过 WebService 调用，地址由 MSE 配置提供，SHALL NOT 取 `remote_url`、SHALL NOT 在本需求内维护接口地址。

解析口径：① 判定为非自动化箱 SHALL 走现网非自动化流程、SHALL NOT 执行自动化校验链；① 同时命中 `use_type = GZKLS/广州凯乐士专用容器` SHALL 报错「该用途是自动化专用容器，请更换」、SHALL NOT 按自动化箱处理；② 无命中、或 ③ 设备未启用（`activeFlag≠Y`）/非 `DASS` SHALL 报错「该自动化箱未关联设备，无效自动化箱」；② 命中多条且指向不同 `equipment_id`、② 命中行均无有效 `equipment_id`、或 ③ 命中多条 SHALL 报错「该容器被多个存储设备关联，无法使用」；② 或 ③ 的必填字段为空 SHALL 报错「设备信息维护缺失」。

跟踪号即容器号：未上自动化的容器不存在实际容器实体，仅以编号代表虚拟容器，故容器头标判定 SHALL 统一以跟踪号为口径，SHALL NOT 另取独立容器号字段。

#### 主数据字段口径（三层）

① `kh_container_rule`（现网表，MDM 维护）：`id` Long 主键；`organizationId` String 必填；`warehouseId` String 必填，匹配 RF 登录仓库；`useType` String 必填，取值统一为代码：`OB`(入库) / `MVIN`(移库上架) / `RPIN`(补货上架) / `GZKLS`(广州凯乐士专用容器) / `INBLT`(入库-绿通) / `INBYK`(入库-越库) / `INBDX`(入库-动销) / `INEVM`(入库-EVM)，代码与 wms-inbound `enums/ContainerUseType` 对齐；本需求 SHALL 在该枚举新增 `MVIN("MVIN","移库上架")`（库与 MDM 侧已使用该代码，现枚举缺失），SHALL NOT 改动或删除既有枚举值，用途匹配 SHALL 按代码值比较、SHALL NOT 使用中文描述；`containerHeader` String 必填，前缀匹配跟踪号，区分大小写（MDM 为 `startsWith` 原样比较）；`autoBox` String 必填，`Y`/`N`，自动化箱判定唯一依据；`mixedSkuFlag`/`mixedLotattFlag` 现网混放标识（本需求混放口径改取 ②）；`maxQty` Integer 现网 OEM 整箱数（本需求不使用）。

② `kh_equipment_container`（本期 MDM 新建，他人实现维护功能，本需求只读）：`warehouse_id` String 必填，匹配 RF 登录仓库；`container_prefix` String 必填，按 ① 命中的 `container_header` 前缀匹配；`equipment_id` String 必填，外键指向 `bas_equipment.equipmentId`；`active` Char(1) 必填，`Y`/`N`；`mix_sku` Char(1) 必填，`Y` 允许混放 / `N` 禁止；`mix_sku_num` Integer 可空，空=不限；`mix_lot` Char(1) 必填，`Y` 允许 / `N` 禁止；`mix_simple` Char(1) 必填，`Y` 允许 / `N` 禁止；`mix_bom` Char(1) 必填，`Y` 允许 / `N` 禁止；`mix_medical` Char(1) 必填，`Y` 允许 / `N` 禁止；`max_weight` Decimal 必填，容器承重（与 SKU 毛重同单位）。类型与长度最终以 MDM DDL 为准。

③ `bas_equipment`（现网表）：`equipmentId` String 主键；`warehouseId` String 必填；`activeFlag`（列 `active_flag`）String 必填，`Y` 启用；`equipmentType` String 必填，本需求要求 `DASS`（存储密集库的设备类型代码，库里存代码、不存中文名）；`sup_sys` String 必填，集成系统，`GZKLS`/`广州凯乐士` 走自动化分支；`remote_url` 现网列，本需求 SHALL NOT 用于 KLS 接口路由（地址由 MSE 配置）；`maxWeight` String 设备级承重（本需求承重取 ② `max_weight`，设备级不参与）；`zoneGroup` String，设备所属库区组（现网列，本需求库位关联改按 `equipment_id`，不使用该列）；`storable_sku_field` String 必填（现网列，UAT 已存在；即「SKU 可入标识」）：**其值 SHALL 为 `bas_sku_udf` 的实际列名**（广州仓为 `mro_std_robot_sku`），SKU 是否可入 SHALL 读取 `bas_sku_udf.<storable_sku_field 的值>`，SHALL NOT 写死 `hiRobotSku` 或任何固定列名。

设备关联库位口径（④ 库位基础资料 `bas_location`，现网表，本期只读）：`bas_location.equipment_id`（已新增，UAT 已加列）与 ③ `bas_equipment.equipmentId` 绑定。自动化库位 SHALL 以 `warehouseId` 相同、`equipment_id` = 设备 `equipmentId`、库位类型为自动化库位筛选，多条时按 PRD 口径任取一条（不额外定义排序约束）；库位编码前缀 `KLSROBOT` 仅作一致性校验、不参与筛选。使用字段：`locationId` String 主键、`warehouseId` String 必填、`equipment_id` String（已新增，关联设备 `equipmentId`）、`locationCategory` String 必填（「库位类型」，代码表 `LOC_CAT`：上海 C0018=`RT`「上海紧固件 HiRobot 自动化库」，现有库位 `locationId=HIROBOT`；广州 C0011=`GT`「广州凯乐士自动化库」，编码已新增，库位记录由数据维护方配置、本需求不承担）、`putawayLogicalSequence` String（上架顺序）、`locationUsage` String 必填（存储库位/箱拣选位）、`locationHandling` String 必填（含仅限于箱）。若某设备无关联自动化库位，SHALL 按「设备信息维护缺失」报错。

容器规则、设备容器规则、设备集成资料均为本需求的外部依赖，由 kunhe-mdm 维护，本系统 SHALL 只读调用查询接口，SHALL NOT 在本需求内实现上述主数据的维护界面或写入逻辑；若现网缺少查询接口，本系统 MAY 自行实现只读查询，但 SHALL NOT 承担数据维护职责。设备差异 SHALL 以 ③ 的 `sup_sys` 路由，当前仅实现 `GZKLS/广州凯乐士` 分支，其余集成系统 SHALL 保留可扩展分支，SHALL NOT 将凯乐士逻辑写死为唯一路径。`kh_equipment_container` 的数据维护 SHALL 由 MDM 侧承担，本需求上线前 SHALL 至少维护本仓设备容器的混放参数与承重记录，否则自动化收货按上述解析口径报错。MDM 查询依赖（kunhe-mdm 只读接口，本需求按「现有可用则用、否则自行实现只读查询」执行）：① `GET /api/v1/containerRule/getContainerRule(warehouseId, useType, traceId)` 现有可用，前缀为区分大小写 `startsWith`，SHALL 直接复用；② 现有 `listByPrefix` 仅返回设备 ID、`list` 按设备查询且不过滤 `active`，不满足本需求，SHALL 自行实现只读接口 `GET /v1/equipmentContainer/listByPrefixDetail(warehouseId, containerPrefix)`，返回 `List<EquipmentContainerVO>`（`equipment_id`、`mix_sku`、`mix_sku_num`、`mix_lot`、`mix_simple`、`mix_bom`、`mix_medical`、`max_weight`）且仅含 `active='Y'` 行；③ `/v1/basEquipment/get` 现不返回 `storable_sku_field`（`BasEquipmentPO`/VO 缺该字段），SHALL 自行实现：`BasEquipmentPO` 增加 `storable_sku_field` 映射、`BasEquipmentVO` 增加 `storableSkuField`；`isAutoBox`（①②求交集）SHALL NOT 使用，自动化箱判定 SHALL 自行按 ① `getContainerRule` + `autoBox='Y'`；MDM 维护页与保存校验由 MDM 团队负责，本需求 SHALL NOT 修改、SHALL NOT 依赖其字典配置。前置：mdm-client SHALL 补 `listByPrefixDetail` 方法与 `BasEquipmentVO.storableSkuField` 字段并发版，wms-inbound 升级依赖后方可调用。②③ 的 MDM 侧实现与 mdm-client 补齐由本需求模块 `mdm-automation-query` 承载。

箱库存与格口库存口径：格口库存 SHALL 以 `跟踪号 = 格口号` 查询；箱库存（含格口箱全量）SHALL 以 `跟踪号 like 箱号%` 查询，箱号取格口号 `-` 前部分。

工作台校验口径：RF 标准收货链路 SHALL NOT 校验工作台——现网 `TraceIdReq` 不含工作站字段、`RcvManager#rcvCheckTraceId` 也无工作台校验，本期 SHALL NOT 为此新增入参或改造 RF 登录。广州自动化收货的正确性 SHALL 依靠设备解析（存储密集库设备）与 KLS 箱状态校验保障。上海 PC IQC 链路 `IQCReceiptManager` 中的「自动化工作台 `AUTO_JGJ`」断言 SHALL 保持原样、SHALL NOT 因本需求被删除、放宽或复用为 RF 校验。

#### Scenario: 常规箱按箱号收货
- **WHEN** 扫描的跟踪号属于常规箱（无格口，编码不含 `-`）
- **THEN** 系统按箱号维度执行自动化校验与库存累计

#### Scenario: 格口箱按格口号收货
- **WHEN** 扫描的跟踪号属于格口箱（编码为箱号 + `-` + 格口序号）
- **THEN** 系统按扫描的格口号累计本次收货库存；混放组合件、混放医疗器械、超重三项 SHALL 按箱维度判定（解析为箱号并汇总箱下全部格口，仅统计已收货待上架库存；目标箱为空箱、KLS 无既有库存，2001 `detailList` 非空即按非空箱拦截），其余混放校验（同 SKU 货主、SKU 种类、关键批次、相似品）按扫描值（`跟踪号 = 格口号`）判定；关箱以箱为单位

#### Scenario: 设备未关联或重复关联
- **WHEN** ② `kh_equipment_container` 无 `active='Y'` 的匹配行，或 ② 命中多条且指向不同 `equipment_id`，或 ③ 按 `equipment_id` 命中多条启用设备
- **THEN** 分别报错「该自动化箱未关联设备，无效自动化箱」「该容器被多个存储设备关联，无法使用」，本次收货终止

#### Scenario: 设备容器规则多条但指向同一设备
- **WHEN** ② 命中多条但全部指向同一 `equipment_id`，且 ③ 该设备唯一、`activeFlag='Y'`、`equipmentType='DASS'`（存储密集库代码）
- **THEN** 取该设备继续自动化校验，SHALL NOT 报「该容器被多个存储设备关联」

#### Scenario: 设备容器规则未维护
- **WHEN** ① `kh_container_rule` 判定为自动化箱，但 ② `kh_equipment_container` 无 `active='Y'` 的匹配行（或该行 `equipment_id` 指向的设备不满足 ③ `activeFlag='Y'` 且 `equipmentType='DASS'`（存储密集库代码））
- **THEN** 报错「该自动化箱未关联设备，无效自动化箱」，本次收货终止

#### Scenario: 三层职责不混用
- **WHEN** ② `kh_equipment_container` 中维护了某前缀的混放与承重参数，但 ① `kh_container_rule` 中该箱 `auto_box ≠ 'Y'`
- **THEN** 系统按非自动化箱处理，SHALL NOT 因 ② 存在记录而执行自动化校验链

### Requirement: 自动化校验链（按操作时序）

RF 自动化收货的现网操作时序为：扫描 ASN 单 → 扫描 SKU → 输入数量 → 扫描跟踪号 → 点确定（需录入效期时先弹窗录入再确定，否则直接确认）→ ASN 未收完则回到扫描 SKU 循环，收完则进入关箱。广州 C0011 自动化箱 SHALL 在「扫描跟踪号」与「点确定」之间增加「基础资料采集判定」：RF 前端扫描跟踪号后 SHALL 先调 `GET /api/standardReceipt/rf/baseData/collect/check`（入参 `warehouseId`、`sku`、`customerId`（可选，本次收货 ASN 行货主）、`traceId` 扫描值原样传；服务端优先按 `customerId` + `sku` 查产品档案，未传 `customerId` 时回退按 `sku` 查询；`bas_sku` 主键为 货主+SKU，多货主命中取首条），服务端按 ①→②→③ 判定跟踪号是否自动化箱并检查本次 SKU 重体主数据：非自动化箱返回 `needCollect=false`；自动化箱且毛重/长/宽/高/体积任一为空返回 `true`；本接口 SHALL NOT 写任何数据、SHALL NOT 调用 KLS。`needCollect=true` 时前端 SHALL 先跳转基础资料采集界面，采集完成后保留 `SKU/数量/跟踪号` 再调 `/rf/traceId/check`；`false` 时直接调 `/rf/traceId/check`。系统 SHALL 按该时序执行以下校验，任一不通过 SHALL 终止本次收货并在消息栏提示对应文案，且 SHALL NOT 写入库存：

- 扫描 SKU 时仅做条码解析与 SKU 采集，SHALL NOT 执行自动化相关校验（此时尚未扫描跟踪号，无法判定是否收进自动化设备）；
- 扫描跟踪号时执行前置 ASN 卡控、①→③ 自动化箱与设备解析、容器头标类型卡控及箱分类一致性校验，并按第 1→12 步顺序执行全部校验（含 SKU 可入、SKU 同步、同 SKU 多货主、混放各维度、重体主数据（兜底）、超重）；
- 点确定时仅执行效期校验与确认收货，SHALL NOT 重复执行上述校验；跟踪号为自动化箱且需录入批次属性时，批次属性窗口点击确认 SHALL 先执行节点二「混放关键批次」检查（见「效期与批次属性校验」），通过后采集确认、执行效期校验与「ASN 是否收货完成」判定。确认收货节点的现网基础资料采集 SHALL 按 `/rf/traceId/check` 返回的 `gzAutoBox` 标记（跟踪号是否为广州自动化箱，按 ①→②→③ 判定）决定：`true` SHALL NOT 再次采集，直接确认收货（采集判定已在扫描跟踪号前完成，且第 11 步已兜底保证重体数据完整）；`false`（非自动化箱）SHALL 沿用现网采集逻辑。服务端 SHALL NOT 判定「是否采集过」。

前置 ASN 卡控（仅广州 C0011、集成系统=GZKLS）：进入下列校验前 SHALL 先判定本次收货 ASN 是否可入自动化密集库——取本次收货 ASN 头的类型编码 `doc_asn_header.asnType`，在系统代码表 `bsm_code` 按 `warehouseId = RF 登录仓库`、`codeType = 'ALLOW_IN_DASS_ASNTYPE'`、`activeFlag = 'Y'` 查询并取 `outerCode` 集合（`codeId` 为行序号，SHALL NOT 用作匹配值；广州 C0011 现配 `outerCode`=100、101）；ASN 类型在集合内则继续，集合为空或未命中 SHALL 报错「当前ASN类型不可入自动化密集库！」并终止本次收货。上海仓 C0018 及集成系统非 GZKLS 的自动化箱 SHALL NOT 执行本项。

1. SKU 可入自动化（广州动态字段口径）：先取 ③ `bas_equipment.storable_sku_field`，**其值 SHALL 是 `bas_sku_udf` 表的实际列名**（广州仓为 `mro_std_robot_sku`，SHALL NOT 固定写死 `hiRobotSku`）；再按货主 + SKU 查询 `bas_sku_udf`，读取 `bas_sku_udf.<该列名>` 的值：等于 `N` SHALL 报错「该 SKU 不可入自动化」；不等于 `N`（含空值、`Y` 及其他取值）SHALL 视为可入。上海 OEM 现网 `hiRobotSku='Y'` 的断言 SHALL 保持原样、SHALL NOT 被本规则替换，上海分支行为不变。
2. 周转箱可用性：调用 KLS-2001 周转箱状态查询，`containerNo` SHALL 原样传 RF 扫描值（扫描格口号亦原样传，WMS SHALL NOT 解析为箱号），`dimension` 固定传 1（箱级）；以返回的可用标识判定：可用 SHALL 继续，不可用 SHALL 报错「该箱不可用，箱分类：{格口箱|常规箱}，格口数：{格口数}」（箱分类取 `containerType`：0=常规箱、1=格口箱；格口数取 `cellCount`）。该字段语义已由 KLS 侧由「是否空箱」调整为「是否可用」，WMS SHALL 只按可用性判定，SHALL NOT 改写 `containerNo`；箱分类与扫描值一致性 SHALL 校验：`containerType=1`（格口箱）而扫描值不含 `-` SHALL 报「格口箱，请扫描格口码收货」，`containerType=0`（常规箱）而扫描值含 `-` SHALL 报「常规箱，请扫描箱号收货」，一致则继续。
3. SKU 主数据同步：`集成系统 = GZKLS` 时，按货主 + SKU 查询 `bas_sku_udf.kls_result`，值不等于 `Y` SHALL 报错「该 SKU 未同步设备，不可收货到自动化箱」。
4. 目标箱 WMS 可用性：SHALL 按箱维度（扫描格口号时解析为箱号；任务 `fmId` 与库存 `traceId` 均以 `like '箱号%'` 前缀匹配）判定，与换箱目标箱共用同一实现 `GzBoxUsableService`，SHALL NOT 修改冻结的现网 `IQCReceiptManager#traceIdUsable`（上海/现网链路保持原行为）；判定项仅 3 项：存在拣货任务、非默认收货库位库存 `qty/qtyRpIn/qtyRpOut/qtyMvIn/qtyMvOut` 任一非 0、存在未完成上架任务且该箱已关箱（`kh_work_container.close_flag='Y'`）；SHALL NOT 校验不同批次待上架库存占用（混放关键批次由本链第 7 步与批次属性窗口确认节点按设备 `mix_lot` 与 `MRO_INB_LOTATTR_RULE` 校验）。判定为不可用 SHALL 提示「非空箱（拣货/移动/上架），不可用」，并 SHALL 清空跟踪号输入框、光标回到跟踪号框。另 SHALL 校验目标箱库存用途不混用：查该箱下 `inv_lot_loc_id`（跟踪号 `like '箱号%'`）已收货待上架库存所在库位，存在以 `MV` 开头的库位库存（移库上架）SHALL 报错「箱库存库位异常」，仅 `STAGE` 开头（入库上架）方可继续；该判定 SHALL 以库存库位前缀为据，SHALL NOT 使用任务表判定用途。
5. 同 SKU 货主一致：该跟踪号已收货未上架的同 SKU 存在多个货主（含本次待收 SKU）SHALL 报错「同 SKU 不可混放多货主库存」。
6. 混放 SKU：设备「混放 SKU=允许」且该跟踪号（扫描值）已收货未上架 SKU 种类（含本次）超过「SKU 种类限制」（空表示不限）SHALL 报错「超出 SKU 种类限制」；「混放 SKU=禁止」且种类超过 1 SHALL 报错「不可以混放 SKU」。
7. 混放关键批次（节点一，扫描跟踪号时，仅限「无批次属性」SKU）：按货主 + SKU 查询本次待收 SKU 的产品档案批次属性（`bas_sku.lot_id`），等于 `002`（无效期无供应商批次）或 `HL002`（HL无效期无供应商批次）时 SHALL 在本步执行，其余取值（会弹批次属性窗口）SHALL 跳过本步、改在「效期与批次属性校验」的批次属性窗口确认节点执行。执行口径（两节点相同）：读取本仓系统代码 `MRO_INB_LOTATTR_RULE` 的本仓活动配置项作为关键批次属性；按当前跟踪号头标经 ① → ② 查到设备自动化容器「混放关键批次」（`kh_equipment_container.mix_lot`），等于「禁止」（`N`）且本次待收 SKU 的关键批次属性与该 SKU 在此跟踪号（扫描值）已收货未上架库存的关键批次属性不同 SHALL 报错「不允许混放批次」；等于允许、或箱内无该 SKU 库存 SHALL 放行。比对口径：按 `MRO_INB_LOTATTR_RULE` 的 `outerCode` 列出的 `lotAttXX` 逐项与 `inv_lot_att` 对应列相等，本次 SKU 的入库日期（`lotAtt03`）按「效期与批次属性校验」同口径取值。
8. 混放相似品：设备「混放相似品=禁止」且本次 SKU 与该跟踪号（扫描值）已有 SKU 判定为相似品 SHALL 报错「不允许混放相似品」，相似品判定 SHALL 复用现网 RF 上架的相似品处理逻辑。
9. 混放组合件与非组合件：设备该项为禁止时，箱号下全部格口已收货待上架 SKU 的组合件属性（按箱号汇总，扫格口号时解析为箱号）与本次 SKU 不一致 SHALL 报错「组合件和非组合件不可混放」。
10. 混放医疗器械：设备该项为禁止时，箱号下全部格口已收货待上架 SKU 的医疗器械属性（按箱号汇总）（取 `bas_sku.udf01`，有值即判定为医疗器械）与本次 SKU 不一致 SHALL 报错「医疗器械和非医疗器械不可混放」。
11. 重体主数据（兜底）：采集判定已在扫描跟踪号前由 `/rf/baseData/collect/check` 完成，本步 SHALL 仅校验、SHALL NOT 跳转：本次 SKU 的毛重、长、宽、高、体积任一为空时 SHALL 报错「请先完成基础资料采集」并终止本次收货；本步仅对广州自动化箱执行，此时 `/rf/traceId/check` 出参 SHALL 返回 `gzAutoBox=true`。
12. 超重：按 ② `kh_equipment_container.max_weight`（容器承重）计算 `已收货待上架数量 × 毛重 + 本次待收数量 × 毛重`（常规箱按箱号汇总，格口箱按箱号下全部格口汇总），超过承重 SHALL 报错「超重，无法收货」；`max_weight = 0` SHALL 视为不限承重，跳过本步校验直接放行。

箱维度判定（第 9/10/12 步）SHALL 统计库存表 `inv_lot_loc_id` 中该箱号下（`跟踪号 like '箱号%'`）已收货待上架的库存；目标箱 SHALL 必须为空箱，KLS 侧不应存在既有库存（2001 `detailList` 必为空），故 SHALL NOT 需要拉取 KLS 库存参与判定；若 2001 返回 `detailList` 非空（箱内已有 KLS 上架库存）SHALL 视为非空箱，按「非空箱（拣货/移动/上架），不可用」拦截并终止本次收货；已关箱的箱 SHALL NOT 再收货。

本节混放开关、SKU 种类限制与承重参数 SHALL 取自 ② `kh_equipment_container`（按 ① 命中头标匹配 `container_prefix` + `warehouse_id` + `active='Y'`）；集成系统 `sup_sys` SHALL 取自 ③ `bas_equipment`（`activeFlag='Y'`、`equipmentType='DASS'`（存储密集库代码））；KLS 调用地址 SHALL 取自 MSE 配置，SHALL NOT 取自 ③。三层解析 SHALL NOT 互相替代。

以上校验失败时 SHALL NOT 调用 KLS-2002，SHALL NOT 产生库存与任务数据。

#### 外部接口契约（经 kunhe-webservice 转发，仅集成系统=GZKLS）

WMS SHALL NOT 直连 KLS：各接口统一调用 kunhe-webservice（`AutomationController`），由 webservice 以 WebService 方式转发凯乐士并落 EDI 日志；调用地址由 MSE 配置提供，SHALL NOT 取 ③ `bas_equipment.remote_url`、SHALL NOT 硬编码。

公共报文头（各接口必带，由 WMS 调用方在调用 kunhe-webservice 前填齐）：`interfaceId`（**由 WMS 生成**，按 `MD5(接口类型+厂商+业务键+毫秒)` 生成、32 位小写，厂商取值固定为 `OrganizationEnum.KLS`（`KLS`，凯乐士）；2001/2002/3204 业务键=`warehouseId+containerNo`，2004/3206 业务键=`warehouseId+docNo+containerNo`；重发复用已存值、SHALL NOT 重新生成）、`warehouseId`（固定 C0011）、`fmOrganizationId`=`KH`、`toOrganizationId` SHALL 取 `OrganizationEnum.KLS.getCode()`（SHALL NOT 以 `"KLS"` 字符串字面量硬编码）、`operator`=`SYS`；kunhe-webservice 仅校验上述字段非空（任一为空返回 `9001` 并指明字段，如「参数校验失败:interfaceId」「参数校验失败:operator」），SHALL NOT 代为生成或补默认值，仅覆盖 `interfaceType`（按接口枚举固定赋值，不以入参为准）与 `operateTime`（取当前时间）。

KLS-2001 周转箱状态查询（`POST /automation/container/status`，kunhe-webservice `AutomationController#containerStatus` → `AutomationManager#containerStatus`）：触发点=校验链第 2 步（扫描跟踪号）；关箱与取消收货 SHALL NOT 调用 KLS-2001（换箱的目标箱可能已有累计库存或 KLS 库存，2001 可能误报不可用；拆箱目标箱必须为空箱，不适用本项）；请求=公共头 + `containerNo`（String，必填；RF 扫描原值，箱号查整箱、格口号查单格口，WMS SHALL NOT 解析为箱号）+ `dimension`（String，必填；标准收货扫描跟踪号固定传 `1` 箱级；换箱扫描目标箱传 `2` 格口级；拆箱扫描目标箱传 `1`），2001 的 interfaceId 由 WMS 调 webservice 前生成（业务键=`warehouseId + containerNo`）并随公共头一并上送；响应 result 为对象：`containerType` String（`1` 格口箱/`0` 常规箱）+ `cellCount` Integer（1/2/4/6）+ `enable` String（`Y`=可用、`N`=不可用；原字段 `emptyFlag` 已更名为 `enable`，webservice 仅透传）+ `detailList`（箱内有库存时必填、箱级返回）：`lotNum` String WMS批次号 + `qty` Decimal 入库数量；标准收货要求目标箱为空箱，`detailList` 非空即按非空箱拦截；webservice 调用前后 SHALL 写 `kh_edi_log`（`status` 0 待发送 → 1 成功 / -1 失败，`interface_type=KLS_2001`、`interface_id`=interfaceId、关键字=containerNo），KLS 返回码非 `0000` 或网络异常 SHALL 统一转失败应答并透传 KLS `message`，WMS SHALL 终止收货并报错；返回不可用报「该箱不可用，箱分类：{格口箱|常规箱}，格口数：{格口数}」（由 `containerType`、`cellCount` 填充）。可用时 SHALL 校验箱分类与扫描值一致：`containerType=1` 而 `containerNo` 不含 `-` 报「格口箱，请扫描格口码收货」；`containerType=0` 而 `containerNo` 含 `-` 报「常规箱，请扫描箱号收货」；一致则继续。`containerNo` 仍按扫描原值传递，不因校验改写。WMS SHALL 以可用标识判定箱是否可用，并 SHALL 用 `containerType`/`cellCount` 填充不可用提示文案与执行箱分类一致性校验；SHALL NOT 据此改写 `containerNo`（扫描原值原样透传与写库）。

KLS-2002 品种入库任务下发（POST /putawayTask/send）：触发点=关箱确认；请求=公共头 + `containerNo`（箱号）+ `mainOrder`（由 webservice 强制赋值为 `interfaceId`，调用侧传入不采用，2003/2004 关联键）+ `detailList`；KLS-2002 与 KLS-3204 共用同一出站报文结构，明细单号统一为 `docNo`（2002=ASN 单号），ASN 单号已由 kunhe-webservice 下沉至明细，支持一箱合并多个 ASN 一次下发。明细必填：`docNo`（ASN 单号）、`cellNo` 格口号或箱号、`customerId` 货主、`sku`、`lotNum` WMS 批次号；可选：`docLineNo` 单号行号、`qty`、`lotAtt01/02/03` 生产/失效/入库日期、`lotAtt04/07` 质量状态与描述、`lotAtt04Desc`/`lotAtt07Desc` 质量状态/描述中文（仅 2002）、`lotAtt08` 寄售供应商、`lotAtt09` 供应商批次、`lotAtt10` 首批次号、`lotAtt11` 供应商编码、`lotAtt15` 股东、`lotAtt18` 库存标识、`lotAttXX` 备用批属性。响应以 `code='0000'` 判定成功；`result` 为 `mainOrder`（幂等键，webservice 强制=interfaceId），可空，为空 SHALL 视为成功并按本地已生成的 `interfaceId` 作为 `mainOrder` 回写，SHALL NOT 以 `result` 非空作为成功前置条件。本地「待下发」事务 SHALL 在调用前已提交（含任务与日志），调用失败或超时 SHALL NOT 回滚本地数据、SHALL NOT 重复生成任务或日志，保持「待下发」由重发流程补齐；重发前 EDI 日志已 SUCCESS SHALL NOT 重复下发。

KLS-2004 品种入库明细取消（POST /putawayTask/cancel）：触发点=取消收货确认（流程由模块 `pc-receipt-control` 定义，本处仅定义报文契约）；请求=公共头 + `mainOrder`（同 2002 流水号，必填）+ `docNo` + `containerNo`；响应 result 为空，以返回码判定——成功=允许取消，按现网逻辑取消收货明细；非成功码或调用异常=不允许，提示「禁止，此箱在自动化中已无法取消」且 WMS 侧不取消。未传 `mainOrder` 时 SHALL 报错，SHALL NOT 以箱号自行推测。

KLS-3204 移库品种入库任务（POST /moveInTask/send）：触发点=移库箱关箱与拆箱完成（公共关箱方法按用途路由）；请求=公共头 + `containerNo`（箱号）+ `mainOrder`（由 webservice 强制赋值为 `interfaceId`，调用侧传入不采用，**3205** 关联键）+ `detailList`（与 2002 同结构，必填 `docNo` 移库单号、`cellNo`、`customerId`、`sku`、`lotNum`，可选 `docLineNo`、`qty` 及批次字段；`lotAtt04Desc`/`lotAtt07Desc` 仅 2002 使用、3204 不填；移库单号已由头部下沉至明细）；响应 result=`mainOrder`（幂等键）。移库上架任务是否已发送 SHALL 沿用现网口径以任务表 `tsk_tasklists.ops_result` 判定：`Y`=已发送，空或非 `Y`=未发送；发送完成 SHALL 回写任务 `ops_result`（成功 `Y`、失败 `N`）及任务 `udf03`=interfaceId（成败均写）；关箱表 `udf03` 同为下发成功才回写、失败保持为空。本地「待下发」事务 SHALL 在调用前已提交，调用失败或超时 SHALL NOT 回滚本地任务与日志、保持未发送由重发流程补齐。

KLS-3205 移库品种入库任务回告（入站，KLS→kunhe-webservice，`POST /automation/moveInTask/callback`，webservice 转发 flux `a25InvBizSrv/.../ediMoveCompleteServiceImpl/moveInTaskCallback`）：请求=公共头 + `mainOrder`（必填，同 3204 流水号）+ `docNo`（必填，移库单号）+ `containerNo`（必填，周转箱号），无明细行与数量；响应统一 `KhBaseResponse`。WMS SHALL 以 `mainOrder` 关联 KLS-3204 下发记录，命中「移库待上架」任务即按箱级整箱完成上架，SHALL NOT 校验明细与数量。

统一失败口径：超时与重试以 webservice 网关配置为准。校验类调用（KLS-2001）SHALL 在本地库存写入前完成，失败 SHALL NOT 产生库存或任务数据；下发类调用（KLS-2002/KLS-3204）SHALL 在本地「待下发」短事务提交后执行，失败或超时 SHALL NOT 回滚已提交的任务与日志，保持「待下发」由重发流程补齐；取消类调用（KLS-2004）失败 SHALL NOT 执行本地取消。

#### Scenario: 广州 ASN 类型不可入自动化
- **WHEN** 广州 C0011 扫描自动化箱跟踪号，本次收货 ASN 的 `asnType` 未在本仓 `ALLOW_IN_DASS_ASNTYPE` 活动配置的 `outerCode` 集合中（或该仓无活动配置）
- **THEN** 报错「当前ASN类型不可入自动化密集库！」，本次收货不落库

#### Scenario: 上海自动化箱不受 ASN 卡控
- **WHEN** 上海 C0018 扫描自动化箱跟踪号
- **THEN** 不执行 `ALLOW_IN_DASS_ASNTYPE` 卡控，收货行为与上线前一致

#### Scenario: 周转箱在自动化系统中不可用
- **WHEN** KLS-2001 返回可用标识为不可用（`N`），返回 `containerType=1`、`cellCount=4`
- **THEN** 报错「该箱不可用，箱分类：格口箱，格口数：4」，本次收货不落库

#### Scenario: 箱分类与扫描值不符
- **WHEN** KLS-2001 返回可用，`containerType=1`（格口箱）但扫描值不含 `-`，或 `containerType=0`（常规箱）但扫描值含 `-`
- **THEN** 分别报错「格口箱，请扫描格口码收货」「常规箱，请扫描箱号收货」，本次收货终止

#### Scenario: 超出承重
- **WHEN** ② `kh_equipment_container.max_weight > 0` 且箱级累计重量（含本次待收）超过该值
- **THEN** 报错「超重，无法收货」，本次收货不落库

#### Scenario: 设备不限承重
- **WHEN** ② `kh_equipment_container.max_weight = 0`
- **THEN** 视为不限承重，跳过超重校验，本次收货按正常流程继续（重体主数据缺失时仍按第 11 步兜底报错）

#### Scenario: 缺少重体主数据（采集判定）
- **WHEN** 扫描跟踪号后调用 `/rf/baseData/collect/check`，跟踪号为自动化箱且本次 SKU 的毛重、长、宽、高、体积任一为空
- **THEN** 返回 `needCollect=true`，前端先跳转基础资料采集界面，采集完成返回后保留原扫描信息并调用 `/rf/traceId/check`，不写库存

#### Scenario: 非自动化箱无需采集判定
- **WHEN** 调用 `/rf/baseData/collect/check` 且跟踪号按 ①→②→③ 判定为非自动化箱
- **THEN** 返回 `needCollect=false`，不检查重体主数据；`/rf/traceId/check` 出参 `gzAutoBox=false`，确认收货沿用现网采集逻辑

#### Scenario: 重体主数据兜底校验
- **WHEN** 调用 `/rf/traceId/check` 时本次 SKU 的毛重、长、宽、高、体积任一仍为空（未经过采集判定或采集未完成）
- **THEN** 报错「请先完成基础资料采集」，不跳转采集界面，不写库存

#### Scenario: SKU 不可入自动化
- **WHEN** 按 ③ `bas_equipment.storable_sku_field` 给出的列名（广州仓 `mro_std_robot_sku`）查询 `bas_sku_udf`，该列值为 `N`
- **THEN** 报错「该 SKU 不可入自动化」，本次收货不落库

#### Scenario: 目标箱存在在途任务
- **WHEN** 箱号（格口箱按 `-` 前箱号）经箱维度可用性判定（`GzBoxUsableService`）为被占用（拣货任务、非默认收货库位库存非 0、未完成上架且已关箱任一命中）
- **THEN** 提示「非空箱（拣货/移动/上架），不可用」，清空跟踪号输入框并将光标回到跟踪号框，本次收货终止

#### Scenario: 目标箱已有移库库位库存
- **WHEN** 扫描跟踪号时，该箱下 `inv_lot_loc_id`（跟踪号 `like '箱号%'`）已收货待上架库存所在库位以 `MV` 开头
- **THEN** 报错「箱库存库位异常」，本次收货终止，不继续后续校验、不落库

#### Scenario: 目标箱在自动化系统中已有库存
- **WHEN** 扫描跟踪号时 KLS-2001 返回 `detailList` 非空（箱内已有 KLS 上架库存）
- **THEN** 视为非空箱，提示「非空箱（拣货/移动/上架），不可用」，清空跟踪号输入框并定位光标，本次收货终止

#### Scenario: SKU 未同步设备
- **WHEN** 集成系统=GZKLS 且本次 SKU 的 `bas_sku_udf.kls_result` 值不等于 `Y`
- **THEN** 报错「该 SKU 未同步设备，不可收货到自动化箱」，本次收货不落库

#### Scenario: 同 SKU 多货主混放
- **WHEN** 该跟踪号已收货未上架的同 SKU 存在多个货主（含本次待收 SKU 的货主）
- **THEN** 报错「同 SKU 不可混放多货主库存」，本次收货不落库

#### Scenario: 超出 SKU 种类限制
- **WHEN** ② `mix_sku='Y'` 且该跟踪号（扫描值）已收货未上架 SKU 种类（含本次）超过 `mix_sku_num`（非空时）
- **THEN** 报错「超出 SKU 种类限制」，本次收货不落库

#### Scenario: 禁止混放 SKU
- **WHEN** ② `mix_sku='N'` 且该跟踪号（扫描值）已收货未上架 SKU 种类（含本次）大于 1
- **THEN** 报错「不可以混放 SKU」，本次收货不落库

#### Scenario: 非自动化箱批次属性窗口不做混放检查
- **WHEN** 跟踪号为非自动化箱，批次属性窗口点击确认
- **THEN** 不执行混放关键批次检查，行为与上线前一致

#### Scenario: 禁止混放相似品
- **WHEN** ② `mix_simple='N'` 且本次 SKU 与该跟踪号（扫描值）已有 SKU 经现网 RF 上架相似品逻辑判定为相似品
- **THEN** 报错「不允许混放相似品」，本次收货不落库

#### Scenario: 组合件与非组合件混放
- **WHEN** ② `mix_bom='N'` 且箱号下全部格口已收货待上架 SKU 的组合件属性与本次 SKU 不一致
- **THEN** 报错「组合件和非组合件不可混放」，本次收货不落库

#### Scenario: 医疗器械混放
- **WHEN** ② `mix_medical='N'` 且箱号下全部格口已收货待上架 SKU 的医疗器械属性与本次 SKU 不一致
- **THEN** 报错「医疗器械和非医疗器械不可混放」，本次收货不落库

### Requirement: 容器头标类型卡控（越库/绿通/动销/EVM）

系统 SHALL 按「越库 → 绿通 → 动销 → EVM」顺序判定容器业务类型（该顺序来自 PRD 的容器类型判定次序，SHALL NOT 与容器头标前缀匹配混为一谈）：越库容器 SHALL 继续原有流程且不进入自动化校验；绿通、动销、EVM 容器允许对应属性货品收货到自动化箱，且 SHALL 将下列规则改为按 ① `kh_container_rule.auto_box` 判定（`auto_box = 'Y'` 为自动化容器）——非绿通可收货到自动化绿通跟踪号，但不可收货到非自动化绿通跟踪号；动销品同理（自动化箱 可收，非自动化箱 不可收）。EVM 容器 SHALL 维持现有校验。容器头标前缀匹配 SHALL 沿用现网 `anyMatch(startsWith)` 口径，SHALL NOT 引入多前缀优先级。本节判定 SHALL NOT 替代自动化箱定义，仅在满足 ① 自动化箱定义（`warehouseId=RF 登录仓库`、`use_type=OB`、`container_header` 前缀命中、`auto_box='Y'`）时方执行自动化校验。

广州走 **RF 标准收货**（`StandardReceiptController#checkTraceId` → `RcvManager#rcvCheckTraceId` → `traceIdContainerCheck`），与上海 PC IQC 收货（`IQCReceiptManager#validateContainerHeader`）是两条独立链路。本需求对容器类型卡控的改造 SHALL 只发生在 RF 链路：

- 越库：`crossFlag=Y` 的越库分支 SHALL 保持现状；非越库命中 INBYK 头标 SHALL 继续报「禁止使用越库跟踪号」，SHALL NOT 放宽（越库货品不入自动化）。
- 绿通：`greenFlag=Y` 分支 SHALL 保持现状；**非绿通**且本仓系统参数 `GREEN_CHANNEL_RCV_TRACEID_CTRL2` 开启、跟踪号命中 INBLT 绿通头标时，SHALL 新增例外——目标跟踪号在 ① `kh_container_rule` 中 `auto_box = 'Y'`（自动化箱）时放行并进入自动化校验链；`auto_box ≠ 'Y'` SHALL 维持原文案「禁止使用绿通跟踪号」。
- 动销：非动销 SKU 且本仓系统参数 `ABC_TRACEID_CTRL` 开启、跟踪号命中 INBDX 动销头标时（物料组 201 仍按现网跳过），SHALL 新增例外——目标跟踪号在 ① `kh_container_rule` 中 `auto_box = 'Y'`（自动化箱）时放行并进入自动化校验链；`auto_box ≠ 'Y'` SHALL 维持原文案「普通商品不允许使用动销跟踪号」；开关关闭时 SHALL 保持现网行为（不做动销校验）。
- 上海 PC IQC 链路的 `validateContainerHeader`（INBLT/INBYK 头标一律拦截）SHALL 保持零改动。

#### Scenario: 非绿通货品收进自动化绿通箱
- **WHEN** 扫描跟踪号为绿通用途且 ① `kh_container_rule.auto_box = 'Y'`，本次 SKU 非绿通货品
- **THEN** 系统允许收货并通过后续自动化校验

#### Scenario: 非绿通货品收进普通绿通箱
- **WHEN** 扫描跟踪号为绿通用途且 ① `kh_container_rule.auto_box ≠ 'Y'`，本次 SKU 非绿通货品
- **THEN** 系统按现有逻辑报错拦截

#### Scenario: RF 绿通开关下自动化箱放行
- **WHEN** RF 标准收货扫描的跟踪号命中 INBLT 绿通头标、本仓 `GREEN_CHANNEL_RCV_TRACEID_CTRL2` 开启、且该跟踪号在 ① `kh_container_rule` 中 `auto_box = 'Y'`
- **THEN** 系统放行并进入自动化校验链，不再报「禁止使用绿通跟踪号」

#### Scenario: RF 绿通开关下非自动化箱仍拦截
- **WHEN** 同上条件但该跟踪号在 ① `kh_container_rule` 中 `auto_box ≠ 'Y'`
- **THEN** 系统维持报错「禁止使用绿通跟踪号」

#### Scenario: 非动销商品收进自动化动销箱
- **WHEN** `ABC_TRACEID_CTRL` 开启、本次 SKU 为非动销商品、跟踪号命中 INBDX 动销头标，且该跟踪号在 ① `kh_container_rule` 中 `auto_box = 'Y'`
- **THEN** 系统放行并进入自动化校验链，不再报「普通商品不允许使用动销跟踪号」

#### Scenario: 非动销商品收进非自动化动销箱
- **WHEN** 同上条件但该跟踪号在 ① `kh_container_rule` 中 `auto_box ≠ 'Y'`
- **THEN** 维持报错「普通商品不允许使用动销跟踪号」

#### Scenario: 越库不放宽
- **WHEN** RF 标准收货非越库场景扫描命中 INBYK 越库头标
- **THEN** 系统仍报「禁止使用越库跟踪号」，SHALL NOT 因自动化箱放行

#### Scenario: 自动化头标但非自动化箱
- **WHEN** 扫描跟踪号头标命中现网自动化前缀（anyMatch startsWith），但在 ① `kh_container_rule` 中不满足 `warehouseId=RF 登录仓库` 或 `use_type=OB` 或 `auto_box='Y'`
- **THEN** 按非自动化箱处理，不执行自动化校验链

### Requirement: 效期与批次属性校验

自动化箱 SHALL 禁止同 SKU 不同效期收货：本次 SKU 为效期管理商品，且该 SKU 在当前跟踪号（箱号或格口号）已收货待上架库存的效期（生产日期/失效日期）与本次不同时，SHALL 报错「自动化箱禁止同 SKU 不同效期收货」。质量状态为不良品（`lotAtt04=02`「不良品」）或过期品（`lotAtt04=08`「过期仓」）时 SHALL 报错「不良品和过期品不可入自动化」（取值口径：用户录入值优先，未录入取 ASN 明细 `lotAtt04`；字典 `AsnDetailLotAtt04Status` 中无「货期品」项）。效期管理或供应商批次管理商品在确认收货后 SHALL 按现网逻辑跳转批次属性采集界面（是否跳转由现网 `GET /rf/confirm/lotAttr/check` 按 `bas_sku.lot_id` 判定，SHALL NOT 改签名）。

混放关键批次节点二（批次属性窗口确认）：跟踪号为集成系统=GZKLS 的自动化箱（按 ① → ② → ③ 判定）时，批次属性窗口点击【确认】SHALL 先调用 `POST /api/standardReceipt/rf/lotAttr/mixLot/check`（RF 前端经 wmsv5-c0001srv 转发），服务端执行「混放关键批次」检查，口径与校验链第 7 步相同（读本仓 `MRO_INB_LOTATTR_RULE` 活动配置、按跟踪号头标取 ② `kh_equipment_container.mix_lot`，本次关键批次属性取窗口录入值）：等于「禁止」且本次录入的关键批次属性与该 SKU 在此跟踪号已收货未上架库存的关键批次属性不同 SHALL 返回「不允许混放批次」、SHALL NOT 落库，RF 前端 SHALL 停留在批次属性窗口并 SHALL NOT 调用收货确认；跟踪号为非自动化箱或非 GZKLS 集成系统 SHALL 直接返回通过、SHALL NOT 执行本检查。本接口 SHALL NOT 写数据、SHALL NOT 调用 KLS，两节点 SHALL 复用同一服务方法。检查通过后 SHALL 按现网逻辑确认收货（含效期校验），再判定「ASN 是否收货完成」：

- ASN 未收货完成：界面跳转扫描收货窗口，SHALL 保留本次跟踪号（SHALL NOT 清空）以便用户直接点【关箱】；非自动化箱沿用现网跳转与初始化行为；
- ASN 正好收货完成：系统自动弹出关箱窗口（图 6）并带入信息——常规箱带入箱号；格口箱扫描格口码时 SHALL 将格口码转换为箱号带入，并带入该箱号下所有已收货待上架格口的收货信息：格口号、格口收货 SKU 品类数、格口收货 SKU 总数。

入库日期（`lotAtt03`）取值口径：批次属性窗口采集值优先（仅会弹窗的 SKU 可录入）；未弹窗（`bas_sku.lot_id` = `002`/`HL002`）或窗口未录入时沿用现网 RF 口径——ASN 明细 `lotAtt03` 非空则取之，否则取收货确认当日日期（现网由系统参数 `LCK_L03=Y` 对空值默认当前日期，UAT 与生产均已配置）；落库后 SHALL NOT 更新。关键批次比对时本次 SKU 的入库日期 SHALL 按此口径取值，与箱内已有库存 `inv_lot_att.lotAtt03` 比较。

#### Scenario: 同 SKU 不同效期
- **WHEN** 效期管理 SKU 已在当前箱内有待上架库存且效期与本次不一致
- **THEN** 报错「自动化箱禁止同 SKU 不同效期收货」

#### Scenario: 无批次属性 SKU 扫描时拦截混放批次
- **WHEN** 本次 SKU 产品档案批次属性 = `002`/`HL002`，扫描跟踪号为自动化箱，② `mix_lot='N'`，且本次 SKU 关键批次属性（入库日期按 ASN 明细值或当日）与该 SKU 在此跟踪号已收货未上架库存不同
- **THEN** 扫描跟踪号时报错「不允许混放批次」，不弹批次属性窗口，本次收货不落库

#### Scenario: 批次属性窗口确认时拦截混放批次
- **WHEN** 本次 SKU 产品档案批次属性 ≠ `002`/`HL002`，扫描跟踪号时该 SKU 在箱内无库存或批次相同而通过，批次属性窗口录入的关键批次属性与该 SKU 在此跟踪号已收货未上架库存不同，② `mix_lot='N'`
- **THEN** 批次属性窗口点击确认时报错「不允许混放批次」，停留在窗口，不落库

#### Scenario: ASN 未收货完成保留跟踪号
- **WHEN** 自动化箱批次属性窗口确认通过且本次收货后 ASN 仍未收货完成
- **THEN** 界面跳转扫描收货窗口并保留本次跟踪号，用户可直接点【关箱】

#### Scenario: 格口箱收货完成自动关箱带入格口信息
- **WHEN** 扫描格口码收货使 ASN 正好收货完成
- **THEN** 自动弹出关箱窗口，带入格口码转换后的箱号，以及该箱号下所有已收货待上架格口的格口号、格口收货 SKU 品类数、格口收货 SKU 总数

### Requirement: 关箱

系统 SHALL 在 RF 标准收货新增【关箱】按钮（ASN 扫描窗口、扫描收货窗口、批次属性录入窗口三个入口），并在 ASN 正好收货完成时自动弹出关箱界面（图 6）。关箱以箱为单位：扫描格口号 SHALL 解析为箱号。同一 ASN 收进多个箱时 SHALL 按箱独立关箱：仅「本次收货使该 ASN 正好收货完成」的那一箱自动弹出关箱界面；此前已收完的自动化箱 SHALL 由用户手工点【关箱】；若收完该 ASN 的当次跟踪号不是自动化箱，SHALL NOT 自动弹出，其余自动化箱仍需手工关箱。

关箱前校验：跟踪号在 ① `kh_container_rule` 中非自动化箱（`use_type=OB` 且 `auto_box ≠ 'Y'`）SHALL 报错「非自动化箱」；② → ③ 解析不到本仓启用的存储密集库设备（`equipmentType='DASS'`） SHALL 报错「无效自动化箱」；箱级无已收货待上架库存 SHALL 报错「是空箱，无法关箱」；关箱 SHALL NOT 调用 KLS-2001 校验箱可用性（目标箱可能已有自动化库存，2001 可能误报不可用）；已关箱 SHALL 报错「该箱已关闭，无需再次关箱」，同一箱不可重复关箱。「补关箱」（现场漏关箱但箱已投线）由他方功能实现，本需求 SHALL NOT 实现该功能、SHALL NOT 因补关箱放宽本校验；补关箱 SHALL 复用下述公共关箱能力，仅覆盖入库上架箱；移库上架箱的关箱/补发由拆箱模块按其 PRD 实现，不在公共关箱能力范围。

关箱预校验：用户点击【关箱】时，RF 前端 SHALL 先调用 `POST /api/standardReceipt/rf/box/close/precheck`（入参 `warehouseId`、`traceId` 为 RF 当前跟踪号框的扫描值原样传；箱号解析规则：扫描值中不含 `-` 视为箱号原样使用，含 `-` 视为格口号、取 `-` 前字符为箱号），空箱校验按解析后的箱号查箱级已收货待上架库存，预校验通过才弹出关箱界面并回填解析后的箱号，用户确认关箱后才真正调用 `/rf/box/close`。预校验 SHALL 执行与关箱前校验相同的四项本地校验（非自动化箱、无效自动化箱、空箱、已关箱），SHALL NOT 调用 KLS-2001、SHALL NOT 写任何数据；任一项失败 SHALL 返回对应报错且不弹窗；跟踪号为空 SHALL 报错「请扫描跟踪号」。真正关箱接口 SHALL 再次执行同一套校验（服务间直连调用方不经过预校验），SHALL NOT 以预校验结果代替。

术语：「已关箱」= `kh_work_container.close_flag='Y'`，表示关箱动作已执行并锁定收货，不代表自动化已受理；「关箱成功」= 任务 `tsk_tasklists.ops_result='Y'`，表示已下发且自动化已受理。二者 SHALL NOT 互相替代：能否继续入货看「已关箱」（锁箱即不可再入），是否已生效看「关箱成功」；箱可用性/占用判定 SHALL 取「已关箱」，SHALL NOT 以「关箱成功」替代。

关箱界面 SHALL 展示箱号与格口明细（格口号、SKU 品类数、SKU 总数），无库存的格口不展示；常规箱 SHALL 展示一条以箱号为格口号的记录。该明细 SHALL 由 RF 端 SQL 配置查询直接展示，本需求 SHALL 仅提供查询 SQL，SHALL NOT 新增后端明细接口。确认关箱 SHALL 按「本地短事务 → 接口 → 状态回写」执行：先提交本地短事务——目标箱置为「待下发」并锁定收货、按任务存在性口径决定是否生成入库上架任务（`任务类型=PA` + 跟踪号 `like '箱号%'` + `状态 not in (90,99)`；命中即视为已创建、SHALL NOT 重复生成或累加数量，未命中 SHALL 生成，SHALL NOT 校验既有任务内容是否正确；SHALL NOT 创建或改动 `MV` 任务），写操作日志（`kh_service_log`，`menucode`/`action_code` 按 `sourceScene` 推导：缺省 `RF_STANDARD_RECEIPT`→`RCV003`/`1333`，换箱 `BOX_SWAP_COMPLETE`→`RCV110`/`1419`，补关箱 `SUPPLEMENT_CLOSE` 不写）；集成系统为 GZKLS 时再调用 KLS-2002，顺序 SHALL 与上海 OEM 现网一致：① 完成上述本地短事务（插入/更新 `kh_work_container` 为 `close_flag='Y'` 并锁定收货，`udf03` 暂不写）；② 调 KLS-2002（`mainOrder` = `interfaceId`，发送时按 `MD5(interfaceType + vendorCode + warehouseId + containerNo + 生成时刻毫秒)` 生成（`vendorCode` 取值 `OrganizationEnum.KLS`），任务表 `udf03` 已有值则复用）；③ 收到响应后回写任务表 `tsk_tasklists`：`ops_result`（成功 `Y`、失败 `N`）与 `udf03`=interfaceId，成败均写；④ 仅 2002 成功时回写 `kh_work_container.udf03`=interfaceId，失败保持为空（成功留痕；取消收货的判定依据为任务表 `tsk_tasklists.udf03` 非空且 `ops_result='Y'`，不取关箱表 `udf03`）。重发复用任务表 `udf03`（为空才重新生成）、SHALL NOT 重复插入关箱记录；下发状态 SHALL NOT 落 `kh_work_container`，统一以任务表 `tsk_tasklists.ops_result` 判定（`Y`=已下发）。成功 SHALL 回写「已下发」，失败或超时 SHALL 保持「待下发」并提示可重发，用户可在 RF 异常处理界面重发。重发前 SHALL 按 interfaceId 查询 kunhe-webservice EDI 日志：已 SUCCESS SHALL NOT 重复下发、仅回写状态；INIT 或 FAIL 方可重发。「待下发」与「已下发」均锁定收货，仅可通过取消收货反向解除。

关箱能力 SHALL 在 wms-inbound 内拆为两个公共方法，职责互不重叠：`closeBox(箱号)` **仅支持入库上架用途**（RF 标准收货、入库换箱、补关箱），负责校验 → 本地短事务（置「待下发」、锁定收货、入库上架任务存在性校验/幂等生成（不存在则生成、已存在则沿用）、写日志），**不直接选择下发报文**，SHALL NOT 支持移库上架；`sendInboundDetail(箱号)` 保留按用途路由（用途=入库 → KLS-2002，用途=移库上架 → KLS-3204）并完成状态回写与幂等重发（`mainOrder` = interfaceId），不判关箱、不负责锁定/任务/日志。标准拆箱目标箱 SHALL NOT 调用 `closeBox`：拆箱兼有入库上架与移库上架，SHALL 在拆箱模块现有逻辑内按其 PRD 自行实现关箱（锁定、任务存在性判定、日志），仅复用 `sendInboundDetail` 完成下发与状态回写。

用途由服务端统一判定，调用方 SHALL NOT 传入或自行区分：查该箱下已收货待上架库存（`inv_lot_loc_id`，跟踪号 `like 箱号%`）所在库位，库位编码以 `STAGE` 开头（如 STAGEC0011）判定为入库上架，以 `MV` 开头（如 MVC0011）判定为移库上架；同一箱同时存在两类库位库存 SHALL 报错「箱库存库位异常」并终止，不生成任务、不下发；`closeBox` 判定为移库上架 SHALL 报错并终止（公共关箱 SHALL 仅支持入库上架，移库上架的关箱与下发由拆箱模块按其 PRD 自行实现）；箱下查无待上架库存时（仅适用于 `sendInboundDetail`，如拆箱源箱已无库存；`closeBox` 遇空箱仍按「是空箱，无法关箱」终止）SHALL 兜底按该箱下上架任务 `task_type` 判定：存在 `MV` 为移库上架，否则为入库；判定结果 SHALL 写入操作日志与接口响应。上架任务生成时点 SHALL 按场景区分：RF 标准收货与入库换箱 SHALL 均在关箱时生成（换箱确认环节 SHALL NOT 生成或累加目标箱上架任务，仅完成库存移动与收货事务复制；广州自动化换箱为新增功能，上海现网无换箱）；标准拆箱 SHALL 在录入数量确认拆分时生成（「拆箱完成」仅为关箱与下发触发点）。`closeBox` 的任务处理 SHALL 仅处理入库上架任务，SHALL NOT 创建或改动 `MV` 任务（移库上架任务由拆箱/移库业务在确认环节生成），SHALL NOT 校验既有任务内容是否正确（任务正确性由创建方保证）：按存在性口径判断 `任务类型=PA` + 跟踪号 `like '箱号%'` + `状态 not in (90,99)`，命中即视为已创建，SHALL NOT 重复生成、SHALL NOT 累加数量；未命中 SHALL 生成，其中「格口号」对格口箱取格口号、对常规箱取箱号（常规箱无格口，KLS-2002 `cellNo` 同此口径）；`mainOrder` 任务表 `udf03` 已有则复用、无则在发送时生成并回写任务表，重发 SHALL NOT 重新生成；重复关箱或重发 SHALL NOT 重复创建任务，下发接口 SHALL 严格按用途选择（上架箱发 KLS-2002、移库上架箱发 KLS-3204，二者 SHALL NOT 互串、SHALL NOT 同时发送）。

关箱生成的入库上架任务（`tsk_tasklists`）SHALL 显式赋值全部非空列，SHALL NOT 依赖数据库默认值：`taskProcessMsg`、`priority`、`fmUom` 三列在库中无默认值，缺值即插入失败，故 SHALL 固定取 `taskProcessMsg='Putaway Task'`、`priority='3'`（与现网上架任务生成口径一致）、`fmUom='EA'`（本模块 `fmQty`/`fmQty_Each` 均按 EA 数写入，SHALL NOT 按包装单位拆分）；`organizationId`、`warehouseId`、`taskId`、`taskId_Sequence`、`taskType`、`taskProcess`、`customerId`、`sku`、`fmLotNum` 沿用既有赋值，SHALL NOT 留空。

关箱生成的入库上架任务其余字段 SHALL 与上海 OEM 自动化收货建任务（a21InbBizSrv `ReceivingProcessDataService`/`WholeReceivingProcessDataService` 向 `tsk_tasklists` 插入的字段集）同名同口径补齐：`docType`（ASN 号非空且非 `*` 取 `ASN`，否则 `*`）、`fmPackId`/`planToPackId`（按单号+行号取 `doc_asn_details.packId`）、`fmLocation`（库存所在库位，本场景为 `STAGE` 暂存库位）、`logicalFmSequence`（`bas_location.putawayLogicalSequence`，按 `fmLocation` 取）、`planToLotNum`=库存批次、`planToUom`=`EA`、`planToQty`/`planToQty_Each`=待上架数量、`planToLocation`=关箱解析出的自动化库位（`bas_location` 按 ④ 设备 `equipment_id` + 库位类型 `GT` 解析，与关箱校验同源，SHALL NOT 写死 `KLSROBOT` 前缀）、`PlanLogicalToSequence`（该自动化库位的 `putawayLogicalSequence`）、`planToId`=跟踪号（与 `fmId` 同值）、`openWho`=操作用户、`lotAtt01`~`lotAtt24`=库存批次属性、`totalGrossWeight`/`totalNetWeight`/`totalCubic`/`totalPrice`=待上架数量 × `bas_sku` 单位 `grossWeight`/`netWeight`/`cube`/`price`；`create_TransactionId` 与收货事务 `paTaskId`/`paSequence` 回填 SHALL 与上海同口径：收货环节已将事务行写为 `paTaskId='*'`、`paSequence='0'`，关箱生成 PA 任务后 SHALL 在同一短事务内按「该箱（`toId like '箱号%'`）+ `docNo`=ASN + `docLineNo`=任务行号 + `toLotNum`=任务批次 + `transactionType='IN'` + `status='99'` + `paTaskId='*'`」回填 `act_transaction_log`：`paTaskId`=任务 `taskId`、`paSequence`=任务 `taskIdSequence`、`paFlag='Y'`（兼容 `paTaskId` 为空的行）；`create_TransactionId` SHALL 取该事务 `transactionId`。回填 SHALL 每 ASN 行/批次只命中本周期收货事务、SHALL NOT 回填历史事务（以 `paTaskId='*'` 过滤），SHALL NOT 改动上海既有 `updateActTransactionLog` 口径；取消收货 SHALL NOT 依赖该关联，仍直查任务表（见 pc-receipt-control）。

调用组合：RF 标准收货关箱、入库换箱完成（目标箱）SHALL 调用 `closeBox` + `sendInboundDetail`；标准拆箱完成（自动化目标箱）SHALL NOT 调用 `closeBox`，由拆箱模块按 PRD 自行实现目标箱关箱后仅调用 `sendInboundDetail`；标准拆箱的源箱 SHALL 仅调用 `sendInboundDetail`（源箱已关箱，SHALL NOT 重复置关箱、SHALL NOT 重复生成任务）；补关箱由他方功能实现，入库上架箱 SHALL 复用同一 `closeBox` + `sendInboundDetail`（服务端判定为入库上架即发 KLS-2002），移库上架箱不在公共关箱范围，SHALL NOT 另写一份、SHALL NOT 绕过幂等判重。入口差异（校验口径、调用来源 `sourceScene`）由调用方传入；`sourceScene` 取值 `RF_STANDARD_RECEIPT`（RF 标准收货）/`BOX_SWAP_COMPLETE`（换箱完成）/`SUPPLEMENT_CLOSE`（他方补关箱），仅用于日志埋点，SHALL NOT 参与用途判定与接口路由；操作日志 `menucode`/`action_code` SHALL NOT 由调用方传参，由服务端按 `sourceScene` 推导：`RF_STANDARD_RECEIPT`→`RCV003`/`1333`（写 `kh_service_log`）、`BOX_SWAP_COMPLETE`→`RCV110`/`1419`（写 `kh_service_log`）、`SUPPLEMENT_CLOSE`→不写 `kh_service_log`（仅保留关箱业务日志：应用业务日志记录 `warehouseId`、箱号、`user`、`sourceScene`、操作时间，关箱事实以 `kh_work_container` 记录为准，本需求 SHALL NOT 新增日志表）；RF 前端可不传 `sourceScene`（缺省 `RF_STANDARD_RECEIPT`），服务间调用 SHALL 必传。RF 前端经 wmsv5-c0001srv 调用；其他内部服务 SHALL 直连 wms-inbound 暴露的接口，SHALL NOT 经 c0001srv 转发。现网 PC IQC 关箱接口（`IQCReceiptController#closeContainer`）SHALL 保持入参、出参与行为不变，本公共能力只复用其原子步骤（暂存库位取箱库存、由 `lotNum` 解析 ASN/行号、`kh_work_container` 幂等判定、待收数量计算）。

界面跳转 SHALL 由 RF 前端按自身入口自行处理，服务端 SHALL NOT 接收入口标识：ASN 扫描窗口入口返回 ASN 扫描窗口；扫描收货窗口/批次属性录入窗口入口在 ASN 状态 >= 完全收货时自动弹出关箱窗口（图 6，带入规则见「效期与批次属性校验」），部分收货时返回扫描收货窗口并初始化，但自动化箱 SHALL 保留本次跟踪号以便用户直接点【关箱】（非自动化箱沿用现网行为）。

#### Scenario: ASN 收货完成自动关箱
- **WHEN** 本次收货使 ASN 正好收货完成且跟踪号为自动化箱
- **THEN** 系统弹出关箱窗口，常规箱带入箱号；格口箱将格口码转换为箱号带入，并带入该箱号下所有已收货待上架格口的格口号、格口收货 SKU 品类数、格口收货 SKU 总数

#### Scenario: 同一 ASN 收进多箱
- **GIVEN** 同一 ASN 分别收进多个自动化箱
- **WHEN** 本次收货使该 ASN 正好收货完成
- **THEN** 仅当次收完对应的那一箱自动弹出关箱界面，其余此前已收完的自动化箱由用户手工点【关箱】，不自动弹窗

#### Scenario: ASN 收货完成但当次为非自动化箱
- **WHEN** 本次收货使 ASN 正好收货完成且当次跟踪号不是自动化箱
- **THEN** 不自动弹出关箱界面，其余已收完的自动化箱仍需手工关箱

#### Scenario: 关箱不校验箱可用性
- **GIVEN** 自动化箱已有收货待上架库存
- **WHEN** 用户执行关箱
- **THEN** 不调用 KLS-2001 校验箱可用性，仅按非自动化箱、无效自动化箱、空箱、已关箱等本地校验执行，通过后直接进入下发

#### Scenario: 关箱预校验通过
- **WHEN** 用户点击【关箱】，跟踪号框为格口号且四项本地校验全部通过
- **THEN** 预校验返回解析后的箱号，前端弹出关箱界面并回填箱号；用户确认后才调用 `/rf/box/close`，该接口再次执行同一套校验后下发

#### Scenario: 关箱预校验不通过
- **WHEN** 跟踪号框为空，或跟踪号命中非自动化箱、无效自动化箱、空箱、已关箱任一项
- **THEN** 预校验返回对应报错（为空报「请扫描跟踪号」），不弹出关箱界面，不调用 `/rf/box/close`，不写任何数据

#### Scenario: 空箱关箱
- **WHEN** 箱级无已收货待上架库存
- **THEN** 报错「是空箱，无法关箱」，不调用 KLS-2002

#### Scenario: 关箱成功
- **WHEN** 校验通过并确认关箱（`sourceScene=RF_STANDARD_RECEIPT` 或未传）
- **THEN** 置关箱并锁定收货，按入库上架任务存在性口径（`PA` + 跟踪号 like 箱号% + 状态 not in (90,99)）判断：已创建则沿用、未创建则生成（不创建/改动 `MV` 任务），按 `sourceScene` 推导写入 `kh_service_log`（`RF_STANDARD_RECEIPT`→RCV003/1333），调用 KLS-2002 下发（不发 KLS-3204），成功后回写「已下发」，界面按入口规则跳转

#### Scenario: 换箱完成关箱操作日志
- **WHEN** 他方（入库换箱）以 `sourceScene=BOX_SWAP_COMPLETE` 调用公共关箱
- **THEN** 本地短事务按同一口径执行，写 `kh_service_log` 时 `menucode='RCV110'`、`action_code='1419'`（由服务端按 `sourceScene` 推导，调用方 SHALL NOT 传 `menucode`/`action_code`），随后下发 KLS-2002 并回写状态

#### Scenario: 补关箱不写操作日志
- **WHEN** 他方（补关箱）以 `sourceScene=SUPPLEMENT_CLOSE` 调用公共关箱
- **THEN** 本地短事务与下发按同一口径执行，但 SHALL NOT 写 `kh_service_log`；仅保留关箱业务日志（应用业务日志记录 `warehouseId`、箱号、`user`、`sourceScene`、操作时间），关箱事实以 `kh_work_container` 记录为准

#### Scenario: 关箱任务幂等（已创建沿用、未创建生成）
- **GIVEN** 拆箱已在确认环节为目标箱生成上架任务，或换箱已累计目标箱库存（尚未生成任务）
- **WHEN** 对该箱执行关箱
- **THEN** 按入库上架任务存在性口径（`PA` + 跟踪号 like 箱号% + 状态 not in (90,99)）判断：已创建则沿用、数量不累加；未创建则按该箱待上架库存合计生成任务（不创建/改动 `MV` 任务）；`mainOrder` 于发送时生成、任务 `udf03` 已有则复用，SHALL NOT 重复生成任务或累加数量，正常下发并回写状态

#### Scenario: 关箱生成的 PA 任务非空列齐备
- **GIVEN** 关箱按存在性口径未命中既有任务，需为该箱待上架库存生成入库上架任务
- **WHEN** 写入 `tsk_tasklists`
- **THEN** 每条任务 SHALL 显式赋值 `taskProcessMsg='Putaway Task'`、`priority='3'`、`fmUom='EA'`，其余非空列沿用既有赋值，SHALL NOT 留空依赖库默认值

#### Scenario: 箱库存库位异常
- **GIVEN** 同一箱下同时存在 `STAGE` 前缀与 `MV` 前缀库位的待上架库存
- **WHEN** 执行关箱
- **THEN** 报错「箱库存库位异常」，终止处理，不生成任务、不下发

#### Scenario: 源箱无库存时兜底判定用途
- **GIVEN** 拆箱源箱已无待上架库存，该箱下存在 `task_type='MV'` 的上架任务
- **WHEN** 对源箱调用 `sendInboundDetail`
- **THEN** 兜底判定为移库上架，调用 KLS-3204（不发 KLS-2002）

### Requirement: 接收 KLS-3205 移库品种入库任务回告

系统 SHALL 接收 KLS-3205 移库品种入库任务回告并在箱级完成移库上架：

1. 回告仅含 `mainOrder`、`docNo`（移库单号）、`containerNo`，无明细行与数量；SHALL 以 `mainOrder` 关联 KLS-3204 下发记录，SHALL NOT 校验明细与数量。
2. 命中该箱「移库待上架」任务 SHALL 按箱级整箱完成上架：库存移至自动化库位（③ `bas_equipment.sup_sys=GZKLS` 时取本仓 `activeFlag='Y'`、`equipmentType='DASS'`（存储密集库代码） 的设备关联库位，库位编码前缀 `KLSROBOT`），库存 SHALL NOT 保留跟踪号，并生成移库上架事务。
3. 查不到「移库待上架」任务 SHALL 返回错误且 SHALL NOT 落库。
4. 上海 OPS 回告口径 SHALL 保持原样，SHALL NOT 因本分支而改变。
5. KLS-3205 的接收处理实现归属 flux 移库侧（`a25InvBizSrv`），本需求只定义契约与库存结果口径，SHALL NOT 在 wms-inbound 重复实现。

#### Scenario: 移库箱回告完成上架
- **GIVEN** KLS-3204 已下发（`mainOrder`=KLS32040001、移库单号=MV001、箱号=ZXY0000002）且 WMS 存在该箱「移库待上架」任务
- **WHEN** 收到 KLS-3205 回告
- **THEN** 按箱级整箱完成移库上架：库存移至自动化库位（不保跟踪号）并生成移库上架事务

#### Scenario: 移库箱无待上架任务
- **WHEN** 回告的 `mainOrder`/移库单号/箱号查不到「移库待上架」任务
- **THEN** 返回错误，不移动库存

### Requirement: 取消收货

取消收货的自动化箱兼容与 KLS-2004 调用 SHALL 由模块 `pc-receipt-control` 承载，本模块 SHALL NOT 实现、SHALL NOT 重复定义；本模块关箱产生的 `kh_work_container.close_flag`、PA 任务 `udf03`/`ops_result` 为其判定依据。

### Requirement: 到货异常挂起卡控（RF）

到货异常挂起 SHALL 为 RF 标准收货页面功能（wms-inbound `StandardReceiptController` 的 `/rf/exp/traceId/occupied`、`/rf/exp/get`、`/rf/exp/confirm`，扫描跟踪号节点由 `TraceIdManager#rcvExpTraceIdCheck` 承载），校验 SHALL 加在该功能的扫描跟踪号节点、SHALL NOT 在 PC 侧新增：跟踪号为自动化箱（① `kh_container_rule`：`warehouseId=RF 登录仓库`、`useType=OB`、头标前缀命中、`autoBox='Y'`）SHALL 报错「不可为自动化容器」；容器头标满足 `仓库=C0011` 且 `用途=GZKLS/广州凯乐士专用容器` SHALL 报错「该用途是自动化专用容器，请更换」。上述校验 SHALL NOT 改接口签名；SHALL 按仓库分流，上海行为 SHALL 与上线前一致。预期到货通知单（ASN）右键「确认收货」的自动化箱卡控 SHALL 由模块 `pc-receipt-control` 承载，本模块 SHALL NOT 实现、SHALL NOT 重复定义。IQC 收货菜单 SHALL NOT 纳入本期改动（广州仓不开放该菜单权限）。

#### Scenario: 到货异常挂起扫描自动化箱
- **WHEN** 在 RF 标准收货「到货异常挂起」的扫描跟踪号节点扫描自动化箱跟踪号
- **THEN** 报错「不可为自动化容器」，挂起终止

### Requirement: 系统参数与系统代码

系统参数 `CUS_OEM_HIROBOT_ONOFF` SHALL 仅用于上海仓，广州仓 SHALL NOT 使用该参数驱动任何自动化判断、SHALL NOT 配置该参数的开启明细（广州仓该参数恒为关闭）。广州自动化能力 SHALL 由 ① → ② → ③ 三层主数据驱动：先由 ① `kh_container_rule`（`use_type=OB`、`container_header` 前缀命中、`auto_box='Y'`）判定自动化箱，再由 ② `kh_equipment_container`（`warehouse_id` + `container_prefix` + `active='Y'`）取得 `equipment_id` 与混放/承重参数，最后由 ③ `bas_equipment`（`activeFlag='Y'`、`equipmentType='DASS'`（存储密集库代码））取 `sup_sys` 路由。

现网 `RcvManager#robotCheck`（开关开启时禁止 RF 收货到 `autoBox=Y` 容器）SHALL 保持原实现不变，SHALL NOT 为广州改造该断言；广州因该开关恒关闭天然放行，无需特殊分支。若广州仓误将开关配置为开启，SHALL 按现网报错「不能收货到自动化周转箱」暴露配置错误，SHALL NOT 静默放行。系统 SHALL 使用系统代码 `MRO_INB_LOTATTR_RULE` 按仓配置自动化 MRO 商品的关键批次属性（广州仓 C0011 配置生产日期/失效日期/入库日期/质量状态/质量描述/寄售供应商/供应商批次/股东/库存标识，供应商为非关键项），批次比对 SHALL 读取该配置，SHALL NOT 在代码中写死批次属性。该配置结构 SHALL 按系统代码表 `bsm_code` 实表：`codeType='MRO_INB_LOTATTR_RULE'`；按 `warehouseId = RF 登录仓库` + `activeFlag='Y'` 取活动行；`outerCode` = 批次属性字段名（如 `LOTATT01`），即比对时逐项读取的 `lotAttXX` 列；`codeId` 仅为行号，SHALL NOT 用作匹配值；属性中文名仅为页面描述，不落业务列、SHALL NOT 参与比对。系统代码 `ALLOW_IN_DASS_ASNTYPE`（系统代码表 `bsm_code`，按 `warehouseId` 分仓配置；`codeType='ALLOW_IN_DASS_ASNTYPE'`，`activeFlag='Y'` 的活动项方生效，匹配值取 `outerCode`、`codeId` 仅为行序号、`customerId='*'` 表示全货主适用；UAT 广州 C0011 现配 `outerCode`=100、101）SHALL 用于广州 C0011 扫描跟踪号后的 ASN 卡控；未配置或 ASN 类型未命中即拒绝，SHALL NOT 在代码中写死类型编码；上海 C0018 SHALL NOT 使用该配置。

#### Scenario: 新增仓库接入
- **WHEN** 新仓库配置 `MRO_INB_LOTATTR_RULE` 活动项
- **THEN** 混放关键批次校验按新仓库配置的属性执行，无需改代码

### 接口清单（RF 侧 wms-inbound / PC 侧 wmsv5-a20InbBizWeb、wmsv5-a20InbBizSrv）

复用且 SHALL NOT 改签名：`POST /api/standardReceipt/rf/traceId/check`（扫描跟踪号，自动化校验链挂载点，由 `RcvManager#rcvCheckTraceId` 承载；入参不变，出参 SHALL 新增 `gzAutoBox` 标记——跟踪号是否为广州自动化箱（按 ①→②→③ 判定），是返回 `true`、否则 `false`；c0001srv SHALL 将 `gzAutoBox` 映射为出参 `pkey01`，取值 SHALL 为 `Y`/`N`（`true`→`Y`、`false`→`N`，缺失或异常兜底 `N`，SHALL NOT 输出 `true`/`false`，以适配不支持布尔值的低代码 RF 前端）；前端在确认收货节点按 `pkey01='Y'` 决定是否跳过基础资料采集，服务端 SHALL NOT 判定「是否采集过」）、`GET /rf/asnHeader/get`、`GET /rf/asnDetail/get`、`GET /rf/sku/collect/check`、`GET /rf/confirm/lotAttr/check`、`POST /rf/sku`、`POST /rf/getMessage`；取消收货（仅 PC 列表入口 wmsv5-a20InbBizWeb `DocReceivingCancel`/wmsv5-a20InbBizSrv，不涉及 RF 改动）由模块 `pc-receipt-control` 承载，本模块 SHALL NOT 改动。RF「到货异常挂起」的自动化箱与 GZKLS 专用容器卡控 SHALL 加在 wms-inbound 现网接口 `/rf/exp/traceId/occupied`（扫描跟踪号节点）内，SHALL NOT 改签名、SHALL NOT 新增接口；ASN 右键「确认收货」的卡控由模块 `pc-receipt-control` 承载（wmsv5-a20InbBizWeb `a2002 InbAsnDetailRightKey#confirmReceivingProcess`），本模块 SHALL NOT 改动。

新增（RF 标准收货）：

1. `GET /api/standardReceipt/rf/baseData/collect/check`（基础资料采集判定）：入参 `warehouseId`、`sku`、`customerId`（可选，本次收货 ASN 行货主）、`traceId`（扫描值原样传），c0001srv SHALL 原样透传 `customerId`；服务端优先按 `customerId` + `sku` 查产品档案，未传 `customerId` 时回退按 `sku` 查询（`bas_sku` 主键为 货主+SKU，多货主命中取首条），产品档案无法识别或货主为空 SHALL 返回 `needCollect=false`；出参为对象，字段 `needCollect`——非自动化箱 `false`，自动化箱且本次 SKU 毛重/长/宽/高/体积任一为空 `true`；c0001srv SHALL 将 `needCollect` 映射为出参 `pkey01`，取值 SHALL 为 `Y`/`N`（`true`→`Y`、`false`→`N`，缺失或异常兜底 `N`，SHALL NOT 输出 `true`/`false`）；仅判定，SHALL NOT 写数据、SHALL NOT 调 KLS。
2. `POST /api/standardReceipt/rf/box/close/precheck`（关箱预校验）：入参 `warehouseId`、`traceId`（RF 跟踪号框扫描值原样传；不含 `-` 视为箱号，含 `-` 取 `-` 前字符为箱号）；出参解析后的箱号；执行关箱前四项本地校验，不调 KLS-2001、不写数据；跟踪号为空报错「请扫描跟踪号」。
3. `POST /api/standardReceipt/rf/box/close`：入参 `warehouseId`、`containerNo`、`sourceScene`（调用来源，取值同本 Requirement，缺省 `RF_STANDARD_RECEIPT`，仅用于日志埋点）；SHALL NOT 接收 `menucode`/`action_code` 入参（由服务端按 `sourceScene` 推导）；出参提示文案与判定用途（下发成功返回「关箱成功」；无待下发任务或下发失败/超时返回「已关箱，待下发，可重发」，保持「待下发」由重发流程补齐）；内部复用关箱通用校验（空箱、自动化箱判定、`kh_work_container` 记录），SHALL 再次执行预校验同一套校验，不以预校验结果代替；本接口仅支持入库上架，服务端按箱下已收货待上架库存所在库位判定（`STAGE` 前缀=入库上架，`MV` 前缀=移库上架），判定为移库上架 SHALL 报错终止（不生成任务、不下发、不写关箱记录）；入库上架在本地短事务后经 kunhe-webservice 调用 KLS-2002，并按 `sourceScene` 推导写 `kh_service_log`：`RF_STANDARD_RECEIPT`→RCV003/1333、`BOX_SWAP_COMPLETE`→RCV110/1419；`SUPPLEMENT_CLOSE` SHALL NOT 写 `kh_service_log`（仅保留关箱业务日志）。
4. `POST /api/standardReceipt/rf/lotAttr/mixLot/check`（批次属性窗口确认的混放关键批次检查，节点二）：入参 `warehouseId`、`customerId`、`sku`、`traceId`（RF 当前跟踪号扫描值原样传）、`lotAttrs`（窗口录入的批次属性键值，键为 `lotAttXX`），可选 `asnNo`/`asnLineNo`（本次收货 ASN 单号/行号，用于窗口未录入 `lotAtt03`/`lotAtt04` 时取 ASN 明细兜底，未传则不兜底）；出参校验结果与文案；本接口在混放关键批次检查后同时执行效期与质量状态校验（同 SKU 不同效期、不良品/过期品）；RF 前端经 wmsv5-c0001srv 转发调用，在批次属性窗口【确认】后、调用现网收货确认前执行；非自动化箱直接返回通过；不通过返回「不允许混放批次」且前端停留窗口、不调收货确认；仅判定，SHALL NOT 写数据、SHALL NOT 调 KLS，与 `/rf/traceId/check` 第 7 步复用同一服务方法。
5. 上述关箱接口 SHALL 同时作为服务级接口由 wms-inbound 直接暴露，供内部服务（换箱、补关箱等他方功能）直连调用；拆箱 SHALL NOT 调用公共关箱，仅复用 `sendInboundDetail` 下发；用途无需传参，由服务端统一判定；`sourceScene` 由服务间调用必传、仅用于日志埋点；操作日志 `menucode`/`action_code` SHALL NOT 由调用方传参，由服务端按 `sourceScene` 推导（`RF_STANDARD_RECEIPT`→RCV003/1333、`BOX_SWAP_COMPLETE`→RCV110/1419；`SUPPLEMENT_CLOSE` 不写 `kh_service_log`，仅保留关箱业务日志）。c0001srv SHALL 仅用于 RF 前端转发，SHALL NOT 用于服务间调用。

不新增：箱/格口明细展示 SHALL NOT 新增后端接口，由 RF 端 SQL 配置查询直接展示，本需求仅提供 SQL。

上海 PC IQC 关箱接口 `POST /api/iqc/receipt/close/container` SHALL NOT 修改、SHALL NOT 承载广州 RF 逻辑。

外部依赖：MDM 侧新增 `kh_equipment_container` 只读查询接口（按 `warehouse_id` + `container_prefix` + `active='Y'` 查询），由 MDM 团队实现，本需求只调用；kunhe-webservice 的 KLS-2001/2002/2004/3204/3205/3206 已存在，SHALL NOT 新增接口；KLS-2002/3204 已共用 `KlsInboundTaskSendDTO`，明细单号统一 `docNo`（2002=ASN 单号、3204=移库单号，均下沉明细）；KLS-3205 落 flux `a25InvBizSrv` 的 `moveInTaskCallback` 实现由移库侧交付。

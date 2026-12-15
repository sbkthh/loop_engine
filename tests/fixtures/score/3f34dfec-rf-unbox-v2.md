## ADDED Requirements

### Requirement: 标准拆箱菜单与源箱识别

系统 SHALL 新增 RF 菜单「库存 → 标准拆箱」。拆箱为现网既有功能（上海 C0018 紧固件自动化在用），广州 SHALL 独立实现、SHALL NOT 改造上海拆箱链路：上海 C0018 `ZZ` 头标的拆箱行为 SHALL 与上线前完全一致。RF 页面与接口为全仓一套（统一经 wmsv5-c0001srv 转发），接口层 SHALL 复用现有拆箱接口、SHALL NOT 新增分仓接口；仓库差异 SHALL 在业务层按仓路由（广州 C0011 → kunhe-storage 新建拆箱 Manager，上海 C0018 → 原 Manager）；广州拆箱编排（校验、拆分、关箱、日志）SHALL 实现于 kunhe-storage，SHALL NOT 实现于 wms-inbound。待标准拆箱稳定后再替换旧拆箱菜单，本期 SHALL NOT 改动上海原拆箱界面与操作。广州仓差异：目标箱可为非自动化箱（超大物品转人工区上架），且本期 SHALL NOT 支持补货箱拆箱。

扫描源箱时 SHALL 按以下优先级在任务管理中识别箱业务（均要求跟踪号=源箱号）：

1. `任务类型=上架 且 状态=未完成 且 目标库位 like 'HIROBOT%' 或 'KLSROBOT%'`：入库上架箱。
2. `任务类型=补货 且 状态=未完成 且 目标库位 like 'HIROBOT%'`：补货箱（本期广州不支持）。
3. `任务类型=移动 且 状态=未完成 且 目标库位 like 'HIROBOT%' 或 'KLSROBOT%'`：移库箱。

均未命中 SHALL 报错「不是入库箱、补货箱、移动箱，不可拆」。随后 SHALL 判定自动化箱：在 ① `kh_container_rule` 中按 `warehouseId = RF 登录仓库`、上架箱 `useType = OB`、移库箱 `useType = MVIN`（移库上架）、补货箱 `useType = RPIN`（补货上架）、`containerHeader` 前缀命中（沿用现网 MDM `anyMatch(startsWith)` 口径）、且 `autoBox = 'Y'` 继续，否则报错「只能拆自动化箱」。② `kh_equipment_container` 无 `autoBox` 字段，SHALL NOT 用于自动化箱判定。界面 SHALL 展示当前用途（上架箱/补货箱/移库箱）。

按钮【@源自动化箱】在源箱为空时 SHALL 报错「请录入 源箱号」，非空 SHALL 跳转源箱库存页；扫描成功 SHALL 生成操作日志（`menucode='RCV100'`，`action_code='1410'`）。

#### Scenario: 源箱无对应任务
- **WHEN** 源箱号在任务管理中未命中上架/补货/移动任一类未完成任务
- **THEN** 报错「不是入库箱、补货箱、移动箱，不可拆」

#### Scenario: 非自动化箱
- **WHEN** 源箱容器匹配到头标但自动化箱≠是
- **THEN** 报错「只能拆自动化箱」

#### Scenario: 操作日志 MQ 发送失败
- **GIVEN** 拆箱各节点已完成的业务数据已落库
- **WHEN** `ServiceLogProducer` 发送 `serviceLogTopic` 失败
- **THEN** 仅记录应用错误日志，SHALL NOT 回滚业务数据、SHALL NOT 阻断当前操作或提示用户

### Requirement: 按容器头标路由设备（兼容上海 OEM）

系统 SHALL 按设备维度路由拆箱逻辑，SHALL NOT 把广州凯乐士逻辑写入上海分支：

- 当前仓库 `C0018` 且原箱头标 `ZZ`：判定为上海 OEM 紧固件自动化，SHALL 走现有程序逻辑并保持与当前一致。
- 当前仓库 `C0011` 且原箱头标经 ② `kh_equipment_container`（`warehouse_id` + `container_prefix` + `active='Y'`）解析、再由 ③ `bas_equipment`（`activeFlag='Y'`、`equipmentType='DASS'`（存储密集库代码））取得 `sup_sys = GZKLS/广州凯乐士`：SHALL 由 kunhe-storage 独立实现（新建拆箱 Manager），SHALL NOT 修改上海拆箱 Manager 的既有方法与行为；取 ③ 的 `sup_sys` 与 `storable_sku_field`（其值为 `bas_sku_udf` 实际列名，如 `mro_std_robot_sku`；KLS 地址取 MSE 配置，不取 `remote_url`），取 ② 的 `max_weight`。
- 其他集成系统：SHALL 保留可扩展分支。

#### Scenario: 上海仓拆箱
- **WHEN** 仓库 C0018 扫描 ZZ 头标源箱
- **THEN** 系统走现有紧固件拆箱逻辑，行为与上线前一致

#### Scenario: 广州仓拆箱
- **WHEN** 仓库 C0011 扫描关联 GZKLS 设备的源箱
- **THEN** 系统走广州差异化逻辑（目标箱可为非自动化箱、发送 KLS 接口）

### Requirement: 源箱合法性校验

系统 SHALL 按用途校验源箱：上架箱 SHALL 校验已关箱，未关箱报「该箱未关箱，请走取消收货再重新收货处理」；补货箱本期广州不校验（无补货业务）；移库箱 SHALL 校验已发送 WCS「KLS-3204 移库品种入库明细」接口（沿用现网口径，以任务表 `tsk_tasklists.ops_result='Y'` 判定已发送），未发送报「还未发送设备任务」（用户可在 RF 异常处理界面重发后再拆箱）。

#### Scenario: 上架箱未关箱
- **WHEN** 用途=上架箱且该箱未关箱
- **THEN** 报错「该箱未关箱，请走取消收货再重新收货处理」

#### Scenario: 移库箱未发设备任务
- **WHEN** 用途=移库箱且未发送 KLS-3204
- **THEN** 报错「还未发送设备任务」

### Requirement: 目标箱校验

系统 SHALL 在扫描目标箱时先校验目标箱与源箱是否同一箱：目标箱号（扫描值含 `-` 时取 `-` 前箱号）与源箱号相同 SHALL 报错「不能在原箱中进行拆箱」，清空目标箱输入框并定位光标、终止本次拆箱；不相同 SHALL 继续按以下顺序判定（本项仅适用于广州 C0011 拆箱链路；上海 C0018 `ZZ` 头标目标箱 SHALL 走原逻辑，SHALL NOT 受本项影响）：

1. 目标箱为自动化箱（本项仅适用于广州自动化：本仓 C0011 且经解析为 GZKLS；上海 C0018 `ZZ` 头标目标箱 SHALL 走原逻辑，SHALL NOT 进入 ②/③ 解析与本节校验）：在 ① `kh_container_rule` 中按源箱用途匹配（上架箱 `useType=OB`、移库箱 `useType=MVIN`（移库上架）、补货箱 `useType=RPIN`（补货上架））、`containerHeader` 前缀命中且 `autoBox='Y'`。此时 SHALL 按头标执行 ② `kh_equipment_container` → ③ `bas_equipment` 解析（② 无命中报「该自动化箱未关联设备，无效自动化箱」，② 多命中指向不同设备或 ③ 多命中报「该容器被多个存储设备关联，无法使用」，必填字段为空报「设备信息维护缺失」），`sup_sys` 不为 GZKLS SHALL 报错「请使用同设备周转箱！」
2. 目标箱为非自动化箱：容器头标满足 `仓库=C0011 且 用途=GZKLS/广州凯乐士专用容器` SHALL 报错「该用途是自动化专用容器，请更换」；否则 SHALL 跳过第 1 项与第 3 项（自动化箱判定、②/③ 解析、KLS-2001），继续执行第 4 项（WMS 可用性与库存库位用途）后进入扫描 SKU 环节（本期允许拆到非自动化箱）。
3. 自动化系统可用性：目标箱为自动化箱时 SHALL 先调用 KLS-2001（回告维度=箱级/1），返回不可用（`enable=N`）SHALL 报错「该箱不可用，箱分类：{格口箱|常规箱}，格口数：{格口数}」（由 `containerType` 0=常规箱/1=格口箱、`cellCount` 填充）并清空目标箱输入。可用时 SHALL 校验箱分类与扫描值一致：`containerType=1`（格口箱）而扫描值不含 `-` SHALL 报「格口箱，请扫描格口码收货」；`containerType=0`（常规箱）而扫描值含 `-` SHALL 报「常规箱，请扫描箱号收货」；一致则继续（库存与任务仍按 `-` 前箱号解析，不改写扫描值）。响应另含 `detailList`（箱内有库存时必填、箱级返回：`lotNum` WMS批次号 + `qty` 入库数量），非空 SHALL 视为非空箱，报「非空箱（拣货/移动/上架），不可用」并清空目标箱输入框、定位光标。
4. 目标箱可用性：直接复用现网 `IQCReceiptManager#traceIdUsable(warehouseId, traceId, lotAttVO)` 判定，本模块 SHALL NOT 在其口径外另加「未完成上架一律占用」等例外。占用口径：拣货任务；非默认收货库位库存 `qty/qtyRpIn/qtyRpOut/qtyMvIn/qtyMvOut` 非 0；默认收货库位存在不同关键批次的待上架库存 `qty>0`。未完成上架任务 SHALL 仅在目标箱已关箱（`close_flag='Y'`）时计入占用（沿用现网口径，与标准收货、换箱一致）：拆分确认（扫描 SKU 后录入数量）已生成在目标箱的上架/移库任务，因目标箱此时未关箱 SHALL NOT 计入占用、SHALL NOT 拦截本次扫描；该箱拆箱完成置关箱后，再扫描才会被拦截。术语：「已关箱」= `kh_work_container.close_flag='Y'`，表示关箱动作已执行并锁定收货，不代表自动化已受理；「关箱成功」= 任务 `tsk_tasklists.ops_result='Y'`，表示已下发且自动化已受理。二者 SHALL NOT 互相替代；箱可用性/占用判定 SHALL 取「已关箱」。不可用 SHALL 提示「非空箱（拣货/移动/上架），不可用」并清空输入框、定位光标。另 SHALL 校验目标箱库存用途与源箱一致、不混用：查目标箱下 `inv_lot_loc_id`（跟踪号 `like '箱号%'`）已收货待上架库存所在库位，源箱为上架箱时存在以 `MV` 开头的库位库存、源箱为移库箱时存在以 `STAGE` 开头的库位库存，SHALL 报错「箱库存库位异常」并终止；该判定 SHALL 以库存库位前缀为据，SHALL NOT 使用任务表判定用途。
5. 【@目标箱】为空 SHALL 报错「请录入 目标箱号」；成功 SHALL 生成操作日志（`RCV100`，`action_code='1411'`）。

#### Scenario: 目标箱与源箱为同一箱
- **WHEN** 扫描的目标箱号（扫描值为格口号时取 `-` 前箱号）与源箱号相同
- **THEN** 报错「不能在原箱中进行拆箱」，清空目标箱输入框并定位光标，本次拆箱终止

#### Scenario: 自动化目标箱属于其他设备
- **WHEN** 目标自动化箱关联设备的集成系统不是 GZKLS
- **THEN** 报错「请使用同设备周转箱！」

#### Scenario: 目标箱在自动化系统中不可用
- **WHEN** KLS-2001 返回 `enable=N`（不可用），`containerType=1`、`cellCount=4`
- **THEN** 报错「该箱不可用，箱分类：格口箱，格口数：4」，清空目标箱输入

#### Scenario: 拆分确认生成的任务不拦截
- **GIVEN** 目标箱已有本次拆箱拆分确认生成的上架/移库任务，且目标箱未关箱
- **WHEN** 再次扫描该目标箱
- **THEN** 不因该任务判定占用（现网仅关箱后计入，三模块一致），继续按后续步骤校验

#### Scenario: 目标箱在自动化系统中已有库存
- **WHEN** 扫描的目标箱 KLS-2001 返回 `detailList` 非空（箱内已有 KLS 上架库存）
- **THEN** 视为非空箱，提示「非空箱（拣货/移动/上架），不可用」，清空目标箱输入框并定位光标，本次拆箱终止

#### Scenario: 已关箱目标箱有未完成上架任务
- **GIVEN** 目标箱已关箱（`close_flag='Y'`）且存在未完成上架任务
- **WHEN** 扫描该目标箱
- **THEN** 提示「非空箱（上架），不可用」，清空输入框并定位光标

#### Scenario: 拆到非自动化箱
- **WHEN** 目标箱不是自动化箱且用途不是广州凯乐士专用容器
- **THEN** 系统允许继续扫描 SKU，跳过自动化相关校验

#### Scenario: 非自动化目标箱需通过可用性与用途校验
- **GIVEN** 目标箱为非自动化箱
- **WHEN** 扫描该目标箱存在占用（拣货/移动/上架）或库存库位用途与源箱不一致
- **THEN** 分别报错「非空箱（拣货/移动/上架），不可用」「箱库存库位异常」，本次拆箱终止

#### Scenario: 目标箱设备解析失败
- **WHEN** 目标箱为自动化箱，但 ② 无 `active='Y'` 匹配行 / ② 多条指向不同设备 / ③ 多条启用设备 / 必填字段为空
- **THEN** 分别报错「该自动化箱未关联设备，无效自动化箱」「该容器被多个存储设备关联，无法使用」「设备信息维护缺失」，本次拆箱终止

#### Scenario: 目标箱分类与扫描值不符
- **WHEN** KLS-2001 返回可用，但 `containerType=1`（格口箱）而扫描值不含 `-`，或 `containerType=0`（常规箱）而扫描值含 `-`
- **THEN** 分别报错「格口箱，请扫描格口码收货」「常规箱，请扫描箱号收货」，本次拆箱终止

#### Scenario: 目标箱为凯乐士专用容器用途
- **WHEN** 目标箱非自动化箱，但容器头标满足 `仓库=C0011` 且 `用途=GZKLS/广州凯乐士专用容器`
- **THEN** 报错「该用途是自动化专用容器，请更换」，本次拆箱终止

### Requirement: 扫描 SKU 与混放校验

系统 SHALL 在扫码后校验：源箱无该 SKU 报「源箱中无此 SKU」；源箱该 SKU 库存为 0 报「源箱中此 SKU 无库存」。目标箱为广州自动化箱（集成系统=GZKLS）时 SHALL 另按标准收货同口径校验 SKU 可入与同步——取 ③ `bas_equipment.storable_sku_field` 指定列名查 `bas_sku_udf.<该列>`，等于 `N` 报「该 SKU 不可入自动化」；`bas_sku_udf.kls_result` 不等于 `Y` 报「该 SKU 未同步设备，不可收货到自动化箱」；两者均终止且不落库，上海分支 SHALL NOT 执行本项。广州仓 SHALL 删除「与目标箱既有入库批次是否相同」校验，并 SHALL NOT 再按上海 OEM 的整箱/最多存储箱数规则校验。

目标箱为自动化箱时 SHALL 执行与标准收货同口径的存储规范校验，开关取自 ② `kh_equipment_container`（`mix_sku`/`mix_sku_num`/`mix_lot`/`mix_simple`/`mix_bom`/`mix_medical`）：同 SKU 货主一致、混放 SKU 与 SKU 种类限制、混放关键批次（读 `MRO_INB_LOTATTR_RULE` 本仓配置）、混放相似品、混放组合件和非组合件、混放医疗器械。其中混放组合件、混放医疗器械与超重三项 SHALL 按箱维度判定（按箱号汇总全部格口），同 SKU 货主、SKU 种类限制、关键批次、相似品按扫描值（跟踪号）判定。

扫描成功 SHALL 展示源箱该 SKU 库存总件数、包规、单位、产品描述，并生成操作日志（`RCV100`，`action_code='1412'`）。

#### Scenario: 源箱无此 SKU
- **WHEN** 源箱库存中不存在本次扫描的 SKU
- **THEN** 报错「源箱中无此 SKU」，本次拆箱终止

#### Scenario: 源箱无库存 SKU
- **WHEN** 源箱该 SKU 库存为 0
- **THEN** 报错「源箱中此 SKU 无库存」

#### Scenario: SKU 不可入自动化
- **WHEN** 目标箱为广州自动化箱，且按 ③ `storable_sku_field` 指定列查 `bas_sku_udf` 的值为 `N`
- **THEN** 报错「该 SKU 不可入自动化」，本次拆箱终止且不落库

#### Scenario: SKU 未同步自动化设备
- **WHEN** 目标箱为广州自动化箱，且 `bas_sku_udf.kls_result` 不等于 `Y`
- **THEN** 报错「该 SKU 未同步设备，不可收货到自动化箱」，本次拆箱终止且不落库

#### Scenario: 目标箱混放医疗器械冲突
- **GIVEN** 目标箱在扫描时为空箱，本次拆箱此前已确认拆入的 SKU 与本次 SKU 的医疗器械属性不一致，且设备禁止混放
- **WHEN** 扫描本次 SKU
- **THEN** 报错「医疗器械和非医疗器械不可混放」，本次拆箱终止

#### Scenario: 目标箱禁止混放 SKU
- **GIVEN** 目标箱为自动化箱，② `mix_sku='N'`，本次拆箱此前已确认拆入其他 SKU
- **WHEN** 扫描本次 SKU
- **THEN** 报错「不可以混放 SKU」，本次拆箱终止

#### Scenario: 同 SKU 混放多货主
- **GIVEN** 目标箱为自动化箱，该扫描值下已存在同 SKU 不同货主的待上架库存，本次 SKU 货主不同
- **WHEN** 扫描本次 SKU
- **THEN** 报错「同 SKU 不可混放多货主库存」，本次拆箱终止

#### Scenario: 目标箱 SKU 种类超限
- **GIVEN** 目标箱为自动化箱，② `mix_sku_num` 非空，目标箱该扫描值已收货待上架 SKU 种类（含本次）超过限制
- **WHEN** 扫描本次 SKU
- **THEN** 报错「超出 SKU 种类限制」，本次拆箱终止

#### Scenario: 目标箱关键批次不一致
- **GIVEN** 目标箱为自动化箱，② `mix_lot='N'`，本次 SKU 关键批次（按 `MRO_INB_LOTATTR_RULE` 本仓配置）与目标箱既有待上架库存不一致
- **WHEN** 扫描本次 SKU
- **THEN** 报错「不允许混放批次」，本次拆箱终止

#### Scenario: 目标箱相似品冲突
- **GIVEN** 目标箱为自动化箱，② `mix_simple='N'`，本次 SKU 与目标箱既有 SKU 判定为相似品
- **WHEN** 扫描本次 SKU
- **THEN** 报错「不允许混放相似品」，本次拆箱终止

#### Scenario: 目标箱组合件与非组合件混放
- **GIVEN** 目标箱为自动化箱，② `mix_bom='N'`，按箱号汇总的既有 SKU 与本次 SKU 的 `bas_sku.kitFlag` 组合件属性不一致
- **WHEN** 扫描本次 SKU
- **THEN** 报错「组合件和非组合件不可混放」，本次拆箱终止

### Requirement: 录入数量与源箱取消接口

系统 SHALL 校验源箱号、目标箱号、SKU、数量四个输入非空（否则报错「请完整扫描」并按源箱 → 目标箱 → SKU → 数量顺序定位到第一个空输入框）、数量超限（报「超量收货」并清空数量框）。目标箱为自动化箱时 SHALL 校验超重（按目标箱箱号汇总全部格口数量 × 毛重 + 本次数量 × 毛重 > ② `kh_equipment_container.max_weight` 则报「超重，无法收货」，`max_weight = 0` SHALL 视为不限承重、跳过超重校验）；目标箱为非自动化箱 SHALL NOT 校验超重。

提交前 SHALL 向自动化系统发送源箱「品种入库明细取消」并等待实时反馈（取消为同步透传，由 kunhe-storage 经 kunhe-webservice 直接调用，WMS 不直连 KLS、地址取 MSE）：上架箱用 KLS-2004、移库箱用 KLS-3206（补货箱 3303 本期删除），`mainOrder` 取该任务 `udf03`。发送条件：源箱该 SKU 任务 `ops_result='Y'` 且 `udf03` 非空方发送；未下发过（无下发记录）SHALL NOT 调用取消接口、直接继续拆分。调用成功后 SHALL 将该任务 `ops_result` 与 `udf03` 置空（自动化侧已无该箱明细，等待拆箱完成重新下发）。自动化反馈不可取消 SHALL 提示「不可拆箱，自动化反馈不可拆箱」且 SHALL NOT 落库；成功取消 SHALL 继续拆分。

#### Scenario: 自动化拒绝取消
- **WHEN** 源箱取消接口返回不可取消
- **THEN** 提示「不可拆箱，自动化反馈不可拆箱」，不拆分库存与任务

#### Scenario: 输入不完整
- **WHEN** 源箱号、目标箱号、SKU 或数量任一为空
- **THEN** 报错「请完整扫描」，并按源箱 → 目标箱 → SKU → 数量顺序定位到第一个空输入框

#### Scenario: 数量超量
- **WHEN** 录入数量大于源箱该 SKU 可拆数量
- **THEN** 报错「超量收货」，清空数量框并定位光标，不拆分库存与任务

#### Scenario: 目标箱超重
- **WHEN** 目标箱为自动化箱，② `max_weight` 非 0，按箱号汇总的既有数量 × 毛重 + 本次数量 × 毛重超过 `max_weight`
- **THEN** 报错「超重，无法收货」，清空数量框并定位光标，不拆分库存与任务

#### Scenario: 目标箱不限承重跳过超重校验
- **WHEN** 目标箱为自动化箱且 ② `max_weight = 0`
- **THEN** 视为不限承重，跳过超重校验，按其他校验结果继续

### Requirement: 任务与库存拆分

系统 SHALL 按拆分数量处理：

1. 任务拆分：上架箱扣减源箱该 SKU 上架任务，扣减为 0 删除；移库箱同理扣减移库任务；补货箱不处理（本期删除）。目标箱任务生成时机 SHALL 与上海现网一致——**在录入数量确认拆分时按本次拆分数量生成/累加**目标箱上架（或移库）任务，SHALL 复用 kunhe-storage 现有任务生成原子能力（与 `insertTaskInfo` 同级逻辑），SHALL NOT 另写一套生成规则；非自动化目标箱 SHALL NOT 生成上架任务（人工上架任务由上架环节按现网流程生成），亦不做接口补发。录入数量确认拆分时，任务与库存同事务落库，不依赖后续接口结果。
2. 库存拆分：库位不变化，目标箱库存库位与源箱一致。上架箱：源箱扣减，目标箱生成收货到 `STAGE` 库位（`STAGE` + 仓库，如 `STAGEC0011`）；移库箱：源箱扣减，目标箱生成库位=源移库库位的库存。移库箱源库位为 `MV` 开头（现网移库目标库位 `toLocation = "MV" + warehouseId`，如 `MVC0011`），目标箱继承后同样为 `MV` 开头，用途与库位前缀判定以此为前提。数量为 0 的库存记录由现有定时器清理，本功能 SHALL NOT 额外删除。
3. 生成操作日志（`RCV100`，`action_code='1413'`）。

#### Scenario: 部分拆分
- **WHEN** 源箱某 SKU 库存 10 件，本次拆出 3 件到目标箱
- **THEN** 源箱库存与任务各扣减 3，目标箱生成 3 件库存与 3 件上架/移库任务（录入数量确认拆分时即生成，与上海现网一致）；后续「拆箱完成」不再重复生成任务

### Requirement: 拆箱完成与接口补齐

系统 SHALL 在点击拆箱完成时：该按钮仅为关箱与下发触发点，SHALL NOT 承担任务或库存拆分；目标箱箱级无库存报「目标箱为空箱」；若目标箱为自动化箱，按用途检查并补发「品种入库明细」接口（上架箱 KLS-2002、移库箱 KLS-3204，已发送则不重复发送）；源箱仍有库存时同样按用途检查并补发对应接口（已发送不重复），补发成功后 SHALL 将源箱剩余任务 `ops_result` 更新为 `'Y'`、`udf03` 更新为本次新生成的 interfaceId；补货箱接口 3301 本期删除。自动化目标箱 SHALL 按「本地短事务 → 服务下发 → 状态以任务表为准」执行：先由 kunhe-storage 在同一库提交本地短事务——目标箱置「待下发」（写 `kh_work_container`，上架箱并锁定收货）、**按本模块任务存在性口径判断目标箱任务是否已创建**（有则沿用、无则生成，SHALL NOT 累加数量；任务内容正确性由拆分环节保证；SHALL NOT 调用公共 `closeBox`）、写操作日志；再按用途调用 wms-inbound 服务化 `sendInboundDetail`（内部服务接口），由其生成/复用 interfaceId 并调用 KLS-2002 或 KLS-3204，负责回写任务 `tsk_tasklists.ops_result`（成功 `Y`、失败 `N`）与任务 `udf03`=interfaceId（成败均写），仅下发成功再回写 `kh_work_container.udf03`；kunhe-storage SHALL NOT 直连 kunhe-webservice/KLS。成功 SHALL 回写「已下发」；失败或超时 SHALL 保持「待下发」并提示可重发。重发前 SHALL 按 interfaceId 查 EDI 日志，`status=1`（成功）SHALL NOT 重复下发、仅回写「已下发」；幂等重发 SHALL 由 `sendInboundDetail` 统一实现，源箱补发同理。

调用边界：目标箱 SHALL NOT 调用 rf-standard-receipt 的公共 `closeBox`（该公共关箱仅支持入库上架；拆箱兼有入库上架与移库上架，强行复用会使公共方法分叉），SHALL 在 kunhe-storage 的广州拆箱 Manager 内按 PRD 自行实现目标箱关箱并在同一库直写 `kh_work_container`/`tsk_tasklists`：置关箱/锁定收货（上架箱）、任务已存在则沿用（任务已在录入数量确认拆分时生成，SHALL NOT 重复生成或累加数量）、写日志；随后按用途调用 wms-inbound 服务化 `sendInboundDetail` 下发（该服务保留 PA/MV 路由，负责下发、状态回写与 EDI 幂等重发）。源箱 SHALL NOT 走关箱（源箱在拆箱前已关箱），只调用 `sendInboundDetail` 补发，SHALL NOT 重复置关箱、SHALL NOT 重复生成任务。wms-inbound SHALL 仅提供服务化 `sendInboundDetail`，SHALL NOT 承载拆箱编排（校验、拆分、关箱、日志）；上海拆箱行为 SHALL NOT 修改。目标箱为非自动化箱时 SHALL NOT 生成上架任务（人工上架任务由上架环节按现网流程生成），SHALL NOT 调用 KLS 接口、不做接口补发。随后清空源箱、目标箱、SKU、数量、单位、包规、产品描述并把光标定位回源自动化箱，提示「拆箱完成！」，生成操作日志（`RCV100`，`action_code='1414'`）。

#### Scenario: 目标箱为空
- **WHEN** 目标箱箱级无库存
- **THEN** 报错「目标箱为空箱」

#### Scenario: 未发送过入库明细
- **WHEN** 目标箱或源箱未发送过对应品种入库明细接口
- **THEN** 系统补发该接口；已发送过则不重复发送

#### Scenario: 下发失败或超时保持待下发
- **WHEN** 自动化目标箱本地短事务已提交，`sendInboundDetail` 调用 KLS-2002/3204 返回失败或超时
- **THEN** 任务 `ops_result='N'`、保持「待下发」，回写「已关箱，待下发，可重发」，不回滚本地数据，用户可重发

#### Scenario: EDI 已成功不重复下发
- **WHEN** 重发前按 interfaceId 查 EDI 日志为 `status=1`（成功）
- **THEN** SHALL NOT 重复调用 KLS 下发，仅回写任务 `ops_result='Y'` 并返回「已下发」

#### Scenario: 非自动化目标箱完成
- **GIVEN** 目标箱为非自动化箱且箱级已有本次拆入库存
- **WHEN** 点击拆箱完成
- **THEN** SHALL NOT 生成上架任务、SHALL NOT 调用 KLS-2002/3204、不做接口补发；清空界面并提示「拆箱完成！」

#### Scenario: 自动化目标箱下发成功提示拆箱完成
- **GIVEN** 目标箱为自动化箱，本地关箱与任务处理成功且 `sendInboundDetail` 返回「已下发」
- **WHEN** 点击拆箱完成
- **THEN** 清空源箱、目标箱、SKU、数量等录入信息，光标定位回源自动化箱，提示「拆箱完成！」

### Requirement: 拆箱降级与库存查看

若用户未点击拆箱完成即切换目标箱并继续拆分，SHALL 仅按最终界面状态补发源箱与当前目标箱的接口，之前的目标箱不发送；该箱推送输送线后在异常口弹出，由 RF「输送线异常口异常箱处理」扫描解决。源箱/目标箱库存查看页 SHALL 只读继承主界面值，按产品条码汇总展示，返回后保留录入信息。

#### Scenario: 中途切换目标箱
- **WHEN** 用户拆入目标箱 1 后未完成即改为目标箱 2 并完成拆箱
- **THEN** 仅源箱与目标箱 2 补发接口，目标箱 1 由异常口处理流程兜底

#### Scenario: 库存查看汇总与返回保留录入
- **GIVEN** 主界面已录入源箱、目标箱、SKU、数量
- **WHEN** 打开库存查看页：SCAN 维度按扫描值精确汇总，BOX 维度按箱号前缀汇总全部格口
- **THEN** 按产品条码汇总展示 SKU 与数量；点击返回后主界面录入信息保持不变

### 主数据字段与接口口径

① `kh_container_rule`（现网表，MDM 维护）：`warehouseId` String 必填；`useType` String 必填，取值为代码 `OB`(入库)/`MVIN`(移库上架)/`RPIN`(补货上架)/`GZKLS`，与 `ContainerUseType` 代码值对齐（`MVIN` 由本需求在 rf-standard-receipt 定义新增，kunhe-storage 按同代码值实现），用途匹配 SHALL 按代码值比较；`containerHeader` String 必填，前缀匹配跟踪号，区分大小写（MDM 为 `startsWith` 原样比较）；`autoBox` String 必填，`Y`/`N`，自动化箱判定唯一依据。

② `kh_equipment_container`（本期 MDM 新建，他人实现维护，本需求只读）：`warehouse_id` String 必填；`container_prefix` String 必填；`equipment_id` String 必填，指向 `bas_equipment.equipmentId`；`active` Char(1) 必填 `Y`/`N`；`mix_sku` Char(1) 必填；`mix_sku_num` Integer 可空（空=不限）；`mix_lot`/`mix_simple`/`mix_bom`/`mix_medical` Char(1) 必填；`max_weight` Decimal 必填，容器承重。

③ `bas_equipment`（现网表）：`equipmentId` String 主键；`warehouseId` String 必填；`activeFlag`（列 `active_flag`）Char(1) 必填 `Y`/`N`；`equipmentType` String 必填，要求 `DASS`（存储密集库的设备类型代码，库里存代码、不存中文名）；`sup_sys` String 必填，`GZKLS` 走自动化分支；`remote_url` String 可空，本需求不用于 KLS 路由；`storable_sku_field` String 必填（现网列，UAT 已存在；即「SKU 可入标识」），其值为 `bas_sku_udf` 的实际列名（广州仓 `mro_std_robot_sku`），判定读 `bas_sku_udf.<该列>`，不等于 `N` 视为可入。

`bas_sku_udf`（按 货主 + SKU）：`kls_result` String 可空，`Y` 表示已同步自动化设备，非 `Y`（含空）视为未同步。

混放判定属性来源（产品档案 `bas_sku`）：医疗器械 `udf01` String（即 `bas_sku.udf01`，有值即判定为医疗器械）；组合件 `kitFlag` String（`Y` 组合件/`N` 非组合件）；相似品 SHALL 复用现网 RF 上架相似品判定逻辑（其属性字段以现网实现为准，本需求不另立字段）。

产品档案 `bas_sku`（重体与展示字段，由「基础数据采集」维护；现网实体字段名为 `skuDescr1`/`skuDescr2`（产品中文/英文描述）、`skuLength`/`skuWidth`/`skuHigh`，无 `skuHeight`/`skuDescr` 列）：`grossWeight` Decimal 毛重；`skuLength`/`skuWidth`/`skuHigh` Decimal 长/宽/高；`packId` String 包装规格（主单位-内包装-箱，如 1-10-100）；`firstInboundDate` DateTime（现网 `bas_sku.firstInboundDate`，基础资料采集是否完成的判定字段之一）；产品描述展示取产品档案扩展表 `bas_sku_udf.product_name`（按货主 + SKU 关联），计量单位与包规取包装规格明细 `bas_package_details`（`uomDescr`/`qty`）。任一重体字段为空时按标准收货同口径先跳转「基础数据采集」（以 `skuLength`/`skuWidth`/`skuHigh`/`grossWeight`/`firstInboundDate` 非空判定）。

数量口径：超重、混放组合件、混放医疗器械按箱维度汇总——取库存表 `跟踪号 like '箱号%'` 且已收货待上架的记录（扫格口号时解析为箱号，含箱下全部格口）；同 SKU 货主、SKU 种类、关键批次、相似品按扫描值汇总——取 `跟踪号 = 扫描值` 的记录；`qty` Decimal 求和。箱维度汇总 SHALL 仅统计已收货待上架库存；目标箱必须为空箱，箱内 KLS 库存已在扫描目标箱时按 2001 `detailList` 非空拦截，SHALL NOT 拉取 KLS 库存参与混放与超重汇总。

RF 拆箱接口（前端经 wmsv5-c0001srv 转发，方法均为 `POST`，请求体为 JSON，响应为 `KhBaseResponse`：`code`/`message`/`result`）：① `/api/unbox/rf/source/scan`，请求 `warehouseId`、`sourceTraceId`、`user`，`result`=源箱用途 `OB`（上架箱）/`MVIN`（移库箱）；② `/api/unbox/rf/target/scan`，请求 `warehouseId`、`sourceTraceId`、`targetTraceId`、`sourceUsage`、`user`，`result` 空；③ `/api/unbox/rf/sku/scan`，请求同 ② 加 `sku`，`result`=`totalQty` Decimal、`packageSpec` String、`uom` String、`productName` String、`customerIds` List<String>；④ `/api/unbox/rf/confirm`，请求 `warehouseId`、`sourceTraceId`、`targetTraceId`、`sourceUsage`、`sku`、`qty` Decimal、`user`，`result`=提示文案；⑤ `/api/unbox/rf/complete`，请求 `warehouseId`、`sourceTraceId`（源箱补发用）、`targetTraceId`、`user`（`sku`/`qty`/`sourceUsage` 不参与），`result`=`拆箱完成！`/`已关箱，待下发，可重发`；⑥ `/api/unbox/rf/inv`，请求 `warehouseId`、`traceId`、`dimension`（`SCAN`/`BOX`）、`user`，`result`=`traceId` String + `rows` List（`sku` String、`productName` String、`qty` Decimal）。校验失败统一 `code≠0000`、`message` 为拦截文案。

内部服务接口 `sendInboundDetail`（wms-inbound 暴露，供 kunhe-storage 调用）：`POST /api/standardReceipt/service/inboundDetail/send`，请求 `warehouseId` String 必填、`containerNo` String 必填、`cellNo` String 可空（目标箱扫描值/格口号，常规箱=箱号，缺省取 `containerNo`）、`usage` String 必填（`PA`=入库上架→KLS-2002，`MV`=移库上架→KLS-3204）、`user` String 可空；响应 `KhBaseResponse<String>`，`result`=`已下发`（成功）或 `待下发，可重发`（失败/超时）；interfaceId/`mainOrder` 生成与复用、任务/关箱表回写、EDI 幂等重发 SHALL 由该服务内完成，调用方 SHALL NOT 传 `interfaceId`/`mainOrder`。

KLS 下发接口（KLS-2002/3204）SHALL 由 wms-inbound 服务化 `sendInboundDetail` 经 kunhe-webservice 转发；KLS-2001 状态查询与 KLS-2004/3206 取消 SHALL 由 kunhe-storage 经 kunhe-webservice 直接调用；均不直连 KLS，地址取 MSE。统一响应体 `KhBaseResponse`：`code`（`0000` 成功，其余失败）、`message`（失败原因）、`result`（业务结果）；WMS 以 `code='0000'` 判定成功。

公共报文头（本文各接口均必带）：`interfaceId` String（**由 WMS 在发送时生成**并随公共头上送，先回写任务表 `udf03`，下发成功再回写 `kh_work_container.udf03`；生成口径与 webservice 一致：`MD5(interfaceType + vendorCode + warehouseId + containerNo + 生成时刻毫秒)`，32 位小写，`vendorCode` 取值 `OrganizationEnum.KLS`（`KLS`，凯乐士）；重发 SHALL 复用任务 `udf03` 已存值、SHALL NOT 重新生成；kunhe-webservice 仅校验非空（为空返回 `9001`）、SHALL NOT 代为生成或兜底补值，与 `mainOrder` 同值用于 2004、3205/3206 关联）、`interfaceType` String（webservice 按接口固定赋值）、`warehouseId` String（固定 C0011）、`fmOrganizationId` String（出站 `KH`）、`toOrganizationId` String（出站 `KLS`）、`operator` String（固定 `SYS`）、`operateTime` Date（`yyyy-MM-dd HH:mm:ss`）。`mainOrder` 流水号 SHALL 取报文 `interfaceId`（同值），WMS 以该值作重发幂等键与 EDI 日志查询键，覆盖调用失败/超时未收到响应的场景；webservice SHALL NOT 另行生成不同值。

系统代码 `MRO_INB_LOTATTR_RULE`（按仓配置，结构按系统代码表 `bsm_code` 实表）：`codeType` String = `MRO_INB_LOTATTR_RULE`；`warehouseId` String = 仓库编码（广州 C0011），按 `warehouseId` + `activeFlag='Y'` 取活动行；`outerCode` String = 批次属性字段名（如 `LOTATT01`），即比对时读取的 `lotAttXX` 列；`codeId` 仅为行号，SHALL NOT 用作匹配值；属性中文名仅为页面描述，不参与比对。配置值为关键批次属性集合（生产日期、失效日期、入库日期、质量状态、质量描述、寄售供应商、供应商批次、股东、库存标识；供应商为非关键项），比对时按集合逐项比较 `lotAttXX`，SHALL NOT 在代码中写死属性。

KLS-2001 周转箱状态查询（`POST /automation/container/status`）：请求=公共头（WMS 调用方填齐：interfaceId 按 `MD5(接口类型+厂商+warehouseId+containerNo+毫秒)` 生成（厂商取 `OrganizationEnum.KLS`）并随报文上送、warehouseId=C0011、fm/to=KH/KLS、operator=SYS；kunhe-webservice 仅校验非空并覆盖 interfaceType/operateTime，SHALL NOT 代为生成或补默认值，interfaceId 为空返回 `9001`）+ `containerNo`（String 必填）+ `dimension`（String 必填，拆箱固定传 `1` 箱级）；响应 result=`containerType` String（1 格口箱/0 常规箱）+ `cellCount` Integer（1/2/4/6）+ `enable` String（`Y`=可用、`N`=不可用，原字段 `emptyFlag` 已更名，webservice 仅透传）+ `detailList`（箱内有库存时必填、箱级返回：`lotNum` WMS批次号 + `qty` Decimal 入库数量）；拆箱要求目标箱为空箱，`detailList` 非空即按非空箱拦截；webservice 写 `kh_edi_log`（`status` 0 待发送 → 1 成功 / -1 失败），非 `0000` 码或异常统一转失败并透传 KLS `message`，WMS 终止拆箱；`enable=N` 报「该箱不可用，箱分类：{格口箱|常规箱}，格口数：{格口数}」（由 `containerType`、`cellCount` 填充）。可用时校验箱分类与扫描值一致：`containerType=1` 而扫描值不含 `-` 报「格口箱，请扫描格口码收货」；`containerType=0` 而扫描值含 `-` 报「常规箱，请扫描箱号收货」；一致则继续。

KLS-2002 品种入库任务下发（POST /putawayTask/send）：请求=公共头 + `containerNo`(目标箱) + `mainOrder`（由 webservice 强制赋值为 `interfaceId`，调用侧传入不采用）+ `detailList`；KLS-2002 与 KLS-3204 共用同一出站报文结构，ASN 已下沉至每条明细，字段名 `docNo`（2002=ASN 单号，必填），必填 `docNo`、`cellNo`（String，常规箱=箱号，格口箱=格口号，来源 RF 扫描值）、`customerId`、`sku`、`lotNum`，可选 `docLineNo`（Integer 行号，由 `tsk_tasklists.doc_line_no` String 转数值，非数字置空）、`qty`、`lotAtt01/02/03/04/07/08/09/10/11/15/18`、`lotAtt04Desc`/`lotAtt07Desc`（String 可空，质量中文，仅 2002）、`lotAttXX`（String 可空，批次属性，来源库存 `inv_lot_att` 或任务批次字段）；响应 result=`mainOrder`。

KLS-2004 品种入库明细取消（POST /putawayTask/cancel）：请求=公共头 + `mainOrder`（同 2002 流水号）+ `docNo` + `containerNo`；响应 result 空，以 `code` 判定可否取消。

KLS-3204 移库品种入库任务（POST /moveInTask/send）：请求=公共头 + `containerNo` + `mainOrder`（由 webservice 强制赋值为 `interfaceId`，调用侧传入不采用，**3205** 关联键）+ `detailList`（与 2002 同结构，`lotAtt04Desc`/`lotAtt07Desc` 不填；必填 `docNo` 移库单号、`cellNo`、`customerId`、`sku`、`lotNum`；可选 `docLineNo`、`qty` 及批次字段；移库单号已由头部下沉至明细）；响应 result=`mainOrder`。

KLS-3205 移库品种入库任务回告（入站，KLS→kunhe-webservice `POST /automation/moveInTask/callback`）：请求=公共头 + `mainOrder`（同 3204 流水号）+ `docNo`(移库单号) + `containerNo`，无明细与数量；响应统一 `KhBaseResponse`（`code='0000'` 成功，其余失败并透传 `message`，无业务 `result`）；EDI 日志按 `interfaceId` 记录 `status`（0 待发送/1 成功/-1 失败），WMS SHALL NOT 直连 KLS；处理规则见 rf-standard-receipt「接收 KLS-3205 移库品种入库任务回告」（按 `mainOrder` 关联 3204，箱级整箱完成移库上架）。

KLS-3206 移库入库处理作业取消（POST /moveInTask/cancel）：请求=公共头 + `docNo`(移库单号) + `containerNo` + `mainOrder`（同 3204 流水号）；响应 result 空，以 `code` 判定可否取消，不可取消提示「不可拆箱，自动化反馈不可拆箱」并终止。

关箱下发状态（`kh_work_container`，现网表，与 kunhe-storage 同库；`closeFlag` 与锁定收货由 kunhe-storage 拆箱完成写入，`udf03` 由 wms-inbound `sendInboundDetail` 仅下发成功后回写）：`warehouseId` String；`containerId` String 箱号；`docNo` String ASN 或移库单号；`closeFlag` Char(1) `Y`/`N` 关箱标记；`process` String 流程标识；`udf03` String **沿用现网「下发流水号」语义**，仅下发成功后回写 `interfaceId`（= `mainOrder`，供 2004、3205/3206 关联；失败保持为空；重发复用任务表 `udf03`、SHALL NOT 重新生成）；现网 IQC 在同字段存 OPS orderCode，两者语义一致、由 `process` 区分流程，互不影响。下发状态 SHALL NOT 落 `kh_work_container`，统一以任务表 `tsk_tasklists.ops_result` 为准（`Y`=已下发，空或非 `Y`=待下发）；`udf04`/`udf05` 本期 SHALL NOT 使用。

`inv_lot_loc_id`（现网库存表，与 kunhe-storage 同库；拆箱库存拆分由 kunhe-storage 直接写入，目标箱可用性、用途与箱维度汇总亦读此表）：`organizationId` String 必填（`KH`）；`warehouseId` String 必填；`locationId` String 必填（库位编码：`STAGE`+仓库=入库上架、`MV`+仓库=移库上架，用途判定取库位前缀）；`lotNum` String 必填（批次键）；`traceId` String 必填（跟踪号/格口号）；`customerId` String 必填；`sku` String 必填；`qty` Decimal 必填；`qtyRpIn`/`qtyRpOut`/`qtyMvIn`/`qtyMvOut` Decimal 必填（补货入/补货出/移入/移出数量，目标箱占用判定时与 `qty` 一并检查是否非 0）；待上架口径 `warehouseId + 跟踪号 like '箱号%' + qty>0`。

`tsk_tasklists`（现网任务表，与 kunhe-storage 同库，本期写入/更新；拆分与关箱任务由 kunhe-storage 写，`ops_result`/`udf03` 由 wms-inbound `sendInboundDetail` 回写）：`task_type` String 必填，取值按 `TaskType` 枚举：`PA` 上架 / `MV` 移库（PRD「移动」，含移库上架）/ `RP` 补货 / `PK` 拣货 / `CC` 盘点 / `QC` 质检 / `RK` 反拣；`doc_no` String（ASN 或移库单号）；`doc_line_no` String 可空；`customer_id` String；`sku` String；`fm_id` String（跟踪号/箱号；占用与任务存在性判定按 `like '箱号%'`）；批次字段按现网（`lot_num`、`lot_att01`…）；`ops_result` String 可空，`Y`=已发送 WCS/自动化，空或非 `Y`=未发送（移库上架下发判定依据）；`udf03` String 可空，发送前回写 `interfaceId`（=mainOrder，成败均写；重发复用该值、SHALL NOT 重新生成，供 KLS-3205 关联）。

锁定收货口径：锁定对象 = 仓库 + 箱号（覆盖箱下全部跟踪号/格口）；落库字段 = `kh_work_container` 中 `closeFlag='Y'` 的记录（无记录即未关箱、不锁定）；下发状态：统一以 `tsk_tasklists.ops_result` 区分（`Y` 已下发 / 非 `Y` 待下发）；锁定期间 SHALL 禁止对同箱再次收货与重复关箱；释放时机 = 取消收货成功：按现网方式删除该箱 `kh_work_container` 记录（仓库+箱号+单号+流程）；现网从无 `closeFlag` 置 `N` 的写入口径，SHALL NOT 以置 `N` 作废。

`kh_service_log`（操作日志，经 RocketMQ `serviceLogTopic` 由 report 服务消费入表，kunhe-storage 不直写）：`menuCode` String（报文透传键，本模块固定 `RCV100`）；`actionCode` String（`1410`~`1414`，按节点）；`serviceKey` String 必填（按节点取：`1410`/`1412`/`1413`=`sourceTraceId`，`1411`/`1414`=`targetTraceId`）；`warehouseId` String；`workId` String（操作人 WMS 账号，取生产者 `user` 参数，生产者内部赋给 workId）；`workType` String 可空（节点描述）；`referenceNo` String 可空（同扫描值）；`lpnNo` String 可空（跟踪号）；`processUserId` String（操作人，与 `workId` 同为当前 `user` 值）；`processTime` DateTime；`systemName` String 固定 `RF`；`sku`/`qty`/`locationId`/`identifier1`~`identifier6` 等其余字段本模块不填。

EDI 日志 `kh_edi_log`（kunhe-webservice 表，WMS 只读查询）：`interface_id` String 幂等键（= `mainOrder`）；`interface_type` String（`KLS_2002`/`KLS_2004`/`KLS_3204`/`KLS_3206` 等）；`warehouse_id` String；`order_no` String 单号；`trace_id` String 箱号；`status` Integer（0=待发送、1=成功、-1=失败）；`retry_times` Integer；`req` 请求报文。重发判定：`status=1` 不重发、仅回写「已下发」；`status=0/-1` 可重发。

### 仓间隔离约束

拆箱为现网既有功能（上海 C0018 紧固件自动化在用），广州实现 SHALL 零影响上海：

1. 接口层一套：RF 页面全仓共用一套，接口统一经 wmsv5-c0001srv 转发；广州拆箱由 c0001srv 转发至 kunhe-storage 服务（复用 `DomainUrlConfig.STORAGE_URL`=网关地址+`/kunhe-storage`，与现有 `INBOUND_URL` 同口径配置，SHALL NOT 硬编码），上海仍走原链路；本期 SHALL NOT 新增分仓对外接口、SHALL NOT 复制接口定义。
2. 业务层分流：广州 C0011 → kunhe-storage 新建拆箱 Manager（编排、校验、拆分、关箱、日志；同库直读直写 `inv_lot_loc_id`/`tsk_tasklists`/`kh_work_container`/`act_transaction_log`），上海 C0018 → 原拆箱 Manager；SHALL NOT 在上海现有 Manager 内新增广州 if 分支。
3. 编排层隔离：广州拆箱 SHALL 独立实现，SHALL NOT 修改上海拆箱 Manager 的既有方法签名与实现；上海拆箱行为 SHALL 与上线前完全一致。
4. 底层复用不复制：库存移动、收货事务日志、上架任务处理 SHALL 复用 kunhe-storage 现有 Service/PO 原子能力（同库直接读写表），SHALL NOT 复制实现另存一份；KLS-2002/3204 下发、状态回写与 EDI 幂等重发 SHALL 统一调用 wms-inbound 服务化 `sendInboundDetail`，kunhe-storage SHALL NOT 直连 KLS；拆箱操作日志（`RCV100`，`1410`~`1414`）SHALL 由 kunhe-storage 走项目通用 MQ 方式——在 kunhe-storage 内引入 `ServiceLogProducer`（参数口径同现网 `ServiceLogProducer.log`：`menucode` 固定 `RCV100`、`action_code` 按节点取 `1410`~`1414`、`serviceKey` String 必填（按节点取扫描值：`1410`/`1412`/`1413`=`sourceTraceId`，`1411`/`1414`=`targetTraceId`，原样传、格口箱含格口号）、`warehouseId` String、`user` String=操作人 WMS 账号、`systemName` 固定 `RF`；经 RocketMQ `serviceLogTopic` 消费写 `kh_service_log`）；发送失败 SHALL 仅记录应用错误日志、SHALL NOT 回滚业务数据或阻断操作；kunhe-storage SHALL NOT 直写 `kh_service_log` 表、SHALL NOT 经 wms-inbound 转发日志；wms-inbound SHALL NOT 承载拆箱编排；确需扩展时新增方法或重载。
5. 改动面硬约束：本模块改动文件清单 SHALL NOT 包含上海拆箱链路类；代码评审与流水线 SHALL 以该清单核对，出现即阻断。

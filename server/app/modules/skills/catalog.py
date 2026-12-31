"""前台「技能库」里的说法（照老后端 SkillStoreController.Catalog，一字没改）：哪一栏、卡片上那句话、详情里的长描述、
示例的问和答、用哪张图。没写到的技能用它自己的「什么时候用」。排列顺序就是「全部」里的顺序：设计稿上那 18 个在前。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Entry:
    cat: str
    blurb: str | None = None
    detail: str | None = None
    example_in: str | None = None
    example_out: str | None = None
    icon: str | None = None


CATS = ["工艺与过程", "反应与合成", "设备与装备", "安全与控制", "生产与运营", "工程设计", "通用工具"]

# 公司介绍、产品目录这类问一句就自动用上的，不当成技能摆出来（也不让卸载）
NOT_IN_STORE = ("公司与产品",)

CATALOG: dict[str, Entry] = {
    "research-to-selection": Entry("工艺与过程", blurb="研读客户工艺、工况、介质、产能、场地、法规要求，把客户给出的技术资料，转化成适合我方设备 / 工艺的选型参数，确定型号、材质、规格。", detail="研读客户工艺、工况、介质、产能、场地、法规要求，把客户给出的技术资料，转化成适合我方设备 / 工艺的选型参数，确定型号、材质、规格。属于化工售前技术、工艺工程师、设备应用工程师的核心前置能力，承接客户原始需求，输出可靠选型基础，是报价、方案、技术协议的源头。选型对象可以是反应器、塔器、换热器、泵阀、分离设备、膜组件、干燥 / 过滤设备、成套工艺包等", example_in="我们要处理异丙醇水溶液，进料 1800 kg/h，异丙醇 70%，要求塔顶≥99%，塔底≤0.3%，原料有波动、弱腐蚀，Zone2 防爆，层高有限，蒸汽 0.4MPaG，循环水 30℃。能不能帮选型？", example_out="采用常压规整填料精馏塔。塔径预估 φ800，填料为金属波纹填料，接触物料 304L；再沸器约 42㎡，冷凝器约 55㎡；泵防爆 Ex d IIB T3。可满足纯度指标，塔高适配现场限制。风险：有机酸长期存在有腐蚀隐患，原料超 ±5% 波动时纯度需复核。"),
    "tech-agreement": Entry("生产与运营", blurb="买卖双方约定设备标准、性能、验收、质保、供货范围的正式技术文件。客户标准 / 招标文件要求和我方方案不一致时，逐条写明差异、是否接受、理由，分正偏离、负偏离、无偏离。", example_in="客户招标文件要求反应釜设计压力 1.6 MPa、材质 316L、带夹套，我们的方案是 1.0 MPa、304。帮我逐条写偏离表。"),
    "quotation": Entry("生产与运营", blurb="给客户正式报价函，包含价格、交付周期、付款、供货范围、报价有效期。内部核算物料、加工、外协、人工、运输、管理费等，算出底线成本，支撑定价。", example_in="客户要一台 50 L 高压反应釜，带磁力搅拌和夹套，帮我出一份报价答复。"),
    "solution-compare": Entry("生产与运营", blurb="整理我方技术优势、参数、材质、能耗、运维、交付、售后，对标竞争对手产品，做成对比表，用于汇报、说服客户。", example_in="把我们的连续流反应器和竞品列一张对比表，比参数、材质、能耗、售后。"),
    "english-email": Entry("通用工具", blurb="对外（海外客户、外资业主）写技术沟通邮件；翻译技术规格、图纸、标准、协议，保证化工专业术语准确", example_in="把这段技术澄清写成英文邮件发给海外客户：设计温度按 250℃，法兰按 HG/T 20592。"),
    "inquiry-clarify": Entry("生产与运营", blurb="收到客户模糊的询价文件，针对不清楚的介质、工况、标准、供货边界、验收要求发函确认，避免后续方案和报价出错", example_in="客户只说要一台加氢反应釜，别的都没给，我该回哪些问题确认？"),
    "operating-procedure": Entry("生产与运营", blurb="设备或装置投用后给操作工使用：开机、停机、正常操作、参数调节、异常处置、安全注意事项。", example_in="帮我写一份高压反应釜的开停车操作规程，给操作工用。"),
    "excel-files": Entry("通用工具", blurb="报价单：结构化呈现分项价格。计算表：做工艺核算、压降、换热、容积、负荷、材料用量等计算，自动校验参数。", example_in="把这几项配件的单价和数量做成一张 Excel 报价单，自动算合计。"),
    "pdf-files": Entry("通用工具", blurb="文档处理：合并多份图纸 / 资料、拆分 PDF、加上公司水印、版本标记，对外交付资料规范统一", example_in="把这三份图纸 PDF 合成一份，每页加上公司水印。"),
    "ppt-files": Entry("通用工具", blurb="面向客户 / 内部评审的汇报材料：项目概况、工艺路线、设备方案、优势、业绩、进度、风险、报价概要", example_in="根据这份技术方案做一份给客户汇报的 PPT。"),
    "word-files": Entry("通用工具", blurb="技术协议、规格书、方案稿多方评审，开启修订模式留修改痕迹，加批注说明修改原因，方便会审。", example_in="在这份技术协议上用修订模式改，改的地方加批注说明原因。"),
    "vessel-drawing": Entry("工程设计", blurb="三维模型：反应釜、换热器、储罐、撬装、机架、零件都可以建，右边能直接转着看，用于方案展示、布局校核。外形图：普通立式容器的二维图纸，表达外轮廓、安装尺寸、接口位置。", example_in="建一个 2 L 桌面反应釜的三维模型：平盖法兰、夹套、顶部搅拌，放在机架上。"),
    "pfd-pid": Entry("工程设计", blurb="PFD 工艺流程图：物料走向、设备、主要物流参数，体现工艺逻辑；P&ID 管道仪表图：管道、阀门、仪表、联锁、安全附件，是施工、自控、操作核心图纸。", example_in="画一张加氢反应工段的 PFD，再出 P&ID，标出阀门和联锁。"),
    "calculation-report": Entry("工程设计", blurb="正式版计算文档：换热、强度、压降、泵选型、容器、塔器等，写明输入条件、标准依据、计算过程、结果结论，用于审核、报批。", example_in="把夹套换热面积的计算写成一份正式计算书。"),
    "datasheet": Entry("工程设计", blurb="数据表：固定表格，罗列设备设计压力温度、材质、介质、容量、接口、检验标准等参数；规格书：完整描述设备设计、制造、检验、供货、验收要求。", example_in="为这台反应釜出一份设备数据表。"),
    "hazop-risk": Entry("安全与控制", blurb="危险与可操作性分析：组织团队逐条分析工艺 / 设备偏离正常工况会带来什么危险、后果、现有保护措施，提出整改建议；配套其他风险评估（如 LOPA）", example_in="对这个硝化反应工段做 HAZOP 分析，列出偏离、后果和建议措施。"),
    "literature-review": Entry("工艺与过程", blurb="检索标准、期刊、专利、行业案例，针对新工艺、新材料、特殊工况，收集技术依据，支撑方案论证。", example_in="查一下连续流硝化反应的文献，一般在什么温度和停留时间下做。"),
    "process-sim": Entry("工艺与过程", blurb="DWSIM 是开源化工流程模拟软件：输入组分、物性、操作条件，模拟精馏、换热、反应、分离等单元，得到流量、温度压力、相态、能耗，用于工艺设计和校核。", example_in="用 DWSIM 模拟乙醇—水精馏，看塔顶纯度和再沸器负荷。"),
    "physical-properties": Entry("工艺与过程", icon="literature-review"),
    "piping-flow": Entry("工艺与过程", icon="pfd-pid"),
    "heat-transfer-jacket": Entry("工艺与过程", icon="calculation-report"),
    "chemistry-reactions": Entry("反应与合成", icon="literature-review"),
    "reaction-equilibrium": Entry("反应与合成", icon="process-sim"),
    "batch-reactor-sim": Entry("反应与合成", icon="process-sim"),
    "reactor-temp-control": Entry("反应与合成", icon="calculation-report"),
    "equipment-selection": Entry("设备与装备", icon="research-to-selection"),
    "pressure-vessel": Entry("设备与装备", icon="vessel-drawing"),
    "agitation-sealing": Entry("设备与装备", icon="vessel-drawing"),
    "flange-gasket-bolt": Entry("设备与装备", icon="datasheet"),
    "material-selection": Entry("设备与装备", icon="research-to-selection"),
    "control-valve": Entry("设备与装备", icon="datasheet"),
    "gas-charge": Entry("设备与装备", icon="calculation-report"),
    "maintenance-spares": Entry("生产与运营", icon="operating-procedure"),
    "troubleshooting": Entry("生产与运营", icon="inquiry-clarify"),
    "chemical-safety": Entry("安全与控制", icon="hazop-risk"),
    "hazard-process": Entry("安全与控制", icon="hazop-risk"),
    "thermal-risk": Entry("安全与控制", icon="hazop-risk"),
    "explosion-purge": Entry("安全与控制", icon="hazop-risk"),
    "pressure-relief": Entry("安全与控制", icon="hazop-risk"),
    "instrumentation-control": Entry("安全与控制", icon="pfd-pid"),
    "drawings-charts": Entry("工程设计", icon="ppt-files"),
}

_ORDER = {code: i for i, code in enumerate(CATALOG)}


def entry_of(code: str) -> Entry:
    return CATALOG.get(code) or Entry("通用工具")


def order_of(code: str) -> int:
    return _ORDER.get(code, 1 << 30)

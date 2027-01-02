# 命令行与库参考

> agent 用户通常不需要这一页 —— skill 会自动调这些命令。下面是给纯 CLI / 脚本 / 库集成用户的参考。

## 安装

```bash
pip install paperconan              # 基础（已含 python-calamine：读旧版 .xls / .xlsm / .xlsb，xlsx 也更快）
pip install "paperconan[image]"     # + 图像资产、PDF 页面渲染、可选确定性图像提示
pip install "paperconan[all]"       # + PDF / Word 表格抽取
pip install -e ".[dev,all]"         # 本地开发
```

> `python-calamine` 现在是**基础依赖**（旧版 `.xls` 只有它能读，缺了就会被静默跳过）。`[fast]` 仍保留为向后兼容的别名，装不装都一样。

## 扫描

```bash
paperconan path/to/source_data_dir/                 # 默认输出 <dir>/audit/{scan.json,report.html}
paperconan path/to/dir/ --out /tmp/audit-this-paper
paperconan path/to/dir/ --md                        # 额外生成 REPORT.md
paperconan path/to/dir/ --no-html
paperconan path/to/dir/ --profile forensic
paperconan path/to/dir/ --doi "10.xxxx/..." --title "Paper title"
paperconan path/to/dir/ --images
paperconan path/to/dir/ --images --image-diagnostics
python -m paperconan path/to/dir/                   # 等价 module 形式
```

`--images` 把本地图像和 PDF 页面登记到 `scan.json image_assets[]`，并生成原始像素副本与有界预览。
`--image-diagnostics` 额外运行可选、非门控的确定性图像提示，结果写入
`image_findings[]`；它要求同时传 `--images`。`image_findings` 不是完整图像复核清单，
为空也不能解读成所有图像问题都已解决。

确定性提示只比较同一个登记资产内的两个区域，不做跨资产比较；跨资产比较属于外部多模态
Agent。区域框和 evidence 保留原始像素坐标，低信息边缘只在比较预处理中裁掉。图像
`profile_action: "kept"` 仅作信息标记，不经过数值 prefilter。若来源身份仍稳定但 evidence
预算或发布失败，finding 仍保留且 `evidence` 为 `null`，原因写入 `scan_errors`；评分后
来源身份改变时则不保留该 finding。

PaperConan 不配置模型 API、密钥或 provider SDK，也不自主做图像语义判断。外部多模态
Agent 应先确认能读取本地图像，先看整图，再对小面板使用原始像素裁剪，并把每个资产
记为 reviewed、unresolved、unreadable 或 deferred。

## 分层查看扫描结果

```bash
scan=data/audit/scan.json
paperconan sheets "$scan"
paperconan overview "$scan" --max-locations 20
paperconan drill "$scan" 1
paperconan drill "$scan" 1 --kind constant_offset --max-findings 50
paperconan explain "$scan" "$finding_id" --full
```

先用 `sheets` 确认文件和表名，再用 `overview` 选择位置。将示例中的 `1`、`constant_offset` 换成本次结果中的位置编号和类型。把 `drill --kind` 给出的完整 ID（含可能出现的 `#N` 后缀）赋给 `finding_id`，再运行 `explain`。这些命令都支持 `--json`。

`explain` 默认读取扫描时保存的证据片段。`--full` 尝试回读原文件，文件已移动、大小或修改时间变化时请重新扫描。若 `coverage` 提示信号未展示或检测范围受限，请按提示扩大列表或核查原表。

## 工作流

```bash
paperconan workflow start data --out review-work
paperconan workflow status review-work
```

工作目录应放在输入目录外。`start` 生成扫描结果、初始状态和候选清单，`status` 查看当前阶段与剩余预算。要保留旧工作目录中的结果，请使用新目录。仅在确认可以覆盖时使用 `--force`。

## 拉取开放源数据

```bash
paperconan fetch "10.xxxx/your.doi"
paperconan fetch "10.xxxx/your.doi" --json
paperconan fetch "10.xxxx/your.doi" --download zenodo:123456 --out data/
paperconan fetch "10.xxxx/your.doi" --auto --out data/
paperconan fetch "<DOI or title>" --auto --images --out data/
paperconan data/ --images
paperconan data/
```

覆盖 Zenodo / Figshare（keyless 检索下载）、Europe PMC / NCBI PMC OA（自动抽 supplementary 里的表）、nature.com ESM、Dryad。`--auto` 仅在 DOI 命中或标题高度一致时下载，弱匹配会被拒绝（需 `--download ... --force` 显式确认）。`fetch --download` / `--auto` 会写 `paperconan_source.json`，随后扫描会把 DOI/标题/来源写进 `scan.json.paper` 做溯源。

## PDF / Word 补充材料表格

装 `paperconan[all]` 后目录里的 `.pdf` / `.docx` 也会被扫描。PDF 表 sheet 名形如 `<文件名>!p<页>_t<表号>`，Word 表形如 `<文件名>!t<表号>`，与 xlsx/csv 走同一套检测器。**不做 OCR，不从图表像素读数。**

## 作为 Python 库

```python
from paperconan import audit_dir

scan = audit_dir(
    "path/to/source_data_dir",
    "/tmp/audit-this-paper",
    write_html=False,   # 不生成 HTML
    write_json=False,   # 只拿返回 dict，不落盘
    evidence=False,     # 跳过 evidence blob，适合批处理只要 metadata
    images=True,        # 登记 image_assets
    image_diagnostics=False,  # 可选确定性提示；不控制 Agent 是否复核
    # profile="forensic",
)
```

`write_html=True` 需要 evidence，会强制打开。CLI 入口是 `paperconan._cli:main`，库入口推荐 `paperconan.audit_dir()`。

判定后报告也能直接从库里渲染（等价于 `paperconan report` 子命令）：

```python
from paperconan import write_adjudicated_report

write_adjudicated_report(scan, verdict, "adjudication.html")  # scan/verdict 均为 dict
```

CLI 的统一报告命令是：

```bash
paperconan report data/audit/scan.json --verdict verdict.json --out adjudication.html
```

数值 finding、确定性图像提示和 Agent 图像 finding 最终都保留在统一工作流中；Agent
判断应写在同一个 `verdict.json findings[]`，并只生成一份统一报告。

## 内存 / 输出保护

当前引擎用 columnar `Sheet` 底座（数值 dense array、文本稀疏）。为避免大文件撑爆机器或 `scan.json`，超限对象会被**记录并跳过**（不当作"干净"）：

| 环境变量 | 默认值 | 作用 |
|----------|--------|------|
| `PAPERCONAN_MAX_FILE_MB` | `200` | 单文件读取前体积上限 |
| `PAPERCONAN_MAX_CELLS` | `10000000` | 单 sheet / workbook 累计 cell 预算 |
| `PAPERCONAN_MAX_BLOCK_COLS` | `120` | 宽 block 跳过 O(col²) 关系 / equal-pair 检测 |
| `PAPERCONAN_MAX_REPORT_BLOCKS` | `2000` | 最多收集多少个带 finding 的 block |
| `PAPERCONAN_MAX_FINDINGS_PER_BLOCK` | `150` | 单 block 最多保留多少条 finding（密集/高相关 block 的 O(col²) 成对信号会成千上万，取 severity 最高的 N 条，其余记入 `findings_omitted`）；`0` 关闭 |
| `PAPERCONAN_MAX_TOTAL_FINDINGS` | `5000` | 全部 block 合计 finding 上限（防病态语料把 `scan.json` / `report.html` 撑到 GB 级）；`0` 关闭 |
| `PAPERCONAN_MAX_EVIDENCE_ROWS` | `20` | 单条 evidence 片段最多行数 |
| `PAPERCONAN_MAX_EVIDENCE_COLS` | `30` | 单条 evidence 片段最多列数 |
| `PAPERCONAN_MAX_FULL_EVIDENCE_CELLS` | `200000` | `explain --full` 回读证据窗口的单元格预算 |
| `PAPERCONAN_FULL_EVIDENCE_ROW_LIMIT` | `500` | `explain --full` 终端文本的显示行数上限 |
| `PAPERCONAN_MAX_PAPER_MB` | `1500` | `fetch` 下载/解压到一个 paper 目录的总量上限 |
| `PAPERCONAN_MAX_IMAGE_MB` | `100` | 单个图像资产读取前的文件大小上限 |
| `PAPERCONAN_MAX_IMAGE_PIXELS` | `100000000` | 单图或单个 PDF 渲染页的解码像素上限 |
| `PAPERCONAN_MAX_IMAGE_ASSETS` | `1000` | 单次扫描最多登记的去重图像资产数 |
| `PAPERCONAN_MAX_IMAGE_TOTAL_MB` | `1500` | 单次扫描的图像产物总预算，覆盖原图副本、预览、PDF 渲染暂存、诊断原始裁剪和拼图证据；重跑替换按已有最终文件体积抵扣 |
| `PAPERCONAN_MAX_IMAGE_FINDINGS` | `200` | 可选确定性图像提示上限；超出部分写入 `scan_errors` |
| `PAPERCONAN_MAX_IMAGE_COMPARISONS` | `100000` | 可选确定性图像提示在整次扫描中最多尝试的区域比较数；达到后停止并写入 `scan_errors` |
| `PAPERCONAN_MAX_IMAGE_EVIDENCE_MB` | `20` | 一份 HTML 中登记预览的总内嵌预算；格式错误、非有限、负数或溢出值按 `0` 处理，只关闭图像内嵌，不影响数值报告 |

单图体积、像素和资产数设置在图像阶段按需解析。格式错误、非有限、负数或超出平台
范围的值会写入 `scan_errors` 并停止相应图像工作，但已完成的数值结果和请求的报告仍会发布。

图像产物发布使用输出根目录中的持久锁来协调 **PaperConan writers**。这个锁只能约束
遵守同一协议的写入者；**external writers that ignore the lock** 无法被原子控制。
临界区会重新统计已固定的 `images/` 树，只排除本次操作已验证身份的私有暂存项；
**observed external changes** 会被保守计入预算并记录为产物预算错误，而不会假定它们
受锁保护。

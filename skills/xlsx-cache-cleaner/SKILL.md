---
name: xlsx-cache-cleaner
description: >-
  清除xlsx的缓存。Diagnoses and cleans bloated .xlsx files whose size stays large
  after deleting sheets or rows—especially WPS/Excel mixed files with orphaned
  DISPIMG cell images, duplicated WpsReserved_CellImgList drawings, unreferenced
  xl/media assets, and duplicate embedded media—while preserving image quality
  and verifying cell-by-cell integrity. Use whenever the user asks to clean
  Excel cache (清除xlsx的缓存/瘦身/删sheet后体积没变), slim down/compress a
  bloated .xlsx file, or troubleshoot why an Excel file didn't shrink after
  deleting sheets.
---

# Excel Cache Cleaner (`.xlsx` 瘦身与缓存清理)

用于快速诊断并无损清理体积虚胖的 `.xlsx` 文件，尤其是 **WPS ↔ Microsoft Excel 混用**场景下最常见的「删了很多 Sheet 但文件大小没变」问题。

## 为什么直接走脚本

- 手工逐个排查 ZIP 目录、解析 `cellimages.xml`、`WpsReserved_CellImgList`、`drawing*.xml` 和 `.rels` 需要多轮试探，耗时且容易漏掉重复引用或破坏 XML 命名空间。
- 下方脚本 [clean_xlsx_cache.py](./scripts/clean_xlsx_cache.py) 已封装 **诊断 + 清理 + 去重 + 完整校验**，单条命令即可完成，且**默认不覆盖原文件**，输出 `<原文件名>-已清理.xlsx`。

## 操作步骤

1. **执行清理脚本**（先定位本 Skill 目录下的 `scripts/clean_xlsx_cache.py`，默认会打印诊断摘要、执行清理并跑完校验）：

   ```bash
   python3 "<skill目录>/scripts/clean_xlsx_cache.py" "<输入文件路径.xlsx>"
   ```

   （Windows 下可用 `python`；跨 agent 场景按本机软链/Junction 路径定位。）

   常用可选参数：
   - `--inspect`：仅做诊断，不生成输出文件（想先看体积构成时用）。
   - `-o "<输出路径.xlsx>"`：自定义输出路径（默认同目录下 `<原文件名>-已清理.xlsx`）。
   - `--no-dedup`：只删除孤儿/未引用图片，不做跨 `.rels` 的重复图片合并（排查极端兼容性时使用）。
   - `--skip-openpyxl`：跳过 `openpyxl` 逐单元格比对（仅在工作表极大、读取过慢时使用）。
   - `--in-place`：原地覆盖原文件（**仅在用户明确要求覆盖时才使用**）。

2. **核对脚本输出**：
   - 确认以下校验项全部为 `PASS`：
     - `ZIP CRC test`
     - `XML/rels well-formedness`
     - `Internal .rels integrity`（无断链）
     - `Media references`（无孤儿媒体）
     - `DISPIMG ID coverage` & `Image byte-for-byte hash parity`（若有 `DISPIMG`）
     - `openpyxl cell parity`（非 `WpsReserved_CellImgList` 工作表 0 差异）
   - 若脚本提示**其他体积大头**（非媒体缓存问题），按提示向用户说明原因与建议：
     - `xl/worksheets/sheet*.xml` 很大：存在「幽灵空行/空列」格式膨胀（`dimension` 虚高），建议在 Excel 中删除多余空行列后另存。
     - `xl/pivotCache/` 很大：数据透视表缓存残留。
     - `xl/embeddings/` 很大：嵌入了 OLE 对象/附件。
     - `xl/styles.xml` 很大：大量冗余单元格样式。
     - 仍在使用的单张图片 > 5 MB：询问用户是否需要额外做**有损/降分辨率**图片压缩（默认绝不自动压缩画质）。

3. **回复用户**：
   - 给出清理前后的文件大小、节省比例与可点击文件链接（清理后副本 + 保留的原文件）。
   - 用 2~3 行简述根因（例如 WPS `cellimages.xml` + `WpsReserved_CellImgList` 双份残留了多少张已删 Sheet 的图片）。
   - 提醒用户先用常用的 WPS / Excel 打开副本确认嵌入图片显示正常，再删除原备份。

## 脚本边界与安全原则

- **绝不默认覆盖原文件**，始终先生成 `-已清理.xlsx` 副本并保留原件。
- **绝不主动压缩或转码仍在使用的图片**，保留原图字节与画质。
- **保留全部非孤儿 `customXml`、`styles`、`sharedStrings`、`definedNames`、`printerSettings`**，避免破坏 WPS / Excel 的格式与筛选属性。
- 若存在其他用户手动隐藏的工作表（`state="hidden"` / `veryHidden`，**但名称不是 `WpsReserved_CellImgList`**），脚本会将其视为有效工作表并保留其引用的图片。
- **公司 DLP 透明加密坑点**：若文件头为 `%TSD-Header-###%` 而非 `PK`，说明已被 DLP 加密，脚本会直接提示而非报 ZIP 异常；需先解密后再跑。新生成的 `.xlsx` 建议连跑校验，避开异步加密时间窗。

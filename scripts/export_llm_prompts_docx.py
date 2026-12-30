"""把程序里所有 LLM 提示词导出为桌面 Word 文档（.docx）。

提示词正文全部从代码常量读取，不手抄；改了提示词重新运行即可重建：
    .venv/Scripts/python.exe scripts/export_llm_prompts_docx.py
默认输出到 桌面/Polymarket_AI判断提示词汇总.docx。
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from docx import Document  # noqa: E402
    from docx.enum.text import WD_ALIGN_PARAGRAPH  # noqa: E402
    from docx.oxml import OxmlElement  # noqa: E402
    from docx.oxml.ns import qn  # noqa: E402
    from docx.shared import Pt, RGBColor  # noqa: E402
except ImportError:
    print("缺少 python-docx（仅本导出脚本需要，不进 Docker 镜像）。请先执行：\n"
          "  .venv/Scripts/python.exe -m pip install -r requirements-dev.txt")
    raise SystemExit(1)

from app.services import ai_trading, predictions, translation  # noqa: E402
from app.services.config_service import DEFAULT_CONFIG  # noqa: E402


def _set_font(style_or_run, name: str = "微软雅黑", size: float | None = None,
              bold: bool | None = None, color: RGBColor | None = None) -> None:
    font = style_or_run.font
    font.name = name
    if size is not None:
        font.size = Pt(size)
    if bold is not None:
        font.bold = bold
    if color is not None:
        font.color.rgb = color
    el = style_or_run.element if hasattr(style_or_run, "element") else style_or_run._element
    rpr = el.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.append(rfonts)
    rfonts.set(qn("w:eastAsia"), name)


def _shade(paragraph, fill: str = "F2F4F7") -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    p_pr.append(shd)


def add_code_block(doc: Document, text: str, *, size: float = 8.5) -> None:
    """逐行输出提示词（保留换行与空行），等宽字体 + 浅灰底。"""
    lines = text.replace("\r\n", "\n").split("\n")
    for i, line in enumerate(lines):
        p = doc.add_paragraph()
        pf = p.paragraph_format
        pf.space_before = Pt(0)
        pf.space_after = Pt(0)
        pf.left_indent = Pt(8)
        pf.right_indent = Pt(4)
        if i == 0:
            pf.space_before = Pt(4)
        if i == len(lines) - 1:
            pf.space_after = Pt(8)
        run = p.add_run(line if line else " ")
        _set_font(run, "Consolas", size=size)
        _shade(p)


def add_para(doc: Document, text: str, *, bold_prefix: str | None = None,
             size: float = 10.5) -> None:
    p = doc.add_paragraph()
    p.paragraph_format.space_after = Pt(4)
    if bold_prefix and text.startswith(bold_prefix):
        r1 = p.add_run(bold_prefix)
        _set_font(r1, size=size, bold=True)
        r2 = p.add_run(text[len(bold_prefix):])
        _set_font(r2, size=size)
    else:
        r = p.add_run(text)
        _set_font(r, size=size)


def add_bullets(doc: Document, items: list[str]) -> None:
    for item in items:
        p = doc.add_paragraph(style="List Bullet")
        r = p.add_run(item)
        _set_font(r, size=10)


def add_table(doc: Document, headers: list[str], rows: list[list[str]]) -> None:
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = "Table Grid"
    hdr = table.rows[0].cells
    for i, h in enumerate(headers):
        hdr[i].text = ""
        run = hdr[i].paragraphs[0].add_run(h)
        _set_font(run, size=9.5, bold=True)
        _shade(hdr[i].paragraphs[0], "D9E2F3")
    for row in rows:
        cells = table.add_row().cells
        for i, val in enumerate(row):
            cells[i].text = ""
            run = cells[i].paragraphs[0].add_run(str(val))
            _set_font(run, size=9)
    doc.add_paragraph()


def _git_rev() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                             capture_output=True, text=True, timeout=10)
        return out.stdout.strip() or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def build_document() -> Document:
    doc = Document()
    normal = doc.styles["Normal"]
    _set_font(normal, "微软雅黑", 10.5)
    for style_name, size in (("Title", 22), ("Heading 1", 15), ("Heading 2", 12.5),
                             ("Heading 3", 11)):
        try:
            _set_font(doc.styles[style_name], "微软雅黑", size, bold=True,
                      color=RGBColor(0x1F, 0x3A, 0x5F))
        except KeyError:
            pass

    pred_version = DEFAULT_CONFIG.get("prediction_prompt_version", ["v4"])[0]

    title = doc.add_heading("Polymarket 交易预测程序 — AI 判断板块提示词汇总", level=0)
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    add_para(doc, f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}（本机时间）　"
                  f"代码版本：{_git_rev()}")
    add_para(doc, "说明：本文件由 scripts/export_llm_prompts_docx.py 自动从代码常量读取并生成，"
                  "提示词正文不是手抄的；修改提示词后重新运行脚本即可重建。文中不包含任何密钥。")

    # ---------- 总览 ----------
    doc.add_heading("一、板块总览", level=1)
    add_table(doc, ["板块", "界面位置", "作用", "提示词版本", "代码位置"], [
        ["AI 预测（结算概率与规则解读）", "「AI 预测」页 → AI 预测与结算规则",
         "对单个子市场输出 YES 结算概率、置信度、规则清晰度等；只做研究参考，不触发下单",
         f"{pred_version}（prediction_prompt_version）", "app/services/predictions.py"],
        ["AI 交易判断（热门盘口判断）", "「AI 交易」页 → 热门盘口判断（PAPER 模拟盘）",
         "在同一主盘口的所有子选项间比较并选唯一最优，再决定是否提出短线买入计划；执行器按程序规则校验后模拟成交",
         ai_trading.AI_TRADE_PROMPT_VERSION, "app/services/ai_trading.py"],
        ["市场标题翻译（附录，非判断）", "后台批量翻译市场标题 / 市场中文标题显示",
         "英文标题翻译为简体中文；不参与任何概率或交易判断",
         "—", "app/services/translation.py"],
    ])
    add_para(doc, "历史版本说明：预测提示词的 V1 旧版仅保留在 scripts/prompt_v2_validation.py 中用于历史回测对比，"
                  "不再用于生产；生产预测当前使用上方「AI 预测」提示词。")

    # ---------- AI 预测 ----------
    doc.add_heading("二、AI 预测（AI 预测与结算规则）", level=1)
    add_bullets(doc, [
        "调用方式：OpenAI 兼容 /chat/completions，模型取 app_config 的 llm_roles.primary（当前 deepseek-flash），"
        "temperature=0.2，max_tokens=4096，要求返回单个 JSON 对象（json_object）；校验失败重试 1 次（重试复用同一次搜索结果）。",
        "联网搜索：调用前由程序通过 DeepSeek Search API 执行最多 1 次搜索（硬上限，配置 prediction_web_search_enabled / "
        "prediction_web_search_count），结果注入 search_results；模型只能在 cited_sources 返回 index，程序校验后才写入可核对来源；"
        "搜索失败降级为空，不阻断预测。",
        f"提示词版本：{pred_version}（配置项 prediction_prompt_version，改动提示词须升级）。",
        "单次调用只评估一个子市场；输入包含完整规则文本与市场盘口中间价（标明来源与时间）。",
        "约束：本模块不导入下单服务，模型输出只写入 predictions 表与提醒，不会触发订单。",
    ])

    doc.add_heading("2.1 系统提示词（SYSTEM_PROMPT）", level=2)
    add_code_block(doc, predictions.SYSTEM_PROMPT)

    doc.add_heading("2.2 随输入发送的补充指令（USER_INSTRUCTIONS）", level=2)
    add_code_block(doc, predictions.USER_INSTRUCTIONS)

    doc.add_heading("2.3 模型收到的输入 JSON（user 消息）", level=2)
    add_table(doc, ["字段", "说明"], [
        ["event_title", "主盘口标题（来自 Gamma raw.events[0].title）"],
        ["option_label", "子选项标签（raw.groupItemTitle）"],
        ["question", "市场原始问题（英文原文）"],
        ["rules", "市场完整结算规则文本（不截断）"],
        ["outcome_names", "固定 [\"YES\", \"NO\"]"],
        ["yes_meaning", "YES 在本市场中的确切含义（有 option_label 时指该子选项发生/获胜）"],
        ["current_time_utc", "当前 UTC 时间（ISO，毫秒精度），用于计算距到期剩余时间"],
        ["end_date_utc", "市场结算截止时间（UTC）"],
        ["resolution_source", "规则指定的结算来源/权威"],
        ["category", "市场类别"],
        ["current_market_price_yes", "YES 盘口中间价 (best_bid+best_ask)/2；无可用盘口时为 null"],
        ["current_market_price_source", "价格来源：LIVE（实时盘口）或 SNAPSHOT（历史盘口快照，可能过期）或 null"],
        ["current_market_price_at_utc", "该价格的盘口时间戳（UTC ISO）"],
        ["search_results", "程序在调用前执行的唯一一次联网搜索（硬上限 1 次/条预测，DeepSeek Search API）结果："
                           "{index,title,url,summary,snippet,published_at,site_name,authority}；模型只能按 index 引用；为空表示无可用搜索结果"],
        ["search_meta", "搜索元信息：performed/result_count/query/status/note"],
        ["instructions", "即上方 USER_INSTRUCTIONS 全文"],
    ])

    doc.add_heading("2.4 要求模型输出的 JSON 结构", level=2)
    add_para(doc, "模型需只返回一个 JSON 对象，校验器（validate_prediction_payload）按以下字段与取值校验：")
    add_table(doc, ["字段", "取值/校验"], [
        ["probability_yes", "0 到 1 之间的小数（含边界），8 位小数规范化"],
        ["confidence", "HIGH / MEDIUM / LOW（校验时自动大写）"],
        ["rationale", "非空字符串，要求简体中文（提示词要求）"],
        ["cited_sources", "整数数组：本次 search_results 中直接支持结论的 index；无有效来源时须为 []。"
                          "程序校验 index 存在后据此生成 predictions.sources_json（title/url/published_at）；"
                          "模型不得自行输出 key_sources 或 URL"],
        ["rule_ambiguity", "对象数组：clause、issue（字符串）、severity（LOW / MEDIUM / HIGH）"],
        ["rules_clarity", "0 到 1 之间的小数（规则清晰度，内部使用，不在页面展示）"],
    ])
    add_para(doc, "程序侧联网状态（写入 predictions.payload_json，不发给模型）：search_status（verified / unverified / "
                  "disabled / empty / failed:*）、search_query、cited_sources（校验后的有效 index）、search_sources（全部候选结果）。")
    add_para(doc, "程序侧后续计算（不发给模型）：推荐选项 = probability_yes ≥ 0.5 选 YES，否则选 NO；"
                  "可信度评分 0–100 = 0.35×概率强度 + 0.25×模型自评置信度 + 0.20×与市场价一致性 + "
                  "0.10×模型一致性 + 0.10×规则清晰度。")

    # ---------- AI 交易 ----------
    doc.add_heading("三、AI 交易判断（AI 交易 → 热门盘口判断）", level=1)
    add_bullets(doc, [
        "调用方式：OpenAI 兼容 /chat/completions，模型取 llm_roles.primary；temperature=0.2，max_tokens=1600，"
        "thinking=disabled（关闭思考模式），要求返回单个 JSON 对象；调用前由程序通过 DeepSeek Search API 执行最多 1 次搜索"
        "（硬上限）并注入 search_results，模型只能引用其结果并在 cited_sources 返回 index；调用本身不声明联网工具。",
        f"提示词版本：{ai_trading.AI_TRADE_PROMPT_VERSION}（常量 AI_TRADE_PROMPT_VERSION；"
        "历史上 hot_direction_v2～v10 产生的判断记录仍兼容展示）。",
        "单次调用评估一个主盘口下的全部子选项（最多 60 个），模型先选唯一最优子选项与方向，再决定是否提出买入计划。",
        "约束：仅模拟盘 PAPER；模型只提交结构化交易计划，实际成交由程序执行器按提示词第 3 节所列闸门规则校验后才在独立 AI 模拟子账本执行，"
        "不会触发真实下单。",
    ])

    doc.add_heading("3.1 系统提示词（SYSTEM_PROMPT）", level=2)
    add_code_block(doc, ai_trading.SYSTEM_PROMPT)

    doc.add_heading("3.2 模型收到的输入 JSON（user 消息）", level=2)
    add_para(doc, "顶层字段：")
    add_table(doc, ["字段", "说明"], [
        ["event_title", "主盘口（事件）标题，可能为中文翻译或原文"],
        ["current_time_utc", "当前 UTC 时间（ISO），用于判断 time remaining"],
        ["options", "主盘口下各子选项列表（见下表，最多 60 个）"],
        ["search_results", "程序在调用前执行的唯一一次联网搜索（硬上限 1 次/事件，DeepSeek Search API）结果：{index,title,url,summary,published_at,site_name,authority}；模型只能按 index 引用；为空表示无可用搜索结果"],
        ["search_meta", "搜索元信息：performed/result_count/query/note"],
        ["max_order_usd", "单笔 AI 交易最大占用资金 USD（账户授权配置快照）"],
        ["min_order_usd", "单笔最低买入金额 USD（配置 ai_min_order_usd，当前默认 1）"],
        ["min_target_net_edge_per_share", "目标退出价扣双边费用后每股最小净空间（配置 ai_min_target_edge，当前默认 0.05）"],
        ["max_deadline_hours", "允许的最晚退出小时数上限（配置 ai_max_deadline_hours，当前默认 720）"],
        ["limits", "上限块：max_order_usd / min_order_usd / max_market_usd / max_event_usd / available_cash_usd（当前可用现金）"],
        ["fee", "费用说明块：taker_fee_formula = \"fee_per_share = taker_fee_rate × price × (1 − price); maker fee = 0\"；"
                "note 说明每边费用很小（rate=0.01 时 0.50→0.0025/股、0.90→0.0009/股）且不要按名义金额 1% 估算"],
        ["note", "提醒：必须选一个 selected_market_id（即使 NONE）；yes_price/no_price 是缓存参考价不是可成交价；"
                 "只有前 5 个子选项预检了 live_orderbooks；entry_reference_price 是最小下单股数的 VWAP，"
                 "更大金额可能吃更深卖盘；tradeable=false 表示理论最大净边际低于门槛"],
    ])
    add_para(doc, "options[] 每项字段：")
    add_table(doc, ["字段", "说明"], [
        ["market_id / label / question / question_original", "子选项标识、选项标签、中文或原标题、英文原题"],
        ["yes_price / no_price", "缓存参考价（raw outcomePrices），非实时可成交价；缺失为 null"],
        ["volume_24h", "24h 成交量（缓存）"],
        ["end_date_utc / hours_to_end", "到期时间（UTC）与距到期小时数（按当前时间计算）"],
        ["category", "市场类别"],
        ["taker_fee_rate", "该市场 taker 费率（如 0.01）"],
        ["rules_excerpt", "结算规则文本，最多 4000 字（此前只给 300 字，已修复）"],
        ["rules_truncated / rules_length", "规则是否被截断 / 规则原文总长度"],
        ["live_orderbooks", "仅前 5 个子选项提供：{\"YES\"/\"NO\": {best_bid, best_ask, minimum_order_shares, "
                            "entry_reference_price, taker_fee_rate, max_net_edge_ps, tradeable, bids[前5档], asks[前5档]}}；"
                            "其余子选项只有 live_book_error 原因"],
    ])

    doc.add_heading("3.3 要求模型输出的 JSON 结构", level=2)
    add_para(doc, "返回单个 JSON 对象（节选自系统提示词）：")
    schema_lines = [ln for ln in ai_trading.SYSTEM_PROMPT.split("\n")
                    if ln.startswith("{") or ln.startswith(" \"") or '"}]' in ln or '"}' in ln]
    add_code_block(doc, "\n".join(schema_lines) if schema_lines else "（见 3.1 系统提示词末尾 schema）")
    add_para(doc, "不交易时的结构化拒绝码 no_trade_reason_code（写入 NO_OPPORTUNITY 决策的 details.reason_code，"
                  "模型未声明或声明无效时程序按文本归类）：")
    add_bullets(doc, [f"{code} — {desc}" for code, desc in [
        ("PRICE_TOO_HIGH", "价格太高 / 已接近合理概率上限"),
        ("EDGE_TOO_LOW", "扣除双边费用后净边际不足"),
        ("INSUFFICIENT_DEPTH", "买盘/卖盘深度不足，无法整笔转售"),
        ("BOOK_STALE", "实时订单簿缺失或过期"),
        ("NO_EDGE", "没有可辩护的机会"),
        ("OTHER", "其它原因"),
    ]])

    # ---------- 翻译附录 ----------
    doc.add_heading("四、附录：市场标题翻译提示词（非判断，仅供查证）", level=1)
    add_para(doc, "调用方式：DeepSeek 客户端，max_tokens=4000，thinking=disabled，temperature 默认（适配器默认 0.2），"
                  "要求返回单个 JSON 对象；输入为 {序号: 英文标题} 映射，输出为 {序号: 简体中文标题}。"
                  "程序会校验译文必须包含中文字符，否则按缺失重试/失败。")
    doc.add_heading("4.1 系统提示词（SYSTEM_PROMPT）", level=2)
    add_code_block(doc, translation.SYSTEM_PROMPT)

    # ---------- 维护说明 ----------
    doc.add_heading("五、维护与重建说明", level=1)
    add_bullets(doc, [
        "提示词正文全部定义在 app/services/predictions.py、app/services/ai_trading.py、app/services/translation.py "
        "的模块常量中；本文件由脚本读取这些常量生成，不手抄。",
        "修改预测提示词须同时升级配置 prediction_prompt_version（当前 v3）；修改 AI 交易提示词须升级 "
        "AI_TRADE_PROMPT_VERSION（当前 hot_direction_v11），旧版本判断记录仍兼容展示。",
        "重建命令（项目根目录）：.venv/Scripts/python.exe scripts/export_llm_prompts_docx.py "
        "[--out 输出路径]；默认输出到桌面「Polymarket_AI判断提示词汇总.docx」。",
        "代码改动后需重建镜像并重启容器才会在线上生效。本文件不包含任何密钥或私有配置值。",
    ])
    return doc


def main() -> int:
    parser = argparse.ArgumentParser(description="导出 AI 判断板块提示词到 Word 文档")
    default_out = Path.home() / "Desktop" / "Polymarket_AI判断提示词汇总.docx"
    parser.add_argument("--out", default=str(default_out), help="输出 .docx 路径")
    args = parser.parse_args()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    doc = build_document()
    doc.save(str(out))
    print(f"已生成: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

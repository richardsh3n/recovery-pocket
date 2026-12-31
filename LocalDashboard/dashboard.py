"""Generate a private, self-contained recovery dashboard on this Mac."""
import argparse
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.error import URLError
from urllib.request import Request, urlopen
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from model import Sample, midnight, read_export, summarize


def demo_data(day, zone):
    rows = set()
    for offset in range(61):
        current = day - timedelta(days=offset)
        start = midnight(current, zone)
        def add(kind, at, value, end=None):
            rows.add(Sample(kind, at, at if end is None else end, value, "合成演示"))
        asleep = start - 30 * 60 + (offset % 5) * 10 * 60
        wake = start + (7 * 60 + (offset % 6) * 9) * 60
        add("sleep", asleep, "AsleepCore", wake)
        add("sleep", asleep - 20 * 60, "InBed", wake + 10 * 60)
        add("sdnn", start + 3 * 3600, 48 + (offset * 7) % 13 if offset else 61)
        add("rhr", start + 8 * 3600, 54 + (offset * 3) % 8 if offset else 52)
        if offset % 8 == 0:
            add("vo2", start + 10 * 3600, 45.8 + offset % 4)
        for minute in range(71):
            add("hr", start + (7 * 60 + minute) * 60, 88 + min(minute, 70 - minute) * 2.6)
    return rows


def coaching_options(summary):
    options = []
    if summary["recovery"] is not None:
        today = summary["trend"]["sdnn"][-1]
        baseline = summary["baseline"]["sdnn_value"]
        options.append(f"最近一晚的 SDNN 是 {today:.1f} ms，过去 30 天的加权基线为 {baseline:.1f} ms。可以结合当天的体感记录，回看这次差异。")
    if summary["zones"] is not None:
        minutes = sum(summary["zones"])
        options.append(f"今天有 {minutes:.0f} 分钟心率区间可计算。回看负荷时，可以先检查图表覆盖，再对照自己的活动时段。")
    if summary["trend"]["sleep"][-1] is not None:
        hours = summary["trend"]["sleep"][-1]
        options.append(f"最近一晚合计睡眠 {hours:.1f} 小时，个人目标为 {summary['sleep_goal']:g} 小时。可以回看近七天的作息是否规律。")
    return options or ["当前记录不足。导出较完整的睡眠、静息心率和夜间 HRV 后，可以回来对照个人基线。"]


def gemini_choice(options, model, key):
    # Restrict the service to selecting an existing local observation.
    prompt = ("为恢复仪表盘选择一条最有信息量的中文观察。只返回选项的零基整数编号。\n"
              + json.dumps(options, ensure_ascii=False))
    payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}],
                          "generationConfig": {"responseMimeType": "application/json",
                                               "responseSchema": {"type": "INTEGER"}}}).encode()
    request = Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        data=payload, headers={"Content-Type": "application/json", "x-goog-api-key": key},
    )
    with urlopen(request, timeout=20) as response:
        result = json.load(response)
    content = result["candidates"][0]["content"]["parts"]
    index = json.loads("".join(part.get("text", "") for part in content if not part.get("thought")))
    if type(index) is not int or not 0 <= index < len(options):
        raise ValueError("Gemini returned an invalid option")
    return options[index]


def render(summary, path):
    template = Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")
    payload = json.dumps(summary, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
        temporary = Path(out.name)
        try:
            out.write(template.replace("__DASHBOARD_PAYLOAD__", payload))
            out.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--export", type=Path, help="Apple 健康 ZIP 或 export.xml")
    mode.add_argument("--demo", action="store_true", help="仅使用合成记录")
    parser.add_argument("--output", type=Path, required=True, help="输出 HTML 路径")
    parser.add_argument("--date", type=date.fromisoformat, help="回顾日期 YYYY-MM-DD")
    parser.add_argument("--timezone", default="Asia/Shanghai")
    parser.add_argument("--age", type=int, help="用于估算最大心率的年龄")
    parser.add_argument("--max-hr", type=float, help="个人最大心率，优先于年龄估算")
    parser.add_argument("--rest-hr", type=float, help="个人静息心率，可选")
    parser.add_argument("--sleep-goal", type=float, default=8, help="个人睡眠目标小时数")
    parser.add_argument("--max-gap", type=int, default=120, help="心率插值允许的最大秒数")
    parser.add_argument("--source", help="指定心率和睡眠的 Apple 健康来源名称")
    parser.add_argument("--gemini", action="store_true", help="将候选摘要发送给 Google Gemini")
    parser.add_argument("--gemini-model", default="gemini-3.5-flash")
    args = parser.parse_args()
    if not 4 <= args.sleep_goal <= 12 or not 1 <= args.max_gap <= 300:
        parser.error("睡眠目标请设在 4–12 小时，心率插值阈值请设在 1–300 秒")
    if args.age is not None and not 18 <= args.age <= 120:
        parser.error("年龄请设在 18–120 岁")
    if args.max_hr is not None and not 90 <= args.max_hr <= 250:
        parser.error("最大心率请设在 90–250 bpm")
    if args.rest_hr is not None and not 25 <= args.rest_hr <= 120:
        parser.error("静息心率请设在 25–120 bpm")
    if args.output.suffix.lower() != ".html" or (args.export and args.output.resolve() == args.export.resolve()):
        parser.error("输出须为独立的 .html 文件")
    key = os.environ.get("GEMINI_API_KEY")
    if args.gemini and (not key or not re.fullmatch(r"gemini-[a-zA-Z0-9._-]+", args.gemini_model)):
        parser.error("Gemini 需要 GEMINI_API_KEY 和有效模型名")
    try:
        zone = ZoneInfo(args.timezone)
        now = datetime.now(zone)
        day = args.date or now.date()
        if day > now.date():
            parser.error("回顾日期不能晚于今天")
        latest = min(now.timestamp(), midnight(day + timedelta(days=1), zone))
        earliest = midnight(day - timedelta(days=61), zone)
        records = demo_data(day, zone) if args.demo else read_export(args.export, earliest, latest)
        summary = summarize(records, day, zone, age=args.age, maximum=args.max_hr or (195 if args.demo else None),
                            resting=args.rest_hr, sleep_goal=args.sleep_goal, max_gap=args.max_gap, source=args.source)
        summary.update(demo=args.demo, timezone=args.timezone, coach_type="本地解读")
        options = coaching_options(summary)
        summary["coach"] = options[0]
        if args.gemini:
            try:
                summary["coach"] = gemini_choice(options, args.gemini_model, key)
                summary["coach_type"] = "Gemini 选取的本地观察"
            except (URLError, TimeoutError, KeyError, IndexError, TypeError, ValueError):
                summary["coach_type"] = "本地解读 · Gemini 暂不可用"
        render(summary, args.output)
    except (BadZipFile, ParseError, ZoneInfoNotFoundError, OSError, ValueError, StopIteration) as error:
        parser.exit(1, f"无法生成仪表盘：{error}\n")
    print(args.output.resolve())


if __name__ == "__main__":
    main()

"""收集双链路结果，并记录人工核对结论。"""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from eval_streaming_asr import scenario
from eval_server import run
from minutes import MinutesError, generate_minutes, openai_provider
from streaming_asr import vosk_factory


FIXTURES = Path(__file__).with_name("eval_minutes_cases.json")


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf8")


def evaluate(args):
    cases = json.loads(args.cases.read_text(encoding="utf8"))
    selected = [case for case in cases if not args.case or case["id"] == args.case]
    if not selected or (args.wav and len(selected) != 1):
        raise ValueError("请选择存在的用例。WAV 双链路评测须指定一个用例。")
    provider = openai_provider(args.model)
    records = []
    for case in selected:
        now = datetime.now(timezone.utc).isoformat()
        metadata = {"topic": case["topic"], "participants": case["participants"],
                    "started_at": now, "ended_at": now, "partial_transcript": False}
        corrected = generate_minutes(provider, metadata, case["segments"])
        records.append({"case": case, "path": "corrected", "input": case["segments"], "minutes": corrected})
        save(args.output, records)
        if args.wav:
            # 录音经浏览器所用的同一组 HTTP 处理器进入服务。
            segments, result = run("http://localhost", in_process=True, recognizer_factory=vosk_factory(args.vosk_model),
                                   minutes_provider=provider, scenario=lambda call, identity: scenario(
                                       call, identity, args.wav, minutes=True, topic=case["topic"],
                                       participants=case["participants"]))
            records.append({"case": case, "path": "asr", "input": segments, "minutes": result})
            save(args.output, records)
    print(args.output)


def ask(prompt, allowed):
    while True:
        answer = input(prompt).strip().lower()
        if answer in allowed:
            return answer


def count(prompt):
    while True:
        value = input(prompt).strip()
        if value.isascii() and value.isdecimal():
            return int(value)


def display(segments):
    for segment in segments:
        print(segment["segment_id"], segment["text"])


def review_record(record):
    """以校对稿核对输出，并以模型实际输入判断是否有依据。"""
    case = record["case"]
    minutes = record["minutes"] or {key: [] for key in ("topics", "decisions", "actions")}
    print(f"\n{case['id']} / {record['path']}")
    print("人工校对原稿")
    display(case["segments"])
    print("模型实际收到的转写")
    display(record["input"])
    lookup = {s["segment_id"]: s["text"] for s in record["input"]}
    checked = []
    if not case["topic"] and minutes.get("topic") not in (None, "未命名会议"):
        title = minutes["topic"]
        print("模型提炼的会议主题", title)
        status = ask("对照校对稿：[y]正确 [n]错误 [u]无法判断：", {"y", "n", "u"})
        checked.append({"group": "inferred_topic", "index": 1, "evidence": [], "fields": [{
            "field": "topic", "value": title, "correctness": status,
            "evidence_support": None,
            "unsupported_input_facts": count("主题中实际输入无依据的新增事实数："),
        }]})
    points = [point for topic in minutes["topics"] for point in topic.get("points", [topic])]
    for group, items, keys in (
        ("topics", points, ("title", "summary", "text")), ("decisions", minutes["decisions"], ("text",)),
        ("actions", minutes["actions"], ("task", "owner", "scheduled_for", "schedule_basis", "deadline")),
    ):
        for index, item in enumerate(items, 1):
            print(group, index, "引用", [(ref, lookup[ref]) for ref in item["evidence"]])
            fields = []
            for key in keys:
                if key not in item:
                    continue
                value = item[key]
                print(key, value if value is not None else "待确认")
                status = ask("对照校对稿：[y]正确 [n]错误 [u]无法判断：", {"y", "n", "u"})
                # 空字段按遗漏或合理未知评审，不计为新增事实。
                added = count("实际输入无依据的新增事实数（同一断言仅记一次）：") if value and key != "schedule_basis" else 0
                support = ask("所引原句支持该字段：[y]是 [n]否 [u]无法判断：", {"y", "n", "u"})
                fields.append({"field": key, "value": value, "correctness": status,
                               "evidence_support": support, "unsupported_input_facts": added})
            checked.append({"group": group, "index": index, "evidence": item["evidence"], "fields": fields})
    expected = []
    # 从参考清单查找遗漏，因为输出中没有对应条目可逐条核对。
    for group, keys in (
        ("decisions", ("text",)), ("actions", ("task", "owner", "scheduled_for", "schedule_basis", "deadline")),
    ):
        print("模型输出", group, minutes[group])
        for item in case[group]:
            print("参考条目", group, item)
            outcomes = {key: ask(f"{key} 是否在同一正确条目中命中 [y/n/u]：", {"y", "n", "u"})
                        for key in keys if key in item}
            expected.append({"group": group, "expected": item, "coverage": outcomes})
    added = sum(field["unsupported_input_facts"] for entry in checked for field in entry["fields"])
    print("本路径新增无依据事实数", added)
    return {"case": case["id"], "path": record["path"], "checked": checked,
            "expected": expected, "unsupported_input_facts": added}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collect = commands.add_parser("run")
    collect.add_argument("--model", required=True)
    collect.add_argument("--cases", type=Path, default=FIXTURES)
    collect.add_argument("--case")
    collect.add_argument("--wav", type=Path)
    collect.add_argument("--vosk-model", type=Path)
    collect.add_argument("--output", type=Path, required=True)
    review = commands.add_parser("review")
    review.add_argument("input", type=Path)
    review.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "run":
            if bool(args.wav) != bool(args.vosk_model):
                parser.error("--wav and --vosk-model are required together")
            evaluate(args)
        else:
            records = json.loads(args.input.read_text(encoding="utf8"))
            completed = []
            for record in records:
                completed.append(review_record(record))
                save(args.output, completed)
    except (MinutesError, ValueError, OSError, RuntimeError) as error:
        parser.exit(1, f"评测中断：{error}\n")


if __name__ == "__main__":
    main()

import copy
import hashlib
import sys
import traceback

def _annotate(exc_type, exc, tb):
    msg = f"{exc_type.__name__}: {exc}".replace(chr(10), " ")
    print(f"::error title=RM QA Monitor::{msg}")
    traceback.print_exception(exc_type, exc, tb)

sys.excepthook = _annotate
import json
import os
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from playwright.sync_api import sync_playwright

URL = (
    "https://qingflow.com/appView/g79clgn1kk02/"
    "shareView/g79clh9dkk02"
)
API = "https://qingflow.com/api/view/g79clh9dkk02/apply/filter"
STATE = Path("qa_state.json")
WEBHOOK = os.environ.get("QA_FEISHU_WEBHOOK", "").strip()

FIELDS = {
    "number": "0",
    "school": "479990947",
    "team": "479990948",
    "competition": "479990952",
    "source": "479990953",
    "question": "479990955",
    "question_files": "479990956",
    "answer": "479990959",
    "answer_files": "479990960"
}

if not WEBHOOK:
    raise SystemExit("缺少 QA_FEISHU_WEBHOOK")

def normalize(item):
    answers = {
        str(a["queId"]): a
        for a in item.get("answers", [])
    }
    required = {"0", "479990955", "479990959"}
    if not required <= set(answers):
        raise RuntimeError("答疑字段不完整，停止更新记录")

    record = {}
    for name, qid in FIELDS.items():
        values = answers.get(qid, {}).get("values", [])
        if name.endswith("_files"):
            files = []
            for value in values:
                raw = str(value.get("value") or "")
                parsed = urlsplit(raw)
                stable_url = urlunsplit((
                    parsed.scheme,
                    parsed.netloc,
                    parsed.path,
                    "",
                    ""
                ))
                files.append({
                    "name": str(
                        value.get("dataValue")
                        or value.get("otherInfo")
                        or ""
                    ),
                    "path": stable_url
                })
            record[name] = sorted(
                files,
                key=lambda x: (x["path"], x["name"])
            )
        else:
            record[name] = "\n".join(
                str(v.get("value") or "")
                for v in values
            ).strip()

    if item.get("applyId") is None:
        raise RuntimeError("答疑缺少唯一 ID")
    return str(item["applyId"]), record

def fingerprint(record):
    # 归一化后再判重：文本压缩空白，附件只比文件名，
    # 避免数据源格式迁移导致旧答疑被当成更新重发。
    normalized = {}
    for name, value in record.items():
        if name.endswith("_files"):
            normalized[name] = sorted(
                str(f.get("name") or "") for f in value
            )
        else:
            normalized[name] = " ".join(str(value).split())
    raw = json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":")
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

def send(text):
    payload = {
        "msg_type": "text",
        "content": {"text": text}
    }
    try:
        request = urllib.request.Request(
            WEBHOOK,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(
            request, timeout=30
        ) as response:
            result = json.load(response)
        ok = (
            isinstance(result, dict)
            and result.get(
                "code", result.get("StatusCode")
            ) == 0
        )
        if not ok:
            print(f"飞书返回异常: {result}")
        return ok
    except Exception as e:
        print(f"飞书请求异常: {type(e).__name__}: {e}")
        return False

def message(kind, record):
    def shortened(value, limit):
        if len(value) <= limit:
            return value
        return value[:limit] + "\n……完整内容请查看原页面"

    attachments = (
        len(record["question_files"])
        + len(record["answer_files"])
    )
    return (
        f"RoboMaster 规则答疑｜{kind}\n"
        f"编号：{record['number']}\n"
        f"赛事：{record['competition']}\n"
        f"学校／战队：{record['school']} / {record['team']}\n"
        f"来源：{record['source']}\n\n"
        f"【问题】\n{shortened(record['question'], 1800)}\n\n"
        f"【官方答复】\n"
        f"{shortened(record['answer'], 2500) or '暂无答复'}\n\n"
        f"附件：{attachments} 个，请在原页面查看\n"
        f"{URL}"
    )

captured = []

def capture(response):
    if response.url.split("?")[0] != API:
        return
    try:
        result = response.json()
        data = result.get("data")
        if (
            result.get("code") == 0
            and isinstance(data, dict)
            and data.get("list")
        ):
            captured.append({
                "data": data,
                "body": response.request.post_data_json,
                "headers": response.request.all_headers()
            })
    except Exception:
        pass

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    try:
        context = browser.new_context(locale="zh-CN")
        page = context.new_page()
        page.on("response", capture)
        page.goto(
            URL,
            wait_until="domcontentloaded",
            timeout=60000
        )

        for attempt in range(3):
            for _ in range(20):
                if captured:
                    break
                page.wait_for_timeout(1000)
            if captured:
                break
            if attempt < 2:
                print("保留会话，刷新分享页面")
                page.reload(
                    wait_until="domcontentloaded",
                    timeout=60000
                )

        if not captured:
            raise RuntimeError("未取得答疑数据，保留原有记录")

        sample = captured[-1]
        def parse_total(data):
            for key in ("total", "totalCount", "count", "totalNum"):
                try:
                    value = int(str(data.get(key)).strip())
                except (TypeError, ValueError):
                    continue
                if value > 0:
                    return value
            return None
        expected = parse_total(sample["data"])
        if expected is None:
            keys = ",".join(sorted(sample["data"].keys()))
            raise RuntimeError(f"答疑总数异常，data字段: {keys}")

        # 使用网页实际成功请求的参数和当前浏览器会话。
        headers = {
            k: v for k, v in sample["headers"].items()
            if not k.startswith(":")
            and k.lower() not in {
                "host", "content-length", "cookie",
                "accept-encoding", "connection"
            }
        }

        records = {}
        page_num = 1
        while True:
            if page_num > 200:
                raise RuntimeError("分页超出限制，停止运行")

            body = copy.deepcopy(sample["body"])
            body["filter"]["pageNum"] = page_num
            body["filter"]["pageSize"] = 50

            response = context.request.post(
                API,
                data=json.dumps(body),
                headers=headers,
                timeout=60000
            )
            if not response.ok:
                raise RuntimeError(
                    f"第 {page_num} 页 HTTP 错误"
                )

            result = response.json()
            data = result.get("data")
            if (
                result.get("code") != 0
                or not isinstance(data, dict)
                or parse_total(data) != expected
            ):
                raise RuntimeError(
                    "分页期间数据总数变化或接口异常，下次重试"
                )

            rows = data.get("list")
            if not isinstance(rows, list) or not rows:
                raise RuntimeError("分页返回空列表")

            for item in rows:
                aid, record = normalize(item)
                if aid in records:
                    raise RuntimeError(
                        "分页出现重复记录，下次重新抓取"
                    )
                records[aid] = record

            print(f"已读取第 {page_num} 页：{len(rows)} 条")

            if len(records) == expected:
                break
            if len(records) > expected:
                raise RuntimeError("读取数量超过总数")
            page_num += 1

        print(f"全部分页读取完成：{len(records)} 条")
    finally:
        browser.close()

if STATE.exists():
    state = json.loads(STATE.read_text(encoding="utf-8"))
    if state.get("schema_version") not in (1, 2):
        raise RuntimeError("状态文件版本异常")
    if not isinstance(state.get("records"), dict):
        raise RuntimeError("状态文件结构异常")
else:
    state = {"schema_version": 2, "records": {}}

old_text = STATE.read_text(encoding="utf-8") if STATE.exists() else ""
failures = 0

if STATE.exists() and state.get("schema_version") == 1:
    # 指纹算法升级：静默重建基线，不重发历史答疑。
    state = {
        "schema_version": 2,
        "records": {
            aid: fingerprint(record)
            for aid, record in records.items()
        },
    }
    print(f"指纹算法升级，静默重建基线：{len(records)} 条，未发送")
elif not STATE.exists():
    # 首次仅建立基线，不推送历史答疑。
    state["records"] = {
        aid: fingerprint(record)
        for aid, record in records.items()
    }
    print(
        f"首次初始化完成：记录 {len(records)} 条历史答疑，"
        "没有发送历史消息"
    )
else:
    sent = 0
    unchanged = 0
    for aid, record in sorted(
        records.items(),
        key=lambda pair: int(pair[0])
    ):
        new_hash = fingerprint(record)
        previous = state["records"].get(aid)

        if previous == new_hash:
            unchanged += 1
            continue

        kind = "新增答疑" if previous is None else "答疑更新"

        if send(message(kind, record)):
            # 只有飞书确认成功，才记录此版本。
            state["records"][aid] = new_hash
            sent += 1
            print(f"已发送：{kind} #{record['number']}")
        else:
            failures += 1
            print(f"发送失败，保留待重试：#{record['number']}")

        time.sleep(1)

    print(
        f"本次发送 {sent} 条，未变化 {unchanged} 条，"
        f"失败 {failures} 条"
    )

new_text = json.dumps(
    state, ensure_ascii=False, indent=2, sort_keys=True
) + "\n"

if new_text != old_text:
    STATE.write_text(new_text, encoding="utf-8")
    with open(
        os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8"
    ) as output:
        output.write("state_changed=true\n")

if failures:
    raise SystemExit("存在发送失败，下次运行继续尝试")


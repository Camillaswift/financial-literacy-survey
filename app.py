#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Minimal survey service: submit, store in SQLite, admin login and CSV export."""

import csv
import hmac
import html
import io
import json
import math
import os
import re
import secrets
import sqlite3
import statistics
import sys
import threading
import time
import traceback
import unicodedata
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

BASE_DIR = Path(__file__).resolve().parent
INDEX_FILE = BASE_DIR / "static" / "index.html"
TITLE_FONT_FILE = BASE_DIR / "static" / "title-font.woff2"
QUESTIONS_FILE = BASE_DIR / "questions.json"
DB_PATH = Path(os.environ.get("SURVEY_DB", "/data/survey.db"))
ADMIN_USER = os.environ.get("SURVEY_ADMIN_USER", "")
ADMIN_PASSWORD = os.environ.get("SURVEY_ADMIN_PASSWORD", "")
COOKIE_SECURE = os.environ.get("SURVEY_COOKIE_SECURE", "1") != "0"
SESSION_TTL = int(os.environ.get("SURVEY_SESSION_SECONDS", str(12 * 3600)))
RESULT_COOKIE_TTL = int(os.environ.get("SURVEY_RESULT_SECONDS", str(365 * 24 * 3600)))
PORT = int(os.environ.get("PORT", "8080"))
LOCAL_TZ = timezone(timedelta(hours=8))
MAX_BODY = 64 * 1024
MAX_FIELD_LENGTH = 500
COOKIE_NAME = "survey_session"
RESULT_COOKIE_NAME = "survey_result"
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
RESULT_TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")

SCORE_FIELDS = [
    ("scoreFinLit", "金融素养得分（0–5）"),
    ("scoreMoneyValue", "金钱价值观得分（5–25）"),
    ("scoreMoneyAttitude", "金钱态度得分（5–25，B10反向计分）"),
    ("scoreFinancialBehavior", "主动金融行为得分（11–55）"),
    ("scoreAIAcceptance", "AI理财接纳度得分（5–25）"),
    ("scoreFinancialWellbeing", "财务幸福感总分（0–90）"),
]
SCORE_DISPLAY = [
    ("scoreFinLit", "金融素养", 5),
    ("scoreMoneyValue", "金钱价值观", 25),
    ("scoreMoneyAttitude", "金钱态度", 25),
    ("scoreFinancialBehavior", "主动金融行为", 55),
    ("scoreAIAcceptance", "AI理财接纳度", 25),
    ("scoreFinancialWellbeing", "财务幸福感", 90),
]
PERSONALITY_TYPES = ["财富进取型", "稳健规划型", "随性消费型", "焦虑保守型"]
TAG_CATEGORIES = [
    ("personality", "主人格", PERSONALITY_TYPES),
    ("tagAI", "AI理财标签", ["AI理财爱好者", "传统理财偏好者"]),
    ("tagFinLit", "金融素养标签", ["金融知识扎实", "金融知识中等", "金融知识待提升"]),
    ("fwbComment", "财务幸福感点评", ["财务幸福感良好", "存在小幅财务压力", "财务压力偏高"]),
]
FWB_HIGH_MIN = 60
FWB_MEDIUM_MIN = 30
PERSONALITY_COPY = {
    "稳健规划型": {
        "desc": "你拥有很好的财务自律习惯，懂得储蓄、控制开销，会主动规划资产。你认可金钱的价值，但不会盲目崇拜财富。你擅长利用工具（包括AI理财）辅助做长期财务计划，金融素养通常不错。风险偏好偏稳健，优先保障财务安全，是长期财务幸福感最高的类型。",
        "advice": "可以适度学习多元投资，在可控风险下提升资产增值。",
    },
    "财富进取型": {
        "desc": "你把财富当作实现人生目标、获得社会认可与自由的重要途径，愿意主动学习理财、投资资产。你执行力强，愿意为财富目标付出行动。但需要留意：不要过度追逐收益，避免为赚钱承担过高风险。",
        "advice": "建立风险底线，做好应急储备，理性看待金钱的意义。",
    },
    "随性消费型": {
        "desc": "你不排斥金钱，但没有建立固定储蓄与财务规划习惯，容易冲动消费，很少主动打理资产。你更看重当下的生活体验，很少做长期财务安排。遇到突发支出容易产生财务压力。",
        "advice": "优先建立简单记账习惯，先设立小额应急存款，逐步培养预算意识。",
    },
    "焦虑保守型": {
        "desc": "你对财富没有很高的期待，不太愿意接触投资、理财，习惯回避财务相关的规划。面对金钱容易有不安、焦虑感，缺少储蓄习惯，遇到大额支出时财务压力会明显上升。",
        "advice": "从最简单的记账和应急金开始，慢慢提升金融知识，减少对财务问题的恐惧。",
    },
}
GROUP_LABELS = {
    "value": "金钱价值观",
    "attitude": "金钱态度",
    "behavior": "主动金融行为",
    "ai": "AI理财接纳度",
}
SECTION_LABELS = {
    "A": "金融素养",
    "B": "金钱观与行为",
    "C": "财务幸福感",
    "D": "个人背景",
}

if not ADMIN_USER or not ADMIN_PASSWORD:
    sys.exit("SURVEY_ADMIN_USER and SURVEY_ADMIN_PASSWORD must be set")

with QUESTIONS_FILE.open("r", encoding="utf-8") as f:
    QUESTIONS = json.load(f)

ALL_CODES = [q["code"] for section in ("A", "B", "C", "D") for q in QUESTIONS[section]]
REQUIRED_FIELDS = {"timestamp", "consent", *ALL_CODES}
ORDERED_FIELDS = ["timestamp", "consent", *ALL_CODES]


def normalize_text(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value))).casefold()


CORRECT_TEXT_SETS = {
    q["code"]: {normalize_text(text) for text in q["correct_texts"]}
    for q in QUESTIONS["A"]
}

_SESSIONS = {}
_SESSIONS_LOCK = threading.Lock()
_LOGIN_FAILURES = {}
_LOGIN_LOCK = threading.Lock()
LOGIN_FAILURE_LIMIT = 10
LOGIN_FAILURE_WINDOW = 600


def now_utc():
    return datetime.now(timezone.utc).replace(microsecond=0)


def db_connect():
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with closing(db_connect()) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token TEXT NOT NULL UNIQUE,
                received_at TEXT NOT NULL,
                payload TEXT NOT NULL,
                result_token TEXT
            )
            """
        )
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(submissions)").fetchall()}
        if "result_token" not in columns:
            conn.execute("ALTER TABLE submissions ADD COLUMN result_token TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_submissions_result_token "
            "ON submissions(result_token) WHERE result_token IS NOT NULL"
        )
        conn.commit()


def create_session():
    token = secrets.token_hex(32)
    with _SESSIONS_LOCK:
        now = time.time()
        expired = [key for key, session in _SESSIONS.items() if session["expires"] <= now]
        for key in expired:
            _SESSIONS.pop(key, None)
        _SESSIONS[token] = {
            "expires": now + SESSION_TTL,
            "csrf": secrets.token_hex(32),
        }
    return token


def get_session(token):
    if not token:
        return None
    with _SESSIONS_LOCK:
        session = _SESSIONS.get(token)
        if session is None:
            return None
        if session["expires"] <= time.time():
            _SESSIONS.pop(token, None)
            return None
        return dict(session)


def session_valid(token):
    return get_session(token) is not None


def destroy_session(token):
    if token:
        with _SESSIONS_LOCK:
            _SESSIONS.pop(token, None)


def login_blocked(ip):
    now = time.time()
    with _LOGIN_LOCK:
        recent = [stamp for stamp in _LOGIN_FAILURES.get(ip, []) if now - stamp < LOGIN_FAILURE_WINDOW]
        if recent:
            _LOGIN_FAILURES[ip] = recent
        else:
            _LOGIN_FAILURES.pop(ip, None)
        return len(recent) >= LOGIN_FAILURE_LIMIT


def record_login_failure(ip):
    now = time.time()
    with _LOGIN_LOCK:
        recent = [stamp for stamp in _LOGIN_FAILURES.get(ip, []) if now - stamp < LOGIN_FAILURE_WINDOW]
        recent.append(now)
        _LOGIN_FAILURES[ip] = recent


def clear_login_failures(ip):
    with _LOGIN_LOCK:
        _LOGIN_FAILURES.pop(ip, None)


def validate_submission(payload):
    if not isinstance(payload, dict):
        return None, "请求内容必须是 JSON 对象"
    token = payload.get("submission_token")
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        return None, "提交标识无效"
    missing = REQUIRED_FIELDS - set(payload)
    extra = set(payload) - REQUIRED_FIELDS - {"submission_token"}
    if missing or extra:
        return None, "测试字段不完整或包含未知字段"
    for key in ORDERED_FIELDS:
        value = payload[key]
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            return None, "测试字段格式无效"
        text = str(value)
        if not text or len(text) > MAX_FIELD_LENGTH:
            return None, "测试字段不能为空或过长"
    if str(payload["consent"]) != "Yes":
        return None, "缺少知情同意"
    for section in ("A", "B", "C", "D"):
        for q in QUESTIONS[section]:
            value = str(payload[q["code"]])
            if section in ("A", "D"):
                if value not in q["options"]:
                    return None, "选项答案无效"
            elif section == "B":
                if value not in {str(i) for i in range(q["min"], q["max"] + 1)}:
                    return None, "量表答案无效"
            else:
                allowed = {str(i) for i in range(q["min"], q["max"] + 1)}
                if q.get("na"):
                    allowed.add("N/A")
                if value not in allowed:
                    return None, "量表答案无效"
    return token, {key: str(payload[key]) for key in ORDERED_FIELDS}


def compute_result(payload):
    fin_lit = 0
    for q in QUESTIONS["A"]:
        if normalize_text(payload.get(q["code"], "")) in CORRECT_TEXT_SETS[q["code"]]:
            fin_lit += 1

    value = 0
    attitude = 0
    behavior = 0
    ai = 0
    for q in QUESTIONS["B"]:
        try:
            raw_score = int(str(payload.get(q["code"], "0")))
        except (TypeError, ValueError):
            raw_score = 0
        if q.get("reverse"):
            raw_score = 6 - raw_score
        group = q.get("group")
        if group == "value":
            value += raw_score
        elif group == "attitude":
            attitude += raw_score
        elif group == "behavior":
            behavior += raw_score
        elif group == "ai":
            ai += raw_score

    fwb = 0
    for q in QUESTIONS["C"]:
        raw = str(payload.get(q["code"], "")).strip()
        if raw == "N/A":
            continue
        try:
            fwb += int(raw)
        except ValueError:
            continue

    high_behavior = behavior >= 34
    high_value = value >= 16
    if high_behavior:
        personality = "财富进取型" if high_value else "稳健规划型"
    else:
        personality = "随性消费型" if high_value else "焦虑保守型"

    tag_ai = "AI理财爱好者" if ai >= 16 else "传统理财偏好者"
    if fin_lit >= 4:
        tag_finlit = "金融知识扎实"
    elif fin_lit == 3:
        tag_finlit = "金融知识中等"
    else:
        tag_finlit = "金融知识待提升"

    if fwb >= FWB_HIGH_MIN:
        fwb_comment = "财务幸福感良好"
    elif fwb >= FWB_MEDIUM_MIN:
        fwb_comment = "存在小幅财务压力"
    else:
        fwb_comment = "财务压力偏高"

    copy = PERSONALITY_COPY[personality]
    return {
        "scoreFinLit": fin_lit,
        "scoreMoneyValue": value,
        "scoreMoneyAttitude": attitude,
        "scoreFinancialBehavior": behavior,
        "scoreAIAcceptance": ai,
        "scoreFinancialWellbeing": fwb,
        "personality": personality,
        "tagAI": tag_ai,
        "tagFinLit": tag_finlit,
        "fwbComment": fwb_comment,
        "personalityDesc": copy["desc"],
        "personalityAdvice": copy["advice"],
    }


def build_analysis(records):
    results = [compute_result(record) for record in records]
    n = len(results)
    score_stats = []
    for code, label, scale_max in SCORE_DISPLAY:
        values = [float(result[code]) for result in results]
        score_stats.append({
            "key": code,
            "label": label,
            "scale_max": scale_max,
            "mean": round(statistics.mean(values), 2) if values else None,
            "sd": round(statistics.stdev(values), 2) if len(values) > 1 else None,
            "min": min(values) if values else None,
            "max": max(values) if values else None,
        })
    distributions = []
    for code, label, categories in TAG_CATEGORIES:
        items = []
        for category in categories:
            count = sum(1 for result in results if result.get(code) == category)
            items.append({
                "label": category,
                "count": count,
                "percent": round(count / n * 100, 1) if n else 0,
            })
        distributions.append({"key": code, "label": label, "items": items})
    return {
        "sample_size": n,
        "score_stats": score_stats,
        "distributions": distributions,
    }


def build_submission_detail(row):
    data = json.loads(row["payload"])
    result = result_from_row(row)
    answers = []
    for section in ("A", "B", "C", "D"):
        for q in QUESTIONS[section]:
            answers.append({
                "code": q["code"],
                "question": q["zh"],
                "answer": str(data.get(q["code"], "")),
            })
    return {
        "id": int(row["id"]),
        "submittedAt": format_local(row["received_at"], compact=True),
        "result": result,
        "scores": [
            {"key": code, "label": label, "scale_max": scale_max, "value": result[code]}
            for code, label, scale_max in SCORE_DISPLAY
        ],
        "answers": answers,
    }


def save_submission(token, clean_payload, result_token):
    received_at = now_utc().isoformat(timespec="seconds")
    with closing(db_connect()) as conn:
        try:
            cur = conn.execute(
                "INSERT INTO submissions (token, received_at, payload, result_token) VALUES (?, ?, ?, ?)",
                (token, received_at, json.dumps(clean_payload, ensure_ascii=False), result_token),
            )
            conn.commit()
            return int(cur.lastrowid), result_token
        except sqlite3.IntegrityError:
            conn.rollback()
            row = conn.execute(
                "SELECT id, result_token FROM submissions WHERE token = ?", (token,)
            ).fetchone()
            if row:
                existing_id = int(row["id"])
                existing_result_token = row["result_token"]
                if not existing_result_token:
                    conn.execute(
                        "UPDATE submissions SET result_token = ? WHERE id = ?",
                        (result_token, existing_id),
                    )
                    conn.commit()
                    existing_result_token = result_token
                return existing_id, existing_result_token
            raise


def fetch_submission_by_id(row_id):
    with closing(db_connect()) as conn:
        row = conn.execute(
            "SELECT id, received_at, payload FROM submissions WHERE id = ?", (row_id,)
        ).fetchone()
    return dict(row) if row else None


def fetch_submission_by_result_token(result_token):
    if not result_token or not RESULT_TOKEN_RE.fullmatch(result_token):
        return None
    with closing(db_connect()) as conn:
        row = conn.execute(
            "SELECT id, received_at, payload FROM submissions WHERE result_token = ?",
            (result_token,),
        ).fetchone()
    return dict(row) if row else None


def result_from_row(row):
    result = compute_result(json.loads(row["payload"]))
    result["id"] = int(row["id"])
    return result


def result_cookie_header(token, max_age=RESULT_COOKIE_TTL):
    cookie = f"{RESULT_COOKIE_NAME}={token}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax"
    if COOKIE_SECURE:
        cookie += "; Secure"
    return cookie


def format_local(value, compact=False):
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(LOCAL_TZ)
    except (TypeError, ValueError):
        return value or ""
    if compact:
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    return dt.isoformat(timespec="seconds")


def parse_selected_ids(query, allow_empty):
    raw_ids = parse_qs(query).get("id", [])
    ids = []
    seen = set()
    for raw in raw_ids[:2000]:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value > 0 and value not in seen:
            seen.add(value)
            ids.append(value)
    if raw_ids and not ids:
        return None, "所选记录编号无效"
    if not ids:
        if allow_empty:
            return None, None
        return None, "请先勾选至少一条记录"
    return ids, None


def fetch_submissions(ids):
    with closing(db_connect()) as conn:
        if ids is None:
            rows = conn.execute(
                "SELECT id, received_at, payload FROM submissions ORDER BY id ASC"
            ).fetchall()
        else:
            placeholders = ",".join("?" for _ in ids)
            rows = conn.execute(
                f"SELECT id, received_at, payload FROM submissions WHERE id IN ({placeholders}) ORDER BY id ASC",
                ids,
            ).fetchall()
    return [dict(row) for row in rows]


def csv_bytes(rows):
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerows(rows)
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def number_text(value, decimals=2):
    if value is None:
        return ""
    if decimals == 0:
        return str(int(value))
    text = f"{float(value):.{decimals}f}".rstrip("0").rstrip(".")
    return text or "0"


def statistics_row(code, title, group, kind, values):
    if not values:
        return [code, title, group, kind, "描述统计", "", "", "", 0, "", "", "", ""]
    mean = statistics.mean(values)
    sd = statistics.stdev(values) if len(values) > 1 else None
    return [
        code,
        title,
        group,
        kind,
        "描述统计",
        "",
        "",
        "",
        len(values),
        f"{mean:.2f}",
        "" if sd is None else f"{sd:.2f}",
        number_text(min(values)),
        number_text(max(values)),
    ]


def build_statistics(records):
    headers = [
        "题目编号",
        "题目",
        "分组",
        "题型",
        "统计项",
        "取值",
        "人数",
        "占比(%)",
        "有效样本数",
        "均值",
        "标准差(样本)",
        "最小值",
        "最大值",
    ]
    rows = [headers]
    n = len(records)
    derived = [compute_result(record) for record in records]
    rows.append(["样本", "-", "-", "-", "样本数", "", n, "", "", "", "", "", ""])

    for section in ("A", "B", "C", "D"):
        for q in QUESTIONS[section]:
            code = q["code"]
            values = [str(record.get(code, "")) for record in records]
            if q["type"] == "choice":
                group = SECTION_LABELS[section]
                for option in q["options"]:
                    count = sum(1 for value in values if value == option)
                    pct = count / n * 100 if n else 0
                    rows.append([
                        code,
                        q["zh"],
                        group,
                        "单选",
                        "选项分布",
                        option,
                        count,
                        f"{pct:.2f}",
                        "",
                        "",
                        "",
                        "",
                        "",
                    ])
                continue

            group = GROUP_LABELS.get(q.get("group"), SECTION_LABELS[section])
            kind = f"量表（{q['min']}–{q['max']}）"
            possible = [str(i) for i in range(q["min"], q["max"] + 1)]
            if q.get("na"):
                possible.append("N/A")
            for value in possible:
                count = sum(1 for item in values if item == value)
                pct = count / n * 100 if n else 0
                rows.append([
                    code,
                    q["zh"],
                    group,
                    kind,
                    "选项分布",
                    value,
                    count,
                    f"{pct:.2f}",
                    "",
                    "",
                    "",
                    "",
                    "",
                ])
            numeric = []
            for value in values:
                if value == "N/A":
                    continue
                try:
                    numeric.append(float(value))
                except ValueError:
                    continue
            rows.append(statistics_row(code, q["zh"], group, kind, numeric))

    for code, label in SCORE_FIELDS:
        numeric = []
        for result in derived:
            value = float(result.get(code, 0))
            if math.isfinite(value):
                numeric.append(value)
        rows.append(statistics_row(code, label, "得分汇总", "得分", numeric))

    for code, label, categories in TAG_CATEGORIES:
        for category in categories:
            count = sum(1 for result in derived if result.get(code) == category)
            pct = count / n * 100 if n else 0
            rows.append([
                code,
                label,
                "人格与标签",
                "类别",
                "选项分布",
                category,
                count,
                f"{pct:.2f}",
                "",
                "",
                "",
                "",
                "",
            ])
    return rows


def page_shell(title, content):
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  *{{box-sizing:border-box;}}
  body{{margin:0;background:#F5F7F4;color:#24372B;font-family:"Segoe UI","Microsoft YaHei","PingFang SC",-apple-system,BlinkMacSystemFont,Arial,sans-serif;line-height:1.6;}}
  main{{max-width:920px;margin:48px auto;padding:0 16px;}}
  .card{{background:#fff;border:1px solid #DDE6DE;border-radius:12px;padding:24px;}}
  h1{{font-size:1.35rem;margin:0 0 18px;}}
  .login{{max-width:380px;margin:10vh auto 0;}}
  label{{display:block;margin:14px 0 6px;font-weight:600;}}
  input[type=text],input[type=password]{{width:100%;padding:10px 12px;border:1px solid #C8D5CA;border-radius:8px;font:inherit;}}
  button{{font:inherit;font-weight:600;padding:9px 16px;border-radius:8px;border:1px solid transparent;background:#1F3D2B;color:#fff;cursor:pointer;}}
  button:hover{{background:#2F4A3C;}}
  button.light{{background:#fff;color:#1F3D2B;border-color:#C8D5CA;}}
  button.light:hover{{background:#EAF0EA;}}
  button.danger{{background:#B42318;color:#fff;border-color:#B42318;margin-left:auto;}}
  button.danger:hover{{background:#8F1D14;}}
  button:disabled{{opacity:.45;cursor:not-allowed;}}
  .error{{margin:12px 0 0;color:#B42318;}}
  .notice{{margin:0 0 14px;padding:9px 12px;border-radius:8px;background:#EAF4EC;color:#1F5D3A;}}
  .hint{{color:#627568;font-size:.9rem;margin:8px 0 16px;}}
  .top{{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:14px;}}
  .top h1{{margin:0;}}
  .scroll{{overflow-x:auto;}}
  table{{width:100%;border-collapse:collapse;}}
  th,td{{text-align:left;padding:10px 12px;border-bottom:1px solid #E4E9E0;white-space:nowrap;}}
  th{{font-size:.9rem;color:#526557;}}
  td.check,th.check{{width:72px;}}
  .select-all{{display:inline-flex;align-items:center;gap:6px;cursor:pointer;}}
  td.empty{{text-align:center;color:#627568;padding:22px;}}
  .actions{{display:flex;gap:10px;flex-wrap:wrap;margin-top:18px;}}
  .back{{display:inline-block;margin-top:14px;color:#2F7448;}}
</style>
</head>
<body>
<main>
{content}
</main>
</body>
</html>"""


def render_login(message=""):
    error = f'<p class="error">{html.escape(message)}</p>' if message else ""
    return page_shell(
        "人格测试后台登录",
        f"""<div class="card login">
  <h1>人格测试后台登录</h1>
  <form method="post" action="/admin/login">
    <label for="username">账号</label>
    <input id="username" name="username" type="text" autocomplete="username" required autofocus>
    <label for="password">密码</label>
    <input id="password" name="password" type="password" autocomplete="current-password" required>
    {error}
    <div class="actions"><button type="submit">登录</button></div>
  </form>
</div>""",
    )


ADMIN_CSS = """
@font-face{
  font-family:"SurveyDisplay";
  src:url("/assets/title-font.woff2") format("woff2");
  font-weight:700;
  font-style:normal;
  font-display:swap;
}
:root{--ink:#1F3D2B;--ink-soft:#2F4A3C;--accent:#3E8E5A;--mint:#A8D8B9;--line:#E0E8E1;--muted:#6B7F72;--warn:#B42318;}
*{box-sizing:border-box;}
[hidden]{display:none !important;}
html,body{margin:0;padding:0;}
body{background:#F3F7F3;color:#24372B;font-family:"Segoe UI","Microsoft YaHei","PingFang SC",-apple-system,BlinkMacSystemFont,Arial,sans-serif;line-height:1.6;-webkit-font-smoothing:antialiased;}
main{max-width:1120px;margin:38px auto;padding:0 18px 42px;}
h1{font-family:"SurveyDisplay","Noto Serif SC","STZhongsong","Songti SC",serif;font-size:1.5rem;font-weight:700;line-height:1.3;margin:0 0 14px;color:var(--ink);}
h2{font-size:1.25rem;line-height:1.3;margin:0;color:var(--ink);}
h3{font-size:1rem;line-height:1.4;margin:0;color:var(--ink);}
h4{font-size:.9rem;margin:0 0 10px;color:var(--ink);}
.card{background:#fff;border:1px solid var(--line);border-radius:18px;padding:26px;margin-bottom:22px;box-shadow:0 12px 32px rgba(31,61,43,.05);}
.eyebrow{font-size:.7rem;font-weight:800;letter-spacing:.16em;text-transform:uppercase;color:var(--muted);margin-bottom:5px;}
.top{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;margin-bottom:12px;}
.top h1{margin:0;}
button{font:inherit;font-weight:600;padding:9px 16px;border-radius:9px;border:1px solid transparent;background:var(--ink);color:#fff;cursor:pointer;transition:background .15s ease,border-color .15s ease,color .15s ease;}
button:hover{background:var(--ink-soft);}
button.light{background:#fff;color:var(--ink);border-color:#CAD8CD;}
button.light:hover{background:#F0F6F1;}
button.danger{background:var(--warn);border-color:var(--warn);color:#fff;margin-left:auto;}
button.danger:hover{background:#8F1D14;}
button:disabled{opacity:.45;cursor:not-allowed;}
button.view-btn{padding:5px 11px;border-radius:999px;background:#EAF4EC;border:1px solid #CDE3D3;color:#25623D;font-size:.8rem;font-weight:700;white-space:nowrap;}
button.view-btn:hover{background:#DCEFE1;color:#17402A;border-color:#BFDBC8;}
button:focus-visible{outline:3px solid rgba(62,142,90,.3);outline-offset:2px;}
.hint{color:var(--muted);font-size:.88rem;line-height:1.65;margin:6px 0 16px;}
.notice{margin:0 0 14px;padding:10px 14px;border-radius:10px;background:#EAF4EC;color:#1F5D3A;border:1px solid #D3E8D9;}
.scroll{overflow-x:auto;}
table{width:100%;border-collapse:collapse;}
.submission-table th,.submission-table td{text-align:left;padding:11px 12px;border-bottom:1px solid #E8EEE9;white-space:nowrap;}
.submission-table th{font-size:.8rem;font-weight:700;color:#607367;background:#FAFCFA;}
.submission-table td.check,.submission-table th.check{width:74px;}
.select-all{display:inline-flex;align-items:center;gap:6px;cursor:pointer;margin:0;font-weight:600;}
input[type=checkbox]{width:16px;height:16px;accent-color:var(--accent);cursor:pointer;vertical-align:middle;}
td.empty{text-align:center;color:var(--muted);padding:26px;}
.actions{display:flex;gap:10px;flex-wrap:wrap;margin-top:18px;}
.analysis-card{margin-bottom:0;}
.analysis-head{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;margin-bottom:4px;}
.analysis-head .hint{margin-bottom:0;}
.scope-badge{padding:6px 14px;border-radius:999px;background:#EAF4EC;border:1px solid #CDE3D3;color:#21613A;font-weight:700;font-size:.82rem;white-space:nowrap;}
.scope-badge.selected{background:#DFF1E4;border-color:#B6D9C2;}
.analysis-empty{border:1px dashed #CBD9CE;border-radius:12px;padding:30px 16px;text-align:center;color:var(--muted);background:#FAFCFA;margin-top:14px;font-size:.9rem;}
.kpi-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-top:16px;}
.kpi{border:1px solid #DAE8DD;border-radius:14px;padding:15px 16px;background:linear-gradient(135deg,#F8FCF8,#EDF6EF);min-width:0;}
.kpi .label{display:block;font-size:.78rem;font-weight:600;color:#607367;margin-bottom:4px;}
.kpi .value{display:block;font-size:1.55rem;font-weight:800;color:var(--ink);line-height:1.2;font-variant-numeric:tabular-nums;}
.kpi .value small{font-size:.78rem;font-weight:600;color:#7A9081;margin-left:2px;}
.kpi .sub{display:block;font-size:.74rem;color:#7A9081;margin-top:3px;}
.charts-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;margin-top:16px;}
.chart-card{border:1px solid #E0EAE2;border-radius:14px;padding:18px;background:#fff;min-width:0;}
.chart-card.wide{grid-column:1 / -1;}
.chart-head{display:flex;justify-content:space-between;align-items:baseline;gap:10px;margin-bottom:12px;}
.chart-note{font-size:.75rem;color:#7A9081;}
.donut-layout{display:flex;align-items:center;gap:20px;flex-wrap:wrap;}
.donut{width:140px;height:140px;border-radius:50%;flex:0 0 auto;position:relative;background:#EDF2EE;display:flex;align-items:center;justify-content:center;}
.donut::after{content:"";position:absolute;inset:22px;background:#fff;border-radius:50%;}
.donut-center{position:relative;z-index:1;text-align:center;line-height:1.15;}
.donut-center strong{display:block;font-size:1.4rem;color:var(--ink);font-variant-numeric:tabular-nums;}
.donut-center span{font-size:.7rem;color:#728779;}
.legend{display:grid;gap:8px;min-width:170px;flex:1;}
.legend-row{display:grid;grid-template-columns:12px 1fr auto;gap:8px;align-items:center;font-size:.84rem;color:#314B3B;}
.legend-dot{width:10px;height:10px;border-radius:3px;background:var(--dot,#A8D8B9);}
.legend-count{color:var(--muted);font-variant-numeric:tabular-nums;white-space:nowrap;}
.hbar-list{display:grid;gap:13px;}
.hbar-head{display:flex;justify-content:space-between;gap:10px;font-size:.86rem;margin-bottom:5px;color:#314B3B;}
.hbar-head strong{color:var(--ink);font-variant-numeric:tabular-nums;}
.hbar-head small{font-size:.72rem;color:#7A9081;font-weight:600;}
.hbar-track{height:10px;border-radius:999px;background:#EDF2EE;overflow:hidden;}
.hbar-fill{height:100%;border-radius:999px;background:linear-gradient(90deg,#A8D8B9,#3E8E5A);transition:width .35s ease;}
.tag-columns{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:22px;}
.tag-group{min-width:0;}
.tag-row{margin-bottom:11px;}
.tag-line{display:flex;justify-content:space-between;gap:10px;font-size:.84rem;margin-bottom:4px;color:#314B3B;}
.tag-line b{color:var(--muted);font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap;}
.tag-track{height:8px;border-radius:999px;background:#EDF2EE;overflow:hidden;}
.tag-fill{height:100%;border-radius:999px;background:var(--fill,#7FC79A);transition:width .35s ease;}
.table-card{margin-top:16px;border:1px solid #E0EAE2;border-radius:14px;padding:18px;}
.stats-table th,.stats-table td{padding:10px 8px;border-bottom:1px solid #EEF2EE;white-space:nowrap;}
.stats-table th{font-size:.78rem;background:transparent;color:#607367;font-weight:700;}
.stats-table td:first-child{font-weight:600;color:#314B3B;}
.num{text-align:right !important;font-variant-numeric:tabular-nums;}
.modal{position:fixed;inset:0;z-index:1000;padding:24px;background:rgba(20,38,27,.46);backdrop-filter:blur(3px);display:flex;align-items:center;justify-content:center;}
.modal-card{width:min(840px,100%);max-height:88vh;display:flex;flex-direction:column;background:#fff;border-radius:18px;box-shadow:0 24px 70px rgba(12,30,18,.3);overflow:hidden;}
.modal-head{display:flex;align-items:flex-start;justify-content:space-between;gap:14px;padding:22px 24px 14px;border-bottom:1px solid #E9EFEA;flex:0 0 auto;}
.modal-head h2{margin:0;}
.modal-close{padding:6px 12px;font-size:.82rem;}
.detail-body{padding:20px 24px 24px;overflow-y:auto;}
.detail-meta{font-size:.82rem;color:#7A9081;margin-bottom:12px;}
.detail-persona{padding:16px 18px;border-radius:12px;background:linear-gradient(135deg,#F3F8F2,#F9FCF8);border:1px solid #DCE9DF;font-weight:600;color:var(--ink);line-height:1.75;margin-bottom:12px;}
.detail-persona strong{color:var(--accent);font-size:1.15rem;}
.detail-persona .tag{display:inline-block;padding:2px 9px;border-radius:999px;background:#fff;border:1px solid #CFE2D4;font-size:.82rem;margin:0 2px;}
.detail-desc{margin:0;padding:14px 16px;border-radius:12px;background:#F1F6F0;border-left:4px solid var(--accent);font-size:.92rem;line-height:1.8;color:var(--ink-soft);}
.detail-advice{margin-top:10px;padding:12px 14px;border-radius:12px;background:#FBF4E4;border-left:4px solid #D9A441;font-size:.88rem;color:var(--ink-soft);}
.detail-fwb{margin-top:10px;padding:10px 14px;border-radius:10px;background:#FCFFFC;border:1px solid #DCE9DF;font-size:.88rem;color:var(--ink);}
.detail-fwb b{color:#5F7768;font-weight:600;}
.detail-scores{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:9px;margin-top:14px;}
.detail-score{padding:11px 12px;border-radius:10px;border:1px solid #E2EBE4;background:#FBFCFA;}
.detail-score span{display:block;font-size:.75rem;color:var(--muted);margin-bottom:2px;}
.detail-score strong{font-size:1.08rem;color:var(--ink);font-variant-numeric:tabular-nums;}
.detail-score em{font-style:normal;font-size:.72rem;color:#7A9081;font-weight:500;}
.answers-box{margin-top:16px;border-top:1px solid #E9EFEA;padding-top:14px;}
.answers-box summary{cursor:pointer;font-weight:700;color:var(--ink);font-size:.9rem;}
.answer-table{margin-top:10px;font-size:.82rem;}
.answer-table th,.answer-table td{white-space:normal;vertical-align:top;padding:8px;border-bottom:1px solid #EEF2EE;text-align:left;}
.answer-table th{background:transparent;color:#607367;}
.answer-table td:first-child{color:#7A9081;white-space:nowrap;width:48px;}
.answer-table td:last-child{color:var(--ink);font-weight:600;width:42%;}
body.modal-open{overflow:hidden;}
@media(max-width:820px){
  .charts-grid{grid-template-columns:1fr;}
  .chart-card.wide{grid-column:auto;}
  .kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr));}
  .tag-columns{grid-template-columns:1fr;}
  .analysis-head{flex-direction:column;}
  .top{align-items:flex-start;}
}
@media(max-width:560px){
  main{margin:20px auto;padding:0 12px 32px;}
  .card{padding:18px;}
  .actions button{flex:1 1 auto;}
  .detail-scores{grid-template-columns:repeat(2,minmax(0,1fr));}
  .modal{padding:10px;}
  .modal-head{padding:16px 16px 12px;}
  .detail-body{padding:16px;}
}
"""


def admin_page(content):
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>人格测试后台</title>
<link rel="preload" href="/assets/title-font.woff2" as="font" type="font/woff2" crossorigin>
<style>{ADMIN_CSS}</style>
</head>
<body>
<main>
{content}
</main>
</body>
</html>"""


ADMIN_SCRIPT = """<script>
(function () {
  const boxes = [...document.querySelectorAll('input[name="id"]')];
  const selectAll = document.getElementById('selectAll');
  if (selectAll) {
    const sync = () => {
      const checked = boxes.filter((box) => box.checked).length;
      selectAll.checked = checked > 0 && checked === boxes.length;
      selectAll.indeterminate = checked > 0 && checked < boxes.length;
    };
    selectAll.addEventListener('change', () => {
      boxes.forEach((box) => { box.checked = selectAll.checked; });
      sync();
    });
    boxes.forEach((box) => box.addEventListener('change', sync));
    sync();
  }
  const deleteButton = document.getElementById('btnDelete');
  const deleteForm = document.getElementById('deleteForm');
  if (deleteButton && deleteForm) {
    deleteButton.addEventListener('click', () => {
      const chosen = boxes.filter((box) => box.checked);
      if (!chosen.length) {
        alert('请先勾选至少一条记录。');
        return;
      }
      if (!window.confirm('确认删除选中的 ' + chosen.length + ' 条记录？此操作不可恢复。')) return;
      chosen.forEach((box) => {
        const input = document.createElement('input');
        input.type = 'hidden';
        input.name = 'id';
        input.value = box.value;
        deleteForm.appendChild(input);
      });
      deleteForm.submit();
    });
  }
})();
</script>"""


ADMIN_DASHBOARD_SCRIPT = """<script>
(function () {
  const boxes = [...document.querySelectorAll('input[name="id"]')];
  const selectAll = document.getElementById('selectAll');
  const analysisContent = document.getElementById('analysisContent');
  const analysisEmpty = document.getElementById('analysisEmpty');
  const analysisScope = document.getElementById('analysisScope');
  const analysisHint = document.getElementById('analysisHint');
  const kpiGrid = document.getElementById('kpiGrid');
  const scoreBars = document.getElementById('scoreBars');
  const tagBars = document.getElementById('tagBars');
  const dimensionRows = document.getElementById('dimensionRows');
  const modal = document.getElementById('detailModal');
  const modalCard = modal ? modal.querySelector('.modal-card') : null;
  const detailTitle = document.getElementById('detailTitle');
  const detailBody = document.getElementById('detailBody');
  const detailClose = document.getElementById('detailClose');
  const FALLBACK_COLORS = ['#3E8E5A', '#4E7FB5', '#D9972F', '#8A5BBF', '#D06B5B'];
  const DONUT_COLORS = {
    personality: {'财富进取型': '#2F8F5B', '稳健规划型': '#4E7FB5', '随性消费型': '#D9972F', '焦虑保守型': '#8A5BBF'},
    fwbComment: {'财务幸福感良好': '#3E8E5A', '存在小幅财务压力': '#E0AC45', '财务压力偏高': '#D06B5B'}
  };
  const TAG_COLORS = {
    'AI理财爱好者': '#3E8E5A', '传统理财偏好者': '#A8B7AE',
    '金融知识扎实': '#3E8E5A', '金融知识中等': '#E0AC45', '金融知识待提升': '#D06B5B'
  };
  let analysisSeq = 0;
  let analysisTimer = null;
  let lastFocus = null;

  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[ch]));
  }
  function fmt(value) {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return '—';
    return Number(value).toFixed(2);
  }
  function pct(value) {
    return Number(value || 0).toFixed(1) + '%';
  }
  function colorFor(label, index, palette) {
    if (palette && palette[label]) return palette[label];
    return FALLBACK_COLORS[index % FALLBACK_COLORS.length];
  }
  function getDist(data, key) {
    return data.analysis.distributions.find((item) => item.key === key);
  }
  function getItem(data, key, label) {
    const dist = getDist(data, key);
    return dist ? dist.items.find((item) => item.label === label) || {label, count: 0, percent: 0} : {label, count: 0, percent: 0};
  }

  function renderKpis(data) {
    const sample = data.sample_size;
    const fwbScore = data.analysis.score_stats.find((item) => item.key === 'scoreFinancialWellbeing');
    const good = getItem(data, 'fwbComment', '财务幸福感良好');
    const wealth = getItem(data, 'personality', '财富进取型');
    const average = fwbScore && fwbScore.mean !== null ? fmt(fwbScore.mean) : '—';
    kpiGrid.innerHTML = `
      <div class="kpi"><span class="label">当前样本</span><span class="value">${sample}<small>份</small></span><span class="sub">${data.scope === 'selected' ? '已选记录' : '全部提交'}</span></div>
      <div class="kpi"><span class="label">平均财务幸福感</span><span class="value">${average}<small>/ 90</small></span><span class="sub">样本均值</span></div>
      <div class="kpi"><span class="label">财务幸福感良好</span><span class="value">${pct(good.percent)}</span><span class="sub">${good.count} / ${sample} 人</span></div>
      <div class="kpi"><span class="label">财富进取型</span><span class="value">${pct(wealth.percent)}</span><span class="sub">${wealth.count} / ${sample} 人</span></div>
    `;
  }

  function renderDonut(donutId, legendId, dist, palette, centerLabel) {
    const donut = document.getElementById(donutId);
    const legend = document.getElementById(legendId);
    if (!donut || !legend || !dist) return;
    const total = dist.items.reduce((sum, item) => sum + item.count, 0);
    let accumulated = 0;
    const stops = [];
    dist.items.forEach((item, index) => {
      if (!item.count || !total) return;
      const start = accumulated / total * 100;
      accumulated += item.count;
      const end = accumulated / total * 100;
      stops.push(colorFor(item.label, index, palette) + ' ' + start.toFixed(3) + '% ' + end.toFixed(3) + '%');
    });
    donut.style.background = stops.length ? 'conic-gradient(' + stops.join(', ') + ')' : '#EDF2EE';
    donut.innerHTML = `<div class="donut-center"><strong>${total}</strong><span>${esc(centerLabel)}</span></div>`;
    donut.setAttribute('aria-label', dist.label + '：' + dist.items.map((item) => item.label + ' ' + item.count + ' 人').join('，'));
    legend.innerHTML = dist.items.map((item, index) => `
      <div class="legend-row"><span class="legend-dot" style="--dot:${colorFor(item.label, index, palette)}"></span><span>${esc(item.label)}</span><span class="legend-count">${item.count} 人 · ${pct(item.percent)}</span></div>
    `).join('');
  }

  function renderScoreBars(data) {
    scoreBars.innerHTML = data.analysis.score_stats.map((item) => {
      const width = item.mean === null ? 0 : Math.max(0, Math.min(100, item.mean / item.scale_max * 100));
      return `<div class="hbar-row"><div class="hbar-head"><span>${esc(item.label)}</span><strong>${fmt(item.mean)} <small>/ ${item.scale_max}</small></strong></div><div class="hbar-track"><div class="hbar-fill" style="width:${width}%"></div></div></div>`;
    }).join('');
  }

  function renderTags(data) {
    const keys = ['tagAI', 'tagFinLit'];
    tagBars.innerHTML = keys.map((key) => {
      const dist = getDist(data, key);
      if (!dist) return '';
      const rows = dist.items.map((item) => {
        const color = colorFor(item.label, 0, TAG_COLORS);
        const width = Math.max(0, Math.min(100, Number(item.percent || 0)));
        return `<div class="tag-row"><div class="tag-line"><span>${esc(item.label)}</span><b>${item.count} 人 · ${pct(item.percent)}</b></div><div class="tag-track"><div class="tag-fill" style="--fill:${color};width:${width}%"></div></div></div>`;
      }).join('');
      return `<div class="tag-group"><h4>${esc(dist.label)}</h4>${rows}</div>`;
    }).join('');
  }

  function renderDimensionRows(data) {
    dimensionRows.innerHTML = data.analysis.score_stats.map((item) => `
      <tr><td>${esc(item.label)}</td><td class="num">${item.scale_max}</td><td class="num">${fmt(item.mean)}</td><td class="num">${fmt(item.sd)}</td><td class="num">${item.min === null ? '—' : item.min}</td><td class="num">${item.max === null ? '—' : item.max}</td></tr>
    `).join('');
  }

  function renderAnalysis(data) {
    const sample = data.sample_size;
    const selected = data.scope === 'selected';
    analysisScope.textContent = selected ? '已选 ' + sample + ' 条' : '全部 ' + data.total_count + ' 条';
    analysisScope.classList.toggle('selected', selected);
    analysisHint.textContent = selected
      ? '当前统计：已选 ' + sample + ' 条样本（共 ' + data.total_count + ' 条提交）。取消勾选后切换为全部。'
      : '当前统计：全部 ' + data.total_count + ' 条提交。勾选任意记录后，下方图表会即时更新为所选样本。';
    if (!sample) {
      analysisContent.hidden = true;
      analysisEmpty.hidden = false;
      analysisEmpty.textContent = data.total_count ? '所选记录不存在或已被删除。' : '暂无提交数据。';
      return;
    }
    analysisContent.hidden = false;
    analysisEmpty.hidden = true;
    renderKpis(data);
    renderDonut('donutPersonality', 'legendPersonality', getDist(data, 'personality'), DONUT_COLORS.personality, '样本');
    renderDonut('donutFwb', 'legendFwb', getDist(data, 'fwbComment'), DONUT_COLORS.fwbComment, '样本');
    renderScoreBars(data);
    renderTags(data);
    renderDimensionRows(data);
  }

  async function refreshAnalysis() {
    const seq = ++analysisSeq;
    const ids = boxes.filter((box) => box.checked).map((box) => box.value);
    const query = ids.length ? '?' + ids.map((id) => 'id=' + encodeURIComponent(id)).join('&') : '';
    try {
      const response = await fetch('/admin/api/analysis' + query, {credentials: 'same-origin', cache: 'no-store'});
      if (response.status === 401) {
        window.location.reload();
        return;
      }
      const data = await response.json();
      if (seq !== analysisSeq) return;
      if (!response.ok || !data.ok) throw new Error(data.error || '统计加载失败');
      renderAnalysis(data);
    } catch (error) {
      if (seq !== analysisSeq) return;
      analysisContent.hidden = true;
      analysisEmpty.hidden = false;
      analysisEmpty.textContent = '统计数据加载失败，请刷新页面重试。';
      console.error('[后台统计]', error);
    }
  }

  function scheduleAnalysis() {
    clearTimeout(analysisTimer);
    analysisTimer = setTimeout(refreshAnalysis, 100);
  }

  function renderDetail(submission) {
    const result = submission.result;
    const scores = submission.scores.map((item) => `<div class="detail-score"><span>${esc(item.label)}</span><strong>${esc(item.value)} <em>/ ${item.scale_max}</em></strong></div>`).join('');
    const answers = submission.answers.map((item) => `<tr><td>${esc(item.code)}</td><td>${esc(item.question)}</td><td>${esc(item.answer)}</td></tr>`).join('');
    detailBody.innerHTML = `
      <div class="detail-meta">提交编号 #${submission.id} · ${esc(submission.submittedAt)}</div>
      <div class="detail-persona">你的金融人格：<strong>${esc(result.personality)}</strong> + <span class="tag">${esc(result.tagAI)}</span>，<span class="tag">${esc(result.tagFinLit)}</span></div>
      <p class="detail-desc">${esc(result.personalityDesc)}</p>
      <div class="detail-advice">💡建议：${esc(result.personalityAdvice)}</div>
      <div class="detail-fwb"><b>简短点评你的财务幸福感：</b>${esc(result.fwbComment)}。</div>
      <div class="detail-scores">${scores}</div>
      <details class="answers-box"><summary>查看原始作答（${submission.answers.length} 题）</summary><div class="scroll"><table class="answer-table"><thead><tr><th>题号</th><th>题目</th><th>作答</th></tr></thead><tbody>${answers}</tbody></table></div></details>
    `;
  }

  async function openDetail(id, trigger) {
    lastFocus = trigger || document.activeElement;
    detailTitle.textContent = '提交 #' + id;
    detailBody.innerHTML = '<div class="analysis-empty">正在读取结果…</div>';
    modal.hidden = false;
    document.body.classList.add('modal-open');
    detailClose.focus();
    try {
      const response = await fetch('/admin/api/submissions/' + encodeURIComponent(id), {credentials: 'same-origin', cache: 'no-store'});
      if (response.status === 401) {
        window.location.reload();
        return;
      }
      const data = await response.json();
      if (!response.ok || !data.ok) throw new Error(data.error || '加载失败');
      if (modal.hidden) return;
      renderDetail(data.submission);
    } catch (error) {
      if (modal.hidden) return;
      detailBody.innerHTML = '<div class="analysis-empty">无法读取这条结果：' + esc(error.message || '未知错误') + '</div>';
    }
  }

  function closeDetail() {
    if (!modal || modal.hidden) return;
    modal.hidden = true;
    document.body.classList.remove('modal-open');
    if (lastFocus && typeof lastFocus.focus === 'function') lastFocus.focus();
  }

  boxes.forEach((box) => box.addEventListener('change', scheduleAnalysis));
  if (selectAll) selectAll.addEventListener('change', scheduleAnalysis);
  document.addEventListener('click', (event) => {
    const viewButton = event.target.closest('[data-view-id]');
    if (viewButton) openDetail(viewButton.dataset.viewId, viewButton);
  });
  if (modal) {
    modal.addEventListener('click', (event) => {
      if (event.target === modal) closeDetail();
    });
    if (detailClose) detailClose.addEventListener('click', closeDetail);
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && !modal.hidden) closeDetail();
    });
  }
  refreshAnalysis();
})();
</script>"""


def render_admin(rows, csrf, notice=""):
    table_rows = []
    for row in rows:
        table_rows.append(
            f'<tr><td class="check"><input type="checkbox" name="id" value="{row["id"]}" aria-label="选择提交 {row["id"]}"></td>'
            f'<td>#{row["id"]}</td><td>{html.escape(format_local(row["received_at"], compact=True))}</td>'
            f'<td><button type="button" class="view-btn" data-view-id="{row["id"]}">查看结果</button></td></tr>'
        )
    if not table_rows:
        body = '<tr><td class="empty" colspan="4">暂无提交</td></tr>'
    else:
        body = "".join(table_rows)
    disabled = " disabled" if not rows else ""
    select_all_disabled = " disabled" if not rows else ""
    count = len(rows)
    notice_html = f'<p class="notice">{html.escape(notice)}</p>' if notice else ""
    content = f"""<div class="card">
  <div class="top">
    <div>
      <div class="eyebrow">FINANCIAL PERSONALITY TEST</div>
      <h1>人格测试后台</h1>
    </div>
    <form method="post" action="/admin/logout"><button class="light" type="submit">退出</button></form>
  </div>
  {notice_html}
  <p class="hint">共 {count} 条提交。勾选任意记录，下方统计会即时切换为所选样本；全选后可批量下载或删除。</p>
  <form id="listForm" method="get" action="/admin/">
    <div class="scroll">
      <table class="submission-table">
        <thead><tr><th class="check"><label class="select-all"><input type="checkbox" id="selectAll" aria-label="全选"{select_all_disabled}> 全选</label></th><th>编号</th><th>提交时间（UTC+8）</th><th>操作</th></tr></thead>
        <tbody>{body}</tbody>
      </table>
    </div>
    <p class="hint">单人数据和删除只作用于已勾选的记录；统计在未勾选时包含全部记录。</p>
    <div class="actions">
      <button type="submit" formaction="/admin/export/selected.csv"{disabled}>下载选中单人数据</button>
      <button class="light" type="submit" formaction="/admin/export/stats.csv"{disabled}>下载统计</button>
      <button class="danger" type="button" id="btnDelete"{disabled}>删除选中</button>
    </div>
  </form>
  <form id="deleteForm" method="post" action="/admin/delete" hidden>
    <input type="hidden" name="csrf" value="{html.escape(csrf)}">
  </form>
</div>
<section class="card analysis-card" aria-labelledby="analysisTitle">
  <div class="analysis-head">
    <div>
      <div class="eyebrow">数据分析</div>
      <h2 id="analysisTitle">实时统计</h2>
      <p class="hint" id="analysisHint">正在加载统计…</p>
    </div>
    <div class="scope-badge" id="analysisScope">全部数据</div>
  </div>
  <div id="analysisEmpty" class="analysis-empty">正在加载统计…</div>
  <div id="analysisContent" hidden>
    <div class="kpi-grid" id="kpiGrid"></div>
    <div class="charts-grid">
      <div class="chart-card">
        <div class="chart-head"><h3>主人格分布</h3><span class="chart-note">按人数</span></div>
        <div class="donut-layout"><div class="donut" id="donutPersonality" role="img"></div><div class="legend" id="legendPersonality"></div></div>
      </div>
      <div class="chart-card">
        <div class="chart-head"><h3>财务幸福感分布</h3><span class="chart-note">按点评等级</span></div>
        <div class="donut-layout"><div class="donut" id="donutFwb" role="img"></div><div class="legend" id="legendFwb"></div></div>
      </div>
      <div class="chart-card wide">
        <div class="chart-head"><h3>六项得分平均表现</h3><span class="chart-note">条形长度按各维度满分归一化</span></div>
        <div class="hbar-list" id="scoreBars"></div>
      </div>
      <div class="chart-card wide">
        <div class="chart-head"><h3>附加标签分布</h3><span class="chart-note">AI 理财接纳度 / 金融素养</span></div>
        <div class="tag-columns" id="tagBars"></div>
      </div>
    </div>
    <div class="table-card">
      <div class="chart-head"><h3>分维度统计</h3><span class="chart-note">标准差为样本标准差</span></div>
      <div class="scroll">
        <table class="stats-table">
          <thead><tr><th>维度</th><th class="num">满分</th><th class="num">均值</th><th class="num">标准差</th><th class="num">最小值</th><th class="num">最大值</th></tr></thead>
          <tbody id="dimensionRows"></tbody>
        </table>
      </div>
    </div>
  </div>
</section>
<div class="modal" id="detailModal" hidden>
  <div class="modal-card" role="dialog" aria-modal="true" aria-labelledby="detailTitle">
    <div class="modal-head">
      <div><div class="eyebrow">测试结果</div><h2 id="detailTitle">提交详情</h2></div>
      <button type="button" class="light modal-close" id="detailClose">关闭</button>
    </div>
    <div class="detail-body" id="detailBody"></div>
  </div>
</div>"""
    return admin_page(content) + ADMIN_SCRIPT + ADMIN_DASHBOARD_SCRIPT


class SurveyHandler(BaseHTTPRequestHandler):
    server_version = "Survey"
    sys_version = ""

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % args))

    def _send(self, status, body=b"", content_type="text/plain; charset=utf-8", headers=None, cache_control="no-store"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _send_html(self, status, content, headers=None):
        self._send(status, content.encode("utf-8"), "text/html; charset=utf-8", headers)

    def _send_json(self, status, obj, headers=None):
        self._send(
            status,
            json.dumps(obj, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
            headers,
        )

    def _message(self, status, title, message):
        self._send_html(
            status,
            page_shell(title, f'<div class="card"><h1>{html.escape(title)}</h1><p>{html.escape(message)}</p><a class="back" href="/admin/">返回后台</a></div>'),
        )

    def _redirect(self, location, status=303, headers=None):
        extra = {"Location": location}
        if headers:
            extra.update(headers)
        self._send(status, b"", headers=extra)

    def _cookie(self, name=COOKIE_NAME):
        raw = self.headers.get("Cookie", "")
        if not raw:
            return None
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except CookieError:
            return None
        morsel = jar.get(name)
        return morsel.value if morsel else None

    def _is_admin(self):
        return session_valid(self._cookie())

    def _result_row(self):
        return fetch_submission_by_result_token(self._cookie(RESULT_COOKIE_NAME))

    def _client_ip(self):
        return self.headers.get("X-Real-IP") or self.client_address[0]

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"ok": False, "error": "Content-Length 无效"})
            return None
        if length <= 0 or length > MAX_BODY:
            self._send_json(413 if length > MAX_BODY else 400, {"ok": False, "error": "请求体为空或过大"})
            return None
        return self.rfile.read(length)

    def do_GET(self):
        try:
            self._do_get()
        except Exception:
            traceback.print_exc()
            self._message(500, "服务错误", "服务器暂时无法处理请求，请稍后再试。")

    def do_HEAD(self):
        self.do_GET()

    def _do_get(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            try:
                body = INDEX_FILE.read_bytes()
            except OSError:
                traceback.print_exc()
                self._message(500, "服务错误", "测试页面暂时不可用，请稍后再试。")
                return
            self._send(200, body, "text/html; charset=utf-8")
            return
        if path == "/healthz":
            self._send_json(200, {"ok": True})
            return
        if path == "/favicon.ico":
            self._send(204)
            return
        if path == "/assets/title-font.woff2":
            try:
                font = TITLE_FONT_FILE.read_bytes()
            except OSError:
                self._send(404, b"Not Found")
                return
            self._send(
                200,
                font,
                "font/woff2",
                cache_control="public, max-age=31536000, immutable",
            )
            return
        if path == "/api/result":
            token = self._cookie(RESULT_COOKIE_NAME)
            row = self._result_row()
            if row is None:
                headers = {"Set-Cookie": result_cookie_header("", 0)} if token else None
                self._send_json(200, {"ok": True, "result": None}, headers=headers)
                return
            self._send_json(200, {"ok": True, "result": result_from_row(row)})
            return
        if path == "/admin/api/analysis":
            self._admin_analysis(parsed.query)
            return
        match = re.fullmatch(r"/admin/api/submissions/(\d+)", path)
        if match:
            self._admin_submission(int(match.group(1)))
            return
        if path in ("/admin", "/admin/login"):
            self._redirect("/admin/", 302)
            return
        if path == "/admin/":
            session = get_session(self._cookie())
            if session is None:
                self._send_html(200, render_login())
                return
            with closing(db_connect()) as conn:
                rows = [dict(row) for row in conn.execute(
                    "SELECT id, received_at FROM submissions ORDER BY id DESC"
                ).fetchall()]
            deleted_raw = parse_qs(parsed.query).get("deleted", [""])[0]
            deleted = int(deleted_raw) if deleted_raw.isdigit() and len(deleted_raw) <= 6 else 0
            notice = f"已删除 {deleted} 条提交。" if deleted > 0 else ""
            self._send_html(200, render_admin(rows, session["csrf"], notice))
            return
        if path in ("/admin/export/selected.csv", "/admin/export/stats.csv"):
            self._export(path, parsed.query)
            return
        self._send(404, b"Not Found")

    def do_POST(self):
        try:
            self._do_post()
        except Exception:
            traceback.print_exc()
            self._send_json(500, {"ok": False, "error": "服务器内部错误"})

    def _do_post(self):
        path = urlsplit(self.path).path
        if path == "/api/submit":
            self._submit()
        elif path == "/admin/login":
            self._login()
        elif path == "/admin/logout":
            self._logout()
        elif path == "/admin/delete":
            self._delete()
        else:
            self._send_json(404, {"ok": False, "error": "未找到接口"})

    def _submit(self):
        if not self.headers.get("Content-Type", "").lower().startswith("application/json"):
            self._send_json(415, {"ok": False, "error": "Content-Type 必须是 application/json"})
            return
        raw = self._read_body()
        if raw is None:
            return
        existing_row = self._result_row()
        if existing_row is not None:
            self._send_json(200, {
                "ok": True,
                "existing": True,
                "result": result_from_row(existing_row),
            })
            return
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": "JSON 格式无效"})
            return
        token, clean_or_error = validate_submission(payload)
        if token is None:
            self._send_json(400, {"ok": False, "error": clean_or_error})
            return
        clean = clean_or_error
        try:
            row_id, result_token = save_submission(token, clean, secrets.token_hex(32))
        except Exception:
            traceback.print_exc()
            self._send_json(500, {"ok": False, "error": "保存失败，请重试"})
            return
        saved_row = fetch_submission_by_id(row_id)
        if saved_row is None:
            self._send_json(500, {"ok": False, "error": "保存结果读取失败，请重试"})
            return
        self._send_json(
            200,
            {"ok": True, "existing": False, "result": result_from_row(saved_row)},
            {"Set-Cookie": result_cookie_header(result_token)},
        )

    def _admin_analysis(self, query):
        if not self._is_admin():
            self._send_json(401, {"ok": False, "error": "登录已过期，请刷新页面。"})
            return
        ids, error = parse_selected_ids(query, allow_empty=True)
        if error:
            self._send_json(400, {"ok": False, "error": error})
            return
        rows = fetch_submissions(ids)
        records = [json.loads(row["payload"]) for row in rows]
        with closing(db_connect()) as conn:
            total_count = conn.execute("SELECT COUNT(*) FROM submissions").fetchone()[0]
        analysis = build_analysis(records)
        self._send_json(200, {
            "ok": True,
            "scope": "selected" if ids is not None else "all",
            "selected_ids": ids or [],
            "sample_size": analysis["sample_size"],
            "total_count": int(total_count),
            "analysis": analysis,
        })

    def _admin_submission(self, row_id):
        if not self._is_admin():
            self._send_json(401, {"ok": False, "error": "登录已过期，请刷新页面。"})
            return
        row = fetch_submission_by_id(row_id)
        if row is None:
            self._send_json(404, {"ok": False, "error": "这条提交不存在或已被删除。"})
            return
        self._send_json(200, {"ok": True, "submission": build_submission_detail(row)})

    def _login(self):
        ip = self._client_ip()
        if login_blocked(ip):
            self._send_html(429, render_login("尝试次数过多，请 10 分钟后再试。"))
            return
        raw = self._read_body()
        if raw is None:
            return
        try:
            form = parse_qs(raw.decode("utf-8"), keep_blank_values=True)
        except UnicodeDecodeError:
            self._send_html(400, render_login("登录信息无效。"))
            return
        username = form.get("username", [""])[0]
        password = form.get("password", [""])[0]
        user_ok = hmac.compare_digest(username.encode("utf-8"), ADMIN_USER.encode("utf-8"))
        pass_ok = hmac.compare_digest(password.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8"))
        if not (user_ok and pass_ok):
            record_login_failure(ip)
            self._send_html(401, render_login("账号或密码错误。"))
            return
        clear_login_failures(ip)
        token = create_session()
        cookie = f"{COOKIE_NAME}={token}; Path=/admin; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Lax"
        if COOKIE_SECURE:
            cookie += "; Secure"
        self._redirect("/admin/", 303, {"Set-Cookie": cookie})

    def _logout(self):
        destroy_session(self._cookie())
        cookie = f"{COOKIE_NAME}=; Path=/admin; Max-Age=0; HttpOnly; SameSite=Lax"
        if COOKIE_SECURE:
            cookie += "; Secure"
        self._redirect("/admin/", 303, {"Set-Cookie": cookie})

    def _delete(self):
        session = get_session(self._cookie())
        if session is None:
            self._redirect("/admin/", 303)
            return
        raw = self._read_body()
        if raw is None:
            return
        try:
            body = raw.decode("utf-8")
        except UnicodeDecodeError:
            self._message(400, "无法删除", "删除请求格式无效。")
            return
        form = parse_qs(body, keep_blank_values=True)
        csrf = form.get("csrf", [""])[0]
        expected = session["csrf"]
        if not hmac.compare_digest(csrf.encode("utf-8"), expected.encode("utf-8")):
            self._message(403, "无法删除", "页面已过期，请刷新后台后重试。")
            return
        ids, error = parse_selected_ids(body, allow_empty=False)
        if error:
            self._message(400, "无法删除", error)
            return
        with closing(db_connect()) as conn:
            placeholders = ",".join("?" for _ in ids)
            cur = conn.execute(f"DELETE FROM submissions WHERE id IN ({placeholders})", ids)
            deleted = cur.rowcount
            conn.commit()
        self._redirect(f"/admin/?deleted={deleted}" if deleted > 0 else "/admin/", 303)

    def _export(self, path, query):
        if not self._is_admin():
            self._redirect("/admin/", 303)
            return
        is_stats = path.endswith("/stats.csv")
        ids, error = parse_selected_ids(query, allow_empty=is_stats)
        if error:
            self._message(400, "无法下载", error)
            return
        rows = fetch_submissions(ids)
        if not rows:
            self._message(400, "无法下载", "没有可下载的提交记录。")
            return
        records = []
        for row in rows:
            records.append((row, json.loads(row["payload"])))
        stamp = datetime.now(LOCAL_TZ).strftime("%Y%m%d_%H%M%S")
        if is_stats:
            content = csv_bytes(build_statistics([data for _, data in records]))
            filename = f"survey_statistics_{len(records)}_{stamp}.csv"
        else:
            headers = [
                "submission_id",
                "received_at",
                *ALL_CODES,
                *[key for key, _ in SCORE_FIELDS],
                *[code for code, _, _ in TAG_CATEGORIES],
            ]
            export_rows = [headers]
            for row, data in records:
                result = compute_result(data)
                export_rows.append([
                    row["id"],
                    format_local(row["received_at"]),
                    *[data.get(code, "") for code in ALL_CODES],
                    *[result.get(key, "") for key, _ in SCORE_FIELDS],
                    *[result.get(code, "") for code, _, _ in TAG_CATEGORIES],
                ])
            content = csv_bytes(export_rows)
            filename = f"survey_selected_{len(records)}_{stamp}.csv"
        self._send(
            200,
            content,
            "text/csv; charset=utf-8",
            {"Content-Disposition": f'attachment; filename="{filename}"'},
        )


class SurveyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    init_db()
    server = SurveyServer(("0.0.0.0", PORT), SurveyHandler)
    print(f"survey service listening on 0.0.0.0:{PORT}, db={DB_PATH}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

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
PERSONALITY_TYPES = ["财富进取型", "稳健规划型", "随性消费型", "焦虑保守型"]
TAG_CATEGORIES = [
    ("personality", "主人格", PERSONALITY_TYPES),
    ("tagAI", "AI理财标签", ["AI理财爱好者", "传统理财偏好者"]),
    ("tagFinLit", "金融素养标签", ["金融知识扎实", "金融知识中等", "金融知识待提升"]),
    ("fwbComment", "财务幸福感点评", ["财务幸福感良好", "存在小幅财务压力", "财务压力偏高"]),
]
FWB_HIGH_MIN = 60
FWB_MEDIUM_MIN = 30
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
        return None, "问卷字段不完整或包含未知字段"
    for key in ORDERED_FIELDS:
        value = payload[key]
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            return None, "问卷字段格式无效"
        text = str(value)
        if not text or len(text) > MAX_FIELD_LENGTH:
            return None, "问卷字段不能为空或过长"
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
        "问卷后台登录",
        f"""<div class="card login">
  <h1>问卷后台登录</h1>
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


def render_admin(rows, csrf, notice=""):
    table_rows = []
    for row in rows:
        table_rows.append(
            f'<tr><td class="check"><input type="checkbox" name="id" value="{row["id"]}" aria-label="选择提交 {row["id"]}"></td>'
            f'<td>{row["id"]}</td><td>{html.escape(format_local(row["received_at"], compact=True))}</td></tr>'
        )
    if not table_rows:
        body = '<tr><td class="empty" colspan="3">暂无提交</td></tr>'
    else:
        body = "".join(table_rows)
    disabled = " disabled" if not rows else ""
    select_all_disabled = " disabled" if not rows else ""
    count = len(rows)
    notice_html = f'<p class="notice">{html.escape(notice)}</p>' if notice else ""
    return page_shell(
        "问卷数据",
        f"""<div class="card">
  <div class="top">
    <h1>问卷提交</h1>
    <form method="post" action="/admin/logout"><button class="light" type="submit">退出</button></form>
  </div>
  {notice_html}
  <p class="hint">共 {count} 条提交。可勾选单条或全选，对所选记录下载或删除。</p>
  <form id="listForm" method="get" action="/admin/">
    <div class="scroll">
      <table>
        <thead><tr><th class="check"><label class="select-all"><input type="checkbox" id="selectAll" aria-label="全选"{select_all_disabled}> 全选</label></th><th>编号</th><th>提交时间（UTC+8）</th></tr></thead>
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
</div>""" + ADMIN_SCRIPT,
    )


class SurveyHandler(BaseHTTPRequestHandler):
    server_version = "Survey"
    sys_version = ""

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % args))

    def _send(self, status, body=b"", content_type="text/plain; charset=utf-8", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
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
                self._message(500, "服务错误", "问卷页面暂时不可用，请稍后再试。")
                return
            self._send(200, body, "text/html; charset=utf-8")
            return
        if path == "/healthz":
            self._send_json(200, {"ok": True})
            return
        if path == "/favicon.ico":
            self._send(204)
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

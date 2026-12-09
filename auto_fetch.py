#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
auto_fetch.py — 每天抓取竞赛公告来源，提取报名字段，按官方链接去重后写 competitions.json。

设计原则（与网页 mergeFeed 对齐，字段名一致）：
- 只收录有官方公告链接(url)的记录，无 url 不入库。
- 按 url 去重：已存在同一 url 时，只有 deadlineText / rules 变化才更新，并刷新 checkedAt。
- 字段从公告 HTML 正文用规则正则提取；正文在 PDF / 动态渲染 / 提取不到关键项 → verified=False（网页显示「待核实」）。
- 任何来源抓取失败：跳过该来源，绝不删除或覆盖已有记录（失败保留旧数据）。

注意：公告正文里的组队/专业等表述各家不同，正则只尽力摘录，拿不准一律留空并由
网页侧规则再判断，宁可标「待核实」也不编造。
"""

import re
import os
import json
import hashlib
import datetime as dt

try:
    import requests
    import yaml
except ImportError:
    raise SystemExit("需要依赖：pip install requests pyyaml （在 workflow 里由 setup 安装）")

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCES = os.path.join(HERE, "sources.yaml")
OUTPUT = os.path.join(HERE, "competitions.json")
TZ = dt.timezone(dt.timedelta(hours=8))  # 北京时间
UA = {"User-Agent": "Mozilla/5.0 (compatible; comp-monitor/1.0; +campus-competition)"}
TIMEOUT = 20


def now_iso():
    return dt.datetime.now(TZ).replace(microsecond=0).isoformat()


def load_existing():
    if os.path.exists(OUTPUT):
        try:
            with open(OUTPUT, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("records"), list):
                    return data["records"]
        except Exception:
            pass
    return []


def fetch_text(url):
    r = requests.get(url, headers=UA, timeout=TIMEOUT)
    r.raise_for_status()
    if "charset" not in r.headers.get("Content-Type", "").lower():
        r.encoding = r.apparent_encoding
    return r.text


def html_to_text(html):
    html = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?is)<[^>]+>", " ", html)
    return re.sub(r"[ \t\r\f\v]+", " ", html).strip()


DEADLINE_RE = re.compile(r"(报名[^。；\n]{0,20}截[止至][^。\n]{0,40}|截[止至]时间[^。\n]{0,40}|"
                         r"报名截止[^。\n]{0,40}|[^。\n]{0,12}截止[^。\n]{0,24}日[^。\n]{0,12})")
TEAM_RE = re.compile(r"(每队[^。\n]{0,30}|每支(?:队伍|队)[^。\n]{0,30}|[0-9１-９一二三四五六七八九十]{1,3}\s*[—\-~至到]\s*[0-9１-９一二三四五六七八九十]{1,3}\s*[人名][^。\n]{0,16}|"
                     r"个人(?:参赛|报名)[^。\n]{0,16}|团队(?:参赛|报名)[^。\n]{0,16})")
MAJOR_RE = re.compile(r"(专业不限|不限专业|面向[^。\n]{0,16}专业|相关专业[^。\n]{0,16}|[文理工经管法艺术]{0,4}类专业[^。\n]{0,12})")
SCOPE_RE = re.compile(r"(本校|全校|全国(普通高校|高校|大学生)?|限[^。\n]{0,10}(学校|院校)|联盟[^。\n]{0,12}(高校|会员))")
GRADED_RE = re.compile(r"(本科生?|专科生?|研究生|高职高专|全日制[^。\n]{0,10}在校)")
REG_METHOD_RE = re.compile(r"(官网注册|网络报名|线上报名|学校统一报名|教务[^。\n]{0,8}报名|以学校为单位|个人报名|团队报名|现场提交)")


def pick(patterns, text, limit=3):
    found, seen = [], set()
    for pat in patterns:
        for m in pat.finditer(text):
            s = m.group(0).strip()
            key = s[:20]
            if s and key not in seen:
                seen.add(key)
                found.append(s)
            if len(found) >= limit:
                return found
    return found


# —— 质量门槛：低于此长度的正文视为动态渲染/PDF壳/空壳页，整条不入库 ——
MIN_BODY_LEN = 200
# —— 有效原句标准：必须是成句的摘录（≥8字），排除"全国大学生""本科"这类零散词 ——
MIN_QUOTE_LEN = 8
MIN_QUOTES = 2


def is_real_quote(s):
    s = (s or "").strip()
    return len(s) >= MIN_QUOTE_LEN


def count_quotes(rules_bits):
    return sum(1 for x in rules_bits if is_real_quote(x))


def try_parse_datetime(deadline_text):
    """尽力把截止表述解析成 ISO 时刻；只有解析到完整年月日才返回，否则 None（避免编造）。"""
    if not deadline_text:
        return None
    seg = re.search(r"(20\d{2})\s*[年\-/\.]\s*(\d{1,2})\s*[月\-/\.]\s*(\d{1,2})\s*日?", deadline_text)
    if not seg:
        return None
    y, mo, d = seg.groups()
    hm = re.search(r"(\d{1,2})\s*[:：点时]\s*(\d{1,2})?\s*分?|(\d{1,2})\s*点", deadline_text)
    hour, minute = 0, 0
    if hm:
        h = hm.group(1) or hm.group(3)
        m = hm.group(2)
        hour = int(h) if h else 0
        minute = int(m) if m else 0
        if "24" == h:  # "24时"
            hour, minute = 23, 59
    try:
        return dt.datetime(int(y), int(mo), int(d), hour, minute, tzinfo=TZ).replace(microsecond=0).isoformat()
    except Exception:
        return None


def extract_record(src, html):
    text = html_to_text(html)
    # 正文过短 → 动态渲染/PDF壳/空壳页，整条不入库（宁缺毋滥）
    if len(text) < MIN_BODY_LEN:
        return None
    is_pdf_like = ("<embed" in html.lower() or ".pdf" in html.lower()) and len(text) < 400
    name = src.get("name") or ""
    if not name:
        t = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
        name = (t.group(1).strip() if t else "")[:60]
    dls = pick([DEADLINE_RE], text, 1)
    deadline_text = dls[0] if dls else "未识别到截止时间"
    rules_bits = []
    for label, pats in [
        ("组队/人数", [TEAM_RE]), ("专业", [MAJOR_RE]),
        ("学校范围", [SCOPE_RE]), ("学历年级", [GRADED_RE]), ("报名方式", [REG_METHOD_RE]),
    ]:
        for line in pick(pats, text, 2):
            if is_real_quote(line):  # 只保留成句摘录，丢弃零散关键词
                rules_bits.append(line)
    rules_bits = list(dict.fromkeys(rules_bits))
    # 有效原句不足 → 视为无法可靠提取，整条不入库
    if count_quotes(rules_bits) < MIN_QUOTES:
        return None
    rules = name + "\n" + "\n".join(rules_bits)
    verified = bool(dls) and not is_pdf_like
    return {
        "name": name, "edition": "", "organizer": src.get("organizer", ""),
        "deadlineText": deadline_text, "deadlineAt": try_parse_datetime(deadline_text),
        "url": src["url"], "checkedAt": now_iso(), "demo": False, "verified": verified,
        "quoteSource": ("自动抓取：" + src["url"]) if verified else ("正文疑似PDF/动态或关键项缺失，待核实：" + src["url"]),
        "rules": rules,
    }


def content_sig(rec):
    raw = (str(rec.get("deadlineText", "")) + "|" + str(rec.get("rules", ""))).encode("utf-8")
    return hashlib.md5(raw).hexdigest()


def merge_records(existing, new_recs):
    by_url = {r.get("url"): r for r in existing if r.get("url")}
    added = updated = unchanged = skipped = 0
    for nr in new_recs:
        if not nr or not nr.get("url") or not nr.get("name"):
            continue  # 提取失败 / 无官方链接 / 无名 → 不入库
        old = by_url.get(nr["url"])
        if not old:
            existing.append(nr); by_url[nr["url"]] = nr; added += 1
        elif old.get("verified"):
            skipped += 1  # 已有的是人工核实记录，绝不用自动抓取结果覆盖（无论新记录质量高低）
        elif content_sig(old) != content_sig(nr):
            # 仅当截止/规则变化才覆盖，并刷新核对日期
            nr["checkedAt"] = now_iso()
            existing[existing.index(old)] = nr; by_url[nr["url"]] = nr; updated += 1
        else:
            unchanged += 1
    return added, updated, unchanged, skipped


def main():
    with open(SOURCES, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    sources = cfg.get("sources", []) if isinstance(cfg, dict) else cfg
    existing = load_existing()
    new_recs, failed = [], []
    for src in sources:
        try:
            html = fetch_text(src["url"])
            rec = extract_record(src, html)
            if rec:
                new_recs.append(rec)
            else:
                failed.append("%s：正文过短或原句不足，未入库" % src.get("url"))
        except Exception as e:
            failed.append("%s：%s" % (src.get("url"), e))
    added, updated, unchanged, skipped = merge_records(existing, new_recs)
    out = {"generatedAt": now_iso(),
           "note": "GitHub Actions 自动抓取；提取不到/正文为PDF/来源冲突 → verified:false（待核实）；无官方链接不入库；抓取失败保留旧记录。",
           "records": existing}
    tmp = OUTPUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    os.replace(tmp, OUTPUT)  # 原子写入：成功才落盘，失败不动旧文件
    print("抓取完成：新增%d 更新%d 无变化%d 跳过保护%d 未入库/失败%d" % (added, updated, unchanged, skipped, len(failed)))
    for x in failed:
        print("  失败保留旧数据：", x)
    if added or updated:
        print("有变动，应提交回仓库。")
        return 0
    print("无变动。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

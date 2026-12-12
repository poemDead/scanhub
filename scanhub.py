#!/usr/bin/env python3
"""scanhub：家用打印机的扫描归档服务（作者家里是 Brother DCP-J528N + 一台 N100 迷你主机）。

- 网页（/）上点「扫描」→ scanimage（sane-airscan, eSCL）从平板扫一页 → 存成页面图。
- 每个文档 = 有序的页面；可改名、改日期、旋转、排序、合并、拆分、删页、删文档（进回收站，30 天后清掉）。
- 页面内容变了就重建 PDF：img2pdf + ocrmypdf，OCR 引擎是 PP-OCRv6（scanhub_ocr.py 插件，中日英一个模型）；
  只改了标题/日期时不重跑 OCR，只给归档文件改名。写到 archive/<年>/<日期> <标题>.pdf。
- 可选 AI 整理（配置了 Cloudflare Workers AI 才启用）：OCR 文字 → 标题/日期/分类/发件方/金额/截止日/摘要/标签，
  再生成向量做语义搜索。AI 不可用时只是少这些字段，归档照常。用户手改过的标题/日期，AI 不再覆盖。
- archive/ 是对外的归档目录：改动 60 秒后 rclone sync 到 Google Drive，每晚 03:30 再全量同步一次；
  删除/覆盖的旧文件进 Drive 上的「扫描件-已删除/<日期>/」。iCloud 那份由一台 Mac 每晚来拉（见 deploy/icloud-sync.sh）。
  每晚还把原始页面图和数据库快照同步到 Drive 的 SCANHUB_BACKUP，服务器盘坏了也能恢复编辑能力。
- /api/stream 是 SSE：扫描进度、文档变化、同步状态、操作日志实时推到所有打开的页面。

跑在 Docker 里（见 Dockerfile / compose.yaml）。没有登录：局域网直接访问，外网经 Cloudflare Tunnel + Access。
"""
import array
import datetime as dt
import hashlib
import json
import math
import os
import sys
import unicodedata
import queue
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import traceback
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import img2pdf
from PIL import Image

DATA = os.environ.get("SCANHUB_DATA", "/srv/scans")
STATIC = os.environ.get("SCANHUB_STATIC", os.path.join(os.path.dirname(os.path.abspath(__file__)), "static"))
PORT = int(os.environ.get("SCANHUB_PORT", "8110"))
DEVICE = os.environ.get("SCANHUB_DEVICE", "airscan:e0:Brother eSCL")
ESCL = os.environ.get("SCANHUB_ESCL", "")  # 例 http://192.168.1.10/eSCL
GDRIVE = os.environ.get("SCANHUB_GDRIVE", "")  # 例 gdrive:Scans；空 = 不同步
GDRIVE_TRASH = os.environ.get("SCANHUB_GDRIVE_TRASH", "")  # 例 gdrive:Scans-deleted
RCLONE_CONF = os.environ.get("SCANHUB_RCLONE_CONF", "/var/lib/scanhub/rclone.conf")
BACKUP = os.environ.get("SCANHUB_BACKUP", "")  # 例 gdrive:scanhub-backup；空 = 不备份
OCR_ENGINE = os.environ.get("SCANHUB_OCR", "rapidocr")  # rapidocr（PP-OCRv6）/ tesseract
CF_ACCOUNT = os.environ.get("CF_ACCOUNT_ID", "")
CF_TOKEN = os.environ.get("CF_AI_TOKEN", "")
AI_MODELS = [m for m in os.environ.get("SCANHUB_AI_MODELS", "@cf/google/gemma-4-26b-a4b-it,@cf/zai-org/glm-4.7-flash").split(",") if m]
EMBED_MODEL = os.environ.get("SCANHUB_EMBED_MODEL", "@cf/baai/bge-m3")
AI_ON = bool(CF_ACCOUNT and CF_TOKEN)
SEMANTIC_MIN = float(os.environ.get("SCANHUB_SEMANTIC_MIN", "0.5"))
TRASH_DAYS = 30
SYNC_DELAY = 60

PAGES = os.path.join(DATA, "pages")
THUMBS = os.path.join(DATA, "thumbs")
ARCHIVE = os.path.join(DATA, "archive")
TMP = os.path.join(DATA, "tmp")
for d in (PAGES, THUMBS, ARCHIVE, TMP):
    os.makedirs(d, exist_ok=True)

# ---------------------------------------------------------------- 数据库
DB_LOCK = threading.RLock()
DB = sqlite3.connect(os.path.join(DATA, "scanhub.sqlite"), check_same_thread=False, isolation_level=None)
DB.row_factory = sqlite3.Row
DB.executescript("""
pragma journal_mode=wal;
create table if not exists docs(
  id integer primary key autoincrement, title text not null, doc_date text not null, note text not null default '',
  created real not null, updated real not null, trashed_at real,
  state text not null default 'pending', error text, pdf text, ocr text not null default '', suggest text);
create table if not exists pages(
  id integer primary key autoincrement, doc_id integer not null, pos real not null, file text not null,
  rot integer not null default 0, w integer, h integer, created real not null);
create index if not exists pages_doc on pages(doc_id, pos);
create table if not exists log(id integer primary key, ts real not null, msg text not null, doc_id integer);
create table if not exists kv(k text primary key, v text);
""")
# 新增列（老库升级）：built_key = 上次生成 PDF 时的页面内容指纹；*_user = 用户手改过，AI 不覆盖；
# ai_* = AI 整理结果；fold = 搜索用的归一化全文（繁/简/日字形统一、去空白、NFKC）；vec = 语义向量
for col, typ in (("built_key", "text"), ("title_user", "integer default 0"), ("date_user", "integer default 0"),
                 ("category", "text"), ("issuer", "text"), ("amount", "text"), ("due_date", "text"), ("summary", "text"),
                 ("tags", "text"), ("ai_model", "text"), ("ai_at", "real"), ("ai_hash", "text"), ("ai_error", "text"),
                 ("fold", "text"), ("vec", "blob")):
    if col not in {r[1] for r in DB.execute("pragma table_info(docs)")}:
        DB.execute(f"alter table docs add column {col} {typ}")


def q(sql, *args):
    with DB_LOCK:
        return DB.execute(sql, args).fetchall()


def q1(sql, *args):
    r = q(sql, *args)
    return r[0] if r else None


def x(sql, *args):
    with DB_LOCK:
        return DB.execute(sql, args).lastrowid


def kv_get(k, default=None):
    r = q1("select v from kv where k=?", k)
    return json.loads(r["v"]) if r else default


def kv_set(k, v):
    x("insert into kv(k,v) values(?,?) on conflict(k) do update set v=excluded.v", k, json.dumps(v, ensure_ascii=False))


# ---------------------------------------------------------------- 实时推送
CLIENTS = set()
CLIENTS_LOCK = threading.Lock()


def broadcast(ev):
    data = json.dumps(ev, ensure_ascii=False)
    with CLIENTS_LOCK:
        for cq in list(CLIENTS):
            cq.put(data)


def log(msg, doc_id=None):
    ts = time.time()
    lid = x("insert into log(ts,msg,doc_id) values(?,?,?)", ts, msg, doc_id)
    print(f"[log] {msg}", flush=True)
    broadcast({"type": "log", "entry": {"id": lid, "ts": ts, "msg": msg, "doc_id": doc_id}})


def doc_json(doc_id, full=False):
    d = q1("select * from docs where id=?", doc_id)
    if not d:
        return None
    pages = q("select id,file,rot,w,h from pages where doc_id=? order by pos", doc_id)
    out = {k: d[k] for k in ("id", "title", "doc_date", "note", "created", "updated", "trashed_at", "state", "error", "pdf",
                             "category", "issuer", "amount", "due_date", "summary", "ai_model", "ai_at", "ai_error",
                             "title_user", "date_user")}
    out["tags"] = json.loads(d["tags"]) if d["tags"] else []
    out["ai_state"] = ai_state(d)
    out["pages"] = [{"id": p["id"], "thumb": f"/files/thumbs/{p['id']}.jpg?r={p['rot']}", "full": f"/files/pages/{p['file']}",
                     "rot": p["rot"], "w": p["w"], "h": p["h"]} for p in pages]
    out["snippet"] = (d["ocr"] or "")[:160]
    if full:
        out["ocr"] = d["ocr"]
    return out


def ai_state(d):
    if not AI_ON:
        return "off"
    if d["ai_error"]:
        return "error"
    if not d["ocr"]:
        return "wait"
    if d["ai_hash"] != text_hash(d["ocr"]):
        return "pending"
    return "done"


def push_doc(doc_id):
    j = doc_json(doc_id)
    broadcast({"type": "doc", "id": doc_id, "doc": j})


# ---------------------------------------------------------------- 页面图 / 缩略图
def make_thumb(page_id):
    p = q1("select file,rot from pages where id=?", page_id)
    im = Image.open(os.path.join(PAGES, p["file"]))
    im.draft("RGB", (600, 800))
    im = im.convert("RGB")
    if p["rot"]:
        im = im.rotate(-p["rot"], expand=True)
    im.thumbnail((480, 680))
    im.save(os.path.join(THUMBS, f"{page_id}.jpg"), quality=80)


# ---------------------------------------------------------------- PDF 构建（后台）
DIRTY = {}
DIRTY_LOCK = threading.Lock()
DIRTY_EV = threading.Event()


def mark_dirty(doc_id, delay=2.0):
    with DIRTY_LOCK:
        DIRTY[doc_id] = time.time() + delay
    x("update docs set state='pending', updated=? where id=?", time.time(), doc_id)
    DIRTY_EV.set()


def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", s).strip().strip(".")
    s = re.sub(r"\s+", " ", s)
    return s[:80] or "未命名"


def target_pdf(d):
    year = d["doc_date"][:4]
    base = f"{d['doc_date']} {safe_name(d['title'])}"
    rel = f"{year}/{base}.pdf"
    taken = {r["pdf"] for r in q("select pdf from docs where id<>? and pdf is not null and trashed_at is null", d["id"])}
    if rel in taken:
        rel = f"{year}/{base} ({d['id']}).pdf"
    return rel


def remove_archive(rel):
    if rel:
        p = os.path.join(ARCHIVE, rel)
        if os.path.exists(p):
            os.remove(p)
            schedule_sync()


CJK = r"[　-〿一-鿿＀-￯]"


def clean_ocr(t):
    t = re.sub(rf"(?<={CJK}) +(?={CJK})", "", t)
    t = re.sub(r"[ \t]+", " ", t)
    return re.sub(r"\n\s*\n+", "\n", t).strip()


def text_hash(t):
    return hashlib.sha1((t or "").encode()).hexdigest()[:16]


def content_key(pages):
    return hashlib.sha1(json.dumps([[p["file"], p["rot"]] for p in pages]).encode()).hexdigest()[:16]


# 搜索归一化：NFKC（全角→半角）+ 日文新字体/繁体 → 简体 + 去空白 + 小写。OpenCC 不在时退化成只做 NFKC。
try:
    import opencc
    _CC = [opencc.OpenCC("jp2t"), opencc.OpenCC("t2s")]
except Exception:  # noqa: BLE001
    _CC = []


def fold(s):
    s = unicodedata.normalize("NFKC", s or "")
    for c in _CC:
        s = c.convert(s)
    return re.sub(r"\s+", "", s).lower()


def refresh_fold(doc_id):
    d = q1("select title,note,ocr,summary,tags,issuer,category from docs where id=?", doc_id)
    if d:
        x("update docs set fold=? where id=?", fold(" ".join(str(d[k] or "") for k in d.keys())), doc_id)


def move_archive_name(doc_id):
    """只有标题/日期变了：PDF 内容不变，改个文件名。"""
    d = q1("select * from docs where id=?", doc_id)
    rel = target_pdf(d)
    if d["pdf"] and d["pdf"] != rel and os.path.exists(os.path.join(ARCHIVE, d["pdf"])):
        dest = os.path.join(ARCHIVE, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        os.replace(os.path.join(ARCHIVE, d["pdf"]), dest)
        x("update docs set pdf=? where id=?", rel, doc_id)
        schedule_sync()
    x("update docs set state='ready' where id=?", doc_id)
    push_doc(doc_id)


def ocr_cmd(raw, out, side):
    if OCR_ENGINE == "tesseract":
        return ["ocrmypdf", "-l", "chi_sim+jpn+eng", "--output-type", "pdf", "--optimize", "0", "--jobs", "2",
                "--quiet", "--sidecar", side, raw, out]
    return [sys.executable, "-m", "ocrmypdf", "--plugin", "scanhub_ocr", "-l", "jpn", "--pdf-renderer", "fpdf2",
            "--output-type", "pdf", "--optimize", "0", "--jobs", "2", "--quiet", "--sidecar", side, raw, out]


def build(doc_id):
    d = q1("select * from docs where id=?", doc_id)
    if not d:
        return
    pages = q("select * from pages where doc_id=? order by pos", doc_id)
    if d["trashed_at"] or not pages:
        remove_archive(d["pdf"])
        x("update docs set pdf=null, state='ready' where id=?", doc_id)
        push_doc(doc_id)
        return
    key = content_key(pages)
    if d["built_key"] == key and d["pdf"] and os.path.exists(os.path.join(ARCHIVE, d["pdf"])) and not d["error"]:
        return move_archive_name(doc_id)
    x("update docs set state='building', error=null where id=?", doc_id)
    push_doc(doc_id)
    work = os.path.join(TMP, f"build-{doc_id}-{time.time_ns()}")
    os.makedirs(work)
    err = None
    try:
        imgs = []
        for i, p in enumerate(pages):
            src = os.path.join(PAGES, p["file"])
            if p["rot"]:
                im = Image.open(src)
                dpi = im.info.get("dpi", (300, 300))
                out = os.path.join(work, f"{i:04d}.jpg")
                im.rotate(-p["rot"], expand=True).save(out, quality=92, dpi=dpi)
                imgs.append(out)
            else:
                imgs.append(src)
        raw = os.path.join(work, "raw.pdf")
        with open(raw, "wb") as f:
            f.write(img2pdf.convert(imgs))
        ocr_pdf = os.path.join(work, "ocr.pdf")
        side = os.path.join(work, "ocr.txt")
        env = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.abspath(__file__)))
        r = subprocess.run(ocr_cmd(raw, ocr_pdf, side), capture_output=True, text=True, timeout=1800, env=env)
        if r.returncode == 0:
            final, text = ocr_pdf, clean_ocr(open(side, encoding="utf-8", errors="replace").read())
        else:
            final, text, err = raw, "", "OCR 失败（PDF 已生成，没有文字层）：" + (r.stderr.strip().splitlines() or ["?"])[-1][:200]
        # 构建期间文档可能又被改了：以最新的标题/日期决定文件名
        d = q1("select * from docs where id=?", doc_id)
        if not d or d["trashed_at"]:
            return
        rel = target_pdf(d)
        dest = os.path.join(ARCHIVE, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copyfile(final, dest + ".part")
        os.replace(dest + ".part", dest)
        if d["pdf"] and d["pdf"] != rel:
            remove_archive(d["pdf"])
        x("update docs set pdf=?, ocr=?, state=?, error=?, built_key=? where id=?",
          rel, text, "error" if err else "ready", err, None if err else key, doc_id)
        refresh_fold(doc_id)
        schedule_sync()
        if text:
            AI_EV.set()
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        x("update docs set state='error', error=? where id=?", f"生成 PDF 失败：{e}"[:300], doc_id)
    finally:
        shutil.rmtree(work, ignore_errors=True)
        push_doc(doc_id)
    if err:
        log(f"「{d['title']}」{err}", doc_id)


def build_worker():
    while True:
        DIRTY_EV.wait(5)
        DIRTY_EV.clear()
        while True:
            now = time.time()
            with DIRTY_LOCK:
                due = [k for k, t in DIRTY.items() if t <= now]
                for k in due:
                    del DIRTY[k]
                pending = min(DIRTY.values(), default=None)
            if not due:
                break
            for doc_id in due:
                try:
                    build(doc_id)
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
        if pending:
            time.sleep(max(0.2, min(2, pending - time.time())))
            DIRTY_EV.set()


# ---------------------------------------------------------------- AI 整理（Cloudflare Workers AI，可选）
AI_EV = threading.Event()
CATEGORIES = ["住房", "税务", "财务", "健康", "保险", "证件签证", "车", "教育", "工作", "宠物", "其他"]
AI_SCHEMA = {"type": "object", "properties": {
    "title": {"type": "string"}, "doc_date": {"type": ["string", "null"]}, "category": {"type": "string", "enum": CATEGORIES},
    "issuer": {"type": ["string", "null"]}, "amount": {"type": ["string", "null"]}, "due_date": {"type": ["string", "null"]},
    "summary": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}}},
    "required": ["title", "doc_date", "category", "issuer", "amount", "due_date", "summary", "tags"]}
AI_PROMPT = (
    "你是家庭文件归档助手。输入是扫描件的 OCR 文字（可能有错字，中日英混合）。只输出 JSON。\n"
    "所有字段（title、summary、tags）一律用简体中文写，原文是日文也要翻译；只有专有名词（项目名、公司名、地名）可保留原文。\n"
    "title：12–30 字，写清发件方和事由，例如「XX市役所 新建房屋固定资产税评估调查通知（再寄送）」。\n"
    "doc_date：文件上写的发出/制作日期，YYYY-MM-DD；和历换算：令和N年 = 2018+N 年，平成N年 = 1988+N 年。找不到写 null。\n"
    "due_date：只有当文件要求我方在某日前做某事（缴费、提交、回复、预约、更新）时才填，YYYY-MM-DD；"
    "到账日、振込予定日、有效期、引渡日这类不需要我方行动的日期不算，写 null。\n"
    "amount：需要支付或涉及的主要金额，原样带币种和单位换算正确，如「JPY 12,300」「JPY 5,690万」；没有写 null。\n"
    "issuer：发件机构或公司。summary：一两句，写清这是什么、我方需要做什么或需要留意什么（例如保管到报税、找谁领取）。tags：3–6 个简体中文关键词。\n"
    "category 从这些里选：住房（房产、不动产登记、购房与住宅补助金、物业、水电燃气网、家电家居说明书与保修）、税务（各类税单、纳税通知、申报）、"
    "财务（银行、信用卡、贷款、账单收据、投资）、健康（医院、体检、药、病历）、保险、证件签证（护照、在留卡、签证、户籍、身份证明）、"
    "车（车检、车险、违章、充电设备）、教育（学校、保育园、培训）、工作（雇佣、工资单、公司文件）、宠物、其他。")


def cf_run(model, body, timeout=90):
    req = urllib.request.Request(f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/ai/run/{model}",
                                 data=json.dumps(body).encode(), headers={"Authorization": f"Bearer {CF_TOKEN}", "Content-Type": "application/json"})
    try:
        d = json.load(urllib.request.urlopen(req, timeout=timeout))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{model} HTTP {e.code}: {e.read().decode()[:200]}") from None
    r = d.get("result") or {}
    used = (r.get("usage") or {}).get("neurons") or 0
    if used:
        today = dt.date.today().isoformat()
        st = kv_get("ai_usage", {})
        st = st if st.get("day") == today else {"day": today, "neurons": 0, "calls": 0}
        st["neurons"] = round(st["neurons"] + used, 1)
        st["calls"] += 1
        kv_set("ai_usage", st)
    return r


def ai_extract(text):
    errs = []
    for model in AI_MODELS:
        try:
            r = cf_run(model, {"messages": [{"role": "system", "content": AI_PROMPT}, {"role": "user", "content": text[:8000]}],
                               "response_format": {"type": "json_schema", "json_schema": AI_SCHEMA},
                               "max_tokens": 900, "temperature": 0.1, "chat_template_kwargs": {"enable_thinking": False}})
            c = r["choices"][0]["message"]["content"] if "choices" in r else r.get("response")
            if isinstance(c, str):
                c = json.loads(c.strip().removeprefix("```json").removesuffix("```").strip())
            if not isinstance(c, dict) or not c.get("title"):
                raise RuntimeError(f"{model} 返回内容不对")
            return c, model
        except Exception as e:  # noqa: BLE001
            errs.append(str(e)[:160])
    raise RuntimeError("；".join(errs))


def ai_embed(text):
    r = cf_run(EMBED_MODEL, {"text": [text[:6000]]})
    data = r.get("data") or r.get("response")
    vec = data[0] if data and isinstance(data[0], list) else data
    n = math.sqrt(sum(v * v for v in vec)) or 1.0
    return array.array("f", [v / n for v in vec])


def valid_date(s):
    try:
        y = dt.date.fromisoformat(str(s))
        return 1950 <= y.year <= dt.date.today().year + 5
    except (TypeError, ValueError):
        return False


def ai_process(doc_id):
    d = q1("select * from docs where id=?", doc_id)
    if not d or d["trashed_at"] or not d["ocr"] or d["state"] in ("pending", "building"):
        return
    h = text_hash(d["ocr"])
    try:
        res, model = ai_extract(d["ocr"])
    except Exception as e:  # noqa: BLE001
        x("update docs set ai_error=?, ai_at=? where id=?", str(e)[:400], time.time(), doc_id)
        push_doc(doc_id)
        log(f"AI 整理「{d['title']}」失败：{str(e)[:120]}", doc_id)
        return
    d = q1("select * from docs where id=?", doc_id)  # 调用期间可能被改
    if not d or d["trashed_at"] or text_hash(d["ocr"]) != h:
        return
    cat = res.get("category") if res.get("category") in CATEGORIES else "其他"
    tags = [str(t)[:20] for t in (res.get("tags") or [])][:8]
    due = res.get("due_date") if valid_date(res.get("due_date")) else None
    x("update docs set category=?, issuer=?, amount=?, due_date=?, summary=?, tags=?, ai_model=?, ai_at=?, ai_hash=?, ai_error=null where id=?",
      cat, (res.get("issuer") or None), (res.get("amount") or None), due, (res.get("summary") or "")[:500],
      json.dumps(tags, ensure_ascii=False), model.split("/")[-1], time.time(), h, doc_id)
    changes, rename = [], False
    new_title = str(res.get("title") or "").strip()[:80]
    if new_title and not d["title_user"] and new_title != d["title"]:
        x("update docs set title=? where id=?", new_title, doc_id)
        changes.append(f"标题 →「{new_title}」")
        rename = True
    # 文件上找不到日期就回到扫描日期（不留上一次 AI 猜的）
    want = res["doc_date"] if valid_date(res.get("doc_date")) else dt.date.fromtimestamp(d["created"]).isoformat()
    if not d["date_user"] and want != d["doc_date"]:
        x("update docs set doc_date=? where id=?", want, doc_id)
        changes.append(f"日期 → {want}")
        rename = True
    try:
        t = f"{new_title}\n{res.get('summary') or ''}\n{' '.join(tags)}\n{res.get('issuer') or ''}\n{d['ocr'][:3000]}"
        x("update docs set vec=? where id=?", ai_embed(t).tobytes(), doc_id)
    except Exception as e:  # noqa: BLE001
        print(f"[ai] embed 失败 {doc_id}: {e}", flush=True)
    refresh_fold(doc_id)
    if rename:
        mark_dirty(doc_id, delay=0)
    extra = "，".join(v for v in (cat, f"截止 {due}" if due else "", res.get("amount") or "") if v)
    log(f"AI 整理：{'；'.join(changes) or '「' + d['title'] + '」'}（{extra}）", doc_id)
    push_doc(doc_id)


def ai_worker():
    while True:
        AI_EV.wait(1800)  # 平时等事件；半小时兜底扫一遍（重试失败的）
        AI_EV.clear()
        if not AI_ON:
            continue
        time.sleep(2)
        rows = q("select id, ocr, ai_hash, ai_error, ai_at from docs where trashed_at is null and ocr<>'' and state='ready'")
        for r in rows:
            if r["ai_hash"] == text_hash(r["ocr"]):
                continue
            if r["ai_error"] and r["ai_at"] and time.time() - r["ai_at"] < 1800:
                continue
            try:
                ai_process(r["id"])
            except Exception:  # noqa: BLE001
                traceback.print_exc()


def semantic_rank(query, ids):
    """返回 [(doc_id, score)]，按相似度降序。"""
    qv = ai_embed(query)
    out = []
    for r in q("select id, vec from docs where vec is not null and id in (%s)" % ",".join("?" * len(ids)), *ids) if ids else []:
        v = array.array("f")
        v.frombytes(r["vec"])
        if len(v) == len(qv):
            out.append((r["id"], sum(a * b for a, b in zip(qv, v))))
    return sorted(out, key=lambda t: -t[1])


# ---------------------------------------------------------------- 扫描
SCAN_LOCK = threading.Lock()
JOB = {"state": "idle"}  # idle / scanning / error


def set_job(**kw):
    JOB.clear()
    JOB.update(kw)
    broadcast({"type": "job", "job": dict(JOB)})


def new_doc(title=None):
    now = time.time()
    t = title or "扫描件 " + dt.datetime.now().strftime("%H%M")
    return x("insert into docs(title,doc_date,created,updated) values(?,?,?,?)", t, dt.date.today().isoformat(), now, now)


def add_page(target_doc, src, what):
    """把一张页面图（会被移走）加到文档末尾；target_doc 为空或已删就新建文档。返回文档 id。"""
    fname = f"{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 1000000:06d}.jpg"
    dest = os.path.join(PAGES, fname)
    with Image.open(src) as im:
        if im.format == "JPEG" and im.mode in ("RGB", "L"):
            w, h = im.size
            shutil.move(src, dest)
        else:
            im = im.convert("RGB")
            w, h = im.size
            im.save(dest, quality=90)
            os.remove(src)
    d = q1("select id,title from docs where id=? and trashed_at is null", target_doc) if target_doc else None
    doc_id = d["id"] if d else new_doc()
    pos = (q1("select max(pos) m from pages where doc_id=?", doc_id)["m"] or 0) + 1
    pid = x("insert into pages(doc_id,pos,file,w,h,created) values(?,?,?,?,?,?)", doc_id, pos, fname, w, h, time.time())
    make_thumb(pid)
    mark_dirty(doc_id, delay=1)
    title = q1("select title from docs where id=?", doc_id)["title"]
    n = q1("select count(*) n from pages where doc_id=?", doc_id)["n"]
    log(f"{what} →「{title}」第 {n} 页", doc_id)
    push_doc(doc_id)
    return doc_id


def import_images(paths):
    """命令行导入：python scanhub.py import a.jpg b.png …  所有图片按顺序合成一份新文档（不扫描，服务启动后照常 OCR/整理）。"""
    doc_id = None
    for p in paths:
        tmp = os.path.join(TMP, f"import-{time.time_ns()}{os.path.splitext(p)[1]}")
        shutil.copy(p, tmp)
        doc_id = add_page(doc_id, tmp, f"导入 {os.path.basename(p)}")
    print(f"导入完成：文档 {doc_id}，{len(paths)} 页", flush=True)


def run_scan(target_doc, mode, res, source="网页"):
    tmp = os.path.join(TMP, f"scan-{time.time_ns()}.jpg")
    try:
        set_job(state="scanning", progress=0, target=target_doc, started=time.time(), source=source)
        p = subprocess.Popen(["scanimage", "-d", DEVICE, "--resolution", str(res), "--mode", mode,
                              "-x", "210", "-y", "296.9", "--format=jpeg", "--progress", "-o", tmp],
                             stderr=subprocess.PIPE, stdout=subprocess.DEVNULL)
        buf, last, tail = b"", -1, []
        while True:
            ch = p.stderr.read(1)
            if not ch:
                break
            if ch in b"\r\n":
                line = buf.decode("utf-8", "replace").strip()
                buf = b""
                m = re.match(r"Progress:\s*([\d.]+)%", line)
                if m:
                    pct = int(float(m.group(1)))
                    if pct != last:
                        last = pct
                        JOB["progress"] = pct
                        broadcast({"type": "job", "job": dict(JOB)})
                elif line:
                    tail = (tail + [line])[-5:]
            else:
                buf += ch
        rc = p.wait()
        if rc != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) < 1000:
            raise RuntimeError("扫描失败：" + ("；".join(tail) or f"scanimage 退出码 {rc}"))
        doc_id = add_page(target_doc, tmp, f"扫描完成（{source}）")
        set_job(state="idle", last_doc=doc_id)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        log(str(e))
        set_job(state="error", error=str(e))
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
        SCAN_LOCK.release()


def start_scan(target_doc=None, color=True, res=300, source="网页"):
    if not SCAN_LOCK.acquire(blocking=False):
        return False
    threading.Thread(target=run_scan, args=(target_doc, "Color" if color else "Gray", res, source), daemon=True).start()
    return True


SCANNER = {"state": "unknown"}


def scanner_poller():
    while True:
        try:
            body = urllib.request.urlopen(ESCL + "/ScannerStatus", timeout=5).read().decode()
            m = re.search(r"<pwg:State>([^<]+)", body)
            st = {"Idle": "idle", "Processing": "busy", "Stopped": "stopped", "Testing": "busy"}.get(m.group(1) if m else "", "unknown")
        except Exception:  # noqa: BLE001
            st = "offline"
        if st != SCANNER["state"]:
            SCANNER["state"] = st
            SCANNER["since"] = time.time()
            broadcast({"type": "scanner", "scanner": dict(SCANNER)})
        time.sleep(4 if JOB.get("state") == "scanning" else 10)


# ---------------------------------------------------------------- 打印机面板按键
# Brother 的「扫描到电脑」：电脑用 SNMP 往打印机登记自己（DURATION 秒后过期，所以定时续），
# 用户在面板选「扫描 → 到文件 / 到图像 → scanhub」后，打印机发一个 UDP 包到 HOST 端口。
# 收到后我们照常用 eSCL 扫。到文件 = 新文档；到图像 = 接到 10 分钟内最近扫的那份（没有就新建）。
BUTTON_HOST = os.environ.get("SCANHUB_BUTTON_HOST", "")  # 本机局域网 IP；空 = 不启用面板按键
BUTTON_PORT = 54925
BUTTON_NAME = os.environ.get("SCANHUB_BUTTON_NAME", "scanhub")
PRINTER_IP = urllib.parse.urlparse(ESCL).hostname
BUTTON = {"registered": None, "error": None}


def button_register():
    while True:
        ok, err = True, None
        for appnum, func in ((1, "FILE"), (2, "IMAGE")):
            val = f'TYPE=BR;BUTTON=SCAN;USER="{BUTTON_NAME}";FUNC={func};HOST={BUTTON_HOST}:{BUTTON_PORT};APPNUM={appnum};DURATION=360;CC=1;'
            try:
                r = subprocess.run(["snmpset", "-v1", "-c", "internal", "-t", "3", "-r", "1", PRINTER_IP,
                                    "1.3.6.1.4.1.2435.2.3.9.2.11.1.1.0", "s", val], capture_output=True, text=True, timeout=20)
                if r.returncode != 0:
                    ok, err = False, (r.stderr.strip() or "snmpset 失败")[:200]
            except Exception as e:  # noqa: BLE001
                ok, err = False, str(e)
        if ok != bool(BUTTON["registered"]):
            print(f"[button] 登记{'成功' if ok else '失败：' + str(err)}", flush=True)
        BUTTON.update(registered=time.time() if ok else None, error=err)
        time.sleep(300 if ok else 60)


def wait_scanner_idle(limit=90):
    t0 = time.time()
    while time.time() - t0 < limit:
        try:
            body = urllib.request.urlopen(ESCL + "/ScannerStatus", timeout=5).read().decode()
            if "<pwg:State>Idle" in body:
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    return False


def button_listener():
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", BUTTON_PORT))
    last = 0.0
    while True:
        data, addr = s.recvfrom(4096)
        txt = data.decode("latin-1", "replace")
        print(f"[button] {addr[0]}: {txt!r}", flush=True)
        m = re.search(r"FUNC=(\w+)", txt)
        if addr[0] != PRINTER_IP or not m:
            continue
        if time.time() - last < 5:  # 打印机有时连发两次
            continue
        last = time.time()
        func = m.group(1).upper()
        target = None
        if func == "IMAGE":
            r = q1("select d.id from docs d join pages p on p.doc_id=d.id where d.trashed_at is null "
                   "group by d.id having max(p.created) > ? order by max(p.created) desc limit 1", time.time() - 600)
            target = r["id"] if r else None
        label = "面板·到图像，接到上一份" if target else "面板·到文件"
        log(f"收到打印机面板按键（{func}），开始扫描")

        def go(target=target, label=label):
            wait_scanner_idle()
            if not start_scan(target, color=True, res=300, source=label):
                log("面板按键：正在扫描别的，忽略这次")
        threading.Thread(target=go, daemon=True).start()


# ---------------------------------------------------------------- 同步到 Google Drive
SYNC_DUE = {"t": None}
SYNC_LOCK = threading.Lock()


def schedule_sync(delay=SYNC_DELAY):
    if GDRIVE:
        SYNC_DUE["t"] = time.time() + delay
        st = kv_get("sync_gdrive", {})
        st["due"] = SYNC_DUE["t"]
        kv_set("sync_gdrive", st)
        broadcast({"type": "sync", "sync": sync_status()})


def sync_status():
    return {"gdrive": kv_get("sync_gdrive", {}) if GDRIVE else None, "icloud": kv_get("sync_icloud", {}),
            "backup": kv_get("backup", {}) if BACKUP else None}


def prune_empty_dirs(root):
    for d, subs, files in os.walk(root, topdown=False):
        if d != root and not os.listdir(d):
            os.rmdir(d)


def run_gdrive_sync(reason):
    with SYNC_LOCK:
        st = kv_get("sync_gdrive", {})
        st.update(running=True, due=None)
        kv_set("sync_gdrive", st)
        broadcast({"type": "sync", "sync": sync_status()})
        cmd = ["rclone", "--config", RCLONE_CONF, "sync", ARCHIVE, GDRIVE, "--exclude", "*.part",
               "--stats-one-line", "-v", "--retries", "3"]
        if GDRIVE_TRASH:
            cmd += ["--backup-dir", f"{GDRIVE_TRASH}/{dt.date.today().isoformat()}"]
        t0 = time.time()
        prune_empty_dirs(ARCHIVE)
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
            ok = r.returncode == 0
            if ok:  # 改日期/改名后留下的空年份目录，Drive 上也清掉
                subprocess.run(["rclone", "--config", RCLONE_CONF, "rmdirs", GDRIVE, "--leave-root"], capture_output=True, timeout=600)
            out = r.stderr.strip().splitlines()
            def names(key):
                return [line.split("INFO  : ", 1)[1].split(": ", 1)[0].split("/")[-1] for line in out if "INFO  : " in line and key in line]
            up, gone = names(": Copied"), names("Moved into backup dir") + names(": Deleted")
            parts = []
            if up:
                parts.append(f"上传 {len(up)} 个（{'、'.join(up[:2])}{' 等' if len(up) > 2 else ''}）")
            if gone:
                parts.append(f"{len(gone)} 个旧文件移到「扫描件-已删除」")
            msg = "；".join(parts) or "无变化"
            if not ok:
                msg = (out or ["?"])[-1][:300]
        except Exception as e:  # noqa: BLE001
            ok, msg = False, str(e)
        st = {"running": False, "ok": ok, "ts": time.time(), "secs": round(time.time() - t0, 1), "msg": msg, "reason": reason, "due": SYNC_DUE["t"]}
        kv_set("sync_gdrive", st)
        broadcast({"type": "sync", "sync": sync_status()})
        if not ok or msg != "无变化":
            log(f"Google Drive 同步{'完成' if ok else '失败'}：{msg}")


def run_backup():
    """原始页面图 + 数据库快照 → Drive。归档 PDF 已经在 Drive/iCloud 各有一份，这里补的是"还能继续编辑"的那部分。"""
    snap_dir = os.path.join(DATA, "backup")
    os.makedirs(snap_dir, exist_ok=True)
    t0 = time.time()
    try:
        with DB_LOCK:
            dst = sqlite3.connect(os.path.join(snap_dir, "scanhub.sqlite.tmp"))
            DB.backup(dst)
            dst.close()
        os.replace(os.path.join(snap_dir, "scanhub.sqlite.tmp"), os.path.join(snap_dir, "scanhub.sqlite"))
        ok = True
        for sub in ("pages", "backup"):
            r = subprocess.run(["rclone", "--config", RCLONE_CONF, "sync", os.path.join(DATA, sub), f"{BACKUP}/{sub}",
                                "--exclude", "*.tmp", "--retries", "3"], capture_output=True, text=True, timeout=3600)
            ok = ok and r.returncode == 0
            if r.returncode:
                msg = (r.stderr.strip().splitlines() or ["?"])[-1][:200]
        msg = "完成" if ok else f"失败：{msg}"
    except Exception as e:  # noqa: BLE001
        ok, msg = False, f"失败：{e}"
    kv_set("backup", {"ok": ok, "ts": time.time(), "secs": round(time.time() - t0), "msg": msg})
    log(f"原始数据备份{msg}")


def maintenance():
    last_night = kv_get("last_nightly", "")
    last_purge = kv_get("last_purge", "")
    while True:
        time.sleep(5)
        now = dt.datetime.now()
        if GDRIVE and SYNC_DUE["t"] and time.time() >= SYNC_DUE["t"]:
            SYNC_DUE["t"] = None
            run_gdrive_sync("改动后")
        if GDRIVE and now.hour == 3 and now.minute >= 30 and last_night != now.date().isoformat():
            last_night = now.date().isoformat()
            kv_set("last_nightly", last_night)
            run_gdrive_sync("每晚")
            if BACKUP:
                run_backup()
        if last_purge != now.date().isoformat():
            last_purge = now.date().isoformat()
            kv_set("last_purge", last_purge)
            purge_trash(older_than=TRASH_DAYS * 86400)


def purge_doc(doc_id):
    for p in q("select id,file from pages where doc_id=?", doc_id):
        for f in (os.path.join(PAGES, p["file"]), os.path.join(THUMBS, f"{p['id']}.jpg")):
            if os.path.exists(f):
                os.remove(f)
    d = q1("select pdf from docs where id=?", doc_id)
    if d and d["pdf"]:
        remove_archive(d["pdf"])
    x("delete from pages where doc_id=?", doc_id)
    x("delete from docs where id=?", doc_id)
    broadcast({"type": "doc", "id": doc_id, "doc": None})


def purge_trash(older_than):
    rows = q("select id,title from docs where trashed_at is not null and trashed_at < ?", time.time() - older_than)
    for r in rows:
        purge_doc(r["id"])
    if rows:
        log(f"回收站清掉 {len(rows)} 份超过 {TRASH_DAYS} 天的文档")


# ---------------------------------------------------------------- 操作
class Bad(Exception):
    pass


def need_doc(doc_id, trashed=False):
    d = q1("select * from docs where id=?", int(doc_id))
    if not d or (bool(d["trashed_at"]) != trashed):
        raise Bad("文档不存在或状态不对")
    return d


def op_update(doc_id, body):
    d = need_doc(doc_id)
    sets, changes = {}, []
    if "title" in body:
        t = str(body["title"]).strip()[:120] or "未命名"
        if t != d["title"]:
            sets["title"], sets["title_user"] = t, 1
            changes.append(f"改名「{d['title']}」→「{t}」")
    if "doc_date" in body:
        v = str(body["doc_date"])
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            raise Bad("日期格式应为 YYYY-MM-DD")
        if v != d["doc_date"]:
            sets["doc_date"], sets["date_user"] = v, 1
            changes.append(f"日期 {d['doc_date']} → {v}")
    if "note" in body and str(body["note"]) != d["note"]:
        sets["note"] = str(body["note"])[:2000]
        changes.append("改了备注")
    if not sets:
        return
    with DB_LOCK:
        for k, v in sets.items():
            DB.execute(f"update docs set {k}=? where id=?", (v, d["id"]))
    refresh_fold(d["id"])
    if "title" in sets or "doc_date" in sets:
        mark_dirty(d["id"], delay=1)
    log("；".join(changes), d["id"])
    push_doc(d["id"])


def op_merge(ids):
    ids = [int(i) for i in ids]
    if len(ids) < 2 or len(set(ids)) != len(ids):
        raise Bad("至少选两份不同的文档")
    docs = [need_doc(i) for i in ids]
    target = docs[0]
    pos = q1("select max(pos) m from pages where doc_id=?", target["id"])["m"] or 0
    with DB_LOCK:
        for d in docs[1:]:
            for p in DB.execute("select id from pages where doc_id=? order by pos", (d["id"],)).fetchall():
                pos += 1
                DB.execute("update pages set doc_id=?, pos=? where id=?", (target["id"], pos, p["id"]))
    for d in docs[1:]:
        remove_archive(d["pdf"])
        x("delete from docs where id=?", d["id"])
        broadcast({"type": "doc", "id": d["id"], "doc": None})
    mark_dirty(target["id"], delay=1)
    log(f"合并 {len(docs)} 份 →「{target['title']}」（{'、'.join('「'+d['title']+'」' for d in docs[1:])} 并入）", target["id"])
    push_doc(target["id"])
    return target["id"]


def op_split(doc_id, page_id):
    d = need_doc(doc_id)
    pages = q("select id,pos from pages where doc_id=? order by pos", d["id"])
    idx = next((i for i, p in enumerate(pages) if p["id"] == int(page_id)), None)
    if idx is None or idx == 0:
        raise Bad("从第一页拆没有意义")
    now = time.time()
    nid = x("insert into docs(title,doc_date,note,created,updated) values(?,?,?,?,?)", d["title"] + "（拆分）", d["doc_date"], "", now, now)
    with DB_LOCK:
        for i, p in enumerate(pages[idx:]):
            DB.execute("update pages set doc_id=?, pos=? where id=?", (nid, i + 1, p["id"]))
    mark_dirty(d["id"], delay=1)
    mark_dirty(nid, delay=1)
    log(f"拆分「{d['title']}」：第 {idx+1} 页起成为新文档", nid)
    push_doc(d["id"])
    push_doc(nid)
    return nid


def op_reorder(doc_id, page_ids):
    d = need_doc(doc_id)
    cur = [p["id"] for p in q("select id from pages where doc_id=? order by pos", d["id"])]
    page_ids = [int(i) for i in page_ids]
    if sorted(cur) != sorted(page_ids):
        raise Bad("页面列表对不上，刷新后再试")
    if cur == page_ids:
        return
    with DB_LOCK:
        for i, pid in enumerate(page_ids):
            DB.execute("update pages set pos=? where id=?", (i + 1, pid))
    mark_dirty(d["id"])
    log(f"调整「{d['title']}」的页序", d["id"])
    push_doc(d["id"])


def op_rotate(page_id, deg):
    p = q1("select * from pages where id=?", int(page_id))
    if not p:
        raise Bad("页面不存在")
    d = need_doc(p["doc_id"])
    rot = (p["rot"] + int(deg)) % 360
    x("update pages set rot=? where id=?", rot, p["id"])
    make_thumb(p["id"])
    mark_dirty(d["id"])
    log(f"旋转「{d['title']}」的一页（{rot}°）", d["id"])
    push_doc(d["id"])


def op_delete_page(page_id):
    p = q1("select * from pages where id=?", int(page_id))
    if not p:
        raise Bad("页面不存在")
    d = need_doc(p["doc_id"])
    pages = [r["id"] for r in q("select id from pages where doc_id=? order by pos", d["id"])]
    if len(pages) == 1:
        return op_trash(d["id"])
    n = pages.index(p["id"]) + 1
    now = time.time()
    nid = x("insert into docs(title,doc_date,created,updated,trashed_at,state) values(?,?,?,?,?,'ready')",
            f"{d['title']} 删掉的第 {n} 页", d["doc_date"], now, now, now)
    x("update pages set doc_id=?, pos=1 where id=?", nid, p["id"])
    mark_dirty(d["id"])
    log(f"删掉「{d['title']}」第 {n} 页（在回收站里可恢复）", d["id"])
    push_doc(d["id"])
    push_doc(nid)


def op_trash(doc_id):
    d = need_doc(doc_id)
    x("update docs set trashed_at=?, updated=? where id=?", time.time(), time.time(), d["id"])
    mark_dirty(d["id"], delay=0)
    log(f"「{d['title']}」进回收站", d["id"])
    push_doc(d["id"])


def op_restore(doc_id):
    d = need_doc(doc_id, trashed=True)
    x("update docs set trashed_at=null where id=?", d["id"])
    mark_dirty(d["id"], delay=0)
    log(f"从回收站恢复「{d['title']}」", d["id"])
    push_doc(d["id"])


def op_purge(doc_id):
    d = need_doc(doc_id, trashed=True)
    purge_doc(d["id"])
    log(f"彻底删除「{d['title']}」")


def list_docs(trash=False, query="", category=""):
    """关键词匹配（归一化全文 LIKE）在前，按时间倒序；AI 可用时再补语义相近的（相似度够高的），标 match=semantic。"""
    base = "select id from docs where trashed_at is " + ("not null" if trash else "null")
    args = []
    if category:
        base += " and category=?"
        args.append(category)
    order = " order by " + ("trashed_at desc" if trash else "created desc")
    if not query:
        return [doc_json(r["id"]) for r in q(base + order + " limit 500", *args)]
    fq = fold(query)
    hits = [r["id"] for r in q(base + " and (fold like ? or doc_date like ?)" + order + " limit 300", *args, f"%{fq}%", f"%{query}%")]
    out = []
    for i in hits:
        j = doc_json(i)
        j["match"] = "keyword"
        out.append(j)
    if AI_ON and len(fq) >= 2 and not trash:
        try:
            pool = [r["id"] for r in q(base, *args)]
            for i, score in semantic_rank(query, pool)[:20]:
                if i not in hits and score >= SEMANTIC_MIN:
                    j = doc_json(i)
                    j["match"], j["score"] = "semantic", round(score, 3)
                    out.append(j)
        except Exception as e:  # noqa: BLE001
            print(f"[search] 语义搜索失败：{e}", flush=True)
    return out


def ai_status():
    if not AI_ON:
        return {"on": False}
    u = kv_get("ai_usage", {})
    return {"on": True, "model": AI_MODELS[0].split("/")[-1], "neurons_today": u.get("neurons", 0) if u.get("day") == dt.date.today().isoformat() else 0,
            "pending": sum(1 for r in q("select ocr, ai_hash from docs where trashed_at is null and ocr<>''") if r["ai_hash"] != text_hash(r["ocr"]))}


def category_counts():
    return {r["category"]: r["n"] for r in q("select category, count(*) n from docs where trashed_at is null and category is not null group by category order by n desc")}


# ---------------------------------------------------------------- HTTP
FILE_ROOTS = {"pages": PAGES, "thumbs": THUMBS, "archive": ARCHIVE}


class H(BaseHTTPRequestHandler):
    server_version = "scanhub"

    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def send_file(self, path, ctype=None, download_name=None):
        if not os.path.isfile(path):
            return self.send_json({"error": "not found"}, 404)
        ctype = ctype or {".jpg": "image/jpeg", ".pdf": "application/pdf", ".html": "text/html; charset=utf-8",
                          ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml"}.get(os.path.splitext(path)[1], "application/octet-stream")
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-cache" if ctype.startswith("text/html") else "max-age=60")
        if download_name:
            self.send_header("Content-Disposition", "inline; filename*=UTF-8''" + urllib.parse.quote(download_name))
        self.end_headers()
        with open(path, "rb") as f:
            shutil.copyfileobj(f, self.wfile)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path, qs = urllib.parse.unquote(u.path), urllib.parse.parse_qs(u.query)
        try:
            if path in ("/", "/index.html"):
                return self.send_file(os.path.join(STATIC, "index.html"))
            if path == "/api/stream":
                return self.stream()
            if path == "/api/state":
                return self.send_json({"scanner": SCANNER, "job": JOB, "sync": sync_status(), "button": BUTTON if BUTTON_HOST else None, "ai": ai_status(),
                                       "categories": category_counts(),
                                       "log": [dict(r) for r in q("select * from log order by id desc limit 80")]})
            if path == "/api/docs":
                return self.send_json(list_docs(trash=qs.get("trash", ["0"])[0] == "1", query=qs.get("q", [""])[0].strip(),
                                                  category=qs.get("cat", [""])[0]))
            m = re.fullmatch(r"/api/docs/(\d+)", path)
            if m:
                j = doc_json(int(m.group(1)), full=True)
                return self.send_json(j) if j else self.send_json({"error": "not found"}, 404)
            if path == "/api/health":
                return self.send_json({"ok": True, "scanner": SCANNER["state"], "job": JOB.get("state"),
                                       "docs": q1("select count(*) n from docs where trashed_at is null")["n"]})
            m = re.fullmatch(r"/files/(pages|thumbs|archive)/(.+)", path)
            if m:
                root = FILE_ROOTS[m.group(1)]
                full = os.path.realpath(os.path.join(root, m.group(2)))
                if not full.startswith(os.path.realpath(root) + os.sep):
                    return self.send_json({"error": "bad path"}, 400)
                return self.send_file(full, download_name=os.path.basename(full) if m.group(1) == "archive" else None)
            self.send_json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        cq = queue.Queue()
        with CLIENTS_LOCK:
            CLIENTS.add(cq)
        try:
            self.wfile.write(b"retry: 3000\n\n")
            self.wfile.flush()
            while True:
                try:
                    msg = cq.get(timeout=15)
                    self.wfile.write(f"data: {msg}\n\n".encode())
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with CLIENTS_LOCK:
                CLIENTS.discard(cq)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            b = self.body()
            if path == "/api/scan":
                target = int(b["doc_id"]) if b.get("doc_id") else None
                res = int(b.get("res", 300))
                if res not in (100, 200, 300, 600):
                    raise Bad("分辨率只能是 100/200/300/600")
                if not start_scan(target, color=b.get("color", True), res=res):
                    return self.send_json({"error": "正在扫描，等这一页扫完"}, 409)
                return self.send_json({"ok": True})
            if path == "/api/merge":
                return self.send_json({"ok": True, "id": op_merge(b["ids"])})
            if path == "/api/sync/gdrive":
                if not GDRIVE:
                    raise Bad("没配置 Google Drive")
                schedule_sync(delay=0)
                return self.send_json({"ok": True})
            if path == "/api/backup":
                if not BACKUP:
                    raise Bad("没配置备份")
                threading.Thread(target=run_backup, daemon=True).start()
                return self.send_json({"ok": True})
            if path == "/api/sync/icloud":  # Mac 每晚同步完回报
                kv_set("sync_icloud", {"ok": bool(b.get("ok")), "ts": time.time(), "msg": str(b.get("msg", ""))[:300]})
                broadcast({"type": "sync", "sync": sync_status()})
                if not b.get("ok") or b.get("msg") not in ("", "无变化"):
                    log(f"iCloud 同步{'完成' if b.get('ok') else '失败'}：{b.get('msg', '')}")
                return self.send_json({"ok": True})
            m = re.fullmatch(r"/api/docs/(\d+)/(update|split|reorder|trash|restore|purge|rebuild|enrich)", path)
            if m:
                doc_id, act = int(m.group(1)), m.group(2)
                r = None
                if act == "update":
                    op_update(doc_id, b)
                elif act == "split":
                    r = op_split(doc_id, b["page_id"])
                elif act == "reorder":
                    op_reorder(doc_id, b["page_ids"])
                elif act == "trash":
                    op_trash(doc_id)
                elif act == "restore":
                    op_restore(doc_id)
                elif act == "purge":
                    op_purge(doc_id)
                elif act == "rebuild":
                    need_doc(doc_id)
                    x("update docs set built_key=null where id=?", doc_id)
                    mark_dirty(doc_id, delay=0)
                    push_doc(doc_id)
                elif act == "enrich":
                    if not AI_ON:
                        raise Bad("没配置 AI")
                    need_doc(doc_id)
                    x("update docs set ai_hash=null, ai_error=null where id=?", doc_id)
                    push_doc(doc_id)
                    AI_EV.set()
                return self.send_json({"ok": True, "id": r})
            m = re.fullmatch(r"/api/pages/(\d+)/(rotate|delete)", path)
            if m:
                if m.group(2) == "rotate":
                    op_rotate(int(m.group(1)), int(b.get("deg", 90)))
                else:
                    op_delete_page(int(m.group(1)))
                return self.send_json({"ok": True})
            self.send_json({"error": "not found"}, 404)
        except Bad as e:
            self.send_json({"error": str(e)}, 400)
        except (KeyError, ValueError, TypeError) as e:
            self.send_json({"error": f"参数不对：{e}"}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self.send_json({"error": str(e)}, 500)


def main():
    # 上次没建完的、标成 pending/building 的，重启后重建
    for r in q("select id from docs where state in ('pending','building') or (pdf is null and trashed_at is null)"):
        mark_dirty(r["id"], delay=1)
    for f in os.listdir(TMP):
        shutil.rmtree(os.path.join(TMP, f), ignore_errors=True) if os.path.isdir(os.path.join(TMP, f)) else os.remove(os.path.join(TMP, f))
    AI_EV.set()
    for fn in (build_worker, scanner_poller, maintenance, ai_worker) + ((button_register, button_listener) if BUTTON_HOST else ()):
        threading.Thread(target=fn, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    srv.daemon_threads = True
    print(f"scanhub on :{PORT}, data={DATA}, gdrive={GDRIVE or '-'}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "import":
        import_images(sys.argv[2:])
    else:
        main()

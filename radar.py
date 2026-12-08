"""Local apartment radar. Currency units are integer KRW 10,000 (만원)."""
from __future__ import annotations

import argparse
import csv
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen
from xml.etree import ElementTree as ET
from contextlib import contextmanager

KST = timezone(timedelta(hours=9))
RTMS = "https://apis.data.go.kr/1613000/RTMSDataSvcAptTrade/getRTMSDataSvcAptTrade"
DEFAULT_DB = "radar.sqlite3"
SCHEMA = """
CREATE TABLE IF NOT EXISTS watch (
 id INTEGER PRIMARY KEY, name TEXT NOT NULL, lawd TEXT NOT NULL,
 dong TEXT NOT NULL, area INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1,
 UNIQUE(name,lawd,dong,area)
);
CREATE TABLE IF NOT EXISTS budget (id INTEGER PRIMARY KEY CHECK(id=1), total INTEGER, fees INTEGER);
CREATE TABLE IF NOT EXISTS listing (
 watch_id INTEGER REFERENCES watch(id), source TEXT, key TEXT, label TEXT NOT NULL,
 price INTEGER NOT NULL, seen TEXT NOT NULL, present INTEGER NOT NULL DEFAULT 1,
 PRIMARY KEY (watch_id,source,key)
);
CREATE TABLE IF NOT EXISTS quote (
 watch_id INTEGER REFERENCES watch(id), source TEXT, key TEXT, stamp TEXT, price INTEGER,
 PRIMARY KEY(watch_id,source,key,stamp)
);
CREATE TABLE IF NOT EXISTS batch (
 watch_id INTEGER REFERENCES watch(id), source TEXT, stamp TEXT, result TEXT, note TEXT,
 PRIMARY KEY(watch_id,source,stamp,result)
);
CREATE TABLE IF NOT EXISTS event (
 watch_id INTEGER REFERENCES watch(id), source TEXT, key TEXT, stamp TEXT, kind TEXT,
 old INTEGER, price INTEGER, cap INTEGER, PRIMARY KEY(watch_id,source,key,stamp,kind)
);
CREATE TABLE IF NOT EXISTS trade (
 watch_id INTEGER REFERENCES watch(id), month TEXT, day TEXT NOT NULL, price INTEGER NOT NULL,
 n INTEGER NOT NULL, PRIMARY KEY(watch_id,month,day,price)
);
"""

@contextmanager
def connect(path=DEFAULT_DB):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        with db:
            yield db
    finally:
        db.close()

def stamp(value=None):
    t = datetime.fromisoformat(value) if value else datetime.now(KST)
    if t.tzinfo is None or t.utcoffset() is None:
        raise ValueError("조회 시각에는 시간대가 필요합니다 (예: 2026-01-02T08:00:00+09:00).")
    return t.astimezone(timezone.utc).isoformat(timespec="microseconds")

def clean(s, limit=100):
    s = s.strip()
    if not s or len(s) > limit or any(ord(c) < 32 for c in s):
        raise ValueError("이름 또는 식별자가 비었거나 너무 깁니다.")
    return s

def amount(value, minimum=1, maximum=100_000_000):
    s = str(value).strip()
    if not re.fullmatch(r"[0-9]{1,9}", s) or not minimum <= int(s) <= maximum:
        raise ValueError("금액을 만원 단위 정수로 확인해 주세요.")
    return int(s)

def add_watch(db, name, lawd, dong, area):
    name, dong = clean(name, 80), clean(dong, 40)
    lawd = lawd.strip()
    if not re.fullmatch(r"[0-9]{5}", lawd):
        raise ValueError("법정동 코드 앞 5자리를 입력해 주세요.")
    area = amount(area, 1, 999)
    db.execute("""INSERT INTO watch(name,lawd,dong,area) VALUES(?,?,?,?)
      ON CONFLICT(name,lawd,dong,area) DO UPDATE SET active=1""", (name,lawd,dong,area))
    return db.execute("SELECT id FROM watch WHERE name=? AND lawd=? AND dong=? AND area=?",
                      (name,lawd,dong,area)).fetchone()[0]

def set_active(db, wid, active):
    if not db.execute("UPDATE watch SET active=? WHERE id=?", (int(active),wid)).rowcount:
        raise ValueError("관심 단지를 찾지 못했습니다.")

def save_budget(db, total, fees):
    total, fees = amount(total), amount(fees, 0)
    if fees >= total:
        raise ValueError("부대비용이 총예산보다 작아야 합니다.")
    db.execute("INSERT OR REPLACE INTO budget VALUES(1,?,?)", (total,fees))

def cap_value(db):
    b = db.execute("SELECT total,fees FROM budget WHERE id=1").fetchone()
    return b["total"]-b["fees"] if b else None

def ingest(db, wid, source, raw_rows, when=None, complete=False):
    """One watch + one source. Treat absence only in explicit complete snapshots."""
    when, source = stamp(when), clean(source, 40)
    rows = {}
    for row in raw_rows:
        key, label, price = clean(row["listing_id"]),clean(row["label"]),amount(row["price_manwon"])
        if key in rows:
            raise ValueError("같은 매물 ID가 중복됐습니다.")
        rows[key] = (label,price)
    # Serialize reads and writes for the diff, including concurrent local CLI runs.
    db.execute("BEGIN IMMEDIATE")
    w = db.execute("SELECT active FROM watch WHERE id=?", (wid,)).fetchone()
    if not w or not w[0]:
        raise ValueError("활성 관심 단지만 갱신할 수 있습니다.")
    last = db.execute("""SELECT MAX(stamp) FROM batch
        WHERE watch_id=? AND source=? AND result='ok'""", (wid,source)).fetchone()[0]
    if last and when <= last:
        return {"new":0,"drop":0,"budget":0,"missing":0,"ignored":True}
    old = {l["key"]:l for l in db.execute("SELECT * FROM listing WHERE watch_id=? AND source=?", (wid,source))}
    cap, counts = cap_value(db), {"new":0,"drop":0,"budget":0,"missing":0,"ignored":False}
    for key,(label,price) in rows.items():
        prev = old.get(key)
        old_price = prev["price"] if prev else None
        db.execute("""INSERT INTO listing VALUES(?,?,?,?,?,?,1)
            ON CONFLICT(watch_id,source,key) DO UPDATE SET label=excluded.label,
            price=excluded.price,seen=excluded.seen,present=1""", (wid,source,key,label,price,when))
        if old_price != price:
            db.execute("INSERT INTO quote VALUES(?,?,?,?,?)",(wid,source,key,when,price))
        kinds = ["new"] if prev is None else []
        if prev and price < old_price:
            kinds.append("drop")
        if cap is not None and price <= cap and (prev is None or old_price > cap):
            kinds.append("budget")
        for kind in kinds:
            db.execute("INSERT INTO event VALUES(?,?,?,?,?,?,?,?)",(wid,source,key,when,kind,old_price,price,cap))
            counts[kind] += 1
    if complete:
        for key in old.keys()-rows.keys():
            if old[key]["present"]:
                db.execute("UPDATE listing SET present=0 WHERE watch_id=? AND source=? AND key=?",(wid,source,key))
                counts["missing"] += 1
    summary = "신규 {new} · 인하 {drop} · 예산 진입 {budget} · 목록에서 미관측 {missing}".format(**counts)
    db.execute("INSERT INTO batch VALUES(?,?,?,?,?)",(wid,source,when,"ok",summary))
    return counts

def record_failure(db, wid, source, when=None):
    db.execute("INSERT OR IGNORE INTO batch VALUES(?,?,?,?,?)",
               (wid,clean(source,40),stamp(when),"error","조회 실패 · 마지막 정상 데이터 보존"))

def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = csv.DictReader(f)
        if not {"listing_id","label","price_manwon"}.issubset(rows.fieldnames or []):
            raise ValueError("CSV 헤더: listing_id,label,price_manwon")
        result = []
        for row in rows:
            if None in row or any(row[k] is None for k in ("listing_id","label","price_manwon")):
                raise ValueError("CSV 열이 맞지 않습니다.")
            result.append(row)
            if len(result) > 10_000:
                raise ValueError("한 단지의 CSV는 10,000행 이하만 지원합니다.")
        return result

def months(n, today=None):
    d = (today or datetime.now(KST).date()).replace(day=1)
    result = []
    for _ in range(n):
        result.append(d.strftime("%Y%m"))
        d = (d-timedelta(days=1)).replace(day=1)
    return result

def fetch_molit(lawd, month, key, request=urlopen):
    rows = []
    for page in range(1, 101):
        params = urlencode(dict(serviceKey=key,LAWD_CD=lawd,DEAL_YMD=month,pageNo=page,numOfRows=500))
        try:
            with request(RTMS+"?"+params,timeout=20) as response:
                data=response.read(12_000_001)
            if len(data)>12_000_000 or b"<!DOCTYPE" in data.upper():
                raise ValueError()
            root = ET.fromstring(data)
            if root.findtext("./header/resultCode") not in ("00","000","0000"):
                raise ValueError()
            items = root.findall("./body/items/item")
            total = int(root.findtext("./body/totalCount","-1"))
            rows.extend({field.tag:(field.text or "").strip() for field in item} for item in items)
            if total >= 0 and len(rows)==total:
                return rows
            if total < 0 or not items or len(rows)>total:
                break
        except (OSError,ET.ParseError,ValueError):
            break
    # Never show raw request exceptions: a URL may include the API key.
    raise RuntimeError("국토부 응답을 완전히 받지 못했습니다.")

def norm(s):
    return "".join(s.split()).casefold()

def matching_trades(rows, watch):
    selected = []
    for row in rows:
        if norm(row.get("aptNm","")) != norm(watch["name"]) or norm(row.get("umdNm","")) != norm(watch["dong"]):
            continue
        if row.get("cdealType") not in ("", None) or row.get("cdealDay") not in ("", None):
            continue
        try:
            if int(float(row["excluUseAr"])) != watch["area"]:
                continue
            day = date(int(row["dealYear"]),int(row["dealMonth"]),int(row["dealDay"])).isoformat()
            price = amount(row["dealAmount"].replace(",",""))
            selected.append((day,price,row.get("buildYear","")))
        except (KeyError,ValueError,OverflowError) as err:
            raise RuntimeError("일치 단지의 실거래 형식을 확인할 수 없습니다.") from err
    if len({y for _,_,y in selected if y})>1:
        raise RuntimeError("같은 동·이름의 서로 다른 단지 데이터가 섞여 갱신하지 않았습니다.")
    return Counter((d,p) for d,p,_ in selected)

def sync_trades(path, key, n=3, lookup=fetch_molit, today=None):
    if not key:
        raise ValueError("MOLIT_API_KEY 환경 변수에 발급받은 디코딩 키를 설정해 주세요.")
    if not 1 <= n <= 12:
        raise ValueError("조회 개월은 1~12만 가능해요.")
    cache, good, failures = {},0,0
    with connect(path) as db:
        watch = list(db.execute("SELECT * FROM watch WHERE active=1"))
    for w in watch:
        wid=w["id"]
        for month in months(n,today):
            tk=(w["lawd"],month)
            try:
                if tk not in cache:
                    cache[tk]=lookup(*tk,key)
                sample=matching_trades(cache[tk],w)
                with connect(path) as db:
                    # A watch can be paused while the public API call is pending.
                    if not db.execute("SELECT active FROM watch WHERE id=?",(wid,)).fetchone()[0]:
                        break
                    db.execute("DELETE FROM trade WHERE watch_id=? AND month=?",(wid,month))
                    db.executemany("INSERT INTO trade VALUES(?,?,?,?,?)",
                        ((wid,month,d,p,c) for (d,p),c in sample.items()))
                    db.execute("INSERT INTO batch VALUES(?,?,?,?,?)",
                               (wid,"국토부 실거래",stamp(),"ok",month+" · "+str(sum(sample.values()))+"건"))
                good+=1
            except (RuntimeError,OSError,ValueError):
                with connect(path) as db:
                    record_failure(db,wid,"국토부 실거래")
                failures+=1
    return good,failures

def load_demo(path):
    today = datetime.now(KST).date()
    day1, day2 = today-timedelta(days=2),today-timedelta(days=1)
    t1,t2=(d.isoformat()+"T08:00:00+09:00" for d in (day1,day2))
    with connect(path) as db:
        if db.execute("SELECT count(*) FROM watch").fetchone()[0]:
            raise ValueError("가상 데모는 빈 DB에서만 실행합니다. 다른 --db 경로를 지정하세요.")
        a=add_watch(db,"가상 단지 A","00000","가상동",84)
        b=add_watch(db,"가상 단지 B","00000","가상동",59)
        save_budget(db,190000,4000)
    rows=lambda price:[dict(listing_id="demo-a1",label="가상 매물 A1",price_manwon=str(price))]
    for wid,price,obs in [(a,190000,t1),(b,120000,t1),(a,186000,t2)]:
        with connect(path) as db:
            ingest(db,wid,"가상 데이터",rows(price),obs,complete=True)
    with connect(path) as db:
        record_failure(db,a,"가상 데이터",today.isoformat()+"T08:00:00+09:00")
        for d,price,n in [(day1-timedelta(days=1),181000,1),(day1,183000,2),(day2,185000,1)]:
            db.execute("INSERT INTO trade VALUES(?,?,?,?,?)",(a,d.strftime("%Y%m"),d.isoformat(),price,n))

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--db",default=os.environ.get("RADAR_DB",DEFAULT_DB))
    sub=p.add_subparsers(dest="op",required=True)
    sub.add_parser("demo")
    sync=sub.add_parser("sync-molit");sync.add_argument("--months",type=int,default=3)
    imp=sub.add_parser("import-csv");imp.add_argument("watch_id",type=int);imp.add_argument("csv",type=Path)
    imp.add_argument("--source",default="CSV");imp.add_argument("--observed-at")
    imp.add_argument("--complete",action="store_true",help="전체·정상 조회 완료를 확인한 스냅샷에만 사용")
    args=p.parse_args()
    try:
        if args.op=="demo":
            load_demo(args.db);print("가상 단지 2개와 가격 변경 기록을 만들었습니다.")
        elif args.op=="sync-molit":
            good,bad=sync_trades(args.db,os.environ.get("MOLIT_API_KEY","").strip(),args.months)
            print(f"갱신 {good}건 · 실패 {bad}건 (단지×월).")
            return 1 if bad else 0
        else:
            with connect(args.db) as db:
                print(ingest(db,args.watch_id,args.source,read_csv(args.csv),args.observed_at,args.complete))
    except (ValueError,OSError,KeyError,sqlite3.Error) as err:
        print(str(err),file=sys.stderr);return 1
    return 0

if __name__=="__main__":
    raise SystemExit(main())

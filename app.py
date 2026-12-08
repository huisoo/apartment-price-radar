"""Loopback-only web UI. No public hosting or telemetry."""
from __future__ import annotations
import argparse
import html
import os
import secrets
import sqlite3
import statistics
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

import radar

CSS = """
:root{--ink:#142334;--muted:#43576c;--bg:#edf3fa;--line:#d4dfec;--accent:#164aac;--soft:#e6efff;--green:#146444;--white:#fff;color-scheme:light}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px system-ui,sans-serif}
main{max-width:910px;margin:auto;padding:18px 14px 35px}header{padding:12px 4px}
h1,h2,h3,p{margin:.45em 0}h1{font-size:clamp(1.8rem,7vw,2.65rem);letter-spacing:-.05em}h2{font-size:1.18rem}h3{font-size:1rem}
p,small{color:var(--muted)}small{display:block;line-height:1.45}
.panel,.watch{border:1px solid var(--line);border-radius:16px;background:var(--white);padding:15px;margin:12px 0}
.eyebrow,.pill{color:var(--accent);font-weight:700;font-size:.82rem}.pill{background:var(--soft);padding:4px 8px;border-radius:8px;display:inline-block}
form.fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(132px,1fr));gap:8px;align-items:end;margin-top:12px}
label{display:grid;gap:3px;font-weight:700;font-size:.85rem}input,button{font:inherit;border-radius:8px;min-height:44px;padding:7px 9px}input{min-width:0;width:100%;border:1px solid #8fa2b7}button{background:var(--accent);color:white;border:1px solid var(--accent);font-weight:700;cursor:pointer}
.secondary{background:white;color:var(--accent);font-size:.84rem}.top{display:flex;align-items:start;justify-content:space-between;gap:10px}.value{color:var(--green);font-weight:750}
table{width:100%;border-collapse:collapse;font-size:.89rem;table-layout:fixed}th,td{text-align:left;padding:7px 4px;border-bottom:1px solid var(--line);overflow-wrap:anywhere;vertical-align:top}
details{margin-top:12px}summary{cursor:pointer;font-weight:650}ol{padding-left:20px}.msg{padding:8px;background:var(--soft);border-radius:8px}
button:focus-visible,input:focus-visible,summary:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
"""
EVENT_LABELS={"new":"신규 관측","drop":"호가 인하","budget":"예산 진입"}

def e(v):
    return html.escape(str(v),quote=True)
def money(v):
    if v is None: return "—"
    a,b=divmod(abs(v),10000)
    return ("−" if v<0 else "")+(f"{a:,}억" if a else "")+(" " if a and b else "")+(f"{b:,}만원" if b or not a else "")
def signed(v):
    return "+"+money(v) if v>0 else money(v)
def shown(s):
    return datetime.fromisoformat(s).astimezone(radar.KST).strftime("%m/%d %H:%M")

def card(db,w,token,budget):
    wid=w["id"]
    listings=list(db.execute("SELECT * FROM listing WHERE watch_id=? ORDER BY present DESC,price DESC",(wid,)))
    cutoff=(datetime.now(radar.KST).date()-timedelta(days=183)).isoformat()
    sample=list(db.execute("SELECT * FROM trade WHERE watch_id=? AND day>=? ORDER BY day DESC",(wid,cutoff)))
    prices=[t["price"] for t in sample for _ in range(t["n"])]
    median=round(statistics.median(prices)) if prices else None
    compare=median if len(prices)>=3 else None
    signal=f"최근 약 6개월 실거래 중앙값 {money(median)} · {len(prices)}건" if compare is not None else f"최근 약 6개월 실거래 {len(prices)}건 · 비교 기준 3건 미만"
    active=bool(w["active"])
    act="중단" if active else "다시 추적"
    f=f'''<form method="post" action="/watch"><input type="hidden" name="csrf" value="{e(token)}"><input type="hidden" name="id" value="{wid}"><input type="hidden" name="active" value="{int(not active)}"><button class="secondary">{act}</button></form>'''
    batches=list(db.execute("SELECT * FROM batch WHERE watch_id=? ORDER BY stamp DESC LIMIT 6",(wid,)))
    batchline=("".join(f'<li>{e(shown(b["stamp"]))} · {e(b["source"])} · {e(b["note"])}</li>' for b in batches)
               or "<li>아직 갱신 기록 없음</li>")
    alerts=list(db.execute("""SELECT event.*, listing.label FROM event LEFT JOIN listing
        USING(watch_id,source,key) WHERE watch_id=? AND kind IN ('drop','budget','new')
        ORDER BY stamp DESC, CASE kind WHEN 'budget' THEN 0 WHEN 'drop' THEN 1 ELSE 2 END LIMIT 8""",(wid,)))
    lines=[]
    for l in listings:
        price=l["price"]
        fit=("예산 미설정" if budget is None else
             ("예산 안 · 여유 "+money(budget-price)) if price<=budget else ("예산 초과 "+money(price-budget)))
        benchmark="비교 표본 부족" if compare is None else "실거래 중앙값 대비 "+signed(price-compare)
        state="최종 관측 "+shown(l["seen"]) if l["present"] else "최근 전체 조회 미관측 · 매각 여부 미확인"
        lines.append(f'<tr><td>{e(l["label"])}<small>{e(l["source"])} · {e(state)}</small></td>'
                     f'<td><b>{money(price)}</b><small>{e(benchmark)}</small></td><td>{e(fit)}</td></tr>')
    table=("".join(lines) or '<tr><td colspan="3">아직 기록된 호가가 없어요.</td></tr>')
    notices="".join(f'<li>{e(shown(a["stamp"]))} · {e(EVENT_LABELS[a["kind"]])} · '
                    f'{e(a["label"] or a["key"])} · {money(a["old"])} → {money(a["price"])}</li>' for a in alerts)
    trades="".join(f'<li>{e(t["day"])} · {money(t["price"])} ({t["n"]}건)</li>' for t in sample[:12])
    manual=f'''<details><summary>호가 직접 기록</summary>
      <form class="fields" method="post" action="/manual"><input type="hidden" name="csrf" value="{e(token)}">
      <input type="hidden" name="id" value="{wid}">
      <label>나만의 매물 ID<input name="key" required maxlength="100" placeholder="같은 매물은 같은 ID"></label>
      <label>표시 이름<input name="label" required maxlength="100" placeholder="예: 관심 매물 1"></label>
      <label>호가(만원)<input name="price" type="number" min="1" required></label><button>호가 저장</button>
      </form></details>''' if active else ""
    return f'''<article class="watch"><div class="top"><div>
      <span class="pill">{"추적 중" if active else "중단됨"}</span><h3>{e(w["name"])} · {w["area"]}㎡대 <small>{e(w["dong"])} · 단지 ID {wid}</small></h3></div>{f}</div>
      <p class="value">{e(signal)}</p><table><thead><tr><th>매물</th><th>호가</th><th>예산 비교</th></tr></thead><tbody>{table}</tbody></table>
      <details open><summary>최근 변동과 예산 진입</summary><ol>{notices or '<li>변동 기록 없음</li>'}</ol></details>
      <details><summary>최근 실거래와 갱신 기록</summary><ol>{trades or '<li>실거래 기록 없음</li>'}</ol><ol>{batchline}</ol></details>{manual}</article>'''

def page(db, token, info=""):
    b=db.execute("SELECT total,fees FROM budget WHERE id=1").fetchone()
    cap=radar.cap_value(db)
    c=''.join(card(db,w,token,cap) for w in db.execute("SELECT * FROM watch ORDER BY active DESC,id"))
    banner=f'<p class="msg" role="status">{e(info)}</p>' if info else ""
    return f'''<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>아파트 가격 레이더</title><style>{CSS}</style></head>
      <body><main><header><span class="eyebrow">개인용 · 로컬 저장</span><h1>아파트 가격 레이더</h1>
      <p>호가 변동, 내 예산, 같은 평형의 실거래를 한 화면에서 비교하세요.</p></header>{banner}
      <section class="panel"><h2>내 예산 <span class="pill">매매가 상한 {money(cap)}</span></h2>
      <form class="fields" action="/budget" method="post"><input type="hidden" name="csrf" value="{e(token)}">
      <label>총예산(만원)<input name="total" type="number" min="1" required value="{b['total'] if b else ''}"></label>
      <label>부대비용 직접 입력(만원)<input name="fees" type="number" min="0" required value="{b['fees'] if b else 0}"></label><button>예산 저장</button></form></section>
      <section class="panel"><h2>관심 단지 추가</h2><small>실거래 자료에 나온 아파트명과 법정동명을 사용해 주세요. 면적 84는 전용 84.00~84.99㎡를 뜻합니다.</small>
      <form class="fields" action="/add" method="post"><input type="hidden" name="csrf" value="{e(token)}">
      <label>아파트명<input name="name" required maxlength="80"></label><label>법정동명<input name="dong" required maxlength="40"></label>
      <label>법정동 코드 앞 5자리<input name="lawd" inputmode="numeric" pattern="[0-9]{{5}}" required></label>
      <label>전용면적 정수(㎡)<input name="area" type="number" min="1" max="999" required></label><button>단지 추가</button></form></section>
      <section aria-label="관심 단지">{c or '<p>관심 단지를 추가해 시작하세요.</p>'}</section>
      <footer><small>호가: 사용자 입력·허용된 CSV만 사용. 실거래: 국토교통부 신고 자료. 자동 매물 수집 및 외부 알림 전송은 제공하지 않습니다.</small></footer></main></body></html>'''

def make_server(path, port=8000):
    token=secrets.token_urlsafe(32)
    class Handler(BaseHTTPRequestHandler):
        def denied_host(self):
            host=self.headers.get("Host")
            valid={f"127.0.0.1:{self.server.server_port}",f"localhost:{self.server.server_port}"}
            if host not in valid:
                self.send_error(403)
                return True
            return False
        def answer(self,text,status=200):
            data=text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type","text/html; charset=utf-8")
            self.send_header("Content-Length",str(len(data)))
            self.send_header("Cache-Control","no-store")
            self.send_header("X-Frame-Options","DENY")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("Content-Security-Policy","default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers();self.wfile.write(data)
        def do_GET(self):
            if self.denied_host(): return
            u=urlsplit(self.path)
            if u.path!="/":
                return self.send_error(404)
            info=parse_qs(u.query).get("ok",[""])[0][:200]
            with radar.connect(path) as db:
                self.answer(page(db,token,info))
        def do_POST(self):
            if self.denied_host():return
            if not self.headers.get_content_type()=="application/x-www-form-urlencoded":
                return self.send_error(415)
            try:
                n=int(self.headers.get("Content-Length","0"))
                if not 1<=n<=8192: return self.send_error(413)
                f={k:v[0] for k,v in parse_qs(self.rfile.read(n).decode(),keep_blank_values=True,max_num_fields=20).items()}
                candidate=f.get("csrf","")
                if not candidate.isascii() or not secrets.compare_digest(candidate,token):
                    return self.send_error(403)
                route=urlsplit(self.path).path
                with radar.connect(path) as db:
                    if route=="/add":
                        radar.add_watch(db,f["name"],f["lawd"],f["dong"],f["area"]); msg="관심 단지를 저장했어요."
                    elif route=="/watch":
                        radar.set_active(db,int(f["id"]),f["active"]=="1");msg="추적 상태를 변경했어요."
                    elif route=="/budget":
                        radar.save_budget(db,f["total"],f["fees"]);msg="예산을 저장했어요."
                    elif route=="/manual":
                        radar.ingest(db,int(f["id"]),"직접 입력",[dict(listing_id=f["key"],label=f["label"],price_manwon=f["price"])]);msg="호가를 기록했어요."
                    else:
                        return self.send_error(404)
            except (ValueError, KeyError, sqlite3.Error) as err:
                info=str(err) if isinstance(err,ValueError) else "입력값이나 로컬 저장 상태를 확인해 주세요."
                with radar.connect(path) as db:
                    return self.answer(page(db,token,info),400)
            self.send_response(303)
            self.send_header("Location","/?"+urlencode({"ok":msg}));self.end_headers()
    return ThreadingHTTPServer(("127.0.0.1",port),Handler)

if __name__=="__main__":
    a=argparse.ArgumentParser()
    a.add_argument("--db",default=os.environ.get("RADAR_DB",radar.DEFAULT_DB))
    a.add_argument("--port",type=int,default=8000)
    args=a.parse_args()
    with make_server(args.db,args.port) as s:
        print(f"http://127.0.0.1:{s.server_port}")
        try: s.serve_forever()
        except KeyboardInterrupt: pass

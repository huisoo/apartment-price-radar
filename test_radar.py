from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from urllib.parse import urlencode
import io
import re

import app
import radar

def row(price=190000, key="a1", label="가상 1"):
    return dict(listing_id=key,label=label,price_manwon=str(price))

def t(d):
    return f"2026-12-{d:02d}T09:00:00+09:00"

class RadarTest(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"radar.sqlite3"
        with radar.connect(self.path) as db:
            self.w=radar.add_watch(db,"가상 단지 A","41135","가상동",84)
            radar.save_budget(db,190000,4000)

    def import_at(self, d, rows, complete=False):
        with radar.connect(self.path) as db:
            return radar.ingest(db,self.w,"CSV",rows,t(d),complete)

    def test_drop_and_budget_enter_once(self):
        self.assertEqual(self.import_at(1,[row()])["budget"],0)
        result=self.import_at(2,[row(186000)])
        self.assertEqual((result["drop"],result["budget"]),(1,1))
        self.assertTrue(self.import_at(2,[row(186000)])["ignored"])
        self.assertEqual(self.import_at(3,[row(186000)])["drop"],0)
        with radar.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM quote").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT count(*) FROM event WHERE kind='budget'").fetchone()[0],1)

    def test_failure_and_partial_do_not_remove(self):
        self.import_at(1,[row()])
        with radar.connect(self.path) as db:
            radar.record_failure(db,self.w,"CSV",t(2))
        self.import_at(3,[row(195000,"other")])
        with radar.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT present FROM listing WHERE key='a1'").fetchone()[0],1)
        self.assertEqual(self.import_at(4,[row(195000,"other")],complete=True)["missing"],1)
        with radar.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT present FROM listing WHERE key='a1'").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM quote WHERE key='a1'").fetchone()[0],1)

    def test_invalid_snapshot_is_atomic(self):
        self.import_at(1,[row()])
        with self.assertRaises(ValueError):
            self.import_at(2,[row(175000),row(179000)],complete=True)
        with radar.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT price FROM listing").fetchone()[0],190000)

    def test_pause_and_reactivate_retains_history(self):
        self.import_at(1,[row()])
        with radar.connect(self.path) as db:
            radar.set_active(db,self.w,False)
        with self.assertRaises(ValueError):
            self.import_at(2,[row(180000)])
        with radar.connect(self.path) as db:
            self.assertEqual(self.w,radar.add_watch(db,"가상 단지 A","41135","가상동",84))
            self.assertEqual(db.execute("SELECT count(*) FROM quote").fetchone()[0],1)

    def test_molit_use_current_watch_and_exclude_cancel(self):
        base=dict(aptNm="가상 단지 A",umdNm="가상동",excluUseAr="84.5",dealYear="2026",dealMonth="12",
                  dealDay="4",dealAmount="183,000",buildYear="2000")
        class Feed:
            def __init__(self):self.calls=[]
            def fetch(self,lawd,month,key):
                self.calls.append((lawd,month))
                self.assert_key=key
                return [base,dict(base,cdealType="O"),dict(base,excluUseAr="59.2")]
        f=Feed();today=date(2026,12,9)
        with radar.connect(self.path) as db:
            op=radar.add_watch(db,"가상 단지 B","00000","가상동",84)
            radar.set_active(db,op,False)
        self.assertEqual(radar.sync_trades(self.path,"test-key",1,f.fetch,today),(1,0))
        self.assertEqual(f.calls,[("41135","202612")])
        with radar.connect(self.path) as db:
            q=db.execute("SELECT price,n FROM trade").fetchall()
            self.assertEqual([tuple(x) for x in q],[(183000,1)])
        def failed(*args): raise RuntimeError("network")
        self.assertEqual(radar.sync_trades(self.path,"test-key",1,failed,today),(0,1))
        with radar.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT price FROM trade").fetchone()[0],183000)

    def test_molit_transport_does_not_expose_key(self):
        def request(url,timeout):
            raise OSError(url)
        with self.assertRaisesRegex(RuntimeError,"^국토부 응답을 완전히 받지 못했습니다\\.$") as got:
            radar.fetch_molit("41135","202612","do-not-print-key",request)
        self.assertNotIn("do-not-print-key",str(got.exception))
        raw=b"<response><header><resultCode>00</resultCode></header><body><items><item><aptNm>Apt</aptNm></item></items><totalCount>1</totalCount></body></response>"
        self.assertEqual(radar.fetch_molit("41135","202612","test-key",lambda *a,**k:io.BytesIO(raw)),[{"aptNm":"Apt"}])

    def test_demo_and_http_flow(self):
        path=Path(self.tmp.name)/"demo.sqlite3"
        radar.load_demo(path)
        server=app.make_server(path,0)
        thread=Thread(target=server.serve_forever,daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base=f"http://127.0.0.1:{server.server_port}"
        def get(path="/"):
            with urlopen(base+path,timeout=3) as f:return f.read().decode()
        initial=get()
        self.assertIn("가상 단지 A",initial)
        self.assertIn("호가 인하",initial)
        self.assertIn("예산 진입",initial)
        self.assertIn("실거래 중앙값 18억 3,000만원",initial)
        self.assertIn("마지막 정상 데이터 보존",initial)
        csrf=re.search('name="csrf" value="([^"]+)"',initial).group(1)
        def post(route, form):
            data=urlencode(form).encode()
            with urlopen(base+route,data=data,timeout=3) as f:return f.read().decode()
        after=post("/add",dict(csrf=csrf,name="검증 단지",dong="검증동",lawd="12345",area="84"))
        self.assertIn("검증 단지",after)
        with radar.connect(path) as db:
            w=db.execute("SELECT id FROM watch WHERE name='검증 단지'").fetchone()[0]
        after=post("/manual",dict(csrf=csrf,id=w,key="x",label="<샘플>",price="180000"))
        self.assertIn("&lt;샘플&gt;",after)
        self.assertIn("예산 안 · 여유 6,000만원",after)
        after=post("/watch",dict(csrf=csrf,id=w,active="0"))
        self.assertIn("중단됨",after)
        with self.assertRaises(HTTPError) as denied:
            urlopen(Request(base,headers={"Host":"not-local.invalid"}),timeout=3)
        self.assertEqual(denied.exception.code,403)
        with self.assertRaises(HTTPError) as denied:
            post("/budget",dict(csrf="bad",total="100",fees="1"))
        self.assertEqual(denied.exception.code,403)

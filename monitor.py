"""
XVD302 테스트 모니터.

    python monitor.py            # http://127.0.0.1:8780/

브라우저가 자동으로 열린다. 외부 CDN 을 안 쓴다.

pytest/run_group/run_all 을 직접 실행하지 않는다. 이벤트 파일과 로그 파일을 읽기만 한다.
그래서 이 서버를 켜둔 채로 다른 터미널에서 run_all.py 나 pytest 를 돌리면 된다.
(CRX 모니터와 같은 구조. 다른 점: TC x DUT 결과표(통과/실패/스킵/장비오류), 채널 그룹 표시,
 로그는 adb syslog.log)
"""

from __future__ import annotations

import argparse
import os
import threading
import time
import webbrowser
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from harness.events import read_events, tail_lines
from harness.store import Store

ROOT = Path(__file__).parent
ARTIFACTS = ROOT / "artifacts"

app = FastAPI(title="XVD302 Test Monitor")
_store: Store | None = None


def store() -> Store:
    global _store
    if _store is None:
        _store = Store(ARTIFACTS / "runs.db")
    return _store


def _cfg_duts() -> list[dict]:
    cfg = ROOT / "config" / "duts.yaml"
    if not cfg.exists():
        return []
    import yaml
    raw = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
    return raw.get("duts", [])


def _duts() -> list[dict]:
    """duts.yaml 정의와 artifacts 하위 폴더(_runs 등 내부 폴더 제외)를 합쳐 DUT 목록을 만든다."""
    out, seen = [], set()
    for d in _cfg_duts():
        out.append({"name": d["name"], "serial": d.get("serial", ""),
                    "group": d.get("group", ""), "channel": d.get("pdu_channel", "")})
        seen.add(d["name"])
    if ARTIFACTS.exists():
        for p in sorted(ARTIFACTS.iterdir()):
            if p.is_dir() and not p.name.startswith(("_", ".")) and p.name not in seen:
                out.append({"name": p.name, "serial": "", "group": "", "channel": ""})
    return out


@app.get("/api/duts")
def api_duts():
    return JSONResponse({"duts": _duts()})


def _latest_file_mtime(p: Path) -> float:
    """폴더 mtime 이 아니라 안의 파일들로 판단한다 (Windows 는 폴더 mtime 이 안 바뀐다)."""
    times = [p.stat().st_mtime]
    ev = p / "events.jsonl"
    if ev.exists():
        times.append(ev.stat().st_mtime)
    for log in p.glob("*.log"):
        times.append(log.stat().st_mtime)
    return max(times)


# 2026-11-30: 이 함수가 요청마다 기기의 실행 폴더 전체(기기당 약 400개)를 돌며 파일을 확인했다. 화면이 0.4~0.5초마다
# 기기 6대분을 물어서 모니터 프로세스가 코어 2.5개(4개 중)를 계속 썼다. 실행 폴더 이름은 시작 시각
# (2026-11-30-09시27분54초)이라 이름순이 곧 시간순이므로, 이름이 가장 늦은 몇 개만 보고 결과를 잠깐 기억한다.
RUN_DIR_CANDIDATES = 5      # 이름순으로 가장 최근 몇 개 중에서 고른다(빈 폴더가 끼어도 그 앞 것을 고르게)
RUN_DIR_TTL_S = 2.0         # 같은 기기의 답을 이 시간 동안 다시 쓴다. 새 실행이 화면에 뜨는 게 최대 이만큼 늦는다
_run_dir_cache: dict[str, tuple[float, Path]] = {}


def _run_dir(dut: str) -> Path:
    """artifacts/<dut>/<시각>/ 중 가장 최근 것. 없으면 artifacts/<dut>."""
    now = time.monotonic()
    hit = _run_dir_cache.get(dut)
    if hit and now - hit[0] < RUN_DIR_TTL_S:
        return hit[1]
    base = ARTIFACTS / dut
    best = base
    if base.is_dir():
        with os.scandir(base) as it:
            names = sorted((e.name for e in it if e.is_dir()), reverse=True)[:RUN_DIR_CANDIDATES]
        subs = [base / n for n in names
                if (base / n / "events.jsonl").exists() or any((base / n).glob("*.log"))]
        if subs:
            best = max(subs, key=_latest_file_mtime)
    _run_dir_cache[dut] = (now, best)
    return best


@app.get("/api/events")
def api_events(dut: str = "", offset: int = 0):
    d = _run_dir(dut) if dut else ARTIFACTS
    events, new_offset = read_events(d / "events.jsonl", offset)
    # 실행 폴더가 바뀌면 클라이언트가 offset 을 되돌려야 한다
    return JSONResponse({"events": events, "offset": new_offset, "run": d.name})


def _log_path(dut: str) -> Path:
    d = _run_dir(dut)
    p = d / "syslog.log"
    if p.exists():
        return p
    logs = sorted(d.glob("*.log"), key=lambda x: x.stat().st_mtime) if d.is_dir() else []
    return logs[-1] if logs else p


@app.get("/api/log")
def api_log(dut: str = "", n: int = 300):
    return JSONResponse({"lines": tail_lines(_log_path(dut), n)})


@app.get("/api/trend")
def api_trend():
    st = store()
    runs = st.runs(50)
    latest = runs[-1]["id"] if runs else None
    return JSONResponse({
        "runs": runs,
        "flaky": st.flaky(),
        "failures": st.last_failures(latest) if latest else [],
    })


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return PAGE


PAGE = r"""<!doctype html><html lang="ko"><meta charset="utf-8">
<title>XVD302 Test Monitor</title>
<style>
:root{--bg:#14151a;--fg:#e6e6e6;--dim:#8b8f98;--line:#2a2c35;--card:#1b1d24;
      --ok:#4ea672;--ng:#d05a52;--warn:#c8912f;--acc:#5b8dd6;--sk:#8b8f98;--inf:#b07fd0}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
     font:14px/1.6 "Malgun Gothic",system-ui,sans-serif}
header{display:flex;gap:4px;align-items:center;padding:10px 16px;
       border-bottom:1px solid var(--line)}
h1{font-size:15px;font-weight:500;margin:0 20px 0 0}
button.tab{background:none;border:none;color:var(--dim);padding:7px 14px;
     cursor:pointer;font-size:14px;border-radius:6px;font-family:inherit}
button.tab.on{background:var(--card);color:var(--fg)}
#dot{margin-left:auto;font-size:12px;color:var(--dim)}
main{padding:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px}
.card h2{font-size:13px;font-weight:500;color:var(--dim);margin:0 0 10px}
#log{height:max(560px,65vh);min-height:200px;resize:vertical;overflow:auto;background:#0e0f13;
     border:1px solid var(--line);border-radius:8px;padding:10px;
     font:12px/1.5 Consolas,monospace;white-space:pre-wrap;word-break:break-all}
.l-err{color:var(--ng)}.l-hit{color:var(--ok)}.l-krn{color:var(--dim)}
table{width:100%;border-collapse:collapse;font-size:13px}
th{text-align:left;color:var(--dim);font-weight:500;padding:5px 8px;
   border-bottom:1px solid var(--line)}
td{padding:5px 8px;border-bottom:1px solid var(--line)}
tr:last-child td{border:none}
.num{text-align:right;font-variant-numeric:tabular-nums}
.hide{display:none}
#sum{display:flex;gap:12px;margin-bottom:14px;flex-wrap:wrap}
.big{background:var(--card);border:1px solid var(--line);border-radius:10px;
     padding:10px 18px;min-width:120px}
.big b{font-size:26px;font-weight:500;display:block;line-height:1.2}
.big span{font-size:12px;color:var(--dim)}
#grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(290px,1fr));gap:12px}
.dut{background:var(--card);border:1px solid var(--line);border-radius:10px;
     padding:12px;cursor:pointer}
.dut.sel{border-color:var(--acc)}
.dut.run{border-left:3px solid var(--ok)}
.dut.bad{border-left:3px solid var(--ng)}
.dut.idle{opacity:.62}
.dut h3{margin:0;font-size:14px;font-weight:500;display:flex;gap:8px;align-items:center}
.chip{font-size:11px;color:var(--dim);border:1px solid var(--line);
      border-radius:4px;padding:0 5px;white-space:nowrap}
.dut .st{margin-left:auto;font-size:11px;color:var(--dim)}
.tc{font-size:13px;margin-top:8px;min-height:20px}
.wt{color:var(--warn);font-size:12px;font-variant-numeric:tabular-nums;min-height:18px}
.vv{color:var(--dim);font-size:11px;word-break:break-all;min-height:16px}
.tl{margin-top:8px;font-size:12px}
.empty{color:var(--dim);padding:14px 0}
#mx{max-height:380px;min-height:120px;resize:vertical;overflow:auto}
#mx th{position:sticky;top:0;z-index:1;background:var(--card)}
#mx td,#mx th{text-align:center;padding:5px 6px}
#mx td.n,#mx th.n{text-align:left}
.cell{display:inline-block;min-width:54px;border-radius:5px;padding:1px 6px;font-size:12px;cursor:pointer}
.c-p{background:#1e3a2b;color:var(--ok)}.c-f{background:#3a2020;color:var(--ng)}
.c-s{background:#2a2c35;color:var(--sk)}.c-i{background:#32243d;color:var(--inf)}
.c-r{background:#3a3018;color:var(--warn)}.c-n{color:var(--line)}
#detail{white-space:pre-wrap;word-break:break-all;font:12px/1.5 Consolas,monospace;
        background:#0e0f13;border:1px solid var(--line);border-radius:8px;
        padding:10px;margin-top:10px;max-height:240px;overflow:auto}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:14px}
@media(max-width:900px){.cols{grid-template-columns:1fr}}
</style>
<header>
  <h1>XVD302 Test Monitor</h1>
  <button class="tab on" id="t1" onclick="tab(1)">실시간</button>
  <button class="tab" id="t2" onclick="tab(2)">추이</button>
  <span id="dot">대기 중</span>
</header>
<main>
  <div id="p1">
    <div id="sum"></div>
    <div id="grid"></div>
    <div class="card" style="margin-top:14px">
      <h2>TC 결과 (DUT 별) <span style="font-weight:400">— 칸을 누르면 사유가 아래에 나옵니다</span></h2>
      <div id="mx"></div>
      <div id="detail" class="hide"></div>
    </div>
    <div class="card" style="margin-top:14px">
      <h2>syslog &nbsp;<span id="logdut" style="color:var(--acc)"></span></h2>
      <div id="log"></div>
    </div>
  </div>

  <div id="p2" class="hide">
    <div class="cols" style="margin-top:0">
      <div class="card"><h2>실행 이력</h2><div id="runs"></div></div>
      <div class="card"><h2>자꾸 깨지는 TC</h2><div id="flaky"></div></div>
    </div>
    <div class="card" style="margin-top:14px">
      <h2>최근 실행 실패 상세</h2><div id="fails"></div>
    </div>
  </div>
</main>
<script>
let duts=[], st={}, sel=null, order=[], names={}, pickCell=null;
const esc=s=>String(s??'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
const newTally=()=>({passed:0,failed:0,skipped:0,infra:0});
const newState=()=>({off:0,cur:null,steps:[],wait:null,seen:0,run:null,
                     res:{},tally:newTally()});

function tab(n){
  t1.classList.toggle('on',n===1); t2.classList.toggle('on',n===2);
  p1.classList.toggle('hide',n!==1); p2.classList.toggle('hide',n!==2);
  if(n===2) trend();
}

async function boot(){
  const d=await (await fetch('/api/duts')).json();
  duts=d.duts;
  duts.forEach(x=>{ if(!st[x.name]) st[x.name]=newState(); });
  if(!sel && duts.length) sel=duts[0].name;
  draw();
}

function reset(s){ Object.assign(s,{off:0,cur:null,steps:[],wait:null,res:{},tally:newTally()}); }

async function poll(){
  let live=0;
  for(const d of duts){
    const s=st[d.name];
    try{
      const r=await (await fetch('/api/events?dut='+encodeURIComponent(d.name)+'&offset='+s.off)).json();
      if(r.run && s.run && r.run!==s.run){
        // 새 실행이 시작됐다. 이전 실행의 누계를 이어붙이면 안 된다.
        reset(s);
        const rr=await (await fetch('/api/events?dut='+encodeURIComponent(d.name)+'&offset=0')).json();
        s.run=rr.run; s.off=rr.offset;
        if(rr.events.length){s.seen=Date.now(); rr.events.forEach(e=>apply(s,e));}
        continue;
      }
      s.run=r.run; s.off=r.offset;
      if(r.events.length){s.seen=Date.now(); r.events.forEach(e=>apply(s,e));}
    }catch(e){}
    if(s.seen && (Date.now()-s.seen)/1000 < 8) live++;
  }
  dot.textContent = live? '● '+live+'대 실행 중' : '대기 중';
  dot.style.color = live? 'var(--ok)' : 'var(--dim)';
  draw();
}

function noteTc(e){
  if(e.tc_id && !order.includes(e.tc_id)) order.push(e.tc_id);
  if(e.tc_id && e.name) names[e.tc_id]=e.name;
}

function apply(s,e){
  if(e.kind==='run_start'){reset(s);}
  else if(e.kind==='tc_start'){noteTc(e);s.cur=e;s.steps=[];s.wait=null;
    s.res[e.tc_id]={outcome:'running'};}
  else if(e.kind==='action'){
    s.wait = e.phase==='start' ? {value:'자극 '+e.action,elapsed:0,timeout:null} : null;}
  else if(e.kind==='step_wait'){s.wait={value:e.value,elapsed:0,timeout:e.timeout};
    s.steps.push({no:e.step,method:e.method,state:'wait'});}
  else if(e.kind==='waiting'){if(s.wait)Object.assign(s.wait,{elapsed:e.elapsed,timeout:e.timeout});}
  else if(e.kind==='step_done'){
    const x=s.steps.find(y=>y.no===e.step); if(x)x.state=e.passed?'ok':'ng';
    s.wait=null;}
  else if(e.kind==='tc_done'){
    noteTc(e);
    s.tally[e.outcome]=(s.tally[e.outcome]||0)+1;s.wait=null;
    s.res[e.tc_id]={outcome:e.outcome,reason:e.reason||'',dur:e.duration_s};
    if(s.cur && s.cur.tc_id===e.tc_id) s.cur=null;}
}

function draw(){ drawSum(); drawGrid(); drawMatrix(); }

function drawSum(){
  const t=newTally(); let n=0;
  duts.forEach(d=>{const x=st[d.name].tally; for(const k in t) t[k]+=x[k]||0; n+=st[d.name].seen?1:0;});
  const b=(v,l,c)=>'<div class="big"><b style="color:'+c+'">'+v+'</b><span>'+l+'</span></div>';
  sum.innerHTML=b(t.passed,'통과','var(--ok)')+b(t.failed,'실패',t.failed?'var(--ng)':'var(--dim)')
    +b(t.skipped,'스킵','var(--sk)')+b(t.infra,'장비 오류',t.infra?'var(--inf)':'var(--dim)')
    +b(n+' / '+duts.length,'기록 있는 DUT','var(--fg)');
}

function drawGrid(){
  grid.innerHTML = duts.map(d=>{
    const s=st[d.name], idle=!s.seen||(Date.now()-s.seen)/1000>8;
    const bad=s.tally.failed||s.tally.infra;
    const cls='dut '+(d.name===sel?'sel ':'')+(idle?(bad?'idle bad':'idle'):(bad?'bad':'run'));
    const bars=s.steps.map(x=>'<span style="display:inline-block;width:14px;height:5px;'
      +'margin-right:2px;border-radius:2px;background:'
      +(x.state==='ok'?'#4ea672':x.state==='ng'?'#d05a52':'#c8912f')+'"></span>').join('');
    const t=s.tally;
    const grp=(d.channel||d.group)?'<span class="chip">'+(d.channel?'PDU CH'+esc(d.channel):esc(d.group))+'</span>':'';
    return '<div class="'+cls+'" onclick="pick(\''+d.name+'\')">'
      +'<h3>'+esc(d.name)+grp+'<span class="st">'+(idle?'대기':'실행 중')+'</span></h3>'
      +'<div class="tc">'+(s.cur?esc(s.cur.tc_id)+' '+esc(s.cur.name||'').slice(0,30):'-')+'</div>'
      +'<div class="wt">'+(s.wait?'기다리는 중 '+s.wait.elapsed.toFixed(0)+'초'
        +(s.wait.timeout?' / '+s.wait.timeout+'초':''):'')+'</div>'
      +'<div class="vv">'+(s.wait?esc(s.wait.value):'')+'</div>'
      +'<div class="tl">'+bars+'</div>'
      +'<div class="tl"><span style="color:#4ea672">통과 '+t.passed+'</span> &nbsp;'
      +'<span style="color:'+(t.failed?'#d05a52':'#8b8f98')+'">실패 '+t.failed+'</span> &nbsp;'
      +'<span style="color:#8b8f98">스킵 '+t.skipped+'</span>'
      +(t.infra?' &nbsp;<span style="color:#b07fd0">장비 오류 '+t.infra+'</span>':'')+'</div></div>';
  }).join('') || '<div class="empty">config/duts.yaml 에 DUT 를 정의하세요</div>';
}

const LBL={passed:['c-p','통과'],failed:['c-f','실패'],skipped:['c-s','스킵'],
           infra:['c-i','장비 오류'],running:['c-r','진행']};

function drawMatrix(){
  if(!order.length){mx.innerHTML='<div class="empty">아직 실행된 TC 가 없습니다. '
    +'다른 터미널에서 run_all.py 나 pytest 를 실행하세요</div>';return;}
  const head='<tr><th class="n">TC</th>'+duts.map(d=>'<th>'+esc(d.name.replace(/^xvd_/,''))+'</th>').join('')+'</tr>';
  const rows=order.map(tc=>'<tr><td class="n" style="white-space:nowrap">'+esc(tc)+' <span style="color:var(--dim)">'
    +esc((names[tc]||'').slice(0,28))+'</span></td>'
    +duts.map(d=>{
      const r=st[d.name].res[tc];
      if(!r) return '<td><span class="cell c-n">·</span></td>';
      const [c,l]=LBL[r.outcome]||['c-n',r.outcome];
      return '<td><span class="cell '+c+'" onclick="cellPick(\''+d.name+'\',\''+tc+'\')">'+l+'</span></td>';
    }).join('')+'</tr>').join('');
  const keep=mx.scrollTop;
  mx.innerHTML='<table>'+head+rows+'</table>';
  mx.scrollTop=keep;
  showDetail();
}

function cellPick(d,tc){pickCell=[d,tc]; sel=d; showDetail(); pollLog();}
function showDetail(){
  if(!pickCell){detail.classList.add('hide');return;}
  const r=(st[pickCell[0]]||{res:{}}).res[pickCell[1]];
  if(!r){detail.classList.add('hide');return;}
  detail.classList.remove('hide');
  const l=(LBL[r.outcome]||['','?'])[1];
  detail.textContent=pickCell[0]+'  '+pickCell[1]+'  '+l
    +(r.dur!=null?'  ('+r.dur+'초)':'')+'\n'+(r.reason||(r.outcome==='passed'?'사유 없음 (통과)':''));
}

function pick(n){sel=n;draw();pollLog();}

async function pollLog(){
  if(!sel){log.textContent='';return;}
  logdut.textContent=sel;
  try{
    const d=await (await fetch('/api/log?dut='+encodeURIComponent(sel)+'&n=250')).json();
    if(!d.lines.length){log.innerHTML='<span class="l-krn">artifacts/'+esc(sel)
      +'/&lt;실행시각&gt;/syslog.log 없음 (live 실행에서 생성됩니다)</span>';return;}
    const stick = log.scrollTop+log.clientHeight >= log.scrollHeight-40;
    log.innerHTML=d.lines.map(l=>{
      let c='';
      if(/Kernel panic|Call trace|Err |FAIL|error|WATCHDOG/i.test(l))c='l-err';
      else if(/LogWriter\)|MICOM\)/.test(l))c='l-hit';
      else if(/kernel:/.test(l))c='l-krn';
      return '<div class="'+c+'">'+esc(l)+'</div>';}).join('');
    if(stick) log.scrollTop=log.scrollHeight;
  }catch(e){}
}

async function trend(){
  const d=await (await fetch('/api/trend')).json();
  runs.innerHTML = d.runs.length? '<table><tr><th>#</th><th>DUT</th><th>FW</th>'
    +'<th class="num">통과</th><th class="num">실패</th><th class="num">스킵</th></tr>'
    + d.runs.slice().reverse().slice(0,12).map(r=>'<tr><td>'+r.id+'</td><td>'
    + esc(r.dut||'-')+'</td><td>'
    + esc(r.fw_version||'-')+'</td><td class="num" style="color:var(--ok)">'+r.passed
    +'</td><td class="num" style="color:'+(r.failed?'var(--ng)':'var(--dim)')+'">'+r.failed
    +'</td><td class="num" style="color:var(--dim)">'+r.skipped+'</td></tr>').join('')
    +'</table>' : '<div class="empty">실행 기록이 없습니다</div>';
  flaky.innerHTML = d.flaky.length? '<table><tr><th>TC</th><th class="num">실패/실행</th>'
    +'<th class="num">비율</th></tr>'+d.flaky.map(f=>'<tr><td>'+esc(f.tc_id)+'</td>'
    +'<td class="num">'+f.fails+' / '+f.runs+'</td><td class="num" style="color:'
    +(f.rate>=100?'var(--ng)':'var(--warn)')+'">'+f.rate+'%</td></tr>').join('')+'</table>'
    : '<div class="empty">2회 이상 실행돼야 집계됩니다</div>';
  fails.innerHTML = d.failures.length? '<table><tr><th>TC</th><th>사유</th></tr>'
    + d.failures.map(f=>'<tr><td style="white-space:nowrap">'+esc(f.tc_id)+'</td><td>'
    + esc((f.reason||'').split('\n').filter(x=>/사유|기대|FAIL|금지/.test(x)).slice(0,2).join(' / ')
      || (f.reason||'').slice(0,160))+'</td></tr>').join('')+'</table>'
    : '<div class="empty">실패 없음</div>';
}

boot(); setInterval(poll,500); setInterval(pollLog,400);
setInterval(boot,10000);
</script></html>"""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8780)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()

    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    url = f"http://127.0.0.1:{a.port}/"
    print(f"모니터 실행 중 -> {url}   (Ctrl+C 로 종료)")
    if not a.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    main()

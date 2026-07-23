"""Dashboard v3 — "Felt Index": a warm, editorial, ledger-inspired rebuild of the
functional tabs. A second, fully independent redesign that runs side-by-side with
the live dashboard (:8000) and the v2 build (:8001).

Design language is deliberately the OPPOSITE of the dark-glass v2: warm ivory
paper, near-black ink, a single rationed ember accent, a characterful serif
display face (Fraunces) set against a precise grotesk (Instrument Sans) and a
monospaced instrument readout (JetBrains Mono). Ruled hairlines, index numerals,
and tactile, restrained motion. See new-design/DASHBOARD_V3_DESIGN_PHILOSOPHY.md.

Like v2, this NEVER modifies dashboard.py. It imports the live backend, reuses
every data function/route/handler, and only replaces the presentation layer via
monkey-patching, then serves on port 8002.

Run:  python dashboard_v3.py     (use the project .venv — the app needs stdlib cgi)
"""
from __future__ import annotations

import html
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import config
import dashboard as d
import tiktok_publish as tiktok

FONT_HEAD = (
    '<link rel="icon" href="/favicon.ico" type="image/svg+xml">'
    '<link rel="preconnect" href="https://fonts.googleapis.com">'
    '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
    '<link href="https://fonts.googleapis.com/css2?'
    'family=Fraunces:opsz,wght@9..144,300;9..144,400;9..144,500;9..144,600;9..144,700&'
    'family=Instrument+Sans:wght@400;500;600;700&'
    'family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">'
)

STYLE_V3 = r"""<style>
:root{
  --paper:#f4efe6; --paper-2:#ece5d8; --card:#fbf8f2; --card-2:#f6f1e7;
  --ink:#1a1712; --ink-2:#403830; --muted:#8a7f6e; --faint:#b4a996;
  --line:#ded5c4; --line-2:#cabfa8; --rule:#c3b7a0;
  --ember:#c8502a; --ember-deep:#a23c1c; --ember-soft:#e8dccb;
  --teal:#2c6e6a; --gold:#b8893b; --ok:#4b7a4e; --bad:#b23b2e;
  --shadow:0 1px 0 rgba(60,40,20,.04), 0 22px 48px -34px rgba(60,40,20,.45);
  --shadow-lift:0 2px 0 rgba(60,40,20,.05), 0 34px 66px -30px rgba(60,40,20,.5);
  --maxw:1200px;
  --serif:"Fraunces",Georgia,"Times New Roman",serif;
  --sans:"Instrument Sans",-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
  --mono:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace;
}
*{box-sizing:border-box;margin:0;padding:0}
html{scroll-behavior:smooth}
body{background:var(--paper);color:var(--ink);font-family:var(--sans);line-height:1.6;
  -webkit-font-smoothing:antialiased;overflow-x:hidden;font-feature-settings:"ss01","cv01"}
/* paper grain */
body::before{content:"";position:fixed;inset:0;z-index:0;pointer-events:none;opacity:.5;mix-blend-mode:multiply;
  background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='140' height='140'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.8' numOctaves='2' stitchTiles='stitch'/%3E%3CfeColorMatrix type='saturate' values='0'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)' opacity='.045'/%3E%3C/svg%3E")}
body.calm::before{opacity:.28}
::selection{background:var(--ember);color:#fff}
a{color:inherit;text-decoration:none}

#progress{position:fixed;top:0;left:0;height:2px;width:0;z-index:70;background:var(--ember)}

/* ---------- masthead ---------- */
.mast{position:fixed;top:0;left:0;right:0;z-index:60;display:flex;align-items:center;justify-content:space-between;
  gap:18px;padding:14px clamp(16px,4vw,40px);background:rgba(244,239,230,0);transition:background .35s,box-shadow .35s,border-color .35s,padding .3s;border-bottom:1px solid transparent}
.mast.solid{background:rgba(244,239,230,.86);backdrop-filter:blur(10px) saturate(1.05);border-bottom:1px solid var(--line);padding-top:11px;padding-bottom:11px}
.wordmark{display:flex;align-items:baseline;gap:10px;white-space:nowrap}
.wordmark .w{font-family:var(--serif);font-weight:600;font-size:22px;letter-spacing:-.02em;color:var(--ink)}
.wordmark .w b{color:var(--ember);font-weight:600}
.wordmark .tag{font-family:var(--mono);font-size:10px;letter-spacing:.14em;text-transform:uppercase;color:var(--muted)}
.idxnav{display:flex;gap:2px}
.idxnav a{position:relative;display:flex;align-items:baseline;gap:6px;padding:8px 12px;font-family:var(--sans);
  font-size:13px;font-weight:500;color:var(--ink-2);border-radius:7px;transition:color .2s,background .2s}
.idxnav a .no{font-family:var(--mono);font-size:9.5px;color:var(--faint);letter-spacing:.06em}
.idxnav a::after{content:"";position:absolute;left:12px;right:12px;bottom:5px;height:2px;background:var(--ember);
  transform:scaleX(0);transform-origin:left;transition:transform .28s cubic-bezier(.19,1,.22,1)}
.idxnav a:hover{color:var(--ink)}
.idxnav a:hover::after{transform:scaleX(1)}
.idxnav a.on{color:var(--ink)}
.idxnav a.on .no{color:var(--ember)}
.idxnav a.on::after{transform:scaleX(1)}
.mast-right{display:flex;align-items:center;gap:10px}
.mstatus{display:inline-flex;align-items:center;gap:7px;font-family:var(--mono);font-size:10.5px;letter-spacing:.08em;
  text-transform:uppercase;color:var(--muted);border:1px solid var(--line);border-radius:100px;padding:6px 11px}
.mstatus .dot{width:7px;height:7px;border-radius:50%;background:var(--ok);box-shadow:0 0 0 0 rgba(75,122,78,.5);animation:beat 2.6s infinite}
@keyframes beat{0%{box-shadow:0 0 0 0 rgba(75,122,78,.45)}70%{box-shadow:0 0 0 8px rgba(75,122,78,0)}100%{box-shadow:0 0 0 0 rgba(75,122,78,0)}}
.calmbtn{font-family:var(--mono);font-size:10.5px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);
  background:transparent;border:1px solid var(--line);border-radius:100px;padding:6px 11px;cursor:pointer;transition:.2s}
.calmbtn:hover{color:var(--ink);border-color:var(--line-2)}
body.calm .calmbtn{color:var(--ember);border-color:var(--ember-soft)}
.homelink{font-family:var(--mono);font-size:10.5px;letter-spacing:.08em;text-transform:uppercase;color:var(--ink);
  border:1px solid var(--ink);border-radius:100px;padding:6px 12px;transition:.2s}
.homelink:hover{background:var(--ink);color:var(--paper)}
@media(max-width:1040px){.idxnav{display:none}}

.wrap{max-width:var(--maxw);margin:0 auto;padding:0 clamp(18px,4vw,32px);position:relative;z-index:2}
main{padding-bottom:110px}

/* ---------- folio (page header) ---------- */
.folio{padding:118px 0 6px;position:relative}
.folio-grid{display:grid;grid-template-columns:auto 1fr auto;gap:22px;align-items:start}
.folio .bignum{font-family:var(--serif);font-weight:300;font-size:clamp(58px,9vw,120px);line-height:.8;
  color:var(--ink);letter-spacing:-.04em;position:relative}
.folio .bignum .amp{color:var(--ember)}
.folio .mid{padding-top:6px}
.kicker{font-family:var(--mono);font-size:11px;letter-spacing:.2em;text-transform:uppercase;color:var(--muted);margin-bottom:14px;display:flex;align-items:center;gap:10px}
.kicker::before{content:"";width:26px;height:1px;background:var(--rule)}
h1.head{font-family:var(--serif);font-weight:400;font-size:clamp(34px,5.2vw,62px);line-height:1.02;letter-spacing:-.02em;max-width:16ch}
h1.head em{font-style:italic;color:var(--ember)}
.standfirst{margin-top:16px;max-width:60ch;color:var(--ink-2);font-size:clamp(15px,1.5vw,17.5px);line-height:1.65}
.colophon{text-align:right;font-family:var(--mono);font-size:10.5px;letter-spacing:.06em;color:var(--muted);line-height:1.9;white-space:nowrap;padding-top:10px}
.colophon b{color:var(--ink);font-weight:500}
.folio-rule{height:1px;background:var(--rule);margin:26px 0 0;transform:scaleX(0);transform-origin:left;transition:transform .9s cubic-bezier(.19,1,.22,1)}
.folio-rule.in{transform:scaleX(1)}
.folio-actions{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:20px}
@media(max-width:720px){.folio-grid{grid-template-columns:1fr}.colophon{text-align:left}}

/* ---------- reveal + rule-draw ---------- */
.reveal{opacity:0;transform:translateY(20px);transition:opacity .7s cubic-bezier(.19,1,.22,1),transform .7s cubic-bezier(.19,1,.22,1)}
.reveal.in{opacity:1;transform:none}
.z1{transition-delay:.05s}.z2{transition-delay:.1s}.z3{transition-delay:.15s}.z4{transition-delay:.2s}

/* ---------- buttons ---------- */
.btn{font-family:var(--mono);font-size:11.5px;font-weight:500;letter-spacing:.05em;text-transform:uppercase;
  padding:10px 16px;border-radius:8px;cursor:pointer;transition:.22s;border:1px solid var(--ink);color:var(--ink);
  background:transparent;display:inline-flex;align-items:center;gap:8px;white-space:nowrap;line-height:1}
.btn svg{width:14px;height:14px}
.btn:hover{background:var(--ink);color:var(--paper)}
.btn.primary{background:var(--ember);border-color:var(--ember);color:#fff}
.btn.primary:hover{background:var(--ember-deep);border-color:var(--ember-deep)}
.btn.ghost{border-color:var(--line-2);color:var(--ink-2)}
.btn.ghost:hover{background:var(--card);color:var(--ink);border-color:var(--ink)}
.btn.stop{border-color:var(--bad);color:var(--bad)}
.btn.stop:hover{background:var(--bad);color:#fff}
.btn.sm{padding:6px 11px;font-size:10.5px}
form.inline{display:inline-flex;margin:0}

/* ---------- leaves (cards) ---------- */
.leaf{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:26px 26px;position:relative;
  box-shadow:var(--shadow);transition:transform .3s cubic-bezier(.19,1,.22,1),box-shadow .3s,border-color .3s;overflow:hidden}
.leaf::before{content:"";position:absolute;left:0;right:0;top:0;height:2px;background:var(--ember);transform:scaleX(0);transform-origin:left;transition:transform .4s cubic-bezier(.19,1,.22,1)}
.leaf.hoverable:hover{transform:translateY(-4px);box-shadow:var(--shadow-lift);border-color:var(--line-2)}
.leaf.hoverable:hover::before{transform:scaleX(1)}
.leaf-h{display:flex;align-items:baseline;justify-content:space-between;gap:12px;margin-bottom:18px}
.leaf-h .lbl{font-family:var(--mono);font-size:10.5px;letter-spacing:.14em;text-transform:uppercase;color:var(--muted)}
.leaf-h .lbl .no{color:var(--faint);margin-right:8px}
.leaf-h .note{font-family:var(--mono);font-size:10.5px;color:var(--faint)}
h3.lh{font-family:var(--serif);font-weight:500;font-size:20px;letter-spacing:-.01em;color:var(--ink)}

.sub{color:var(--muted);font-size:12.5px;line-height:1.6}
.sub b{color:var(--ink-2)}
.mt{margin-top:20px}
.grid{display:grid;gap:18px}
.g-2{grid-template-columns:1.5fr 1fr}
.g-2e{grid-template-columns:1fr 1fr}
@media(max-width:900px){.g-2,.g-2e{grid-template-columns:1fr}}

/* ---------- figures (ledger metrics) ---------- */
.ledger{display:grid;grid-template-columns:repeat(4,1fr);gap:0;border:1px solid var(--line);border-radius:12px;overflow:hidden;background:var(--card)}
.ledger .cell{padding:22px 22px;border-right:1px solid var(--line);border-bottom:1px solid var(--line);position:relative}
.ledger .cell:nth-child(4n){border-right:none}
.ledger.c3 .cell:nth-child(3n){border-right:none}
.ledger.c5{grid-template-columns:repeat(5,1fr)}
.ledger.c5 .cell:nth-child(4n){border-right:1px solid var(--line)}
.ledger.c5 .cell:nth-child(5n){border-right:none}
.ledger .lbl{font-family:var(--mono);font-size:10px;letter-spacing:.12em;text-transform:uppercase;color:var(--muted);display:flex;align-items:center;gap:8px}
.ledger .lbl .no{color:var(--faint)}
.fig{font-family:var(--serif);font-weight:400;font-size:clamp(30px,3.6vw,42px);line-height:1;letter-spacing:-.02em;font-variant-numeric:tabular-nums;margin-top:14px;color:var(--ink)}
.fig.ember{color:var(--ember)}
.figd{font-family:var(--mono);font-size:10.5px;color:var(--muted);margin-top:9px;letter-spacing:.02em}
.figd .up{color:var(--ok)}.figd .dn{color:var(--bad)}
@media(max-width:820px){.ledger,.ledger.c5{grid-template-columns:repeat(2,1fr)}.ledger .cell:nth-child(2n){border-right:none}.ledger.c5 .cell:nth-child(odd){border-right:1px solid var(--line)}.ledger.c5 .cell:nth-child(even){border-right:none}}

.bignumber{font-family:var(--serif);font-weight:300;font-size:clamp(56px,8vw,92px);line-height:.9;letter-spacing:-.03em;font-variant-numeric:tabular-nums;color:var(--ink)}

/* ---------- charts ---------- */
.chart svg{width:100%;height:auto;display:block;overflow:visible}
.axis{font-family:var(--mono);font-size:9px;fill:var(--faint);letter-spacing:.02em}
.gridline{stroke:var(--line);stroke-width:1;stroke-dasharray:2 4}
.baseline{stroke:var(--rule);stroke-width:1}
.barfill{fill:var(--ink);opacity:.82;transition:opacity .2s}
.barfill.ember{fill:var(--ember);opacity:1}
.spark path{fill:none;stroke:var(--ember);stroke-width:2;stroke-linecap:round;stroke-linejoin:round}

/* ---------- keyboard hours ---------- */
.hours{display:flex;gap:8px;align-items:flex-end;height:180px;padding-top:20px}
.hcol{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;height:100%;gap:8px}
.hcol .hv{font-family:var(--mono);font-size:10px;color:var(--muted);font-variant-numeric:tabular-nums}
.hcol .bar{width:100%;max-width:44px;background:var(--ink);opacity:.28;border-radius:3px 3px 0 0;transition:height .7s cubic-bezier(.19,1,.22,1),opacity .3s}
.hcol.best .bar{background:var(--ember);opacity:1}
.hcol .hh{font-family:var(--mono);font-size:10.5px;color:var(--faint)}
.hcol.best .hh{color:var(--ember)}

/* ---------- rows / lists ---------- */
.rows{display:flex;flex-direction:column}
.rline{display:flex;align-items:center;gap:16px;padding:14px 0;border-top:1px solid var(--line)}
.rline:first-child{border-top:none}
.rline .rk{font-family:var(--serif);font-weight:400;font-size:20px;color:var(--faint);width:32px;font-variant-numeric:tabular-nums}
.rline:first-child .rk{color:var(--ember)}
.rline .nm{flex:1;min-width:0}
.rline .nm b{display:block;font-family:var(--sans);font-weight:600;font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.rline .nm small{font-family:var(--mono);color:var(--faint);font-size:10.5px}
.rline .nu{text-align:right}
.rline .nu b{font-family:var(--serif);font-weight:400;font-size:17px;font-variant-numeric:tabular-nums}
.rline .nu small{display:block;font-family:var(--mono);color:var(--muted);font-size:10px}
.rline .tm{font-family:var(--mono);font-size:11px;color:var(--muted);white-space:nowrap}
.tagpill{font-family:var(--mono);font-size:9.5px;letter-spacing:.06em;text-transform:uppercase;padding:4px 9px;border-radius:100px;border:1px solid var(--line-2);color:var(--muted)}
.tagpill.ember{color:var(--ember);border-color:var(--ember-soft);background:rgba(200,80,42,.05)}

/* ---------- overview functional widgets ---------- */
.now-card{display:flex;gap:14px;align-items:center;background:var(--card-2);border:1px solid var(--line);border-radius:10px;padding:15px}
.big-np{width:40px;height:40px;flex-shrink:0;border-radius:50%;display:flex;align-items:center;justify-content:center;background:var(--ink)}
.big-np svg{width:17px;height:17px;fill:var(--paper)}
.runprog{margin:2px 0 14px;display:none}
.runprog.on{display:block}
.runprog .track,.quota .track{height:6px;border-radius:100px;background:var(--paper-2);overflow:hidden;border:1px solid var(--line)}
.runprog .fill{height:100%;background:var(--ember)}
.runprog .fill.indet{width:38%;animation:indet 1.5s ease-in-out infinite}
@keyframes indet{0%{margin-left:-38%}100%{margin-left:100%}}
.runprog .lbl{display:flex;justify-content:space-between;align-items:center;margin-top:8px;font-family:var(--mono);font-size:11px;color:var(--muted)}
.quota{margin:14px 0}
.quota .qrow{display:flex;justify-content:space-between;font-family:var(--mono);font-size:11px;margin-bottom:7px;letter-spacing:.03em}
.quota .ql{color:var(--muted);text-transform:uppercase}
.quota .qv{color:var(--ink)}.quota .qv.warn{color:var(--gold)}.quota .qv.hot{color:var(--bad)}
.quota .fill{height:100%;background:var(--ink);border-radius:100px;transition:width .5s}
.quota .fill.hot{background:var(--bad)}
.upzone{margin-top:16px;border:1px dashed var(--line-2);border-radius:10px;padding:16px;text-align:center;background:var(--card-2)}
.logwrap{margin-top:16px}
.logbar{display:flex;align-items:center;gap:10px;margin-bottom:8px;font-family:var(--mono);font-size:10.5px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted)}
.logbar .ll{color:var(--ink)}
.logbar #logFullBtn{margin-left:auto;background:transparent;border:1px solid var(--line);color:var(--muted);font-family:var(--mono);font-size:10px;border-radius:6px;padding:5px 10px;cursor:pointer;text-transform:uppercase}
.log{max-height:190px;overflow:auto;background:var(--card-2);border:1px solid var(--line);border-radius:10px;padding:12px;font-family:var(--mono);font-size:11px;line-height:1.75}
.log.full{max-height:70vh}
.log .ln{display:flex;gap:8px;white-space:pre-wrap;word-break:break-word}
.log .ln .t{color:var(--faint);flex-shrink:0}
.log .ln.ok{color:var(--ok)}.log .ln.err{color:var(--bad)}.log .ln.clip{color:var(--teal)}.log .ln.dim{color:var(--muted)}
.log .rg summary{cursor:pointer;color:var(--ember);padding:4px 0}
.log .chiplet{margin-left:8px;color:var(--faint)}
.log .chiplet.live{color:var(--ok)}
.skel{height:11px;border-radius:5px;background:linear-gradient(90deg,var(--paper-2),var(--line),var(--paper-2));background-size:200% 100%;animation:shim 1.5s linear infinite;margin:8px 0}
@keyframes shim{to{background-position:-200% 0}}
.statuspill{display:inline-flex;align-items:center;gap:7px;font-family:var(--mono);font-size:10.5px;letter-spacing:.06em;text-transform:uppercase;color:var(--ok);border:1px solid var(--line);border-radius:100px;padding:7px 12px}
.statuspill .d{width:7px;height:7px;border-radius:50%;background:var(--ok)}
.modal-back{position:fixed;inset:0;z-index:120;background:rgba(26,23,18,.42);backdrop-filter:blur(3px);display:none;align-items:center;justify-content:center;padding:24px}
.modal-back.on{display:flex}
.modal{background:var(--card);border:1px solid var(--line-2);border-radius:14px;padding:28px;max-width:430px;width:100%;box-shadow:var(--shadow-lift)}
.modal h3{font-family:var(--serif);font-weight:500;font-size:22px;margin-bottom:10px}
.modal-actions{display:flex;gap:10px;justify-content:flex-end;margin-top:22px}

/* ---------- tiktok podium ---------- */
.dayblock{margin-top:30px}
.dayblock .dh{font-family:var(--mono);font-size:11px;letter-spacing:.1em;text-transform:uppercase;color:var(--muted);margin-bottom:14px;display:flex;align-items:center;gap:12px}
.dayblock .dh b{font-family:var(--serif);font-size:17px;letter-spacing:0;text-transform:none;color:var(--ink);font-weight:500}
.dayblock .dh::after{content:"";flex:1;height:1px;background:var(--line)}
.podium{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;align-items:end}
@media(max-width:820px){.podium{grid-template-columns:1fr}}
.pod{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:22px 20px;position:relative;box-shadow:var(--shadow);transition:transform .3s,box-shadow .3s;overflow:hidden}
.pod::before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--line-2)}
.pod:hover{transform:translateY(-4px);box-shadow:var(--shadow-lift)}
.pod.gold::before{background:var(--ember)}
.pod.silver::before{background:var(--muted)}
.pod.bronze::before{background:var(--gold)}
.podium .pod.gold{transform:translateY(-16px)}
.podium .pod.gold:hover{transform:translateY(-22px)}
.pod .rank{font-family:var(--mono);font-size:10px;letter-spacing:.1em;text-transform:uppercase;color:var(--faint);margin-bottom:10px}
.pod.gold .rank{color:var(--ember)}
.pod .w{font-family:var(--serif);font-weight:500;font-size:17px;line-height:1.2;margin-bottom:6px;min-height:2.4em;display:flex;align-items:center}
.pod .c{font-family:var(--mono);font-size:10px;color:var(--faint);word-break:break-word;margin-bottom:12px}
.pod .met{font-family:var(--mono);font-size:11px;color:var(--muted);margin-bottom:4px}
.pod .met b{color:var(--ink);font-variant-numeric:tabular-nums}
.capbox{margin-top:10px;text-align:left}
.capbox .cap{font-family:var(--mono);font-size:10.5px;line-height:1.5;color:var(--muted);background:var(--card-2);border:1px solid var(--line);border-radius:8px;padding:10px;margin-bottom:8px;word-break:break-word}

/* ---------- banners / info ---------- */
.banner{border:1px solid var(--line);border-left:3px solid var(--teal);border-radius:10px;padding:14px 18px;margin-bottom:16px;background:var(--card);font-size:13.5px}
.banner.ok{border-left-color:var(--ok)}.banner.err{border-left-color:var(--bad)}
.banner b{font-weight:600}
.infopanel{display:flex;align-items:center;justify-content:space-between;gap:18px;flex-wrap:wrap;margin-bottom:16px}
.infopanel .tx{max-width:640px}
.infopanel h3{font-family:var(--serif);font-weight:500;font-size:19px;margin-bottom:5px}
code{font-family:var(--mono);font-size:11px;background:var(--paper-2);padding:2px 7px;border-radius:5px;color:var(--ember-deep)}

/* ---------- tables ---------- */
.tblwrap{overflow-x:auto;border:1px solid var(--line);border-radius:10px;background:var(--card)}
table.data{width:100%;border-collapse:collapse;font-size:12.5px;font-variant-numeric:tabular-nums}
table.data th{text-align:left;padding:11px 12px;font-family:var(--mono);font-weight:500;font-size:9.5px;letter-spacing:.08em;
  text-transform:uppercase;color:var(--muted);background:var(--card-2);border-bottom:1px solid var(--line);white-space:nowrap;position:sticky;top:0}
table.data td{padding:10px 12px;border-bottom:1px solid var(--line);white-space:nowrap;color:var(--ink-2)}
table.data tr:last-child td{border-bottom:none}
table.data tr:hover td{background:var(--card-2)}
table.data td.word{color:var(--ember);font-family:var(--mono);font-size:11.5px}
table.data td.clip{font-family:var(--mono);font-size:11px;color:var(--muted)}
table.data a{color:var(--ember-deep)}
table.data a:hover{text-decoration:underline}

/* ---------- data-science index ---------- */
.ds-split{display:grid;grid-template-columns:288px 1fr;gap:20px;align-items:start}
@media(max-width:900px){.ds-split{grid-template-columns:1fr}}
.ds-list{display:flex;flex-direction:column;max-height:620px;overflow:auto;border:1px solid var(--line);border-radius:10px;background:var(--card)}
.arow{display:flex;align-items:center;gap:12px;padding:12px 14px;border-bottom:1px solid var(--line);transition:.2s;position:relative}
.arow:last-child{border-bottom:none}
.arow::before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:transparent;transition:.2s}
.arow:hover{background:var(--card-2)}
.arow.sel{background:var(--card-2)}
.arow.sel::before{background:var(--ember)}
.arow.future{opacity:.5}
.arow .an{font-family:var(--mono);font-size:11px;color:var(--faint);width:22px;flex-shrink:0}
.arow.sel .an{color:var(--ember)}
.atx{flex:1;min-width:0}
.att{font-family:var(--sans);font-weight:600;font-size:13.5px}
.ast{font-family:var(--mono);font-size:10px;color:var(--faint);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}
.acount{font-family:var(--serif);font-size:16px;color:var(--ink-2);font-variant-numeric:tabular-nums}
.ds-scroll{max-height:620px;overflow:auto;border:1px solid var(--line);border-radius:10px}

/* ---------- tracker gallery ---------- */
.gal{display:grid;grid-template-columns:repeat(auto-fill,minmax(184px,1fr));gap:16px}
.plate{border:1px solid var(--line);border-radius:10px;overflow:hidden;background:var(--card);box-shadow:var(--shadow);transition:transform .3s,box-shadow .3s}
.plate:hover{transform:translateY(-4px);box-shadow:var(--shadow-lift)}
.plate .cov{aspect-ratio:1;background:var(--paper-2) center/cover;position:relative;display:flex;align-items:center;justify-content:center}
.plate .cov::after{content:"";position:absolute;inset:0;box-shadow:inset 0 0 0 1px rgba(26,23,18,.06)}
.plate .pl{width:40px;height:40px;border-radius:50%;background:rgba(244,239,230,.85);display:flex;align-items:center;justify-content:center;opacity:0;transition:.25s;position:relative;z-index:2}
.plate:hover .pl{opacity:1}
.plate .pl svg{width:16px;height:16px;fill:var(--ink)}
.plate .cap{padding:11px 13px;border-top:1px solid var(--line)}
.plate .cap b{display:block;font-family:var(--sans);font-weight:600;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.plate .cap small{font-family:var(--mono);font-size:9.5px;color:var(--faint)}

/* ---------- experiment octave ---------- */
.octave{display:flex;gap:4px;align-items:flex-end;height:140px;margin:6px 0 18px}
.okey{flex:1;position:relative;height:100%;border-radius:0 0 6px 6px;background:linear-gradient(180deg,#fff,#efe9dd);
  border:1px solid var(--line-2);border-top:0;display:flex;align-items:flex-end;justify-content:center;padding-bottom:9px;transition:.3s}
.okey .n{font-family:var(--mono);font-size:11px;color:var(--muted)}
.okey.done{background:linear-gradient(180deg,#fff,var(--ember-soft))}
.okey.done .n{color:var(--ember-deep)}
.okey.live{background:var(--ember);border-color:var(--ember-deep);transform:translateY(4px)}
.okey.live .n{color:#fff}
.prog{height:6px;border-radius:100px;background:var(--paper-2);border:1px solid var(--line);overflow:hidden;margin:6px 0 10px}
.prog i{display:block;height:100%;background:var(--ember)}
.phase{border:1px solid var(--line);border-radius:10px;margin-bottom:10px;overflow:hidden;background:var(--card);transition:.25s}
.phase[open]{box-shadow:var(--shadow)}
.phase summary{cursor:pointer;list-style:none;display:flex;align-items:center;gap:16px;padding:18px 22px}
.phase summary::-webkit-details-marker{display:none}
.phase .wk{font-family:var(--mono);font-size:11px;color:var(--ember);flex-shrink:0;width:62px;letter-spacing:.04em}
.phase .pt{flex:1}
.phase .pt b{font-family:var(--serif);font-weight:500;font-size:17px;display:block}
.phase .pt small{font-family:var(--mono);font-size:11px;color:var(--muted)}
.phase .st{font-family:var(--mono);font-size:9.5px;letter-spacing:.08em;text-transform:uppercase;padding:5px 11px;border-radius:100px;flex-shrink:0;border:1px solid var(--line-2);color:var(--muted)}
.phase .st.done{color:var(--ok);border-color:rgba(75,122,78,.3)}
.phase .st.live{color:#fff;background:var(--ember);border-color:var(--ember)}
.phase .body{padding:0 22px 20px;color:var(--ink-2);font-size:13.5px;line-height:1.7}
.phase .body .l{display:block;font-family:var(--mono);font-size:10px;letter-spacing:.08em;text-transform:uppercase;color:var(--ember);margin:15px 0 5px}
.phase .tag{display:inline-block;font-family:var(--mono);font-size:10.5px;color:var(--muted);background:var(--card-2);border:1px solid var(--line);border-radius:100px;padding:5px 11px;margin:12px 6px 0 0}

.placeholder{text-align:center;padding:38px 20px}
.placeholder h3{font-family:var(--serif);font-weight:500;font-size:20px;margin-bottom:8px}
.placeholder div{color:var(--muted);font-size:13.5px;max-width:520px;margin:0 auto}

.colofoot{position:fixed;left:16px;bottom:14px;z-index:40;font-family:var(--mono);font-size:9.5px;letter-spacing:.1em;
  text-transform:uppercase;color:var(--faint);background:rgba(244,239,230,.7);border:1px solid var(--line);padding:6px 12px;border-radius:100px;backdrop-filter:blur(6px)}

@media (prefers-reduced-motion: reduce){
  html{scroll-behavior:auto}
  *{animation-duration:.001ms!important;animation-iteration-count:1!important;transition-duration:.001ms!important}
  .reveal{opacity:1!important;transform:none!important}
  .folio-rule{transform:scaleX(1)!important}
}
body.calm .reveal{opacity:1!important;transform:none!important}
body.calm .mstatus .dot{animation:none!important}
</style>"""

V3_MOTION = r"""<script>
(function(){
  'use strict';
  var reduce=window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  var prog=document.getElementById('progress'), mast=document.getElementById('mast');
  function onScroll(){
    var st=document.documentElement.scrollTop||document.body.scrollTop;
    var h=(document.documentElement.scrollHeight-document.documentElement.clientHeight)||1;
    if(prog)prog.style.width=(st/h*100)+'%';
    if(mast)mast.classList.toggle('solid',st>18);
  }
  document.addEventListener('scroll',onScroll,{passive:true}); onScroll();
  var io=null;
  if('IntersectionObserver' in window && !reduce){
    io=new IntersectionObserver(function(es){es.forEach(function(e){if(e.isIntersecting){e.target.classList.add('in');io.unobserve(e.target);}});},{threshold:.12,rootMargin:'0px 0px -6% 0px'});
    document.querySelectorAll('.reveal,.folio-rule').forEach(function(el){io.observe(el);});
  } else { document.querySelectorAll('.reveal,.folio-rule').forEach(function(el){el.classList.add('in');}); }
  // count-up on .fig / .bignumber (mechanical-counter feel)
  function fmt(v){return v.toLocaleString('en-US');}
  function countUp(el){
    var raw=(el.textContent||'').trim(); if(!/^[\d,]+$/.test(raw))return;
    var to=parseInt(raw.replace(/,/g,''),10); if(!isFinite(to)||to<=0){return;}
    if(reduce){el.textContent=fmt(to);return;}
    var t0=null,from=Math.floor(to*0.4);
    function step(ts){if(!t0)t0=ts;var p=Math.min(1,(ts-t0)/900);p=1-Math.pow(1-p,3);
      el.textContent=fmt(Math.round(from+(to-from)*p));if(p<1)requestAnimationFrame(step);}
    requestAnimationFrame(step);
  }
  if(!reduce && 'IntersectionObserver' in window){
    var co=new IntersectionObserver(function(es){es.forEach(function(e){if(e.isIntersecting){countUp(e.target);co.unobserve(e.target);}});},{threshold:.5});
    document.querySelectorAll('.fig,.bignumber').forEach(function(el){co.observe(el);});
  }
  // calm mode
  var calmBtn=document.getElementById('calmBtn');
  try{if(localStorage.getItem('pc3_calm')==='1')document.body.classList.add('calm');}catch(e){}
  if(calmBtn)calmBtn.addEventListener('click',function(){var on=document.body.classList.toggle('calm');try{localStorage.setItem('pc3_calm',on?'1':'0');}catch(e){}});
  // confirm-run modal (overview)
  var runForm=document.getElementById('runForm'), modal=document.getElementById('runModal');
  if(runForm&&modal){
    var txt=document.getElementById('runModalText');
    runForm.addEventListener('submit',function(e){e.preventDefault();
      var n=runForm.getAttribute('data-pending')||'0', slot=runForm.getAttribute('data-first-slot')||'';
      txt.textContent=(n==='0')?'No clips are waiting — a run will clip your input videos, then schedule and upload them.':
        (n+' clip'+(n==='1'?'':'s')+' ready to upload'+(slot?(' · first slot '+slot):'')+'.');
      modal.classList.add('on');});
    document.getElementById('runCancel').addEventListener('click',function(){modal.classList.remove('on');});
    document.getElementById('runConfirm').addEventListener('click',function(){modal.classList.remove('on');runForm.submit();});
    modal.addEventListener('click',function(e){if(e.target===modal)modal.classList.remove('on');});
  }
})();
</script>"""

# index-numbered nav
V3_PILLS = [
    ("overview", "/overview", "Overview", "01"),
    ("stats", "/stats", "Stats", "02"),
    ("tiktok", "/tiktok-candidates", "TikTok", "03"),
    ("tiktokstats", "/tiktok-stats", "TikTok Stats", "04"),
    ("tracker", "/tracker", "Tracker", "05"),
    ("experiment", "/experiment", "Experiment", "06"),
]
FOLIO_NO = {"overview": "01", "stats": "02", "tiktok": "03", "tiktokstats": "04",
            "tracker": "05", "experiment": "06", "dsci": "02·B"}


def _v3_mast(active: str) -> str:
    links = "".join(
        f'<a class="{"on" if (k == active or (active == "dsci" and k == "stats")) else ""}" href="{href}">'
        f'<span class="no">{no}</span>{html.escape(lbl)}</a>'
        for k, href, lbl, no in V3_PILLS
    )
    return (
        '<header class="mast" id="mast">'
        '<a class="wordmark" href="/"><span class="w">Piano<b>Clip</b></span>'
        '<span class="tag">Studio Ledger · v3</span></a>'
        f'<nav class="idxnav">{links}</nav>'
        '<div class="mast-right">'
        '<button class="calmbtn" id="calmBtn" type="button" title="Calm mode">Calm</button>'
        '<a class="homelink" href="/">Back to site</a></div>'
        '</header>'
    )


def v3_page(active: str, kicker: str, head_html: str, standfirst: str, body: str,
            colophon: str = "", head_extra: str = "", actions: str = "", live: bool = True) -> str:
    no = FOLIO_NO.get(active, "—")
    amp = '<span class="amp">.</span>'
    folio = (
        '<header class="folio wrap"><div class="folio-grid">'
        f'<div class="bignum reveal in">{no}{amp}</div>'
        '<div class="mid">'
        f'<div class="kicker reveal in">{html.escape(kicker)}</div>'
        f'<h1 class="head reveal in z1">{head_html}</h1>'
        + (f'<p class="standfirst reveal in z2">{standfirst}</p>' if standfirst else '')
        + (f'<div class="folio-actions reveal in z2">{actions}</div>' if actions else '')
        + '</div>'
        + (f'<div class="colophon reveal in z1">{colophon}</div>' if colophon else '<div></div>')
        + '</div><div class="folio-rule"></div></header>'
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>PianoClip Ledger — {html.escape(_strip(head_html))}</title>'
        + FONT_HEAD + STYLE_V3 + head_extra
        + '</head><body>'
        + '<div id="progress"></div>'
        + _v3_mast(active) + folio
        + '<main class="wrap">' + body + '</main>'
        + '<div class="colofoot">PianoClip · Dashboard v3 · Felt Index · review build</div>'
        + _busy_autoreload() + V3_MOTION + (d.LIVE_SCRIPT if live else "") + '</body></html>'
    )


def _strip(s: str) -> str:
    import re
    return re.sub(r"<[^>]+>", "", s)


def _busy_autoreload() -> str:
    if d.RUN_STATE.get("running") or d.RUN_STATE.get("stats_running"):
        return '<noscript><meta http-equiv="refresh" content="7"></noscript>'
    return ""


# ---------------------------------------------------------------------------
#  Engraved chart helpers (ink + rationed ember, almanac style)
# ---------------------------------------------------------------------------
def v3_bars(labels: list, data: list, height: int = 210) -> str:
    n = len(data)
    if not n:
        return '<div class="sub">No data recorded yet.</div>'
    maxv = max(data) or 1
    w = 760
    top, bot = 12, 26
    plot = height - top - bot
    gap = 6
    bw = (w - gap * (n - 1)) / n
    peak = data.index(maxv)
    # gridlines at 25/50/75/100%
    grid = "".join(
        f'<line class="gridline" x1="0" y1="{top + plot - plot*f:.1f}" x2="{w}" y2="{top + plot - plot*f:.1f}"/>'
        for f in (0.25, 0.5, 0.75, 1.0)
    )
    bars, lbls = [], []
    for i, v in enumerate(data):
        bh = max(1.5, v / maxv * plot)
        x = i * (bw + gap)
        y = top + plot - bh
        cls = "barfill ember" if i == peak else "barfill"
        bars.append(f'<rect class="{cls}" x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="2"/>')
        if n <= 20:
            lbls.append(f'<text class="axis" x="{x + bw/2:.1f}" y="{height - 8}" text-anchor="middle">{html.escape(str(labels[i]))}</text>')
    baseline = f'<line class="baseline" x1="0" y1="{top + plot:.1f}" x2="{w}" y2="{top + plot:.1f}"/>'
    return (f'<div class="chart"><svg viewBox="0 0 {w} {height}" preserveAspectRatio="none" style="height:{height}px">'
            + grid + "".join(bars) + baseline + "".join(lbls) + '</svg></div>')


def v3_spark(values: list, w: int = 118, h: int = 30) -> str:
    if not values or len(values) < 2:
        return ""
    mx = max(values) or 1
    step = w / (len(values) - 1)
    pts = " ".join(f"{i*step:.1f},{h - (v/mx)*(h-4) - 2:.1f}" for i, v in enumerate(values))
    return f'<svg class="spark" width="{w}" height="{h}" viewBox="0 0 {w} {h}"><path d="M{pts.replace(" ", " L")}"/></svg>'


# ===========================================================================
#  TAB 01 — OVERVIEW
# ===========================================================================
def render_overview() -> str:
    status = d.build_status()
    latest_rows = d.latest_video_stats()
    total_views = sum(d.parse_stat_int(r.get("view_count", "")) for r in latest_rows)
    hours = d.best_posting_hours()
    best_hour = str(hours[0]["hour"]) if hours else "—"
    delta = d._today_views_delta()
    running = bool(status["run"]["running"])
    stats_running = bool(status["run"].get("stats_running"))
    input_count = int(status["input_count"])
    clip_count = int(status["clip_count"])
    uploaded_today = d._uploaded_today_count()

    now = datetime.now(ZoneInfo(config.TIMEZONE))
    future = sorted(
        [r for r in d.build_queue_rows() if (p := d.parse_iso_datetime(r.get("scheduled_publish_time", ""))) and p > now],
        key=lambda r: d.parse_iso_datetime(r.get("scheduled_publish_time", "")),
    )
    next_post = html.escape(future[0]["display_time"]) if future else "None scheduled"

    rows1d = d.chart_view_gains("1d")
    chart = v3_bars([str(r.get("label", "")) for r in rows1d], [int(r.get("views", 0)) for r in rows1d], height=210)

    log_lines = d.live_dashboard_log_lines(40)
    log_html = "".join(
        f'<div class="ln {d._log_line_class(l[8:].lstrip())}"><span class="t">{html.escape(l[:5])}</span>'
        f'{html.escape(d._pretty_log_message(l[8:180].lstrip()))}</div>'
        for l in log_lines
    ) or '<div class="skel" style="width:82%"></div><div class="skel" style="width:64%"></div><div class="skel" style="width:73%"></div>'

    pending = d.count_pending_clips()
    try:
        first_slot = d.format_queue_time(d.generate_schedule(1)[0].isoformat()) if pending else ""
    except Exception:
        first_slot = ""
    quota = d.quota_status()
    quota_pct = min(100, round(int(quota["used"]) / int(quota["cap"]) * 100))
    if quota["exhausted"]:
        quota_txt = f'{quota["used"]}/{quota["cap"]} · limit hit'; quota_cls = " hot"
    elif int(quota["remaining"]) <= max(1, int(quota["cap"]) // 10):
        quota_txt = f'{quota["used"]}/{quota["cap"]} · {quota["remaining"]} left'; quota_cls = " warn"
    else:
        quota_txt = f'{quota["used"]}/{quota["cap"]} · {quota["remaining"]} left'; quota_cls = ""
    busy = running or stats_running

    run_progress = (
        f'<div class="runprog{" on" if busy else ""}" id="runProg">'
        '<div class="track"><div class="fill indet" id="runFill"></div></div>'
        '<div class="lbl"><span id="runLabel">'
        + ("Run in progress…" if running else ("Refreshing YouTube stats…" if stats_running else ""))
        + '</span><form class="inline" action="/stop" method="post" data-owner-only id="stopForm"'
        + ('' if running else ' style="display:none"') +
        '><input type="hidden" name="redirect_to" value="/overview">'
        '<button class="btn stop sm" type="submit">■ Stop</button></form></div></div>'
    )
    quota_meter = (
        '<div class="quota" data-owner-only><div class="qrow"><span class="ql">Uploads today</span>'
        f'<span class="qv{quota_cls}" id="quotaTxt">{quota_txt}</span></div>'
        f'<div class="track"><div class="fill{" hot" if quota["exhausted"] else ""}" id="quotaFill" style="width:{quota_pct}%"></div></div></div>'
    )
    play = '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>'
    upload_form = (
        '<form id="upform" class="upzone" action="/upload" method="post" enctype="multipart/form-data" data-owner-only>'
        '<input type="hidden" name="upload_action" value="upload_and_clip">'
        '<input id="upfile" type="file" name="videos" accept=".mp4,.mov" multiple style="font-family:var(--mono);color:var(--muted);font-size:11px;margin-bottom:12px"><br>'
        '<button class="btn primary" type="submit">Upload &amp; clip</button>'
        '<div id="upprog" style="display:none;margin-top:12px">'
        '<div style="height:7px;border-radius:5px;background:var(--paper-2);overflow:hidden;border:1px solid var(--line)">'
        '<div id="upbar" style="height:100%;width:0%;background:var(--ember);transition:width .15s"></div></div>'
        '<div id="upmsg" class="sub" style="margin-top:7px;font-family:var(--mono);font-size:11px">Uploading… 0%</div></div></form>'
    )
    log_feed = (
        '<div class="logwrap" data-owner-only><div class="logbar"><span class="ll">Live activity ledger</span>'
        '<span class="lastrun" id="lastRun"></span><button type="button" id="logFullBtn">Expand</button></div>'
        f'<div class="log" id="liveLog">{log_html}</div></div>'
    )
    confirm_modal = (
        '<div class="modal-back" id="runModal" data-owner-only><div class="modal"><h3>Start Clip + Upload?</h3>'
        '<p class="sub" id="runModalText"></p><div class="modal-actions">'
        '<button class="btn ghost" type="button" id="runCancel">Cancel</button>'
        '<button class="btn primary" type="button" id="runConfirm">Yes, start the run</button></div></div></div>'
    )

    body = (
        '<section class="grid g-2 reveal">'
        '<div class="leaf"><div class="leaf-h"><span class="lbl"><span class="no">A.01</span>Total channel views</span>'
        '<span class="note">public clips</span></div>'
        f'<div class="bignumber" data-live="total_views">{total_views:,}</div>'
        f'<div class="figd" style="margin-top:12px">+<span class="up" data-live="today_views">{delta:,}</span> overnight · '
        f'peak hour <b style="color:var(--ember)">{html.escape(best_hour)}</b> · today’s gains ↓</div>'
        f'<div style="margin-top:18px">{chart}</div></div>'
        '<div class="leaf"><div class="leaf-h"><span class="lbl"><span class="no">A.02</span>Live activity</span></div>'
        + run_progress + quota_meter
        + '<div class="now-card"><div class="big-np">' + play + '</div>'
        f'<div><b style="font-family:var(--serif);font-size:16px;font-weight:500" id="liveState">'
        f'{"Pipeline running…" if running else ("Refreshing YouTube stats…" if stats_running else "Pipeline idle · ready")}</b>'
        '<div class="sub" style="margin-top:2px">Drop videos in input, then Clip + Upload</div></div></div>'
        + upload_form + log_feed + '</div></section>'
        '<section class="ledger reveal mt">'
        f'<div class="cell"><div class="lbl"><span class="no">B.01</span>Input videos</div><div class="fig" data-live="input_count">{input_count}</div></div>'
        f'<div class="cell"><div class="lbl"><span class="no">B.02</span>Clips ready</div><div class="fig" data-live="clip_count">{clip_count:,}</div></div>'
        f'<div class="cell"><div class="lbl"><span class="no">B.03</span>Next post</div><div class="fig" style="font-size:19px" data-live-text="next_post">{next_post}</div></div>'
        f'<div class="cell"><div class="lbl"><span class="no">B.04</span>Uploaded today</div><div class="fig ember" data-live="uploaded_today">{uploaded_today}</div></div>'
        '</section>'
        + confirm_modal + d.UPLOAD_PROGRESS_SCRIPT
    )
    pill_label = "Running" if running else ("Refreshing stats…" if stats_running else "Ready")
    status_pill = f'<span class="statuspill"><span class="d"></span><span id="livePill">{pill_label}</span></span>'
    actions = status_pill + (
        f'<form class="inline" action="/run" method="post" data-owner-only id="runForm" '
        f'data-pending="{len(pending)}" data-first-slot="{html.escape(first_slot)}">'
        '<input type="hidden" name="redirect_to" value="/overview">'
        '<button class="btn primary" type="submit">Clip + Upload</button></form>'
        '<form class="inline" action="/refresh-stats" method="post" data-owner-only><input type="hidden" name="redirect_to" value="/overview">'
        '<button class="btn ghost" type="submit">Refresh</button></form>'
    )
    colophon = f'{datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%b %d, %Y")}<br><b>Week {d.experiment_week()}</b> of {config.PROJECT_TOTAL_WEEKS}'
    return v3_page(
        "overview", "Section 01 — Mission Control",
        "The whole studio, <em>on one leaf.</em>",
        "Every clip is a small experiment. This is the control desk where the render, the numbers, and the next post are recorded together.",
        body, colophon=colophon, actions=actions,
    )


# ===========================================================================
#  TAB 02 — YOUTUBE STATS
# ===========================================================================
def render_stats_page(selected_range: str = "1d", *_ignore, **_kw) -> str:
    latest_rows = d.latest_video_stats()
    total_views = sum(d.parse_stat_int(r.get("view_count", "")) for r in latest_rows)
    total_likes = sum(d.parse_stat_int(r.get("like_count", "")) for r in latest_rows)
    total_comments = sum(d.parse_stat_int(r.get("comment_count", "")) for r in latest_rows)
    engagement = ((total_likes + total_comments) / total_views * 100) if total_views else 0.0
    tracked = len(latest_rows)
    delta = d._today_views_delta()
    uploads = d.count_upload_records()
    clips_ready = int(d.build_status()["clip_count"])
    uploaded_today = d._uploaded_today_count()

    rows1w = d.chart_view_gains("1w")
    wdata = [int(r.get("views", 0)) for r in rows1w]
    chart = v3_bars([str(r.get("label", "")) for r in rows1w], wdata, height=230)

    ledger = (
        '<section class="ledger reveal">'
        f'<div class="cell"><div class="lbl"><span class="no">01</span>Total views</div><div class="fig" data-live="total_views">{total_views:,}</div>'
        f'<div class="figd"><span class="up">▲ <span data-live="today_views">{delta:,}</span></span> today {v3_spark(wdata)}</div></div>'
        f'<div class="cell"><div class="lbl"><span class="no">02</span>Tracked clips</div><div class="fig">{tracked:,}</div>'
        f'<div class="figd"><span data-live="clip_count">{clips_ready:,}</span> clips ready</div></div>'
        f'<div class="cell"><div class="lbl"><span class="no">03</span>Upload records</div><div class="fig" data-live="upload_records">{uploads:,}</div>'
        f'<div class="figd"><span class="up">▲ <span data-live="uploaded_today">{uploaded_today}</span></span> today {v3_spark(d._uploads_last_7_days())}</div></div>'
        f'<div class="cell"><div class="lbl"><span class="no">04</span>Engagement</div><div class="fig ember">{engagement:.2f}%</div>'
        f'<div class="figd">{total_likes:,} likes · {total_comments:,} comments</div></div>'
        '</section>'
    )

    ranked = sorted(latest_rows, key=lambda r: d.parse_stat_int(r.get("view_count", "")), reverse=True)[:6]
    top_rows = "".join(
        f'<div class="rline"><div class="rk">{i:02d}</div><div class="nm"><b>{d._cap(r.get("title", ""), r.get("clip_filename", ""))}</b>'
        f'<small>{html.escape(r.get("clip_filename", ""))}</small></div>'
        f'<div class="nu"><b>{d.parse_stat_int(r.get("view_count", "")):,}</b><small>{d.parse_stat_int(r.get("like_count", "")):,} likes</small></div></div>'
        for i, r in enumerate(ranked, 1)
    ) or '<p class="sub">No ranked videos yet.</p>'

    hours = d.best_posting_hours()[:8]
    maxv = max((float(h["average_views"]) for h in hours), default=1) or 1
    hcols = "".join(
        f'<div class="hcol {"best" if i == 0 else ""}"><div class="hv">{float(h["average_views"]):,.0f}</div>'
        f'<div class="bar" style="height:{max(6, round(float(h["average_views"]) / maxv * 100))}%"></div>'
        f'<div class="hh">{html.escape(str(h["hour"]))}</div></div>'
        for i, h in enumerate(hours)
    ) or '<p class="sub">No hourly data yet.</p>'

    from collections import Counter
    qrows = d.build_queue_rows()
    counts = Counter(d.queue_status(r.get("status", ""), r.get("scheduled_publish_time", "")) for r in qrows)
    now = datetime.now(ZoneInfo(config.TIMEZONE))
    upcoming = sorted(
        [r for r in qrows if (p := d.parse_iso_datetime(r.get("scheduled_publish_time", ""))) and p > now],
        key=lambda r: d.parse_iso_datetime(r.get("scheduled_publish_time", "")),
    )[:8]
    qlog = "".join(
        f'<div class="rline"><div class="rk">{i + 1:02d}</div>'
        f'<div class="nm"><b>{d._cap(r.get("title", ""), r.get("clip_filename", ""))}</b><small>{html.escape(r.get("clip_filename", ""))}</small></div>'
        f'<div class="tm">{html.escape(r.get("display_time", ""))}</div><span class="tagpill">Scheduled</span></div>'
        for i, r in enumerate(upcoming)
    ) or '<p class="sub">Nothing scheduled ahead.</p>'

    body = (
        ledger
        + '<section class="grid g-2 reveal mt">'
        f'<div class="leaf hoverable"><div class="leaf-h"><h3 class="lh">Views gained</h3><span class="note">last 7 days</span></div>{chart}</div>'
        f'<div class="leaf hoverable"><div class="leaf-h"><h3 class="lh">Top performers</h3><span class="note">by views</span></div><div class="rows">{top_rows}</div></div></section>'
        '<section class="leaf hoverable reveal mt"><div class="leaf-h"><h3 class="lh">Best posting hours</h3>'
        '<span class="note">tallest = most avg views</span></div>'
        f'<div class="hours">{hcols}</div></section>'
        '<section class="leaf hoverable reveal mt"><div class="leaf-h"><h3 class="lh">Upcoming queue</h3>'
        f'<span class="note">{counts.get("uploaded", 0)} uploaded · {counts.get("scheduled", 0)} scheduled</span></div>'
        f'<div class="rows">{qlog}</div></section>'
    )
    actions = (
        '<a class="btn ghost" href="/data-science">Data-Science Tracker</a>'
        '<form class="inline" action="/refresh-stats" method="post" data-owner-only><input type="hidden" name="redirect_to" value="/stats">'
        '<button class="btn primary" type="submit">Refresh Stats</button></form>'
    )
    return v3_page(
        "stats", "Section 02 — Performance",
        "Where &amp; when clips <em>actually land.</em>",
        "The same figures that drive every decision, drawn straight from the channel — nothing hidden, nothing embellished.",
        body, colophon="Source<br><b>YouTube Data API</b>", actions=actions,
    )


# ===========================================================================
#  TAB 03 — TIKTOK CANDIDATES
# ===========================================================================
TIKTOK_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M9 18V5l3-1v10"/><circle cx="6" cy="18" r="3"/><path d="M14 7c1.5 2 4 2.5 6 2.5"/></svg>'
DL_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0l-4-4m4 4l4-4"/><path d="M4 17v2a2 2 0 002 2h12a2 2 0 002-2v-2"/></svg>'


def render_tiktok_candidates_page(selected_date: str = "") -> str:
    _ = selected_date
    today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
    cls = ["gold", "silver", "bronze"]
    rankw = ["First", "Second", "Third"]
    tiktok_connected = tiktok.is_connected()

    def download_btn(fn: str) -> str:
        if not fn:
            return ''
        if not (config.CLIPS_DIR / fn).exists():
            return '<div class="sub" style="margin-top:10px;font-family:var(--mono);font-size:10px">clip file not on disk</div>'
        return (f'<a class="btn ghost sm" href="/clips/{quote(fn)}" download '
                'style="width:100%;justify-content:center;margin-top:10px">' + DL_ICON + 'Download clip</a>')

    def post_btn(fn: str, caption: str, compact: bool = False) -> str:
        if not fn or not (config.CLIPS_DIR / fn).exists():
            return ''
        label = 'Send' if compact else 'Send to TikTok'
        icon = '' if compact else TIKTOK_ICON
        btn_style = 'padding:6px 11px;font-size:10.5px' if compact else 'width:100%;justify-content:center'
        if not tiktok_connected:
            a_style = btn_style if compact else 'width:100%;justify-content:center;margin-top:8px'
            return (f'<a class="btn sm" data-owner-only href="/tiktok/connect" style="{a_style}" '
                    f'title="Connect your TikTok account first">{icon}{label}</a>')
        wrap_style = 'display:inline' if compact else 'margin-top:8px;width:100%'
        return (
            f'<form class="inline" action="/tiktok/post" method="post" data-owner-only '
            "onsubmit=\"return confirm('Send this clip to your TikTok inbox as a draft? "
            "You will finish the caption and post it from the TikTok app.');\" "
            f'style="{wrap_style}">'
            f'<input type="hidden" name="clip_filename" value="{html.escape(fn)}">'
            f'<input type="hidden" name="caption" value="{html.escape(caption)}">'
            f'<button class="btn primary sm" type="submit" style="{btn_style}">{icon}{label}</button></form>'
        )

    def caption_box(title: str, fn: str, compact: bool = False) -> str:
        cap = d.tiktok_caption(title, fn)
        cap_attr = html.escape(cap)
        copy_js = ("navigator.clipboard.writeText(this.getAttribute('data-cap'));"
                   "var t=this.textContent;this.textContent='Copied';"
                   "setTimeout(function(b){return function(){b.textContent=t}}(this),1300);")
        if compact:
            return (f'<button class="btn sm" type="button" data-owner-only data-cap="{cap_attr}" '
                    f'style="padding:6px 11px;font-size:10.5px" onclick="{copy_js}">Copy caption</button>')
        preview = html.escape(cap.replace("\n\n", "  "))
        return (
            f'<div class="capbox" data-owner-only><div class="cap">{preview}</div>'
            f'<button class="btn ghost sm" type="button" data-cap="{cap_attr}" '
            f'style="width:100%;justify-content:center" onclick="{copy_js}">Copy caption</button></div>'
        )

    all_days = d.tiktok_candidate_days()
    blocks = []
    for day in all_days:
        try:
            dd = datetime.fromisoformat(str(day["date"])).date()
        except ValueError:
            continue
        if (today - dd).days > 6:
            continue
        cand = list(day["candidates"])[:3]
        pods = []
        for i, c in enumerate(cand):
            title = d._cap(str(c["title"]), str(c["clip_filename"]))
            fn = str(c["clip_filename"])
            pods.append(
                f'<div class="pod {cls[i]}"><div class="rank">{rankw[i]} · {int(c["views"]):,} views</div>'
                f'<div class="w">{title}</div><div class="c">{html.escape(fn)}</div>'
                f'<div class="met"><b>{int(c["views"]):,}</b> views · <b>{int(c["likes"]):,}</b> likes</div>'
                f'{download_btn(fn)}{post_btn(fn, d._clean_title(str(c["title"]), fn))}{caption_box(str(c["title"]), fn)}</div>'
            )
        while len(pods) < 3:
            pods.append('<div class="pod"><div class="met sub">—</div></div>')
        ordered = pods[1] + pods[0] + pods[2]
        age = (today - dd).days
        qualifier = "Today" if age == 0 else ("Yesterday" if age == 1 else dd.strftime("%A"))
        blocks.append(
            f'<div class="dayblock reveal"><div class="dh"><b>{html.escape(qualifier)}</b> {html.escape(d.format_stats_date(str(day["date"])))}</div>'
            f'<div class="podium">{ordered}</div></div>'
        )

    grid = "".join(blocks) or '<div class="leaf"><div class="placeholder"><h3>No candidates in the past week</h3><div>Once clips have 24h of stats they appear here.</div></div></div>'

    how_panel = (
        '<div class="leaf infopanel reveal"><div class="tx"><h3>Post them yourself, one tap at a time</h3>'
        '<span class="sub">Open the TikTok upload page and log in, then <b>Download clip</b> on any winner below '
        'and drag the file in. You decide what goes live — nothing posts automatically.</span></div>'
        '<a class="btn primary" href="https://www.tiktok.com/tiktokstudio/upload" target="_blank" rel="noopener">' + TIKTOK_ICON + 'Open TikTok Upload</a></div>'
    )

    banner = ''
    if d.TIKTOK_RESULT.get("error"):
        banner = f'<div class="banner err" data-owner-only><b style="color:var(--bad)">{html.escape(d.TIKTOK_RESULT["error"])}</b></div>'
    elif d.TIKTOK_RESULT.get("message"):
        banner = f'<div class="banner ok" data-owner-only><b style="color:var(--ok)">{html.escape(d.TIKTOK_RESULT["message"])}</b></div>'

    if tiktok_connected:
        who = html.escape(tiktok.connected_display().get("display_name") or "your TikTok account")
        connect_panel = (
            '<div class="leaf infopanel reveal" data-owner-only><div class="tx">'
            f'<h3>Connected as {who} · draft upload is on</h3>'
            '<span class="sub">Hit <b>Send to TikTok</b> on any winner and it uploads to your TikTok app as a '
            '<b>draft</b> — open TikTok, add a caption and post it when you want. Nothing goes live until you post it.</span></div>'
            '<a class="btn ghost" href="/tiktok/disconnect">Disconnect</a></div>'
        )
    else:
        connect_panel = (
            '<div class="leaf infopanel reveal" data-owner-only><div class="tx"><h3>Connect your TikTok account</h3>'
            '<span class="sub">Authorize once to turn on one-click draft posting from this page. '
            f'Callback in use: <code>{html.escape(tiktok.redirect_uri())}</code></span></div>'
            '<a class="btn primary" href="/tiktok/connect">' + TIKTOK_ICON + 'Connect TikTok</a></div>'
        )

    arch_days = []
    for day in all_days:
        cands = list(day["candidates"])[:5]
        if not cands:
            continue
        try:
            day_label = datetime.fromisoformat(str(day["date"])).date().strftime("%a · %b %d, %Y")
        except ValueError:
            day_label = str(day["date"])
        rws = []
        for i, c in enumerate(cands):
            fn = str(c["clip_filename"])
            title = html.escape(d._clean_title(str(c["title"]), fn))
            exists = bool(fn) and (config.CLIPS_DIR / fn).exists()
            if exists:
                dl = f'<a class="btn ghost sm" href="/clips/{quote(fn)}" download style="padding:6px 11px;font-size:10.5px">Download</a>'
                post = post_btn(fn, d._clean_title(str(c["title"]), fn), compact=True)
                cap = caption_box(str(c["title"]), fn, compact=True)
            else:
                dl = '<span class="sub" style="font-family:var(--mono);font-size:10px">no file</span>'; post = ''; cap = ''
            rws.append(
                '<div class="rline"><div class="rk">' + f'{i + 1:02d}</div>'
                f'<div class="nm"><b>{title}</b></div>'
                f'<div class="tm">{int(c["views"]):,} views · {int(c["likes"]):,} likes</div>'
                f'<span style="display:flex;gap:6px;flex-shrink:0">{dl}{post}{cap}</span></div>'
            )
        arch_days.append(
            f'<div class="dh" style="margin-top:16px;font-family:var(--mono);font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted)">{html.escape(day_label)}</div>'
            + '<div class="rows">' + ''.join(rws) + '</div>'
        )
    archive = ''
    if arch_days:
        archive = (
            '<details class="leaf reveal" style="margin-top:20px"><summary style="cursor:pointer;font-family:var(--serif);font-weight:500;font-size:17px">'
            'All past candidates — top 5 per day, full history</summary>'
            '<div class="sub" style="margin:8px 0 4px">Every winner ever — post any of them with one tap. Collapsed by default.</div>'
            + ''.join(arch_days) + '</details>'
        )

    body = banner + connect_panel + how_panel + grid + archive
    actions = (
        '<a class="btn ghost" href="https://www.tiktok.com/tiktokstudio/upload" target="_blank" rel="noopener">' + TIKTOK_ICON + 'Open TikTok</a>'
        '<a class="btn ghost" href="/tiktok-candidates.csv">' + DL_ICON + 'CSV</a>'
    )
    return v3_page(
        "tiktok", "Section 03 — Cross-post",
        "The daily <em>podium.</em>",
        "Each day's strongest clips, staged with a caption already written — download a winner and post it to TikTok yourself.",
        body, colophon="Ranked by<br><b>24h views</b>", actions=actions,
    )


# ===========================================================================
#  TAB 04 — TIKTOK STATS
# ===========================================================================
def render_tiktok_stats_page() -> str:
    connected = tiktok.is_connected()
    snap = d.read_tiktok_video_stats()
    videos = list(snap.get("videos", []) or [])
    videos.sort(key=lambda v: d._tt_int(v.get("view_count")), reverse=True)

    banner = ''
    if d.TIKTOK_RESULT.get("error"):
        banner = f'<div class="banner err" data-owner-only><b style="color:var(--bad)">{html.escape(d.TIKTOK_RESULT["error"])}</b></div>'
    elif d.TIKTOK_RESULT.get("message"):
        banner = f'<div class="banner ok" data-owner-only><b style="color:var(--ok)">{html.escape(d.TIKTOK_RESULT["message"])}</b></div>'

    if not connected:
        body = banner + (
            '<div class="leaf reveal"><div class="placeholder"><h3>Connect TikTok to see your stats</h3>'
            '<div>Once your TikTok account is connected, refresh to pull view, like, comment and share counts for the '
            'videos you have posted. This data is stored separately from your YouTube stats.</div>'
            '<a class="btn primary" data-owner-only href="/tiktok/connect" style="margin-top:16px">' + TIKTOK_ICON + 'Connect TikTok</a></div></div>'
        )
        return v3_page("tiktokstats", "Section 04 — TikTok analytics",
                       "Your TikTok numbers, <em>on their own leaf.</em>",
                       "Views, likes and engagement on the clips you have posted to TikTok — kept separate from your YouTube data.",
                       body, colophon="Source<br><b>TikTok API</b>")

    tot_views = sum(d._tt_int(v.get("view_count")) for v in videos)
    tot_likes = sum(d._tt_int(v.get("like_count")) for v in videos)
    tot_comments = sum(d._tt_int(v.get("comment_count")) for v in videos)
    tot_shares = sum(d._tt_int(v.get("share_count")) for v in videos)
    ledger = (
        '<section class="ledger c5 reveal">'
        f'<div class="cell"><div class="lbl"><span class="no">01</span>Posts</div><div class="fig">{len(videos):,}</div></div>'
        f'<div class="cell"><div class="lbl"><span class="no">02</span>Views</div><div class="fig ember">{tot_views:,}</div></div>'
        f'<div class="cell"><div class="lbl"><span class="no">03</span>Likes</div><div class="fig">{tot_likes:,}</div></div>'
        f'<div class="cell"><div class="lbl"><span class="no">04</span>Comments</div><div class="fig">{tot_comments:,}</div></div>'
        f'<div class="cell"><div class="lbl"><span class="no">05</span>Shares</div><div class="fig">{tot_shares:,}</div></div>'
        '</section>'
    )

    if videos:
        rws = []
        for v in videos:
            raw_title = str(v.get("title") or v.get("video_description") or "").strip()
            title = html.escape(raw_title[:80] or "(no caption)")
            url = html.escape(str(v.get("share_url") or "#"))
            try:
                ct = d._tt_int(v.get("create_time"))
                posted = datetime.fromtimestamp(ct, ZoneInfo(config.TIMEZONE)).strftime("%b %d, %Y") if ct else "—"
            except (ValueError, OSError, OverflowError):
                posted = "—"
            rws.append(
                '<tr>'
                f'<td style="max-width:340px;white-space:normal"><a href="{url}" target="_blank" rel="noopener">{title}</a></td>'
                f'<td><b>{d._tt_int(v.get("view_count")):,}</b></td>'
                f'<td>{d._tt_int(v.get("like_count")):,}</td><td>{d._tt_int(v.get("comment_count")):,}</td>'
                f'<td>{d._tt_int(v.get("share_count")):,}</td><td class="clip">{posted}</td></tr>'
            )
        table = (
            '<section class="leaf reveal mt" style="padding:0"><div class="leaf-h" style="padding:22px 24px 0"><h3 class="lh">Your TikTok videos</h3>'
            '<span class="note">sorted by views</span></div><div class="tblwrap" style="border:none;margin-top:14px">'
            '<table class="data"><thead><tr><th>Video</th><th>Views</th><th>Likes</th><th>Comments</th><th>Shares</th><th>Posted</th></tr></thead>'
            f'<tbody>{"".join(rws)}</tbody></table></div></section>'
        )
    else:
        table = ('<section class="leaf reveal mt"><div class="placeholder"><h3>No TikTok videos yet</h3>'
                 '<div>Once you have posted clips to this account, hit <b>Refresh TikTok stats</b>. Only public posts show up here.</div></div></section>')

    fetched_note = ''
    if snap.get("fetched_at"):
        try:
            ft = datetime.fromisoformat(snap["fetched_at"]).strftime("%b %d, %Y %I:%M %p")
            fetched_note = f'<div class="sub reveal" style="margin-top:14px;font-family:var(--mono)">Last refreshed {html.escape(ft)}</div>'
        except ValueError:
            pass

    body = banner + ledger + table + fetched_note
    actions = ('<form class="inline" action="/tiktok-stats/refresh" method="post" data-owner-only>'
               '<button class="btn primary" type="submit">Refresh TikTok stats</button></form>')
    return v3_page("tiktokstats", "Section 04 — TikTok analytics",
                   "Your TikTok numbers, <em>on their own leaf.</em>",
                   "Views, likes and engagement on the clips you have posted to TikTok — separate from your YouTube data.",
                   body, colophon="Source<br><b>TikTok API</b>", actions=actions)


# ===========================================================================
#  TAB 05 — VIDEO TRACKER
# ===========================================================================
def render_tracker_page() -> str:
    clips = d._recent_tracker_clips(14)
    project = d.summarize_project_dataset(d.read_project_dataset())
    cards = "".join(
        f'<a class="plate" href="https://www.youtube.com/shorts/{html.escape(c["vid"])}" target="_blank" rel="noopener">'
        f'<div class="cov" style="background-image:url(\'https://i.ytimg.com/vi/{html.escape(c["vid"])}/mqdefault.jpg\')">'
        '<span class="pl"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg></span></div>'
        f'<div class="cap"><b>{html.escape(c["caption"])}</b><small>{html.escape(c["clip"])} · {c["views"]:,} views</small></div></a>'
        for c in clips
    ) or '<p class="sub">No uploaded clips yet.</p>'

    body = (
        '<section class="ledger c3 reveal">'
        f'<div class="cell"><div class="lbl"><span class="no">01</span>Clips in library</div><div class="fig">{int(d.build_status()["clip_count"]):,}</div></div>'
        f'<div class="cell"><div class="lbl"><span class="no">02</span>Tracked on YouTube</div><div class="fig">{len(d.latest_video_stats()):,}</div></div>'
        f'<div class="cell"><div class="lbl"><span class="no">03</span>With 24h data</div><div class="fig ember">{project.get("completed_24h", 0):,}</div></div>'
        '</section>'
        '<section class="leaf reveal mt"><div class="leaf-h"><h3 class="lh">Recent clips</h3>'
        '<span class="note">latest 14 · tap a plate to watch</span></div>'
        f'<div class="gal">{cards}</div></section>'
    )
    actions = '<a class="btn ghost" href="/tracker.csv" data-owner-only>' + DL_ICON + 'Download tracker CSV</a>'
    return v3_page("tracker", "Section 05 — Automation records",
                   "Every clip, <em>plated.</em>",
                   "The whole library laid out like an engraver's plates — tap any cover to open it on YouTube.",
                   body, colophon="Newest<br><b>14 uploads</b>", actions=actions)


# ===========================================================================
#  TAB 06 — 12-WEEK EXPERIMENT
# ===========================================================================
def render_experiment_page() -> str:
    wk = d.experiment_week()
    total = config.PROJECT_TOTAL_WEEKS
    octave = "".join(
        f'<div class="okey {"done" if w < wk else ("live" if w == wk else "")}"><span class="n">{w}</span></div>'
        for w in range(1, total + 1)
    )
    pct = min(100, round(wk / total * 100))
    phases = []
    for p in d.EXPERIMENT_PHASES:
        scls, slbl = d.experiment_status(p)
        tags = "".join(f'<span class="tag">{html.escape(t)}</span>' for t in p["tags"])
        open_attr = "open" if scls == "live" else ""
        phases.append(
            f'<details class="phase" {open_attr}><summary><span class="wk">{p["wk"]}</span>'
            f'<div class="pt"><b>{html.escape(p["t"])}</b><small>{p["d"]}</small></div><span class="st {scls}">{slbl}</span></summary>'
            f'<div class="body"><span class="l">Goal</span>{p["goal"]}<span class="l">How we analyze</span>{p["method"]}<div>{tags}</div></div></details>'
        )
    body = (
        '<section class="leaf reveal"><div class="leaf-h"><h3 class="lh">The octave</h3><span class="note">each key is a week</span></div>'
        f'<div class="octave">{octave}</div><div class="prog"><i style="width:{pct}%"></i></div>'
        f'<div class="sub" style="font-family:var(--mono)">Week {wk} of {total} · primary metric: 24h views</div></section>'
        f'<section class="reveal mt">{"".join(phases)}</section>'
    )
    return v3_page("experiment", "Section 06 — Data-Science project",
                   "Twelve weeks, <em>twelve keys.</em>",
                   f"A disciplined experiment played one octave at a time — currently on week {wk} of {total}.",
                   body, colophon=f"Progress<br><b>{pct}%</b>")


# ===========================================================================
#  TAB 02·B — DATA-SCIENCE TRACKER
# ===========================================================================
def render_data_science_page(selected_week: str = "", selected_sort: str = "recent",
                             stats_page: int = 1, selected_range: str = "1d") -> str:
    section = _project_tracker_section(selected_week, selected_sort)
    actions = '<a class="btn ghost" href="/stats">← Back to Stats</a>'
    return v3_page("dsci", "Section 02·B — Experiment data",
                   "Every clip, <em>tagged.</em>",
                   "The full dataset behind the 12-week study — pick a week like a chapter, sort, and export.",
                   section, colophon="Rows<br><b>full dataset</b>", actions=actions)


def _project_tracker_section(selected_week: str, selected_sort: str, base_path: str = "/data-science") -> str:
    rows = d.read_project_dataset()
    show_all = str(selected_week).strip().lower() == "all"
    if not show_all:
        selected_week = d.normalize_project_week(rows, selected_week)
    selected_sort = d.normalize_project_sort(selected_sort)

    def week_href(token: str) -> str:
        return f'{base_path}?project_week={token.replace(" ", "%20")}&project_sort={selected_sort}'

    weeks = d.planned_project_weeks()
    counts: dict = {}
    for r in rows:
        wk = r.get("project_week", "")
        counts[wk] = counts.get(wk, 0) + 1

    def phase_for(label: str) -> str:
        if label == "Week 0":
            return "Pre-project baseline"
        try:
            n = int(label.split()[1])
        except (IndexError, ValueError):
            return ""
        if n <= 2: return "Baseline"
        if n <= 4: return "Posting-time test"
        if n <= 6: return "Caption test"
        if n <= 8: return "Frequency test"
        return "Content type + capstone"

    def arow(key: str, title: str, subtitle: str, count, no: str, is_all=False, future=False) -> str:
        sel = (show_all and is_all) or (not show_all and key == selected_week and not is_all)
        c = "arow" + (" sel" if sel else "") + (" future" if future else "")
        return (f'<a class="{c}" href="{week_href("all" if is_all else key)}"><span class="an">{no}</span>'
                f'<div class="atx"><div class="att">{html.escape(title)}</div><div class="ast">{html.escape(subtitle)}</div></div>'
                f'<span class="acount">{count}</span></a>')

    items = [arow("all", "All weeks", f"Full experiment · {len(rows)} clips", len(rows), "∑", is_all=True)]
    for i, wk in enumerate(weeks, 1):
        c = counts.get(wk, 0)
        future = c == 0
        subtitle = "Upcoming" if future else f"{phase_for(wk)} · {c} clips"
        items.append(arow(wk, wk, subtitle, c, f"{i:02d}", future=future))
    album_list = '<div class="ds-list">' + "".join(items) + '</div>'

    if show_all:
        filtered = list(rows)
    else:
        filtered = [r for r in rows if r.get("project_week") == selected_week] if selected_week else rows
    visible = d.sort_project_rows(filtered, selected_sort)
    total = len(visible)

    columns = [
        ("Week", "project_week", "plain"), ("Clip", "clip_id", "clip"), ("Platform", "platform", "plain"),
        ("Caption", "caption_word", "word"), ("Style", "caption_style", "plain"), ("Group", "posting_time_group", "plain"),
        ("Length", "clip_length_seconds", "secs"), ("Orientation", "video_orientation", "plain"),
        ("Content Type", "content_type", "plain"), ("Live Views", "current_views", "int"),
        ("Live Like Rate", "current_like_rate", "rate"), ("24h Views", "views_24h", "int"),
        ("24h Like Rate", "like_rate_24h", "rate"), ("High Performer", "high_performing", "flag"),
        ("Last Updated", "last_checked_at", "time"),
    ]

    def fmt(kind, value):
        raw = "" if value is None else str(value).strip()
        if raw == "":
            return "—"
        if kind == "int":
            try: return f"{int(float(raw)):,}"
            except ValueError: return html.escape(raw)
        if kind == "rate":
            try: return f"{float(raw) * 100:.2f}%"
            except ValueError: return html.escape(raw)
        if kind == "secs":
            try: return f"{float(raw):.0f}s"
            except ValueError: return html.escape(raw)
        if kind == "flag":
            return "★ Yes" if raw in ("1", "1.0", "True", "true") else "No"
        if kind == "time":
            parsed = d.parse_iso_datetime(raw)
            return parsed.strftime("%b %-d, %-I:%M %p") if parsed else html.escape(raw[:16])
        if kind == "word":
            return html.escape(raw[:22])
        return html.escape(raw)

    trs = []
    for r in visible:
        cells = []
        for _lab, key, kind in columns:
            css = ' class="clip"' if kind == "clip" else (' class="word"' if kind == "word" else "")
            cells.append(f"<td{css}>{fmt(kind, r.get(key, ''))}</td>")
        trs.append("<tr>" + "".join(cells) + "</tr>")
    tbody = "".join(trs) or f'<tr><td colspan="{len(columns)}" class="sub">No rows for this week yet.</td></tr>'
    thead = "".join(f"<th>{html.escape(lab)}</th>" for lab, _k, _kd in columns)
    scope = "all weeks" if show_all else html.escape(str(selected_week))

    downloads = (
        '<div style="display:flex;gap:8px" data-owner-only>'
        '<a class="btn ghost sm" href="/project-data.csv">' + DL_ICON + 'CSV</a>'
        '<a class="btn ghost sm" href="/project-data.xlsx">' + DL_ICON + 'XLSX</a></div>'
    )
    return (
        '<section class="leaf reveal" style="padding:24px"><div class="leaf-h" style="margin-bottom:16px">'
        '<h3 class="lh">Experiment library <span class="note" style="font-weight:400"> · pick a week like a chapter</span></h3>'
        f'<div style="display:flex;align-items:center;gap:14px;flex-wrap:wrap"><span class="sub" style="font-family:var(--mono)">{scope} · {total:,} clips</span>{downloads}</div></div>'
        f'<div class="ds-split">{album_list}'
        f'<div class="ds-scroll"><table class="data"><thead><tr>{thead}</tr></thead><tbody>{tbody}</tbody></table></div></div></section>'
    )


# ===========================================================================
#  Install onto the live handler + serve on :8002
# ===========================================================================
def _install_v3():
    d.render_overview = render_overview
    d.render_stats_page = render_stats_page
    d.render_tiktok_candidates_page = render_tiktok_candidates_page
    d.render_tiktok_stats_page = render_tiktok_stats_page
    d.render_tracker_page = render_tracker_page
    d.render_experiment_page = render_experiment_page
    d.render_data_science_page = render_data_science_page
    # render_dashboard (landing "/") intentionally left untouched.
    d.PORT = 8002


def run_server_v3() -> None:
    _install_v3()
    d.ensure_directories()
    d.configure_logging()
    d.start_snapshot_scheduler()
    server = d.ThreadingHTTPServer((d.HOST, d.PORT), d.DashboardHandler)
    print(f"Dashboard v3 (Felt Index) running at http://localhost:{d.PORT}/  (side-by-side with live :8000 and v2 :8001)")
    print("Press Control+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard v3 stopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    run_server_v3()

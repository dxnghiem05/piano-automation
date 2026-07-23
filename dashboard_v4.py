"""Dashboard v4 — "Lofi Piano Desk".

A ground-up redesign of the ENTIRE PianoClip dashboard — the mission landing
page at "/" AND all seven functional tabs — as one coherent, light, green
system. Served side-by-side with the live dashboard for review.

Design language ("Lofi Piano Desk"):
  · the lofi-study-stream mood (cozy, calm, focused, analog-warm) expressed as
    a clean professional UI — no cartoon scene, no mascot
  · sage / moss / fern greens on warm cream parchment — light and legible,
    never dark-mode, never neon
  · one warm amber "desk lamp" accent (piano wood, brass) used sparingly
  · Sora (display) + Manrope (UI/body/numbers, tabular) — upright, calm sans
  · playable felt-piano keybed hero, drifting dust motes, staggered reveals —
    all honoring prefers-reduced-motion; dense data tabs stay fast and static

This module does NOT touch dashboard.py. It imports the live backend (data
loaders, request handler, routes, TikTok OAuth + posting) from `dashboard`,
reuses every data function verbatim, and only replaces the presentation layer
(styles, page shell, the seven render_* tab functions, and render_dashboard
for the landing page).

Run it on port 8003:   python dashboard_v4.py     (PORT=#### to override)
The live dashboard on localhost:8000 is left completely alone.
"""
from __future__ import annotations

import html
import json
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import config
import dashboard as d
import tiktok_publish as tiktok

V4_PORT = int(os.getenv("PORT", "8003"))

# ---------------------------------------------------------------------------
#  FONTS
# ---------------------------------------------------------------------------
FONT_HEAD_L = (
    '<link rel="icon" href="/favicon.ico" type="image/svg+xml">'
    '<link rel="preconnect" href="https://fonts.googleapis.com">'
    '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
    '<link href="https://fonts.googleapis.com/css2?'
    'family=Sora:wght@400;500;600;700;800&'
    'family=Manrope:wght@400;500;600;700;800&display=swap" rel="stylesheet">'
)

# ---------------------------------------------------------------------------
#  SHARED SHELL CSS  (all seven tabs; the landing page carries its own layer
#  built on the same variables so the whole site reads as one system)
# ---------------------------------------------------------------------------
STYLE_L = r"""<style>
:root{
  /* ground — warm cream parchment, never dark */
  --paper:#eef0df;--paper2:#e6e9d2;
  --card:#f9faf0;--card2:#f1f3e2;--well:#e9ecd8;
  /* greens — sage / moss / fern, the dominant hues */
  --ink:#2b372c;--soft:#5a6b55;--faint:#8a997d;
  --sage:#7e9871;--moss:#54724e;--fern:#3a5a41;--mint:#ccdabb;--leaf:#a7bd93;
  /* the desk lamp — one warm amber/wood accent, used sparingly */
  --amber:#c08240;--lamp:#e2ab63;--wood:#7c5a34;
  --good:#4c8a53;--warn:#a97e2f;--err:#b25b41;
  --line:rgba(72,96,62,.16);--line2:rgba(72,96,62,.34);
  --shadow:0 24px 48px -30px rgba(58,90,65,.38);
  --r:18px;--maxw:1240px;
  --font:'Manrope',-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
  --disp:'Sora',-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
  /* aliases the shared upload/live scripts rely on */
  --green:var(--good);--text:var(--ink);--muted:var(--soft);
}
*{box-sizing:border-box;margin:0;padding:0}
html{scroll-behavior:smooth}
body{background:var(--paper);color:var(--ink);font-family:var(--font);font-weight:500;
  line-height:1.62;-webkit-font-smoothing:antialiased;overflow-x:hidden}
/* the lamp: one warm pool of light on the desk, plus a cool fern wash */
body::before{content:"";position:fixed;inset:0;z-index:0;pointer-events:none;
  background:
    radial-gradient(56vw 42vh at 8% -8%,rgba(226,171,99,.20),transparent 64%),
    radial-gradient(48vw 52vh at 104% 22%,rgba(126,152,113,.16),transparent 66%),
    radial-gradient(70vw 40vh at 50% 112%,rgba(204,218,187,.35),transparent 72%)}
/* paper grain, very quiet */
body::after{content:"";position:fixed;inset:0;z-index:0;pointer-events:none;opacity:.05;
  background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='140' height='140'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.85' numOctaves='2'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)' opacity='.7'/%3E%3C/svg%3E")}
::selection{background:rgba(126,152,113,.35);color:#1c261d}

/* ---- top bar ---- */
.bar{position:sticky;top:14px;z-index:40;display:flex;align-items:center;gap:14px;
  max-width:var(--maxw);margin:14px auto 0;padding:10px 14px;
  background:rgba(249,250,240,.86);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);
  border:1px solid var(--line);border-radius:999px;box-shadow:0 14px 34px -24px rgba(58,90,65,.45)}
.backhome{display:flex;align-items:center;gap:10px;font-family:var(--disp);font-weight:700;
  font-size:15.5px;color:var(--ink);text-decoration:none;letter-spacing:-.01em;white-space:nowrap}
.backhome .dot{width:30px;height:30px;border-radius:9px;display:flex;align-items:center;justify-content:center;
  background:linear-gradient(150deg,#8d6038,#6b4726);box-shadow:inset 0 1px 0 rgba(255,244,220,.35)}
.backhome .dot svg{width:16px;height:16px}
.pills{display:flex;gap:4px;margin-left:auto}
.pills a{color:var(--soft);text-decoration:none;font-size:13.5px;font-weight:700;
  padding:8px 14px;border-radius:999px;transition:.2s;white-space:nowrap}
.pills a:hover{color:var(--fern);background:rgba(126,152,113,.14)}
.pills a.on{background:var(--fern);color:#f2f5e6;box-shadow:0 8px 18px -10px rgba(58,90,65,.6)}
.calmbtn{display:inline-flex;align-items:center;gap:7px;flex:none;background:none;
  border:1px solid var(--line);color:var(--soft);border-radius:999px;
  font:700 12px var(--font);padding:7px 13px;cursor:pointer;transition:.18s}
.calmbtn:hover{color:var(--fern);background:rgba(126,152,113,.12)}
.calmbtn.on{background:rgba(192,130,64,.16);color:var(--wood);border-color:transparent}
.calmbtn svg{width:13px;height:13px}

/* ---- page frame ---- */
.page{max-width:var(--maxw);margin:0 auto;padding:26px 22px 90px;position:relative;z-index:2}
.topline{display:flex;justify-content:space-between;align-items:flex-end;gap:18px;flex-wrap:wrap;margin-bottom:6px}
.eyebrow{font-size:11.5px;font-weight:800;letter-spacing:.14em;text-transform:uppercase;color:var(--sage);margin-bottom:6px}
.h2{font-family:var(--disp);font-weight:700;font-size:clamp(26px,3.4vw,34px);letter-spacing:-.02em;line-height:1.12}
.sub{color:var(--soft);font-size:13.5px;font-weight:500;margin-top:4px}
.sub b{color:var(--ink)}
.top-actions{display:flex;gap:10px;align-items:center;flex-wrap:wrap}

/* ---- cards / rows ---- */
.mt{margin-top:18px}
.row{display:grid;gap:16px}
.r-2{grid-template-columns:1.35fr 1fr}
.r-4{grid-template-columns:repeat(4,1fr)}
@media(max-width:980px){.r-2,.r-4{grid-template-columns:1fr 1fr}}
@media(max-width:640px){.r-2,.r-4{grid-template-columns:1fr}}
.panel{background:var(--card);border:1px solid var(--line);border-radius:var(--r);
  padding:24px;box-shadow:0 16px 36px -30px rgba(58,90,65,.35)}
.panel h3{font-family:var(--disp);font-weight:700;font-size:16.5px;letter-spacing:-.01em;margin-bottom:12px}
.panel h3 small{color:var(--faint);font-family:var(--font);font-weight:600;font-size:12px;letter-spacing:0}
.chip{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:18px 20px}
.chip .l{font-size:11px;font-weight:800;letter-spacing:.1em;text-transform:uppercase;color:var(--faint)}
.chip .v{font-family:var(--disp);font-weight:700;font-size:28px;margin-top:6px;
  font-variant-numeric:tabular-nums;letter-spacing:-.02em;color:var(--fern)}
.hero-num{font-family:var(--disp);font-weight:800;font-size:clamp(44px,6vw,64px);line-height:1;
  letter-spacing:-.03em;color:var(--fern);font-variant-numeric:tabular-nums;margin-top:8px}

/* ---- buttons ---- */
.btn{display:inline-flex;align-items:center;gap:8px;font:700 13.5px var(--font);
  color:var(--fern);background:var(--card);border:1px solid var(--line2);border-radius:999px;
  padding:9px 17px;cursor:pointer;text-decoration:none;transition:.2s;white-space:nowrap}
.btn svg{width:15px;height:15px}
.btn:hover{background:rgba(126,152,113,.14);transform:translateY(-1px)}
.btn.primary{background:var(--fern);color:#f2f5e6;border-color:transparent;
  box-shadow:0 12px 26px -14px rgba(58,90,65,.75)}
.btn.primary:hover{background:#2f4c36;transform:translateY(-1px)}
.btn.stop{background:rgba(178,91,65,.12);color:var(--err);border-color:rgba(178,91,65,.4);padding:6px 13px}
.btn.stop:hover{background:rgba(178,91,65,.2)}
.dlbtn{display:inline-flex;align-items:center;gap:8px;font:700 13.5px var(--font);color:var(--fern);
  background:var(--card);border:1px solid var(--line2);border-radius:999px;padding:9px 17px;
  cursor:pointer;text-decoration:none;transition:.2s}
.dlbtn svg{width:15px;height:15px}
.dlbtn:hover{background:rgba(126,152,113,.14)}
.pill.ready{display:inline-flex;align-items:center;gap:8px;font:700 12.5px var(--font);
  color:var(--good);background:rgba(76,138,83,.1);border:1px solid rgba(76,138,83,.3);
  border-radius:999px;padding:7px 14px}
.pill.ready .d{width:8px;height:8px;border-radius:50%;background:var(--good);
  box-shadow:0 0 0 0 rgba(76,138,83,.5);animation:pulse 2.4s infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(76,138,83,.45)}70%{box-shadow:0 0 0 9px rgba(76,138,83,0)}100%{box-shadow:0 0 0 0 rgba(76,138,83,0)}}

/* ---- inline forms ---- */
.inline{display:inline}
form.inline{margin:0}

/* ---- KPI tiles ---- */
.kpi{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:20px 22px;position:relative;overflow:hidden}
.kpi::before{content:"";position:absolute;left:0;top:14px;bottom:14px;width:3px;border-radius:3px;background:var(--sage)}
.kpi.kc-g::before{background:var(--good)}
.kpi.kc-b::before{background:var(--moss)}
.kpi.kc-t::before{background:var(--leaf)}
.kpi.kc-a::before{background:var(--amber)}
.kpi .lab{font-size:11px;font-weight:800;letter-spacing:.1em;text-transform:uppercase;color:var(--faint)}
.kpi .val{font-family:var(--disp);font-weight:700;font-size:30px;margin-top:6px;letter-spacing:-.02em;
  font-variant-numeric:tabular-nums;color:var(--ink)}
.kpi .d{font-size:12.5px;font-weight:700;color:var(--good);margin-top:4px}
.spark{display:block;margin-top:9px;opacity:.95}

/* ---- lists: top performers / queue sets ---- */
.lead{display:flex;align-items:center;gap:14px;padding:11px 0;border-bottom:1px solid var(--line)}
.lead:last-child{border-bottom:none}
.lead .rk{width:30px;height:30px;flex:none;border-radius:10px;background:var(--card2);
  border:1px solid var(--line);display:flex;align-items:center;justify-content:center;
  font:800 13px var(--disp);color:var(--moss)}
.lead:first-child .rk{background:linear-gradient(150deg,var(--lamp),var(--amber));color:#fff;border:none}
.lead .nm{flex:1;min-width:0}
.lead .nm b{display:block;font-size:14px;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.lead .nm small{color:var(--faint);font-size:11.5px}
.lead .nu{text-align:right}
.lead .nu b{font-family:var(--disp);font-size:15px;font-variant-numeric:tabular-nums;color:var(--fern)}
.lead .nu small{display:block;color:var(--faint);font-size:11px}
.set{display:flex;align-items:center;gap:13px;padding:10px 0;border-bottom:1px solid var(--line)}
.set:last-child{border-bottom:none}
.set .np{width:30px;height:30px;flex:none;border-radius:50%;background:var(--mint);color:var(--fern);
  display:flex;align-items:center;justify-content:center}
.set .np svg{width:13px;height:13px}
.set .mid{flex:1;min-width:0}
.set .mid b{display:block;font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.set .mid small{color:var(--faint);font-size:11.5px}
.set .time{font-size:12.5px;color:var(--soft);font-weight:700;white-space:nowrap;font-variant-numeric:tabular-nums}
.badge{font-size:10.5px;font-weight:800;letter-spacing:.06em;text-transform:uppercase;
  padding:4px 10px;border-radius:999px;white-space:nowrap}
.badge.sch{background:rgba(84,114,78,.14);color:var(--moss)}
.badge.up{background:rgba(76,138,83,.14);color:var(--good)}

/* ---- piano-key posting hours ---- */
.pk-wrap{display:flex;gap:6px;align-items:flex-end;height:170px;padding:14px 6px 0;
  border-top:3px solid var(--wood);background:linear-gradient(180deg,rgba(124,90,52,.07),transparent 30%);
  border-radius:6px 6px 12px 12px}
.pk{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;height:100%;gap:6px}
.pk .v{font:700 11.5px var(--font);color:var(--soft);font-variant-numeric:tabular-nums}
.pk .col{width:100%;border-radius:7px 7px 3px 3px;background:linear-gradient(180deg,#fdfdf6,#e7e9d4);
  border:1px solid var(--line2);border-bottom:4px solid #cfd4b8;transition:.25s;min-height:6px}
.pk:hover .col{background:linear-gradient(180deg,#fff,var(--mint))}
.pk.best .col{background:linear-gradient(180deg,#f7e3c2,var(--lamp));border-color:rgba(169,126,63,.5);border-bottom-color:var(--amber)}
.pk .h{font:800 11px var(--font);color:var(--faint)}
.pk.best .h{color:var(--amber)}
.pk.best .v{color:var(--amber);font-weight:800}
</style>"""

# second shell layer: run-progress, quota, log, modal, toast, tables, albums,
# podium, octave, ds-split — every interactive class the live script patches.
STYLE_L2 = r"""<style>
/* ---- run progress / quota (ids + classes the live script drives) ---- */
.runprog{display:none;margin:0 0 14px}
.runprog.on{display:block}
.runprog .track{height:10px;border-radius:999px;background:var(--well);overflow:hidden}
.runprog .fill{height:100%;width:0%;border-radius:999px;background:linear-gradient(90deg,var(--sage),var(--lamp));transition:width .6s cubic-bezier(.2,.7,.2,1)}
.runprog .fill.indet{width:38%;transition:none;animation:indet 1.5s ease-in-out infinite}
@keyframes indet{0%{margin-left:-38%}100%{margin-left:100%}}
.runprog .lbl{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-top:8px;font-size:12.5px;color:var(--soft);font-weight:700;min-height:22px}
.quota{margin-top:14px}
.quota .qrow{display:flex;justify-content:space-between;align-items:baseline;gap:10px;margin-bottom:6px}
.quota .ql{color:var(--ink);font-size:13px;font-weight:700;opacity:.85}
.quota .qv{font-size:12.5px;font-weight:800;color:var(--good);font-variant-numeric:tabular-nums}
.quota .qv.warn{color:var(--warn)}
.quota .qv.hot{color:var(--err)}
.quota .track{height:7px;border-radius:999px;background:var(--well);overflow:hidden}
.quota .fill{height:100%;width:0%;border-radius:999px;background:linear-gradient(90deg,var(--sage),var(--lamp));transition:width .5s}
.quota .fill.hot{background:var(--err)}

/* ---- log: a pale ledger, not a terminal ---- */
.logwrap{margin-top:14px}
.logbar{display:flex;align-items:center;gap:10px;margin-bottom:6px}
.logbar .ll{color:var(--soft);font-size:12px;font-weight:800;letter-spacing:.04em}
.lastrun{margin-left:auto;color:var(--faint);font-size:11px;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.logbar button{flex:none;background:none;border:1px solid var(--line);color:var(--soft);border-radius:8px;font:700 12px var(--font);padding:3px 9px;cursor:pointer}
.logbar button:hover{color:var(--fern);background:rgba(126,152,113,.12)}
.log{max-height:230px;overflow-y:auto;background:var(--well);border:1px solid var(--line);
  border-radius:12px;padding:12px 14px;font-size:12.5px;line-height:1.65}
.log .ln{padding:2px 0;color:var(--soft);white-space:pre-wrap;word-break:break-word}
.log .ln .t{color:var(--faint);margin-right:8px;font-variant-numeric:tabular-nums}
.log .ln.ok{color:var(--good)}
.log .ln.err{color:var(--err)}
.log .ln.clip{color:var(--amber)}
.log details.rg{margin:4px 0;border-left:2px solid var(--line2);padding-left:8px}
.log details.rg[open]{border-left-color:rgba(76,138,83,.6)}
.log details.rg summary{cursor:pointer;list-style:none;color:var(--ink);font-weight:700;padding:2px 0}
.log details.rg summary::-webkit-details-marker{display:none}
.log details.rg summary::before{content:"▸ ";color:var(--faint)}
.log details.rg[open] summary::before{content:"▾ "}
.chiplet{display:inline-block;margin-left:8px;font-size:10.5px;font-weight:800;padding:1px 8px;border-radius:999px;background:rgba(76,138,83,.14);color:var(--good)}
.chiplet.live{background:rgba(192,130,64,.16);color:var(--amber);animation:pulse 2s infinite}
.log.full{position:fixed;inset:20px;z-index:990;max-height:none;background:#f4f6e9;font-size:13px;padding:20px 22px;box-shadow:var(--shadow)}
.skel{position:relative;overflow:hidden;background:rgba(72,96,62,.08);border-radius:6px;height:11px;margin:7px 0}
.skel::after{content:"";position:absolute;inset:0;background:linear-gradient(90deg,transparent,rgba(255,255,255,.5),transparent);animation:shim 1.2s infinite}
@keyframes shim{0%{transform:translateX(-100%)}100%{transform:translateX(100%)}}

/* ---- toast + modal ---- */
.toast{position:fixed;right:18px;bottom:18px;z-index:1000;max-width:min(420px,86vw);
  background:#f7f9ec;border:1px solid rgba(76,138,83,.45);color:var(--ink);padding:13px 17px;
  border-radius:16px;box-shadow:var(--shadow);font-size:13.5px;font-weight:700;
  opacity:0;transform:translateY(10px);transition:.35s;pointer-events:none}
.toast.on{opacity:1;transform:none}
.toast.err{border-color:rgba(178,91,65,.55);background:#f9f0e9}
.modal-back{position:fixed;inset:0;z-index:995;background:rgba(43,55,44,.4);backdrop-filter:blur(5px);-webkit-backdrop-filter:blur(5px);display:none;place-items:center;padding:20px}
.modal-back.on{display:grid}
.modal{width:min(460px,94vw);border-radius:22px;background:var(--card);border:1px solid var(--line2);padding:24px;box-shadow:var(--shadow)}
.modal h3{margin:0 0 10px;font-family:var(--disp);font-size:17px;font-weight:700}
.modal .sub{font-size:13.5px;line-height:1.55}
.modal .sub b{color:var(--good)}
.modal-actions{display:flex;justify-content:flex-end;gap:10px;margin-top:20px}

/* ---- now-card / upload zone (overview) ---- */
.now-card{display:flex;align-items:center;gap:14px;background:var(--card2);border:1px solid var(--line);border-radius:14px;padding:14px 16px}
.big-np{width:42px;height:42px;flex:none;border-radius:50%;display:flex;align-items:center;justify-content:center;
  background:linear-gradient(150deg,var(--lamp),var(--amber));color:#fff;box-shadow:0 10px 22px -10px rgba(169,126,63,.7)}
.big-np svg{width:17px;height:17px}
.upzone{margin-top:14px;border:1.5px dashed var(--line2);border-radius:14px;padding:16px;text-align:center;background:rgba(204,218,187,.14)}

/* ---- tables ---- */
table{width:100%;border-collapse:collapse;font-size:13.5px}
th{font-size:11px;font-weight:800;letter-spacing:.08em;text-transform:uppercase;color:var(--faint);
  text-align:left;padding:9px 10px;border-bottom:1px solid var(--line2);white-space:nowrap}
td{padding:9px 10px;border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums}
tbody tr:hover{background:rgba(204,218,187,.22)}
td.clip{font-weight:700;color:var(--fern);white-space:nowrap}
td.word{font-weight:800;color:var(--amber);letter-spacing:.02em}

/* ---- album/library grid (tracker) ---- */
.lib{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:16px;margin-top:8px}
.alb{display:block;text-decoration:none;color:var(--ink);border:1px solid var(--line);border-radius:16px;
  overflow:hidden;background:var(--card2);transition:.25s}
.alb:hover{transform:translateY(-4px);box-shadow:var(--shadow);border-color:var(--line2)}
.alb .cover{position:relative;aspect-ratio:16/10;background-size:cover;background-position:center;
  background-color:var(--well)}
.alb .cover .play{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;opacity:0;transition:.25s;background:rgba(43,55,44,.28)}
.alb:hover .cover .play{opacity:1}
.alb .cover .play svg{width:30px;height:30px;color:#fdfdf4}
.alb .meta{padding:11px 13px}
.alb .meta b{display:block;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.alb .meta small{color:var(--faint);font-size:11px}

/* ---- TikTok podium ---- */
.day-block{margin-top:18px}
.day-block h4{font-family:var(--disp);font-weight:700;font-size:15px;margin-bottom:10px}
.day-block h4 b{color:var(--fern)}
.podium{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;align-items:end}
@media(max-width:820px){.podium{grid-template-columns:1fr}}
.pod{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:18px;text-align:center;transition:.25s}
.pod:hover{transform:translateY(-4px);box-shadow:var(--shadow)}
.pod.gold{border-color:rgba(192,130,64,.5);background:linear-gradient(175deg,#faf3e2,var(--card));padding-top:26px;padding-bottom:26px}
.pod.silver{background:linear-gradient(175deg,#f3f5ea,var(--card))}
.pod.bronze{background:linear-gradient(175deg,#f5f1e6,var(--card))}
.pod .medal{font-size:24px}
.pod .w{font-family:var(--disp);font-weight:700;font-size:15px;margin-top:6px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pod .c{color:var(--faint);font-size:11px;margin-top:2px}
.pod .met{margin-top:8px;font-size:12.5px;color:var(--soft)}
.pod .met b{color:var(--fern);font-variant-numeric:tabular-nums}
.placeholder{text-align:center;padding:34px 10px;color:var(--soft)}
.placeholder h3{font-family:var(--disp);margin-bottom:6px}

/* ---- experiment octave ---- */
.octave{display:flex;gap:5px;align-items:flex-end;height:120px;padding:12px 6px 0;
  border-top:3px solid var(--wood);border-radius:6px 6px 12px 12px;
  background:linear-gradient(180deg,rgba(124,90,52,.07),transparent 32%)}
.wkey{flex:1;height:100%;position:relative;border-radius:0 0 9px 9px;
  background:linear-gradient(180deg,#fdfdf6,#eceed9);border:1px solid var(--line2);border-bottom:5px solid #cfd4b8;transition:.2s}
.wkey .n{position:absolute;left:50%;bottom:8px;transform:translateX(-50%);font:800 12px var(--font);color:var(--faint)}
.wkey.done{background:linear-gradient(180deg,#e4ead4,var(--mint));border-bottom-color:var(--sage)}
.wkey.done .n{color:var(--moss)}
.wkey.live{background:linear-gradient(180deg,#f7e3c2,var(--lamp));border-color:rgba(169,126,63,.5);border-bottom-color:var(--amber);height:106%}
.wkey.live .n{color:#7c4f1d}
.prog{height:8px;border-radius:999px;background:var(--well);overflow:hidden;margin:16px 0 8px}
.prog i{display:block;height:100%;border-radius:999px;background:linear-gradient(90deg,var(--sage),var(--lamp))}
.phase{background:var(--card);border:1px solid var(--line);border-radius:var(--r);margin-top:12px;overflow:hidden}
.phase summary{display:flex;align-items:center;gap:16px;padding:17px 22px;cursor:pointer;list-style:none}
.phase summary::-webkit-details-marker{display:none}
.phase .wk{font:800 12px var(--disp);color:var(--sage);letter-spacing:.06em;white-space:nowrap}
.phase .pt{flex:1;min-width:0}
.phase .pt b{font-family:var(--disp);font-size:15px}
.phase .pt small{display:block;color:var(--soft);font-size:12.5px}
.phase .st{font-size:10.5px;font-weight:800;letter-spacing:.08em;text-transform:uppercase;padding:4px 11px;border-radius:999px}
.phase .st.done{background:rgba(84,114,78,.14);color:var(--moss)}
.phase .st.live{background:rgba(192,130,64,.18);color:var(--amber)}
.phase .st.next{background:var(--well);color:var(--faint)}
.phase .body{padding:0 22px 20px;color:var(--soft);font-size:13.5px;line-height:1.6}
.phase .body .l{display:block;font-size:11px;font-weight:800;letter-spacing:.1em;text-transform:uppercase;color:var(--sage);margin:12px 0 3px}
.phase[open]{border-color:var(--line2)}
.tag{display:inline-block;font-size:11px;font-weight:700;color:var(--moss);background:rgba(126,152,113,.14);border-radius:999px;padding:3px 11px;margin:10px 6px 0 0}

/* ---- data-science split ---- */
.ds-split{display:grid;grid-template-columns:290px 1fr;gap:18px;align-items:start}
@media(max-width:900px){.ds-split{grid-template-columns:1fr}}
.ds-list{display:flex;flex-direction:column;gap:8px;max-height:600px;overflow-y:auto;padding-right:4px}
.arow{display:flex;align-items:center;gap:12px;padding:9px;border-radius:14px;border:1px solid transparent;
  text-decoration:none;color:var(--ink);transition:.18s}
.arow:hover{background:rgba(204,218,187,.25)}
.arow.sel{background:var(--card2);border-color:var(--line2);box-shadow:0 10px 22px -18px rgba(58,90,65,.5)}
.arow.future{opacity:.5}
.acov{width:52px;height:52px;flex:none;border-radius:12px;background-size:cover;background-position:center;background-color:var(--well);border:1px solid var(--line)}
.acov.all{display:flex;align-items:center;justify-content:center;background:linear-gradient(150deg,var(--mint),var(--leaf))}
.acov.all svg{width:22px;height:22px}
.acov.empty{background:repeating-linear-gradient(45deg,var(--well),var(--well) 6px,var(--card2) 6px,var(--card2) 12px)}
.atx{flex:1;min-width:0}
.att{display:flex;align-items:center;gap:5px;font-weight:800;font-size:13.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.apin{width:12px;height:12px;flex:none;color:var(--sage)}
.ast{color:var(--faint);font-size:11.5px;margin-top:1px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.acount{font:800 12px var(--disp);color:var(--moss);background:rgba(126,152,113,.14);border-radius:999px;padding:3px 10px;font-variant-numeric:tabular-nums}
.ds-scroll{overflow:auto;max-height:600px;border:1px solid var(--line);border-radius:14px;background:var(--card)}
.ds-scroll table{min-width:1080px}
.ds-scroll thead th{position:sticky;top:0;background:var(--card);z-index:2}

/* ---- reveals (tabs: IntersectionObserver only, instant on reduced motion) ---- */
.rv{opacity:0;transform:translateY(14px);transition:opacity .6s cubic-bezier(.2,.7,.2,1),transform .6s cubic-bezier(.2,.7,.2,1)}
.rv.in{opacity:1;transform:none}
body.calm .rv{opacity:1;transform:none;transition:none}

/* ---- calm mode + reduced motion ---- */
body.calm .pill.ready .d,body.calm .chiplet.live,body.calm .skel::after{animation:none}
@media (prefers-reduced-motion: reduce){
  html{scroll-behavior:auto}
  *{animation-duration:.001ms!important;animation-iteration-count:1!important;transition-duration:.001ms!important}
  .rv{opacity:1!important;transform:none!important}
}

/* ---- footer badge (with resident cat) ---- */
.cbadge{position:fixed;right:158px;bottom:14px;z-index:5;font:700 11px var(--font);color:var(--faint);
  background:rgba(249,250,240,.8);border:1px solid var(--line);border-radius:999px;padding:5px 12px;
  backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);
  display:flex;align-items:center;gap:8px}
.cbadge svg{width:32px;height:15px;flex:none}
@media(max-width:640px){
  .bar{margin:8px 10px 0;flex-wrap:wrap;border-radius:20px}
  .pills{margin-left:0;flex:1;flex-wrap:nowrap;overflow-x:auto;padding-bottom:2px;-webkit-overflow-scrolling:touch}
  .pills::-webkit-scrollbar{display:none}
  .page{padding:18px 12px 70px}
  .topline{flex-direction:column;align-items:flex-start}
  .top-actions{width:100%;flex-wrap:wrap}
  .hero-num{font-size:clamp(38px,11vw,56px)}
  .kpi .val{font-size:24px}
  .podium{grid-template-columns:1fr}
  .log.full{inset:8px}
  .toast{left:12px;right:12px;max-width:none}
}
</style>"""

# small shared script: calm-mode toggle + IntersectionObserver reveals
SHELL_SCRIPT_L = r"""<script>
(function(){
  var b=document.body,btn=document.getElementById('calmBtn');
  try{if(localStorage.getItem('v4calm')==='1')b.classList.add('calm');}catch(e){}
  if(btn){
    btn.classList.toggle('on',b.classList.contains('calm'));
    btn.addEventListener('click',function(){
      var on=b.classList.toggle('calm');
      btn.classList.toggle('on',on);
      try{localStorage.setItem('v4calm',on?'1':'0');}catch(e){}
    });
  }
  var rm=window.matchMedia&&matchMedia('(prefers-reduced-motion: reduce)').matches;
  var els=document.querySelectorAll('.rv');
  if(rm||b.classList.contains('calm')||!('IntersectionObserver' in window)){
    els.forEach(function(el){el.classList.add('in');});return;
  }
  var io=new IntersectionObserver(function(es){
    es.forEach(function(e){if(e.isIntersecting){e.target.classList.add('in');io.unobserve(e.target);}});
  },{rootMargin:'0px 0px -8% 0px'});
  els.forEach(function(el){io.observe(el);});
})();
</script>"""

BRAND_SVG_L = ('<svg viewBox="0 0 24 24" fill="none"><rect x="4" y="5" width="4.6" height="14" rx="1.2" fill="#f4efdd"/>'
               '<rect x="9.7" y="5" width="4.6" height="14" rx="1.2" fill="#f4efdd"/>'
               '<rect x="15.4" y="5" width="4.6" height="14" rx="1.2" fill="#f4efdd"/>'
               '<rect x="7.4" y="5" width="2.6" height="8.4" rx="1" fill="#3a2c1a"/>'
               '<rect x="13.1" y="5" width="2.6" height="8.4" rx="1" fill="#3a2c1a"/></svg>')

LEAF_SVG_L = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7">'
              '<path d="M5 19C5 9 11 4 20 4c0 9-5 15-15 15z"/><path d="M5 19c3-5 7-9 11-11"/></svg>')


# ---------------------------------------------------------------------------
#  AMBIENT SCENERY — the lofi room, everywhere.
#  String lights along the top, a hanging plant, a monstera in the corner,
#  a wooden shelf under every page title (books, radio, plant, glowing lamp,
#  napping cat).  All pure inline SVG, all stilled by calm mode / reduced
#  motion, all pointer-events:none so the data stays fully usable.
# ---------------------------------------------------------------------------
_BULB_PTS = [(60, 24), (180, 36), (300, 27), (420, 22), (540, 28), (660, 26),
             (780, 24), (900, 27), (1020, 22), (1140, 24), (1260, 28), (1380, 24)]

STRING_LIGHTS_SVG = (
    '<svg viewBox="0 0 1440 70" preserveAspectRatio="xMidYMin slice" aria-hidden="true">'
    '<path d="M-10,16 Q180,44 360,22 T720,26 T1080,18 T1450,26" fill="none" '
    'stroke="#7c5a34" stroke-width="2" opacity=".5"/>'
    + "".join(
        f'<g class="twk" style="animation-delay:{-((i * 0.7) % 4.2):.1f}s">'
        f'<line x1="{x}" y1="{y}" x2="{x}" y2="{y + 7}" stroke="#7c5a34" stroke-width="1.6" opacity=".5"/>'
        f'<circle cx="{x}" cy="{y + 12}" r="9" fill="#e2ab63" opacity=".16"/>'
        f'<circle cx="{x}" cy="{y + 12}" r="4.4" fill="#e8b56b"/></g>'
        for i, (x, y) in enumerate(_BULB_PTS))
    + '</svg>')

HANG_PLANT_SVG = (
    '<svg viewBox="0 0 110 190" aria-hidden="true">'
    '<line x1="55" y1="0" x2="55" y2="44" stroke="#8a6a42" stroke-width="2"/>'
    '<path d="M34,44 h42 l-7,28 h-28 z" fill="#b98a4e"/>'
    '<path d="M36,49 h38" stroke="#a3763f" stroke-width="3"/>'
    '<path d="M40,46 C18,66 10,108 20,148" stroke="#54724e" stroke-width="2.5" fill="none"/>'
    '<ellipse cx="20" cy="86" rx="9" ry="5" fill="#5f7d55" transform="rotate(-38 20 86)"/>'
    '<ellipse cx="15" cy="118" rx="9" ry="5" fill="#54724e" transform="rotate(-18 15 118)"/>'
    '<ellipse cx="21" cy="148" rx="10" ry="5.5" fill="#5f7d55" transform="rotate(6 21 148)"/>'
    '<path d="M55,46 C56,84 48,126 54,168" stroke="#5f7d55" stroke-width="2.5" fill="none"/>'
    '<ellipse cx="51" cy="92" rx="10" ry="5.5" fill="#7e9871" transform="rotate(-10 51 92)"/>'
    '<ellipse cx="50" cy="130" rx="10" ry="5.5" fill="#5f7d55" transform="rotate(8 50 130)"/>'
    '<ellipse cx="54" cy="166" rx="11" ry="6" fill="#7e9871" transform="rotate(-4 54 166)"/>'
    '<path d="M70,46 C90,70 98,110 90,152" stroke="#54724e" stroke-width="2.5" fill="none"/>'
    '<ellipse cx="90" cy="88" rx="9" ry="5" fill="#5f7d55" transform="rotate(36 90 88)"/>'
    '<ellipse cx="95" cy="122" rx="9" ry="5" fill="#7e9871" transform="rotate(16 95 122)"/>'
    '<ellipse cx="90" cy="152" rx="10" ry="5.5" fill="#54724e" transform="rotate(-8 90 152)"/>'
    '</svg>')

MONSTERA_SVG = (
    '<svg viewBox="0 0 200 230" aria-hidden="true">'
    '<path d="M96,230 C92,170 80,140 44,122" stroke="#4c663f" stroke-width="5" fill="none"/>'
    '<path d="M44,122 C6,120 -6,80 12,52 C40,58 62,86 58,120 C54,130 50,126 44,122 Z" fill="#5c7a52"/>'
    '<path d="M100,230 C102,160 108,120 140,96" stroke="#4c663f" stroke-width="5" fill="none"/>'
    '<path d="M140,96 C136,54 162,26 196,30 C202,66 180,100 146,104 C140,102 138,100 140,96 Z" fill="#6d8f5e"/>'
    '<path d="M92,230 C94,180 96,150 92,128" stroke="#4c663f" stroke-width="5" fill="none"/>'
    '<path d="M92,128 C64,110 62,66 88,44 C116,62 122,106 100,130 C96,132 94,130 92,128 Z" fill="#7e9871"/>'
    '<path d="M88,60 L96,120 M74,80 L92,116 M104,72 L96,118" stroke="#5c7a52" stroke-width="2" opacity=".7"/>'
    '</svg>')

CAT_MINI_SVG = (
    '<svg viewBox="0 0 64 30" aria-hidden="true"><g class="catB">'
    '<path d="M8,24 q-8,-2 -6,-10 q1,-5 7,-6" stroke="#e9dfc8" stroke-width="4.5" fill="none" stroke-linecap="round"/>'
    '<ellipse cx="34" cy="19" rx="24" ry="10" fill="#efe6d0"/>'
    '<ellipse cx="42" cy="15" rx="9" ry="6" fill="#e2d3b0"/>'
    '<circle cx="16" cy="14" r="8" fill="#efe6d0"/>'
    '<path d="M10,8 l2.4,-5 l3.6,3.4 z" fill="#efe6d0"/><path d="M18,6 l3.4,-4 l2.6,4.4 z" fill="#efe6d0"/>'
    '<path d="M12.5,14 q2,1.8 4,0 M18.5,14 q2,1.8 4,0" stroke="#8a7a5c" stroke-width="1.3" fill="none" stroke-linecap="round"/>'
    '</g></svg>')

SHELF_CLUSTER_SVG = (
    '<svg viewBox="0 0 250 84" preserveAspectRatio="xMaxYMax meet" aria-hidden="true">'
    '<rect x="2" y="46" width="13" height="38" rx="2" fill="#54724e"/>'
    '<rect x="17" y="38" width="12" height="46" rx="2" fill="#c08240"/>'
    '<rect x="31" y="50" width="11" height="34" rx="2" fill="#7e9871"/>'
    '<g transform="rotate(-14 52 84)"><rect x="46" y="42" width="12" height="42" rx="2" fill="#8a6a42"/></g>'
    '<path d="M74,84 l5,-20 h24 l5,20 z" fill="#b98a4e"/>'
    '<path d="M86,64 C80,50 70,44 62,46 M91,64 C91,46 96,38 104,34 M96,64 C104,52 114,48 122,50" '
    'stroke="#54724e" stroke-width="2.5" fill="none"/>'
    '<ellipse cx="62" cy="45" rx="7" ry="4.5" fill="#5f7d55" transform="rotate(-30 62 45)"/>'
    '<ellipse cx="104" cy="33" rx="7.5" ry="4.5" fill="#7e9871" transform="rotate(-64 104 33)"/>'
    '<ellipse cx="122" cy="49" rx="7" ry="4.5" fill="#5f7d55" transform="rotate(22 122 49)"/>'
    '<rect x="136" y="56" width="52" height="28" rx="7" fill="#7c5a34"/>'
    '<circle cx="150" cy="70" r="7" fill="#e8dcc0"/>'
    '<rect x="162" y="63" width="20" height="4" rx="2" fill="#e8dcc0" opacity=".7"/>'
    '<rect x="162" y="71" width="20" height="4" rx="2" fill="#e8dcc0" opacity=".45"/>'
    '<line x1="182" y1="56" x2="192" y2="40" stroke="#5a4526" stroke-width="2"/>'
    '<ellipse class="glowM" cx="226" cy="62" rx="34" ry="26" fill="#f6d9a0" opacity=".45"/>'
    '<ellipse cx="228" cy="82" rx="15" ry="4" fill="#5a4526"/>'
    '<path d="M228,80 V56 Q228,44 216,42" stroke="#5a4526" stroke-width="4" fill="none" stroke-linecap="round"/>'
    '<g transform="rotate(-22 216 42)"><path d="M202,34 h28 l-6,18 h-16 z" fill="#c08240"/>'
    '<ellipse cx="216" cy="53" rx="7" ry="3" fill="#f6d9a0"/></g>'
    '</svg>')

AMBIENT_CSS = r"""<style>
.deco{position:fixed;pointer-events:none;z-index:1}
.deco svg{width:100%;height:100%;display:block}
.deco-lights{top:0;left:0;right:0;height:70px}
.deco-hang{top:64px;right:14px;width:96px;height:170px;transform-origin:50% 0;
  animation:swingD 7.5s ease-in-out infinite alternate}
.deco-plant{left:-14px;bottom:-10px;width:190px;height:220px;transform-origin:20% 100%;
  animation:swayD 9s ease-in-out infinite alternate}
@keyframes swingD{from{transform:rotate(-2.6deg)}to{transform:rotate(2.6deg)}}
@keyframes swayD{from{transform:rotate(-1.5deg)}to{transform:rotate(1.4deg)}}
.twk{animation:twinkD 4.2s ease-in-out infinite}
@keyframes twinkD{0%,100%{opacity:.55}50%{opacity:1}}
.glowM{animation:glowP 4.5s ease-in-out infinite alternate;transform-box:fill-box;transform-origin:center}
@keyframes glowP{from{opacity:.4}to{opacity:.85}}
.catB{animation:breath 3.4s ease-in-out infinite alternate;transform-box:fill-box;transform-origin:center bottom}
@keyframes breath{from{transform:scaleY(1)}to{transform:scaleY(1.05)}}
.shelfline{position:relative;height:12px;margin:22px 0 30px;border-radius:7px;z-index:2;
  background:linear-gradient(180deg,#9a744a,#7c5a34);box-shadow:0 3px 0 rgba(72,60,30,.16)}
.shelfline .cluster{position:absolute;left:50%;bottom:100%;width:250px;height:84px;display:block}
.shelfline .catnap{position:absolute;left:calc(50% - 110px);bottom:100%;width:64px;height:30px;display:block}
.shelfline svg{width:100%;height:100%;display:block}
@media(max-width:900px){.shelfline .cluster{display:none}.shelfline .catnap{left:auto;right:26px}}
@media(max-width:900px){.deco-hang{display:none}.deco-plant{width:130px;height:150px;opacity:.8}}
body.calm .deco-hang,body.calm .deco-plant,body.calm .twk,body.calm .glowM,body.calm .catB{animation:none}
</style>"""

AMBIENT_HTML = (
    f'<div class="deco deco-lights">{STRING_LIGHTS_SVG}</div>'
    f'<div class="deco deco-hang">{HANG_PLANT_SVG}</div>'
    f'<div class="deco deco-plant">{MONSTERA_SVG}</div>'
)

SHELF_HTML = (
    '<div class="shelfline" aria-hidden="true">'
    f'<span class="catnap">{CAT_MINI_SVG}</span>'
    f'<span class="cluster">{SHELF_CLUSTER_SVG}</span>'
    '</div>'
)


def _recolor(script: str) -> str:
    """Reuse the live upload/progress scripts verbatim, swapping the old neon
    inline colors for the Lofi Desk greens/ambers. Behavior is untouched."""
    return (script
            .replace("#37e28b", "#4c8a53")
            .replace("#4d84ff", "#c08240")
            .replace("#ff5c9d", "#b25b41"))


def _topbar_l(active: str) -> str:
    pills = "".join(
        f'<a class="{"on" if (key == active or (active == "dsci" and key == "stats")) else ""}" href="{href}">{html.escape(label)}</a>'
        for key, href, label in d.PILLS
    )
    calm_btn = (
        '<button class="calmbtn" id="calmBtn" type="button" '
        'title="Calm mode — stills every animation" aria-label="Toggle calm mode">'
        + LEAF_SVG_L + 'Calm</button>'
    )
    return (
        '<header class="bar">'
        f'<a class="backhome" href="/"><span class="dot">{BRAND_SVG_L}</span>Piano Shorts</a>'
        f'<nav class="pills">{pills}</nav>'
        + calm_btn +
        '</header>'
    )


def render_page_l(active: str, eyebrow: str, title: str, sub: str, body: str,
                  head_extra: str = "", top_actions: str = "") -> str:
    """Full-page shell for a tab — cream paper, lamp glow, sticky pill bar."""
    topline = (
        '<div class="topline"><div>'
        f'<p class="eyebrow">{html.escape(eyebrow)}</p>'
        f'<h2 class="h2">{html.escape(title)}</h2>'
        + (f'<div class="sub">{sub}</div>' if sub else '')
        + '</div>'
        + (f'<div class="top-actions">{top_actions}</div>' if top_actions else '')
        + '</div>'
    )
    busy = ""
    if d.RUN_STATE.get("running") or d.RUN_STATE.get("stats_running"):
        busy = '<noscript><meta http-equiv="refresh" content="7"></noscript>'
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>Piano Shorts — {html.escape(title)}</title>'
        + FONT_HEAD_L + STYLE_L + STYLE_L2 + AMBIENT_CSS + head_extra
        + '</head><body class="tab">' + AMBIENT_HTML + _topbar_l(active)
        + '<main class="page">' + topline + SHELF_HTML + body + '</main>'
        + f'<div class="cbadge">{CAT_MINI_SVG}Piano Shorts · Lofi Piano Desk</div>'
        + busy + SHELL_SCRIPT_L + _recolor(d.LIVE_SCRIPT) + '</body></html>'
    )


# ---------------------------------------------------------------------------
#  LIGHT-PAPER SVG CHARTS  (server-rendered, no JS/CDN — legible on cream)
# ---------------------------------------------------------------------------
def bar_chart_l(labels: list, data: list, hot: list | None = None, height: int = 250) -> str:
    """Rounded sage bars on paper; `hot` marks amber (lamp-lit) bars."""
    W, pad_l, pad_r, pad_t, pad_b = 720, 46, 14, 14, 30
    plot_w, plot_h = W - pad_l - pad_r, height - pad_t - pad_b
    n = len(data) or 1
    maxv = max(data) if data and max(data) > 0 else 1
    slot = plot_w / n
    barw = min(40, slot * 0.62)
    base = pad_t + plot_h
    hot = hot or []
    parts = [
        '<defs>'
        '<linearGradient id="lgS" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0" stop-color="#7e9871"/><stop offset="1" stop-color="#a7bd93"/></linearGradient>'
        '<linearGradient id="lgA" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0" stop-color="#e2ab63"/><stop offset="1" stop-color="#c08240"/></linearGradient>'
        '</defs>'
    ]
    for frac in (0.0, 0.5, 1.0):
        y = pad_t + plot_h * (1 - frac)
        val = int(maxv * frac)
        lab = f"{val // 1000}k" if val >= 1000 else str(val)
        parts.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{W - pad_r}" y2="{y:.1f}" stroke="rgba(72,96,62,.12)"/>')
        parts.append(f'<text x="{pad_l - 7}" y="{y + 3:.1f}" text-anchor="end" font-size="10" fill="#8a997d">{lab}</text>')
    for i, v in enumerate(data):
        lb = str(labels[i]) if i < len(labels) else ""
        h = (v / maxv) * plot_h if maxv else 0
        x = pad_l + slot * i + (slot - barw) / 2
        y = base - h
        fill = "url(#lgA)" if i in hot else "url(#lgS)"
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{barw:.1f}" height="{max(1.5, h):.1f}" rx="6" fill="{fill}">'
            f'<title>{html.escape(lb)}: {v:,} views</title></rect>'
        )
        parts.append(
            f'<text x="{x + barw / 2:.1f}" y="{height - pad_b + 14}" text-anchor="middle" font-size="9.5" fill="#8a997d">{html.escape(lb)}</text>'
        )
    return (
        f'<svg viewBox="0 0 {W} {height}" style="width:100%;height:auto;display:block;margin-top:14px;'
        f"font-family:'Manrope',sans-serif\" preserveAspectRatio=\"xMidYMid meet\">{''.join(parts)}</svg>"
    )


# ---------------------------------------------------------------------------
#  LANDING PAGE  (/)  — the Lofi Piano Desk mission page
# ---------------------------------------------------------------------------
_LANDING_L = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>PianoClip — Slow Piano, Sharp Data</title>
<meta name="description" content="PianoClip turns lamp-lit piano performances into a growing audience — a 12-week plan, live analytics, and one-click cross-posting, all from one calm green desk.">
__FONTHEAD__
<style>
:root{
  --paper:#eef0df;--paper2:#e6e9d2;--card:#f9faf0;--card2:#f1f3e2;--well:#e9ecd8;
  --ink:#2b372c;--soft:#5a6b55;--faint:#8a997d;
  --sage:#7e9871;--moss:#54724e;--fern:#3a5a41;--mint:#ccdabb;--leaf:#a7bd93;
  --amber:#c08240;--lamp:#e2ab63;--wood:#7c5a34;
  --good:#4c8a53;--err:#b25b41;
  --line:rgba(72,96,62,.16);--line2:rgba(72,96,62,.34);
  --shadow:0 24px 48px -30px rgba(58,90,65,.38);--maxw:1180px;
  --font:'Manrope',-apple-system,BlinkMacSystemFont,sans-serif;
  --disp:'Sora',-apple-system,BlinkMacSystemFont,sans-serif;
}
*{box-sizing:border-box;margin:0;padding:0}
html{scroll-behavior:smooth}
body{background:var(--paper);color:var(--ink);font-family:var(--font);font-weight:500;
  line-height:1.65;overflow-x:hidden;-webkit-font-smoothing:antialiased}
/* the desk lamp: a fixed warm pool of light, plus fern washes — light, never dark */
body::before{content:"";position:fixed;inset:0;z-index:0;pointer-events:none;
  background:
    radial-gradient(58vw 46vh at 10% -10%,rgba(226,171,99,.26),transparent 62%),
    radial-gradient(50vw 56vh at 102% 24%,rgba(126,152,113,.18),transparent 66%),
    radial-gradient(72vw 44vh at 46% 114%,rgba(204,218,187,.4),transparent 72%)}
body::after{content:"";position:fixed;inset:0;z-index:1;pointer-events:none;opacity:.05;
  background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='140' height='140'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.85' numOctaves='2'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)' opacity='.7'/%3E%3C/svg%3E")}
::selection{background:rgba(126,152,113,.35);color:#1c261d}
.wrap{max-width:var(--maxw);margin:0 auto;padding:0 26px;position:relative;z-index:3}
#motes{position:fixed;inset:0;width:100vw;height:100vh;z-index:2;pointer-events:none}
#progress{position:fixed;top:0;left:0;height:3px;width:0;z-index:50;background:linear-gradient(90deg,var(--sage),var(--lamp));border-radius:0 3px 3px 0}

/* ---- nav ---- */
nav{position:fixed;top:0;left:0;right:0;z-index:40;display:flex;align-items:center;justify-content:space-between;
  padding:16px clamp(18px,4vw,44px);transition:background .4s,box-shadow .4s,padding .4s}
nav.solid{background:rgba(238,240,223,.85);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);
  box-shadow:0 1px 0 var(--line),0 18px 40px -34px rgba(58,90,65,.5);padding-top:11px;padding-bottom:11px}
.brand{display:flex;align-items:center;gap:11px;font-family:var(--disp);font-weight:700;font-size:19px;
  letter-spacing:-.02em;color:var(--ink);text-decoration:none}
.brand .keys{width:32px;height:32px;border-radius:9px;display:flex;align-items:center;justify-content:center;
  background:linear-gradient(150deg,#8d6038,#6b4726);box-shadow:inset 0 1px 0 rgba(255,244,220,.35)}
.brand .keys svg{width:17px;height:17px}
.navlinks{display:flex;gap:2px;background:rgba(249,250,240,.7);border:1px solid var(--line);
  padding:5px;border-radius:999px;backdrop-filter:blur(8px)}
.navlinks a{color:var(--soft);text-decoration:none;font-size:13.5px;padding:8px 14px;border-radius:999px;transition:.22s;white-space:nowrap;font-weight:700}
.navlinks a:hover{color:var(--fern);background:rgba(126,152,113,.14)}
.nav-cta{font-family:var(--disp);font-size:13px;font-weight:700;padding:9px 18px;border-radius:999px;
  background:var(--fern);color:#f2f5e6;text-decoration:none;transition:.22s;white-space:nowrap;
  box-shadow:0 12px 26px -14px rgba(58,90,65,.75)}
.nav-cta:hover{background:#2f4c36;transform:translateY(-1px)}
@media(max-width:980px){.navlinks{display:none}}

/* ---- hero ---- */
.hero{min-height:100vh;display:flex;flex-direction:column;justify-content:center;position:relative;padding-top:110px;padding-bottom:44px}
.eyebrow{display:inline-flex;align-items:center;gap:9px;font-size:12px;font-weight:800;letter-spacing:.14em;
  text-transform:uppercase;color:var(--moss);margin-bottom:24px}
.eyebrow .pulse{width:8px;height:8px;border-radius:50%;background:var(--good);box-shadow:0 0 0 0 rgba(76,138,83,.6);animation:pulse 2.4s infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(76,138,83,.5)}70%{box-shadow:0 0 0 11px rgba(76,138,83,0)}100%{box-shadow:0 0 0 0 rgba(76,138,83,0)}}
h1.hero-title{font-family:var(--disp);font-weight:800;font-size:clamp(44px,8.2vw,108px);line-height:1.02;letter-spacing:-.04em;margin-bottom:28px}
h1.hero-title .soft{color:var(--sage)}
h1.hero-title .warm{color:var(--amber)}
.hero-title .line{display:block;overflow:hidden;padding-bottom:.08em;margin-bottom:-.08em}
.hero-title .line span{display:inline-block;transform:translateY(112%);animation:rise .9s cubic-bezier(.19,1,.22,1) forwards}
.hero-title .line:nth-child(2) span{animation-delay:.12s}
@keyframes rise{to{transform:translateY(0)}}
.hero-sub{max-width:640px;font-size:clamp(16px,1.9vw,19px);color:var(--soft);margin-bottom:36px;line-height:1.75;opacity:0;animation:fade 1s ease .5s forwards}
.hero-sub b{color:var(--fern)}
@keyframes fade{to{opacity:1}}
.hero-actions{display:flex;gap:13px;flex-wrap:wrap;opacity:0;animation:fade 1s ease .7s forwards}
.btn{font-family:var(--disp);font-size:14.5px;font-weight:700;padding:14px 27px;border-radius:999px;cursor:pointer;
  text-decoration:none;transition:.25s;border:none;display:inline-flex;align-items:center;gap:9px}
.btn-primary{background:var(--fern);color:#f2f5e6;box-shadow:0 14px 34px -16px rgba(58,90,65,.8)}
.btn-primary:hover{background:#2f4c36;transform:translateY(-2px)}
.btn-ghost{background:transparent;color:var(--fern);border:1px solid var(--line2)}
.btn-ghost:hover{background:rgba(126,152,113,.12)}

/* ---- THE ROOM: an illustrated lofi study corner, playable piano at the desk ---- */
.room-wrap{margin-top:52px;opacity:0;animation:fade 1.1s ease .9s forwards}
.keyboard-label{display:flex;justify-content:space-between;align-items:center;color:var(--faint);
  font-size:12px;font-weight:700;letter-spacing:.04em;margin-bottom:10px}
.keyboard-label #notename{font-family:var(--disp);color:var(--amber);font-weight:700}
.room{position:relative;border-radius:28px;overflow:hidden;border:1px solid var(--line2);
  box-shadow:var(--shadow);background:#dce3c4;aspect-ratio:1200/470;min-height:300px}
.room svg.scene{position:absolute;inset:0;width:100%;height:100%;display:block}
/* rain through the window (pattern tiles: 120 / 150 tall → seamless loops) */
.rainA{animation:rainF1 1.05s linear infinite}
.rainB{animation:rainF2 1.7s linear infinite}
@keyframes rainF1{to{transform:translateY(240px)}}
@keyframes rainF2{to{transform:translateY(300px)}}
.curt{transform-box:fill-box;transform-origin:top center;animation:curtS 8s ease-in-out infinite alternate}
@keyframes curtS{from{transform:skewX(-1.2deg)}to{transform:skewX(1.4deg)}}
.vineS{transform-box:fill-box;transform-origin:top center;animation:swayD 7s ease-in-out infinite alternate}
.steamA,.steamB{transform-box:fill-box;animation:steamUp 3.6s ease-in-out infinite}
.steamB{animation-delay:1.7s}
@keyframes steamUp{0%{opacity:0;transform:translateY(8px)}30%{opacity:.55}100%{opacity:0;transform:translateY(-22px)}}
.pend{transform-box:fill-box;transform-origin:50% 100%;animation:tickP 1.15s ease-in-out infinite alternate}
@keyframes tickP{from{transform:rotate(-17deg)}to{transform:rotate(17deg)}}
.lampGlow{animation:glowP2 5s ease-in-out infinite alternate;transform-box:fill-box;transform-origin:center}
@keyframes glowP2{from{opacity:.55}to{opacity:1}}
.tailF{transform-box:fill-box;transform-origin:right center;animation:tailW 7s ease-in-out infinite}
@keyframes tailW{0%,70%,100%{transform:rotate(0)}80%{transform:rotate(9deg)}90%{transform:rotate(-4deg)}}
.zzt{opacity:0;animation:zzz 4.5s ease-in-out infinite;font-family:var(--disp);font-weight:800}
.zzt.z2{animation-delay:.6s}.zzt.z3{animation-delay:1.2s}
@keyframes zzz{0%,60%,100%{opacity:0;transform:translateY(4px)}20%,40%{opacity:.8;transform:translateY(-4px)}}
/* the upright piano (HTML overlay = the playable keybed, hammers, felt strip) */
.piano{position:absolute;left:23%;width:54%;bottom:0;z-index:5;
  filter:drop-shadow(0 -10px 24px rgba(60,45,25,.28))}
.piano::before,.piano::after{content:"";position:absolute;top:0;bottom:0;width:13px;
  background:linear-gradient(180deg,#8d6038,#5f3f20);z-index:6}
.piano::before{left:-13px;border-radius:8px 0 0 0}
.piano::after{right:-13px;border-radius:0 8px 0 0}
.hamrow{display:flex;gap:3px;height:16px;padding:5px 9px 0;
  background:linear-gradient(180deg,#4a3a26,#332613);border-radius:12px 12px 0 0}
.ham{flex:1;background:linear-gradient(180deg,#dccda6,#bda87c);border-radius:2px 2px 1px 1px;
  transform-origin:50% 100%;transition:transform .1s}
.ham.hit{transform:rotate(-16deg) translateY(-2px)}
.fall{height:11px;background:linear-gradient(180deg,#8d6038,#6b4726);position:relative}
.fall::after{content:"";position:absolute;left:0;right:0;bottom:0;height:3px;background:#8c3b3b}
.keyboard{position:relative;height:clamp(72px,9.5vw,116px);overflow:hidden;background:#efe9d6}
.wkey{position:absolute;top:0;bottom:0;background:linear-gradient(180deg,#fdfcf3,#efedd9 84%,#e0e0c6);
  border-right:1px solid #cfceb2;cursor:pointer;transition:background .09s;z-index:1}
.wkey:hover,.wkey.on{background:linear-gradient(180deg,#fffef8,var(--mint))}
.bkey{position:absolute;top:0;height:60%;background:linear-gradient(180deg,#4a3a26,#2d2114);z-index:5;
  border-radius:0 0 5px 5px;cursor:pointer;box-shadow:0 6px 12px rgba(60,45,25,.45);transition:background .09s}
.bkey:hover,.bkey.on{background:linear-gradient(180deg,#6d5433,#4a3a26)}
.notesfly{position:absolute;left:0;right:0;bottom:100%;height:0;overflow:visible;pointer-events:none}
.fnote{position:absolute;bottom:6px;font:800 19px var(--disp);color:var(--fern);
  animation:noteUp 1.5s ease-out forwards;pointer-events:none}
.fnote.warm{color:var(--amber)}
@keyframes noteUp{0%{opacity:0;transform:translate(0,8px)}25%{opacity:.95}
  100%{opacity:0;transform:translate(var(--dx,0px),-74px) rotate(var(--rot,0deg))}}
@media(max-width:700px){.piano{left:9%;width:82%}}
/* rolling-hills section divider */
.hills{position:relative;z-index:2;height:120px;margin:10px 0 -60px;pointer-events:none;opacity:.55}
.hills svg{width:100%;height:100%;display:block}

/* ---- sections ---- */
section{padding:clamp(90px,14vh,170px) 0;position:relative;z-index:3}
.sec-tag{font-size:12px;font-weight:800;letter-spacing:.14em;text-transform:uppercase;color:var(--sage);
  margin-bottom:16px;display:flex;align-items:center;gap:10px}
.sec-tag::before{content:"";width:34px;height:2px;background:var(--sage);opacity:.7;border-radius:2px}
h2.sec-title{font-family:var(--disp);font-weight:800;font-size:clamp(30px,4.6vw,54px);line-height:1.06;letter-spacing:-.03em;margin-bottom:24px}
h2.sec-title .soft{color:var(--sage)}
h2.sec-title .warm{color:var(--amber)}
.lede{max-width:640px;color:var(--soft);font-size:clamp(15px,1.8vw,18px);margin-bottom:8px;line-height:1.75}
.reveal{opacity:0;transform:translateY(34px);transition:opacity .85s cubic-bezier(.19,1,.22,1),transform .85s cubic-bezier(.19,1,.22,1)}
.reveal.in{opacity:1;transform:none}
.reveal.d1{transition-delay:.08s}.reveal.d2{transition-delay:.16s}.reveal.d3{transition-delay:.24s}.reveal.d4{transition-delay:.32s}

/* ---- mission cards ---- */
.mission-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:18px;margin-top:56px}
@media(max-width:820px){.mission-grid{grid-template-columns:1fr}}
.mcard{background:var(--card);border:1px solid var(--line);border-radius:22px;padding:36px 32px;position:relative;overflow:hidden;transition:.35s}
.mcard:hover{transform:translateY(-6px);border-color:var(--line2);box-shadow:var(--shadow)}
.mcard::after{content:"";position:absolute;left:32px;right:32px;top:0;height:3px;border-radius:3px;background:linear-gradient(90deg,var(--leaf),transparent)}
.mcard .num{font-family:var(--disp);font-size:12px;font-weight:700;color:var(--amber);letter-spacing:.1em}
.mcard h3{font-family:var(--disp);font-weight:700;font-size:21px;margin:16px 0 12px;letter-spacing:-.02em}
.mcard p{color:var(--soft);font-size:14.5px}
.mcard .glyph{position:absolute;right:14px;bottom:8px;width:74px;height:74px;opacity:.1;color:var(--moss)}

/* ---- stat strip ---- */
.statstrip{display:grid;grid-template-columns:repeat(4,1fr);gap:16px;margin-top:64px}
@media(max-width:820px){.statstrip{grid-template-columns:repeat(2,1fr)}}
.stat{padding:26px 24px;border-radius:20px;background:var(--card);border:1px solid var(--line)}
.stat .n{font-family:var(--disp);font-weight:800;font-size:clamp(30px,4vw,46px);line-height:1;
  font-variant-numeric:tabular-nums;color:var(--fern);letter-spacing:-.02em}
.stat .l{color:var(--soft);font-size:13px;margin-top:10px;font-weight:700}
.stat .d{font-size:12.5px;margin-top:5px;font-weight:700;color:var(--good)}
.stat .d.neu{color:var(--faint)}

/* ---- statement ---- */
.statement{padding:clamp(110px,20vh,220px) 0;text-align:center}
.statement p{font-family:var(--disp);font-weight:800;font-size:clamp(28px,5.4vw,66px);line-height:1.1;letter-spacing:-.03em;max-width:17ch;margin:0 auto}
.statement .w{display:inline-block;opacity:.16;transition:opacity .12s linear}
.statement .warm{color:var(--amber)}

/* ---- 12-week plan ---- */
.timeline{margin-top:52px;overflow-x:auto;padding-bottom:20px;scrollbar-width:thin}
.track{display:flex;gap:13px;min-width:1000px;position:relative}
.track::before{content:"";position:absolute;left:0;right:0;top:25px;height:2px;background:var(--line2)}
.wkcard{flex:1;min-width:138px;position:relative;background:var(--card);border:1px solid var(--line);border-radius:18px;padding:19px 15px;transition:.3s}
.wkcard:hover{transform:translateY(-5px);border-color:var(--line2);box-shadow:var(--shadow)}
.wkcard .bead{width:14px;height:14px;border-radius:50%;background:var(--paper);border:2px solid var(--faint);margin:0 auto 16px;position:relative;z-index:2}
.wkcard.done .bead{background:var(--sage);border-color:var(--sage)}
.wkcard.now .bead{background:var(--lamp);border-color:var(--amber);box-shadow:0 0 0 5px rgba(226,171,99,.28);animation:pulse 2s infinite}
.wkcard .wk{font-family:var(--disp);font-size:11.5px;font-weight:700;color:var(--sage);letter-spacing:.06em}
.wkcard h4{font-size:14.5px;font-family:var(--disp);font-weight:700;margin:5px 0 7px;letter-spacing:-.01em}
.wkcard p{font-size:12.5px;color:var(--soft);line-height:1.5}
.wkcard.now{border-color:rgba(192,130,64,.5);background:linear-gradient(175deg,#faf3e2,var(--card))}
.phase-legend{display:flex;gap:22px;flex-wrap:wrap;margin-top:36px;font-size:13px;color:var(--soft);font-weight:700}
.phase-legend span{display:flex;align-items:center;gap:8px}
.dotc{width:11px;height:11px;border-radius:50%}

/* ---- moods slider ---- */
#moods .moods-wrap{margin-top:44px;position:relative}
.mood-slider{display:flex;gap:18px;overflow-x:auto;scroll-snap-type:x proximity;padding:6px 2px 24px;scrollbar-width:none;cursor:grab;-webkit-overflow-scrolling:touch}
.mood-slider::-webkit-scrollbar{display:none}
.mood-slider.dragging{cursor:grabbing;scroll-snap-type:none;scroll-behavior:auto}
.mood-card{flex:0 0 clamp(220px,25vw,290px);scroll-snap-align:start;border-radius:22px;padding:28px 26px;
  background:var(--card);border:1px solid var(--line);position:relative;overflow:hidden;min-height:320px;
  display:flex;flex-direction:column;justify-content:space-between;user-select:none}
.mood-card .rank{font-family:var(--disp);font-weight:700;font-size:12px;color:var(--faint);letter-spacing:.08em}
.mood-card .word{font-family:var(--disp);font-weight:800;font-size:clamp(30px,3.6vw,46px);letter-spacing:-.03em;line-height:1;margin:10px 0 4px;color:var(--fern)}
.mood-card .bignum{font-family:var(--disp);font-weight:800;font-size:40px;font-variant-numeric:tabular-nums;line-height:1;color:var(--ink)}
.mood-card .lbl{font-size:12.5px;color:var(--faint);font-weight:700}
.mood-card .spark{display:flex;gap:3px;align-items:flex-end;height:42px;margin-top:16px}
.mood-card .spark i{flex:1;border-radius:2px;background:var(--leaf);opacity:.9}
.mood-card.lead{border-color:rgba(192,130,64,.5);background:linear-gradient(175deg,#faf3e2,var(--card))}
.mood-card.lead .word{color:var(--amber)}
.mood-card.lead .spark i{background:var(--lamp)}
.mood-nav{display:flex;gap:10px;margin-top:4px}
.mood-nav button{width:44px;height:44px;border-radius:50%;border:1px solid var(--line2);background:var(--card);color:var(--fern);font-size:17px;cursor:pointer;transition:.22s;display:flex;align-items:center;justify-content:center}
.mood-nav button:hover{background:rgba(126,152,113,.14)}
.mood-nav button:disabled{opacity:.3;cursor:default}
.mood-hint{color:var(--faint);font-size:12px;font-weight:700;letter-spacing:.02em;margin-top:12px}

/* ---- charts ---- */
.chart-grid{display:grid;grid-template-columns:1.4fr 1fr;gap:20px;margin-top:52px}
@media(max-width:900px){.chart-grid{grid-template-columns:1fr!important}}
.panel{background:var(--card);border:1px solid var(--line);border-radius:22px;padding:26px}
.panel h3{font-family:var(--disp);font-weight:700;font-size:18px;margin-bottom:3px;letter-spacing:-.02em}
.panel .psub{color:var(--faint);font-size:12.5px;margin-bottom:16px;font-weight:600}
.chart-box svg{width:100%;height:auto;display:block}
.datanote{margin-top:18px;font-size:12.5px;color:var(--soft);display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-weight:600}
.datanote .live{width:8px;height:8px;border-radius:50%;background:var(--good);animation:pulse 2.4s infinite}
.taplink{color:var(--amber);text-decoration:none;font-weight:800;white-space:nowrap}
.taplink:hover{text-decoration:underline}

/* ---- clip cards ---- */
.queue-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:18px;margin-top:48px}
@media(max-width:900px){.queue-grid{grid-template-columns:1fr}}
.clip{background:var(--card);border:1px solid var(--line);border-radius:22px;overflow:hidden;transition:.35s}
.clip:hover{transform:translateY(-6px);border-color:var(--line2);box-shadow:var(--shadow)}
.clip .thumb{height:150px;position:relative;display:flex;align-items:center;justify-content:center;overflow:hidden;
  background:linear-gradient(165deg,#f4ecd8,var(--card2))}
.clip .thumb .keysrow{position:absolute;left:0;right:0;bottom:0;display:flex;gap:4px;align-items:flex-end;height:38px;padding:0 18px;opacity:.5}
.clip .thumb .keysrow i{flex:1;background:linear-gradient(180deg,var(--leaf),var(--sage));border-radius:2px 2px 0 0;animation:eq 1.6s ease-in-out infinite}
@keyframes eq{0%,100%{height:22%}50%{height:100%}}
.clip .mood{position:relative;z-index:2;font-family:var(--disp);font-weight:800;font-size:34px;letter-spacing:-.02em;color:var(--fern)}
.clip .badge{position:absolute;top:12px;left:12px;font-weight:700;font-size:10.5px;background:rgba(249,250,240,.85);padding:5px 10px;border-radius:999px;border:1px solid var(--line);color:var(--soft)}
.clip .rank{position:absolute;top:12px;right:12px;font-weight:800;font-size:11px;color:var(--amber)}
.clip .body{padding:19px}
.clip .title{font-family:var(--disp);font-size:17px;font-weight:700;line-height:1.25;margin-bottom:9px;letter-spacing:-.01em}
.clip .cap{font-size:12.5px;color:var(--soft);background:var(--well);border:1px solid var(--line);border-radius:12px;padding:11px;line-height:1.5;margin-bottom:13px;word-break:break-word}
.clip .metrics{display:flex;gap:16px;font-size:12.5px;color:var(--soft);margin-bottom:14px;font-weight:600}
.clip .metrics b{color:var(--fern);font-family:var(--disp);font-weight:700;font-variant-numeric:tabular-nums}
.clip-actions{display:flex;gap:9px;align-items:stretch}
.clip-actions form{flex:1;margin:0;display:flex}
.pillbtn{flex:1;width:100%;text-align:center;font:700 12.5px var(--disp);padding:10px;border-radius:999px;cursor:pointer;transition:.22s;border:1px solid var(--line2);background:transparent;color:var(--fern)}
.pillbtn:hover{background:rgba(126,152,113,.14)}
.pillbtn.tt{background:var(--fern);color:#f2f5e6;border:none}
.pillbtn.tt:hover{background:#2f4c36;transform:translateY(-1px)}
.pillbtn.copied{background:var(--good);color:#f2f5e6;border:none}

/* ---- tiktok ---- */
.tt-grid{display:grid;grid-template-columns:1fr 1.3fr;gap:20px;margin-top:52px;align-items:start}
@media(max-width:900px){.tt-grid{grid-template-columns:1fr}}
.tt-stats{display:grid;grid-template-columns:repeat(2,1fr);gap:13px}
.tt-stat{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:20px}
.tt-stat .n{font-family:var(--disp);font-weight:800;font-size:28px;font-variant-numeric:tabular-nums;color:var(--amber)}
.tt-stat .l{color:var(--soft);font-size:12.5px;margin-top:5px;font-weight:700}
.tt-badge{grid-column:1/-1;display:flex;align-items:center;gap:10px;font-size:13px;color:var(--wood);
  background:rgba(226,171,99,.14);border:1px solid rgba(192,130,64,.35);border-radius:14px;padding:13px 16px;font-weight:700}
.tt-badge.ok{color:var(--good);background:rgba(76,138,83,.1);border-color:rgba(76,138,83,.35)}
.flow{list-style:none}
.flow li{display:flex;gap:16px;padding:15px 0;border-bottom:1px solid var(--line)}
.flow li:last-child{border-bottom:none}
.flow .step{width:33px;height:33px;flex-shrink:0;border-radius:50%;display:flex;align-items:center;justify-content:center;
  font-family:var(--disp);font-weight:800;font-size:13.5px;background:var(--mint);color:var(--fern)}
.flow h4{font-family:var(--disp);font-size:15px;margin-bottom:2px;font-weight:700;letter-spacing:-.01em}
.flow p{font-size:13px;color:var(--soft)}

/* ---- cta + footer ---- */
.cta{text-align:center;padding:clamp(84px,13vh,150px) 0}
.cta h2{font-family:var(--disp);font-weight:800;font-size:clamp(32px,5.6vw,68px);line-height:1.04;margin-bottom:22px;letter-spacing:-.035em}
.cta h2 .warm{color:var(--amber)}
footer{border-top:1px solid var(--line);padding:52px 0 60px;position:relative;z-index:3;background:rgba(230,233,210,.5)}
.foot-top{display:flex;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:32px;margin-bottom:38px}
.foot-blurb{max-width:340px;color:var(--soft);font-size:14px;margin-top:13px}
.foot-tabs{display:flex;flex-wrap:wrap;gap:10px 18px;margin-top:16px}
.foot-tabs a{color:var(--soft);text-decoration:none;font-size:13px;font-weight:700;transition:.2s}
.foot-tabs a:hover{color:var(--fern)}
.socials{display:flex;gap:13px}
.socials a{width:50px;height:50px;border-radius:16px;display:flex;align-items:center;justify-content:center;
  border:1px solid var(--line);background:var(--card);color:var(--fern);transition:.25s;text-decoration:none}
.socials a:hover{transform:translateY(-4px);box-shadow:var(--shadow)}
.socials a svg{width:23px;height:23px;fill:currentColor}
.social-label{text-align:right}
.social-label .h{font-family:var(--disp);font-weight:700;font-size:15px}
.social-label .s{font-size:13px;color:var(--soft);margin-top:2px}
.foot-bottom{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:16px;padding-top:24px;border-top:1px solid var(--line);color:var(--faint);font-size:12.5px;font-weight:600}
.foot-bottom a{color:var(--soft);text-decoration:none;margin-left:18px;transition:.2s;font-weight:700}
.foot-bottom a:hover{color:var(--fern)}
.toast{position:fixed;bottom:26px;left:50%;transform:translateX(-50%) translateY(140%);z-index:60;
  background:var(--card);border:1px solid rgba(76,138,83,.5);color:var(--ink);padding:13px 22px;border-radius:999px;
  font-size:13.5px;font-weight:700;box-shadow:var(--shadow);opacity:0;pointer-events:none;
  transition:transform .4s cubic-bezier(.19,1,.22,1),opacity .3s}
.toast.show{transform:translateX(-50%) translateY(0);opacity:1}

/* ---- reduced motion: instant, still, fully readable ---- */
@media (prefers-reduced-motion: reduce){
  html{scroll-behavior:auto}
  *{animation-duration:.001ms!important;animation-iteration-count:1!important;transition-duration:.001ms!important}
  .reveal{opacity:1!important;transform:none!important}
  .hero-title .line span,.hero-sub,.hero-actions,.room-wrap{opacity:1!important;transform:none!important;animation:none!important}
  #motes{display:none!important}
  .statement .w{opacity:1!important}
  .clip .thumb .keysrow i{animation:none!important;height:55%}
  .fnote{display:none!important}
}
</style>
__AMBIENTCSS__
</head>
<body>
__AMBIENT__
<div id="progress"></div>
<canvas id="motes"></canvas>

<nav id="nav">
  <a href="#home" class="brand"><span class="keys">__BRANDSVG__</span>PianoClip</a>
  <div class="navlinks" id="navlinks">
    <a href="#mission">Mission</a>
    <a href="#plan">12-Week Plan</a>
    <a href="#moods">Moods</a>
    <a href="#stats">Stats</a>
    <a href="#queue">Clips</a>
    <a href="#tiktok">TikTok</a>
  </div>
  <a class="nav-cta" href="/overview">Open dashboard →</a>
</nav>

<header class="hero wrap" id="home">
  <div class="eyebrow"><span class="pulse"></span><span id="heroEyebrow">Loading…</span></div>
  <h1 class="hero-title">
    <span class="line"><span>Slow piano,</span></span>
    <span class="line"><span><span class="soft">sharp</span> <span class="warm">data.</span></span></span>
  </h1>
  <p class="hero-sub">PianoClip is a quiet room where lamp-lit piano clips meet honest numbers —
  a <b>12-week experiment</b> in what makes people stay, run one calm upload at a time.</p>
  <div class="hero-actions">
    <a class="btn btn-primary" href="/overview">Open the dashboard</a>
    <a class="btn btn-ghost" href="#mission">Read the mission ↓</a>
  </div>
  <div class="room-wrap">
    <div class="keyboard-label"><span>◂ A quiet room — hover or tap the piano keys</span><span id="notename">— · —</span></div>
    <div class="room" id="room">
      <svg class="scene" viewBox="0 0 1200 470" preserveAspectRatio="xMidYMax slice" aria-hidden="true">
        <defs>
          <linearGradient id="wallG" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#e6ebcf"/><stop offset="1" stop-color="#d3ddba"/></linearGradient>
          <linearGradient id="skyG" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#d8e4c0"/><stop offset="1" stop-color="#adc696"/></linearGradient>
          <linearGradient id="deskG" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#96714a"/><stop offset="1" stop-color="#6d4f2c"/></linearGradient>
          <radialGradient id="glG"><stop offset="0" stop-color="#f6d9a0" stop-opacity=".8"/><stop offset="1" stop-color="#f6d9a0" stop-opacity="0"/></radialGradient>
          <radialGradient id="vinG" cx=".5" cy=".42" r=".78"><stop offset=".62" stop-color="#3a5a41" stop-opacity="0"/><stop offset="1" stop-color="#3a5a41" stop-opacity=".15"/></radialGradient>
          <pattern id="rp1" width="46" height="120" patternUnits="userSpaceOnUse" patternTransform="rotate(9)">
            <line x1="10" y1="0" x2="10" y2="20" stroke="#fbfdf3" stroke-width="2.1" stroke-linecap="round" opacity=".55"/></pattern>
          <pattern id="rp2" width="62" height="150" patternUnits="userSpaceOnUse" patternTransform="rotate(9)">
            <line x1="30" y1="0" x2="30" y2="26" stroke="#eef5df" stroke-width="1.6" stroke-linecap="round" opacity=".4"/></pattern>
          <clipPath id="winC"><rect x="86" y="62" width="300" height="252" rx="6"/></clipPath>
        </defs>
        <rect width="1200" height="470" fill="url(#wallG)"/>
        <!-- window: rain over green hills -->
        <rect x="70" y="46" width="332" height="292" rx="12" fill="#7c5a34"/>
        <rect x="86" y="62" width="300" height="252" rx="6" fill="url(#skyG)"/>
        <g clip-path="url(#winC)">
          <circle cx="152" cy="118" r="42" fill="#f2ecca" opacity=".6"/>
          <path d="M86,252 Q170,198 250,242 T386,232 V314 H86 Z" fill="#9db786"/>
          <path d="M86,280 Q190,238 290,274 T386,266 V314 H86 Z" fill="#83a06c"/>
          <path d="M148,252 l13,-36 l13,36 z" fill="#6d8f5e"/>
          <path d="M298,264 l15,-42 l15,42 z" fill="#66875a"/>
          <rect class="rainA" x="60" y="-260" width="360" height="640" fill="url(#rp1)"/>
          <rect class="rainB" x="60" y="-300" width="360" height="700" fill="url(#rp2)"/>
        </g>
        <rect x="228" y="62" width="10" height="252" fill="#7c5a34"/>
        <rect x="86" y="182" width="300" height="10" fill="#7c5a34"/>
        <rect x="58" y="330" width="356" height="14" rx="7" fill="#8a6a42"/>
        <!-- curtain rod + curtain -->
        <rect x="44" y="33" width="414" height="7" rx="3.5" fill="#6b4726"/>
        <circle cx="44" cy="36" r="6" fill="#5a4526"/><circle cx="458" cy="36" r="6" fill="#5a4526"/>
        <path class="curt" d="M400,40 C424,120 390,220 412,338 q10,16 34,16 L446,40 Z" fill="#5f7d55" opacity=".95"/>
        <path class="curt" d="M418,40 C430,140 414,240 428,352" stroke="#4c663f" stroke-width="2" fill="none" opacity=".6"/>
        <!-- plant on the sill -->
        <path d="M108,330 l5,-20 h26 l5,20 z" fill="#b98a4e"/>
        <path d="M120,310 C112,296 100,292 92,296 M126,310 C126,292 132,284 142,280 M132,310 C142,300 152,298 158,302"
          stroke="#54724e" stroke-width="2.5" fill="none"/>
        <ellipse cx="92" cy="295" rx="7" ry="4.5" fill="#5f7d55" transform="rotate(-28 92 295)"/>
        <ellipse cx="142" cy="279" rx="7.5" ry="4.5" fill="#7e9871" transform="rotate(-58 142 279)"/>
        <ellipse cx="158" cy="301" rx="7" ry="4.5" fill="#5f7d55" transform="rotate(20 158 301)"/>
        <!-- framed prints -->
        <rect x="452" y="128" width="54" height="68" rx="4" fill="#8a6a42"/>
        <rect x="458" y="134" width="42" height="56" fill="#eef0df"/>
        <path d="M462,176 l10,-16 l8,10 l7,-12 l9,18 z" fill="#7e9871"/>
        <circle cx="490" cy="146" r="5" fill="#e2ab63"/>
        <rect x="446" y="212" width="40" height="40" rx="4" fill="#8a6a42"/>
        <rect x="451" y="217" width="30" height="30" fill="#eef0df"/>
        <path d="M456,240 v-14 l16,-3 v14" stroke="#54724e" stroke-width="2" fill="none"/>
        <circle cx="456" cy="241" r="2.6" fill="#54724e"/><circle cx="472" cy="238" r="2.6" fill="#54724e"/>
        <!-- shelf one: books, radio, trailing plant -->
        <rect x="500" y="120" width="560" height="13" rx="4" fill="#8a6a42"/>
        <rect x="516" y="76" width="14" height="44" rx="2" fill="#54724e"/>
        <rect x="532" y="84" width="12" height="36" rx="2" fill="#c08240"/>
        <rect x="546" y="72" width="15" height="48" rx="2" fill="#7e9871"/>
        <rect x="563" y="82" width="11" height="38" rx="2" fill="#a97e2f"/>
        <rect x="576" y="76" width="13" height="44" rx="2" fill="#5f7d55"/>
        <g transform="rotate(-14 604 120)"><rect x="597" y="76" width="13" height="44" rx="2" fill="#8a6a42"/></g>
        <rect x="640" y="86" width="66" height="34" rx="8" fill="#7c5a34"/>
        <circle cx="658" cy="103" r="8" fill="#e8dcc0"/>
        <rect x="672" y="94" width="26" height="5" rx="2.5" fill="#e8dcc0" opacity=".7"/>
        <rect x="672" y="103" width="26" height="5" rx="2.5" fill="#e8dcc0" opacity=".5"/>
        <line x1="700" y1="86" x2="712" y2="64" stroke="#5a4526" stroke-width="2"/>
        <path d="M754,120 l5,-22 h28 l5,22 z" fill="#b98a4e"/>
        <path d="M768,98 C760,86 750,82 742,84 M773,98 C773,82 780,74 790,70" stroke="#54724e" stroke-width="2.5" fill="none"/>
        <ellipse cx="742" cy="83" rx="7" ry="4.5" fill="#5f7d55" transform="rotate(-26 742 83)"/>
        <ellipse cx="790" cy="69" rx="7.5" ry="4.5" fill="#7e9871" transform="rotate(-56 790 69)"/>
        <g class="vineS">
          <path d="M786,120 C796,158 776,196 790,238" stroke="#54724e" stroke-width="3" fill="none"/>
          <ellipse cx="792" cy="150" rx="8" ry="5" fill="#5f7d55" transform="rotate(-18 792 150)"/>
          <ellipse cx="780" cy="186" rx="8" ry="5" fill="#7e9871" transform="rotate(14 780 186)"/>
          <ellipse cx="790" cy="226" rx="9" ry="5.5" fill="#5f7d55" transform="rotate(-8 790 226)"/>
        </g>
        <rect x="826" y="80" width="14" height="40" rx="2" fill="#54724e"/>
        <rect x="842" y="88" width="12" height="32" rx="2" fill="#b25b41" opacity=".85"/>
        <rect x="856" y="74" width="15" height="46" rx="2" fill="#7e9871"/>
        <rect x="873" y="84" width="11" height="36" rx="2" fill="#c08240"/>
        <rect x="900" y="98" width="34" height="22" rx="4" fill="#5a4526"/>
        <circle cx="917" cy="109" r="7" fill="#3a2c1a" stroke="#e8dcc0" stroke-width="2"/>
        <rect x="956" y="70" width="16" height="50" rx="2" fill="#5f7d55"/>
        <rect x="974" y="80" width="12" height="40" rx="2" fill="#a97e2f"/>
        <rect x="988" y="76" width="14" height="44" rx="2" fill="#54724e"/>
        <g transform="rotate(12 1016 120)"><rect x="1010" y="78" width="13" height="42" rx="2" fill="#7e9871"/></g>
        <!-- polaroids pinned under the shelf -->
        <g transform="rotate(5 580 174)"><rect x="560" y="150" width="40" height="48" rx="3" fill="#f7f3e2"/><rect x="564" y="154" width="32" height="30" fill="#a7bd93"/></g>
        <g transform="rotate(-4 635 178)"><rect x="615" y="154" width="40" height="48" rx="3" fill="#f7f3e2"/><rect x="619" y="158" width="32" height="30" fill="#ccdabb"/></g>
        <g transform="rotate(3 690 172)"><rect x="670" y="148" width="40" height="48" rx="3" fill="#f7f3e2"/><rect x="674" y="152" width="32" height="30" fill="#e2ab63" opacity=".7"/></g>
        <!-- wall calendar -->
        <rect x="826" y="150" width="46" height="56" rx="4" fill="#f7f3e2"/>
        <rect x="826" y="150" width="46" height="14" rx="4" fill="#b25b41" opacity=".8"/>
        <circle cx="849" cy="150" r="2.5" fill="#5a4526"/>
        <path d="M834,172 h30 M834,180 h30 M834,188 h20" stroke="#c9c2a8" stroke-width="2"/>
        <!-- shelf two: metronome, camera, books -->
        <rect x="860" y="222" width="260" height="12" rx="4" fill="#8a6a42"/>
        <rect x="874" y="184" width="13" height="38" rx="2" fill="#7e9871"/>
        <rect x="889" y="190" width="11" height="32" rx="2" fill="#54724e"/>
        <rect x="902" y="180" width="14" height="42" rx="2" fill="#c08240"/>
        <path d="M948,222 l9,-52 h24 l9,52 z" fill="#7c5a34"/>
        <g class="pend"><line x1="969" y1="218" x2="969" y2="180" stroke="#e8dcc0" stroke-width="3"/><circle cx="969" cy="188" r="4.5" fill="#e2ab63"/></g>
        <rect x="1014" y="196" width="44" height="26" rx="6" fill="#5a4526"/>
        <circle cx="1036" cy="209" r="9" fill="#3a2c1a" stroke="#e8dcc0" stroke-width="2"/>
        <rect x="1020" y="190" width="12" height="6" rx="2" fill="#5a4526"/>
        <g transform="rotate(-10 1084 222)"><rect x="1078" y="182" width="13" height="40" rx="2" fill="#5f7d55"/></g>
        <!-- the desk -->
        <rect x="0" y="352" width="1200" height="118" fill="url(#deskG)"/>
        <rect x="0" y="352" width="1200" height="6" fill="#a8825a" opacity=".8"/>
        <path d="M60,392 q160,6 320,2 M700,412 q200,-6 380,2 M180,438 q240,8 420,0" stroke="#5f4327" stroke-width="2" opacity=".25" fill="none"/>
        <!-- warm pool of lamplight across the desk -->
        <ellipse class="lampGlow" cx="920" cy="356" rx="330" ry="110" fill="url(#glG)" opacity=".5"/>
        <!-- left of the piano: books + headphones -->
        <rect x="70" y="340" width="86" height="12" rx="3" fill="#54724e"/>
        <rect x="78" y="328" width="74" height="12" rx="3" fill="#c08240"/>
        <rect x="86" y="316" width="60" height="12" rx="3" fill="#7e9871"/>
        <path d="M190,348 a26,26 0 0 1 52,0" stroke="#3f4f3c" stroke-width="5" fill="none"/>
        <rect x="182" y="336" width="14" height="18" rx="6" fill="#3f4f3c"/>
        <rect x="236" y="336" width="14" height="18" rx="6" fill="#3f4f3c"/>
        <!-- right of the piano: mug + steam, sleeping cat, the lamp -->
        <ellipse cx="952" cy="352" rx="20" ry="4" fill="#5f4327" opacity=".5"/>
        <rect x="936" y="322" width="34" height="30" rx="6" fill="#b98a4e"/>
        <path d="M970,330 a9,9 0 0 1 0,16" stroke="#b98a4e" stroke-width="5" fill="none"/>
        <ellipse cx="953" cy="323" rx="14" ry="4" fill="#6d4f2c"/>
        <path class="steamA" d="M946,314 q-6,-10 0,-20 q6,-10 0,-16" stroke="#fbfdf3" stroke-width="3" fill="none" stroke-linecap="round"/>
        <path class="steamB" d="M960,314 q6,-10 0,-20 q-6,-10 0,-16" stroke="#fbfdf3" stroke-width="2.4" fill="none" stroke-linecap="round"/>
        <g class="catB">
          <path class="tailF" d="M978,344 q-22,-4 -18,-24 q3,-13 18,-13" stroke="#e9dfc8" stroke-width="9" fill="none" stroke-linecap="round"/>
          <ellipse cx="1042" cy="330" rx="56" ry="26" fill="#efe6d0"/>
          <ellipse cx="1062" cy="322" rx="20" ry="13" fill="#e2d3b0"/>
          <circle cx="998" cy="318" r="19" fill="#efe6d0"/>
          <path d="M984,305 l6,-13 l9,9 z" fill="#efe6d0"/><path d="M1002,301 l8,-11 l7,11 z" fill="#efe6d0"/>
          <path d="M987,303 l4,-8 l5,5 z" fill="#d9b8a6"/><path d="M1004,299 l5,-7 l4,7 z" fill="#d9b8a6"/>
          <path d="M989,319 q4,3 8,0 M1003,319 q4,3 8,0" stroke="#8a7a5c" stroke-width="2" fill="none" stroke-linecap="round"/>
          <path d="M997,325 q2,2 4,0" stroke="#c99b86" stroke-width="2" fill="none" stroke-linecap="round"/>
        </g>
        <text class="zzt z1" x="1016" y="286" font-size="15" fill="#8a997d">z</text>
        <text class="zzt z2" x="1030" y="271" font-size="12" fill="#8a997d">z</text>
        <text class="zzt z3" x="1042" y="258" font-size="10" fill="#8a997d">z</text>
        <ellipse class="lampGlow" cx="1078" cy="316" rx="150" ry="88" fill="url(#glG)" opacity=".65"/>
        <ellipse cx="1128" cy="352" rx="28" ry="7" fill="#5a4526"/>
        <path d="M1128,350 V296 Q1128,270 1102,266" stroke="#5a4526" stroke-width="6" fill="none" stroke-linecap="round"/>
        <g transform="rotate(-24 1102 266)"><path d="M1078,252 h48 l-10,30 h-28 z" fill="#c08240"/>
        <ellipse cx="1102" cy="284" rx="12" ry="5" fill="#f6d9a0"/></g>
        <!-- soft vignette -->
        <rect width="1200" height="470" fill="url(#vinG)"/>
      </svg>
      <div class="piano" id="piano">
        <div class="notesfly" id="notesLayer"></div>
        <div class="hamrow" id="hamrow"></div>
        <div class="fall"></div>
        <div class="keyboard" id="keyboard"></div>
      </div>
    </div>
  </div>
</header>

<div class="hills" aria-hidden="true"><svg viewBox="0 0 1440 120" preserveAspectRatio="none">
<path d="M0,70 C240,20 480,110 720,70 C960,30 1200,100 1440,60 V120 H0 Z" fill="#c5d3ac"/>
<path d="M0,90 C260,50 520,120 780,88 C1040,58 1240,110 1440,84 V120 H0 Z" fill="#b3c69a" opacity=".8"/>
</svg></div>

<section class="wrap" id="mission">
  <div class="sec-tag reveal">The mission</div>
  <h2 class="sec-title reveal d1">A tiny studio,<br>run like a <span class="soft">field study.</span></h2>
  <p class="lede reveal d2">Every clip is a small experiment. The dashboard behind this page catalogues each one,
  scores it against its siblings, and quietly reshapes tomorrow's plan.</p>
  <div class="mission-grid">
    <div class="mcard reveal d1"><div class="num">01 / CAPTURE</div><h3>Every performance, catalogued</h3>
      <p id="mCapture">Each piano clip is rendered, given a single mood-word title, and scored the moment it goes live.</p>
      <svg class="glyph" viewBox="0 0 24 24" fill="currentColor"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg></div>
    <div class="mcard reveal d2"><div class="num">02 / LEARN</div><h3>The data picks the winners</h3>
      <p id="mLearn">Which mood word lands? Which post hour travels? The dashboard surfaces top clips and best times.</p>
      <svg class="glyph" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 19L10 12l4 4 6-8"/></svg></div>
    <div class="mcard reveal d3"><div class="num">03 / GROW</div><h3>Winners travel further</h3>
      <p id="mGrow">The best clips cross to TikTok with one tap — same felt piano, new room, compounding reach.</p>
      <svg class="glyph" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M5 19C5 9 11 4 20 4c0 9-5 15-15 15z"/><path d="M5 19c3-5 7-9 11-11"/></svg></div>
  </div>
  <div class="statstrip">
    <div class="stat reveal d1"><div class="n" id="statViews">0</div><div class="l">Total YouTube views</div><div class="d" id="statViewsD">▲ across public clips</div></div>
    <div class="stat reveal d2"><div class="n" id="statClips">0</div><div class="l">Clips published</div><div class="d">▲ ~90 / week</div></div>
    <div class="stat reveal d3"><div class="n" id="statLikes">0</div><div class="l">Total likes</div><div class="d" id="statLikesD">▲ comments too</div></div>
    <div class="stat reveal d4"><div class="n" id="statAvg">0</div><div class="l">Avg. views / clip</div><div class="d neu" id="statAvgD">median —</div></div>
  </div>
</section>

<section class="statement wrap"><p id="stmt" data-text="Every clip is a small experiment in what makes people |stay|."></p></section>

<section class="wrap" id="plan">
  <div class="sec-tag reveal">The arc</div>
  <h2 class="sec-title reveal d1">Twelve weeks,<br><span class="warm">out in the open.</span></h2>
  <p class="lede reveal d2" id="planLede">Twelve weeks of deliberate posting — building the habit, learning the algorithm,
  and gathering the data that shapes everything after. Here's the whole arc.</p>
  <div class="timeline reveal d2" id="timeline"><div class="track" id="track"></div></div>
  <div class="phase-legend reveal d3">
    <span><i class="dotc" style="background:var(--sage)"></i>Done</span>
    <span><i class="dotc" style="background:var(--lamp)"></i>This week</span>
    <span><i class="dotc" style="background:var(--paper);border:2px solid var(--faint)"></i>Ahead</span>
  </div>
</section>

<section class="wrap" id="moods">
  <div class="sec-tag reveal">The vocabulary</div>
  <h2 class="sec-title reveal d1">Fifteen words,<br><span class="soft">ranked by real ears.</span></h2>
  <p class="lede reveal d2">Every title is one mood word. The slider ranks all fifteen by average views per clip — drag through and see which feelings carry.</p>
  <div class="moods-wrap reveal d2">
    <div class="mood-slider" id="moodTrack"></div>
    <div class="mood-nav"><button id="moodPrev" aria-label="Previous moods">←</button><button id="moodNext" aria-label="Next moods">→</button></div>
    <div class="mood-hint">Drag, scroll, or use the arrows · ranked live from the tracker</div>
  </div>
</section>

<section class="wrap" id="stats">
  <div class="sec-tag reveal">The numbers</div>
  <h2 class="sec-title reveal d1">Live from the <span class="soft">desk.</span></h2>
  <p class="lede reveal d2">The same figures the studio tabs run on, drawn straight from the tracker files — no mockups, no screenshots.</p>
  <div class="chart-grid">
    <div class="panel reveal d1"><h3>Views by project week</h3><div class="psub">grouped by scheduled publish week · amber = current</div>
      <div class="chart-box" id="chWeeks"></div>
      <div class="datanote"><span class="live"></span><span id="dataStamp">Live · pulled from PianoDashboard</span> · <a class="taplink" href="/stats">Open full stats →</a></div></div>
    <div class="panel reveal d2"><h3>Mood words by avg views</h3><div class="psub">top eight of fifteen</div>
      <div class="chart-box" id="chMoods"></div></div>
    <div class="panel reveal d1"><h3>Best hours to post</h3><div class="psub">average views by scheduled hour</div>
      <div class="chart-box" id="chHours"></div></div>
    <div class="panel reveal d2"><h3>Top clips, all-time</h3><div class="psub">by lifetime views</div>
      <div class="chart-box" id="chTop"></div></div>
  </div>
</section>

<section class="wrap" id="queue">
  <div class="sec-tag reveal">The winners</div>
  <h2 class="sec-title reveal d1">Today's <span class="warm">lamp-lit</span> three.</h2>
  <p class="lede reveal d2">The three highest-viewed clips on the channel right now — caption ready, one tap from TikTok.</p>
  <div class="queue-grid" id="queueGrid"></div>
</section>

<section class="wrap" id="tiktok">
  <div class="sec-tag reveal">The second room</div>
  <h2 class="sec-title reveal d1">Same piano,<br><span class="soft">new audience.</span></h2>
  <div class="tt-grid">
    <div class="reveal d1">
      <div class="tt-stats">
        <div class="tt-stat"><div class="n" id="ttPosts">0</div><div class="l">Posts published</div></div>
        <div class="tt-stat"><div class="n" id="ttViews">0</div><div class="l">Total views</div></div>
        <div class="tt-stat"><div class="n" id="ttLikes">0</div><div class="l">Likes</div></div>
        <div class="tt-stat"><div class="n" id="ttShares">0</div><div class="l">Shares</div></div>
        <div class="tt-badge" id="ttBadge">⏳ Connect TikTok and refresh on the TikTok Stats tab — captions auto-fill and stats populate here.</div>
      </div>
    </div>
    <div class="panel reveal d2">
      <ul class="flow">
        <li><span class="step">1</span><div><h4>YouTube finds the winners</h4><p>24 hours of stats crown each day's top clips on the candidates tab.</p></div></li>
        <li><span class="step">2</span><div><h4>One tap to cross-post</h4><p>Send any winner to TikTok as a draft — caption and hashtags pre-filled.</p></div></li>
        <li><span class="step">3</span><div><h4>You stay in control</h4><p>Nothing goes live until you post it from the TikTok app yourself.</p></div></li>
        <li><span class="step">4</span><div><h4>Both rooms feed the study</h4><p>TikTok stats flow back into the same 12-week dataset.</p></div></li>
      </ul>
    </div>
  </div>
</section>

<div class="hills" aria-hidden="true"><svg viewBox="0 0 1440 120" preserveAspectRatio="none">
<path d="M0,60 C260,110 520,26 780,66 C1040,104 1240,40 1440,72 V120 H0 Z" fill="#c5d3ac"/>
<path d="M0,88 C280,120 560,54 840,86 C1100,114 1280,70 1440,92 V120 H0 Z" fill="#b3c69a" opacity=".8"/>
</svg></div>

<section class="wrap cta">
  <div class="reveal">
    <h2 id="ctaWeek">The <span class="warm">song</span> keeps building.</h2>
    <p class="lede" style="margin:0 auto 30px;max-width:520px">Follow along, or step inside the studio and watch the numbers move.</p>
    <a class="btn btn-primary" href="/overview">Step into the studio</a>
  </div>
</section>

<footer>
  <div class="wrap">
    <div class="foot-top">
      <div>
        <a href="#home" class="brand"><span class="keys">__BRANDSVG__</span>PianoClip</a>
        <p class="foot-blurb">A lamp, a felt piano, and a spreadsheet that listens. Documenting the whole 12-week experiment in public.</p>
        <div class="foot-tabs">
          <a href="/overview">Overview</a><a href="/stats">Stats</a><a href="/tracker">Tracker</a>
          <a href="/tiktok-candidates">TikTok Candidates</a><a href="/tiktok-stats">TikTok Stats</a>
          <a href="/experiment">Experiment</a><a href="/data-science">Data Science</a>
        </div>
      </div>
      <div>
        <div class="social-label" style="margin-bottom:14px"><div class="h">Follow the journey</div><div class="s" id="footWeek">New clips daily</div></div>
        <div class="socials">
          <a href="https://www.youtube.com/@dustin.nghiem" target="_blank" rel="noopener" aria-label="YouTube"><svg viewBox="0 0 24 24"><path d="M23 12s0-3.6-.46-5.3a2.8 2.8 0 0 0-2-2C18.8 4.2 12 4.2 12 4.2s-6.8 0-8.54.5a2.8 2.8 0 0 0-2 2C1 8.4 1 12 1 12s0 3.6.46 5.3a2.8 2.8 0 0 0 2 2c1.74.5 8.54.5 8.54.5s6.8 0 8.54-.5a2.8 2.8 0 0 0 2-2C23 15.6 23 12 23 12zM9.8 15.3V8.7l5.7 3.3z"/></svg></a>
          <a href="https://www.tiktok.com/@dustinnghiem" target="_blank" rel="noopener" aria-label="TikTok"><svg viewBox="0 0 24 24"><path d="M16.6 5.82A4.28 4.28 0 0 1 15.54 3h-3.09v12.4a2.59 2.59 0 1 1-1.84-2.48V9.75a5.76 5.76 0 0 0-1-.09 5.68 5.68 0 1 0 5.68 5.68V9.29a7.35 7.35 0 0 0 4.3 1.38V7.58a4.34 4.34 0 0 1-2.99-1.76z"/></svg></a>
          <a href="https://www.instagram.com/dustinspiano/" target="_blank" rel="noopener" aria-label="Instagram"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="3" y="3" width="18" height="18" rx="5"/><circle cx="12" cy="12" r="4"/><circle cx="17.5" cy="6.5" r="1" fill="currentColor" stroke="none"/></svg></a>
        </div>
      </div>
    </div>
    <div class="foot-bottom">
      <span>© 2026 PianoClip · a 12-week piano data experiment</span>
      <span><a href="/overview">Dashboard</a><a href="#home">Back to top</a></span>
    </div>
  </div>
</footer>

<div class="toast" id="toast">Caption copied ✓</div>

<script>
const D = /*__DATA__*/{};
const RM = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
const fmt = n => (n==null?0:n).toLocaleString('en-US');
function esc(s){const d=document.createElement('div');d.textContent=s==null?'':String(s);return d.innerHTML;}

/* ---------- nav + scroll progress ---------- */
(function(){
  const nav=document.getElementById('nav'),bar=document.getElementById('progress');
  addEventListener('scroll',()=>{
    nav.classList.toggle('solid',scrollY>40);
    const h=document.documentElement.scrollHeight-innerHeight;
    bar.style.width=(h>0?(scrollY/h*100):0)+'%';
  },{passive:true});
})();

/* ---------- reveals ---------- */
const rObs=('IntersectionObserver' in window)&&!RM
  ? new IntersectionObserver(es=>{es.forEach(e=>{if(e.isIntersecting){e.target.classList.add('in');rObs.unobserve(e.target);}});},{rootMargin:'0px 0px -8% 0px'})
  : null;
document.querySelectorAll('.reveal').forEach(el=>{rObs?rObs.observe(el):el.classList.add('in');});

/* ---------- hero copy from live data ---------- */
(function(){
  const eb=document.getElementById('heroEyebrow');
  eb.textContent='Week '+D.week+' of '+D.total_weeks+' · '+fmt(D.total_views)+' views and counting';
  const cta=document.getElementById('ctaWeek');
  if(D.week<=D.total_weeks)cta.innerHTML='Week <span class="warm">'+D.week+' of '+D.total_weeks+'</span>. The song keeps building.';
  const fw=document.getElementById('footWeek');fw.textContent='Week '+D.week+' of '+D.total_weeks+' · new clips daily';
})();

/* ---------- count-up stats ---------- */
(function(){
  const items=[['statViews',D.total_views],['statClips',D.clip_count],['statLikes',D.total_likes],['statAvg',D.avg_views],
               ['ttPosts',D.tiktok.posts],['ttViews',D.tiktok.views],['ttLikes',D.tiktok.likes],['ttShares',D.tiktok.shares]];
  document.getElementById('statViewsD').textContent='▲ across '+fmt(D.clip_count)+' public clips';
  document.getElementById('statLikesD').textContent='▲ '+fmt(D.total_comments)+' comments too';
  document.getElementById('statAvgD').textContent='median '+fmt(D.median_views);
  if(D.connected_tiktok){const b=document.getElementById('ttBadge');b.classList.add('ok');b.textContent='✓ TikTok connected — drafts upload with one tap from the candidates tab.';}
  function run(el,to){
    if(RM||to<=0){el.textContent=fmt(to);return;}
    const t0=performance.now(),ms=900;
    (function step(t){const p=Math.min(1,(t-t0)/ms),e=1-Math.pow(1-p,3);
      el.textContent=fmt(Math.round(to*e));if(p<1)requestAnimationFrame(step);})(t0);
  }
  const seen=new WeakSet();
  const io=('IntersectionObserver' in window)?new IntersectionObserver(es=>{
    es.forEach(e=>{if(e.isIntersecting&&!seen.has(e.target)){seen.add(e.target);run(e.target,e.target._to);io.unobserve(e.target);}});
  },{threshold:.4}):null;
  items.forEach(([id,v])=>{const el=document.getElementById(id);if(!el)return;el._to=v||0;io?io.observe(el):run(el,v||0);});
})();

/* ---------- felt keybed (WebAudio, gentle) ---------- */
(function(){
  const kb=document.getElementById('keyboard'),nameEl=document.getElementById('notename');
  const NOTES=['C','C#','D','D#','E','F','F#','G','G#','A','A#','B'];
  const OCTAVES=2,START=48; /* C3..B4 */
  const whites=[],blacks=[];
  for(let o=0;o<OCTAVES;o++)for(let s=0;s<12;s++){
    const midi=START+o*12+s,name=NOTES[s]+(3+o);
    (NOTES[s].includes('#')?blacks:whites).push({midi,name});
  }
  const ww=100/whites.length;
  whites.forEach((k,i)=>{
    const el=document.createElement('div');el.className='wkey';
    el.style.left=(i*ww)+'%';el.style.width=ww+'%';el.dataset.midi=k.midi;el.dataset.name=k.name;
    kb.appendChild(el);
  });
  const bpos={1:0.62,3:1.66,6:3.6,8:4.62,10:5.66};
  blacks.forEach(k=>{
    const s=(k.midi-START)%12,o=Math.floor((k.midi-START)/12);
    const el=document.createElement('div');el.className='bkey';
    el.style.left=((o*7+bpos[s])*ww)+'%';el.style.width=(ww*0.62)+'%';
    el.dataset.midi=k.midi;el.dataset.name=k.name;
    kb.appendChild(el);
  });
  let ctx=null;
  function tone(midi){
    if(RM)return;
    try{
      ctx=ctx||new (window.AudioContext||window.webkitAudioContext)();
      if(ctx.state==='suspended')ctx.resume();
      const f=440*Math.pow(2,(midi-69)/12),t=ctx.currentTime;
      const o1=ctx.createOscillator(),o2=ctx.createOscillator(),g=ctx.createGain(),fl=ctx.createBiquadFilter();
      o1.type='triangle';o1.frequency.value=f;
      o2.type='sine';o2.frequency.value=f*2;o2.detune.value=4;
      fl.type='lowpass';fl.frequency.value=Math.min(2600,f*5);fl.Q.value=.4;
      g.gain.setValueAtTime(0,t);
      g.gain.linearRampToValueAtTime(.085,t+.008);
      g.gain.exponentialRampToValueAtTime(.0001,t+1.9);
      o1.connect(fl);o2.connect(fl);fl.connect(g);g.connect(ctx.destination);
      o1.start(t);o2.start(t);o1.stop(t+2);o2.stop(t+2);
    }catch(e){}
  }
  /* hammers behind the cutaway rail — one per white key, kicked on every press */
  const hamrow=document.getElementById('hamrow'),hams=[];
  whites.forEach(()=>{const h=document.createElement('span');h.className='ham';hamrow.appendChild(h);hams.push(h);});
  function whiteIndexFor(midi){
    let c=-1;
    for(let m=START;m<=midi;m++){if(!NOTES[(m-START)%12].includes('#'))c++;}
    return Math.max(0,Math.min(c,hams.length-1));
  }
  /* floating notes drifting up from the pressed key */
  const notesLayer=document.getElementById('notesLayer'),GLYPHS=['♪','♫','♩'];
  function spawnNote(el){
    if(RM||!notesLayer)return;
    const n=document.createElement('span');
    n.className='fnote'+(Math.random()<.4?' warm':'');
    n.textContent=GLYPHS[Math.floor(Math.random()*GLYPHS.length)];
    const r=el.getBoundingClientRect(),p=notesLayer.getBoundingClientRect();
    n.style.left=(r.left-p.left+r.width/2-6)+'px';
    n.style.setProperty('--dx',(Math.random()*48-24).toFixed(0)+'px');
    n.style.setProperty('--rot',(Math.random()*30-15).toFixed(0)+'deg');
    notesLayer.appendChild(n);
    setTimeout(()=>n.remove(),1550);
  }
  let last=null;
  function press(el){
    if(!el||el===last)return;last=el;
    el.classList.add('on');setTimeout(()=>el.classList.remove('on'),240);
    nameEl.textContent=el.dataset.name+' · felt';
    const h=hams[whiteIndexFor(+el.dataset.midi)];
    if(h){h.classList.add('hit');setTimeout(()=>h.classList.remove('hit'),150);}
    spawnNote(el);
    tone(+el.dataset.midi);
  }
  kb.addEventListener('pointerdown',e=>{const k=e.target.closest('.wkey,.bkey');last=null;press(k);});
  kb.addEventListener('pointerover',e=>{const k=e.target.closest('.wkey,.bkey');press(k);});
  kb.addEventListener('pointerleave',()=>{last=null;nameEl.textContent='— · —';});
})();

/* ---------- dust motes (restrained; off under reduced motion / hidden tab) ---------- */
(function(){
  if(RM)return;
  const cv=document.getElementById('motes'),cx=cv.getContext('2d');
  let W,H,motes=[],raf=null;
  function size(){W=cv.width=innerWidth*devicePixelRatio;H=cv.height=innerHeight*devicePixelRatio;
    cv.style.width=innerWidth+'px';cv.style.height=innerHeight+'px';}
  size();addEventListener('resize',size);
  const N=Math.min(26,Math.round(innerWidth/56));
  for(let i=0;i<N;i++)motes.push({
    x:Math.random(),y:Math.random(),r:(Math.random()*1.6+.7)*devicePixelRatio,
    vx:(Math.random()-.5)*.00005,vy:-(Math.random()*.00006+.00002),
    a:Math.random()*.5+.15,ph:Math.random()*6.28,warm:Math.random()<.35});
  function tick(t){
    cx.clearRect(0,0,W,H);
    motes.forEach(m=>{
      m.x+=m.vx;m.y+=m.vy;
      if(m.y<-.02){m.y=1.02;m.x=Math.random();}
      if(m.x<-.02)m.x=1.02;if(m.x>1.02)m.x=-.02;
      const tw=.55+.45*Math.sin(t*.0006+m.ph);
      cx.beginPath();cx.arc(m.x*W,m.y*H,m.r,0,6.28);
      cx.fillStyle=m.warm?'rgba(192,130,64,'+(m.a*tw*.5)+')':'rgba(126,152,113,'+(m.a*tw*.45)+')';
      cx.fill();
    });
    raf=requestAnimationFrame(tick);
  }
  function go(on){if(on&&!raf)raf=requestAnimationFrame(tick);else if(!on&&raf){cancelAnimationFrame(raf);raf=null;}}
  document.addEventListener('visibilitychange',()=>go(!document.hidden));
  go(true);
})();

/* ---------- statement scroll highlight ---------- */
(function(){
  const p=document.getElementById('stmt');
  const words=p.dataset.text.split(' ').map(w=>{
    const warm=w.startsWith('|');const clean=w.replace(/\|/g,'');
    return '<span class="w'+(warm?' warm':'')+'">'+esc(clean)+'</span>';
  });
  p.innerHTML=words.join(' ');
  const ws=[...p.querySelectorAll('.w')];
  if(RM){ws.forEach(w=>w.style.opacity=1);return;}
  addEventListener('scroll',()=>{
    const r=p.getBoundingClientRect();
    const prog=Math.min(1,Math.max(0,(innerHeight*.78-r.top)/(innerHeight*.66)));
    const lit=Math.floor(prog*ws.length);
    ws.forEach((w,i)=>w.style.opacity=i<lit?1:.16);
  },{passive:true});
})();

/* ---------- 12-week plan ---------- */
(function(){
  const track=document.getElementById('track');
  const PH={'Foundation':'var(--sage)','Rhythm':'var(--moss)','Scale':'var(--amber)','Harvest':'var(--wood)'};
  D.weeks.forEach((wk,i)=>{
    const n=i+1,el=document.createElement('div');
    el.className='wkcard reveal'+(n<D.week?' done':(n===D.week?' now':''));
    el.innerHTML='<div class="bead"></div><div class="wk" style="color:'+(PH[wk[0]]||'var(--sage)')+'">WK '+n+' · '+esc(wk[0]).toUpperCase()+'</div>'
      +'<h4>'+(n===D.week?'← You are here':(n<D.week?'Done':'Week '+n))+'</h4><p>'+esc(wk[1])+'</p>';
    track.appendChild(el);rObs?rObs.observe(el):el.classList.add('in');
  });
  /* center the current week INSIDE the horizontal timeline only — never scroll the page */
  const now=track.querySelector('.now'),tl=document.getElementById('timeline');
  if(now&&tl)setTimeout(()=>{
    const left=now.offsetLeft-(tl.clientWidth-now.offsetWidth)/2;
    tl.scrollTo({left:Math.max(0,left),behavior:RM?'auto':'smooth'});
  },600);
})();

/* ---------- moods slider ---------- */
(function(){
  const tr=document.getElementById('moodTrack');
  const max=Math.max(1,...D.moods.map(m=>m.avg));
  D.moods.forEach((m,i)=>{
    const el=document.createElement('div');
    el.className='mood-card'+(i===0?' lead':'');
    const bars=Array.from({length:10},(_,j)=>{
      const h=Math.max(8,Math.round((m.avg/max)*100*(.55+.45*Math.sin(j*1.7+i))));
      return '<i style="height:'+h+'%"></i>';}).join('');
    el.innerHTML='<div><div class="rank">'+(i===0?'★ LEADING WORD':'#'+(i+1)+' OF '+D.moods.length)+'</div>'
      +'<div class="word">'+esc(m.mood)+'</div>'
      +'<div class="lbl">'+fmt(m.n)+' clip'+(m.n===1?'':'s')+' titled this</div></div>'
      +'<div><div class="bignum">'+fmt(m.avg)+'</div><div class="lbl">avg views / clip · '+fmt(m.total)+' total</div>'
      +'<div class="spark">'+bars+'</div></div>';
    tr.appendChild(el);
  });
  const step=()=>Math.min(tr.clientWidth*.8,340);
  document.getElementById('moodPrev').onclick=()=>tr.scrollBy({left:-step(),behavior:RM?'auto':'smooth'});
  document.getElementById('moodNext').onclick=()=>tr.scrollBy({left:step(),behavior:RM?'auto':'smooth'});
  let down=false,sx=0,sl=0;
  tr.addEventListener('pointerdown',e=>{down=true;sx=e.clientX;sl=tr.scrollLeft;tr.classList.add('dragging');});
  addEventListener('pointermove',e=>{if(down)tr.scrollLeft=sl-(e.clientX-sx);});
  addEventListener('pointerup',()=>{down=false;tr.classList.remove('dragging');});
})();

/* ---------- calm SVG charts (no CDN, tiny, legible on paper) ---------- */
function barSVG(rows,opts){
  const o=Object.assign({h:230,padL:44,padR:10,padT:12,padB:30,rot:false},opts||{});
  const W=560,pw=W-o.padL-o.padR,ph=o.h-o.padT-o.padB;
  const max=Math.max(1,...rows.map(r=>r.v));
  const slot=pw/Math.max(1,rows.length),bw=Math.min(38,slot*.64),base=o.padT+ph;
  let s='<svg viewBox="0 0 '+W+' '+o.h+'" preserveAspectRatio="xMidYMid meet" style="font-family:Manrope,sans-serif">';
  s+='<defs><linearGradient id="gS" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#7e9871"/><stop offset="1" stop-color="#a7bd93"/></linearGradient>'
   +'<linearGradient id="gA" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#e2ab63"/><stop offset="1" stop-color="#c08240"/></linearGradient></defs>';
  [0,.5,1].forEach(f=>{
    const y=o.padT+ph*(1-f),v=Math.round(max*f);
    const lab=v>=1000?(v/1000).toFixed(v>=10000?0:1)+'k':v;
    s+='<line x1="'+o.padL+'" y1="'+y+'" x2="'+(W-o.padR)+'" y2="'+y+'" stroke="rgba(72,96,62,.12)"/>'
     +'<text x="'+(o.padL-6)+'" y="'+(y+3)+'" text-anchor="end" font-size="10" fill="#8a997d">'+lab+'</text>';
  });
  rows.forEach((r,i)=>{
    const h=r.v/max*ph,x=o.padL+slot*i+(slot-bw)/2,y=base-h;
    s+='<rect x="'+x.toFixed(1)+'" y="'+y.toFixed(1)+'" width="'+bw.toFixed(1)+'" height="'+Math.max(1.5,h).toFixed(1)
     +'" rx="6" fill="url(#'+(r.hot?'gA':'gS')+')"><title>'+esc(r.l)+': '+fmt(r.v)+'</title></rect>';
    const tx=x+bw/2,ty=o.h-o.padB+13;
    s+=o.rot
      ?'<text x="'+tx.toFixed(1)+'" y="'+ty+'" font-size="9" fill="#8a997d" text-anchor="end" transform="rotate(-34 '+tx.toFixed(1)+' '+ty+')">'+esc(r.l)+'</text>'
      :'<text x="'+tx.toFixed(1)+'" y="'+ty+'" text-anchor="middle" font-size="9.5" fill="#8a997d">'+esc(r.l)+'</text>';
  });
  return s+'</svg>';
}
(function(){
  document.getElementById('chWeeks').innerHTML=barSVG(
    D.weekly_views.map(w=>({l:'W'+w.week,v:w.views,hot:w.week===D.week})),{h:260});
  document.getElementById('chMoods').innerHTML=barSVG(
    D.moods.slice(0,8).map((m,i)=>({l:m.mood.slice(0,7),v:m.avg,hot:i===0})),{h:230,rot:true});
  const hrs=[...D.best_hours].sort((a,b)=>b.avg-a.avg).slice(0,8).sort((a,b)=>a.hour-b.hour);
  const bestH=Math.max(1,...hrs.map(h=>h.avg));
  document.getElementById('chHours').innerHTML=barSVG(
    hrs.map(h=>({l:h.label,v:h.avg,hot:h.avg===bestH})),{h:230});
  document.getElementById('chTop').innerHTML=barSVG(
    D.top_clips.slice(0,6).map((c,i)=>({l:c.mood.slice(0,8),v:c.views,hot:i===0})),{h:260,rot:true});
  const dt=new Date();
  document.getElementById('dataStamp').textContent='Live · rendered '+dt.toLocaleDateString('en-US',{month:'short',day:'numeric'})+' '+dt.toLocaleTimeString('en-US',{hour:'numeric',minute:'2-digit'});
})();

/* ---------- top-clip cards + captions + TikTok post ---------- */
(function(){
  const HASH=D.hashtags.join(' ');
  const qg=document.getElementById('queueGrid');
  D.top_clips.slice(0,3).forEach((c,i)=>{
    const cap=c.mood+' 🍃 '+HASH,capEsc=esc(cap),file=c.id+'.mp4';
    const bars=Array.from({length:9},()=>'<i style="animation-delay:'+(Math.random()*1.6).toFixed(2)+'s"></i>').join('');
    const el=document.createElement('div');el.className='clip reveal d'+(i+1);
    el.innerHTML='<div class="thumb"><div class="keysrow">'+bars+'</div><span class="mood">'+esc(c.mood)+'</span>'
      +'<span class="badge">'+esc(c.id)+'.mp4</span><span class="rank">'+esc(c.rank)+'</span></div>'
      +'<div class="body"><div class="title">'+esc(c.mood)+' 🍃</div>'
      +'<div class="cap">'+capEsc+'</div>'
      +'<div class="metrics"><span>Views <b>'+fmt(c.views)+'</b></span><span>Likes <b>'+fmt(c.likes)+'</b></span></div>'
      +'<div class="clip-actions">'
      +'<button class="pillbtn copy" data-cap="'+capEsc+'">Copy caption</button>'
      +'<form method="post" action="/tiktok/post" data-owner-only>'
      +'<input type="hidden" name="clip_filename" value="'+esc(file)+'">'
      +'<input type="hidden" name="caption" value="'+capEsc+'">'
      +'<button type="submit" class="pillbtn tt">Send to TikTok ▶</button>'
      +'</form></div></div>';
    qg.appendChild(el);rObs?rObs.observe(el):el.classList.add('in');
  });
  const toast=document.getElementById('toast');
  function showToast(m){toast.textContent=m;toast.classList.add('show');clearTimeout(toast._t);toast._t=setTimeout(()=>toast.classList.remove('show'),2200);}
  qg.addEventListener('click',e=>{const cp=e.target.closest('.copy');
    if(cp){const t=cp.dataset.cap;if(navigator.clipboard)navigator.clipboard.writeText(t);
      cp.textContent='Copied ✓';cp.classList.add('copied');showToast('Caption copied ✓');
      setTimeout(()=>{cp.textContent='Copy caption';cp.classList.remove('copied')},1800);}});
})();
</script>
</body>
</html>'''


def render_landing_l() -> str:
    """The Lofi Piano Desk mission page at '/', wired to the same live data."""
    data = d.landing_page_data()
    data["weeks"] = d.LANDING_WEEK_PLAN
    return (
        _LANDING_L
        .replace("__FONTHEAD__", FONT_HEAD_L)
        .replace("__BRANDSVG__", BRAND_SVG_L)
        .replace("__AMBIENTCSS__", AMBIENT_CSS)
        .replace("__AMBIENT__", AMBIENT_HTML)
        .replace("/*__DATA__*/{}", "/*__DATA__*/" + json.dumps(data))
    )


# ---------------------------------------------------------------------------
#  OVERVIEW  (/overview)
# ---------------------------------------------------------------------------
def render_overview_l() -> str:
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
    labels = [str(r.get("label", "")) for r in rows1d]
    data = [int(r.get("views", 0)) for r in rows1d]
    hot = [i for i, r in enumerate(rows1d) if r.get("fill")]
    chart_svg = bar_chart_l(labels, data, hot)

    log_lines = d.live_dashboard_log_lines(40)
    log_html = "".join(
        f'<div class="ln {d._log_line_class(l[8:].lstrip())}"><span class="t">{html.escape(l[:5])}</span>'
        f'{html.escape(d._pretty_log_message(l[8:180].lstrip()))}</div>'
        for l in log_lines
    ) or '<div class="skel" style="width:82%"></div><div class="skel" style="width:64%"></div><div class="skel" style="width:73%"></div>'

    pending = d.count_pending_clips()
    try:
        first_slot = d.format_queue_time(d.generate_schedule(1)[0].isoformat()) if pending else ""
    except Exception:  # noqa: BLE001 - a scheduling hiccup must not break the page
        first_slot = ""
    quota = d.quota_status()
    quota_pct = min(100, round(int(quota["used"]) / int(quota["cap"]) * 100))
    if quota["exhausted"]:
        quota_txt = f'{quota["used"]} of {quota["cap"]} · daily limit hit'
        quota_cls = " hot"
    elif int(quota["remaining"]) <= max(1, int(quota["cap"]) // 10):
        quota_txt = f'{quota["used"]} of {quota["cap"]} · {quota["remaining"]} left'
        quota_cls = " warn"
    else:
        quota_txt = f'{quota["used"]} of {quota["cap"]} · {quota["remaining"]} left'
        quota_cls = ""
    busy = running or stats_running

    run_progress = (
        f'<div class="runprog{" on" if busy else ""}" id="runProg">'
        '<div class="track"><div class="fill indet" id="runFill"></div></div>'
        '<div class="lbl"><span id="runLabel">'
        + ("Run in progress…" if running else ("Refreshing YouTube stats…" if stats_running else ""))
        + '</span>'
        '<form class="inline" action="/stop" method="post" data-owner-only id="stopForm"'
        + ('' if running else ' style="display:none"') +
        '><input type="hidden" name="redirect_to" value="/overview">'
        '<button class="btn stop" type="submit">■ Stop</button></form>'
        '</div></div>'
    )
    quota_meter = (
        '<div class="quota" data-owner-only>'
        '<div class="qrow"><span class="ql">YouTube uploads today</span>'
        f'<span class="qv{quota_cls}" id="quotaTxt">{quota_txt}</span></div>'
        f'<div class="track"><div class="fill{" hot" if quota["exhausted"] else ""}" id="quotaFill" style="width:{quota_pct}%"></div></div>'
        '</div>'
    )
    log_feed = (
        '<div class="logwrap" data-owner-only>'
        '<div class="logbar"><span class="ll">Live activity log</span>'
        '<span class="lastrun" id="lastRun"></span>'
        '<button type="button" id="logFullBtn">⛶ Expand</button></div>'
        f'<div class="log" id="liveLog">{log_html}</div></div>'
    )
    confirm_modal = (
        '<div class="modal-back" id="runModal" data-owner-only>'
        '<div class="modal"><h3>Start Clip + Upload?</h3>'
        '<p class="sub" id="runModalText"></p>'
        '<div class="modal-actions">'
        '<button class="btn" type="button" id="runCancel">Cancel</button>'
        '<button class="btn primary" type="button" id="runConfirm">Yes, start the run</button>'
        '</div></div></div>'
    )

    body = (
        '<div class="row r-2 mt">'
        '<div class="panel rv"><p class="eyebrow">Total channel views</p>'
        f'<div class="hero-num" data-live="total_views">{total_views:,}</div>'
        f'<div class="sub" style="margin-top:8px">+<b style="color:var(--good)" data-live="today_views">{delta:,}</b> overnight · best hour <b style="color:var(--amber)">{html.escape(best_hour)}</b> · today’s gains below</div>'
        f'{chart_svg}</div>'
        '<div class="panel rv"><h3>Live activity</h3>'
        + run_progress + quota_meter +
        '<div class="now-card" style="margin-top:14px"><div class="big-np"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg></div>'
        f'<div><b style="font-size:15px" id="liveState">{"Pipeline running…" if running else ("Refreshing YouTube stats…" if stats_running else "Pipeline idle · ready")}</b>'
        '<div class="sub" style="margin-top:2px">Drop videos in input, then Clip + Upload</div></div></div>'
        '<form id="upform" class="upzone" action="/upload" method="post" enctype="multipart/form-data" data-owner-only>'
        '<input type="hidden" name="upload_action" value="upload_and_clip">'
        '<input id="upfile" type="file" name="videos" accept=".mp4,.mov" multiple style="color:var(--soft);font-size:12px;margin-bottom:10px"><br>'
        '<button class="btn primary" type="submit">Upload &amp; clip</button>'
        '<div id="upprog" style="display:none;margin-top:12px">'
        '<div style="height:9px;border-radius:6px;background:var(--well);overflow:hidden">'
        '<div id="upbar" style="height:100%;width:0%;background:linear-gradient(90deg,var(--sage),var(--lamp));transition:width .15s"></div></div>'
        '<div id="upmsg" class="sub" style="margin-top:7px;font-size:12px">Uploading… 0%</div></div>'
        '</form>'
        + log_feed + '</div>'
        '</div>'
        '<div class="row r-4 mt">'
        f'<div class="chip rv"><div class="l">Input videos</div><div class="v" id="inputCount" data-live="input_count">{input_count}</div></div>'
        f'<div class="chip rv"><div class="l">Clips ready</div><div class="v" data-live="clip_count">{clip_count:,}</div></div>'
        f'<div class="chip rv"><div class="l">Next post</div><div class="v" style="font-size:15px" data-live-text="next_post">{next_post}</div></div>'
        f'<div class="chip rv"><div class="l">Uploaded today</div><div class="v" data-live="uploaded_today">{uploaded_today}</div></div>'
        '</div>'
        + confirm_modal + _recolor(d.UPLOAD_PROGRESS_SCRIPT)
    )
    pill_label = "Running" if running else ("Refreshing stats…" if stats_running else "Ready")
    ready = '<span class="pill ready"><span class="d"></span><span id="livePill">' + pill_label + '</span></span>'
    top_actions = ready + (
        f'<form class="inline" action="/run" method="post" data-owner-only id="runForm" '
        f'data-pending="{len(pending)}" data-first-slot="{html.escape(first_slot)}">'
        '<input type="hidden" name="redirect_to" value="/overview">'
        '<button class="btn primary" type="submit"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M12 5v14M5 12h14"/></svg>Clip + Upload</button></form>'
        '<form class="inline" action="/refresh-stats" method="post" data-owner-only><input type="hidden" name="redirect_to" value="/overview">'
        '<button class="btn" type="submit"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12a9 9 0 1 1-3-6.7M21 4v5h-5"/></svg>Refresh</button></form>'
    )
    return render_page_l(
        "overview", "The desk", "Overview",
        "Your whole Shorts studio, one calm glance.", body,
        top_actions=top_actions,
    )


# ---------------------------------------------------------------------------
#  YOUTUBE STATS  (/stats)
# ---------------------------------------------------------------------------
def render_stats_l(selected_range: str = "1d", *_ignore, **_kw) -> str:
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
    labels = [str(r.get("label", "")) for r in rows1w]
    data = [int(r.get("views", 0)) for r in rows1w]
    top_i = data.index(max(data)) if data and max(data) > 0 else -1
    chart_svg = bar_chart_l(labels, data, [top_i] if top_i >= 0 else [])

    def kpi(cls, lab, val, delta_txt, dcolor="", live="", spark=""):
        style = f' style="color:{dcolor}"' if dcolor else ""
        live_attr = f' data-live="{live}"' if live else ""
        return (
            f'<div class="kpi rv {cls}"><div class="lab">{lab}</div><div class="val"{live_attr}>{val}</div>'
            f'<div class="d"{style}>{delta_txt}</div>{spark}</div>'
        )

    views_7d = [int(r.get("views", 0)) for r in rows1w]
    kpis = (
        '<div class="row r-4 mt">'
        + kpi("kc-g", "Total Views", f"{total_views:,}", f'▲ <span data-live="today_views">{delta:,}</span> today',
              live="total_views", spark=d.svg_sparkline(views_7d, "#4c8a53"))
        + kpi("kc-b", "Tracked Clips", f"{tracked:,}", f'<span data-live="clip_count">{clips_ready:,}</span> clips ready')
        + kpi("kc-t", "Upload Records", f"{uploads:,}", f'▲ <span data-live="uploaded_today">{uploaded_today}</span> today',
              live="upload_records", spark=d.svg_sparkline(d._uploads_last_7_days(), "#c08240"))
        + kpi("kc-a", "Engagement", f"{engagement:.2f}%", f"{total_likes:,} likes · {total_comments:,} comments", "var(--faint)")
        + '</div>'
    )

    ranked = sorted(latest_rows, key=lambda r: d.parse_stat_int(r.get("view_count", "")), reverse=True)[:6]
    top_rows = []
    for i, r in enumerate(ranked, 1):
        cap = d._cap(r.get("title", ""), r.get("clip_filename", ""))
        top_rows.append(
            f'<div class="lead"><div class="rk">{i}</div><div class="nm"><b>{cap}</b><small>{html.escape(r.get("clip_filename", ""))}</small></div>'
            f'<div class="nu"><b>{d.parse_stat_int(r.get("view_count", "")):,}</b><small>{d.parse_stat_int(r.get("like_count", "")):,} likes</small></div></div>'
        )
    top_html = "".join(top_rows) or '<p class="sub">No ranked videos yet.</p>'

    hours = d.best_posting_hours()[:8]
    maxv = max((float(h["average_views"]) for h in hours), default=1) or 1
    pk = "".join(
        f'<div class="pk {"best" if i == 0 else ""}"><div class="v">{float(h["average_views"]):,.0f}</div>'
        f'<div class="col" style="height:{max(6, round(float(h["average_views"]) / maxv * 100))}%"></div><div class="h">{html.escape(str(h["hour"]))}</div></div>'
        for i, h in enumerate(hours)
    )

    from collections import Counter
    qrows = d.build_queue_rows()
    counts = Counter(d.queue_status(r.get("status", ""), r.get("scheduled_publish_time", "")) for r in qrows)
    now = datetime.now(ZoneInfo(config.TIMEZONE))
    upcoming = sorted(
        [r for r in qrows if (p := d.parse_iso_datetime(r.get("scheduled_publish_time", ""))) and p > now],
        key=lambda r: d.parse_iso_datetime(r.get("scheduled_publish_time", "")),
    )[:8]
    play = '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>'
    qlog_rows = []
    for i, r in enumerate(upcoming):
        np = play if i == 0 else f'<b style="font-size:13px">{i + 1}</b>'
        cap = d._cap(r.get("title", ""), r.get("clip_filename", ""))
        qlog_rows.append(
            f'<div class="set"><div class="np">{np}</div>'
            f'<div class="mid"><b>{cap}</b><small>{html.escape(r.get("clip_filename", ""))}</small></div>'
            f'<div class="time">{html.escape(r.get("display_time", ""))}</div><span class="badge sch">Scheduled</span></div>'
        )
    qlog = "".join(qlog_rows) or '<p class="sub">Nothing scheduled ahead.</p>'

    ds_btn = '<a class="btn" href="/data-science"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 6h16M4 12h16M4 18h10"/></svg>Data-Science Tracker</a>'

    body = (
        kpis
        + '<div class="row r-2 mt">'
        f'<div class="panel rv"><h3>Views gained · last 7 days <small>· amber = best day</small></h3>{chart_svg}</div>'
        f'<div class="panel rv"><h3>Top performers</h3>{top_html}</div>'
        '</div>'
        f'<div class="panel mt rv"><h3>Best posting hours <small>· taller key = more avg views · amber = the lamp-lit hour</small></h3><div class="pk-wrap">{pk}</div></div>'
        '<div class="panel mt rv"><div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:12px">'
        '<h3 style="margin:0">Upcoming queue <small>· next tracks cued to post</small></h3>'
        f'<span style="color:var(--soft);font-size:12.5px;font-weight:800"><span style="color:var(--good)">{counts.get("uploaded", 0)}</span> uploaded · <span style="color:var(--moss)">{counts.get("scheduled", 0)}</span> scheduled</span></div>'
        f'{qlog}</div>'
    )
    top_actions = ds_btn + (
        '<form class="inline" action="/refresh-stats" method="post" data-owner-only><input type="hidden" name="redirect_to" value="/stats">'
        '<button class="btn primary" type="submit"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12a9 9 0 1 1-3-6.7M21 4v5h-5"/></svg>Refresh Stats</button></form>'
    )
    return render_page_l(
        "stats", "The listening room", "YouTube Stats",
        "Where and when your clips actually land.", body,
        top_actions=top_actions,
    )


# ---------------------------------------------------------------------------
#  TIKTOK CANDIDATES  (/tiktok-candidates)
# ---------------------------------------------------------------------------
def render_tiktok_candidates_l(selected_date: str = "") -> str:
    _ = selected_date
    today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
    medal = ["\U0001f947", "\U0001f948", "\U0001f949"]
    cls = ["gold", "silver", "bronze"]

    def download_btn(clip_filename: str) -> str:
        if not clip_filename:
            return ''
        if not (config.CLIPS_DIR / clip_filename).exists():
            return '<div class="sub" style="margin-top:12px;font-size:11.5px">clip file not on disk</div>'
        href = "/clips/" + quote(clip_filename)
        return (
            f'<a class="btn primary" href="{html.escape(href)}" download '
            'style="width:100%;justify-content:center;margin-top:12px">'
            + d.DOWNLOAD_CLIP_ICON + 'Download clip</a>'
        )

    tiktok_connected = tiktok.is_connected()

    def post_btn(clip_filename: str, caption: str, compact: bool = False) -> str:
        if not clip_filename or not (config.CLIPS_DIR / clip_filename).exists():
            return ''
        label = 'Send' if compact else 'Send to TikTok'
        icon = '' if compact else d.TIKTOK_ICON
        if compact:
            btn_style = 'padding:4px 10px;font-size:12px'
            wrap_style = 'display:inline'
        else:
            btn_style = 'width:100%;justify-content:center'
            wrap_style = 'margin-top:8px;width:100%'
        if not tiktok_connected:
            a_style = btn_style if compact else 'width:100%;justify-content:center;margin-top:8px'
            return (
                f'<a class="btn" data-owner-only href="/tiktok/connect" style="{a_style}" '
                f'title="Connect your TikTok account first">{icon}{label}</a>'
            )
        return (
            f'<form class="inline" action="/tiktok/post" method="post" data-owner-only '
            "onsubmit=\"return confirm('Send this clip to your TikTok inbox as a draft? "
            "You will finish the caption and post it from the TikTok app.');\" "
            f'style="{wrap_style}">'
            f'<input type="hidden" name="clip_filename" value="{html.escape(clip_filename)}">'
            f'<input type="hidden" name="caption" value="{html.escape(caption)}">'
            f'<button class="btn" type="submit" style="{btn_style}">{icon}{label}</button>'
            '</form>'
        )

    def caption_box(title: str, clip_filename: str, compact: bool = False) -> str:
        cap = d.tiktok_caption(title, clip_filename)
        cap_attr = html.escape(cap)
        copy_js = (
            "navigator.clipboard.writeText(this.getAttribute('data-cap'));"
            "var t=this.textContent;this.textContent='Copied';"
            "setTimeout(function(b){return function(){b.textContent=t}}(this),1300);"
        )
        if compact:
            return (
                f'<button class="btn" type="button" data-owner-only data-cap="{cap_attr}" '
                f'style="padding:4px 10px;font-size:12px" onclick="{copy_js}">Copy caption</button>'
            )
        preview = html.escape(cap.replace("\n\n", "  "))
        return (
            '<div data-owner-only style="margin-top:8px;text-align:left">'
            f'<div class="sub" style="font-size:11.5px;line-height:1.4;white-space:normal;'
            f'opacity:.85;margin-bottom:5px">{preview}</div>'
            f'<button class="btn" type="button" data-cap="{cap_attr}" '
            f'style="width:100%;justify-content:center;padding:5px 10px;font-size:12px" '
            f'onclick="{copy_js}">Copy caption</button>'
            '</div>'
        )

    all_days = d.tiktok_candidate_days()
    blocks = []
    for day in all_days:
        try:
            day_d = datetime.fromisoformat(str(day["date"])).date()
        except ValueError:
            continue
        if (today - day_d).days > 6:
            continue
        cand = list(day["candidates"])[:3]
        pods = []
        for i, c in enumerate(cand):
            title = d._cap(str(c["title"]), str(c["clip_filename"]))
            clip_fn = str(c["clip_filename"])
            pods.append(
                f'<div class="pod {cls[i]}"><div class="medal">{medal[i]}</div><div class="w">{title}</div>'
                f'<div class="c">{html.escape(clip_fn)}</div>'
                f'<div class="met"><b>{int(c["views"]):,}</b> views · <b>{int(c["likes"]):,}</b> likes</div>'
                f'{download_btn(clip_fn)}{post_btn(clip_fn, d._clean_title(str(c["title"]), clip_fn))}'
                f'{caption_box(str(c["title"]), clip_fn)}</div>'
            )
        while len(pods) < 3:
            pods.append('<div class="pod"><div class="met sub">—</div></div>')
        ordered = pods[1] + pods[0] + pods[2]
        age = (today - day_d).days
        if age == 0:
            qualifier = "Today"
        elif age == 1:
            qualifier = "Yesterday"
        else:
            qualifier = day_d.strftime("%A")
        label = f'<b>{html.escape(qualifier)}</b> · {html.escape(d.format_stats_date(str(day["date"])))}'
        blocks.append(f'<div class="day-block rv"><h4>{label}</h4><div class="podium">{ordered}</div></div>')

    grid = "".join(blocks) or '<div class="panel"><div class="placeholder"><h3>No candidates in the past week</h3><div>Once clips have 24h of stats they appear here.</div></div></div>'

    how_panel = (
        '<div class="panel rv" style="margin-bottom:16px;display:flex;align-items:center;'
        'justify-content:space-between;gap:16px;flex-wrap:wrap">'
        '<div style="max-width:640px">'
        '<h3 style="margin:0 0 4px">Post them yourself, one tap at a time</h3>'
        '<span class="sub">Open the TikTok upload page and log in, then <b>Download clip</b> on any '
        'winner below and drag the file in. You decide what goes live — nothing posts automatically.</span>'
        '</div>'
        '<a class="btn primary" href="https://www.tiktok.com/tiktokstudio/upload" target="_blank" rel="noopener">'
        + d.TIKTOK_ICON + 'Open TikTok Upload</a>'
        '</div>'
    )

    banner = ''
    if d.TIKTOK_RESULT.get("error"):
        banner = (
            '<div class="panel" data-owner-only style="margin-bottom:16px;border-left:3px solid var(--err)">'
            f'<b style="color:var(--err)">{html.escape(d.TIKTOK_RESULT["error"])}</b></div>'
        )
    elif d.TIKTOK_RESULT.get("message"):
        banner = (
            '<div class="panel" data-owner-only style="margin-bottom:16px;border-left:3px solid var(--good)">'
            f'<b style="color:var(--good)">{html.escape(d.TIKTOK_RESULT["message"])}</b></div>'
        )

    if tiktok_connected:
        disp = tiktok.connected_display()
        who = html.escape(disp.get("display_name") or "your TikTok account")
        connect_panel = (
            '<div class="panel rv" data-owner-only style="margin-bottom:16px;display:flex;'
            'align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap">'
            '<div style="max-width:640px">'
            f'<h3 style="margin:0 0 4px">Connected as {who} · draft upload is on</h3>'
            '<span class="sub">Hit <b>Send to TikTok</b> on any winner below and it uploads to your '
            'TikTok app as a <b>draft</b> — open TikTok, tap the notification, add a caption and post it '
            'when you want. Nothing goes live until you post it yourself.</span>'
            '</div>'
            '<a class="btn" href="/tiktok/disconnect">Disconnect</a>'
            '</div>'
        )
    else:
        connect_panel = (
            '<div class="panel rv" data-owner-only style="margin-bottom:16px;display:flex;'
            'align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap">'
            '<div style="max-width:640px">'
            '<h3 style="margin:0 0 4px">Connect your TikTok account</h3>'
            '<span class="sub">Authorize once to turn on one-click posting from this page. '
            f'Callback in use: <code>{html.escape(tiktok.redirect_uri())}</code></span>'
            '</div>'
            '<a class="btn primary" href="/tiktok/connect">' + d.TIKTOK_ICON + 'Connect TikTok</a>'
            '</div>'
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
        rows = []
        for i, c in enumerate(cands):
            clip_fn = str(c["clip_filename"])
            title = html.escape(d._clean_title(str(c["title"]), clip_fn))
            exists = bool(clip_fn) and (config.CLIPS_DIR / clip_fn).exists()
            if exists:
                dl = (
                    f'<a class="btn" href="/clips/{quote(clip_fn)}" download '
                    'style="padding:4px 10px;font-size:12px">Download</a>'
                )
                post = post_btn(clip_fn, d._clean_title(str(c["title"]), clip_fn), compact=True)
                cap = caption_box(str(c["title"]), clip_fn, compact=True)
            else:
                dl = '<span class="sub" style="font-size:11px">no file</span>'
                post = ''
                cap = ''
            rows.append(
                '<div style="display:flex;align-items:center;gap:10px;padding:7px 0;'
                'border-bottom:1px solid var(--line)">'
                f'<span style="width:26px;color:var(--faint);font-weight:800">#{i + 1}</span>'
                '<span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;'
                f'white-space:nowrap">{title}</span>'
                f'<span class="sub" style="white-space:nowrap;font-size:12px">'
                f'{int(c["views"]):,} views · {int(c["likes"]):,} likes</span>'
                f'<span style="display:flex;gap:6px;flex-shrink:0">{dl}{post}{cap}</span>'
                '</div>'
            )
        arch_days.append(
            '<div style="margin:14px 0 4px;font-weight:800">' + html.escape(day_label) + '</div>'
            + ''.join(rows)
        )
    archive = ''
    if arch_days:
        archive = (
            '<details class="panel" style="margin-top:16px">'
            '<summary style="cursor:pointer;font-weight:800;font-size:15px;font-family:var(--disp)">'
            'All past candidates · top 5 per day, full history</summary>'
            '<div class="sub" style="margin:6px 0 4px">Every winner ever, oldest days below newest. '
            'Post any of them privately with one tap — collapsed by default so it stays out of the way.</div>'
            + ''.join(arch_days)
            + '</details>'
        )

    body = banner + connect_panel + how_panel + grid + archive
    top_actions = (
        '<a class="btn" href="https://www.tiktok.com/tiktokstudio/upload" target="_blank" rel="noopener">'
        + d.TIKTOK_ICON + 'Open TikTok</a>'
        '<a class="btn" href="/tiktok-candidates.csv"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0l-4-4m4 4l4-4"/><path d="M4 17v2a2 2 0 002 2h12a2 2 0 002-2v-2"/></svg>Download CSV</a>'
    )
    return render_page_l(
        "tiktok", "YouTube winners → TikTok", "TikTok Candidates",
        "The daily podium of clips worth reposting — download a winner and post it yourself.",
        body, top_actions=top_actions,
    )


# ---------------------------------------------------------------------------
#  TIKTOK STATS  (/tiktok-stats)
# ---------------------------------------------------------------------------
def render_tiktok_stats_l() -> str:
    connected = tiktok.is_connected()
    snap = d.read_tiktok_video_stats()
    videos = list(snap.get("videos", []) or [])
    videos.sort(key=lambda v: d._tt_int(v.get("view_count")), reverse=True)

    banner = ''
    if d.TIKTOK_RESULT.get("error"):
        banner = ('<div class="panel" data-owner-only style="margin-bottom:16px;border-left:3px solid var(--err)">'
                  f'<b style="color:var(--err)">{html.escape(d.TIKTOK_RESULT["error"])}</b></div>')
    elif d.TIKTOK_RESULT.get("message"):
        banner = ('<div class="panel" data-owner-only style="margin-bottom:16px;border-left:3px solid var(--good)">'
                  f'<b style="color:var(--good)">{html.escape(d.TIKTOK_RESULT["message"])}</b></div>')

    if not connected:
        body = banner + (
            '<div class="panel"><div class="placeholder"><h3>Connect TikTok to see your stats</h3>'
            '<div>Once your TikTok account is connected, refresh to pull view, like, comment and share '
            'counts for the videos you have posted. This data is stored separately from your YouTube stats.</div>'
            '<a class="btn primary" data-owner-only href="/tiktok/connect" style="margin-top:12px">'
            + d.TIKTOK_ICON + 'Connect TikTok</a></div></div>'
        )
        return render_page_l(
            "tiktokstats", "The second room", "TikTok Stats",
            "Views, likes and engagement on the clips you have posted to TikTok.", body,
        )

    tot_views = sum(d._tt_int(v.get("view_count")) for v in videos)
    tot_likes = sum(d._tt_int(v.get("like_count")) for v in videos)
    tot_comments = sum(d._tt_int(v.get("comment_count")) for v in videos)
    tot_shares = sum(d._tt_int(v.get("share_count")) for v in videos)
    chips = (
        '<div class="row r-4 mt" style="grid-template-columns:repeat(5,1fr)">'
        f'<div class="chip rv"><div class="l">Posts</div><div class="v">{len(videos):,}</div></div>'
        f'<div class="chip rv"><div class="l">Views</div><div class="v">{tot_views:,}</div></div>'
        f'<div class="chip rv"><div class="l">Likes</div><div class="v">{tot_likes:,}</div></div>'
        f'<div class="chip rv"><div class="l">Comments</div><div class="v">{tot_comments:,}</div></div>'
        f'<div class="chip rv"><div class="l">Shares</div><div class="v">{tot_shares:,}</div></div>'
        '</div>'
    )

    if videos:
        head = ('<tr><th>Video</th><th>Views</th><th>Likes</th><th>Comments</th><th>Shares</th><th>Posted</th></tr>')
        rows = []
        for v in videos:
            raw_title = str(v.get("title") or v.get("video_description") or "").strip()
            title = html.escape(raw_title[:80] or "(no caption)")
            url = html.escape(str(v.get("share_url") or "#"))
            try:
                ct = d._tt_int(v.get("create_time"))
                posted = datetime.fromtimestamp(ct, ZoneInfo(config.TIMEZONE)).strftime("%b %d, %Y") if ct else "—"
            except (ValueError, OSError, OverflowError):
                posted = "—"
            rows.append(
                '<tr>'
                f'<td style="max-width:340px"><a style="color:var(--fern);font-weight:700" href="{url}" target="_blank" rel="noopener">{title}</a></td>'
                f'<td><b>{d._tt_int(v.get("view_count")):,}</b></td>'
                f'<td>{d._tt_int(v.get("like_count")):,}</td>'
                f'<td>{d._tt_int(v.get("comment_count")):,}</td>'
                f'<td>{d._tt_int(v.get("share_count")):,}</td>'
                f'<td class="sub">{posted}</td></tr>'
            )
        table = (
            '<div class="panel mt rv"><h3>Your TikTok videos <small>· sorted by views</small></h3>'
            f'<div style="overflow-x:auto"><table><thead>{head}</thead><tbody>{"".join(rows)}</tbody></table></div></div>'
        )
    else:
        table = (
            '<div class="panel mt"><div class="placeholder"><h3>No TikTok videos yet</h3>'
            '<div>Once you have posted clips to this account, hit <b>Refresh TikTok stats</b> to pull them. '
            'Only public posts show up here.</div></div></div>'
        )

    fetched_note = ''
    if snap.get("fetched_at"):
        try:
            ft = datetime.fromisoformat(snap["fetched_at"]).strftime("%b %d, %Y %I:%M %p")
            fetched_note = f'<div class="sub" style="margin-top:10px">Last refreshed {html.escape(ft)}</div>'
        except ValueError:
            pass

    body = banner + chips + table + fetched_note
    top_actions = (
        '<form class="inline" action="/tiktok-stats/refresh" method="post" data-owner-only>'
        '<button class="btn primary" type="submit">Refresh TikTok stats</button></form>'
    )
    return render_page_l(
        "tiktokstats", "The second room", "TikTok Stats",
        "Views, likes and engagement on your TikTok posts — separate from the YouTube data.",
        body, top_actions=top_actions,
    )


# ---------------------------------------------------------------------------
#  VIDEO TRACKER  (/tracker)
# ---------------------------------------------------------------------------
def render_tracker_l() -> str:
    clips = d._recent_tracker_clips(14)
    project = d.summarize_project_dataset(d.read_project_dataset())
    cards = "".join(
        f'<a class="alb rv" href="https://www.youtube.com/shorts/{html.escape(c["vid"])}" target="_blank" rel="noopener">'
        f'<div class="cover" style="background-image:url(\'https://i.ytimg.com/vi/{html.escape(c["vid"])}/mqdefault.jpg\')">'
        '<span class="play"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg></span></div>'
        f'<div class="meta"><b>{html.escape(c["caption"])}</b><small>{html.escape(c["clip"])} · {c["views"]:,} views</small></div></a>'
        for c in clips
    ) or '<p class="sub">No uploaded clips yet.</p>'

    body = (
        '<div class="row r-4 mt" style="grid-template-columns:repeat(3,1fr)">'
        f'<div class="chip rv"><div class="l">Clips in library</div><div class="v">{int(d.build_status()["clip_count"]):,}</div></div>'
        f'<div class="chip rv"><div class="l">Tracked on YouTube</div><div class="v">{len(d.latest_video_stats()):,}</div></div>'
        f'<div class="chip rv"><div class="l">With 24h data</div><div class="v">{project.get("completed_24h", 0):,}</div></div>'
        '</div>'
        '<div class="panel mt rv"><h3>Recent clips <small>· latest 14 · click a cover to watch on YouTube</small></h3>'
        f'<div class="lib">{cards}</div></div>'
    )
    top_actions = (
        '<a class="dlbtn" href="/tracker.csv" data-owner-only><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0l-4-4m4 4l4-4"/><path d="M4 17v2a2 2 0 002 2h12a2 2 0 002-2v-2"/></svg>Download tracker CSV</a>'
    )
    return render_page_l(
        "tracker", "The shelf", "Video Tracker · Library",
        "Every clip as an album — click any cover to open it on YouTube.", body, top_actions=top_actions,
    )


# ---------------------------------------------------------------------------
#  12-WEEK EXPERIMENT  (/experiment)
# ---------------------------------------------------------------------------
def render_experiment_l() -> str:
    wk = d.experiment_week()
    total = config.PROJECT_TOTAL_WEEKS
    octave = "".join(
        f'<div class="wkey {"done" if w < wk else ("live" if w == wk else "")}"><span class="n">{w}</span></div>'
        for w in range(1, total + 1)
    )
    pct = min(100, round(wk / total * 100))
    phase_html = []
    for p in d.EXPERIMENT_PHASES:
        scls, slbl = d.experiment_status(p)
        tags = "".join(f'<span class="tag">{html.escape(t)}</span>' for t in p["tags"])
        open_attr = "open" if scls == "live" else ""
        phase_html.append(
            f'<details class="phase rv" {open_attr}>'
            f'<summary><span class="wk">{p["wk"]}</span><div class="pt"><b>{html.escape(p["t"])}</b><small>{p["d"]}</small></div>'
            f'<span class="st {scls}">{slbl}</span></summary>'
            f'<div class="body"><span class="l">Goal</span>{p["goal"]}<span class="l">How we analyze</span>{p["method"]}'
            f'<div>{tags}</div></div></details>'
        )
    phases = "".join(phase_html)
    body = (
        '<div class="panel mt rv"><h3>The octave <small>· each key is a week · amber = this week</small></h3>'
        f'<div class="octave">{octave}</div><div class="prog"><i style="width:{pct}%"></i></div>'
        f'<div class="sub">Week {wk} of {total} · primary metric: 24h views</div></div>'
        f'<div class="mt">{phases}</div>'
    )
    return render_page_l(
        "experiment", "The field study", "12-Week Experiment",
        f"Twelve weeks, twelve keys — currently on week {wk}.", body,
    )


# ---------------------------------------------------------------------------
#  DATA-SCIENCE TRACKER  (/data-science)
# ---------------------------------------------------------------------------
def render_data_science_l(selected_week: str = "", selected_sort: str = "recent",
                          stats_page: int = 1, selected_range: str = "1d") -> str:
    section = render_project_tracker_section_l(selected_week, selected_sort, stats_page, selected_range)
    back = '<a class="btn" href="/stats"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M15 18l-6-6 6-6"/></svg>Back to Stats</a>'
    return render_page_l(
        "dsci", "The listening room · Experiment data", "Data-Science Tracker",
        "Every clip tagged for the 12-week experiment — filter by week, sort, and export.",
        section, top_actions=back,
    )


def render_project_tracker_section_l(selected_week: str, selected_sort: str,
                                     stats_page: int, selected_range: str,
                                     base_path: str = "/data-science") -> str:
    rows = d.read_project_dataset()
    show_all = str(selected_week).strip().lower() == "all"
    if not show_all:
        selected_week = d.normalize_project_week(rows, selected_week)
    selected_sort = d.normalize_project_sort(selected_sort)

    def week_href(token: str) -> str:
        return f'{base_path}?project_week={token.replace(" ", "%20")}&project_sort={selected_sort}'

    weeks = d.planned_project_weeks()

    covers: dict[str, tuple[int, str]] = {}
    counts: dict[str, int] = {}
    for r in rows:
        wk = r.get("project_week", "")
        counts[wk] = counts.get(wk, 0) + 1
        vid = r.get("youtube_video_id", "")
        if vid:
            try:
                cv = int(float(r.get("current_views") or 0))
            except ValueError:
                cv = 0
            if wk not in covers or cv > covers[wk][0]:
                covers[wk] = (cv, vid)

    def phase_for(label: str) -> str:
        if label == "Week 0":
            return "Pre-project baseline"
        try:
            n = int(label.split()[1])
        except (IndexError, ValueError):
            return ""
        if n <= 2:
            return "Baseline"
        if n <= 4:
            return "Posting-time test"
        if n <= 6:
            return "Caption test"
        if n <= 8:
            return "Frequency test"
        return "Content type + capstone"

    pin = '<svg class="apin" viewBox="0 0 24 24" fill="currentColor"><path d="M12 2C8.7 2 6 4.7 6 8c0 4.5 6 12 6 12s6-7.5 6-12c0-3.3-2.7-6-6-6zm0 8.5A2.5 2.5 0 1112 5a2.5 2.5 0 010 5.5z"/></svg>'
    note = '<svg viewBox="0 0 24 24" fill="#3a5a41"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>'

    def album_row(key: str, title: str, subtitle: str, count: int, cover_vid: str,
                  is_all: bool = False, future: bool = False) -> str:
        sel = (show_all and is_all) or (not show_all and key == selected_week and not is_all)
        cls = "arow" + (" sel" if sel else "") + (" all" if is_all else "") + (" future" if future else "")
        if is_all:
            cov = f'<div class="acov all">{note}</div>'
        elif cover_vid:
            cov = f'<div class="acov" style="background-image:url(\'https://i.ytimg.com/vi/{html.escape(cover_vid)}/mqdefault.jpg\')"></div>'
        else:
            cov = '<div class="acov empty"></div>'
        return (
            f'<a class="{cls}" href="{week_href("all" if is_all else key)}">{cov}'
            f'<div class="atx"><div class="att">{pin}{html.escape(title)}</div><div class="ast">{html.escape(subtitle)}</div></div>'
            f'<span class="acount">{count}</span></a>'
        )

    list_html = [album_row("all", "All weeks", f"Full experiment · {len(rows)} clips", len(rows), "", is_all=True)]
    for wk in weeks:
        c = counts.get(wk, 0)
        future = c == 0
        subtitle = "Upcoming" if future else f"{phase_for(wk)} · {c} clips"
        list_html.append(album_row(wk, wk, subtitle, c, covers.get(wk, (0, ""))[1], future=future))
    album_list = '<div class="ds-list">' + "".join(list_html) + '</div>'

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
            try:
                return f"{int(float(raw)):,}"
            except ValueError:
                return html.escape(raw)
        if kind == "rate":
            try:
                return f"{float(raw) * 100:.2f}%"
            except ValueError:
                return html.escape(raw)
        if kind == "secs":
            try:
                return f"{float(raw):.0f}s"
            except ValueError:
                return html.escape(raw)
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
        '<div class="top-actions" data-owner-only>'
        '<a class="btn" href="/project-data.csv"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0l-4-4m4 4l4-4"/><path d="M4 17v2a2 2 0 002 2h12a2 2 0 002-2v-2"/></svg>CSV (all weeks)</a>'
        '<a class="btn" href="/project-data.xlsx"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0l-4-4m4 4l4-4"/><path d="M4 17v2a2 2 0 002 2h12a2 2 0 002-2v-2"/></svg>XLSX (all weeks)</a></div>'
    )
    return (
        '<div class="panel mt"><div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:16px">'
        '<h3 style="margin:0">Experiment library <small>· pick a week like a playlist</small></h3>'
        f'<div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap"><span class="sub" style="margin:0">{scope} · {total:,} clips</span>{downloads}</div></div>'
        f'<div class="ds-split">{album_list}'
        f'<div class="ds-scroll"><table><thead><tr>{thead}</tr></thead><tbody>{tbody}</tbody></table></div></div></div>'
    )


# ---------------------------------------------------------------------------
#  INSTALL + RUN  (side-by-side with the live dashboard — never touches :8000)
# ---------------------------------------------------------------------------
def _install_v4() -> None:
    d.render_dashboard = render_landing_l          # the Lofi Desk mission page at "/"
    d.render_overview = render_overview_l
    d.render_stats_page = render_stats_l
    d.render_tiktok_candidates_page = render_tiktok_candidates_l
    d.render_tiktok_stats_page = render_tiktok_stats_l
    d.render_tracker_page = render_tracker_l
    d.render_experiment_page = render_experiment_l
    d.render_data_science_page = render_data_science_l
    d.render_project_tracker_section = render_project_tracker_section_l
    d.PORT = V4_PORT


def run_server_v4() -> None:
    _install_v4()
    d.ensure_directories()
    d.configure_logging()
    d.start_snapshot_scheduler()
    server = d.ThreadingHTTPServer((d.HOST, d.PORT), d.DashboardHandler)
    print(f"Lofi Piano Desk (v4) running at http://localhost:{d.PORT}/  (side-by-side with live :8000)")
    print("Press Control+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nLofi Piano Desk stopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    run_server_v4()

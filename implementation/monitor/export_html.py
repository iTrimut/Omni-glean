#!/usr/bin/env python3
"""Render the local Markdown archive as one self-contained HTML page.

The page needs no server: open the file directly and every post is there with
its author, original publication time, title, text, local images and source
link. Filtering, sorting and the image viewer are plain JavaScript; the posts
themselves are rendered on the Python side so the file still reads without JS.

Only files already registered in the archive are read; nothing is downloaded,
and no state, cookie or token is touched.
"""
from __future__ import annotations

import argparse
import base64
import html
import json
import mimetypes
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import archive_md

TZ = timezone(timedelta(hours=8))
PLATFORM_LABEL = {"tonghuashun": "同花顺", "douyin": "抖音"}
UNKNOWN_TIME = "未知发布时间"
DEFAULT_NAME = "index.html"


# --------------------------------------------------------------------------- data

def _parse_instant(value: str) -> datetime | None:
    """Accept only a complete timestamp that carries an explicit offset."""
    text = str(value or "").strip()
    if not text or text == UNKNOWN_TIME:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.utcoffset() is None:
        return None
    return parsed.astimezone(TZ)


def _time_fields(value: str) -> dict:
    instant = _parse_instant(value)
    if instant is None:
        return {"sort": 0, "display": UNKNOWN_TIME, "day": "", "weekday": ""}
    weekdays = "一二三四五六日"
    return {
        "sort": int(instant.timestamp()),
        "display": instant.strftime("%Y-%m-%d %H:%M"),
        "day": instant.strftime("%Y-%m-%d"),
        "weekday": "周" + weekdays[instant.weekday()],
    }


def _image_source(root: Path, item: dict, embed: bool) -> str | None:
    relative = str(item.get("path") or "").strip()
    if not relative:
        return None
    candidate = (root / relative)
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if not resolved.is_file() or not resolved.is_relative_to(root.resolve()):
        return None
    if not embed:
        return resolved.relative_to(root.resolve()).as_posix()
    data = resolved.read_bytes()
    if len(data) > 12 * 1024 * 1024:
        return None
    guessed = mimetypes.guess_type(resolved.name)[0] or "image/jpeg"
    return "data:%s;base64,%s" % (guessed, base64.b64encode(data).decode("ascii"))


def collect(archive_root: Path, *, embed_images: bool = False) -> tuple[list[dict], list[str]]:
    """Normalize archive entries into plain dictionaries for the template."""
    root = Path(archive_root).expanduser()
    warnings: list[str] = []
    if not root.is_dir():
        raise ValueError("归档目录不存在：%s" % root)
    rows = []
    for entry in archive_md.read_entries(root):
        platform = str(entry.get("source") or "")
        clock = _time_fields(entry.get("published_at") or "")
        updated = _time_fields(entry.get("updated_at") or "")
        shots, skipped = [], 0
        for item in entry.get("local_images") or []:
            source = _image_source(root, item, embed_images)
            if source:
                shots.append({"src": source, "remote": str(item.get("url") or "")})
            else:
                skipped += 1
        if skipped:
            warnings.append("%s: %d 张贴图不可用" % (Path(str(entry.get("md_path") or "")).name, skipped))
        rows.append({
            "platform": platform,
            "platform_label": PLATFORM_LABEL.get(platform, platform),
            "author": str(entry.get("author") or "未知作者"),
            "title": str(entry.get("title") or "无标题"),
            "text": str(entry.get("text") or ""),
            "url": str(entry.get("url") or ""),
            "md": Path(str(entry.get("md_path") or "")).name,
            "published": clock,
            "updated": updated,
            "images": shots,
            "image_count": len(shots),
        })
    rows.sort(key=lambda row: (row["published"]["sort"], row["md"]), reverse=True)
    return rows, warnings


# --------------------------------------------------------------------------- template

def _esc(value: object) -> str:
    return html.escape(str(value or ""), quote=True)


CSS = """
:root{--bg:#f4f6f9;--card:#fff;--ink:#1b2330;--muted:#6b7686;--line:#e2e7ef;--accent:#2563eb;--warn:#b45309;--badge-t:#1d4ed8;--badge-t-bg:#e6efff;--badge-d:#b21f6b;--badge-d-bg:#fde8f1;--shadow:0 2px 10px rgba(20,30,50,.06)}
[data-theme=dark]{--bg:#0f1319;--card:#171c24;--ink:#e6ebf3;--muted:#93a0b3;--line:#28303c;--accent:#5b9bff;--warn:#f0b357;--badge-t:#9dc0ff;--badge-t-bg:#1b2a44;--badge-d:#ff9ecb;--badge-d-bg:#3a1c2c;--shadow:0 2px 12px rgba(0,0,0,.4)}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.7 "Microsoft YaHei","PingFang SC",system-ui,sans-serif}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
.wrap{max-width:1180px;margin:0 auto;padding:26px 20px 60px}
header h1{margin:0 0 6px;font-size:26px;letter-spacing:.3px}
header .sub{color:var(--muted);font-size:13.5px}
.stats{display:flex;flex-wrap:wrap;gap:10px;margin:16px 0 18px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:8px 14px;font-size:13px;color:var(--muted);box-shadow:var(--shadow)}
.stat b{color:var(--ink);font-size:15px;margin-right:4px}
.controls{position:sticky;top:0;z-index:5;background:color-mix(in srgb,var(--bg) 92%,transparent);backdrop-filter:blur(8px);padding:10px 0 12px;border-bottom:1px solid var(--line);margin-bottom:16px}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
input[type=search],select{background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:9px;padding:8px 12px;font-size:14px;font-family:inherit}
input[type=search]{flex:1 1 260px;min-width:200px}
.chip{background:var(--card);border:1px solid var(--line);border-radius:999px;padding:5px 12px;font-size:13px;cursor:pointer;color:var(--muted);white-space:nowrap}
.chip.active{border-color:var(--accent);color:var(--accent);background:color-mix(in srgb,var(--accent) 10%,var(--card))}
button.plain{background:var(--card);border:1px solid var(--line);border-radius:9px;padding:7px 12px;color:var(--ink);font-size:13px;cursor:pointer;font-family:inherit}
.hint{color:var(--muted);font-size:12.5px;margin:8px 0 0}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:14px}
.layout{display:flex;gap:18px;align-items:flex-start}
.main{flex:1 1 auto;min-width:0}
.dates{flex:0 0 176px;position:sticky;top:112px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:10px 9px;box-shadow:var(--shadow);max-height:calc(100vh - 132px);overflow:auto}
.dates .dtitle{font-size:11.5px;color:var(--muted);letter-spacing:.6px;margin:2px 7px 7px}
.day{display:flex;justify-content:space-between;align-items:center;gap:8px;width:100%;background:none;border:0;border-radius:8px;padding:6px 8px;font-size:13px;color:var(--ink);cursor:pointer;font-family:inherit;text-align:left;line-height:1.45}
.day:hover{background:color-mix(in srgb,var(--accent) 8%,transparent)}
.day.active{background:color-mix(in srgb,var(--accent) 15%,transparent);color:var(--accent);font-weight:700}
.day .n{font-size:12px;font-weight:600;color:var(--muted)}
.day.active .n{color:var(--accent)}
.daybar{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--accent);border-radius:10px;padding:9px 14px;margin-bottom:12px;font-size:13.5px;color:var(--muted)}
.daybar[hidden]{display:none}
.daybar b{color:var(--ink)}
@media(max-width:900px){
  .layout{display:block}
  .dates{position:static;max-height:none;display:flex;flex-wrap:nowrap;gap:6px;overflow-x:auto;margin-bottom:12px}
  .dates .dtitle{display:none}
  .day{white-space:nowrap;width:auto}
}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px 18px 14px;box-shadow:var(--shadow);display:flex;flex-direction:column;gap:9px}
.card[hidden]{display:none}
.meta{display:flex;flex-wrap:wrap;gap:8px;align-items:center;font-size:12.5px;color:var(--muted)}
.badge{font-size:11.5px;font-weight:700;border-radius:6px;padding:2px 7px}
.badge.t{color:var(--badge-t);background:var(--badge-t-bg)}
.badge.d{color:var(--badge-d);background:var(--badge-d-bg)}
.badge.time{color:var(--warn);border:1px dashed currentColor;background:transparent;font-weight:600}
.author{font-weight:700;color:var(--ink)}
h2.title{margin:0;font-size:17.5px;line-height:1.45;letter-spacing:.2px}
.text{white-space:pre-wrap;word-break:break-word;font-size:14px;color:var(--ink);max-height:12.6em;overflow:hidden;position:relative}
.text::after{content:"";position:absolute;left:0;right:0;bottom:0;height:2.4em;background:linear-gradient(transparent,var(--card));pointer-events:none}
.card.open .text{max-height:none}
.card.open .text::after{display:none}
.more{align-self:flex-start;background:none;border:0;color:var(--accent);font-size:13px;cursor:pointer;padding:0;font-family:inherit}
.shots{display:flex;flex-wrap:wrap;gap:6px}
.shots a{display:block;width:78px;height:78px;border-radius:8px;overflow:hidden;border:1px solid var(--line);background:var(--bg)}
.shots img{width:100%;height:100%;object-fit:cover;display:block}
.foot{display:flex;flex-wrap:wrap;gap:12px;font-size:12.5px;color:var(--muted);border-top:1px dashed var(--line);padding-top:9px;margin-top:auto}
.empty{text-align:center;color:var(--muted);padding:60px 0}
#lightbox{position:fixed;inset:0;background:rgba(8,10,14,.92);display:none;align-items:center;justify-content:center;z-index:50;padding:24px}
#lightbox.on{display:flex}
#lightbox img{max-width:92vw;max-height:86vh;border-radius:8px;box-shadow:0 10px 40px rgba(0,0,0,.5)}
#lightbox .bar{position:fixed;top:14px;right:18px;display:flex;gap:10px}
#lightbox button{background:rgba(255,255,255,.12);color:#fff;border:0;border-radius:8px;padding:7px 12px;font-size:13px;cursor:pointer}
noscript p{color:var(--warn)}
@media print{
  .controls,#lightbox,.more,.dates{display:none}
  .layout{display:block}
  body{background:#fff}
  .card{break-inside:avoid;box-shadow:none;border-color:#ccc}
  .text{max-height:none}
  .text::after{display:none}
  .grid{grid-template-columns:1fr 1fr}
}
"""

JS = """
(function(){
  var cards = Array.prototype.slice.call(document.querySelectorAll('.card'));
  var q = document.getElementById('q');
  var sortSel = document.getElementById('sort');
  var grid = document.getElementById('grid');
  var count = document.getElementById('count');
  var state = {author:null, platform:null, text:'', day:''};

  // 搜索索引在加载时算一次，避免把正文重复写进 HTML 属性。
  cards.forEach(function(card){
    var title = card.querySelector('.title');
    var text = card.querySelector('.text');
    card.dataset.haystack = [card.dataset.author || '', title ? title.textContent : '',
                             text ? text.textContent : ''].join(' ').toLowerCase();
  });

  function matches(card){
    if(state.author && card.dataset.author !== state.author) return false;
    if(state.platform && card.dataset.platform !== state.platform) return false;
    if(state.day){
      if(state.day === 'unknown'){ if(card.dataset.day) return false; }
      else if(card.dataset.day !== state.day) return false;
    }
    if(state.text && card.dataset.haystack.indexOf(state.text) < 0) return false;
    return true;
  }
  function apply(){
    var shown = 0;
    cards.forEach(function(card){
      var ok = matches(card);
      card.hidden = !ok;
      if(ok) shown++;
    });
    if(count) count.textContent = shown;
    var none = document.getElementById('none');
    if(none) none.hidden = shown !== 0;
    var bar = document.getElementById('daybar');
    if(bar){
      if(state.day){
        var active = document.querySelector('.day[data-day="' + state.day + '"]');
        bar.hidden = false;
        bar.textContent = '正在看 ' + (active ? active.dataset.label : state.day) + ' 的采集：' + shown + ' 篇';
      } else {
        bar.hidden = true;
      }
    }
  }
  function resort(){
    var mode = sortSel ? sortSel.value : 'published';
    var dir = (mode === 'published-asc') ? 1 : -1;
    var key = (mode === 'updated') ? 'upd' : 'ts';
    var sorted = cards.slice().sort(function(a,b){
      return dir * ((parseFloat(b.dataset[key]||0)) - (parseFloat(a.dataset[key]||0)));
    });
    sorted.forEach(function(card){ grid.appendChild(card); });
  }
  if(q) q.addEventListener('input', function(){ state.text = q.value.trim().toLowerCase(); apply(); });
  if(sortSel) sortSel.addEventListener('change', resort);
  function selectDay(value, scroll){
    state.day = value || '';
    document.querySelectorAll('.day').forEach(function(btn){
      btn.classList.toggle('active', (btn.dataset.day || '') === state.day);
    });
    apply();
    try {
      if(state.day) history.replaceState(null, '', '#' + state.day);
      else history.replaceState(null, '', location.pathname + location.search);
    } catch (e) {
      try { location.hash = state.day ? state.day : ''; } catch (e2) {}
    }
    if(scroll){
      var grid = document.getElementById('grid');
      if(grid){
        var top = grid.getBoundingClientRect().top + window.scrollY - 150;
        window.scrollTo({top: Math.max(0, top), behavior: 'smooth'});
      }
    }
  }
  document.querySelectorAll('.day').forEach(function(btn){
    btn.addEventListener('click', function(){ selectDay(btn.dataset.day || '', true); });
  });
  window.addEventListener('hashchange', function(){
    var raw = (location.hash || '').replace('#', '');
    var known = document.querySelector('.day[data-day="' + raw + '"]');
    selectDay(known ? raw : '', false);
  });
  (function(){
    var raw = (location.hash || '').replace('#', '');
    if(!raw) return;
    var known = document.querySelector('.day[data-day="' + raw + '"]');
    if(known) selectDay(raw, false);
  })();
  document.querySelectorAll('.chip[data-author]').forEach(function(btn){
    btn.addEventListener('click', function(){
      var value = btn.dataset.author;
      state.author = (state.author === value) ? null : value;
      document.querySelectorAll('.chip[data-author]').forEach(function(b){ if(b !== btn) b.classList.remove('active'); });
      btn.classList.toggle('active');
      apply();
    });
  });
  document.querySelectorAll('.chip[data-platform]').forEach(function(btn){
    btn.addEventListener('click', function(){
      var value = btn.dataset.platform;
      state.platform = (state.platform === value) ? null : value;
      document.querySelectorAll('.chip[data-platform]').forEach(function(b){ if(b !== btn) b.classList.remove('active'); });
      btn.classList.toggle('active');
      apply();
    });
  });
  document.querySelectorAll('.more').forEach(function(btn){
    btn.addEventListener('click', function(){
      var card = btn.closest('.card');
      card.classList.toggle('open');
      btn.textContent = card.classList.contains('open') ? '收起' : '展开全文';
    });
  });

  var box = document.getElementById('lightbox'), pic = document.getElementById('lightbox-img');
  var list = [], at = 0;
  function show(i){
    at = (i + list.length) % list.length;
    pic.src = list[at];
  }
  function openLightbox(src){
    list = Array.prototype.slice.call(document.querySelectorAll('.shots img')).map(function(img){ return img.src; });
    show(Math.max(0, list.indexOf(src)));
    box.classList.add('on');
  }
  document.addEventListener('click', function(event){
    var link = event.target.closest && event.target.closest('.shots a');
    if(link){ event.preventDefault(); openLightbox(link.querySelector('img').src); }
  });
  if(box){
    box.addEventListener('click', function(event){ if(event.target === box) box.classList.remove('on'); });
    document.getElementById('lb-prev').addEventListener('click', function(){ show(at - 1); });
    document.getElementById('lb-next').addEventListener('click', function(){ show(at + 1); });
    document.getElementById('lb-close').addEventListener('click', function(){ box.classList.remove('on'); });
    document.addEventListener('keydown', function(event){
      if(!box.classList.contains('on')) return;
      if(event.key === 'Escape') box.classList.remove('on');
      else if(event.key === 'ArrowLeft') show(at - 1);
      else if(event.key === 'ArrowRight') show(at + 1);
    });
  }

  var themeBtn = document.getElementById('theme');
  var saved = null;
  try { saved = localStorage.getItem('omni-glean-theme'); } catch (e) {}
  if(saved) document.documentElement.dataset.theme = saved;
  if(themeBtn) themeBtn.addEventListener('click', function(){
    var dark = document.documentElement.dataset.theme === 'dark';
    document.documentElement.dataset.theme = dark ? 'light' : 'dark';
    try { localStorage.setItem('omni-glean-theme', document.documentElement.dataset.theme); } catch (e) {}
  });

  resort();
  apply();
})();
"""


def _render_card(row: dict) -> str:
    clock = row["published"]
    stamp = (
        '<span class="badge time">%s</span>' % _esc(clock["display"])
        if clock["sort"] else '<span class="badge time">%s</span>' % UNKNOWN_TIME
    )
    badge_class = "t" if row["platform"] == "tonghuashun" else "d"
    shots = "".join(
        '<a href="%s" title="点击查看大图"><img loading="lazy" src="%s" alt="%s 的配图"></a>'
        % (_esc(shot["src"]), _esc(shot["src"]), _esc(row["author"]))
        for shot in row["images"]
    )
    source_link = ('<a href="%s" target="_blank" rel="noopener noreferrer">原文链接</a>' % _esc(row["url"])) if row["url"] else ""
    return """
<article class="card" data-author="%(author_attr)s" data-platform="%(platform_attr)s"
         data-day="%(day)s" data-ts="%(ts)d" data-upd="%(upd)d">
  <div class="meta">
    <span class="badge %(badge_class)s">%(platform)s</span>
    <span class="author">%(author)s</span>
    %(stamp)s
  </div>
  <h2 class="title">%(title)s</h2>
  <div class="text">%(text)s</div>
  %(more)s
  %(shots)s
  <div class="foot">
    %(source_link)s
    <span>本地文件：%(md)s</span>
    <span>%(images)s</span>
  </div>
</article>""" % {
        "author_attr": _esc(row["author"]),
        "platform_attr": _esc(row["platform"]),
        "day": _esc(row["published"]["day"]),
        "ts": row["published"]["sort"],
        "upd": row["updated"]["sort"] or row["published"]["sort"],
        "badge_class": badge_class,
        "platform": _esc(row["platform_label"]),
        "author": _esc(row["author"]),
        "stamp": stamp,
        "title": _esc(row["title"]),
        "text": _esc(row["text"]),
        "more": '<button class="more" type="button">展开全文</button>' if len(row["text"]) > 220 else "",
        "shots": ('<div class="shots">%s</div>' % shots) if shots else "",
        "source_link": source_link,
        "md": _esc(row["md"]),
        "images": "%d 张配图" % row["image_count"] if row["image_count"] else "无配图",
    }


def render(rows: list[dict], *, title: str, archive_name: str, generated: str) -> str:
    authors: dict[str, int] = {}
    platforms: dict[str, int] = {}
    days = [row["published"]["day"] for row in rows if row["published"]["day"]]
    for row in rows:
        authors[row["author"]] = authors.get(row["author"], 0) + 1
        platforms[row["platform_label"]] = platforms.get(row["platform_label"], 0) + 1
    chips = "".join(
        '<button class="chip" type="button" data-author="%s">%s · %d</button>' % (_esc(name), _esc(name), total)
        for name, total in sorted(authors.items(), key=lambda item: (-item[1], item[0]))
    )
    # de-duplicate platform chips while keeping order
    seen, unique_platform = set(), []
    for row in rows:
        if row["platform"] not in seen:
            seen.add(row["platform"])
            unique_platform.append(
                '<button class="chip" type="button" data-platform="%s">%s</button>'
                % (_esc(row["platform"]), _esc(row["platform_label"]))
            )
    cards = "".join(_render_card(row) for row in rows) or ""
    groups: dict[str, dict] = {}
    for row in rows:
        day = row["published"]["day"]
        key = day or "unknown"
        bucket = groups.setdefault(key, {"count": 0, "short": "未知时间", "full": "未知发布时间"})
        bucket["count"] += 1
        if day:
            bucket["short"] = "%s %s" % (day[5:], row["published"]["weekday"])
            bucket["full"] = "%s %s" % (day, row["published"]["weekday"])
    order = sorted((key for key in groups if key != "unknown"), reverse=True)
    if "unknown" in groups:
        order.append("unknown")
    day_buttons = "".join(
        '<button class="day" type="button" data-day="%(key)s" data-label="%(full)s">%(short)s'
        '<span class="n">%(count)d</span></button>' % {
            "key": _esc(key), "full": _esc(groups[key]["full"]),
            "short": _esc(groups[key]["short"]), "count": groups[key]["count"],
        }
        for key in order
    )
    span = ("%s ~ %s" % (min(days), max(days))) if days else "—"
    return """<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%(title)s</title>
<style>%(css)s</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>%(title)s</h1>
    <div class="sub">%(archive_name)s · 生成于 %(generated)s · 纯本地单文件，不联网也能看</div>
    <div class="stats">
      <span class="stat"><b>%(total)d</b>篇</span>
      <span class="stat"><b>%(author_count)d</b>位作者</span>
      <span class="stat"><b>%(platform_count)d</b>个平台</span>
      <span class="stat">时间跨度 <b>%(span)s</b></span>
      <span class="stat">当前显示 <b id="count">%(total)d</b> 篇</span>
    </div>
  </header>

  <div class="controls">
    <div class="row">
      <input id="q" type="search" placeholder="搜索标题、作者、正文…（Ctrl+F 也行）" autocomplete="off">
      <select id="sort">
        <option value="published">发布时间 ↓</option>
        <option value="published-asc">发布时间 ↑</option>
        <option value="updated">最近更新 ↓</option>
      </select>
      <button class="plain" id="theme" type="button">切换深浅色</button>
    </div>
    <div class="row" style="margin-top:9px">%(platform_chips)s%(chips)s</div>
    <p class="hint">左侧点日期只看那天的采集；点作者标签筛选，再点一次取消；点图片看大图，← → 翻页，Esc 关闭。</p>
  </div>

  <noscript><p>当前浏览器禁用了 JavaScript：搜索和筛选不可用，但下面所有文章都能正常阅读。</p></noscript>

  <div class="layout">
    <aside class="dates" id="dates">
      <div class="dtitle">日期</div>
      <button class="day active" type="button" data-day="" data-label="全部">全部<span class="n">%(total)d</span></button>
      %(day_buttons)s
    </aside>
    <div class="main">
      <div class="daybar" id="daybar" hidden></div>
      <div class="grid" id="grid">%(cards)s</div>
      <div class="empty" id="none" hidden>没有符合条件的文章。</div>
    </div>
  </div>
</div>

<div id="lightbox">
  <div class="bar">
    <button id="lb-prev" type="button">‹ 上一张</button>
    <button id="lb-next" type="button">下一张 ›</button>
    <button id="lb-close" type="button">关闭</button>
  </div>
  <img id="lightbox-img" alt="配图大图">
</div>

<script>%(js)s</script>
</body>
</html>
""" % {
        "title": _esc(title),
        "css": CSS,
        "js": JS,
        "archive_name": _esc(archive_name),
        "generated": _esc(generated),
        "total": len(rows),
        "author_count": len(authors),
        "platform_count": len(platforms),
        "span": _esc(span),
        "day_buttons": day_buttons,
        "platform_chips": "".join(unique_platform),
        "chips": chips,
        "cards": cards or '<div class="empty">归档里还没有文章。先跑一轮采集，或检查归档目录。</div>',
    }


def build(archive_root: Path, output: Path | None = None, *, title: str | None = None,
          embed_images: bool = False) -> dict:
    root = Path(archive_root).expanduser()
    rows, warnings = collect(root, embed_images=embed_images)
    target = Path(output).expanduser() if output else root / DEFAULT_NAME
    page = render(rows, title=title or ("%s · 内容归档" % root.name),
                  archive_name=root.name, generated=datetime.now(TZ).strftime("%Y-%m-%d %H:%M"))
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=".export-html-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(page)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return {
        "ok": True,
        "entries": len(rows),
        "authors": len({row["author"] for row in rows}),
        "images": sum(row["image_count"] for row in rows),
        "output": str(target),
        "bytes": target.stat().st_size,
        "embed_images": bool(embed_images),
        "warnings": warnings[:20],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="把本地 Markdown 归档导出成一个可直接打开的 HTML 页面。")
    parser.add_argument("--archive", type=Path, required=True, help="归档目录（含 *.md 与 配图/）")
    parser.add_argument("--output", type=Path, help="输出文件，默认 <归档>/index.html")
    parser.add_argument("--title", help="页面标题，默认 <目录名> · 内容归档")
    parser.add_argument("--embed-images", action="store_true", help="把配图内嵌为 base64，生成真正单文件（体积会变大）")
    args = parser.parse_args(argv)
    try:
        summary = build(args.archive, args.output, title=args.title, embed_images=args.embed_images)
    except (OSError, ValueError) as exc:
        print("导出失败：%s" % exc, file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

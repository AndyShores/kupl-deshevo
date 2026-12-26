# -*- coding: utf-8 -*-
"""Веб-панель администратора бота «Купить дешевле» (17.12.2026).

Запускается фоновой задачей внутри процесса бота (bot.py main), слушает
WEBADMIN_HOST:WEBADMIN_PORT (по умолчанию 0.0.0.0:8099). Возможности:
  • аналитика: пользователи, события по дням/типам, площадки, воронка,
    города, подписки, тарифы, платежи, семантический слой, кеши, доход;
  • очередь моделей LLM: порядок провайдеров, таймауты, review;
  • провайдеры LLM: tesla/tesla4070/fevm и добавленные вручную (модель, адрес,
    ключ, effort, приоритет/занятость, поля статуса) + живая проверка;
  • настройки семантики и поведения бота (сохраняются в БД, применяются
    без перезапуска — rtsettings.py);
  • вход по паролю, favicon (SVG/ICO/PNG), /health для проверок деплоя.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import struct
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zlib

from aiohttp import web

import config
import content_gen
import growth
import rtsettings
import store

log = logging.getLogger("webadmin")

COOKIE = "kupl_web"
_BOT = None  # 23.12.2026: ссылка на Bot из bot.py main (для отчётов/публикаций)


# ---------------- favicon (без внешних файлов и зависимостей) ----------------

def _png_rgba(width: int, height: int, rows: list[bytes]) -> bytes:
    def _chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff))
    raw = b"".join(b"\x00" + r for r in rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(raw, 9)) + _chunk(b"IEND", b""))


_RUBLE = (
    "..1111.",
    ".1....1",
    ".1....1",
    ".1....1",
    "..1111.",
    ".11111.",
    ".1.....",
    ".11111.",
    ".1.....",
)


def _make_icon_png(size: int = 32) -> bytes:
    """Иконка: градиентный скруглённый квадрат + белый знак рубля."""
    scale = max(1, size // 16)
    gw, gh = 7 * scale, 9 * scale
    gx0, gy0 = (size - gw) // 2, (size - gh) // 2
    radius = size * 0.22
    rows = []
    for y in range(size):
        row = bytearray()
        for x in range(size):
            # скруглённый квадрат
            dx = max(radius - x, 0.0, x - (size - 1 - radius))
            dy = max(radius - y, 0.0, y - (size - 1 - radius))
            if dx * dx + dy * dy > radius * radius:
                row += b"\x00\x00\x00\x00"
                continue
            t = (x + y) / max(1, 2 * (size - 1))
            r = int(37 + (16 - 37) * t)
            g = int(99 + (185 - 99) * t)
            b = int(235 + (129 - 235) * t)
            px = (r, g, b, 255)
            gxi, gyi = (x - gx0) // scale, (y - gy0) // scale
            if 0 <= gxi < 7 and 0 <= gyi < 9:
                if _RUBLE[gyi][gxi] == "1":
                    px = (255, 255, 255, 255)
            row += bytes(px)
        rows.append(bytes(row))
    return _png_rgba(size, size, rows)


def _ico_from_png(png: bytes, size: int = 32) -> bytes:
    """ICO-контейнер с PNG-кадром (понимают все современные браузеры)."""
    header = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", size if size < 256 else 0,
                        size if size < 256 else 0, 0, 0, 1, 32,
                        len(png), 6 + 16)
    return header + entry + png


_FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0" stop-color="#2563eb"/>'
    '<stop offset="1" stop-color="#10b981"/></linearGradient></defs>'
    '<rect width="64" height="64" rx="14" fill="url(#g)"/>'
    '<path d="M17 23h30l-3.5 29h-23z" fill="#ffffff" opacity="0.95"/>'
    '<path d="M24 24c0-5.5 3.6-10 8-10s8 4.5 8 10" fill="none" '
    'stroke="#ffffff" stroke-width="4" stroke-linecap="round"/>'
    '<text x="32" y="47" text-anchor="middle" font-size="22" '
    'font-weight="700" font-family="Arial,Helvetica,sans-serif" '
    'fill="#1d4ed8">&#8381;</text></svg>'
).encode("utf-8")
_FAVICON_PNG32 = _make_icon_png(32)
_FAVICON_ICO = _ico_from_png(_FAVICON_PNG32, 32)
_FAVICON_PNG180 = _make_icon_png(180)


# ---------------- пароль и сессия ----------------

def _pw_hash(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(12)
    digest = hashlib.sha256((salt + ":" + password).encode("utf-8")).hexdigest()
    return salt + "$" + digest


def _pw_verify(password: str, stored: str) -> bool:
    if "$" not in stored:
        return False
    salt, digest = stored.split("$", 1)
    calc = hashlib.sha256((salt + ":" + password).encode("utf-8")).hexdigest()
    return hmac.compare_digest(calc, digest)


def _write_pw_file(password: str) -> None:
    try:
        path = config.WEBADMIN_PASSWORD_FILE
        path.write_text(password, encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
    except OSError as e:
        log.warning("webadmin: не удалось записать файл пароля: %s", e)


def ensure_password() -> None:
    """Пароль: WEBADMIN_PASSWORD из .env → иначе из БД → иначе генерируем
    и пишем в .webadmin_password (600). В лог сам пароль не попадает."""
    if store.setting_get("webadmin_password"):
        return
    if config.WEBADMIN_PASSWORD:
        return
    pw = secrets.token_urlsafe(12)
    store.setting_set("webadmin_password", _pw_hash(pw))
    _write_pw_file(pw)
    log.warning("webadmin: сгенерирован пароль входа — см. файл %s",
                config.WEBADMIN_PASSWORD_FILE)


def _check_password(password: str) -> bool:
    stored = store.setting_get("webadmin_password")
    if stored:
        return _pw_verify(password, str(stored))
    if config.WEBADMIN_PASSWORD:
        return hmac.compare_digest(password, config.WEBADMIN_PASSWORD)
    return False


def change_password(old: str, new: str) -> tuple[bool, str]:
    if not _check_password(old or ""):
        return False, "неверный текущий пароль"
    new = str(new or "")
    if len(new) < 8:
        return False, "новый пароль: минимум 8 символов"
    if len(new) > 200:
        return False, "новый пароль слишком длинный"
    store.setting_set("webadmin_password", _pw_hash(new))
    _write_pw_file(new)
    return True, ""


def _secret() -> str:
    if config.WEBADMIN_SECRET:
        return config.WEBADMIN_SECRET
    val = store.setting_get("webadmin_secret")
    if not val:
        val = secrets.token_hex(32)
        store.setting_set("webadmin_secret", val)
    return str(val)


def _sign(payload: str) -> str:
    return hmac.new(_secret().encode("utf-8"), payload.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _make_session() -> str:
    exp = str(int(time.time()) + int(config.WEBADMIN_SESSION_TTL))
    return exp + "." + _sign(exp)


def _session_ok(token: str | None) -> bool:
    if not token or "." not in token:
        return False
    exp, sig = token.split(".", 1)
    if not exp.isdigit() or int(exp) < int(time.time()):
        return False
    return hmac.compare_digest(sig, _sign(exp))


def _authed(request: web.Request) -> bool:
    return _session_ok(request.cookies.get(COOKIE))


def _json(data, status: int = 200) -> web.Response:
    return web.json_response(data, status=status,
                             dumps=lambda o: json.dumps(o, ensure_ascii=False))


def _unauth(request: web.Request) -> web.StreamResponse:
    if request.path.startswith("/api/"):
        return _json({"ok": False, "error": "требуется вход"}, 401)
    raise web.HTTPFound("/login")


# ---------------- HTML/CSS/JS ----------------

_CSS = r"""
:root{--bg:#0f172a;--card:#16213e;--card2:#1b2a4a;--line:#27395d;--txt:#e6edf7;
--mut:#8ea3c4;--acc:#38bdf8;--ok:#34d399;--warn:#fbbf24;--bad:#f87171;--violet:#a78bfa}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);
font:14px/1.45 -apple-system,Segoe UI,Roboto,Arial,sans-serif}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
header{display:flex;align-items:center;gap:18px;padding:12px 22px;
background:linear-gradient(90deg,#13203f,#0f172a);border-bottom:1px solid var(--line);
position:sticky;top:0;z-index:5}
header img{width:30px;height:30px;border-radius:8px}
header .brand{font-weight:700;font-size:16px;letter-spacing:.2px}
nav{display:flex;gap:6px;margin-left:8px}
nav a{padding:7px 12px;border-radius:8px;color:var(--mut);font-weight:600}
nav a.on,nav a:hover{background:#1c2c50;color:var(--txt);text-decoration:none}
header .sp{flex:1}header .out{color:var(--mut)}
main{max-width:1280px;margin:0 auto;padding:20px 22px 50px}
h1{font-size:20px;margin:4px 0 14px}h2{font-size:15px;margin:0 0 12px;color:#cbd9ee}
.grid{display:grid;gap:14px}.g4{grid-template-columns:repeat(auto-fit,minmax(190px,1fr))}
.g2{grid-template-columns:repeat(auto-fit,minmax(380px,1fr))}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;
padding:16px}.card h2{display:flex;align-items:center;gap:8px}
.kpi .v{font-size:26px;font-weight:700;margin-top:4px}.kpi .l{color:var(--mut);font-size:12px}
.kpi .s{color:var(--mut);font-size:12px;margin-top:3px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid #213154}
th{color:var(--mut);font-weight:600;font-size:12px}td.num,th.num{text-align:right}
.badge{display:inline-block;padding:2px 8px;border-radius:99px;font-size:12px;
font-weight:600;background:#22345a;color:#cfe0ff}
.badge.ok{background:#123a2e;color:var(--ok)}.badge.bad{background:#3d1d22;color:var(--bad)}
.badge.warn{background:#3d331a;color:var(--warn)}
label{display:block;font-size:12px;color:var(--mut);margin:10px 0 4px}
input[type=text],input[type=number],input[type=password],select,textarea{
width:100%;background:#0e1930;border:1px solid #2b3f66;color:var(--txt);
border-radius:8px;padding:8px 10px;font:inherit}
textarea{min-height:56px;resize:vertical}
.btn{display:inline-flex;align-items:center;gap:6px;background:#23407a;color:#fff;
border:0;border-radius:8px;padding:8px 14px;font:inherit;font-weight:600;cursor:pointer}
.btn:hover{background:#2c4f96}.btn.ok{background:#1f7a5c}.btn.ok:hover{background:#26906d}
.btn.gray{background:#2a3757}.btn.red{background:#7a2330}.btn.sm{padding:4px 9px;font-size:12px}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.mut{color:var(--mut)}.mono{font-family:Consolas,Menlo,monospace}
.prov{border:1px solid var(--line);border-radius:12px;padding:14px;background:var(--card2);
margin-bottom:12px}.prov .top{display:flex;align-items:center;gap:10px;margin-bottom:4px}
.prov .name{font-weight:700;font-size:15px}
.fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:4px 14px}
.chain-item{display:flex;align-items:center;gap:8px;padding:7px 10px;margin:6px 0;
background:#12203c;border:1px solid var(--line);border-radius:9px}
.chain-item .n{flex:1;font-weight:600}
.bars{display:flex;flex-direction:column;gap:6px}
.bar{display:grid;grid-template-columns:150px 1fr 60px;gap:8px;align-items:center;font-size:12px}
.bar .t{color:var(--mut);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bar .tr{background:#0e1930;border-radius:6px;height:16px;overflow:hidden}
.bar .f{height:100%;background:linear-gradient(90deg,#2563eb,#38bdf8);border-radius:6px}
.bar .f.v{background:linear-gradient(90deg,#7c3aed,#a78bfa)}
.bar .f.g{background:linear-gradient(90deg,#059669,#34d399)}
.bar .n{text-align:right;color:#cbd9ee}
.chart svg{width:100%;height:220px;display:block}
.login{max-width:380px;margin:9vh auto;padding:0 16px}
.login .card{padding:26px}.login img{width:56px;height:56px;border-radius:14px}
.msg{margin-top:10px;font-size:13px}.msg.err{color:var(--bad)}.msg.okc{color:var(--ok)}
.tabs{display:flex;gap:8px;margin-bottom:14px;flex-wrap:wrap}
.tabs .tab{padding:6px 12px;border-radius:8px;background:#16213e;border:1px solid var(--line);
cursor:pointer;color:var(--mut);font-weight:600}.tabs .tab.on{color:#fff;background:#23407a}
.hide{display:none!important}
"""

_COMMON_JS = r"""
async function api(url, method, body){
  const opt={method:method||'GET',headers:{}};
  if(body!==undefined){opt.headers['Content-Type']='application/json';
    opt.body=JSON.stringify(body);}
  const r=await fetch(url,opt);
  if(r.status===401){location.href='/login';throw new Error('auth');}
  let j={};try{j=await r.json();}catch(e){}
  if(!r.ok||j.ok===false)throw new Error(j.error||('HTTP '+r.status));
  return j;
}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({
  '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function fmtNum(n){return Number(n||0).toLocaleString('ru-RU');}
function fmtBytes(b){b=Number(b||0);if(b<1024)return b+' Б';
  if(b<1048576)return (b/1024).toFixed(1)+' КБ';return (b/1048576).toFixed(2)+' МБ';}
function fmtTs(ts){const d=new Date(ts*1000);return d.toLocaleString('ru-RU',
  {day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'});}
function bars(el,items,cls){
  const mx=Math.max(1,...items.map(x=>x[1]));
  el.innerHTML='<div class="bars">'+items.map(([k,v])=>
    `<div class="bar"><div class="t" title="${esc(k)}">${esc(k)}</div>
     <div class="tr"><div class="f ${cls||''}" style="width:${Math.max(2,Math.round(100*v/mx))}%"></div></div>
     <div class="n">${fmtNum(v)}</div></div>`).join('')+'</div>';
}
function lineChart(el,series,keys,colors){
  const w=760,h=220,pl=40,pr=12,pt=14,pb=26;
  if(!series||!series.length){el.innerHTML='<div class="mut">нет данных</div>';return;}
  const max=Math.max(1,...series.flatMap(s=>keys.map(k=>s[k]||0)));
  const xs=i=>pl+(w-pl-pr)*(series.length===1?0.5:i/(series.length-1));
  const ys=v=>h-pb-(h-pt-pb)*v/max;
  let g='';
  for(let i=0;i<=4;i++){const y=pt+(h-pt-pb)*i/4;
    g+=`<line x1="${pl}" x2="${w-pr}" y1="${y}" y2="${y}" stroke="#22345a" stroke-width="1"/>
        <text x="${pl-6}" y="${y+4}" fill="#8ea3c4" font-size="10" text-anchor="end">${Math.round(max*(1-i/4))}</text>`;}
  const step=Math.max(1,Math.ceil(series.length/8));
  series.forEach((s,i)=>{if(i%step===0)g+=`<text x="${xs(i)}" y="${h-8}" fill="#8ea3c4" font-size="10" text-anchor="middle">${esc(s.day)}</text>`;});
  keys.forEach((k,ki)=>{
    const pts=series.map((s,i)=>`${xs(i)},${ys(s[k]||0)}`).join(' ');
    g+=`<polyline points="${pts}" fill="none" stroke="${colors[ki]}" stroke-width="2.2"/>`;
    series.forEach((s,i)=>{g+=`<circle cx="${xs(i)}" cy="${ys(s[k]||0)}" r="2.6" fill="${colors[ki]}"><title>${esc(s.day)}: ${s[k]||0}</title></circle>`;});
  });
  let lg='';keys.forEach((k,ki)=>{lg+=`<span style="margin-right:14px"><span style="display:inline-block;width:10px;height:10px;border-radius:3px;background:${colors[ki]};margin-right:5px"></span>${esc(k)}</span>`;});
  el.innerHTML=`<div class="chart"><svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">${g}</svg></div><div class="mut" style="font-size:12px;margin-top:4px">${lg}</div>`;
}
"""


_GROWTH_BODY = r"""
<div class="row" style="justify-content:space-between">
  <h1>Продвижение и обратная связь</h1>
  <div class="row">
    <span class="mut">Период:</span>
    <select id="gdays" style="width:auto" onchange="loadGrowth()">
      <option value="7">7 дней</option><option value="30" selected>30 дней</option>
      <option value="90">90 дней</option><option value="365">365 дней</option>
    </select>
    <button class="btn" onclick="loadGrowth()">Обновить</button>
    <button class="btn gray" onclick="sendReport()">Отправить отчёт</button>
    <button class="btn gray" onclick="runTriage()">Запустить триаж</button>
  </div>
</div>
<div id="gmsg" class="msg"></div>
<div class="grid g4" id="gkpi"></div>
<div class="grid g2" style="margin-top:14px">
  <div class="card"><h2>Динамика</h2><div id="gchart"></div></div>
  <div class="card"><h2>Воронка</h2><div id="gfunnel"></div>
    <div id="gbudget" class="mut" style="margin-top:12px"></div></div>
</div>
<div class="grid g2" style="margin-top:14px">
  <div class="card"><h2>Источники стартов</h2><div style="overflow-x:auto"><table id="gsources"></table></div></div>
  <div class="card"><h2>Кампании</h2>
    <div style="overflow-x:auto"><table id="gcamp"></table></div>
    <h2 style="margin-top:14px">Добавить / обновить кампанию</h2>
    <div class="fields">
      <div><label>Код (напр. ad_tg_habr)</label><input id="c_code" type="text"></div>
      <div><label>Название</label><input id="c_name" type="text"></div>
      <div><label>Тип</label><select id="c_kind"><option value="ad">ad</option><option value="ch">ch</option><option value="seo">seo</option><option value="dir">dir</option><option value="partner">partner</option></select></div>
      <div><label>Канал/площадка</label><input id="c_channel" type="text"></div>
      <div><label>Расход, ₽</label><input id="c_cost" type="number" min="0" step="1" value="0"></div>
      <div><label>Лимит, ₽</label><input id="c_budget" type="number" min="0" step="1" value="0"></div>
      <div><label>Статус</label><select id="c_status"><option value="active">active</option><option value="paused">paused</option><option value="archived">archived</option></select></div>
      <div><label>Заметка</label><input id="c_note" type="text"></div>
    </div>
    <div style="margin-top:10px"><button class="btn ok" onclick="saveCamp()">Сохранить кампанию</button></div>
  </div>
</div>
<div class="grid g2" style="margin-top:14px">
  <div class="card"><h2>Обратная связь</h2>
    <div id="gfbstat" class="mut" style="margin-bottom:8px"></div>
    <div style="overflow-x:auto"><table id="gfb"></table></div>
  </div>
  <div class="card"><h2>Кластеры проблем</h2>
    <div style="overflow-x:auto"><table id="gclusters"></table></div>
    <h2 style="margin-top:14px">Задачи по отзывам</h2>
    <div style="overflow-x:auto"><table id="gtasks"></table></div>
  </div>
</div>
<div class="grid g2" style="margin-top:14px">
  <div class="card"><h2>Контент и канал</h2>
    <div class="row" style="margin-bottom:8px">
      <button class="btn ok" onclick="genPost()">Сгенерировать пост</button>
      <a class="btn gray" href="/rss.xml" target="_blank">RSS</a>
      <a class="btn gray" href="/top" target="_blank">SEO /top</a>
      <a class="btn gray" href="/about" target="_blank">Лендинг</a>
    </div>
    <div id="gcontent" class="mut" style="margin-bottom:8px"></div>
    <div style="overflow-x:auto"><table id="gposts"></table></div>
  </div>
  <div class="card"><h2>Настройки автоматизации</h2>
    <div class="fields">
      <div><label><input id="s_report" type="checkbox" style="width:auto"> Ежедневный отчёт админу</label></div>
      <div><label>Час отчёта (0–23)</label><input id="s_rhour" type="number" min="0" max="23"></div>
      <div><label>Час дайджеста фидбека (0–23)</label><input id="s_dhour" type="number" min="0" max="23"></div>
      <div><label><input id="s_triage" type="checkbox" style="width:auto"> Авто-триаж отзывов</label></div>
      <div><label><input id="s_tllm" type="checkbox" style="width:auto"> LLM-уточнение категорий</label></div>
      <div><label><input id="s_survey" type="checkbox" style="width:auto"> Микро-опросы в боте</label></div>
      <div><label><input id="s_content" type="checkbox" style="width:auto"> Автоконтент</label></div>
      <div><label>ID канала (напр. -1001234567890)</label><input id="s_channel" type="text"></div>
      <div><label>Часы публикаций (через запятую)</label><input id="s_hours" type="text" placeholder="10,18"></div>
      <div style="grid-column:1/-1"><label>Темы для контента, если нет новых поисков (через запятую или с новой строки)</label><textarea id="s_seeds" rows="4" placeholder="наушники беспроводные до 3000, аэрогриль до 7000"></textarea></div>
      <div><label><input id="s_ig_enabled" type="checkbox" style="width:auto"> Публиковать в Instagram</label></div>
      <div><label>Instagram user ID (Business/Creator)</label><input id="s_ig_user" type="text" placeholder="17841400000000000"></div>
      <div><label>Instagram @ник (для отображения)</label><input id="s_ig_handle" type="text" placeholder="@kupl_deshevo"></div>
      <div><label>Токен доступа Instagram (пусто — не менять)</label><input id="s_ig_token" type="password" autocomplete="new-password"></div>
      <div><label><input id="s_ig_clear" type="checkbox" style="width:auto"> Очистить токен Instagram</label></div>
      <div><label><input id="s_vk_enabled" type="checkbox" style="width:auto"> Публиковать во ВКонтакте</label></div>
      <div><label>VK ID сообщества (напр. 240658828)</label><input id="s_vk_group" type="text" placeholder="240658828"></div>
      <div><label>Токен сообщества VK (права wall, photos; пусто — не менять)</label><input id="s_vk_token" type="password" autocomplete="new-password"></div>
      <div><label><input id="s_vk_clear" type="checkbox" style="width:auto"> Очистить токен VK</label></div>
      <div><label>Лимит рекламы, ₽/мес</label><input id="s_cap" type="number" min="0" step="1"></div>
      <div><label>Макс. CAC, ₽ за активацию</label><input id="s_cac" type="number" min="0" step="1"></div>
      <div><label><input id="s_ads" type="checkbox" style="width:auto"> Платные кампании разрешены</label></div>
    </div>
    <div id="s_ig_state" class="mut" style="margin-top:8px"></div>
    <div id="s_vk_state" class="mut" style="margin-top:4px"></div>
    <div style="margin-top:10px"><button class="btn ok" onclick="saveGrowthSettings()">Сохранить настройки</button></div>
    <div id="s_pub" class="mut" style="margin-top:8px"></div>
  </div>
</div>
<div class="card" style="margin-top:14px"><h2>Промо-ссылки и метки</h2>
  <div class="mut" style="margin-bottom:8px">Ссылки на бота с метками start=… для каталогов, партнёров, VK и Дзена; переходы и старты — в «Источниках стартов».</div>
  <div style="overflow-x:auto"><table id="gpromo"></table></div></div>
<div class="card" style="margin-top:14px"><h2>A/B эксперименты</h2>
  <div style="overflow-x:auto"><table id="gexp"></table></div></div>
"""

_GROWTH_JS = r"""
function kpi(l,v,s){return `<div class="card kpi"><div class="l">${esc(l)}</div>
  <div class="v">${v}</div><div class="s">${s||''}</div></div>`;}
function rub(u){return (Number(u||0)/100).toLocaleString('ru-RU',{maximumFractionDigits:2})+' ₽';}
function pct(x){return x==null?'—':Math.round(Number(x)*100)+'%';}
function gmsg(t,cls){const el=document.getElementById('gmsg');el.className='msg '+(cls||'');el.textContent=t||'';}
let G=null;
async function loadGrowth(){
  try{
    const days=document.getElementById('gdays').value;
    G=await api('/api/growth?days='+days);
    const g=G.overview,f=g.funnel||{},rt=g.retention||{},fb=g.feedback||{};
    document.getElementById('gkpi').innerHTML=
      kpi('Новые старты',fmtNum(f.start||0),'пользователей: '+fmtNum(g.period_users||0))+
      kpi('Активные',fmtNum(g.active_users||0),'сравнений: '+fmtNum(f.compare_ok||0))+
      kpi('Шеринг / оплаты',fmtNum(f.share||0)+' / '+fmtNum(f.pay_ok||0),'переходы к покупке: '+fmtNum(f.buy_link||0))+
      kpi('D1 / D7',pct(rt.d1)+' / '+pct(rt.d7),'фидбек: '+(fb.by_status&&fb.by_status.new?fb.by_status.new:0)+' новых · NPS '+(fb.nps_avg==null?'—':fb.nps_avg));
    lineChart(document.getElementById('gchart'),g.series||[],['starts','compares','pay_ok'],['#38bdf8','#34d399','#fbbf24']);
    bars(document.getElementById('gfunnel'),Object.entries(f).map(([k,v])=>[k,v]),'g');
    const b=G.settings.budget||{};
    document.getElementById('gbudget').innerHTML='Бюджет рекламы: <b>'+rub(b.spent_u)+'</b> из '+(b.monthly_cap_u?rub(b.monthly_cap_u):'лимит не задан')+
      ' · реклама: '+(b.ads_enabled?'вкл':'выкл')+' · CAC max '+rub(b.cac_max_u)+
      (b.cap_exceeded?' · <span class="badge bad">ПЕРЕРАСХОД</span>':'')+
      (b.over_budget_campaigns&&b.over_budget_campaigns.length?' · <span class="badge warn">'+esc(b.over_budget_campaigns.join(', '))+'</span>':'');
    document.getElementById('gsources').innerHTML='<tr><th>Источник</th><th class="num">Старты</th><th class="num">Польз.</th><th class="num">Актив.</th><th class="num">Сравн.</th><th class="num">Шеринг</th><th class="num">Оплаты</th></tr>'+
      (g.sources||[]).map(s=>`<tr><td>${esc(s.source)}</td><td class="num">${fmtNum(s.starts)}</td><td class="num">${fmtNum(s.users)}</td><td class="num">${fmtNum(s.active)}</td><td class="num">${fmtNum(s.compares)}</td><td class="num">${fmtNum(s.shares)}</td><td class="num">${fmtNum(s.pay_ok)}</td></tr>`).join('');
    document.getElementById('gcamp').innerHTML='<tr><th>Код</th><th>Тип</th><th>Канал</th><th class="num">Старты</th><th class="num">Акт.</th><th class="num">Расход</th><th class="num">CAC</th><th>Статус</th></tr>'+
      (g.campaigns||[]).map(c=>`<tr><td class="mono">${esc(c.code)}</td><td>${esc(c.kind)}</td><td>${esc(c.channel)}</td><td class="num">${fmtNum(c.starts)}</td><td class="num">${fmtNum(c.active)}</td><td class="num">${rub(c.cost_u)}</td><td class="num">${c.cac_u==null?'—':rub(c.cac_u*100)}</td><td>${c.status==='active'?'<span class="badge ok">active</span>':esc(c.status)}${c.over_budget?' <span class="badge bad">лимит</span>':''}</td></tr>`).join('')||'<tr><td colspan="8" class="mut">Кампаний пока нет</td></tr>';
    const fs=fb.by_status||{};
    document.getElementById('gfbstat').textContent='Всего: '+(fb.total||0)+' · по статусам: '+Object.entries(fs).map(([k,v])=>k+': '+v).join(' · ')+' · негатив: '+(fb.negatives||0);
    document.getElementById('gfb').innerHTML='<tr><th>#</th><th>Тип</th><th>Текст/вердикт</th><th>Приор.</th><th>Статус</th><th>Действия</th></tr>'+
      (G.feedback||[]).map(r=>{
        const txt=(r.text||r.verdict||r.name||'').toString().slice(0,90);
        const sc=r.score==null?'':' ['+r.score+']';
        return `<tr><td>${r.id}</td><td>${esc(r.kind||'match')}${sc}</td><td title="${esc((r.text||'').slice(0,300))}">${esc(txt)}</td><td>P${esc(r.priority)}</td><td><span class="badge">${esc(r.status)}</span></td><td>
          <button class="btn sm ok" onclick="fbAct(${r.id},'accepted')">В работу</button>
          <button class="btn sm" onclick="fbAct(${r.id},'fixed')">Исправлено</button>
          <button class="btn sm red" onclick="fbAct(${r.id},'rejected')">Отклонить</button></td></tr>`;
      }).join('')||'<tr><td colspan="6" class="mut">Отзывов пока нет</td></tr>';
    document.getElementById('gclusters').innerHTML='<tr><th>#</th><th>Кластер</th><th>Кат.</th><th class="num">Сообщений</th><th>Приор.</th><th>Статус</th></tr>'+
      (G.clusters||[]).map(c=>`<tr><td>${c.id}</td><td>${esc(c.title)}</td><td>${esc(c.category)}</td><td class="num">${fmtNum(c.count)}</td><td>P${c.priority}</td><td>${esc(c.status)}</td></tr>`).join('')||'<tr><td colspan="6" class="mut">Кластеров нет</td></tr>';
    document.getElementById('gtasks').innerHTML='<tr><th>#</th><th>Задача</th><th>Статус</th><th>Действия</th></tr>'+
      (G.tasks||[]).map(t=>`<tr><td>${t.id}</td><td title="${esc((t.spec_text||'').slice(0,300))}">${esc(t.title)}</td><td><span class="badge">${esc(t.status)}</span></td><td>
        <button class="btn sm ok" onclick="taskAct(${t.id},'in_progress')">В работу</button>
        <button class="btn sm" onclick="taskAct(${t.id},'done')">Готово</button>
        <button class="btn sm red" onclick="taskAct(${t.id},'rejected')">Отклонить</button></td></tr>`).join('')||'<tr><td colspan="4" class="mut">Задач нет</td></tr>';
    const cst=G.content||{};
    const chName=G.settings['content.channel_id']||'';
    const hrs=(G.settings['content.hours']||[]).map(h=>String(h).padStart(2,'0')+':00').join(', ')||'—';
    const igOn=!!G.settings['content.instagram_configured']&&G.settings['content.instagram_enabled']!==false;
    const igRaw=G.settings['content.instagram_handle']||G.settings['content.instagram_user_id']||'';
    const igName=igRaw?(igRaw.startsWith('@')?igRaw:'@'+igRaw):'';
    const vkOn=!!G.settings['content.vk_configured']&&G.settings['content.vk_enabled']!==false;
    const vkGid=G.settings['content.vk_group_id']||'';
    const vkName=vkGid?('vk.com/club'+String(vkGid).replace(/\D/g,'')):'';
    document.getElementById('gcontent').innerHTML=
      'Telegram-канал: <b>'+esc(chName||'не задан')+'</b> · VK: <b>'+
      (vkOn?esc(vkName||'настроен'):(G.settings['content.vk_configured']?'выключен':'не настроен'))+'</b> · Instagram: <b>'+
      (igOn?esc(igName||'настроен'):(G.settings['content.instagram_configured']?'выключен':'не настроен'))+'</b>'+
      ' · автопостинг: '+(G.settings['content.enabled']?'вкл':'выкл')+' · слоты: '+esc(hrs)+
      ' · <span class="mut">RSS, сайт /post и sitemap получают только опубликованные посты</span><br>'+
      'Черновики: '+(cst.draft||0)+' · опубликовано: '+(cst.published||0)+' · ошибки: '+(cst.error||0);
    const gchip=(ok,label,title)=>'<span class="badge '+(ok===true?'ok':ok===false?'bad':'warn')+'"'+(title?' title="'+esc(title)+'"':'')+'>'+esc(label)+'</span>';
    const gdest=p=>{
      const st=p.status||'draft';
      const byNet={};(p.deliveries||[]).forEach(d=>byNet[d.network]=d);
      let h='';let err='';
      const tg=byNet.telegram;
      if(tg){
        if(tg.status==='published') h+=gchip(true,'Telegram: '+(tg.target||chName||''));
        else {h+=gchip(false,'Telegram: '+(tg.target||chName||'')+' — ошибка',tg.error||'');err=tg.error||'';}
      } else if(st==='published') h+=gchip(true,'Telegram: '+(p.channel||chName||''));
      else h+=gchip(null,'Telegram: не отправлен');
      const ig=byNet.instagram;
      if(ig){
        if(ig.status==='published') h+=' '+gchip(true,'Instagram: '+(ig.target||igName||'')+' ✓','media id '+(ig.external_id||''));
        else {h+=' '+gchip(false,'Instagram: '+(ig.target||igName||'')+' — ошибка',ig.error||'');err=err||ig.error||'';}
      } else if(!igOn) h+=' '+gchip(null,'Instagram: не настроен');
      else if(st==='published') h+=' '+gchip(null,'Instagram: не отправлялся');
      else h+=' '+gchip(null,'Instagram: не отправлен');
      const vk=byNet.vk;
      if(vk){
        if(vk.status==='published') h+=' '+gchip(true,'VK: '+(vk.target||vkName||'')+(vk.external_id?' ✓':''));
        else {h+=' '+gchip(false,'VK: '+(vk.target||vkName||'')+' — ошибка',vk.error||'');err=err||vk.error||'';}
      } else if(!vkOn) h+=' '+gchip(null,'VK: не настроен');
      else if(st==='published') h+=' '+gchip(null,'VK: не отправлялся');
      else h+=' '+gchip(null,'VK: не отправлен');
      if(st==='published') h+=' '+gchip(true,'RSS/сайт');
      if(err) h+='<div class="mut">'+esc(err.slice(0,160))+'</div>';
      else if(st==='error'&&p.error) h+='<div class="mut">'+esc(p.error.slice(0,160))+'</div>';
      return h;
    };
    document.getElementById('gposts').innerHTML='<tr><th>#</th><th>Заголовок</th><th>Куда отправлен</th><th>Статус</th><th>Создан</th><th>Опубликован</th><th>Действие</th></tr>'+
      (G.posts||[]).map(p=>`<tr><td>${p.id}</td><td title="${esc((p.text||'').slice(0,400))}">${esc(p.title)}</td><td>${gdest(p)}</td><td><span class="badge">${esc(p.status)}</span></td><td>${fmtTs(p.ts)}</td><td>${p.published_ts?fmtTs(p.published_ts):'—'}</td><td>${p.status!=='published'?`<button class="btn sm ok" onclick="pubPost(${p.id})">Опубликовать</button>`:`<a class="btn sm gray" href="/post/${p.id}" target="_blank">Открыть</a>`}</td></tr>`).join('')||'<tr><td colspan="7" class="mut">Постов нет — нажмите «Сгенерировать пост»</td></tr>';
    document.getElementById('gexp').innerHTML='<tr><th>Код</th><th>Название</th><th>Метрика</th><th>Статус</th><th>Победитель</th></tr>'+
      (G.experiments||[]).map(e=>`<tr><td class="mono">${esc(e.code)}</td><td>${esc(e.name)}</td><td>${esc(e.metric)}</td><td>${esc(e.status)}</td><td>${esc(e.winner)}</td></tr>`).join('')||'<tr><td colspan="5" class="mut">Экспериментов пока нет</td></tr>';
    const s=G.settings;
    document.getElementById('s_report').checked=!!s['growth.report_enabled'];
    document.getElementById('s_rhour').value=s['growth.report_hour'];
    document.getElementById('s_dhour').value=s['admin.digest_hour'];
    document.getElementById('s_triage').checked=!!s['feedback.triage_enabled'];
    document.getElementById('s_tllm').checked=!!s['feedback.triage_llm'];
    document.getElementById('s_survey').checked=!!s['feedback.survey_enabled'];
    document.getElementById('s_content').checked=!!s['content.enabled'];
    document.getElementById('s_channel').value=s['content.channel_id']||'';
    document.getElementById('s_hours').value=(s['content.hours']||[]).join(',');
    document.getElementById('s_seeds').value=(s['content.seed_queries']||[]).join(', ');
    document.getElementById('s_ig_enabled').checked=s['content.instagram_enabled']!==false;
    document.getElementById('s_ig_user').value=s['content.instagram_user_id']||'';
    document.getElementById('s_ig_handle').value=s['content.instagram_handle']||'';
    document.getElementById('s_ig_token').value='';
    document.getElementById('s_ig_clear').checked=false;
    document.getElementById('s_ig_state').textContent='Instagram: '+(s['content.instagram_configured']?'настроен':'не настроен')+
      ' · токен: '+(s['content.instagram_has_token']?'задан':'не задан')+
      ' · user ID: '+(s['content.instagram_user_id']||'не задан')+
      ' · нужен Business/Creator аккаунт, привязанный к странице Facebook, и токен с правом instagram_content_publish';
    document.getElementById('s_vk_enabled').checked=s['content.vk_enabled']!==false;
    document.getElementById('s_vk_group').value=s['content.vk_group_id']||'';
    document.getElementById('s_vk_token').value='';
    document.getElementById('s_vk_clear').checked=false;
    document.getElementById('s_vk_state').textContent='VK: '+(s['content.vk_configured']?'настроен':'не настроен')+
      ' · токен: '+(s['content.vk_has_token']?'задан':'не задан')+
      ' · нужен токен сообщества с правами wall и photos (управление сообществом → Настройки → Работа с API)';
    document.getElementById('gpromo').innerHTML='<tr><th>Назначение</th><th>Ссылка</th><th>Где использовать</th></tr>'+
      ((s.promo_links||[]).map(x=>`<tr><td>${esc(x.label)}</td><td class="mono"><a href="${esc(x.url)}" target="_blank">${esc(x.url)}</a></td><td class="mut">${esc(x.where||'')}</td></tr>`).join('')||'<tr><td colspan="3" class="mut">Нет данных</td></tr>');
    document.getElementById('s_cap').value=Math.round((s['growth.monthly_cap_u']||0)/100);
    document.getElementById('s_cac').value=s['growth.cac_max_rub']||0;
    document.getElementById('s_ads').checked=!!s['ads.enabled'];
    const base=s.public_base_url||'';
    document.getElementById('s_pub').innerHTML='Публичный адрес: <span class="mono">'+esc(base)+'</span> · бот: @'+esc(s.bot_username||'—')+
      (base.indexOf('192.168.')>=0?' <span class="badge warn">локальный адрес — для внешних ссылок нужен HTTPS-домен</span>':'');
  }catch(e){gmsg('Ошибка загрузки: '+e.message,'err');}
}
async function saveCamp(){
  try{
    const code=document.getElementById('c_code').value.trim();
    if(!code){gmsg('Укажите код кампании','err');return;}
    await api('/api/growth/campaigns','POST',{
      code:code,name:document.getElementById('c_name').value.trim(),
      kind:document.getElementById('c_kind').value,
      channel:document.getElementById('c_channel').value.trim(),
      cost_u:Math.round(parseFloat(document.getElementById('c_cost').value||'0')*100),
      budget_u:Math.round(parseFloat(document.getElementById('c_budget').value||'0')*100),
      status:document.getElementById('c_status').value,
      note:document.getElementById('c_note').value.trim()});
    gmsg('Кампания сохранена','okc');loadGrowth();
  }catch(e){gmsg('Ошибка: '+e.message,'err');}
}
async function fbAct(id,status){try{await api('/api/growth/feedback/'+id,'POST',{status:status});gmsg('Отзыв #'+id+' → '+status,'okc');loadGrowth();}catch(e){gmsg('Ошибка: '+e.message,'err');}}
async function taskAct(id,status){try{await api('/api/growth/tasks/'+id,'POST',{status:status});gmsg('Задача #'+id+' → '+status,'okc');loadGrowth();}catch(e){gmsg('Ошибка: '+e.message,'err');}}
async function genPost(){try{const r=await api('/api/growth/content/generate','POST',{});gmsg(r.post?('Черновик #'+r.post.id+' создан'):'Нет данных для поста','okc');loadGrowth();}catch(e){gmsg('Ошибка: '+e.message,'err');}}
async function pubPost(id){try{const r=await api('/api/growth/content/publish','POST',{id:id});
  const parts=Object.entries(r.results||{}).map(([k,v])=>k+': '+(v.ok?'ок':(v.skipped?'пропуск':('ошибка — '+(v.error||'')))));
  gmsg((r.ok?'Опубликовано':'Не опубликовано')+(parts.length?' · '+parts.join(' · '):'')+(r.ok&&r.error?' · замечания: '+r.error:''),r.ok?'okc':'err');loadGrowth();}catch(e){gmsg('Ошибка: '+e.message,'err');}}
async function saveGrowthSettings(){
  try{
    const hours=document.getElementById('s_hours').value.split(',').map(x=>parseInt(x.trim(),10)).filter(x=>!isNaN(x));
    await api('/api/growth/settings','POST',{
      'growth.report_enabled':document.getElementById('s_report').checked,
      'growth.report_hour':parseInt(document.getElementById('s_rhour').value||'9',10),
      'admin.digest_hour':parseInt(document.getElementById('s_dhour').value||'9',10),
      'feedback.triage_enabled':document.getElementById('s_triage').checked,
      'feedback.triage_llm':document.getElementById('s_tllm').checked,
      'feedback.survey_enabled':document.getElementById('s_survey').checked,
      'content.enabled':document.getElementById('s_content').checked,
      'content.channel_id':document.getElementById('s_channel').value.trim(),
      'content.hours':hours,
      'content.seed_queries':document.getElementById('s_seeds').value,
      'content.instagram_enabled':document.getElementById('s_ig_enabled').checked,
      'content.instagram_user_id':document.getElementById('s_ig_user').value.trim(),
      'content.instagram_handle':document.getElementById('s_ig_handle').value.trim(),
      'content.instagram_token':document.getElementById('s_ig_token').value.trim(),
      'content.instagram_clear_token':document.getElementById('s_ig_clear').checked,
      'content.vk_enabled':document.getElementById('s_vk_enabled').checked,
      'content.vk_group_id':document.getElementById('s_vk_group').value.trim(),
      'content.vk_token':document.getElementById('s_vk_token').value.trim(),
      'content.vk_clear_token':document.getElementById('s_vk_clear').checked,
      'growth.monthly_cap_u':Math.round(parseFloat(document.getElementById('s_cap').value||'0')*100),
      'growth.cac_max_rub':parseFloat(document.getElementById('s_cac').value||'0'),
      'ads.enabled':document.getElementById('s_ads').checked});
    gmsg('Настройки сохранены','okc');loadGrowth();
  }catch(e){gmsg('Ошибка: '+e.message,'err');}
}
async function sendReport(){try{const r=await api('/api/growth/report/send','POST',{});gmsg('Отчёт отправлен: '+r.sent+' адресатам','okc');}catch(e){gmsg('Ошибка: '+e.message,'err');}}
async function runTriage(){try{const r=await api('/api/growth/triage/run','POST',{});gmsg('Триаж: обработано '+r.result.processed+', задач '+r.result.tasks,'okc');loadGrowth();}catch(e){gmsg('Ошибка: '+e.message,'err');}}
loadGrowth();
"""


def _layout(title: str, active: str, body: str, script: str = "") -> str:
    nav = "".join(
        '<a href="%s" class="%s">%s</a>' % (href, "on" if key == active else "", label)
        for key, href, label in (("analytics", "/analytics", "Аналитика"),
                                 ("growth", "/growth", "Продвижение"),
                                 ("quality", "/quality", "Качество и скорость"),
                                 ("providers", "/providers", "Провайдеры и очередь"),
                                 ("settings", "/settings", "Настройки")))
    return (
        "<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>" + html.escape(title) + "</title>"
        "<link rel=\"icon\" type=\"image/svg+xml\" href=\"/favicon.svg\">"
        "<link rel=\"icon\" type=\"image/png\" href=\"/favicon-32.png\">"
        "<link rel=\"apple-touch-icon\" href=\"/apple-touch-icon.png\">"
        "<style>" + _CSS + "</style></head><body>"
        "<header><img src=\"/favicon.svg\" alt=\"logo\">"
        "<span class=\"brand\">Купи дешевле · админка</span>"
        "<nav>" + nav + "</nav><span class=\"sp\"></span>"
        "<a class=\"out\" href=\"/logout\">Выйти</a></header>"
        "<main>" + body + "</main>"
        "<script>" + _COMMON_JS + script + "</script></body></html>"
    )


_LOGIN_HTML = (
    "<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
    "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
    "<title>Вход · админка</title>"
    "<link rel=\"icon\" type=\"image/svg+xml\" href=\"/favicon.svg\">"
    "<link rel=\"icon\" type=\"image/png\" href=\"/favicon-32.png\">"
    "<style>" + _CSS + "</style></head><body>"
    "<div class=\"login\"><div class=\"card\">"
    "<div class=\"row\"><img src=\"/favicon.svg\" alt=\"logo\">"
    "<div><div style=\"font-size:18px;font-weight:700\">Админка бота</div>"
    "<div class=\"mut\">Купи дешевле — WB, Ozon, Авито, Яндекс Маркет</div></div></div>"
    "<form method=\"post\" action=\"/login\" style=\"margin-top:18px\">"
    "<label for=\"pw\">Пароль администратора</label>"
    "<input id=\"pw\" name=\"password\" type=\"password\" autofocus "
    "autocomplete=\"current-password\" required>"
    "%ERR%"
    "<div style=\"margin-top:16px\"><button class=\"btn ok\" type=\"submit\">Войти</button></div>"
    "</form><div class=\"mut\" style=\"margin-top:14px;font-size:12px\">"
    "Пароль задаётся WEBADMIN_PASSWORD в .env или создаётся при первом старте "
    "в файле .webadmin_password.</div>"
    "</div></div></body></html>"
)


# ---------------- страницы ----------------

_DASH_BODY = r"""
<div class="row" style="justify-content:space-between">
  <h1>Аналитика</h1>
  <div class="row">
    <span class="mut">Период:</span>
    <select id="days" style="width:auto">
      <option value="7">7 дней</option><option value="30" selected>30 дней</option>
      <option value="90">90 дней</option><option value="365">365 дней</option>
    </select>
    <button class="btn" onclick="loadStats()">Обновить</button>
  </div>
</div>
<div id="err" class="msg err"></div>
<div class="grid g4" id="kpis"></div>
<div class="grid g2" style="margin-top:14px">
  <div class="card"><h2>События и пользователи по дням</h2><div id="chart"></div></div>
  <div class="card"><h2>Воронка</h2><div id="funnel"></div>
    <h2 style="margin-top:16px">Типы событий</h2><div id="events"></div></div>
</div>
<div class="grid g2" style="margin-top:14px">
  <div class="card"><h2>Площадки</h2><div id="plats"></div></div>
  <div class="card"><h2>Топ городов</h2><div id="cities"></div></div>
</div>
<div class="grid g2" style="margin-top:14px">
  <div class="card"><h2>Подписки и тарифы</h2><div id="subs"></div></div>
  <div class="card"><h2>Семантика, цены и кеши</h2><div id="sem"></div></div>
</div>
<div class="grid g2" style="margin-top:14px">
  <div class="card"><h2>Скорость стадий (p50 / p90, мс)</h2><div id="timings"></div></div>
  <div class="card"><h2>Фидбек, A/B, виральность</h2><div id="p2stats"></div></div>
</div>
<div class="card" style="margin-top:14px"><h2>Последние события</h2>
<div style="overflow-x:auto"><table id="recent"></table></div></div>
"""

_DASH_JS = r"""
function kpi(l,v,s){return `<div class="card kpi"><div class="l">${esc(l)}</div>
  <div class="v">${v}</div><div class="s">${s||''}</div></div>`;}
let incHtml='';
async function loadStats(){
  try{
    const days=document.getElementById('days').value;
    const d=await api('/api/overview?days='+days);
    const t=d.totals;
    document.getElementById('kpis').innerHTML=
      kpi('Пользователи (период)',fmtNum(t.users),'всего за всё время: '+fmtNum(t.users_all))+
      kpi('События (период)',fmtNum(t.events),'всего за всё время: '+fmtNum(t.events_all))+
      kpi('Подписки',fmtNum(Object.values(d.watches).reduce((a,w)=>a+w.count,0)),
           Object.entries(d.watches).map(([k,w])=>k+': '+w.count).join(' · '))+
      kpi('Активные тарифы',fmtNum(d.tariffs.active),
           Object.entries(d.tariffs.by_plan||{}).map(([k,v])=>k+': '+v.count).join(' · ')||'—')+
      kpi('Оплаты Т-Банк',fmtNum(Object.values(d.payments).reduce((a,p)=>a+p.count,0)),
           Object.entries(d.payments||{}).map(([k,v])=>k+': '+v.count+' ('+(v.amount_u/100).toLocaleString('ru-RU')+' ₽)').join(' · ')||'—')+
      kpi('База данных',fmtBytes(d.db_size),'сем. карточек: '+fmtNum(d.semantic.cards));
    lineChart(document.getElementById('chart'),d.series,['events','users'],['#38bdf8','#34d399']);
    bars(document.getElementById('funnel'),Object.entries(d.funnel),'g');
    bars(document.getElementById('events'),Object.entries(d.by_event),'v');
    bars(document.getElementById('plats'),Object.entries(d.platforms).map(([k,v])=>[k+' · '+v.users+' польз.',v.events]),'');
    bars(document.getElementById('cities'),d.cities.map(x=>[x[0],x[1]]),'v');
    const s=d.semantic, w=d.watches;
    document.getElementById('subs').innerHTML=`<table>
      <tr><th>Площадка</th><th class="num">Подписок</th><th class="num">Пользователей</th></tr>`+
      Object.entries(w).map(([k,v])=>`<tr><td>${esc(k)}</td><td class="num">${fmtNum(v.count)}</td><td class="num">${fmtNum(v.users)}</td></tr>`).join('')+
      `</table>`+(incHtml||'');
    document.getElementById('sem').innerHTML=`<table>
      <tr><td>Карточек товаров (LLM-кэш)</td><td class="num">${fmtNum(s.cards)}</td></tr>
      <tr><td>Меток памяти решений</td><td class="num">${fmtNum(s.labels)}</td></tr>
      <tr><td>… из них вручную (human)</td><td class="num">${fmtNum((s.labels_by_src||{}).human||0)}</td></tr>
      <tr><td>Наблюдений истории цен</td><td class="num">${fmtNum(s.price_obs)}</td></tr>
      <tr><td>Товаров в истории цен</td><td class="num">${fmtNum(s.price_concepts)}</td></tr>`+
      Object.entries(d.caches).map(([k,v])=>`<tr><td class="mut">кеш ${esc(k)}</td><td class="num">${fmtNum(v)}</td></tr>`).join('')+`</table>`;
    const tm=d.timings||{};
    document.getElementById('timings').innerHTML='<table><tr><th>Стадия</th><th class="num">n</th><th class="num">p50</th><th class="num">p90</th><th class="num">max</th></tr>'+
      Object.entries(tm).map(([k,v])=>`<tr><td>${esc(k)}</td><td class="num">${fmtNum(v.n)}</td><td class="num">${v.p50}</td><td class="num">${v.p90}</td><td class="num">${v.max}</td></tr>`).join('')+'</table>';
    const fb=d.feedback||{}, vv=d.viral||{}, rt=d.retention||{}, sv=d.savings||{};
    document.getElementById('p2stats').innerHTML='<table>'+
      `<tr><td>Оценок фидбека</td><td class="num">${fmtNum(fb.total||0)}</td></tr>`+
      `<tr><td>«тот же товар»</td><td class="num">${Math.round((fb.same_share||0)*100)}%</td></tr>`+
      `<tr><td>По вердиктам</td><td class="num">${esc(Object.entries(fb.by_verdict||{}).map(([k,v])=>k+':'+v).join(' · ')||'—')}</td></tr>`+
      `<tr><td>A/B (вариант→оценки)</td><td class="num">${esc(Object.entries(d.ab||{}).map(([k,v])=>k+':'+JSON.stringify(v)).join(' · ')||'—')}</td></tr>`+
      `<tr><td>Шеринги / визиты</td><td class="num">${fmtNum(vv.shares||0)} / ${fmtNum(vv.share_visits||0)}</td></tr>`+
      `<tr><td>Рефералы / K-factor</td><td class="num">${fmtNum(vv.referrals||0)} / ${vv.k_factor||0}</td></tr>`+
      `<tr><td>Inline-запросы</td><td class="num">${fmtNum(vv.inline_queries||0)}</td></tr>`+
      `<tr><td>Экономия: сумма / покупок</td><td class="num">${fmtNum(sv.saved_u||0)} / ${fmtNum(sv.save_count||0)}</td></tr>`+
      `<tr><td>Retention</td><td class="num">${esc(JSON.stringify(rt))}</td></tr>`+
      '</table>';
    const evNames={start:'старт',card:'карточка',compare:'сравнение',watch_add:'подписка',
      pay_start:'начало оплаты',pay_ok:'оплата',search:'поиск',income:'доход'};
    document.getElementById('recent').innerHTML='<tr><th>Время</th><th>Пользователь</th><th>Событие</th><th>Площадка</th><th>Метод</th></tr>'+
      d.recent.map(r=>`<tr><td>${fmtTs(r[0])}</td><td>${r[1]==null?'—':r[1]}</td><td>${esc(evNames[r[2]]||r[2])}</td><td>${esc(r[3]||'—')}</td><td>${esc(r[4]||'—')}</td></tr>`).join('');
    if(d.income&&d.income.enabled&&!d.income.error){
      const i=d.income;
      incHtml=`<div class="mut" style="margin-top:10px">ТакПродам: начислено ${(Number(i.total_u||0)/100).toLocaleString('ru-RU')} ₽, подтверждено ${(Number(i.approved_u||0)/100).toLocaleString('ru-RU')} ₽, в ожидании ${(Number(i.pending_u||0)/100).toLocaleString('ru-RU')} ₽</div>`;
    }else{incHtml='';}
    document.getElementById('err').textContent='';
  }catch(e){document.getElementById('err').textContent='Ошибка: '+e.message;}
}
document.getElementById('days').addEventListener('change',loadStats);
loadStats();
"""

_PROV_BODY = r"""
<h1>Провайдеры LLM и очередь моделей</h1>
<div id="err" class="msg err"></div><div id="ok" class="msg okc"></div>
<div class="card" style="margin-bottom:14px">
  <div class="row" style="justify-content:space-between">
    <h2>Свободный статус провайдеров</h2>
    <button class="btn sm" onclick="loadStatus()">Проверить сейчас</button>
  </div>
  <div id="status" class="mut">нажмите «Проверить сейчас» (опрос status_url и /slots провайдеров)</div>
</div>
<div class="grid g2">
  <div class="card"><h2>Очередь моделей (порядок опроса)</h2>
    <div id="chain"></div>
    <div class="row" style="margin-top:10px">
      <button class="btn ok" onclick="saveChain()">Сохранить очередь</button>
      <button class="btn gray" onclick="resetChain()">Сбросить порядок</button>
    </div>
    <div class="mut" style="margin-top:8px;font-size:12px">Бот опрашивает провайдеров по порядку;
    занятый или недоступный пропускается, цикл идёт до общего дедлайна.
    Отключённые провайдеры из очереди исключены.</div>
  </div>
  <div class="card"><h2>Добавить провайдера</h2>
    <div class="fields">
      <div><label>Имя (латиница)</label><input id="np_name" type="text" placeholder="например, local2"></div>
      <div><label>Модель</label><input id="np_model" type="text" placeholder="qwen4-bel-iq3"></div>
      <div><label>Base URL (OpenAI-совместимый /v1)</label><input id="np_base" type="text" placeholder="http://192.168.1.74:8081/v1"></div>
      <div><label>API-ключ</label><input id="np_key" type="password" placeholder="ключ (необязательно)"></div>
      <div><label>Effort</label><select id="np_effort"><option value="">(нет)</option><option>off</option><option>low</option><option>medium</option><option>high</option></select></div>
      <div><label>Ожидание первого чанка, с</label><input id="np_qw" type="number" step="0.5" value="0"></div>
      <div><label>Занятость слота</label><select id="np_busy"><option value="any">any — один слот</option><option value="all">all — все слоты</option></select></div>
      <div><label>Status URL (необязательно)</label><input id="np_status" type="text" placeholder="/v1/models со статусом loaded"></div>
    </div>
    <label>Slots URL (через запятую/перенос строки, необязательно)</label>
    <textarea id="np_slots" placeholder="http://192.168.1.74:8097/slots"></textarea>
    <div style="margin-top:10px"><button class="btn ok" onclick="addProvider()">Добавить</button></div>
  </div>
</div>
<h2 style="margin:18px 0 10px">Провайдеры</h2>
<div id="provs"></div>
<h2 style="margin:18px 0 10px">Параметры очереди и review</h2>
<div class="card"><div id="queue_scalars"></div>
  <div style="margin-top:12px"><button class="btn ok" onclick="saveScalars('queue')">Сохранить параметры</button></div>
</div>
"""

_PROV_JS = r"""
let STATE=null;
function show(msg,ok){document.getElementById(ok?'ok':'err').textContent=msg||'';
  document.getElementById(ok?'err':'ok').textContent='';}
function pf(p,field,label,type,extra){return `<div><label>${esc(label)}</label>
  <input data-f="${field}" type="${type||'text'}" value="${esc(p[field]==null?'':p[field])}" ${extra||''}></div>`;}
function renderState(){
  const st=STATE;const eps={};st.providers.forEach(p=>eps[p.name]=p);
  // цепочка
  const ch=document.getElementById('chain');
  ch.innerHTML=st.chain.map((n,i)=>{const p=eps[n]||{};
    return `<div class="chain-item"><span class="badge">${i+1}</span>
      <span class="n">${esc(n)} <span class="mut">· ${esc(p.model||'')}</span></span>
      <button class="btn sm gray" onclick="moveChain(${i},-1)" ${i===0?'disabled':''}>↑</button>
      <button class="btn sm gray" onclick="moveChain(${i},1)" ${i===st.chain.length-1?'disabled':''}>↓</button>
      <button class="btn sm red" onclick="toggleProv('${esc(n)}',false)">убрать</button></div>`;}).join('')
    ||'<div class="mut">цепочка пуста</div>';
  const disabled=st.providers.filter(p=>!p.enabled);
  if(disabled.length){ch.innerHTML+=disabled.map(p=>
    `<div class="chain-item" style="opacity:.65"><span class="badge warn">выкл</span>
     <span class="n">${esc(p.name)} <span class="mut">· ${esc(p.model)}</span></span>
     <button class="btn sm" onclick="toggleProv('${esc(p.name)}',true)">включить</button></div>`).join('');}
  // провайдеры
  const effOpts=(cur)=>['','off','low','medium','high'].map(v=>
    `<option value="${v}" ${v===cur?'selected':''}>${v||'(нет)'}</option>`).join('');
  const busyOpts=(cur)=>['any','all'].map(v=>
    `<option value="${v}" ${v===cur?'selected':''}>${v}</option>`).join('');
  document.getElementById('provs').innerHTML=st.providers.map(p=>`
    <div class="prov" data-name="${esc(p.name)}">
      <div class="top"><span class="name">${esc(p.name)}</span>
        ${p.builtin?'<span class="badge">встроенный</span>':'<span class="badge warn">добавленный</span>'}
        <span class="badge ${p.enabled?'ok':''}">${p.enabled?'в очереди':'выключен'}</span>
        <span class="badge ${p.has_api_key?'ok':'bad'}">${p.has_api_key?'ключ: '+esc(p.api_key_masked):'ключ не задан'}</span>
        <span class="sp" style="flex:1"></span>
        <span class="badge" id="st_${esc(p.name)}">—</span>
      </div>
      <div class="fields">
        <div><label>Модель</label><input data-f="model" type="text" value="${esc(p.model)}"></div>
        <div><label>Base URL</label><input data-f="base_url" type="text" value="${esc(p.base_url)}"></div>
        <div><label>API-ключ (пусто — не менять)</label><input data-f="api_key" type="password" placeholder="${p.has_api_key?esc(p.api_key_masked):'не задан'}"></div>
        <div><label>Effort</label><select data-f="effort">${effOpts(p.effort)}</select></div>
        <div><label>Ожидание первого чанка, с</label><input data-f="queue_wait" type="number" step="0.5" value="${esc(p.queue_wait)}"></div>
        <div><label>Занятость слота</label><select data-f="busy_when">${busyOpts(p.busy_when)}</select></div>
        <div><label>Status URL</label><input data-f="status_url" type="text" value="${esc(p.status_url)}"></div>
      </div>
      <label>Slots URL (через запятую/перенос строки)</label>
      <textarea data-f="slots_urls">${esc((p.slots_urls||[]).join('\n'))}</textarea>
      <div class="row" style="margin-top:10px">
        <button class="btn ok" onclick="saveProv('${esc(p.name)}')">Сохранить</button>
        ${p.builtin?`<button class="btn gray" onclick="resetProv('${esc(p.name)}')">Сбросить к .env</button>`:
          `<button class="btn red" onclick="delProv('${esc(p.name)}')">Удалить</button>`}
      </div>
    </div>`).join('');
  renderScalars('queue');
}
function renderScalars(group){
  const el=document.getElementById(group+'_scalars');if(!el)return;
  const m=STATE.meta;
  el.innerHTML='<div class="fields">'+Object.keys(m).filter(k=>m[k].group===group).map(k=>{
    const x=m[k],v=STATE.scalars[k];
    if(x.type==='bool')return `<div><label>${esc(x.label)}</label>
      <select data-sk="${k}"><option value="1" ${v?'selected':''}>да</option>
      <option value="0" ${!v?'selected':''}>нет</option></select></div>`;
    if(x.choices&&x.choices.length)return `<div><label>${esc(x.label)}</label>
      <select data-sk="${k}">${x.choices.map(c=>`<option value="${esc(c)}" ${v===c?'selected':''}>${esc(c)}</option>`).join('')}</select></div>`;
    return `<div><label>${esc(x.label)} ${x.min!=null?`<span class="mut">(${x.min}…${x.max})</span>`:''}</label>
      <input data-sk="${k}" type="${x.type==='int'?'number':'text'}" value="${esc(v)}"></div>`;
  }).join('')+'</div>';
}
function collectScalars(group){
  const out={};
  document.querySelectorAll('#'+group+'_scalars [data-sk]').forEach(el=>{
    const k=el.dataset.sk;out[k]=el.value;});
  return out;
}
function moveChain(i,dir){
  const ch=STATE.chain.slice();const j=i+dir;if(j<0||j>=ch.length)return;
  [ch[i],ch[j]]=[ch[j],ch[i]];STATE.chain=ch;renderState();
}
async function saveChain(){
  try{await api('/api/queue','POST',{chain:STATE.chain});
    await reload();show('Очередь сохранена',true);}catch(e){show('Ошибка: '+e.message);}
}
async function resetChain(){
  try{await api('/api/queue/reset','POST',{});await reload();show('Порядок сброшен к .env',true);}
  catch(e){show('Ошибка: '+e.message);}
}
async function toggleProv(name,on){
  try{const ch=on?STATE.chain.concat([name]):STATE.chain.filter(n=>n!==name);
    await api('/api/queue','POST',{chain:ch});await reload();show('Готово',true);}
  catch(e){show('Ошибка: '+e.message);}
}
function provFields(card){
  const out={};
  card.querySelectorAll('[data-f]').forEach(el=>{out[el.dataset.f]=el.value;});
  if(!out.api_key)delete out.api_key;
  return out;
}
async function saveProv(name){
  const card=document.querySelector(`.prov[data-name="${CSS.escape(name)}"]`);
  try{await api('/api/providers/'+encodeURIComponent(name),'POST',provFields(card));
    await reload();show('Провайдер '+name+' сохранён',true);}catch(e){show('Ошибка: '+e.message);}
}
async function resetProv(name){
  if(!confirm('Сбросить настройки '+name+' к значениям из .env?'))return;
  try{await api('/api/providers/'+encodeURIComponent(name)+'/reset','POST',{});
    await reload();show('Сброшено',true);}catch(e){show('Ошибка: '+e.message);}
}
async function delProv(name){
  if(!confirm('Удалить провайдера '+name+'?'))return;
  try{await api('/api/providers/'+encodeURIComponent(name),'DELETE');
    await reload();show('Удалён',true);}catch(e){show('Ошибка: '+e.message);}
}
async function addProvider(){
  const body={name:document.getElementById('np_name').value.trim().toLowerCase(),
    model:document.getElementById('np_model').value.trim(),
    base_url:document.getElementById('np_base').value.trim(),
    api_key:document.getElementById('np_key').value,
    effort:document.getElementById('np_effort').value,
    queue_wait:document.getElementById('np_qw').value,
    busy_when:document.getElementById('np_busy').value,
    status_url:document.getElementById('np_status').value.trim(),
    slots_urls:document.getElementById('np_slots').value};
  try{await api('/api/providers','POST',body);await reload();
    ['np_name','np_model','np_base','np_key','np_status','np_slots'].forEach(id=>document.getElementById(id).value='');
    show('Провайдер добавлен',true);}catch(e){show('Ошибка: '+e.message);}
}
async function saveScalars(group){
  try{await api('/api/settings','POST',{scalars:collectScalars(group)});
    await reload();show('Параметры сохранены',true);}catch(e){show('Ошибка: '+e.message);}
}
async function loadStatus(){
  const el=document.getElementById('status');el.textContent='проверяю…';
  try{const s=await api('/api/providers/status');
    el.innerHTML='<div class="row">'+Object.entries(s.status).map(([n,x])=>{
      const ok=x.ready&&!x.busy;
      return `<span class="badge ${ok?'ok':'warn'}">${esc(n)}: ${x.has_key?(ok?'свободен':(x.busy?'занят':'недоступен')):'нет ключа'}</span>`;}).join('')+'</div>';
  }catch(e){el.textContent='Ошибка: '+e.message;}
}
async function reload(){
  STATE=await api('/api/providers');renderState();
}
reload().catch(e=>show('Ошибка: '+e.message));
"""

_SET_BODY = r"""
<h1>Настройки</h1>
<div id="err" class="msg err"></div><div id="ok" class="msg okc"></div>
<div class="grid g2">
  <div class="card"><h2>Семантический слой и история цен</h2>
    <div id="semantic_scalars"></div>
    <div class="row" style="margin-top:12px">
      <button class="btn ok" onclick="saveScalars('semantic')">Сохранить</button>
      <button class="btn gray" onclick="resetGroup('semantic')">Сбросить к .env</button>
    </div>
  </div>
  <div class="card"><h2>Поведение бота</h2>
    <div id="bot_scalars"></div>
    <div class="row" style="margin-top:12px">
      <button class="btn ok" onclick="saveScalars('bot')">Сохранить</button>
      <button class="btn gray" onclick="resetGroup('bot')">Сбросить к .env</button>
    </div>
  </div>
</div>
<div class="card" style="margin-top:14px;max-width:520px">
  <h2>Пароль веб-панели</h2>
  <label>Текущий пароль</label><input id="pw_old" type="password" autocomplete="current-password">
  <label>Новый пароль (минимум 8 символов)</label><input id="pw_new" type="password" autocomplete="new-password">
  <label>Повторите новый пароль</label><input id="pw_new2" type="password" autocomplete="new-password">
  <div style="margin-top:12px"><button class="btn ok" onclick="changePw()">Сменить пароль</button></div>
</div>
"""

_SET_JS = r"""
let STATE=null;
function show(msg,ok){document.getElementById(ok?'ok':'err').textContent=msg||'';
  document.getElementById(ok?'err':'ok').textContent='';}
function renderScalars(group){
  const el=document.getElementById(group+'_scalars');if(!el)return;
  const m=STATE.meta;
  el.innerHTML='<div class="fields">'+Object.keys(m).filter(k=>m[k].group===group).map(k=>{
    const x=m[k],v=STATE.scalars[k];
    if(x.type==='bool')return `<div><label>${esc(x.label)}</label>
      <select data-sk="${k}"><option value="1" ${v?'selected':''}>да</option>
      <option value="0" ${!v?'selected':''}>нет</option></select></div>`;
    if(x.choices&&x.choices.length)return `<div><label>${esc(x.label)}</label>
      <select data-sk="${k}">${x.choices.map(c=>`<option value="${esc(c)}" ${v===c?'selected':''}>${esc(c)}</option>`).join('')}</select></div>`;
    return `<div><label>${esc(x.label)} ${x.min!=null?`<span class="mut">(${x.min}…${x.max})</span>`:''}</label>
      <input data-sk="${k}" type="${x.type==='int'?'number':'text'}" value="${esc(v)}"></div>`;
  }).join('')+'</div>';
}
function collectScalars(group){
  const out={};
  document.querySelectorAll('#'+group+'_scalars [data-sk]').forEach(el=>{out[el.dataset.sk]=el.value;});
  return out;
}
async function reload(){STATE=await api('/api/providers');renderScalars('semantic');renderScalars('bot');}
async function saveScalars(group){
  try{await api('/api/settings','POST',{scalars:collectScalars(group)});
    await reload();show('Сохранено и применено',true);}catch(e){show('Ошибка: '+e.message);}
}
async function resetGroup(group){
  if(!confirm('Сбросить группу к значениям из .env?'))return;
  const keys=Object.keys(STATE.meta).filter(k=>STATE.meta[k].group===group);
  try{await api('/api/settings','POST',{reset:keys});await reload();show('Сброшено к .env',true);}
  catch(e){show('Ошибка: '+e.message);}
}
async function changePw(){
  const o=document.getElementById('pw_old').value,n=document.getElementById('pw_new').value,
        n2=document.getElementById('pw_new2').value;
  if(n!==n2){show('Новые пароли не совпадают');return;}
  try{await api('/api/password','POST',{old:o,new:n});
    ['pw_old','pw_new','pw_new2'].forEach(id=>document.getElementById(id).value='');
    show('Пароль изменён',true);}catch(e){show('Ошибка: '+e.message);}
}
reload().catch(e=>show('Ошибка: '+e.message));
"""

_QUALITY_BODY = r"""
<div class="row" style="justify-content:space-between">
  <h1>Качество и скорость</h1>
  <button class="btn" onclick="loadQuality()">Обновить</button>
</div>
<div id="err" class="msg err"></div><div id="ok" class="msg okc"></div>
<div class="grid g2">
  <div class="card"><h2>Скорость стадий (p50 / p90, мс)</h2><div id="timings"></div>
    <div class="mut" style="font-size:12px;margin-top:8px">Окно 7 дней (stage_timings).</div></div>
  <div class="card"><h2>Здоровье площадок (релей)</h2><div id="relay"></div>
    <div class="mut" style="font-size:12px;margin-top:8px">Счётчики relay_stats(); «нет данных», если релей недоступен.</div></div>
</div>
<div class="grid g2" style="margin-top:14px">
  <div class="card"><h2>Точность мэтчинга (match-golden)</h2><div id="golden"></div>
    <div class="row" style="margin-top:12px">
      <button class="btn ok" onclick="runGolden()">Пересчитать сейчас</button>
      <span class="mut" style="font-size:12px">Запуск offline-раннера eval/match_golden.py (до ~2 мин).</span>
    </div>
    <div id="golden_run" style="margin-top:10px"></div></div>
  <div class="card"><h2>Подписки без имени</h2><div id="empty_names"></div>
    <div class="mut" style="font-size:12px;margin-top:8px">Пустые имена — повод запустить backfill_watch_names() из store.</div></div>
</div>
"""

_QUALITY_JS = r"""
function qshow(msg,ok){document.getElementById(ok?'ok':'err').textContent=msg||'';
  document.getElementById(ok?'err':'ok').textContent='';}
function fmtMs(v){return Number(v||0).toLocaleString('ru-RU');}
function renderTimings(t){
  const el=document.getElementById('timings');
  const keys=Object.keys(t||{});
  if(!keys.length){el.innerHTML='<div class="mut">нет данных</div>';return;}
  el.innerHTML='<table><tr><th>Стадия</th><th class="num">n</th>'+
    '<th class="num">p50</th><th class="num">p90</th><th class="num">avg</th></tr>'+
    keys.map(k=>{const v=t[k];return `<tr><td>${esc(k)}</td><td class="num">${fmtNum(v.n)}</td>`+
      `<td class="num">${fmtMs(v.p50)}</td><td class="num">${fmtMs(v.p90)}</td>`+
      `<td class="num">${fmtMs(v.avg)}</td></tr>`;}).join('')+'</table>';
}
function renderRelay(r){
  const el=document.getElementById('relay');
  if(!r){el.innerHTML='<div class="mut">нет данных</div>';return;}
  const sites=Object.keys(r).filter(k=>!k.startsWith('_'));
  if(!sites.length){el.innerHTML='<div class="mut">нет данных</div>';return;}
  el.innerHTML='<table><tr><th>Площадка</th><th class="num">попыток</th><th class="num">ok</th>'+
    '<th class="num">blocked</th><th class="num">captcha</th><th class="num">timeout</th>'+
    '<th class="num">avg, с</th><th class="num">tab waits</th></tr>'+
    sites.map(s=>{const v=r[s];return `<tr><td>${esc(s)}</td><td class="num">${fmtNum(v.attempts)}</td>`+
      `<td class="num">${fmtNum(v.ok)}</td><td class="num">${fmtNum(v.blocked)}</td>`+
      `<td class="num">${fmtNum(v.captcha)}</td><td class="num">${fmtNum(v.timeout)}</td>`+
      `<td class="num">${esc(v.avg_seconds)}</td><td class="num">${fmtNum(v.tab_waits)}</td></tr>`;}).join('')+'</table>';
}
function renderGolden(g){
  const el=document.getElementById('golden');
  if(!g){el.innerHTML='<div class="mut">нет baseline-файла (eval/match_golden_baseline.json)</div>';return;}
  const row=(name,m)=>m?`<tr><td>${esc(name)}</td><td class="num">P ${esc(m.precision)}</td>`+
    `<td class="num">R ${esc(m.recall)}</td><td class="num">F0.5 ${esc(m.f05)}</td></tr>`:
    `<tr><td>${esc(name)}</td><td class="mut">—</td></tr>`;
  el.innerHTML=`<div class="mut" style="font-size:12px">${esc(g.label||'')} · `+
    `создан ${esc(g.created||'—')} · записей ${fmtNum(g.set_count||0)}</div>`+
    '<table><tr><th>Цель</th><th class="num">Precision</th><th class="num">Recall</th><th class="num">F0.5</th></tr>'+
    row('similar',g.similar)+row('query_conflict',g.query_conflict)+'</table>';
}
function renderEmptyNames(e){
  const el=document.getElementById('empty_names');
  if(!e){el.innerHTML='<div class="mut">нет данных</div>';return;}
  const total=Object.values(e).reduce((a,b)=>a+b,0);
  el.innerHTML='<table><tr><th>Площадка</th><th class="num">без имени</th></tr>'+
    Object.entries(e).map(([k,v])=>`<tr><td>${esc(k)}</td><td class="num">${fmtNum(v)}</td></tr>`).join('')+
    `</table><div class="mut" style="margin-top:8px">Всего без имени: ${fmtNum(total)}</div>`;
}
async function loadQuality(){
  try{
    const d=await api('/api/quality');
    renderTimings(d.timings);renderRelay(d.relay);
    renderGolden(d.golden);renderEmptyNames(d.empty_names);
  }catch(e){qshow('Ошибка: '+e.message);}
}
async function runGolden(){
  const el=document.getElementById('golden_run');el.textContent='пересчёт…';
  try{
    const d=await api('/api/quality/match_golden/run','POST',{});
    if(d.ok){
      el.innerHTML='<div class="badge ok">пересчёт выполнен</div>'+
        (d.result&&d.result.similar?`<div class="mut" style="margin-top:6px">similar F0.5 ${esc(d.result.similar.f05)} · `+
        `query_conflict F0.5 ${esc((d.result.query_conflict||{}).f05)}</div>`:'');
      qshow('Пересчёт завершён',true);
    }else{el.innerHTML='<div class="mut">'+esc(d.error||'ошибка пересчёта')+'</div>';}
  }catch(e){el.innerHTML='<div class="mut">Ошибка: '+esc(e.message)+'</div>';}
}
loadQuality().catch(e=>qshow('Ошибка: '+e.message));
"""


# ---------------- обработчики ----------------

async def page_login(request: web.Request) -> web.Response:
    if _authed(request):
        raise web.HTTPFound("/analytics")
    err = ""
    if request.method == "POST":
        data = await request.post()
        pw = str(data.get("password") or "")
        if _check_password(pw):
            # на проде nginx отдаёт "/" публичный лендинг — ведём в панель
            resp = web.HTTPFound("/analytics")
            resp.set_cookie(COOKIE, _make_session(),
                            max_age=int(config.WEBADMIN_SESSION_TTL),
                            httponly=True, samesite="Lax")
            return resp
        await asyncio.sleep(0.4)
        err = '<div class="msg err">Неверный пароль</div>'
    return web.Response(text=_LOGIN_HTML.replace("%ERR%", err),
                        content_type="text/html", status=401 if err else 200)


async def page_logout(request: web.Request) -> web.Response:
    resp = web.HTTPFound("/login")
    resp.del_cookie(COOKIE)
    return resp


def _page_handler(body: str, script: str, active: str, title: str):
    async def handler(request: web.Request) -> web.Response:
        if not _authed(request):
            raise web.HTTPFound("/login")
        return web.Response(text=_layout(title, active, body, script),
                            content_type="text/html")
    return handler


async def favicon_svg(request: web.Request) -> web.Response:
    return web.Response(body=_FAVICON_SVG, content_type="image/svg+xml",
                        headers={"Cache-Control": "public, max-age=86400"})


async def favicon_ico(request: web.Request) -> web.Response:
    return web.Response(body=_FAVICON_ICO, content_type="image/x-icon",
                        headers={"Cache-Control": "public, max-age=86400"})


async def favicon_png(request: web.Request) -> web.Response:
    return web.Response(body=_FAVICON_PNG32, content_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


async def apple_icon(request: web.Request) -> web.Response:
    return web.Response(body=_FAVICON_PNG180, content_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


def _health_compare(window_h: int) -> dict:
    """Доля успешных сравнений за окно (compare_ok / compare)."""
    since = time.time() - max(1, int(window_h)) * 3600
    out = {"compare": 0, "compare_ok": 0, "share": None,
           "degraded": 0, "feedback": 0}
    try:
        con = store.db()
        try:
            for ev, cnt in con.execute(
                    "SELECT event, COUNT(*) FROM events WHERE ts>=? AND "
                    "event IN ('compare','compare_ok','compare_degraded',"
                    "'feedback') GROUP BY event", (since,)).fetchall():
                key = {"compare_ok": "compare_ok",
                       "compare_degraded": "degraded",
                       "feedback": "feedback"}.get(str(ev), "compare")
                out[key] = int(cnt or 0)
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return out
    c = out["compare"]
    if c > 0:
        out["share"] = round(out["compare_ok"] / float(c), 3)
    return out


async def _health_alert(payload: dict, reason: str) -> None:
    """Алерт админу в Telegram при падении доли compare (HEALTH_*)."""
    if not getattr(config, "HEALTH_ALERT_ENABLED", True):
        return
    gap = int(getattr(config, "HEALTH_ALERT_GAP_S", 3600))
    now = time.time()
    try:
        last = store.setting_get("health.last_alert_ts") or {}
        if now - float((last or {}).get("ts") or 0) < gap:
            return
        admins = config.get_admin_ids()
        token = config.get_bot_token()
        if not admins or not token:
            return
        from aiogram import Bot  # noqa: PLC0415
        text = ("⚠️ Health алерт: " + reason + "\n"
                f"compare_ok/compare: {payload.get('compare_ok')}/"
                f"{payload.get('compare')} (доля {payload.get('share')})\n"
                f"breaker: {json.dumps(payload.get('breaker'), ensure_ascii=False)}")
        bot = Bot(token=token)
        try:
            for a in admins:
                await bot.send_message(a, text[:3900])
        finally:
            try:
                await bot.session.close()
            except Exception:  # noqa: BLE001
                pass
        store.setting_set("health.last_alert_ts", {"ts": now})
    except Exception as e:  # noqa: BLE001
        log.warning("health alert: %s", e)


async def health(request: web.Request) -> web.Response:
    payload: dict = {"ok": True, "service": "kupl-webadmin",
                     "ts": int(time.time()), "version": "1.0"}
    try:
        import cross  # noqa: PLC0415
        payload["breaker"] = cross.breaker_status()
        payload["degraded_last"] = cross.last_degraded()
    except Exception as e:  # noqa: BLE001
        payload["breaker"] = {"error": type(e).__name__}
    try:
        payload["timings"] = store.stage_stats(1)
    except Exception as e:  # noqa: BLE001
        payload["timings"] = {"error": type(e).__name__}
    # R3/R4 (22.12.2026): метрики площадок за 24ч + счётчик потерянных записей.
    try:
        payload["platform"] = store.platform_stats(24)
    except Exception as e:  # noqa: BLE001
        payload["platform"] = {"error": type(e).__name__}
    try:
        payload["store_lost_writes"] = store.store_lost_writes()
    except Exception:  # noqa: BLE001
        payload["store_lost_writes"] = None
    try:
        import verdict  # noqa: PLC0415
        payload["llm"] = {"enabled": bool(verdict.llm_enabled()),
                          "risk_review": bool(getattr(config,
                                                      "LLM_RISK_REVIEW", True))}
    except Exception:  # noqa: BLE001
        payload["llm"] = {"enabled": None}
    try:
        tok = store.load_token() or {}
        payload["wb_token"] = {"present": bool(tok),
                               "fresh": bool(store.fresh_token())}
    except Exception:  # noqa: BLE001
        payload["wb_token"] = {"present": False}
    win = int(getattr(config, "HEALTH_WINDOW_H", 24))
    payload["compare"] = _health_compare(win)
    min_share = float(getattr(config, "HEALTH_COMPARE_MIN_SHARE", 0.6))
    cs = payload["compare"].get("share")
    payload["alert"] = None
    if (cs is not None and payload["compare"].get("compare", 0) >= 10
            and cs < min_share):
        payload["alert"] = "low_compare_share"
        try:
            await _health_alert(payload, f"доля сравнений {cs} < {min_share}")
        except Exception as e:  # noqa: BLE001
            log.warning("health alert send: %s", e)
    return _json(payload)


async def page_share(request: web.Request) -> web.Response:
    """P2: публичная мини-страница сравнения /p/<token> с OG-тегами."""
    token = request.match_info.get("token", "")
    sh = None
    try:
        sh = store.share_get_by_token(token)
    except Exception:  # noqa: BLE001
        sh = None
    base = (getattr(config, "PUBLIC_BASE_URL", "") or "").rstrip("/")
    bot_u = getattr(config, "BOT_USERNAME", "") or ""
    if not sh:
        body = ("<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
                "<title>Ссылка не найдена</title></head><body>"
                "<h1>Ссылка не найдена или устарела</h1></body></html>")
        return web.Response(text=body, content_type="text/html",
                            status=404)
    name = html.escape(str(sh.get("name") or "Товар"))
    pct = int(sh.get("pct") or 0)
    save = int(sh.get("save_u") or 0)
    best = int(sh.get("best_price_u") or 0)
    srcp = int(sh.get("source_price_u") or 0)
    best_label = html.escape(str(sh.get("best_label") or
                                 sh.get("best_platform") or "площадка"))
    src_plat = html.escape(str(sh.get("source_platform") or ""))

    def money(u) -> str:
        return f"{int(u or 0) / 100:,.0f}".replace(",", " ") + " ₽"

    title = f"Нашёл дешевле на {pct}%: {name[:70]}"
    desc = (f"{money(best)} вместо {money(srcp)} на {best_label}"
            f" — экономия {money(save)} ({pct}%)")
    tok_q = urllib.parse.quote(str(sh.get("token")))
    page_url = (base + f"/p/{tok_q}") if base else f"/p/{tok_q}"
    bot_link = (f"https://t.me/{bot_u}?start=share_{sh.get('id')}"
                if bot_u else "")
    body = (
        "<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{html.escape(title)}</title>"
        f"<meta property=\"og:title\" content=\"{html.escape(title)}\">"
        f"<meta property=\"og:description\" content=\"{html.escape(desc)}\">"
        f"<meta property=\"og:url\" content=\"{html.escape(page_url)}\">"
        f"<meta property=\"og:type\" content=\"website\">"
        f"<meta name=\"twitter:card\" content=\"summary\">"
        f"<meta property=\"og:site_name\" content=\"Купи дешевле\">"
        "<style>body{font-family:system-ui,Segoe UI,Arial,sans-serif;"
        "max-width:640px;margin:24px auto;padding:0 16px;background:#0b1220;"
        "color:#e5edf8}h1{font-size:22px}.card{background:#121c30;"
        "border-radius:14px;padding:18px}.price{font-size:28px;font-weight:700;"
        "color:#34d399}.old{color:#8ea3c4;text-decoration:line-through}"
        ".btn{display:inline-block;margin-top:14px;padding:10px 16px;"
        "background:#38bdf8;color:#062033;border-radius:10px;font-weight:700;"
        "text-decoration:none}</style></head><body>"
        f"<div class=\"card\"><h1>{name}</h1>"
        f"<div class=\"old\">{src_plat} {money(srcp)}</div>"
        f"<div class=\"price\">{best_label} {money(best)}</div>"
        f"<div>Экономия: <b>{money(save)}</b> ({pct}%)</div>"
        + (f"<a class=\"btn\" href=\"{html.escape(bot_link)}\">"
           "Проверить свою покупку в боте</a>" if bot_link else "")
        + "</div></body></html>"
    )
    return web.Response(text=body, content_type="text/html",
                        headers={"Cache-Control": "public, max-age=300"})



async def _income_optional() -> dict:
    try:
        import takprodam  # noqa: PLC0415
        if not takprodam.enabled():
            return {"enabled": False}
        s = await asyncio.wait_for(takprodam.income_summary(), timeout=4.0)
        return {"enabled": True, "total_u": s.get("total_u"),
                "approved_u": s.get("approved_u"),
                "pending_u": s.get("pending_u"),
                "payout_min_u": s.get("payout_min_u")}
    except Exception as e:  # noqa: BLE001
        return {"enabled": True, "error": type(e).__name__}


async def api_overview(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    try:
        days = int(request.query.get("days", "30"))
    except ValueError:
        days = 30
    try:
        data = store.analytics_overview(days)
    except Exception as e:  # noqa: BLE001
        log.exception("webadmin: analytics error")
        return _json({"ok": False, "error": "аналитика: %s" % type(e).__name__}, 500)
    data["income"] = await _income_optional()
    return _json(data)


async def api_providers(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    return _json(rtsettings.get_state())


async def _provider_check(name: str, ep: dict) -> tuple[str, dict]:
    import verdict  # noqa: PLC0415
    ready, busy = True, False
    try:
        if ep.get("status_url"):
            ready = await verdict._ep_ready(ep)
    except Exception:  # noqa: BLE001
        ready = False
    try:
        if ep.get("slots_urls"):
            busy = await verdict._ep_busy(ep)
    except Exception:  # noqa: BLE001
        busy = False
    return name, {"ready": bool(ready), "busy": bool(busy),
                  "has_key": bool(ep.get("api_key"))}


async def api_provider_status(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    eps = getattr(config, "LLM_ENDPOINTS", {}) or {}
    res = await asyncio.gather(*[_provider_check(n, ep)
                                 for n, ep in eps.items()])
    return _json({"ok": True, "status": dict(res)})


async def api_provider_update(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    name = request.match_info.get("name", "")
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _json({"ok": False, "error": "ожидается JSON"}, 400)
    ok, err = rtsettings.update_provider(name, body or {})
    if not ok:
        return _json({"ok": False, "error": err}, 400)
    return _json({"ok": True, "state": rtsettings.get_state()})


async def api_provider_add(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _json({"ok": False, "error": "ожидается JSON"}, 400)
    ok, err = rtsettings.add_provider(body or {})
    if not ok:
        return _json({"ok": False, "error": err}, 400)
    return _json({"ok": True, "state": rtsettings.get_state()})


async def api_provider_delete(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    name = request.match_info.get("name", "")
    ok, err = rtsettings.delete_provider(name)
    if not ok:
        return _json({"ok": False, "error": err}, 400)
    return _json({"ok": True, "state": rtsettings.get_state()})


async def api_provider_reset(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    name = request.match_info.get("name", "")
    ok, err = rtsettings.reset_provider(name)
    if not ok:
        return _json({"ok": False, "error": err}, 400)
    return _json({"ok": True, "state": rtsettings.get_state()})


async def api_queue(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _json({"ok": False, "error": "ожидается JSON"}, 400)
    body = body or {}
    if "scalars" in body:
        ok, err = rtsettings.update_scalars(body.get("scalars") or {})
        if not ok:
            return _json({"ok": False, "error": err}, 400)
    if "chain" in body:
        ok, err = rtsettings.set_chain(body.get("chain") or [])
        if not ok:
            return _json({"ok": False, "error": err}, 400)
    return _json({"ok": True, "state": rtsettings.get_state()})


async def api_queue_reset(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    rtsettings.reset_chain()
    return _json({"ok": True, "state": rtsettings.get_state()})


async def api_settings(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _json({"ok": False, "error": "ожидается JSON"}, 400)
    body = body or {}
    if "reset" in body and body.get("reset"):
        r = body["reset"]
        names = [r] if isinstance(r, str) else list(r)
        rtsettings.reset_scalars(names)
    if "scalars" in body:
        ok, err = rtsettings.update_scalars(body.get("scalars") or {})
        if not ok:
            return _json({"ok": False, "error": err}, 400)
    return _json({"ok": True, "state": rtsettings.get_state()})


# ---------------- Качество и скорость (волна 36, 26.12.2026) ----------------

_GOLDEN_BASELINE = os.path.join(config.PROJECT_DIR, "eval",
                                "match_golden_baseline.json")
_GOLDEN_RUNNER = os.path.join(config.PROJECT_DIR, "eval", "match_golden.py")

_METRICS_RE = re.compile(
    r"TP=(\d+)\s+FP=(\d+)\s+FN=(\d+)\s+TN=(\d+)\s+"
    r"Precision=([\d.]+)\s+Recall=([\d.]+)\s+F0\.5=([\d.]+)")


def _relay_health() -> dict | None:
    """Снимок /stats релея по HTTP или None, если релей недоступен.

    Релей — ОТДЕЛЬНЫЙ процесс (aiohttp на 127.0.0.1:RELAY_PORT): in-process
    `import relay` в процессе бота всегда возвращает локальные нули, поэтому
    метрики снимаем GET'ом config.RELAY_URL + "/stats" (таймаут 3 с).
    """
    try:
        req = urllib.request.Request(config.RELAY_URL.rstrip("/") + "/stats")
        with urllib.request.urlopen(req, timeout=3) as resp:
            snap = json.loads(resp.read().decode("utf-8"))
        if not isinstance(snap, dict) or not snap:
            return None
        # ожидаемая форма: "_meta" и/или per-site словари статистики
        if "_meta" in snap or any(isinstance(v, dict) for v in snap.values()):
            return snap
        return None
    except Exception:  # noqa: BLE001
        return None


def _golden_baseline() -> dict | None:
    """Прочитать eval/match_golden_baseline.json; None если файла нет."""
    try:
        with open(_GOLDEN_BASELINE, encoding="utf-8") as f:
            doc = json.load(f)
        return doc if isinstance(doc, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _empty_name_watches() -> dict | None:
    """Число подписок с пустым именем по площадкам (read-only); None при сбое."""
    out: dict = {}
    try:
        con = store.db()
        try:
            for table, key in (("watches", "wb"), ("ozon_watches", "ozon"),
                               ("avito_watches", "avito"),
                               ("yandex_watches", "yandex")):
                n = con.execute(
                    "SELECT COUNT(*) FROM %s WHERE name=''" % table
                ).fetchone()[0]
                out[key] = int(n or 0)
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return None
    return out


def _mk_metrics(m) -> dict:
    return {"tp": int(m[0]), "fp": int(m[1]), "fn": int(m[2]),
            "tn": int(m[3]), "precision": float(m[4]),
            "recall": float(m[5]), "f05": float(m[6])}


def _run_match_golden() -> dict:
    """Запустить eval/match_golden.py (offline) и разобрать метрики. Бросает."""
    if not os.path.exists(_GOLDEN_RUNNER):
        raise RuntimeError("раннер не найден: %s" % _GOLDEN_RUNNER)
    proc = subprocess.run(
        [sys.executable, _GOLDEN_RUNNER, "--top", "0"],
        capture_output=True, text=True, timeout=150,
        encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-300:]
        raise RuntimeError("раннер вернул %d: %s" % (proc.returncode, tail))
    found = _METRICS_RE.findall(proc.stdout)
    if len(found) < 2:
        raise RuntimeError("не удалось разобрать метрики раннера")
    return {"similar": _mk_metrics(found[0]),
            "query_conflict": _mk_metrics(found[1])}


async def api_quality(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    try:
        timings = store.stage_stats(7)
    except Exception:  # noqa: BLE001
        timings = {}
    return _json({"ok": True, "timings": timings,
                  "relay": _relay_health(),
                  "golden": _golden_baseline(),
                  "empty_names": _empty_name_watches()})


async def api_quality_golden_run(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    try:
        res = await asyncio.to_thread(_run_match_golden)
    except Exception as e:  # noqa: BLE001
        log.exception("match_golden run")
        return _json({"ok": False,
                      "error": "%s: %s" % (type(e).__name__, str(e)[:200])},
                     500)
    return _json({"ok": True, "result": res})


async def api_password(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _json({"ok": False, "error": "ожидается JSON"}, 400)
    body = body or {}
    ok, err = change_password(body.get("old", ""), body.get("new", ""))
    if not ok:
        return _json({"ok": False, "error": err}, 400)
    return _json({"ok": True})


# ---------------- 23.12.2026: публичные страницы роста и API панели ----------------

_PUBLIC_CSS = (
    "body{font-family:system-ui,Segoe UI,Arial,sans-serif;max-width:860px;"
    "margin:24px auto;padding:0 16px;background:#0b1220;color:#e5edf8}"
    "a{color:#38bdf8}h1{font-size:26px;line-height:1.25}"
    "h2{font-size:19px;margin-top:22px}"
    ".card{background:#121c30;border-radius:14px;padding:18px;margin:14px 0}"
    ".btn{display:inline-block;margin-top:12px;padding:10px 16px;background:"
    "#38bdf8;color:#062033;border-radius:10px;font-weight:700;"
    "text-decoration:none}table{width:100%;border-collapse:collapse;"
    "font-size:14px}td,th{padding:7px 6px;border-bottom:1px solid #22345a;"
    "text-align:left}.mut{color:#8ea3c4}.price{font-weight:700;color:#34d399}"
    ".hero{padding:6px 0 2px}.lead{font-size:18px;line-height:1.55;"
    "color:#d6e4f7}.badges{display:flex;flex-wrap:wrap;gap:8px;margin:14px 0 4px}"
    ".badge{background:#16233d;border:1px solid #22345a;border-radius:999px;"
    "padding:5px 11px;font-size:13px;color:#cfe3ff}"
    ".btn2{display:inline-block;margin:12px 8px 0 0;padding:10px 16px;"
    "border:1px solid #38bdf8;color:#38bdf8;border-radius:10px;"
    "font-weight:600;text-decoration:none}"
    ".grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));"
    "gap:12px}.grid .card{margin:0}.grid h3{font-size:16px;margin:0 0 6px;"
    "color:#eaf2ff}.grid p{margin:0;color:#c7d6ee;line-height:1.5}"
    ".cta{background:#122a44;border:1px solid #1e4a6b;border-radius:14px;"
    "padding:20px;margin:24px 0;text-align:center}"
    ".cta h2{margin:0 0 8px;font-size:21px}"
    ".footer{margin:28px 0 12px;padding-top:14px;border-top:1px solid #22345a;"
    "color:#8ea3c4;font-size:13px;line-height:1.6}"
    ".footer a{color:#8ea3c4;text-decoration:underline}"
    "details{background:#121c30;border-radius:12px;padding:12px 16px;margin:8px 0}"
    "summary{cursor:pointer;font-weight:600}details p{margin:8px 0 0;"
    "color:#c7d6ee;line-height:1.5}ul{margin:8px 0 0 18px;padding:0}"
    "li{margin:4px 0}"
)


# Блок партнёров «Наши проекты» — единый дизайн экосистемы (тёмная лента + карточки).
# СОТКА — featured-карточка с оригинальным wordmark-логотипом сайта (инлайн-SVG).
_PUBLIC_BAND_CARDS = [
    ("https://pravoiraschet.ru", "Право и Расчёт",
     "Калькуляторы по закону: неустойка, налоги, сроки — и платные документы за минуту."),
    ("https://pravoiraschet.ru/meteo", "Метео и самочувствие",
     "Магнитные бури, давление и погода по городам + Telegram-бот с дневником самочувствия."),
    ("https://gorit-chek.ru", "Горит чек?",
     "Расшифровка кодов OBD2: что значит ошибка на панели и можно ли ехать."),
    ("https://help-hub.ru", "HelpHub",
     "Генераторы претензий и жалоб в ведомства: от расчёта суммы до готового документа."),
    ("https://complient.ru", "Комплаент",
     "152-ФЗ, техсбор и самозанятые: чек-листы, калькуляторы и автоскан сайта."),
]
_PUBLIC_BAND_ARROW = (
    '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">'
    '<path d="M4 12L12 4M6 4h6v6" stroke="currentColor" stroke-width="1.6" '
    'stroke-linecap="round" stroke-linejoin="round"/></svg>')


def _public_band(source: str = "kupl") -> str:
    utm = ("?utm_source=" + source + "&utm_medium=crosspromo"
           "&utm_campaign=helper-network-2026-12&utm_content=partners-band")
    cards = "".join(
        '<li><a class="pb-card" href="' + href + utm + '" rel="noopener">'
        '<span class="pb-cardname">' + name + _PUBLIC_BAND_ARROW + "</span>"
        '<span class="pb-carddesc">' + desc + "</span></a></li>"
        for href, name, desc in _PUBLIC_BAND_CARDS)
    logo = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 3239.63 562" '
        'width="132" height="23" role="img" aria-label="сотка. — логотип СОТКА">'
        '<title>сотка.</title>'
        '<g transform="translate(-34,550)" fill="#EDEEF2">'
        '<path transform="translate(0.00,0) scale(1,-1)" d="M317 -12Q231 -12 168 23Q105 58 69.5 121Q34 184 34 269Q34 354 69.5 416.5Q105 479 168 514.5Q231 550 317 550Q391 550 450 523.5Q509 497 546 448.5Q583 400 590 332L414 324Q407 373 381 397.5Q355 422 317 422Q266 422 238.5 382Q211 342 211 269Q211 195 238.5 155Q266 115 317 115Q356 115 382.5 140Q409 165 414 218L590 212Q584 143 548 92.5Q512 42 453 15Q394 -12 317 -12Z"/>'
        '<path transform="translate(584.17,0) scale(1,-1)" d="M317 -12Q232 -12 168.5 23Q105 58 69.5 121Q34 184 34 269Q34 354 69.5 417Q105 480 168.5 515Q232 550 317 550Q402 550 465 515Q528 480 563.5 417Q599 354 599 269Q599 184 563.5 121Q528 58 465 23Q402 -12 317 -12ZM317 115Q367 115 394.5 155Q422 195 422 269Q422 342 394.5 382.5Q367 423 317 423Q266 423 238.5 382.5Q211 342 211 269Q211 195 238.5 155Q266 115 317 115Z"/>'
        '<path transform="translate(1171.13,0) scale(1,-1)" d="M208 0L208 411L34 411L34 538L554 538L554 411L380 411L380 0Z"/>'
        '<path transform="translate(1715.30,0) scale(1,-1)" d="M429 0L217 264L425 538L625 538L404 265L629 0ZM61 0L61 538L234 538L234 0Z"/>'
        '<path transform="translate(2309.47,0) scale(1,-1)" d="M226 -12Q142 -12 88 27Q34 66 34 135Q34 206 80 245Q126 284 214 302L381 336Q381 383 360.5 407.5Q340 432 302 432Q264 432 242.5 413.5Q221 395 215 361L43 367Q59 460 126 505Q193 550 302 550Q428 550 490.5 493Q553 436 553 323L553 153Q553 128 561.5 120Q570 112 585 112L598 112L598 0Q590 -3 572 -5Q554 -7 537 -7Q506 -7 477 3.5Q448 14 429 41.5Q410 69 410 121L423 108Q413 72 387.5 44.5Q362 17 322 2.5Q282 -12 226 -12ZM271 100Q303 100 328 113Q353 126 367 151Q381 176 381 213L381 235L277 211Q246 204 228.5 189.5Q211 175 211 151Q211 127 226 113.5Q241 100 271 100Z"/>'
        '<rect fill="#C6F135" x="3113.63" y="-160.00" width="160.00" height="160.00"/></g></svg>')
    return (
        '<section class="pb-band" aria-label="Наши проекты — партнёры экосистемы">'
        '<style>'
        '.pb-band{background:linear-gradient(135deg,#0d1117 0%,#131a24 55%,#0f1620 100%);'
        'color:#edeef2;padding:40px 16px 44px}'
        '.pb-inner{max-width:1080px;margin:0 auto}'
        '.pb-head{display:flex;flex-wrap:wrap;align-items:baseline;gap:8px 16px;margin:0 0 6px}'
        '.pb-title{margin:0;font-size:clamp(20px,3vw,28px);font-weight:800;letter-spacing:-.02em}'
        '.pb-sub{margin:0 0 22px;font-size:14px;line-height:1.5;color:rgba(237,238,242,.62);max-width:640px}'
        '.pb-feature{display:flex;align-items:center;gap:18px;flex-wrap:wrap;text-decoration:none;'
        'color:inherit;background:rgba(198,241,53,.07);border:1px solid rgba(198,241,53,.35);'
        'border-radius:18px;padding:18px 20px;margin:0 0 18px;transition:border-color .2s,background .2s,transform .2s}'
        '.pb-feature:hover{border-color:#c6f135;background:rgba(198,241,53,.11);transform:translateY(-1px)}'
        '.pb-logo{display:flex;align-items:center;justify-content:center;background:#0b0d12;'
        'border:1px solid #262a35;border-radius:14px;padding:12px 18px;flex:0 0 auto}'
        '.pb-logo svg{display:block;width:132px;height:auto}'
        '.pb-powered{display:block;font-size:11px;font-weight:700;letter-spacing:.14em;'
        'text-transform:uppercase;color:#c6f135;margin:0 0 4px}'
        '.pb-featname{display:block;font-size:17px;font-weight:800;margin:0 0 4px}'
        '.pb-featdesc{display:block;font-size:13px;line-height:1.5;color:rgba(237,238,242,.66);max-width:560px}'
        '.pb-grid{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));'
        'list-style:none;margin:0;padding:0}'
        '.pb-card{display:flex;flex-direction:column;gap:6px;text-decoration:none;color:inherit;'
        'background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.12);border-radius:16px;'
        'padding:14px 16px;transition:border-color .2s,background .2s,transform .2s}'
        '.pb-card:hover{border-color:rgba(198,241,53,.7);background:rgba(255,255,255,.08);transform:translateY(-2px)}'
        '.pb-cardname{display:flex;align-items:center;justify-content:space-between;gap:8px;'
        'font-size:15px;font-weight:700}'
        '.pb-cardname svg{flex:0 0 auto;opacity:.55}'
        '.pb-carddesc{font-size:12.5px;line-height:1.5;color:rgba(237,238,242,.62)}'
        '@media (max-width:560px){.pb-logo svg{width:104px}.pb-feature{padding:14px}}'
        '</style>'
        '<div class="pb-inner">'
        '<div class="pb-head"><h2 class="pb-title">Наши проекты</h2></div>'
        '<p class="pb-sub">Экосистема сервисов вокруг СОТКИ: считайте, проверяйте, сравнивайте '
        'и генерируйте документы — всё в одном месте, с одним балансом и без лишних регистраций.</p>'
        '<a class="pb-feature" href="https://sotka.ai/' + utm + '" rel="noopener">'
        '<span class="pb-logo">' + logo + '</span>'
        '<span><span class="pb-powered">Powered by</span>'
        '<span class="pb-featname">СОТКА — все нейросети в одном месте</span>'
        '<span class="pb-featdesc">Чат, видеостудия, картинки и код: 100+ моделей, честные цены '
        'до генерации и возврат, если не вышло. Экосистема проектов работает на этой платформе.'
        '</span></span></a>'
        '<ul class="pb-grid">' + cards + '</ul>'
        '</div></section>')


def _public_page(title: str, desc: str, body: str, url: str = "",
                 image: str = "") -> str:
    base = (getattr(config, "PUBLIC_BASE_URL", "") or "").rstrip("/")
    og_url = (base + url) if (base and url) else url
    og_img = image or ""
    return (
        "<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{html.escape(title)}</title>"
        f"<meta name=\"description\" content=\"{html.escape(desc)}\">"
        f"<meta property=\"og:title\" content=\"{html.escape(title)}\">"
        f"<meta property=\"og:description\" content=\"{html.escape(desc)}\">"
        + (f"<meta property=\"og:url\" content=\"{html.escape(og_url)}\">"
           if og_url else "")
        + "<meta property=\"og:type\" content=\"website\">"
        "<meta property=\"og:locale\" content=\"ru_RU\">"
        "<meta property=\"og:site_name\" content=\"Купи дешевле\">"
        + (f"<meta property=\"og:image\" content=\"{html.escape(og_img)}\">"
           f"<meta name=\"twitter:card\" content=\"summary_large_image\">"
           if og_img else "<meta name=\"twitter:card\" content=\"summary\">")
        + (f"<link rel=\"canonical\" href=\"{html.escape(og_url)}\">"
           if og_url else "")
        + "<style>" + _PUBLIC_CSS + "</style></head><body>"
        + body + _public_band() + "</body></html>"
    )


def _bot_deep_link(payload: str) -> str:
    u = str(getattr(config, "BOT_USERNAME", "") or "").strip().lstrip("@")
    return f"https://t.me/{u}?start={payload}" if u else ""


def _price(u) -> str:
    try:
        return f"{int(u or 0) / 100:,.0f}".replace(",", " ") + " ₽"
    except (TypeError, ValueError):
        return "—"


def _channel_link() -> str:
    ch = str(getattr(config, "TG_CHANNEL_ID", "") or "").strip()
    if ch.startswith("@") and len(ch) > 1:
        return "https://t.me/" + ch[1:]
    return "https://t.me/kupl_deshevo"


def _bot_username() -> str:
    return str(getattr(config, "BOT_USERNAME", "") or "").strip().lstrip("@") \
        or "kupl_deshevo_bot"


async def page_about(request: web.Request) -> web.Response:
    """Публичный лендинг (SEO/органика), ведёт в бота start=seo_landing."""
    link = _bot_deep_link("seo_landing")
    ch = _channel_link()
    inline = "@" + _bot_username()
    btn = (f'<a class="btn" href="{html.escape(link)}">Открыть бота в '
           'Telegram</a>' if link else "")
    body = (
        '<div class="hero">'
        '<h1>Купи дешевле — сравнение цен на WB, Ozon, Яндекс Маркете '
        'и Авито</h1>'
        '<p class="lead">Пришлите боту ссылку на товар, артикул или '
        'название — он найдёт похожие предложения на четырёх площадках, '
        'покажет цены, рейтинги и подозрительные варианты.</p>'
        '<div class="badges"><span class="badge">Wildberries</span>'
        '<span class="badge">Ozon</span><span class="badge">Яндекс Маркет'
        '</span><span class="badge">Авито</span>'
        '<span class="badge">Бесплатно в Telegram</span></div>'
        + btn
        + f'<a class="btn2" href="{html.escape(ch)}" target="_blank" rel="noopener">Канал с находками</a>'
        '<a class="btn2" href="/top">Смотреть подборки</a>'
        '<p class="mut">Без установки приложений. Сравнение цен — бесплатно.'
        '</p></div>'
        '<h2>Как это работает</h2><div class="grid">'
        '<div class="card"><h3>1. Откройте бота</h3><p>Нажмите «Открыть '
        'бота в Telegram» и отправьте /start — отдельная регистрация не '
        'нужна.</p></div>'
        '<div class="card"><h3>2. Пришлите товар</h3><p>Вставьте ссылку на '
        'карточку Wildberries, Ozon, Яндекс Маркета или Авито либо напишите '
        'название или артикул.</p></div>'
        '<div class="card"><h3>3. Получите сравнение</h3><p>Бот покажет '
        'предложения с ценами, рейтингами и переходами к товару и подскажет, '
        'какие варианты стоит проверить внимательнее.</p></div></div>'
        '<h2>Что умеет</h2><div class="grid">'
        '<div class="card"><h3>Сравнение четырёх площадок</h3><p>'
        'Wildberries, Ozon, Яндекс Маркет и Авито — в одном ответе. Поиск по '
        'ссылке, артикулу или названию.</p></div>'
        '<div class="card"><h3>Цены, рейтинги и предупреждения</h3><p>'
        'Показываем цену, рейтинг и отзывы, а также подозрительные '
        'предложения, которые стоит проверить.</p></div>'
        '<div class="card"><h3>Слежение за ценой</h3><p>Подпишитесь на товар '
        'и укажите целевую цену — бот пришлёт уведомление, когда цена '
        'снизится.</p></div>'
        f'<div class="card"><h3>Inline-режим в Telegram</h3><p>Наберите '
        f'<b>{html.escape(inline)}</b> и название товара в любом чате — бот '
        'предложит сравнение, не выходя из переписки.</p></div>'
        '<div class="card"><h3>Подборки находок</h3><p>Публичные подборки и '
        'сравнения из реальных запросов: <a href="/top">смотреть подборки'
        '</a>.</p></div>'
        f'<div class="card"><h3>Канал с находками</h3><p>Новые находки и '
        f'снижения цен публикуем в <a href="{html.escape(ch)}" '
        'target="_blank" rel="noopener">Telegram-канале</a>.</p>'
        f'<a class="btn2" href="{html.escape(ch)}" target="_blank" '
        'rel="noopener">Подписаться на канал</a></div></div>'
        '<h2>Тарифы</h2>'
        '<p class="mut">Сравнение цен — бесплатно. Оплата нужна только для '
        'дополнительных слотов отслеживания.</p><div class="grid">'
        '<div class="card"><h3>Бесплатно</h3><p><b>1 товар</b> на '
        'отслеживании цены. Сравнивать цены можно бесплатно.</p></div>'
        f'<div class="card"><h3>Pro5 — {int(getattr(config, "TARIFF_PRO5_PRICE_K", 9900)) // 100} ₽ / '
        f'{int(getattr(config, "TARIFF_DAYS", 30))} дней</h3><p><b>5 слотов</b> '
        'отслеживания цены.</p></div>'
        f'<div class="card"><h3>Безлимит — {int(getattr(config, "TARIFF_UNLIM_PRICE_K", 29900)) // 100} ₽ / '
        f'{int(getattr(config, "TARIFF_DAYS", 30))} дней</h3><p><b>Без '
        'ограничений</b> по числу слотов отслеживания.</p></div></div>'
        '<p>Оплатить можно прямо в Telegram: звёздами Telegram, через СБП '
        'или картой. Пригласите друга — после его первого сравнения вы '
        'получите +1 слот отслеживания.</p>'
        '<h2>Частые вопросы</h2>'
        '<details><summary>Это бесплатно?</summary><p>Сравнивать цены и '
        'смотреть подборки — бесплатно. Бесплатный тариф включает 1 товар на '
        'отслеживании цены; при желании можно подключить Pro5 или '
        'безлимит.</p></details>'
        '<details><summary>На каких площадках ищет бот?</summary><p>'
        'Wildberries, Ozon, Яндекс Маркет и Авито. Наличие товара и цены '
        'зависят от площадки и продавца.</p></details>'
        '<details><summary>Бот находит точно тот же товар?</summary><p>Бот '
        'подбирает похожие предложения по названию, модели и характеристикам '
        'и показывает рейтинг. Перед покупкой проверьте карточку продавца и '
        'комплектацию.</p></details>'
        '<details><summary>Как следить за снижением цены?</summary><p>'
        'Добавьте товар в отслеживание и задайте целевую цену или порог '
        'снижения — бот пришлёт уведомление, когда цена опустится до нужного '
        'уровня.</p></details>'
        '<details><summary>Нужно ли что-то устанавливать?</summary><p>Нет. '
        'Всё работает в Telegram: откройте бота и пришлите ссылку или '
        'название товара.</p></details>'
        '<div class="cta"><h2>Найдите, где тот же товар дешевле</h2>'
        '<p>Отправьте боту ссылку или название товара — сравнение займёт '
        'меньше минуты.</p>' + btn + '</div>'
        '<div class="footer"><p>© 2026 «Купи дешевле». Сервис сравнивает '
        'предложения и не является продавцом: цены, наличие и условия '
        'покупки определяются на площадках.</p>'
        '<p>ИП Береговский Андрей Вадимович · ИНН 774315123141 · '
        '<a href="/privacy">Политика конфиденциальности</a> · '
        '<a href="/top">Подборки</a> · '
        f'<a href="{html.escape(ch)}">Канал</a> · '
        '<a href="/rss.xml">RSS</a></p></div>'
    )
    title = "Купи дешевле — сравнение цен на WB, Ozon, Авито и Яндекс Маркете"
    desc = ("Бот «Купи дешевле» в Telegram: сравнивает цены на Wildberries, "
            "Ozon, Яндекс Маркете и Авито, следит за снижением цены.")
    return web.Response(text=_public_page(title, desc, body, "/about"),
                        content_type="text/html")


async def page_privacy(request: web.Request) -> web.Response:
    """Политика конфиденциальности (152-ФЗ, рекламные площадки)."""
    body = (
        '<h1>Политика конфиденциальности и обработки персональных '
        'данных</h1>'
        '<p class="mut">Редакция от 23.12.2026. Действует в отношении '
        'Telegram-бота @kupl_deshevo_bot, сайта https://kupdeshevo.ru и '
        'публичных страниц сервиса «Купи дешевле».</p>'
        '<h2>1. Оператор</h2><p>Оператор персональных данных — '
        'ИП Береговский Андрей Вадимович, ИНН 774315123141, '
        'ОГРНИП 326774600897940, адрес: 125130, г. Москва, '
        'ул. Нарвская, д. 1А, корп. 4, кв. 273. Обработка персональных '
        'данных уведомлена в Роскомнадзоре: рег. № 77-26-584806 '
        '(регистрация 01.12.2026). Контакт по вопросам персональных данных: '
        'shoreslvr@gmail.com.</p>'
        '<h2>2. Какие данные обрабатываются</h2><ul>'
        '<li>данные профиля Telegram, которые мессенджер передаёт боту: '
        'идентификатор пользователя, имя, имя пользователя (username), язык '
        'интерфейса;</li>'
        '<li>сообщения и материалы, которые вы отправляете боту: ссылки на '
        'товары, названия, артикулы, текст запросов, а также иные сведения, '
        'которыми вы делитесь по своей инициативе;</li>'
        '<li>сведения о работе сервиса: история запросов и сравнений, товары '
        'и параметры отслеживания цены, отзывы и оценки, факт оформления и '
        'оплаты тарифа (без данных банковской карты), события и клики по '
        'кнопкам;</li>'
        '<li>технические данные при посещении сайта: IP-адрес, cookie, '
        'сведения о браузере и устройстве, дата и время обращения, '
        'просмотренные страницы и журналы сервера.</li></ul>'
        '<p>Специальные категории персональных данных и биометрические '
        'данные не обрабатываются. Платёжные данные банковских карт '
        'обрабатываются банком и платёжным сервисом и Оператору не '
        'передаются.</p>'
        '<h2>3. Цели обработки</h2><ul>'
        '<li>предоставление сервиса: сравнение цен, подборки, отслеживание '
        'снижения цены и уведомления, публичные сравнения;</li>'
        '<li>обратная связь и поддержка, рассмотрение обращений;</li>'
        '<li>улучшение качества, статистика и аналитика обезличенной '
        'информации;</li>'
        '<li>исполнение требований законодательства РФ.</li></ul>'
        '<h2>4. Правовые основания</h2><p>Обработка осуществляется на '
        'основании согласия пользователя (ст. 6 Федерального закона от '
        '27.07.2006 № 152-ФЗ), исполнения договора (оферты) на использование '
        'сервиса, а также в случаях, предусмотренных законом.</p>'
        '<h2>5. Порядок и сроки</h2><p>Обработка ведётся с использованием '
        'средств автоматизации: сбор, запись, систематизация, накопление, '
        'хранение, уточнение, извлечение, использование, передача '
        '(предоставление, доступ), обезличивание, блокирование, удаление и '
        'уничтожение. Данные хранятся на серверах на территории Российской '
        'Федерации. Срок хранения — до достижения целей обработки, отзыва '
        'согласия или удаления данных, если иной срок не установлен законом; '
        'технические журналы и события хранятся ограниченное время (как '
        'правило, до 90 дней).</p>'
        '<h2>6. Передача данных</h2><p>Оператор не продаёт персональные '
        'данные. Данные могут передаваться для обеспечения работы сервиса: '
        'Telegram (мессенджер), торговым площадкам Wildberries, Ozon, '
        'Яндекс Маркет, Авито и партнёрским сервисам (для получения '
        'информации о товарах и формирования ссылок), банкам и платёжным '
        'сервисам (при оплате тарифов), хостинг-провайдерам. Передача '
        'госорганам — только в случаях, предусмотренных законом. Для '
        'выполнения запроса бот обращается к площадкам; персональные данные '
        'пользователя при этом не передаются, кроме технически '
        'необходимых.</p>'
        '<h2>7. Cookie и сайт</h2><p>Публичные страницы сайта доступны без '
        'регистрации. Cookie используются для работы служебной панели '
        'администратора и технических функций сайта; вы можете ограничить '
        'cookie в настройках браузера. Журналы сервера обрабатываются для '
        'обеспечения безопасности и статистики.</p>'
        '<h2>8. Права пользователя</h2><p>Вы вправе получить сведения об '
        'обработке ваших данных, потребовать их уточнения, блокирования или '
        'уничтожения, отозвать согласие, а также обжаловать действия '
        'Оператора в Роскомнадзоре или суде. Для обращения направьте запрос '
        'на shoreslvr@gmail.com; укажите ваш Telegram user id или иные '
        'сведения, позволяющие идентифицировать вас. Ответ направляется в '
        'сроки, установленные законом.</p>'
        '<h2>9. Удаление и отзыв согласия</h2><p>Для удаления данных или '
        'отзыва согласия направьте запрос на shoreslvr@gmail.com. После '
        'обработки запроса использование сервиса может стать недоступно '
        '(сравнение и отслеживание цен требуют сохранения идентификатора '
        'пользователя).</p>'
        '<h2>10. Защита и изменения</h2><p>Оператор принимает необходимые '
        'правовые, организационные и технические меры для защиты данных от '
        'неправомерного доступа, изменения, раскрытия и уничтожения. '
        'Политика может обновляться; новая редакция публикуется на этой '
        'странице с указанием даты.</p>'
        '<p><a href="/">← На главную</a></p>'
    )
    title = "Политика конфиденциальности — Купи дешевле"
    desc = ("Политика конфиденциальности и обработки персональных данных "
            "сервиса «Купи дешевле» (ИП Береговский А. В.).")
    return web.Response(text=_public_page(title, desc, body, "/privacy"),
                        content_type="text/html")


async def page_top(request: web.Request) -> web.Response:
    """SEO-страницы /top и /top?q=<запрос> из реальных поисков."""
    q = (request.query.get("q") or "").strip()
    if q:
        data = None
        try:
            data = content_gen.top_products(q, days=90, limit=30)
        except Exception:  # noqa: BLE001
            data = None
        if not data or not data.get("items"):
            body = ("<h1>Сравнение цен: " + html.escape(q) + "</h1>"
                    "<div class=\"card\"><p class=\"mut\">По этому запросу "
                    "пока нет сохранённых результатов. Запустите поиск в "
                    "боте — страница наполнится автоматически.</p>"
                    + (f"<a class=\"btn\" href=\"{html.escape(_bot_deep_link('seo_top'))}\">"
                       "Открыть бота</a>" if _bot_deep_link("seo_top") else "")
                    + "</div><p><a href=\"/top\">← Все категории</a></p>")
            title = f"Сравнение цен: {q[:80]}"
            return web.Response(text=_public_page(
                title, "Сравнение цен на " + q[:120] + " — Купи дешевле",
                body, "/top?q=" + urllib.parse.quote(q)),
                content_type="text/html", status=200)
        import hashlib  # noqa: PLC0415
        h = hashlib.md5(" ".join(q.lower().split()).encode("utf-8")).hexdigest()[:8]
        link = _bot_deep_link("seo_top_" + h)
        rows = []
        for it in data["items"]:
            extra = []
            if it.get("rating"):
                extra.append("★ " + str(it["rating"]).replace(".0", ",0"))
            if it.get("feedbacks"):
                extra.append(str(it["feedbacks"]) + " отз.")
            if it.get("discount_pct"):
                extra.append("−" + str(it["discount_pct"]) + "%")
            rows.append(
                f"<tr><td><a rel=\"nofollow\" href=\"{html.escape(it['url'])}\" "
                f"target=\"_blank\">{html.escape(it['name'][:100])}</a>"
                + (f"<div class=\"mut\">{html.escape(', '.join(extra))}</div>"
                   if extra else "")
                + f"</td><td class=\"price\">{_price(it['price_u'])}</td></tr>")
        body = (
            f"<h1>«{html.escape(str(data.get('query') or q))}» — цены и "
            "находки</h1>"
            "<div class=\"card\"><p class=\"mut\">Реальная выдача "
            "Wildberries; проверьте цену на Ozon, Яндекс Маркете и Авито "
            "в боте.</p><table><tr><th>Товар</th><th>Цена</th></tr>"
            + "".join(rows) + "</table>"
            + (f"<a class=\"btn\" href=\"{html.escape(link)}\">Сравнить цены "
               "в боте</a>" if link else "")
            + "</div><p><a href=\"/top\">← Все категории</a></p>")
        title = f"«{data.get('query') or q}» — сравнение цен | Купи дешевле"
        return web.Response(text=_public_page(
            title, f"Находки и цены по запросу «{q[:100]}»",
            body, "/top?q=" + urllib.parse.quote(q)),
            content_type="text/html", headers={"Cache-Control": "public, max-age=600"})
    try:
        cats = content_gen.top_categories(60, 100)
    except Exception:  # noqa: BLE001
        cats = []
    lis = "".join(
        "<li><a href=\"/top?q=" + urllib.parse.quote(c["key"]) + "\">"
        + html.escape(str(c["query"])) + "</a>"
        + (f" <span class=\"mut\">— {_price(c['min_u'])}"
           + (f" … {_price(c['max_u'])}" if c.get("max_u") else "") + "</span>"
           if c.get("min_u") else "")
        + "</li>" for c in cats)
    body = (
        "<h1>Подборки и цены по категориям</h1>"
        "<div class=\"card\"><p>Страницы наполняются из реальных поисков "
        "бота «Купи дешевле».</p>"
        + (f"<ul>{lis}</ul>" if lis else
           "<p class=\"mut\">Пока нет данных — запустите поиск в боте.</p>")
        + (f"<a class=\"btn\" href=\"{html.escape(_bot_deep_link('seo_top'))}\">"
           "Проверить свою покупку</a>" if _bot_deep_link("seo_top") else "")
        + "</div>")
    return web.Response(text=_public_page(
        "Купи дешевле — подборки и сравнение цен", "Цены и находки по категориям",
        body, "/top"), content_type="text/html")


async def page_post(request: web.Request) -> web.Response:
    """Публичная страница поста из content_posts (для RSS/Дзена/OG)."""
    try:
        pid = int(request.match_info.get("pid", "0"))
    except (TypeError, ValueError):
        pid = 0
    rec = store.content_post_get(pid) if pid else None
    if not rec or rec.get("status") != "published":
        # черновики/ошибки/удалённые не публикуем (утечка в SEO/OG)
        return web.Response(text=_public_page(
            "Пост не найден", "Пост не найден",
            "<h1>Пост не найден</h1><p><a href=\"/top\">К подборкам</a></p>"),
            content_type="text/html", status=404)
    link = _bot_deep_link(f"seo_post_{rec['id']}")
    img_url = f"/post/{rec['id']}/image.jpg"
    og_img = content_gen.public_post_image_url(rec["id"])
    body = (
        f"<h1>{html.escape(rec.get('title') or 'Подборка')}</h1>"
        f"<img src=\"{img_url}\" alt=\"{html.escape(rec.get('title') or 'Подборка')}\" "
        "style=\"width:100%;max-width:720px;border-radius:14px;display:block;margin:0 0 12px\">"
        "<div class=\"card\">" + (rec.get("text") or "") + "</div>"
        + (f"<a class=\"btn\" href=\"{html.escape(link)}\">Открыть бота</a>"
           if link else "")
        + "<p><a href=\"/top\">← Все подборки</a></p>")
    return web.Response(text=_public_page(
        rec.get("title") or "Купи дешевле", "Подборка из бота «Купи дешевле»",
        body, f"/post/{rec['id']}", image=og_img), content_type="text/html",
        headers={"Cache-Control": "public, max-age=600"})


async def page_post_image(request: web.Request) -> web.Response:
    """Карточка поста: JPEG для Instagram media_url, PNG для OG/превью.

    Опубликованные посты доступны всем; черновик — только по подписи ?t=
    (её подставляет publish_instagram, пока статус ещё draft).
    """
    import hmac as _hmac
    try:
        pid = int(request.match_info.get("pid", "0"))
    except (TypeError, ValueError):
        pid = 0
    rec = store.content_post_get(pid) if pid else None
    if not rec:
        return web.Response(status=404, text="not found")
    if rec.get("status") != "published":
        tok = str(request.query.get("t", "") or "")
        want = content_gen.post_image_token(pid)
        if not tok or not _hmac.compare_digest(tok, want):
            return web.Response(status=404, text="not found")
    is_jpg = request.path.lower().endswith((".jpg", ".jpeg"))
    try:
        # Волна A (H3): sync PIL-рендер вне event loop.
        body = await asyncio.to_thread(
            content_gen.render_post_image, rec, "JPEG" if is_jpg else "PNG")
    except Exception as e:  # noqa: BLE001
        log.warning("post image %s: %s", pid, e)
        return web.Response(status=503, text="image unavailable")
    return web.Response(body=body,
                        content_type="image/jpeg" if is_jpg else "image/png",
                        headers={"Cache-Control": "public, max-age=600"})


async def page_rss(request: web.Request) -> web.Response:
    try:
        xml = content_gen.build_rss()
    except Exception as e:  # noqa: BLE001
        log.warning("rss: %s", e)
        xml = content_gen.build_rss.__doc__ and ""
    return web.Response(text=xml or "<?xml version=\"1.0\"?><rss version=\"2.0\"><channel/></rss>",
                        content_type="application/rss+xml",
                        charset="utf-8",
                        headers={"Cache-Control": "public, max-age=300"})


async def page_sitemap(request: web.Request) -> web.Response:
    try:
        xml = content_gen.build_sitemap()
    except Exception as e:  # noqa: BLE001
        log.warning("sitemap: %s", e)
        xml = ""
    return web.Response(text=xml or
                        "<?xml version=\"1.0\"?><urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\"/>",
                        content_type="application/xml", charset="utf-8")


async def page_robots(request: web.Request) -> web.Response:
    base = (getattr(config, "PUBLIC_BASE_URL", "") or "").rstrip("/")
    txt = ("User-agent: *\nAllow: /about\nAllow: /privacy\nAllow: /top\n"
           "Allow: /post/\nAllow: /p/\nDisallow: /api/\nDisallow: /login\n")
    if base:
        txt += "Sitemap: " + base + "/sitemap.xml\n"
    return web.Response(text=txt, content_type="text/plain", charset="utf-8")


async def api_growth(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    try:
        days = int(request.query.get("days", "30"))
    except ValueError:
        days = 30
    try:
        days = max(1, min(365, days))
        ov = store.growth_overview(days)
        posts = store.content_post_list(30)
        try:
            dmap = store.content_delivery_map([p["id"] for p in posts])
        except Exception:  # noqa: BLE001
            dmap = {}
        for p in posts:
            p["deliveries"] = dmap.get(int(p["id"]), [])
        counts = {"draft": 0, "published": 0, "error": 0}
        for p in store.content_post_list(500):
            st = str(p.get("status") or "draft")
            counts[st] = counts.get(st, 0) + 1
        return _json({
            "ok": True,
            "days": days,
            "overview": ov,
            "settings": growth.settings_snapshot(),
            "content": counts,
            "feedback": store.feedback_list_ext(days, limit=100),
            "clusters": store.feedback_cluster_list(100),
            "tasks": store.feedback_task_list(100),
            "posts": posts,
            "experiments": store.experiments_list(),
        })
    except Exception as e:  # noqa: BLE001
        log.exception("api_growth")
        return _json({"ok": False, "error": type(e).__name__}, 500)


_CAMP_CODE_RE = __import__("re").compile(r"^[A-Za-z0-9_.:\-]{1,64}$")


async def api_growth_campaign(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _json({"ok": False, "error": "неверный JSON"}, 400)
    body = body or {}
    code = str(body.get("code") or "").strip()
    if not _CAMP_CODE_RE.match(code):
        return _json({"ok": False,
                      "error": "код: 1–64 символа A-Za-z0-9_.:-"}, 400)
    kind = str(body.get("kind") or "ad").strip().lower()
    if kind not in ("ad", "ch", "seo", "dir", "partner", "other"):
        return _json({"ok": False, "error": "неизвестный тип кампании"}, 400)
    status = str(body.get("status") or "active").strip().lower()
    if status not in ("active", "paused", "archived"):
        return _json({"ok": False, "error": "статус active/paused/archived"}, 400)
    try:
        cost_u = max(0, int(body.get("cost_u") or 0))
        budget_u = max(0, int(body.get("budget_u") or 0))
    except (TypeError, ValueError):
        return _json({"ok": False, "error": "расход/лимит — число"}, 400)
    rec = store.campaign_upsert(
        code, name=str(body.get("name") or "").strip(),
        kind=kind, channel=str(body.get("channel") or "").strip(),
        cost_u=cost_u, budget_u=budget_u, status=status,
        note=str(body.get("note") or "").strip())
    return _json({"ok": True, "campaign": rec,
                  "budget": growth.budget_status()})


_FB_STATUSES = ("awaiting", "new", "triaged", "accepted", "fixed",
                "rejected", "backlog")


async def api_growth_feedback(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    try:
        fid = int(request.match_info.get("fid", "0"))
    except ValueError:
        return _json({"ok": False, "error": "неверный id"}, 400)
    if not store.feedback_get_ext(fid):
        return _json({"ok": False, "error": "отзыв не найден"}, 404)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _json({"ok": False, "error": "неверный JSON"}, 400)
    body = body or {}
    fields: dict = {}
    if "status" in body:
        st = str(body.get("status") or "").strip().lower()
        if st not in _FB_STATUSES:
            return _json({"ok": False, "error": "недопустимый статус"}, 400)
        fields["status"] = st
    if "priority" in body:
        try:
            fields["priority"] = max(0, min(3, int(body.get("priority"))))
        except (TypeError, ValueError):
            return _json({"ok": False, "error": "приоритет 0–3"}, 400)
    if "fixed_commit" in body:
        fields["fixed_commit"] = str(body.get("fixed_commit") or "")[:80]
    if not fields:
        return _json({"ok": False, "error": "нет полей"}, 400)
    store.feedback_update(fid, **fields)
    return _json({"ok": True, "feedback": store.feedback_get_ext(fid)})


_TASK_STATUSES = ("new", "in_progress", "deploy_ready", "deployed", "done",
                  "rejected", "backlog")


async def api_growth_task(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    try:
        tid = int(request.match_info.get("tid", "0"))
    except ValueError:
        return _json({"ok": False, "error": "неверный id"}, 400)
    if not store.feedback_task_get(tid):
        return _json({"ok": False, "error": "задача не найдена"}, 404)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _json({"ok": False, "error": "неверный JSON"}, 400)
    body = body or {}
    fields: dict = {}
    if "status" in body:
        st = str(body.get("status") or "").strip().lower()
        if st not in _TASK_STATUSES:
            return _json({"ok": False, "error": "недопустимый статус"}, 400)
        fields["status"] = st
    if "note" in body:
        fields["note"] = str(body.get("note") or "")[:2000]
    if "commit_hash" in body:
        fields["commit_hash"] = str(body.get("commit_hash") or "")[:80]
    if not fields:
        return _json({"ok": False, "error": "нет полей"}, 400)
    store.feedback_task_update(tid, **fields)
    return _json({"ok": True, "task": store.feedback_task_get(tid)})


async def api_growth_settings(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _json({"ok": False, "error": "неверный JSON"}, 400)
    body = body or {}
    bools = ("growth.report_enabled", "feedback.triage_enabled",
             "feedback.triage_llm", "feedback.survey_enabled",
             "content.enabled", "content.instagram_enabled",
             "content.vk_enabled", "ads.enabled")
    hours = ("growth.report_hour", "admin.digest_hour")
    ints = ("growth.monthly_cap_u",)
    for k in bools:
        if k in body:
            store.setting_set(k, bool(body[k]))
    for k in hours:
        if k in body:
            try:
                v = max(0, min(23, int(body[k])))
            except (TypeError, ValueError):
                return _json({"ok": False, "error": k + ": 0–23"}, 400)
            store.setting_set(k, v)
    for k in ints:
        if k in body:
            try:
                v = max(0, int(body[k]))
            except (TypeError, ValueError):
                return _json({"ok": False, "error": k + ": число >= 0"}, 400)
            store.setting_set(k, v)
    if "growth.cac_max_rub" in body:
        try:
            v = max(0.0, float(body["growth.cac_max_rub"]))
        except (TypeError, ValueError):
            return _json({"ok": False, "error": "CAC: число"}, 400)
        store.setting_set("growth.cac_max_rub", v)
    if "content.channel_id" in body:
        ch = str(body.get("content.channel_id") or "").strip()[:80]
        store.setting_set("content.channel_id", ch)
    if "content.instagram_user_id" in body:
        v = str(body.get("content.instagram_user_id") or "").strip()[:80]
        store.setting_set("content.instagram_user_id", v)
    if "content.instagram_handle" in body:
        v = str(body.get("content.instagram_handle") or "").strip()[:80]
        store.setting_set("content.instagram_handle", v)
    if "content.instagram_token" in body:
        tok = str(body.get("content.instagram_token") or "").strip()
        if tok:
            store.setting_set("content.instagram_token", tok[:500])
    if body.get("content.instagram_clear_token"):
        store.setting_set("content.instagram_token", "")
    if "content.vk_group_id" in body:
        v = str(body.get("content.vk_group_id") or "").strip()[:40]
        store.setting_set("content.vk_group_id", v)
    if "content.vk_token" in body:
        tok = str(body.get("content.vk_token") or "").strip()
        if tok:
            store.setting_set("content.vk_token", tok[:500])
    if body.get("content.vk_clear_token"):
        store.setting_set("content.vk_token", "")
    if "content.hours" in body:
        raw = body.get("content.hours")
        if isinstance(raw, str):
            raw = raw.replace(";", ",").split(",")
        if not isinstance(raw, (list, tuple)):
            return _json({"ok": False, "error": "content.hours: список часов"}, 400)
        vals = []
        for it in raw:
            try:
                h = int(it)
            except (TypeError, ValueError):
                continue
            if 0 <= h <= 23 and h not in vals:
                vals.append(h)
        if not vals:
            return _json({"ok": False, "error": "content.hours: 0–23"}, 400)
        store.setting_set("content.hours", sorted(vals))
    if "content.seed_queries" in body:
        raw = body.get("content.seed_queries")
        if isinstance(raw, (list, tuple)):
            raw = "\n".join(str(x) for x in raw)
        text = str(raw or "")
        store.setting_set("content.seed_queries", text[:4000])
    return _json({"ok": True, "settings": growth.settings_snapshot()})


async def api_growth_content_generate(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    post = content_gen.generate_post()
    if not post:
        return _json({"ok": False,
                      "error": "нет новых данных для поста"}, 400)
    return _json({"ok": True, "post": post})


async def api_growth_content_publish(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    pid = (body or {}).get("id")
    try:
        pid = int(pid) if pid else None
    except (TypeError, ValueError):
        pid = None
    res = await content_gen.publish_post(_BOT, pid)
    return _json(res, 200 if res.get("ok") else 400)


async def api_growth_report_send(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    if _BOT is None:
        return _json({"ok": False, "error": "бот недоступен"}, 400)
    sent = await growth.send_admin_text(_BOT, growth.daily_report_text(1))
    return _json({"ok": True, "sent": sent})


async def api_growth_triage_run(request: web.Request) -> web.Response:
    if not _authed(request):
        return _unauth(request)
    try:
        res = await growth.triage_pending(_BOT, limit=50)
    except Exception as e:  # noqa: BLE001
        log.exception("triage run")
        return _json({"ok": False, "error": type(e).__name__}, 500)
    return _json({"ok": True, "result": res})


async def _on_startup(app: web.Application) -> None:
    store.init_db()
    ensure_password()
    rtsettings.apply_overrides()


def make_app() -> web.Application:
    app = web.Application(client_max_size=256 * 1024)
    app.on_startup.append(_on_startup)
    app.router.add_get("/health", health)
    app.router.add_get("/p/{token}", page_share)
    app.router.add_get("/about", page_about)
    app.router.add_get("/privacy", page_privacy)
    app.router.add_get("/top", page_top)
    app.router.add_get("/post/{pid}", page_post)
    app.router.add_get("/post/{pid}/image.jpg", page_post_image)
    app.router.add_get("/post/{pid}/image.png", page_post_image)
    app.router.add_get("/rss.xml", page_rss)
    app.router.add_get("/sitemap.xml", page_sitemap)
    app.router.add_get("/robots.txt", page_robots)
    app.router.add_get("/favicon.ico", favicon_ico)
    app.router.add_get("/favicon.svg", favicon_svg)
    app.router.add_get("/favicon-32.png", favicon_png)
    app.router.add_get("/apple-touch-icon.png", apple_icon)
    app.router.add_route("*", "/login", page_login)
    app.router.add_get("/logout", page_logout)
    app.router.add_get("/", _page_handler(_DASH_BODY, _DASH_JS,
                                          "analytics", "Аналитика"))
    app.router.add_get("/analytics", _page_handler(_DASH_BODY, _DASH_JS,
                                                   "analytics", "Аналитика"))
    app.router.add_get("/growth", _page_handler(_GROWTH_BODY, _GROWTH_JS,
                                                "growth",
                                                "Продвижение"))
    app.router.add_get("/quality", _page_handler(_QUALITY_BODY, _QUALITY_JS,
                                                 "quality",
                                                 "Качество и скорость"))
    app.router.add_get("/providers", _page_handler(_PROV_BODY, _PROV_JS,
                                                   "providers",
                                                   "Провайдеры и очередь"))
    app.router.add_get("/settings", _page_handler(_SET_BODY, _SET_JS,
                                                  "settings", "Настройки"))
    app.router.add_get("/api/overview", api_overview)
    app.router.add_get("/api/providers", api_providers)
    app.router.add_get("/api/providers/status", api_provider_status)
    app.router.add_post("/api/providers", api_provider_add)
    app.router.add_post("/api/providers/{name}", api_provider_update)
    app.router.add_delete("/api/providers/{name}", api_provider_delete)
    app.router.add_post("/api/providers/{name}/reset", api_provider_reset)
    app.router.add_post("/api/queue", api_queue)
    app.router.add_post("/api/queue/reset", api_queue_reset)
    app.router.add_post("/api/settings", api_settings)
    app.router.add_get("/api/quality", api_quality)
    app.router.add_post("/api/quality/match_golden/run",
                        api_quality_golden_run)
    app.router.add_post("/api/password", api_password)
    app.router.add_get("/api/growth", api_growth)
    app.router.add_post("/api/growth/campaigns", api_growth_campaign)
    app.router.add_post("/api/growth/feedback/{fid}", api_growth_feedback)
    app.router.add_post("/api/growth/tasks/{tid}", api_growth_task)
    app.router.add_post("/api/growth/settings", api_growth_settings)
    app.router.add_post("/api/growth/content/generate",
                        api_growth_content_generate)
    app.router.add_post("/api/growth/content/publish",
                        api_growth_content_publish)
    app.router.add_post("/api/growth/report/send", api_growth_report_send)
    app.router.add_post("/api/growth/triage/run", api_growth_triage_run)
    return app


async def start(host: str | None = None, port: int | None = None, bot=None):
    """Запустить сервер фоновой задачей. Возвращает AppRunner."""
    global _BOT
    if bot is not None:
        _BOT = bot
    host = host or config.WEBADMIN_HOST
    port = int(port or config.WEBADMIN_PORT)
    runner = web.AppRunner(make_app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    try:
        await site.start()
    except Exception as e:  # noqa: BLE001
        log.warning("webadmin: не удалось занять %s:%s (%s) — панель выключена",
                    host, port, e)
        await runner.cleanup()
        return None
    log.info("webadmin: панель на http://%s:%s", host, port)
    return runner


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    web.run_app(make_app(), host=config.WEBADMIN_HOST,
                port=config.WEBADMIN_PORT)

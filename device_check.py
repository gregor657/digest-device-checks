"""Локальная автопроверка открытия выпуска «Горизонт» на профилях устройств (бесплатный контур на Playwright).

Основной режим (Playwright — Chromium + WebKit + Firefox):
    python device_check.py --issue "<папка выпуска>"
    python device_check.py --url "https://nauka-digest.website.yandexcloud.net/preview/2026-12-03/"
    python device_check.py --issue "<папка выпуска>" --browsers chromium,webkit,firefox

Установка Playwright (один раз на машине разработчика или в GitHub Actions):
    pip install playwright
    python -m playwright install chromium webkit firefox

Дополнительные режимы:
    --chrome-fallback   если Playwright ещё не установлен, прогнать проверки Chromium через локальный Chrome/Edge (CDP)
    --browserstack      необязательный прогон через BrowserStack (без переменных BROWSERSTACK_USERNAME /
                        BROWSERSTACK_ACCESS_KEY аккуратно пропускается без ошибки)
"""
import argparse
import base64
import functools
import gzip
import hashlib
import http.server
import json
import os
import pathlib
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

for _st in (sys.stdout, sys.stderr):
    try:
        _st.reconfigure(encoding="utf-8")
    except Exception:
        pass

PROFILES = [
    {"id": "iphone_se", "name": "iPhone SE", "w": 375, "h": 667, "scale": 2, "mobile": True, "touch": True, "expect": "mobile",
     "ua": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"},
    {"id": "iphone_14", "name": "iPhone 14", "w": 390, "h": 844, "scale": 3, "mobile": True, "touch": True, "expect": "mobile",
     "ua": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"},
    {"id": "iphone_16_pm", "name": "iPhone 16/17 Pro Max", "w": 440, "h": 956, "scale": 3, "mobile": True, "touch": True, "expect": "mobile",
     "ua": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_3 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.3 Mobile/15E148 Safari/604.1"},
    {"id": "galaxy_s", "name": "Galaxy (360×800)", "w": 360, "h": 800, "scale": 3, "mobile": True, "touch": True, "expect": "mobile",
     "ua": "Mozilla/5.0 (Linux; Android 11; SM-G991B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"},
    {"id": "pixel_7", "name": "Pixel 7", "w": 412, "h": 915, "scale": 2.625, "mobile": True, "touch": True, "expect": "mobile",
     "ua": "Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"},
    {"id": "ipad_portrait", "name": "iPad (768×1024)", "w": 768, "h": 1024, "scale": 2, "mobile": False, "touch": True, "expect": "desktop",
     "ua": "Mozilla/5.0 (iPad; CPU OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"},
    {"id": "laptop_1024", "name": "Планшет/ноутбук (1024×768)", "w": 1024, "h": 768, "scale": 1, "mobile": False, "touch": False, "expect": "desktop", "ua": None},
    {"id": "desktop_1440", "name": "ПК (1440×900)", "w": 1440, "h": 900, "scale": 1, "mobile": False, "touch": False, "expect": "desktop", "ua": None},
]

INSTALL_HINT = (
    "Playwright не установлен в текущем Python.\n"
    "Для полноценной локальной проверки (Chromium + WebKit + Firefox) выполните:\n"
    "    pip install playwright\n"
    "    python -m playwright install chromium webkit firefox\n"
    "Либо запустите с --chrome-fallback для проверки через локальный Chrome/Edge (только движок Chromium)."
)


# ------------------------------------------------------------------ Локальный HTTP-сервер с gzip (имитация S3)
class GzipStaticHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_GET(self):
        path = self.translate_path(self.path)
        if os.path.isdir(path):
            path = os.path.join(path, "index.html")
        if not os.path.isfile(path):
            self.send_error(404)
            return
        ext = os.path.splitext(path)[1].lower()
        ctypes = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".webp": "image/webp",
            ".jpg": "image/jpeg",
            ".svg": "image/svg+xml; charset=utf-8",
        }
        raw = open(path, "rb").read()
        accept_gz = "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
        use_gz = accept_gz and ext in {".html", ".js", ".css", ".json", ".svg"}
        body = gzip.compress(raw, 6) if use_gz else raw
        self.send_response(200)
        self.send_header("Content-Type", ctypes.get(ext, "application/octet-stream"))
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start_local_server(web_dir):
    handler = functools.partial(GzipStaticHandler, directory=web_dir)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, f"http://127.0.0.1:{port}/"


def load_issue_info(issue_dir):
    rel = json.load(open(os.path.join(issue_dir, "release.json"), encoding="utf-8"))
    key_id = (rel.get("key_ids") or ["EVT-2026-0531"])[0]
    off_base = rel.get("offline_name") or ("gorizont_" + rel["issue_date"])
    return {
        "issue_date": rel["issue_date"],
        "expected_cards": rel.get("expected_cards", 41),
        "sample_card": key_id,
        "offline_orders": os.path.join(issue_dir, off_base + ".html"),
        "offline_noorders": os.path.join(issue_dir, off_base + "_bez_poruchenij.html"),
    }


def check_page_js(expect_layout, expect_orders, deep_card=None):
    """JS-проверка состояния DOM после загрузки и отрисовки первого экрана."""
    dc = json.dumps(deep_card)
    eo = "true" if expect_orders else "false"
    return f"""() => {{
      const de = document.documentElement;
      const failEl = document.getElementById('gz-fail');
      const failVis = !!(failEl && !failEl.hidden);
      const layout = de.classList.contains('gz-mobile') ? 'mobile' : (de.classList.contains('gz-desktop') ? 'desktop' : 'none');
      const appOn = de.classList.contains('gz-app-on');
      const gzErrors = (window.GZ && Array.isArray(window.GZ.errors)) ? window.GZ.errors.slice() : [];
      const enableOrders = window.ENABLE_ORDERS;
      const cfgOrders = !!(window.GZ_CFG && window.GZ_CFG.orders);
      const hasOrderModal = !!document.getElementById('order-modal');
      const hasMobOrderBtn = document.querySelectorAll('[data-ordwin]').length;
      const desktopCards = document.querySelectorAll('#gz-desktop .digest-card').length;
      const mobCard = !!document.querySelector('#gz-mobile .m-card');
      const mobTabs = document.querySelectorAll('#gz-mobile .m-tab').length;
      const readerOpenMob = !!(document.getElementById('mReader') && !document.getElementById('mReader').hidden);
      const readerOpenDt = document.body.getAttribute('data-view') === 'reader';
      const rdTitleMob = (document.getElementById('rdTitle') || {{}}).textContent || '';
      const rdEvtMob = (document.getElementById('mRdArticle') || {{}}).getAttribute ? (document.getElementById('mRdArticle').getAttribute('data-evt') || '') : '';
      const activeIdDt = (document.querySelector('#gz-desktop .reader-shell, #gz-desktop #center-zone') || {{}}).textContent || '';
      const rootSel = layout === 'mobile' ? '#gz-mobile' : (layout === 'desktop' ? '#gz-desktop' : 'body');
      const brokenImgs = Array.from(document.querySelectorAll(rootSel + ' img')).filter(i => !i.getAttribute('src') || (i.complete && i.naturalWidth === 0)).length;
      const firstCardId = (window.GORIZONT_DATA && window.GORIZONT_DATA.cards && window.GORIZONT_DATA.cards[0] && window.GORIZONT_DATA.cards[0].id) || ((document.querySelector('#gz-mobile .m-card[data-id]') || {{}}).getAttribute ? document.querySelector('#gz-mobile .m-card[data-id]').getAttribute('data-id') : '') || '';
      const overflowX = Math.max(0, Math.round(document.documentElement.scrollWidth - window.innerWidth));
      return {{
        layout, expectLayout: {json.dumps(expect_layout)}, appOn, failVis, gzErrors,
        enableOrders, cfgOrders, expectOrders: {eo},
        hasOrderModal, hasMobOrderBtn, desktopCards, mobCard, mobTabs,
        readerOpenMob, readerOpenDt, rdTitleMob: rdTitleMob.slice(0, 120), rdEvtMob,
        deepCard: {dc}, hasDeepInDt: {dc} ? activeIdDt.length > 100 : null,
        brokenImgs, firstCardId, overflowX
      }};
    }}"""


# ------------------------------------------------------------------ Playwright runner
def run_playwright(base_url, issue_info, shots_dir, browsers_req, slow_net, errors, results, sample_card_cli=""):
    from playwright.sync_api import sync_playwright

    os.makedirs(shots_dir, exist_ok=True)
    sample_card = sample_card_cli or (issue_info["sample_card"] if issue_info else "")
    expected_cards = issue_info["expected_cards"] if issue_info else 41

    with sync_playwright() as p:
        for bname in browsers_req:
            btype = getattr(p, bname, None)
            if not btype:
                errors.append(f"Неизвестный движок браузера: {bname}")
                continue
            try:
                browser = btype.launch(headless=True)
            except Exception as e:
                errors.append(
                    f"[{bname}] браузер не установлен ({e}). Выполните: python -m playwright install {bname}"
                )
                continue

            print(f"\n=== Playwright: {bname} ===")
            try:
                # 1. Все целевые профили устройств для обоих вариантов
                variants = [
                    ("orders", base_url, True),
                    ("noorders", base_url + "bez-poruchenij/", False),
                ]
                for vkey, vurl, v_orders in variants:
                    for prof in PROFILES:
                        # В chromium все 7 профилей; в webkit/firefox — 5 ключевых (включая все 4 контрольных размера + iPad)
                        if bname != "chromium" and prof["id"] not in ("iphone_se", "iphone_14", "iphone_16_pm", "ipad_portrait", "laptop_1024", "desktop_1440"):
                            continue
                        ctx_kw = {
                            "viewport": {"width": prof["w"], "height": prof["h"]},
                            "device_scale_factor": prof["scale"],
                            "has_touch": prof["touch"],
                        }
                        if bname != "firefox":
                            ctx_kw["is_mobile"] = prof["mobile"]
                        if prof["ua"]:
                            ctx_kw["user_agent"] = prof["ua"]
                        ctx = browser.new_context(**ctx_kw)
                        page = ctx.new_page()
                        c_errs, p_errs, bad_reqs = [], [], []
                        page.on("console", lambda m: c_errs.append(m.text) if m.type == "error" else None)
                        page.on("pageerror", lambda e: p_errs.append(str(e)))
                        page.on("request", lambda r: bad_reqs.append(r.url) if (not v_orders and ("sync_config.json" in r.url or "functions.yandexcloud.net" in r.url)) else None)

                        # Медленная сеть на iPhone SE / Galaxy в Chromium
                        if slow_net and bname == "chromium" and prof["id"] in ("iphone_se", "galaxy_s") and v_orders:
                            cdp = ctx.new_cdp_session(page)
                            cdp.send("Network.enable")
                            cdp.send("Network.emulateNetworkConditions", {
                                "offline": False, "latency": 150,
                                "downloadThroughput": 750 * 1024 // 8,
                                "uploadThroughput": 250 * 1024 // 8,
                            })

                        t0 = time.time()
                        page.goto(vurl, wait_until="domcontentloaded", timeout=25000)
                        page.wait_for_function("() => document.documentElement.classList.contains('gz-app-on')", timeout=15000)
                        dt_ms = int((time.time() - t0) * 1000)
                        st = page.evaluate(check_page_js(prof["expect"], v_orders))
                        if not sample_card and st.get("firstCardId"):
                            sample_card = st["firstCardId"]

                        ok = True
                        notes = []
                        if st["layout"] != prof["expect"]:
                            ok = False; notes.append(f"layout={st['layout']} (ожидался {prof['expect']})")
                        if st["failVis"]:
                            ok = False; notes.append("показан #gz-fail")
                        if c_errs or p_errs or st["gzErrors"]:
                            ok = False; notes.append(f"ошибки: console={c_errs} page={p_errs} gz={st['gzErrors']}")
                        if st["brokenImgs"]:
                            ok = False; notes.append(f"битых изображений: {st['brokenImgs']}")
                        if bad_reqs:
                            ok = False; notes.append(f"запрещённые запросы в Без поручений: {bad_reqs}")
                        if not v_orders and (st["enableOrders"] is not False or st["hasOrderModal"] or st["hasMobOrderBtn"]):
                            ok = False; notes.append("обнаружены элементы поручений в Без поручений")
                        if prof["expect"] == "mobile" and (not st["mobCard"] or st["mobTabs"] < 4):
                            ok = False; notes.append(f"мобильная витрина не отрисована (tabs={st['mobTabs']})")
                        if prof["expect"] == "desktop" and st["desktopCards"] < 10:
                            ok = False; notes.append(f"ПК карточки не отрисованы ({st['desktopCards']})")

                        # Снимки экрана для ключевых профилей
                        shot_name = f"{bname}_{vkey}_{prof['id']}.png"
                        if v_orders or prof["id"] in ("iphone_14", "desktop_1440"):
                            page.screenshot(path=os.path.join(shots_dir, shot_name))

                        # Проверка верхней панели смартфона: отсутствие наезда элементов и подписей «Карта»/«Сводка»
                        if prof["expect"] == "mobile" and ok:
                            check_mtop_js = """() => {
                              const ids = ['thBtn', 'mDate', 'mMapBtn', 'mSumBtn', 'mFavBtn'];
                              const rects = ids.map(id => {
                                const el = document.getElementById(id);
                                return el ? { id, r: el.getBoundingClientRect(), txt: (el.innerText || '').trim() } : null;
                              }).filter(Boolean);
                              const overlaps = [];
                              for (let i = 0; i < rects.length - 1; i++) {
                                if (rects[i].r.right > rects[i + 1].r.left + 1) {
                                  overlaps.push(rects[i].id + '>' + rects[i + 1].id);
                                }
                              }
                              const mapTxt = (document.getElementById('mMapBtn')?.innerText || '').trim();
                              const sumTxt = (document.getElementById('mSumBtn')?.innerText || '').trim();
                              const outRight = rects.length ? Math.round(rects[rects.length - 1].r.right - window.innerWidth) : 0;
                              return { overlaps, mapTxt, sumTxt, outRight };
                            }"""
                            mt0 = page.evaluate(check_mtop_js)
                            if mt0["overlaps"] or mt0["mapTxt"] or mt0["sumTxt"] or mt0["outRight"] > 2:
                                ok = False; notes.append(f"шапка смартфона (вход): {mt0}")
                            # Переходим в раздел «ИИ» (4-я вкладка) и проверяем, что кнопки не разъехались без z2
                            if v_orders and prof["id"] in ("iphone_14", "iphone_16_pm") and ok:
                                ai_tab = page.locator('#mTabs button[role="tab"]').nth(3)
                                if ai_tab.count():
                                    ai_tab.click()
                                    page.wait_for_timeout(250)
                                    mt1 = page.evaluate(check_mtop_js)
                                    if bname == "chromium":
                                        page.screenshot(path=os.path.join(shots_dir, f"{bname}_{vkey}_{prof['id']}_ai.png"))
                                    if mt1["overlaps"] or mt1["mapTxt"] or mt1["sumTxt"] or mt1["outRight"] > 2:
                                        ok = False; notes.append(f"шапка смартфона (раздел ИИ): {mt1}")

                        # Интерактивная проверка: смена темы, переход к карточкам, карта (на iPhone 14)
                        if v_orders and prof["id"] == "iphone_14" and ok:
                            theme_before = page.evaluate("() => document.documentElement.getAttribute('data-theme')")
                            page.click("#thBtn")
                            theme_after = page.evaluate("() => document.documentElement.getAttribute('data-theme')")
                            if theme_after == theme_before or theme_after not in ("dark", "light"):
                                ok = False; notes.append(f"тема не переключилась ({theme_before} -> {theme_after})")
                            page.click("[data-nextbar]")
                            page.wait_for_timeout(350)
                            page.click("#mMapBtn")
                            page.wait_for_timeout(450)
                            map_vis = page.evaluate("() => !document.getElementById('mMapView').hidden")
                            if not map_vis:
                                ok = False; notes.append("окно карты не открылось")
                            gz_after = page.evaluate("() => (window.GZ && Array.isArray(window.GZ.errors)) ? window.GZ.errors.slice() : []")
                            if c_errs or p_errs or gz_after:
                                ok = False; notes.append(f"ошибки после интерактива: console={c_errs} page={p_errs} gz={gz_after}")

                        # Проверка шапки при прокрутке с плавающими кнопками Telegram (⋮ ✕):
                        # шапка должна оставаться строго на y=0, контент не должен вылезать над ней,
                        # а правая часть шапки должна освобождать место под кнопки Telegram.
                        if v_orders and prof["expect"] == "desktop" and prof["id"] in ("laptop_1024", "desktop_1440") and ok:
                            page.evaluate("""() => {
                              const de = document.documentElement;
                              de.classList.add('tg', 'tg-overlay-top', 'dark');
                              de.setAttribute('data-theme', 'dark');
                              de.style.setProperty('--tg-safe-area-inset-top', '0px');
                              de.style.setProperty('--tg-content-safe-area-inset-top', '56px');
                              window.scrollTo({ top: 320, behavior: 'instant' });
                            }""")
                            page.wait_for_timeout(120)
                            hdr_check = page.evaluate("""() => {
                              const h = document.querySelector('.top-masthead');
                              const b = document.querySelector('.brand-row');
                              const hr = h ? h.getBoundingClientRect() : null;
                              const br = b ? b.getBoundingClientRect() : null;
                              return {
                                scrollY: Math.round(window.scrollY),
                                top: hr ? Math.round(hr.top) : -1,
                                height: hr ? Math.round(hr.height) : -1,
                                brandRightGap: br ? Math.round(window.innerWidth - br.right) : -1
                              };
                            }""")
                            if bname == "chromium":
                                page.screenshot(path=os.path.join(shots_dir, f"{bname}_tg_scroll_{prof['id']}.png"))
                            if hdr_check["top"] != 0 or hdr_check["brandRightGap"] < 100:
                                ok = False
                                notes.append(f"шапка при скролле в TG: top={hdr_check['top']} (нужен 0), rightGap={hdr_check['brandRightGap']}px")

                        # Поворот экрана iPad без перезагрузки
                        if v_orders and prof["id"] == "ipad_portrait" and ok:
                            page.set_viewport_size({"width": 390, "height": 844})
                            page.wait_for_function("() => document.documentElement.classList.contains('gz-mobile')", timeout=8000)
                            page.set_viewport_size({"width": 1024, "height": 768})
                            page.wait_for_function("() => document.documentElement.classList.contains('gz-desktop')", timeout=8000)
                            gz_rot = page.evaluate("() => (window.GZ && Array.isArray(window.GZ.errors)) ? window.GZ.errors.slice() : []")
                            if c_errs or p_errs or gz_rot:
                                ok = False; notes.append(f"ошибки после поворота iPad: console={c_errs} page={p_errs} gz={gz_rot}")

                        tag = "✓" if ok else "✗"
                        print(f"  {tag} [{vkey:8s}] {prof['name']:26s} {prof['w']}×{prof['h']} · {dt_ms:4d} мс · layout={st['layout']}")
                        if not ok:
                            errors.append(f"{bname}/{vkey}/{prof['id']}: " + "; ".join(notes))
                        results.append({"engine": bname, "variant": vkey, "profile": prof["id"], "ms": dt_ms, "ok": ok, "notes": notes})
                        ctx.close()

                # 2. Диплинки ?card= и ?startapp= на мобильном и ПК
                deep_target = sample_card or "EVT-2026-0531"
                for param in ("card", "startapp"):
                    for w, h, expect in ((390, 844, "mobile"), (1440, 900, "desktop")):
                        ctx = browser.new_context(viewport={"width": w, "height": h})
                        page = ctx.new_page()
                        ce = []
                        page.on("console", lambda m: ce.append(m.text) if m.type == "error" else None)
                        page.on("pageerror", lambda e: ce.append(str(e)))
                        page.goto(f"{base_url}?{param}={deep_target}", wait_until="domcontentloaded", timeout=25000)
                        page.wait_for_function("() => document.documentElement.classList.contains('gz-app-on')", timeout=15000)
                        page.wait_for_timeout(500)
                        st = page.evaluate(check_page_js(expect, True, deep_target))
                        opened = (st["readerOpenMob"] and st["rdEvtMob"] == deep_target) if expect == "mobile" else (st["readerOpenDt"] and st["hasDeepInDt"])
                        ok = bool(opened) and not ce and not st["gzErrors"] and not st["brokenImgs"]
                        print(f"  {'✓' if ok else '✗'} [deeplink] ?{param}={deep_target} ({w}×{h}) -> reader={opened}")
                        if not ok:
                            errors.append(f"{bname}/deeplink/?{param}={deep_target}@{w}x{h}: reader={opened} rdEvt={st['rdEvtMob']} brokenImgs={st['brokenImgs']} errs={ce + st['gzErrors']}")
                        ctx.close()

                # 3. Офлайн-файлы: file:// и отключённый JS (читаемая витрина)
                if issue_info:
                    for off_key, off_path, off_orders in (
                        ("offline_orders", issue_info["offline_orders"], True),
                        ("offline_noorders", issue_info["offline_noorders"], False),
                    ):
                        if not os.path.isfile(off_path):
                            errors.append(f"Не найден офлайн-файл: {off_path}")
                            continue
                        file_url = pathlib.Path(off_path).as_uri()
                        # 3a) file:// с JS на мобильном и ПК
                        for w, h, expect in ((390, 844, "mobile"), (1440, 900, "desktop")):
                            ctx = browser.new_context(viewport={"width": w, "height": h})
                            page = ctx.new_page()
                            ce = []
                            page.on("console", lambda m: ce.append(m.text) if m.type == "error" else None)
                            page.on("pageerror", lambda e: ce.append(str(e)))
                            page.goto(file_url, wait_until="domcontentloaded", timeout=25000)
                            page.wait_for_function("() => document.documentElement.classList.contains('gz-app-on')", timeout=15000)
                            st = page.evaluate(check_page_js(expect, off_orders))
                            ok = st["layout"] == expect and not st["failVis"] and not ce and not st["gzErrors"] and not st["brokenImgs"]
                            if not off_orders and (st["enableOrders"] is not False or st["hasOrderModal"]):
                                ok = False
                            print(f"  {'✓' if ok else '✗'} [file:// ] {os.path.basename(off_path)} ({w}×{h}) -> {st['layout']}")
                            if not ok:
                                errors.append(f"{bname}/{off_key}@{w}x{h}: layout={st['layout']} brokenImgs={st['brokenImgs']} errs={ce + st['gzErrors']}")
                            ctx.close()

                        # 3b) Отключённый JS — статическая витрина должна быть видна и читаема
                        ctx = browser.new_context(viewport={"width": 390, "height": 844}, java_script_enabled=False)
                        page = ctx.new_page()
                        page.goto(file_url, wait_until="domcontentloaded", timeout=25000)
                        sc_vis = page.evaluate("""() => {
                          const sc = document.getElementById('gz-showcase');
                          const cs = sc ? getComputedStyle(sc) : null;
                          return {
                            vis: !!(cs && cs.display !== 'none'),
                            items: sc ? sc.querySelectorAll('.gz-sc-ch li b').length : 0,
                            stats: sc ? sc.querySelectorAll('.gz-sc-stats li').length : 0,
                            h1: sc && sc.querySelector('h1') ? sc.querySelector('h1').textContent.trim() : ''
                          };
                        }""")
                        ok = sc_vis["vis"] and sc_vis["items"] >= expected_cards and sc_vis["stats"] >= 3 and bool(sc_vis["h1"])
                        if off_orders and bname == "chromium":
                            page.screenshot(path=os.path.join(shots_dir, f"{bname}_offline_nojs.png"))
                        print(f"  {'✓' if ok else '✗'} [no-JS   ] {os.path.basename(off_path)} -> витрина={sc_vis['vis']}, заголовков={sc_vis['items']}/{expected_cards}")
                        if not ok:
                            errors.append(f"{bname}/{off_key}/nojs: {sc_vis}")
                        ctx.close()
            finally:
                browser.close()


# ------------------------------------------------------------------ Chrome CDP fallback (stdlib, без внешних пакетов)
def find_local_chrome():
    candidates = [
        shutil.which("chrome"),
        shutil.which("chromium"),
        shutil.which("msedge"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


class MiniWS:
    """Минимальный RFC6455 WebSocket-клиент на stdlib для Chrome DevTools Protocol."""
    def __init__(self, ws_url, timeout=20):
        u = urllib.parse.urlparse(ws_url)
        self.sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = u.path + ("?" + u.query if u.query else "")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {u.hostname}:{u.port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("WS handshake closed")
            buf += chunk
        self.extra = buf.split(b"\r\n\r\n", 1)[1]
        self._id = 0
        self.events = []

    def _recv_exact(self, n):
        while len(self.extra) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("WS EOF")
            self.extra += chunk
        out, self.extra = self.extra[:n], self.extra[n:]
        return out

    def send_text(self, text):
        data = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        ln = len(data)
        if ln < 126:
            header.append(0x80 | ln)
        elif ln < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", ln))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", ln))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + masked)

    def recv_msg(self):
        while True:
            b1, b2 = self._recv_exact(2)
            op = b1 & 0x0F
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", self._recv_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._recv_exact(8))[0]
            payload = self._recv_exact(ln)
            if op == 8:
                raise RuntimeError("WS close")
            if op == 9:
                # pong
                continue
            if op == 1:
                return json.loads(payload.decode("utf-8"))

    def call(self, method, params=None):
        self._id += 1
        cid = self._id
        self.send_text(json.dumps({"id": cid, "method": method, "params": params or {}}))
        while True:
            msg = self.recv_msg()
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method}: {msg['error']}")
                return msg.get("result", {})
            self.events.append(msg)

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


def run_chrome_cdp_fallback(base_url, issue_info, shots_dir, slow_net, errors, results, sample_card_cli=""):
    chrome = find_local_chrome()
    if not chrome:
        errors.append("Локальный Chrome/Edge не найден. " + INSTALL_HINT)
        return
    os.makedirs(shots_dir, exist_ok=True)
    sample_card = sample_card_cli or (issue_info["sample_card"] if issue_info else "")
    expected_cards = issue_info["expected_cards"] if issue_info else 41

    # Подбираем свободный порт
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    udir = tempfile.mkdtemp(prefix="gz_cdp_")
    proc = subprocess.Popen(
        [
            chrome, "--headless=new", "--disable-gpu", "--no-sandbox",
            f"--remote-debugging-port={port}", f"--user-data-dir={udir}",
            "--disable-extensions", "--mute-audio", "about:blank",
        ],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    print(f"\n=== Резервный движок Chrome CDP ({os.path.basename(chrome)}) ===")
    try:
        # Ждём поднятия CDP
        for _ in range(50):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1).read()
                break
            except Exception:
                time.sleep(0.15)
        else:
            errors.append("Не удалось подключиться к Chrome DevTools Protocol")
            return

        def eval_case(url, w, h, scale, mobile, expect, v_orders, tag, shot=None, no_js=False, deep=None, do_slow=False, interact=False):
            req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?about:blank", method="PUT")
            with urllib.request.urlopen(req, timeout=10) as r:
                tab = json.loads(r.read().decode("utf-8"))
            ws = MiniWS(tab["webSocketDebuggerUrl"])
            try:
                ws.call("Page.enable")
                ws.call("Runtime.enable")
                ws.call("Network.enable")
                ws.call("Emulation.setDeviceMetricsOverride", {
                    "width": w, "height": h, "deviceScaleFactor": scale, "mobile": mobile,
                })
                if no_js:
                    ws.call("Emulation.setScriptExecutionDisabled", {"value": True})
                if do_slow:
                    ws.call("Network.emulateNetworkConditions", {
                        "offline": False, "latency": 150,
                        "downloadThroughput": 750 * 1024 // 8,
                        "uploadThroughput": 250 * 1024 // 8,
                    })
                ws.events.clear()
                t0 = time.time()
                ws.call("Page.navigate", {"url": url})

                if no_js:
                    time.sleep(0.6)
                    res = ws.call("Runtime.evaluate", {
                        "expression": """(() => {
                          const sc = document.getElementById('gz-showcase');
                          const cs = sc ? getComputedStyle(sc) : null;
                          return {
                            vis: !!(cs && cs.display !== 'none'),
                            items: sc ? sc.querySelectorAll('.gz-sc-ch li b').length : 0,
                            stats: sc ? sc.querySelectorAll('.gz-sc-stats li').length : 0,
                            h1: sc && sc.querySelector('h1') ? sc.querySelector('h1').textContent.trim() : ''
                          };
                        })()""",
                        "returnByValue": True,
                    })["result"]["value"]
                    if shot:
                        png = ws.call("Page.captureScreenshot", {"format": "png"})["data"]
                        open(os.path.join(shots_dir, shot), "wb").write(base64.b64decode(png))
                    ok = res["vis"] and res["items"] >= expected_cards and res["stats"] >= 3 and bool(res["h1"])
                    print(f"  {'✓' if ok else '✗'} {tag} -> витрина={res['vis']}, заголовков={res['items']}/{expected_cards}")
                    if not ok:
                        errors.append(f"cdp/{tag}: {res}")
                    results.append({"engine": "chrome-cdp", "tag": tag, "ok": ok})
                    return

                # Ждём gz-app-on
                for _ in range(80):
                    r_on = ws.call("Runtime.evaluate", {
                        "expression": "document.documentElement.classList.contains('gz-app-on')",
                        "returnByValue": True,
                    })
                    if r_on.get("result", {}).get("value") is True:
                        break
                    time.sleep(0.15)
                dt_ms = int((time.time() - t0) * 1000)
                time.sleep(0.35)

                st = ws.call("Runtime.evaluate", {
                    "expression": f"({check_page_js(expect, v_orders, deep)})()",
                    "returnByValue": True,
                })["result"]["value"]
                nonlocal sample_card
                if not sample_card and st.get("firstCardId"):
                    sample_card = st["firstCardId"]

                # Собираем ошибки консоли, исключения и запрещённые запросы
                c_errs, bad_reqs = [], []
                for ev in ws.events:
                    m = ev.get("method")
                    pr = ev.get("params") or {}
                    if m == "Runtime.consoleAPICalled" and pr.get("type") == "error":
                        c_errs.append(" ".join(str(a.get("value") or a.get("description") or "") for a in pr.get("args", [])))
                    elif m == "Runtime.exceptionThrown":
                        c_errs.append(str(pr.get("exceptionDetails", {}).get("text", "exception")))
                    elif m == "Network.requestWillBeSent" and not v_orders:
                        u = (pr.get("request") or {}).get("url", "")
                        if "sync_config.json" in u or "functions.yandexcloud.net" in u:
                            bad_reqs.append(u)

                notes = []
                ok = True
                if not st["appOn"]:
                    ok = False; notes.append("не дождались gz-app-on")
                if st["layout"] != expect:
                    ok = False; notes.append(f"layout={st['layout']} != {expect}")
                if st["failVis"]:
                    ok = False; notes.append("показан #gz-fail")
                if c_errs or st["gzErrors"]:
                    ok = False; notes.append(f"ошибки: {c_errs + st['gzErrors']}")
                if st["brokenImgs"]:
                    ok = False; notes.append(f"битых изображений: {st['brokenImgs']}")
                if bad_reqs:
                    ok = False; notes.append(f"запрещённые запросы: {bad_reqs}")
                if not v_orders and (st["enableOrders"] is not False or st["hasOrderModal"] or st["hasMobOrderBtn"]):
                    ok = False; notes.append("видны элементы поручений в Без поручений")
                if deep:
                    opened = (st["readerOpenMob"] and st["rdEvtMob"] == deep) if expect == "mobile" else (st["readerOpenDt"] and st["hasDeepInDt"])
                    if not opened:
                        ok = False; notes.append(f"диплинк {deep} не открыл карточку (rdEvt={st['rdEvtMob']})")
                if shot:
                    png = ws.call("Page.captureScreenshot", {"format": "png"})["data"]
                    open(os.path.join(shots_dir, shot), "wb").write(base64.b64decode(png))

                if interact and ok and expect == "mobile":
                    # Переключение темы + переход к карточке + открытие карты + проверка отсутствия ошибок
                    ic = ws.call("Runtime.evaluate", {
                        "expression": """(() => {
                          const thBefore = document.documentElement.getAttribute('data-theme');
                          document.getElementById('thBtn').click();
                          const thAfter = document.documentElement.getAttribute('data-theme');
                          const nb = document.querySelector('[data-nextbar]');
                          if (nb) nb.click();
                          document.getElementById('mMapBtn').click();
                          const mapVis = !document.getElementById('mMapView').hidden;
                          const gzErrs = (window.GZ && Array.isArray(window.GZ.errors)) ? window.GZ.errors.slice() : [];
                          return { thBefore, thAfter, mapVis, gzErrs };
                        })()""",
                        "returnByValue": True,
                    })["result"]["value"]
                    if ic["thAfter"] == ic["thBefore"] or ic["thAfter"] not in ("dark", "light") or not ic["mapVis"] or ic["gzErrs"]:
                        ok = False; notes.append(f"интерактив: {ic}")

                print(f"  {'✓' if ok else '✗'} {tag:44s} {w:4d}×{h:<4d} · {dt_ms:4d} мс · layout={st['layout']}")
                if not ok:
                    errors.append(f"cdp/{tag}: " + "; ".join(notes))
                results.append({"engine": "chrome-cdp", "tag": tag, "ms": dt_ms, "ok": ok, "notes": notes})
            finally:
                ws.close()
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/json/close/{tab['id']}", timeout=3).read()
                except Exception:
                    pass

        for vkey, vurl, v_orders in (("orders", base_url, True), ("noorders", base_url + "bez-poruchenij/", False)):
            for prof in PROFILES:
                shot = f"cdp_{vkey}_{prof['id']}.png" if (v_orders or prof["id"] in ("iphone_14", "desktop_1440")) else None
                eval_case(
                    vurl, prof["w"], prof["h"], prof["scale"], prof["mobile"], prof["expect"], v_orders,
                    f"[{vkey:8s}] {prof['name']}", shot=shot,
                    do_slow=(slow_net and v_orders and prof["id"] == "iphone_se"),
                    interact=(v_orders and prof["id"] == "iphone_14"),
                )

        deep_target = sample_card or "EVT-2026-0531"
        for param in ("card", "startapp"):
            for w, h, expect in ((390, 844, "mobile"), (1440, 900, "desktop")):
                eval_case(f"{base_url}?{param}={deep_target}", w, h, 2 if expect == "mobile" else 1, expect == "mobile",
                          expect, True, f"[deeplink] ?{param}={deep_target}", deep=deep_target)

        if issue_info:
            for off_key, off_path, off_orders in (
                ("offline_orders", issue_info["offline_orders"], True),
                ("offline_noorders", issue_info["offline_noorders"], False),
            ):
                if not os.path.isfile(off_path):
                    errors.append(f"Не найден офлайн-файл: {off_path}")
                    continue
                furl = pathlib.Path(off_path).as_uri()
                eval_case(furl, 390, 844, 3, True, "mobile", off_orders, f"[file:// ] {off_key} mobile")
                eval_case(furl, 1440, 900, 1, False, "desktop", off_orders, f"[file:// ] {off_key} desktop")
                eval_case(furl, 390, 844, 3, True, "mobile", off_orders, f"[no-JS   ] {off_key}",
                          shot=("cdp_offline_nojs.png" if off_orders else None), no_js=True)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        shutil.rmtree(udir, ignore_errors=True)


def run_browserstack_optional(url):
    user = os.environ.get("BROWSERSTACK_USERNAME", "").strip()
    key = os.environ.get("BROWSERSTACK_ACCESS_KEY", "").strip()
    if not user or not key:
        print("\n[BrowserStack] Пропущено: не заданы переменные окружения BROWSERSTACK_USERNAME / BROWSERSTACK_ACCESS_KEY.")
        return
    print(f"\n[BrowserStack] Ключи найдены для {user}; удалённый прогон {url} настраивается отдельным CI-запуском.")


def main():
    ap = argparse.ArgumentParser(description="Автопроверка выпуска «Горизонт» на профилях устройств")
    ap.add_argument("--issue", default="", help="папка выпуска (поднимает локальный HTTP-сервер с gzip и проверяет офлайн-файлы)")
    ap.add_argument("--url", default="", help="URL предпросмотра или боевого сайта (например, для GitHub Actions)")
    ap.add_argument("--card", default="", help="ID карточки для проверки диплинков ?card= / ?startapp= (если не указан --issue)")
    ap.add_argument("--browsers", default="chromium,webkit,firefox", help="движки Playwright через запятую")
    ap.add_argument("--shots-dir", default="", help="папка для снимков экрана")
    ap.add_argument("--no-slow", action="store_true", help="отключить эмуляцию медленной сети")
    ap.add_argument("--chrome-fallback", action="store_true", help="если Playwright не установлен — проверить через локальный Chrome/Edge CDP")
    ap.add_argument("--browserstack", action="store_true", help="опционально запустить шаг BrowserStack (пропускается без кредов)")
    args = ap.parse_args()

    if not args.issue and not args.url:
        raise SystemExit("ОШИБКА: укажите --issue <папка выпуска> или --url <URL>.")

    issue_dir = os.path.abspath(args.issue) if args.issue else ""
    issue_info = load_issue_info(issue_dir) if issue_dir else None
    shots_dir = args.shots_dir or (os.path.join(issue_dir, "dist", "device_shots") if issue_dir else os.path.abspath("device_shots"))

    srv = None
    if args.url:
        base_url = args.url.rstrip("/") + "/"
    else:
        web_dir = os.path.join(issue_dir, "dist", "web")
        srv, base_url = start_local_server(web_dir)
        print(f"Локальный сервер с gzip: {base_url}")

    errors, results = [], []
    has_pw = False
    try:
        import playwright  # noqa: F401
        has_pw = True
    except ImportError:
        has_pw = False

    try:
        if has_pw:
            browsers_req = [b.strip() for b in args.browsers.split(",") if b.strip()]
            run_playwright(base_url, issue_info, shots_dir, browsers_req, not args.no_slow, errors, results, sample_card_cli=args.card)
        elif args.chrome_fallback:
            print("Playwright не установлен — используем резервный движок локального Chrome/Edge (только Chromium).")
            print("Для WebKit (iOS/macOS Safari) и Firefox установите: pip install playwright && python -m playwright install chromium webkit firefox")
            run_chrome_cdp_fallback(base_url, issue_info, shots_dir, not args.no_slow, errors, results, sample_card_cli=args.card)
        else:
            print(INSTALL_HINT)
            sys.exit(2)

        if args.browserstack:
            run_browserstack_optional(base_url)
    finally:
        if srv:
            srv.shutdown()

    rep_path = os.path.join(shots_dir, "device_report.json")
    os.makedirs(shots_dir, exist_ok=True)
    with open(rep_path, "w", encoding="utf-8") as f:
        json.dump({"url": base_url, "playwright": has_pw, "results": results, "errors": errors}, f, ensure_ascii=False, indent=2)

    if errors:
        print("\nПРОВЕРКА УСТРОЙСТВ НЕ ПРОЙДЕНА:")
        for e in errors:
            print("  ✗", e)
        sys.exit(1)
    print(f"\nПроверка устройств пройдена ✓ · проверок: {len(results)} · снимки: {shots_dir}")


if __name__ == "__main__":
    main()

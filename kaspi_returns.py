# -*- coding: utf-8 -*-
"""
Возвраты Kaspi → Supabase → Telegram. Запускается в GitHub Actions.

Режимы:
  python kaspi_returns.py update    — забрать возвраты, сохранить в Supabase, уведомить в Telegram
  python kaspi_returns.py summary   — сводка за сутки в Telegram
  python kaspi_returns.py check     — проверка: какие статусы бывают у заказов + пример ответа
                                      (данные покупателей скрыты), результат — в лог и в Telegram

Все ключи берутся из переменных окружения (в GitHub — из Secrets):
  KASPI_TOKEN_BRAUN, KASPI_TOKEN_TEFAL, KASPI_TOKEN_GIPER
  SUPABASE_URL, SUPABASE_KEY
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

К Kaspi скрипт делает ТОЛЬКО GET-запросы и ничего не меняет в кабинетах.
Данные покупателей не сохраняются и не отправляются.
"""

import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

import requests

# ---------------- Настройки ----------------

SHOPS = {                       # название в таблице → имя секрета с токеном
    "Braun": "KASPI_TOKEN_BRAUN",
    "Tefal": "KASPI_TOKEN_TEFAL",
    "giper asia": "KASPI_TOKEN_GIPER",
    "Moulinex": "KASPI_TOKEN_MOULINEX",   # нет секрета — магазин просто пропускается
}
DAYS = int(os.getenv("DAYS", "60"))                   # обычный запуск: заказы за N дней
HISTORY_DAYS = int(os.getenv("HISTORY_DAYS", "365"))  # первый запуск по магазину
MAX_LOOKUPS = int(os.getenv("MAX_LOOKUPS", "200"))    # сколько старых незакрытых заказов
                                                      # проверять поштучно за один запуск

KASPI_API = "https://kaspi.kz/shop/api/v2"
KZ_TZ = timezone(timedelta(hours=5))
CHUNK_DAYS = 14
PAGE_SIZE = 100
PAUSE_SEC = 0.5
STATES = ["ARCHIVE", "KASPI_DELIVERY", "DELIVERY", "PICKUP"]

STATUS_RU = {
    # возвратные
    "RETURN_REQUESTED": "Запрошен возврат",
    "KASPI_DELIVERY_RETURN_REQUESTED": "Запрошен возврат (Kaspi Доставка)",
    "RETURN_ACCEPTED_BY_MERCHANT": "Возврат принят магазином",
    "RETURNED": "Возвращён",
    # обычные — нужны, когда возврат не состоялся
    "APPROVED_BY_BANK": "Одобрен банком",
    "ACCEPTED_BY_MERCHANT": "Принят магазином",
    "COMPLETED": "Выдан",
    "CANCELLING": "Отменяется",
    "CANCELLED": "Отменён",
}

PERSONAL_KEYS = {"customer", "user", "deliveryaddress", "address", "cellphone", "phone",
                 "firstname", "lastname", "iin", "email", "streetname", "streetnumber",
                 "apartment", "formattedaddress", "latitude", "longitude"}

T_RETURNS = "kaspi_returns"
T_STATE = "kaspi_sync_state"


def is_return_status(status):
    return bool(status) and "RETURN" in status.upper()


def is_open(status_raw):
    """Возврат ещё идёт: статус возвратный, но не «Возвращён»."""
    return is_return_status(status_raw) and status_raw != "RETURNED"


def status_ru(status_raw):
    return STATUS_RU.get(status_raw, status_raw)


def cancelled_text(status_raw):
    return f"Возврат не состоялся (заказ: {status_ru(status_raw)})"


def now_kz():
    return datetime.now(KZ_TZ).replace(microsecond=0)


def money(x):
    try:
        return f"{float(x):,.0f}".replace(",", " ") + " ₸"
    except (TypeError, ValueError):
        return "—"


# ---------------- Kaspi ----------------

class KaspiError(RuntimeError):
    pass


def kaspi_session(token):
    s = requests.Session()
    s.headers.update({
        "Content-Type": "application/vnd.api+json",
        "Accept": "application/vnd.api+json",
        "X-Auth-Token": token,
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) GiperReturns/3.0",
    })
    return s


def kaspi_get(session, url, params=None, tries=4):
    err = ""
    for attempt in range(1, tries + 1):
        try:
            r = session.get(url, params=params, timeout=60)
        except requests.RequestException as e:
            err = f"нет соединения ({e.__class__.__name__})"
        else:
            if r.status_code == 200:
                time.sleep(PAUSE_SEC)
                return r.json()
            if r.status_code in (401, 403):
                raise KaspiError(
                    f"Kaspi отказал в доступе ({r.status_code}): неверный токен "
                    f"или Kaspi не пускает запросы с серверов GitHub")
            err = f"HTTP {r.status_code}"
        wait = 5 * attempt
        print(f"    ошибка Kaspi ({err}), повтор через {wait} с")
        time.sleep(wait)
    raise KaspiError(f"Kaspi не отвечает: {err}")


def ms(dt):
    return int(dt.timestamp() * 1000)


def iter_orders(session, state, date_from, date_to):
    page = 0
    while True:
        data = kaspi_get(session, f"{KASPI_API}/orders", {
            "page[number]": page,
            "page[size]": PAGE_SIZE,
            "filter[orders][state]": state,
            "filter[orders][creationDate][$ge]": ms(date_from),
            "filter[orders][creationDate][$le]": ms(date_to),
        })
        batch = data.get("data") or []
        yield from batch
        page_count = (data.get("meta") or {}).get("pageCount")
        page += 1
        if not batch or len(batch) < PAGE_SIZE or (page_count is not None and page >= page_count):
            break


def windows(days):
    end_all = datetime.now(KZ_TZ)
    start = end_all - timedelta(days=days)
    while start < end_all:
        end = min(start + timedelta(days=CHUNK_DAYS), end_all)
        yield start, end
        start = end


def scan_shop(session, shop, days, on_order):
    seen = set()
    for state in STATES:
        for a, b in windows(days):
            for o in iter_orders(session, state, a, b):
                if o.get("id") not in seen:
                    seen.add(o.get("id"))
                    on_order(o)


def fetch_entries(session, order_id):
    return kaspi_get(session, f"{KASPI_API}/orders/{order_id}/entries").get("data") or []


def fetch_status_by_code(session, order_code):
    """Текущий статус заказа по номеру (для старых заказов вне окна поиска).
    None — Kaspi не нашёл заказ или не ответил."""
    try:
        data = kaspi_get(session, f"{KASPI_API}/orders",
                         {"filter[orders][code]": order_code}, tries=2)
    except KaspiError as e:
        print(f"    заказ {order_code}: не удалось проверить ({e})")
        return None
    items = data.get("data") or []
    if not items:
        return None
    return (items[0].get("attributes") or {}).get("status")


def parse_dt(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def ts_iso(ms_value):
    if not ms_value:
        return None
    try:
        return datetime.fromtimestamp(int(ms_value) / 1000, tz=KZ_TZ).isoformat()
    except (TypeError, ValueError):
        return None


def collect_shop(session, shop, days):
    """Возвращает (строки возвратов, статусы всех увиденных заказов {номер: статус})."""
    rows = {}
    seen_status = {}

    def on_order(o):
        a = o.get("attributes") or {}
        status = a.get("status") or ""
        seen_status[str(a.get("code") or "")] = status
        if not is_return_status(status):
            return
        for e in fetch_entries(session, o["id"]) or [{"attributes": {}}]:
            ea = e.get("attributes") or {}
            offer = ea.get("offer") or {}
            qty = ea.get("quantity") or 0
            total = ea.get("totalPrice")
            if total is None and ea.get("basePrice") is not None:
                total = qty * ea["basePrice"]
            key = (shop, str(a.get("code") or ""), str(offer.get("code") or ""))
            if key in rows:  # один SKU двумя строками в заказе — складываем
                rows[key]["qty"] += qty
                rows[key]["amount"] = (rows[key]["amount"] or 0) + (total or 0)
                continue
            rows[key] = {
                "shop": shop, "order_code": key[1], "sku": key[2],
                "product_name": (offer.get("name") or "").strip() or None,
                "qty": qty, "amount": total,
                "status": status_ru(status), "status_raw": status,
                "order_date": ts_iso(a.get("creationDate")),
            }

    scan_shop(session, shop, days, on_order)
    return list(rows.values()), seen_status


# ---------------- Supabase ----------------

class Supabase:
    def __init__(self, url, key):
        url = url.strip().rstrip("/")
        if url.endswith("/rest/v1"):  # вставили адрес Data API целиком — тоже подходит
            url = url[: -len("/rest/v1")]
        self.base = url + "/rest/v1"
        self.s = requests.Session()
        self.s.headers.update({"apikey": key, "Content-Type": "application/json"})
        if key.startswith("eyJ"):  # старый формат ключа (JWT) — нужен и в Authorization
            self.s.headers["Authorization"] = f"Bearer {key}"

    def _check(self, r):
        if r.status_code >= 300:
            raise RuntimeError(f"Supabase {r.status_code}: {r.text[:300]}")
        return r

    def select_all(self, table, params):
        out, offset = [], 0
        while True:
            p = dict(params, limit=1000, offset=offset)
            batch = self._check(self.s.get(f"{self.base}/{table}", params=p, timeout=60)).json()
            out.extend(batch)
            if len(batch) < 1000:
                return out
            offset += 1000

    def insert(self, table, rows):
        for i in range(0, len(rows), 500):
            self._check(self.s.post(f"{self.base}/{table}", json=rows[i:i + 500],
                                    headers={"Prefer": "return=minimal"}, timeout=60))

    def update(self, table, match, values):
        params = {k: f"eq.{v}" for k, v in match.items()}
        self._check(self.s.patch(f"{self.base}/{table}", params=params, json=values,
                                 headers={"Prefer": "return=minimal"}, timeout=60))

    def upsert(self, table, rows, on_conflict):
        self._check(self.s.post(f"{self.base}/{table}", params={"on_conflict": on_conflict},
                                json=rows, timeout=60,
                                headers={"Prefer": "resolution=merge-duplicates,return=minimal"}))


# ---------------- Telegram ----------------

class Telegram:
    LIMIT = 3900

    def __init__(self, token, chat_id):
        self.token, self.chat_id = token, chat_id

    def send(self, text):
        if not (self.token and self.chat_id):
            print("[Telegram не настроен]\n" + text)
            return
        parts, cur = [], ""
        for line in text.split("\n"):
            if len(cur) + len(line) + 1 > self.LIMIT:
                parts.append(cur)
                cur = ""
            cur += line + "\n"
        parts.append(cur)
        for p in parts:
            if not p.strip():
                continue
            r = requests.post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                              json={"chat_id": self.chat_id, "text": p,
                                    "disable_web_page_preview": True}, timeout=30)
            if r.status_code != 200:
                print(f"Telegram ошибка {r.status_code}: {r.text[:200]}")
            time.sleep(1)


# ---------------- Режимы ----------------

def env(name, required=True):
    v = (os.getenv(name) or "").strip()
    if required and not v:
        raise SystemExit(f"Не задан секрет {name}")
    return v


def tokens():
    found, missing = {}, []
    for shop, var in SHOPS.items():
        t = (os.getenv(var) or "").strip()
        if t:
            found[shop] = t
        else:
            missing.append(shop)
    return found, missing


def fmt_row(r):
    name = r.get("product_name") or ""
    if len(name) > 60:
        name = name[:57] + "…"
    item = f"{r['sku']} {name}".strip()
    return f"• {r['shop']} | №{r['order_code']} | {item} × {r['qty']} | {money(r['amount'])} | {r['status']}"


def close_cancelled(db, session, shop, existing, rows, seen_status, window_start, now):
    """Незакрытые возвраты, у которых заказ ушёл из возвратного статуса
    (возврат отменили) — переводим в «Возврат не состоялся».
    Заказы старше окна поиска проверяем поштучно по номеру."""
    in_scan = {r["order_code"] for r in rows}
    open_orders = {}
    for r in existing.values():
        if is_open(r["status_raw"]) and r["order_code"] not in in_scan:
            open_orders.setdefault(r["order_code"], []).append(r)

    closed, lookups = [], 0
    for code, items in open_orders.items():
        new_status = seen_status.get(code)
        if new_status is None:
            order_date = parse_dt(items[0].get("order_date"))
            if order_date and order_date >= window_start:
                continue  # заказ в окне, но в другом состоянии Kaspi — подождём
            if lookups >= MAX_LOOKUPS:
                continue
            lookups += 1
            new_status = fetch_status_by_code(session, code)
        if not new_status or is_return_status(new_status):
            continue  # не нашли или всё ещё возврат — оставляем как есть
        values = {"status": cancelled_text(new_status), "status_raw": new_status,
                  "status_changed": now, "updated_at": now}
        db.update(T_RETURNS, {"shop": shop, "order_code": code}, values)
        closed += [dict(i, **values) for i in items]
    return closed, lookups


def run_update(db, tg):
    toks, missing = tokens()
    state = {s["shop"]: s for s in db.select_all(T_STATE, {"select": "*"})}
    now = now_kz().isoformat()
    errors = []
    if missing:
        print("Пропущены (нет секрета): " + ", ".join(missing))
    new_rows, changed_rows, history_msgs = [], [], []

    for shop, token in toks.items():
        first = not (state.get(shop) or {}).get("history_loaded")
        period = HISTORY_DAYS if first else DAYS
        window_start = now_kz() - timedelta(days=period)
        print(f"{shop}: {'первая загрузка, ' if first else ''}{period} дн.")
        session = kaspi_session(token)
        try:
            rows, seen_status = collect_shop(session, shop, period)
        except Exception as e:
            errors.append(f"{shop}: {e}")
            db.upsert(T_STATE, [{"shop": shop, "last_run": now, "last_result": f"ОШИБКА: {e}"[:500]}],
                      "shop")
            continue

        existing = {(r["order_code"], r["sku"]): r for r in
                    db.select_all(T_RETURNS, {"select": "order_code,sku,status_raw,product_name,"
                                                        "order_date,shop,qty,amount",
                                              "shop": f"eq.{shop}"})}
        ins, chg = [], []
        for r in rows:
            old = existing.get((r["order_code"], r["sku"]))
            if old is None:
                ins.append(dict(r, first_seen=now, status_changed=now, updated_at=now,
                                from_history=first))
            elif old["status_raw"] != r["status_raw"]:
                chg.append(r)
                db.update(T_RETURNS, {"shop": shop, "order_code": r["order_code"], "sku": r["sku"]},
                          dict(r, status_changed=now, updated_at=now))
            elif not old.get("product_name") and r.get("product_name"):
                # старые строки без названия — дописываем один раз, без уведомления
                db.update(T_RETURNS, {"shop": shop, "order_code": r["order_code"], "sku": r["sku"]},
                          {"product_name": r["product_name"], "updated_at": now})
        if ins:
            db.insert(T_RETURNS, ins)

        closed, lookups = close_cancelled(db, session, shop, existing, rows, seen_status,
                                          window_start, now)
        chg += closed

        db.upsert(T_STATE, [{"shop": shop, "history_loaded": True, "last_run": now, "last_ok": now,
                             "last_result": f"OK: возвратов за {period} дн. — {len(rows)}"}], "shop")
        print(f"  найдено {len(rows)}, новых {len(ins)}, сменили статус {len(chg)} "
              f"(из них возврат не состоялся: {len(closed)}, проверено поштучно: {lookups})")
        if first:
            history_msgs.append(f"• {shop}: история за {period} дн., строк: {len(ins)}")
        else:
            new_rows += ins
            changed_rows += chg

    msg = []
    if history_msgs:
        msg += ["📥 Первая загрузка возвратов Kaspi:"] + history_msgs + [""]
    if new_rows:
        msg += [f"🔴 Новые возвраты Kaspi ({len(new_rows)}):"] + [fmt_row(r) for r in new_rows] + [""]
    if changed_rows:
        msg += [f"🔄 Сменился статус ({len(changed_rows)}):"] + [fmt_row(r) for r in changed_rows] + [""]
    if errors:
        msg += ["⚠️ Не обновилось:"] + [f"• {e}" for e in errors]
    if msg:
        tg.send("\n".join(msg).strip())
    if errors:
        sys.exit(1)


def run_summary(db, tg):
    since = (now_kz() - timedelta(days=1)).isoformat()
    new = db.select_all(T_RETURNS, {"select": "shop,amount", "first_seen": f"gte.{since}",
                                    "from_history": "eq.false"})
    open_ = [r for r in db.select_all(T_RETURNS, {"select": "shop,status_raw",
                                                   "status_raw": "neq.RETURNED"})
             if is_open(r["status_raw"])]  # отменённые возвраты не считаем
    states = db.select_all(T_STATE, {"select": "*", "order": "shop"})

    lines = [f"📊 Возвраты Kaspi — сводка на {now_kz():%d.%m.%Y %H:%M}", "", "За последние сутки:"]
    connected, missing = tokens()
    by_shop = {}
    for r in new:
        c, s = by_shop.get(r["shop"], (0, 0))
        by_shop[r["shop"]] = (c + 1, s + float(r["amount"] or 0))
    for shop in connected:
        c, s = by_shop.get(shop, (0, 0))
        lines.append(f"• {shop}: {c} шт. на {money(s)}")
    oc = Counter(r["shop"] for r in open_)
    lines += ["", "Сейчас в процессе возврата (ещё не «Возвращён»):"]
    lines += [f"• {shop}: {oc.get(shop, 0)}" for shop in connected]
    if missing:
        lines += ["", "Не подключены (нет секрета): " + ", ".join(missing)]
    bad = [s for s in states if str(s.get("last_result", "")).startswith("ОШИБКА")]
    if bad:
        lines += ["", "⚠️ Последний запуск с ошибкой:"] + [f"• {s['shop']}: {s['last_result']}" for s in bad]
    tg.send("\n".join(lines))


def strip_personal(obj):
    if isinstance(obj, dict):
        return {k: ("<скрыто>" if k.lower() in PERSONAL_KEYS else strip_personal(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [strip_personal(x) for x in obj]
    return obj


def run_check(tg):
    toks, missing = tokens()
    lines = ["🔎 Проверка доступа к Kaspi с GitHub (заказы за 30 дней):"]
    lines += [f"• {s}: нет секрета {SHOPS[s]}" for s in missing]
    for shop, token in toks.items():
        session = kaspi_session(token)
        statuses, samples, codes = Counter(), [], []

        def on_order(o):
            a = o.get("attributes") or {}
            statuses[f'{a.get("state")} / {a.get("status")}'] += 1
            if a.get("code") and len(codes) < 1:
                codes.append((str(a["code"]), a.get("status")))
            if is_return_status(a.get("status")) and len(samples) < 2:
                samples.append({"заказ": strip_personal(o),
                                "состав": strip_personal(fetch_entries(session, o["id"]))})

        try:
            scan_shop(session, shop, 30, on_order)
        except Exception as e:
            lines.append(f"• {shop}: ❌ {e}")
            continue
        lines.append(f"• {shop}: ✅ доступ есть, заказов {sum(statuses.values())}")
        lines += [f"    {k}: {v}" for k, v in statuses.most_common()]
        if codes:
            code, expected = codes[0]
            got = fetch_status_by_code(session, code)
            ok = got == expected
            lines.append(f"    поиск заказа по номеру: {'✅' if ok else '❌ не работает'}"
                         + ("" if ok else " — старые возвраты не будут закрываться автоматически"))
        print(f"\n===== {shop}: пример ответа Kaspi (данные покупателей скрыты) =====")
        print(json.dumps(samples, ensure_ascii=False, indent=2))
    tg.send("\n".join(lines))
    print("\n" + "\n".join(lines))


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "update"
    tg = Telegram(env("TELEGRAM_BOT_TOKEN", False), env("TELEGRAM_CHAT_ID", False))
    if mode == "check":
        run_check(tg)
        return
    db = Supabase(env("SUPABASE_URL"), env("SUPABASE_KEY"))
    try:
        if mode == "summary":
            run_summary(db, tg)
        else:
            run_update(db, tg)
    except RuntimeError as e:  # например, Supabase недоступен
        tg.send(f"⚠️ Возвраты Kaspi: запуск не удался\n{e}")
        raise


if __name__ == "__main__":
    main()

-- Supabase → SQL Editor → New query → вставить → Run.
-- Можно запускать повторно (в том числе поверх уже созданных таблиц) — данные не теряются.

create table if not exists kaspi_returns (
  id             bigint generated always as identity primary key,
  shop           text not null,               -- магазин: Braun / Tefal / giper asia / Moulinex
  order_code     text not null,               -- номер заказа Kaspi
  sku            text not null,               -- код товара (СП код продавца)
  product_name   text,                        -- название товара
  qty            integer,                     -- количество
  amount         numeric(14,2),               -- сумма по позиции, ₸
  status         text,                        -- статус по-русски
  status_raw     text,                        -- статус как в Kaspi (RETURNED и т.п.)
  order_date     timestamptz,                 -- дата заказа
  first_seen     timestamptz,                 -- когда скрипт впервые увидел возврат
  status_changed timestamptz,                 -- когда статус менялся последний раз
  updated_at     timestamptz,
  from_history   boolean default false,      -- загружено при первой загрузке истории
  unique (shop, order_code, sku)
);

-- Для базы, созданной до 11.12.2026: добавить колонку названия
alter table kaspi_returns add column if not exists product_name text;

create index if not exists kaspi_returns_first_seen on kaspi_returns (first_seen);
create index if not exists kaspi_returns_status on kaspi_returns (status_raw);

create table if not exists kaspi_sync_state (
  shop           text primary key,
  history_loaded boolean default false,
  last_run       timestamptz,
  last_ok        timestamptz,
  last_result    text
);

-- Закрываем таблицы от публичного доступа. Скрипт работает с секретным ключом,
-- который эти ограничения обходит; анонимный ключ ничего не увидит.
alter table kaspi_returns enable row level security;
alter table kaspi_sync_state enable row level security;

-- Доступ для скрипта (секретный ключ = роль service_role). Нужно, если при создании
-- проекта не стояла галочка «Grant API access to new tables automatically».
grant usage on schema public to service_role;
grant select, insert, update, delete on kaspi_returns, kaspi_sync_state to service_role;
grant usage, select on all sequences in schema public to service_role;

-- Удобный вид для просмотра (Table Editor / Metabase)
drop view if exists kaspi_returns_view;
create view kaspi_returns_view
with (security_invoker = true) as
select shop        as "Магазин",
       order_code  as "Номер заказа",
       sku         as "SKU",
       product_name as "Товар",
       qty         as "Кол-во",
       amount      as "Сумма",
       status      as "Статус",
       (order_date     at time zone interval '+05:00') as "Дата заказа",
       (first_seen     at time zone interval '+05:00') as "Впервые замечен",
       (status_changed at time zone interval '+05:00') as "Статус изменён"
from kaspi_returns
order by first_seen desc;

grant select on kaspi_returns_view to service_role;

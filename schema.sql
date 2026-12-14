-- ============================================================
-- Discord 봇 Supabase 스키마
-- Supabase 대시보드 > SQL Editor 에 통째로 붙여넣고 Run 하세요.
-- 여러 번 실행해도 안전해요. (이미 있으면 건너뜀)
--
-- 보안: 모든 테이블에 RLS 를 켜고 정책(policy)을 하나도 만들지 않아요.
--       => anon / authenticated 키는 아무것도 못 읽고 못 써요.
--       => RLS 를 우회하는 service_role 키(봇 서버 전용)만 접근할 수 있어요.
--       추가로 anon / authenticated 의 테이블 권한도 회수해요.
-- ============================================================

-- updated_at 자동 갱신용 트리거 함수
create or replace function public.set_updated_at()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

-- ---------- 주식 게임 ----------
-- 서버(길드)별 상태
create table if not exists public.stock_guilds (
  guild_id    text primary key,
  last_event  text not null default '',
  extra       jsonb not null default '{}'::jsonb,   -- 나중에 항목이 늘어나도 여기에 보존돼요
  updated_at  timestamptz not null default now()
);

-- 종목: 이름 + 가격(+ 직전가, 기준가, 변동폭, 최근 가격 흐름)
create table if not exists public.stocks (
  guild_id    text not null,
  name        text not null,
  price       numeric(40,0) not null,
  prev        numeric(40,0) not null,
  base        numeric(40,0) not null,
  vol         double precision not null,
  history     jsonb not null default '[]'::jsonb,
  extra       jsonb not null default '{}'::jsonb,
  updated_at  timestamptz not null default now(),
  primary key (guild_id, name)
);

-- 유저 자산(현금, 지원금 받은 시각)
create table if not exists public.stock_players (
  guild_id    text not null,
  user_id     text not null,
  cash        numeric(40,0) not null,   -- bigint 한도를 넘는 큰 금액도 저장하도록 numeric
  last_bonus  double precision not null default 0,
  extra       jsonb not null default '{}'::jsonb,
  updated_at  timestamptz not null default now(),
  primary key (guild_id, user_id)
);

-- 보유 주식
create table if not exists public.stock_holdings (
  guild_id    text not null,
  user_id     text not null,
  stock_name  text not null,
  qty         numeric(40,0) not null,
  avg         double precision not null default 0,
  updated_at  timestamptz not null default now(),
  primary key (guild_id, user_id, stock_name)
);

-- ---------- 거래 기록 (추가만 하는 로그) ----------
-- kind: buy, sell, bonus, transfer_out, transfer_in, admin_give, admin_take,
--       admin_set, dev_set_cash, delist_settle, reset
-- amount: 현금 증감(+받음 / -씀), cash_after: 거래 직후 보유 현금
create table if not exists public.trade_log (
  id               bigint generated always as identity primary key,
  event_id         uuid not null unique,      -- 재시도해도 중복 저장되지 않게 하는 값
  guild_id         text not null,
  user_id          text not null,
  kind             text not null,
  stock_name       text,
  qty              numeric(40,0),
  price            numeric(40,0),             -- 1주 가격
  amount           numeric(40,0),
  cash_after       numeric(40,0),
  profit           double precision,          -- 매도 손익
  counterparty_id  text,                      -- 송금 상대 / 처리한 관리자
  note             text,
  created_at       timestamptz not null default now()
);
create index if not exists trade_log_user_idx  on public.trade_log (guild_id, user_id, created_at desc);
create index if not exists trade_log_stock_idx on public.trade_log (guild_id, stock_name, created_at desc);

-- ---------- 설정류 ----------
-- 확률 룰렛 (서버별 + 유저별)
create table if not exists public.prob_roulette (
  guild_id    text not null,
  user_id     text not null,
  items       jsonb not null,                 -- [["치킨", 50], ["피자", 30], ...]
  updated_at  timestamptz not null default now(),
  primary key (guild_id, user_id)
);

-- 하루봇 경고 알림 설정
create table if not exists public.alert_config (
  guild_id    text primary key,
  channel_id  bigint not null,
  role_id     bigint,
  updated_at  timestamptz not null default now()
);

-- 삭제 로그 채널 설정
create table if not exists public.delete_log_config (
  guild_id    text primary key,
  channel_id  bigint not null,
  updated_at  timestamptz not null default now()
);

-- ---------- 이미 예전 버전(bigint)으로 만들었다면 큰 숫자용 타입으로 바꿔요 (여러 번 실행해도 안전) ----------
alter table public.stocks         alter column price      type numeric(40,0),
                                  alter column prev       type numeric(40,0),
                                  alter column base       type numeric(40,0);
alter table public.stock_players  alter column cash       type numeric(40,0);
alter table public.stock_holdings alter column qty        type numeric(40,0);
alter table public.trade_log      alter column qty        type numeric(40,0),
                                  alter column price      type numeric(40,0),
                                  alter column amount     type numeric(40,0),
                                  alter column cash_after type numeric(40,0);

-- ---------- updated_at 트리거 ----------
do $$
declare t text;
begin
  foreach t in array array[
    'stock_guilds','stocks','stock_players','stock_holdings',
    'prob_roulette','alert_config','delete_log_config'
  ] loop
    execute format('drop trigger if exists set_updated_at on public.%I', t);
    execute format(
      'create trigger set_updated_at before update on public.%I
         for each row execute function public.set_updated_at()', t);
  end loop;
end $$;

-- ---------- 보안: RLS 켜기 + 권한 회수 ----------
alter table public.stock_guilds       enable row level security;
alter table public.stocks             enable row level security;
alter table public.stock_players      enable row level security;
alter table public.stock_holdings     enable row level security;
alter table public.trade_log          enable row level security;
alter table public.prob_roulette      enable row level security;
alter table public.alert_config       enable row level security;
alter table public.delete_log_config  enable row level security;
-- (정책을 만들지 않았으므로 service_role 외에는 접근 불가)

revoke all on table public.stock_guilds       from anon, authenticated;
revoke all on table public.stocks             from anon, authenticated;
revoke all on table public.stock_players      from anon, authenticated;
revoke all on table public.stock_holdings     from anon, authenticated;
revoke all on table public.trade_log          from anon, authenticated;
revoke all on table public.prob_roulette      from anon, authenticated;
revoke all on table public.alert_config       from anon, authenticated;
revoke all on table public.delete_log_config  from anon, authenticated;
revoke all on sequence public.trade_log_id_seq from anon, authenticated;

-- 앞으로 이 스키마에 새로 만드는 테이블도 anon/authenticated 에는 기본 권한을 주지 않아요.
alter default privileges in schema public revoke all on tables    from anon, authenticated;
alter default privileges in schema public revoke all on sequences from anon, authenticated;

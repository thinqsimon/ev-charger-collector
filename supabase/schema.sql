-- =====================================================================
-- 아파트 충전기 상태 이력 DB (v2)  —  Supabase(PostgreSQL) SQL Editor 에서 실행
--
--  [마스터]   operator · apt_complex · complex_address · station · charger · stat_code
--  [수집]     collection_run · status_event   (API 응답을 그대로 쌓는 곳)
--  [가공]     charging_session · status_interval · usage_hourly(최근 35일) · usage_monthly(영구)
--  [화면용]   v_complex_heatmap(최근 4주 요일×시간 사용률) · v_complex_monthly(가동률·고장률)
--             complex_heatmap(기간, 분 간격, 단지) 함수: 원하는 기간·간격의 히트맵을 원본에서 계산
--
--  지표 정의 (이 DB 기준. 다른 사이트의 계산식과는 다를 수 있음)
--    사용률(히트맵) = 충전 중이던 분 ÷ (충전기 수 × 60분)
--    가동률(월)     = 충전 중이던 분 ÷ (충전기 수 × 그달 분)
--    고장률(월)     = 고장 상태(통신이상·운영중지·점검중) 분 ÷ (충전기 수 × 그달 분)
-- =====================================================================

-- ---------------------------------------------------------------------
-- 1. 마스터
-- ---------------------------------------------------------------------

-- 운영사 (busiId)
create table if not exists public.operator (
  busi_id     text primary key,               -- 기관 아이디 (예: CG, PI, ME)
  bnm         text,                           -- 기관명
  busi_nm     text,                           -- 운영기관명
  busi_call   text,                           -- 운영기관 연락처
  updated_at  timestamptz not null default now()
);

-- 아파트 단지 (여러 충전소를 하나로 묶는 단위, 직접 정리해서 넣는 표)
create table if not exists public.apt_complex (
  complex_id    bigint generated always as identity primary key,
  zscode        text not null,                -- 시군구 코드 (예: 11500 강서구)
  name          text not null,                -- 단지 대표 이름
  norm_addr     text not null,                -- 정리한 주소 (구 + 도로명 + 건물번호)
  lat           double precision,
  lng           double precision,
  building_type text not null default '아파트'
                check (building_type in ('아파트', '오피스텔', '혼합')),
  note          text,                         -- 묶은 근거, 데이터 오류 메모 등
  created_at    timestamptz not null default now(),
  unique (zscode, norm_addr)
);

-- 주소 → 단지 매핑: 한 단지가 여러 주소로 등록된 경우(동별 주소, 지번/도로명)를 묶는다
-- 수집 프로그램이 새 주소를 만나면 단지를 자동으로 만들고 여기에 한 줄 추가한다.
-- 두 단지를 합치려면 complex_address.complex_id 를 바꾸면 다음 info 수집 때 충전소에 반영된다.
create table if not exists public.complex_address (
  zscode      text not null,
  norm_addr   text not null,                  -- 정리한 주소 (collect.py 의 norm_addr 결과)
  complex_id  bigint not null references public.apt_complex (complex_id),
  primary key (zscode, norm_addr)
);
create index if not exists complex_address_complex_idx on public.complex_address (complex_id);

-- 충전소 (statId)
create table if not exists public.station (
  stat_id       text primary key,             -- 충전소ID
  complex_id    bigint references public.apt_complex (complex_id),  -- 아직 단지를 안 정했으면 null
  busi_id       text references public.operator (busi_id),
  stat_nm       text,
  addr          text,
  addr_detail   text,
  location      text,
  lat           double precision,
  lng           double precision,
  zcode         text,
  zscode        text,
  kind          text,                         -- H0 공동주택시설
  kind_detail   text,                         -- H001 아파트
  use_time      text,
  parking_free  text,
  limit_yn      text,
  limit_detail  text,
  del_yn        text,
  first_seen_at timestamptz not null default now(),
  last_seen_at  timestamptz not null default now()
);
create index if not exists station_complex_idx on public.station (complex_id);
create index if not exists station_zscode_idx  on public.station (zscode, kind_detail);

-- 충전기 (statId + chgerId)
create table if not exists public.charger (
  stat_id       text not null references public.station (stat_id),
  chger_id      text not null,                -- 충전기ID (앞자리 0 유지 → text)
  chger_type    text,                         -- 02 AC완속, 04 DC콤보 ...
  output_kw     int,
  method        text,
  power_type    text,
  install_year  int,
  floor_num     text,                         -- 원본에 '지상1층' 같은 글자도 있어 text
  floor_type    text,
  maker         text,
  del_yn        text,
  first_seen_at timestamptz not null default now(),
  last_seen_at  timestamptz not null default now(),
  primary key (stat_id, chger_id)
);

-- 충전기 상태 코드
create table if not exists public.stat_code (
  stat      text primary key,
  name      text not null,
  category  text not null check (category in ('charging', 'idle', 'fault', 'unknown'))
);
insert into public.stat_code (stat, name, category) values
  ('1', '통신이상',   'fault'),
  ('2', '충전대기',   'idle'),
  ('3', '충전중',     'charging'),
  ('4', '운영중지',   'fault'),
  ('5', '점검중',     'fault'),
  ('9', '상태미확인', 'unknown')
on conflict (stat) do nothing;

-- ---------------------------------------------------------------------
-- 2. 수집 (원본 그대로)
-- ---------------------------------------------------------------------

-- 수집 실행 기록: 어느 시간대를 놓쳤는지 확인하는 용도
create table if not exists public.collection_run (
  run_id       bigint generated always as identity primary key,
  api          text not null check (api in ('info', 'status')),  -- getChargerInfo / getChargerStatus
  zscode       text,
  started_at   timestamptz not null,
  finished_at  timestamptz,
  period_min   int,                           -- status 호출의 period 값
  total_count  int,
  fetched      int,
  inserted     int,                           -- 저장하려고 보낸 행 수 (이미 있던 행은 DB가 무시)
  ok           boolean not null,
  error        text
);
create index if not exists collection_run_started_idx on public.collection_run (api, started_at);

-- 상태 이벤트: API 가 준 한 줄 = 한 행. 충전기 마스터보다 먼저 들어올 수 있어 외래키는 걸지 않음
create table if not exists public.status_event (
  event_id     bigint generated always as identity primary key,
  stat_id      text not null,
  chger_id     text not null,
  stat         text not null,                 -- stat_code.stat
  stat_upd_dt  timestamptz not null,          -- 상태갱신일시
  last_tsdt    timestamptz,                   -- 마지막 충전 시작
  last_tedt    timestamptz,                   -- 마지막 충전 종료
  now_tsdt     timestamptz,                   -- 현재 충전 시작
  source       text not null check (source in ('info', 'status')),
  run_id       bigint references public.collection_run (run_id),
  collected_at timestamptz not null default now(),
  unique (stat_id, chger_id, stat_upd_dt, stat)
);
create index if not exists status_event_upd_idx on public.status_event (stat_upd_dt);

-- ---------------------------------------------------------------------
-- 3. 가공 (status_event 에서 계산해서 채움)
-- ---------------------------------------------------------------------

-- 충전 1건 = 1행  ← 기기별 사용시간의 기준
-- 수집을 놓쳐도 다음 이벤트의 last_tsdt/last_tedt 로 대부분 복구된다.
create table if not exists public.charging_session (
  stat_id   text not null,
  chger_id  text not null,
  start_at  timestamptz not null,
  end_at    timestamptz,                      -- null = 충전 진행 중
  primary key (stat_id, chger_id, start_at),
  foreign key (stat_id, chger_id) references public.charger (stat_id, chger_id),
  check (end_at is null or end_at >= start_at)
);
create index if not exists charging_session_time_idx on public.charging_session (start_at, end_at);

-- 상태 구간: 한 상태가 이어진 기간 (고장률 계산용)
create table if not exists public.status_interval (
  stat_id   text not null,
  chger_id  text not null,
  stat      text not null references public.stat_code (stat),
  start_at  timestamptz not null,
  end_at    timestamptz,                      -- null = 현재 상태
  primary key (stat_id, chger_id, start_at),
  foreign key (stat_id, chger_id) references public.charger (stat_id, chger_id)
);
create index if not exists status_interval_time_idx on public.status_interval (start_at, end_at);

-- 단지 × 1시간 집계: 최근 4주 히트맵용. maintain_usage() 가 35일 지난 행을 지운다.
-- (지워도 원본 charging_session·status_interval 이 남아 있어 언제든 다시 계산 가능)
create table if not exists public.usage_hourly (
  complex_id     bigint not null references public.apt_complex (complex_id),
  hour_start     timestamptz not null,        -- 정시 (KST 기준 시각을 timestamptz 로 저장)
  charger_count  int not null,                -- 그 시각에 등록돼 있던 충전기 수
  charging_min   numeric(10,2) not null,      -- 충전기별 충전 분의 합
  fault_min      numeric(10,2) not null,      -- 충전기별 고장 상태 분의 합
  primary key (complex_id, hour_start)
);

-- 단지 × 월 집계: usage_hourly 를 지우기 전에 월 단위로 옮겨 영구 보관 (가동률·고장률용)
create table if not exists public.usage_monthly (
  complex_id       bigint not null references public.apt_complex (complex_id),
  month            date   not null,           -- 그달 1일 (KST)
  charger_minutes  numeric(14,2) not null,    -- Σ(충전기 수 × 60분) = 가동률·고장률의 분모
  charging_min     numeric(14,2) not null,
  fault_min        numeric(14,2) not null,
  hours_counted    int not null,              -- 집계된 시간 수 (수집이 빠진 시간은 적게 나옴)
  updated_at       timestamptz not null default now(),
  primary key (complex_id, month)
);

-- ---------------------------------------------------------------------
-- 4. 가공 함수 (수집 직후 또는 하루 몇 번 호출)
-- ---------------------------------------------------------------------

-- 4-1. 이벤트 → 충전 세션
create or replace function public.refresh_charging_sessions(p_since timestamptz)
returns int language plpgsql as $$
declare n int;
begin
  with src as (
    -- 끝난 충전: last_tsdt ~ last_tedt (충전 중일 때는 last_tedt 가 이전 충전의 종료라 시작보다 빠름 → 제외)
    select stat_id, chger_id, last_tsdt as start_at, last_tedt as end_at
      from public.status_event
     where stat_upd_dt >= p_since and last_tsdt is not null and last_tedt is not null
       and last_tedt >= last_tsdt
    union all
    -- 진행 중 충전: now_tsdt ~
    select stat_id, chger_id, now_tsdt, null
      from public.status_event
     where stat_upd_dt >= p_since and now_tsdt is not null and stat = '3'
  ), dedup as (
    select stat_id, chger_id, start_at, max(end_at) as end_at
      from src group by 1, 2, 3
  )
  insert into public.charging_session (stat_id, chger_id, start_at, end_at)
  select d.stat_id, d.chger_id, d.start_at, d.end_at
    from dedup d
    join public.charger c using (stat_id, chger_id)
  on conflict (stat_id, chger_id, start_at)
  do update set end_at = coalesce(excluded.end_at, public.charging_session.end_at);
  get diagnostics n = row_count;

  -- 종료 이벤트를 놓쳐 열린 채 남은 세션 닫기
  --  ① 나중 이벤트의 last_tedt (충전 중 이벤트의 last_tedt = 직전 충전의 종료 시각)
  --  ② 그다음 충전의 시작 시각
  -- 둘 중 빠른 쪽을 종료로 본다.
  update public.charging_session cs
     set end_at = x.end_at
    from (select o.stat_id, o.chger_id, o.start_at,
                 least((select min(e.last_tedt) from public.status_event e
                         where e.stat_id = o.stat_id and e.chger_id = o.chger_id
                           and e.last_tedt >= o.start_at),
                       (select min(nx.start_at) from public.charging_session nx
                         where nx.stat_id = o.stat_id and nx.chger_id = o.chger_id
                           and nx.start_at > o.start_at)) as end_at
            from public.charging_session o
           where o.end_at is null) x
   where cs.stat_id = x.stat_id and cs.chger_id = x.chger_id and cs.start_at = x.start_at
     and x.end_at is not null;
  return n;
end $$;

-- 4-2. 이벤트 → 상태 구간 (p_since 이후 구간을 다시 만든다)
create or replace function public.refresh_status_intervals(p_since timestamptz)
returns int language plpgsql as $$
declare n int;
begin
  delete from public.status_interval where start_at >= p_since;
  with seed as (
    -- p_since 에 걸쳐 있는 기존 구간을 첫 행으로 둔다. 그래야 같은 상태가 이어질 때 그 구간을 늘리고,
    -- 새 구간을 따로 열지 않는다. (예전처럼 p_since 직전 '이벤트'로 시작하면, 그 이벤트가 상태는 그대로이고
    -- 시각만 바뀐 것일 때 같은 상태의 구간이 하나 더 열리고 앞 구간은 열린 채 남았다)
    select c.stat_id, c.chger_id, si.stat, si.start_at as stat_upd_dt
      from public.charger c
      cross join lateral (
        select x.stat, x.start_at from public.status_interval x
         where x.stat_id = c.stat_id and x.chger_id = c.chger_id and x.start_at < p_since
         order by x.start_at desc limit 1) si
  ), ev as (
    select stat_id, chger_id, stat, stat_upd_dt from seed
    union all
    select e.stat_id, e.chger_id, e.stat, e.stat_upd_dt
      from public.status_event e
     where e.stat_upd_dt >= p_since
        -- 아직 구간이 없는 충전기는 p_since 직전의 마지막 이벤트에서 시작한다
        or (e.stat_upd_dt = (select max(e2.stat_upd_dt) from public.status_event e2
                              where e2.stat_id = e.stat_id and e2.chger_id = e.chger_id
                                and e2.stat_upd_dt < p_since)
            and not exists (select 1 from seed s where s.stat_id = e.stat_id and s.chger_id = e.chger_id))
  ), seq as (
    select stat_id, chger_id, stat, stat_upd_dt,
           lag(stat)  over w as prev_stat,
           lead(stat_upd_dt) over w as next_at
      from (select distinct on (stat_id, chger_id, stat_upd_dt) * from ev
             order by stat_id, chger_id, stat_upd_dt, stat) x
    window w as (partition by stat_id, chger_id order by stat_upd_dt)
  ), starts as (
    -- 같은 상태가 연달아 오면 하나의 구간으로 합침
    select stat_id, chger_id, stat, stat_upd_dt as start_at
      from seq where prev_stat is distinct from stat
  ), ranged as (
    select s.*, lead(start_at) over (partition by stat_id, chger_id order by start_at) as end_at
      from starts s
  )
  insert into public.status_interval (stat_id, chger_id, stat, start_at, end_at)
  select r.stat_id, r.chger_id, r.stat, r.start_at, r.end_at
    from ranged r
    join public.charger c using (stat_id, chger_id)
    join public.stat_code sc on sc.stat = r.stat
  on conflict (stat_id, chger_id, start_at)
  do update set stat = excluded.stat, end_at = excluded.end_at;
  get diagnostics n = row_count;
  return n;
end $$;

-- 4-3. 세션·구간 → 단지 × 시간 집계
create or replace function public.refresh_usage_hourly(p_from timestamptz, p_to timestamptz)
returns int language plpgsql as $$
declare n int;
begin
  with hours as (
    select h as hour_start, h + interval '1 hour' as hour_end
      from generate_series(date_trunc('hour', p_from), date_trunc('hour', p_to) - interval '1 hour',
                           interval '1 hour') h
  ), cnt as (
    select s.complex_id, h.hour_start, count(*) as charger_count
      from hours h
      join public.charger c on c.first_seen_at < h.hour_end and coalesce(c.del_yn, 'N') <> 'Y'
      join public.station s on s.stat_id = c.stat_id and s.complex_id is not null
     group by 1, 2
  ), chg as (
    select s.complex_id, h.hour_start,
           sum(extract(epoch from least(coalesce(cs.end_at, now()), h.hour_end)
                                - greatest(cs.start_at, h.hour_start)) / 60) as mins
      from hours h
      join public.charging_session cs
        on cs.start_at < h.hour_end and coalesce(cs.end_at, now()) > h.hour_start
      join public.station s on s.stat_id = cs.stat_id and s.complex_id is not null
     group by 1, 2
  ), flt as (
    select s.complex_id, h.hour_start,
           sum(extract(epoch from least(coalesce(si.end_at, now()), h.hour_end)
                                - greatest(si.start_at, h.hour_start)) / 60) as mins
      from hours h
      join public.status_interval si
        on si.start_at < h.hour_end and coalesce(si.end_at, now()) > h.hour_start
      join public.stat_code sc on sc.stat = si.stat and sc.category = 'fault'
      join public.station s on s.stat_id = si.stat_id and s.complex_id is not null
     group by 1, 2
  )
  insert into public.usage_hourly (complex_id, hour_start, charger_count, charging_min, fault_min)
  select cnt.complex_id, cnt.hour_start, cnt.charger_count,
         least(coalesce(chg.mins, 0), cnt.charger_count * 60),
         least(coalesce(flt.mins, 0), cnt.charger_count * 60)
    from cnt
    left join chg using (complex_id, hour_start)
    left join flt using (complex_id, hour_start)
  on conflict (complex_id, hour_start) do update
     set charger_count = excluded.charger_count,
         charging_min  = excluded.charging_min,
         fault_min     = excluded.fault_min;
  get diagnostics n = row_count;
  return n;
end $$;

-- 4-4. 월 집계로 옮기고 오래된 시간 집계 지우기 (하루 1번, info 수집 때 호출)
--   · 보관 기간 안에 시작한 달 = 그달 전체가 아직 usage_hourly 에 있으므로 다시 계산해 덮어씀
--   · 그보다 오래된 달 = 이미 확정된 값이므로 월 집계에 없을 때만 넣음 (처음 도입할 때 대비)
--   · p_keep_days 는 33 이상이어야 한 달 전체가 지워지기 전에 확정된다 (기본 35)
create or replace function public.maintain_usage(p_keep_days int default 35, p_now timestamptz default now())
returns jsonb language plpgsql as $$
declare
  v_cutoff  timestamptz := p_now - make_interval(days => p_keep_days);
  v_cut_kst timestamp   := v_cutoff at time zone 'Asia/Seoul';
  n_up int; n_new int; n_del int;
begin
  if p_keep_days < 33 then
    raise exception 'p_keep_days 는 33 이상이어야 합니다 (받은 값 %)', p_keep_days;
  end if;

  with m as (
    select complex_id,
           date_trunc('month', hour_start at time zone 'Asia/Seoul')::date as month,
           sum(charger_count * 60) as charger_minutes,
           sum(charging_min) as charging_min,
           sum(fault_min) as fault_min,
           count(*) as hours_counted
      from public.usage_hourly
     group by 1, 2
  )
  insert into public.usage_monthly (complex_id, month, charger_minutes, charging_min, fault_min, hours_counted)
  select complex_id, month, charger_minutes, charging_min, fault_min, hours_counted
    from m where month >= v_cut_kst
  on conflict (complex_id, month) do update
     set charger_minutes = excluded.charger_minutes, charging_min = excluded.charging_min,
         fault_min = excluded.fault_min, hours_counted = excluded.hours_counted, updated_at = now();
  get diagnostics n_up = row_count;

  insert into public.usage_monthly (complex_id, month, charger_minutes, charging_min, fault_min, hours_counted)
  select complex_id,
         date_trunc('month', hour_start at time zone 'Asia/Seoul')::date,
         sum(charger_count * 60), sum(charging_min), sum(fault_min), count(*)
    from public.usage_hourly
   where date_trunc('month', hour_start at time zone 'Asia/Seoul') < v_cut_kst
   group by 1, 2
  on conflict (complex_id, month) do nothing;
  get diagnostics n_new = row_count;

  delete from public.usage_hourly where hour_start < v_cutoff;
  get diagnostics n_del = row_count;

  return jsonb_build_object('months_updated', n_up, 'months_added', n_new, 'hourly_deleted', n_del);
end $$;

-- 4-5. 기간·간격을 정해 원본에서 히트맵 계산
--   p_from, p_to : 기간 (KST 로 해석, p_to 는 포함 안 함)  예) '2027-01-01', '2027-04-01'
--   p_slot_minutes : 칸 크기(분). 1440 을 나누어떨어지게 (5, 10, 15, 20, 30, 60, 120 …)
--   p_complex_id : 단지 하나만 볼 때. null 이면 모든 단지 (기간이 길면 오래 걸림)
--   사용률 = 충전 중이던 분 ÷ (그 칸에 있던 충전기 수 × 칸 분), 같은 요일·시각 칸끼리 합산
create or replace function public.complex_heatmap(
    p_from timestamp, p_to timestamp, p_slot_minutes int default 60, p_complex_id bigint default null)
returns table (complex_id bigint, dow int, slot_start time, usage_pct numeric, fault_pct numeric, slots_counted bigint)
language plpgsql stable as $$
declare
  v_step interval := make_interval(mins => p_slot_minutes);
begin
  if p_slot_minutes < 1 or 1440 % p_slot_minutes <> 0 then
    raise exception 'p_slot_minutes 는 1440(하루)을 나누어떨어지는 값이어야 합니다 (받은 값 %)', p_slot_minutes;
  end if;
  if p_to <= p_from then
    raise exception 'p_to 가 p_from 보다 커야 합니다';
  end if;

  return query
  with ch as (       -- 대상 충전기와, 그 충전기를 셀 수 있는 시작 시각(처음 본 때 이후)
    select s.complex_id as cid, greatest(p_from, c.first_seen_at at time zone 'Asia/Seoul') as win_start
      from public.charger c
      join public.station s on s.stat_id = c.stat_id
     where s.complex_id is not null and coalesce(c.del_yn, 'N') <> 'Y'
       and (p_complex_id is null or s.complex_id = p_complex_id)
       and c.first_seen_at at time zone 'Asia/Seoul' < p_to
  ), grp as (        -- 같은 단지·같은 시작 시각의 충전기 수 (보통 단지당 1~2줄)
    select cid, win_start, count(*) as n from ch group by 1, 2
  ), slots as (
    select g as s from generate_series(p_from::date::timestamp, p_to - v_step, v_step) g
     where g >= p_from
  ), ws as (         -- 시작 시각별로 요일·시각 칸이 몇 번 있었는지
    select w.win_start, extract(isodow from sl.s)::int as d, sl.s::time as t, count(*) as k
      from (select distinct win_start from grp) w
      join slots sl on sl.s >= w.win_start
     group by 1, 2, 3
  ), den as (        -- 분모: Σ 충전기 수 × 칸 수 × 칸 분
    select g.cid, ws.d, ws.t, sum(g.n * ws.k) * p_slot_minutes as cap_min, max(ws.k)::bigint as k
      from grp g join ws on ws.win_start = g.win_start
     group by 1, 2, 3
  ), spans as (      -- 충전 구간(kind 1)과 고장 구간(kind 2)을 기간 안으로 자름
    select st.complex_id as cid, 1 as kind,
           greatest(cs.start_at at time zone 'Asia/Seoul', p_from) as a,
           least(coalesce(cs.end_at, now()) at time zone 'Asia/Seoul', p_to) as b
      from public.charging_session cs
      join public.station st on st.stat_id = cs.stat_id
     where st.complex_id is not null and (p_complex_id is null or st.complex_id = p_complex_id)
       and cs.start_at at time zone 'Asia/Seoul' < p_to
       and coalesce(cs.end_at, now()) at time zone 'Asia/Seoul' > p_from
    union all
    select st.complex_id, 2,
           greatest(si.start_at at time zone 'Asia/Seoul', p_from),
           least(coalesce(si.end_at, now()) at time zone 'Asia/Seoul', p_to)
      from public.status_interval si
      join public.stat_code sc on sc.stat = si.stat and sc.category = 'fault'
      join public.station st on st.stat_id = si.stat_id
     where st.complex_id is not null and (p_complex_id is null or st.complex_id = p_complex_id)
       and si.start_at at time zone 'Asia/Seoul' < p_to
       and coalesce(si.end_at, now()) at time zone 'Asia/Seoul' > p_from
  ), pieces as (     -- 구간을 칸 단위로 잘라 칸마다 겹친 분
    select sp.cid, sp.kind, x.s,
           extract(epoch from least(sp.b, x.s + v_step) - greatest(sp.a, x.s)) / 60 as mins
      from spans sp
      cross join lateral generate_series(
             date_trunc('day', sp.a)
               + floor(extract(epoch from sp.a - date_trunc('day', sp.a)) / 60 / p_slot_minutes)
                 * v_step,
             sp.b - interval '1 microsecond', v_step) as x(s)
     where sp.b > sp.a
  ), num as (
    select pc.cid, extract(isodow from pc.s)::int as d, pc.s::time as t,
           sum(pc.mins) filter (where pc.kind = 1) as chg,
           sum(pc.mins) filter (where pc.kind = 2) as flt
      from pieces pc
     group by 1, 2, 3
  )
  select den.cid, den.d, den.t,
         round(100 * coalesce(num.chg, 0) / nullif(den.cap_min, 0), 1),
         round(100 * coalesce(num.flt, 0) / nullif(den.cap_min, 0), 1),
         den.k
    from den
    left join num on num.cid = den.cid and num.d = den.d and num.t = den.t
   order by 1, 2, 3;
end $$;

-- ---------------------------------------------------------------------
-- 5. 화면용 뷰
-- ---------------------------------------------------------------------

-- 요일 × 시간 사용률 (최근 4주 평균). dow: 1=월 … 7=일, 시간은 KST
create or replace view public.v_complex_heatmap with (security_invoker = true) as
select complex_id,
       extract(isodow from hour_start at time zone 'Asia/Seoul')::int as dow,
       extract(hour   from hour_start at time zone 'Asia/Seoul')::int as hour,
       round(100 * sum(charging_min) / nullif(sum(charger_count) * 60, 0), 1) as usage_pct,
       count(*) as weeks_counted
  from public.usage_hourly
 where hour_start >= now() - interval '28 days'
 group by 1, 2, 3;

-- 월별 가동률·고장률 (KST 달 기준, usage_monthly 에서 — 시간 집계를 지워도 남는다)
-- 이번 달은 maintain_usage() 가 하루 1번 갱신하므로 최대 하루 늦다
create or replace view public.v_complex_monthly with (security_invoker = true) as
select complex_id,
       to_char(month, 'YYYY-MM') as month,
       round(100 * charging_min / nullif(charger_minutes, 0), 1) as utilization_pct,
       round(100 * fault_min    / nullif(charger_minutes, 0), 1) as fault_pct,
       hours_counted::bigint as hours_counted
  from public.usage_monthly;

-- ---------------------------------------------------------------------
-- 6. 보안: service_role 키로만 읽고 쓰기 (정책을 만들지 않으면 anon 접근 불가)
-- ---------------------------------------------------------------------
alter table public.operator         enable row level security;
alter table public.apt_complex      enable row level security;
alter table public.complex_address  enable row level security;
alter table public.station          enable row level security;
alter table public.charger          enable row level security;
alter table public.stat_code        enable row level security;
alter table public.collection_run   enable row level security;
alter table public.status_event     enable row level security;
alter table public.charging_session enable row level security;
alter table public.status_interval  enable row level security;
alter table public.usage_hourly     enable row level security;
alter table public.usage_monthly    enable row level security;

-- 가공 함수는 service_role(수집 프로그램)만 호출
revoke execute on function public.refresh_charging_sessions(timestamptz)            from public, anon, authenticated;
revoke execute on function public.refresh_status_intervals(timestamptz)             from public, anon, authenticated;
revoke execute on function public.refresh_usage_hourly(timestamptz, timestamptz)    from public, anon, authenticated;
grant  execute on function public.refresh_charging_sessions(timestamptz)            to service_role;
grant  execute on function public.refresh_status_intervals(timestamptz)             to service_role;
grant  execute on function public.refresh_usage_hourly(timestamptz, timestamptz)    to service_role;
revoke execute on function public.maintain_usage(int, timestamptz)                   from public, anon, authenticated;
revoke execute on function public.complex_heatmap(timestamp, timestamp, int, bigint) from public, anon, authenticated;
grant  execute on function public.maintain_usage(int, timestamptz)                   to service_role;
grant  execute on function public.complex_heatmap(timestamp, timestamp, int, bigint) to service_role;

-- ---------------------------------------------------------------------
-- 7. 이전 버전(charger_status_events)에 쌓인 데이터가 있으면 옮겨 담기 (여러 번 실행해도 안전)
--    옮긴 뒤 이전 표가 필요 없으면:  drop table public.charger_status_events, public.collection_runs;
-- ---------------------------------------------------------------------
do $$
begin
  if to_regclass('public.charger_status_events') is not null then
    insert into public.status_event (stat_id, chger_id, stat, stat_upd_dt, last_tsdt, last_tedt, now_tsdt, source, collected_at)
    select stat_id, chger_id, stat, stat_upd_dt, last_tsdt, last_tedt, now_tsdt, 'status', collected_at
      from public.charger_status_events
     where stat is not null
    on conflict (stat_id, chger_id, stat_upd_dt, stat) do nothing;
  end if;
end $$;

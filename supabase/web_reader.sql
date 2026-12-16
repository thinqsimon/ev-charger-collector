-- 웹앱 전용 읽기 계정 web_reader
-- schema.sql 다음에 실행. 여러 번 실행해도 안전합니다.
--
-- 웹앱 서버(FastAPI)는 이 계정으로 접속해 읽기만 합니다. 쓰기·가공 함수 권한은 없습니다.
-- 비밀번호는 이 파일에 넣지 않습니다. 계정을 만든 뒤 따로 설정하세요:
--   alter role web_reader with login password '...';
-- 접속: Session pooler, 사용자 이름은 web_reader.<project-ref>

do $$
begin
  if not exists (select from pg_roles where rolname = 'web_reader') then
    create role web_reader nologin;
  end if;
end $$;

alter role web_reader set statement_timeout = '20s';   -- 무거운 조회가 DB 를 오래 붙잡지 않도록
alter role web_reader set default_transaction_read_only = on;

grant usage on schema public to web_reader;

-- 읽을 표·뷰. 모든 표에 RLS 가 켜져 있으므로 select 정책도 함께 만든다 (anon·authenticated 는 계속 막힘)
do $$
declare
  t text;
begin
  foreach t in array array['operator', 'apt_complex', 'complex_address', 'station', 'charger', 'stat_code',
                           'collection_run', 'status_event', 'charging_session', 'status_interval',
                           'usage_hourly', 'usage_monthly']
  loop
    execute format('grant select on public.%I to web_reader', t);
    if not exists (select from pg_policies
                    where schemaname = 'public' and tablename = t and policyname = 'web_reader_select') then
      execute format('create policy web_reader_select on public.%I for select to web_reader using (true)', t);
    end if;
  end loop;
end $$;

grant select on public.v_complex_heatmap, public.v_complex_monthly to web_reader;
grant execute on function public.complex_heatmap(timestamp, timestamp, int, bigint) to web_reader;

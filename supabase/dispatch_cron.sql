-- Supabase 에서 GitHub Actions 수집을 실행시킨다: 상태(collect-status) 5분마다, 목록(collect-info) 매일. 선택 사항.
-- GitHub 의 예약 실행(schedule)은 몇 분~수십 분 늦거나 빠질 수 있어서, 시간은 Supabase(pg_cron)가 맞추고
-- 실제 수집은 지금처럼 GitHub Actions 의 collect.py 가 한다.
--
-- 준비: 이 저장소의 Actions 만 실행할 수 있는 GitHub fine-grained 토큰을 Vault 에 'github_dispatch_token' 으로 저장
--       (scripts/set-dispatch-token.sh). 토큰이 없으면 아무 요청도 보내지 않는다.
-- 여러 번 실행해도 안전합니다.

create extension if not exists pg_net with schema extensions;
create extension if not exists pg_cron with schema pg_catalog;

-- GitHub workflow_dispatch 요청을 보낸다. 반환: pg_net 요청 ID (토큰이 없으면 null)
create or replace function public.dispatch_collector(
    p_workflow text default 'collect-status.yml',
    p_repo     text default 'thinqsimon/ev-charger-collector',
    p_ref      text default 'main')
returns bigint
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_token text;
begin
  select decrypted_secret into v_token
    from vault.decrypted_secrets where name = 'github_dispatch_token';
  if v_token is null then
    raise notice 'Vault 에 github_dispatch_token 이 없어 실행 요청을 보내지 않습니다';
    return null;
  end if;
  return net.http_post(
    url := format('https://api.github.com/repos/%s/actions/workflows/%s/dispatches', p_repo, p_workflow),
    headers := jsonb_build_object(
      'Authorization', 'Bearer ' || v_token,
      'Accept', 'application/vnd.github+json',
      'X-GitHub-Api-Version', '2022-11-28',
      'User-Agent', 'ev-charger-collector-cron',
      'Content-Type', 'application/json'),
    body := jsonb_build_object('ref', p_ref),
    timeout_milliseconds := 10000);
end $$;

revoke execute on function public.dispatch_collector(text, text, text) from public, anon, authenticated;

-- 최근 실행 요청 결과 확인용 (GitHub 는 성공하면 204)
create or replace view public.v_dispatch_log with (security_invoker = true) as
select r.id, r.created, r.status_code, left(r.content, 300) as content, r.error_msg
  from net._http_response r
 order by r.id desc;
revoke all on public.v_dispatch_log from public, anon, authenticated;

-- 일정 (pg_cron 은 UTC 기준. 같은 이름으로 다시 실행하면 일정만 바뀐다)
-- 상태: 5분마다
select cron.schedule('dispatch-collect-status', '*/5 * * * *',
                     $$select public.dispatch_collector('collect-status.yml')$$);
-- 목록·월 집계: 매일 04:37 KST (= 19:37 UTC)
select cron.schedule('dispatch-collect-info', '37 19 * * *',
                     $$select public.dispatch_collector('collect-info.yml')$$);
-- 정리: pg_cron 실행 기록은 스스로 지워지지 않아(하루 약 290줄) 7일 지난 것을 매일 지운다.
--       GitHub 요청 결과(net._http_response)는 pg_net 이 6시간 뒤 자동으로 지운다.
select cron.schedule('cleanup-cron-history', '15 19 * * *',
                     $$delete from cron.job_run_details where end_time < now() - interval '7 days'$$);

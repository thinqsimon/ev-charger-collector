#!/usr/bin/env bash
# GitHub 실행 토큰을 Supabase Vault 에 저장한다 (supabase/dispatch_cron.sql 용). 토큰은 화면·파일에 남지 않는다.
#
# 준비: npx supabase@latest login
# 실행: bash scripts/set-dispatch-token.sh            (토큰을 바꿀 때도 같은 명령)
#
# 토큰 만들기: https://github.com/settings/personal-access-tokens/new
#   Repository access: Only select repositories → 이 저장소
#   Permissions → Repository → Actions: Read and write   (그 밖에는 주지 않는다)
set -euo pipefail

REPO="${GITHUB_REPO:-thinqsimon/ev-charger-collector}"
REF="${SUPABASE_PROJECT_REF:-ypxjuttemhjeppskuyxo}"

read -rsp "GitHub 토큰 붙여넣기 (화면에 안 보임): " TOKEN
echo
if [[ ! "$TOKEN" =~ ^github_pat_[A-Za-z0-9_]+$ ]]; then
  echo "fine-grained 토큰(github_pat_ 로 시작)이 아닙니다." >&2
  exit 1
fi

code=$(curl -s -o /dev/null -w '%{http_code}' \
  -H "Authorization: Bearer $TOKEN" -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/$REPO/actions/workflows")
if [[ "$code" != "200" ]]; then
  echo "토큰으로 $REPO 의 Actions 를 읽을 수 없습니다 (HTTP $code). 저장소 선택과 Actions 권한을 확인하세요." >&2
  exit 1
fi

SQL="do \$\$
declare v_id uuid;
begin
  select id into v_id from vault.secrets where name = 'github_dispatch_token';
  if v_id is null then
    perform vault.create_secret('$TOKEN', 'github_dispatch_token', 'GitHub Actions 실행 토큰 ($REPO)');
  else
    perform vault.update_secret(v_id, '$TOKEN');
  end if;
end \$\$;"

if npx -y supabase@latest db query --remote="$REF" --yes "$SQL" >/dev/null; then
  echo "Supabase Vault 에 저장했습니다. 5분 안에 GitHub Actions 에 실행이 잡히는지 확인하세요."
else
  echo "저장하지 못했습니다. 'npx supabase@latest login' 상태를 확인하세요." >&2
  exit 1
fi

-- 2026-12 베타 피드백 테이블 (이슈 #30, 24a) — 운영(Supabase)용
--
-- feedback 테이블과 도배 방지 조회용 인덱스를 만들고, RLS 를 켠다 (정책은 만들지 않는다).
-- - user_id 는 users(id) 를 참조하고, 탈퇴(users 삭제) 시 피드백도 함께 지워진다 (ON DELETE CASCADE)
-- - email 은 보낸 시점의 가입 이메일 (요청 값이 아니라 토큰 사용자 기준, 답장용)
-- - content 는 앞뒤 공백을 제거한 1~2000자 (API 에서 검사하고 DB 에서도 CHECK 로 막는다)
-- - IF NOT EXISTS 라서 여러 번 실행해도 안전하다. 기존 데이터는 수정하지 않는다
--
-- RLS (정책 없음):
-- - 목적: Supabase 의 공개 API(anon / authenticated 역할)로 이 테이블을 읽거나 쓸 수 없게 막는다
-- - 백엔드 서버는 테이블 소유자 권한으로 접속하므로 RLS 의 영향을 받지 않는다 (정책 없이도 정상 동작)
--
-- ⚠️ 앱 시작 시 SQLAlchemy create_all 이 없는 테이블을 RLS 없이 자동으로 만들 수 있다.
--    그래서 이 SQL 을 코드 배포(main 머지)보다 먼저 실행한다.
--    이미 create_all 로 테이블이 만들어졌다면, 이 파일을 그대로 실행해도 된다
--    (CREATE 는 건너뛰고 인덱스·RLS 만 적용된다). RLS 한 줄만 따로 실행해도 된다.
--
-- 실행 순서 (사람이 직접): 베타 SQL → dev 머지(베타 배포) → 이 운영 SQL → main 머지(운영 배포)

BEGIN;

CREATE TABLE IF NOT EXISTS feedback (
  id           SERIAL PRIMARY KEY,
  user_id      INTEGER      NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  email        VARCHAR(100) NOT NULL,
  content      TEXT         NOT NULL
               CONSTRAINT ck_feedback_content_length CHECK (char_length(content) BETWEEN 1 AND 2000),
  app_version  VARCHAR(50),
  device_model VARCHAR(100),
  created_at   TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_feedback_id                  ON feedback (id);
CREATE INDEX IF NOT EXISTS ix_feedback_user_id_created_at  ON feedback (user_id, created_at);

-- 정책 없이 RLS 만 켠다 → 공개 API 역할은 모든 행에 접근 불가. 여러 번 실행해도 안전하다
ALTER TABLE feedback ENABLE ROW LEVEL SECURITY;

COMMIT;

-- 확인용 (선택):
-- SELECT relname, relrowsecurity FROM pg_class WHERE relname = 'feedback';   -- relrowsecurity = true
-- SELECT policyname FROM pg_policies WHERE tablename = 'feedback';          -- 0행 (정책 없음)
-- SELECT indexname FROM pg_indexes WHERE tablename = 'feedback';

-- 2026-12 베타 피드백 테이블 (이슈 #30, 24a) — 베타(OCI 내부 Docker Postgres)용
--
-- feedback 테이블과 도배 방지 조회용 인덱스를 만든다.
-- - user_id 는 users(id) 를 참조하고, 탈퇴(users 삭제) 시 피드백도 함께 지워진다 (ON DELETE CASCADE)
-- - email 은 보낸 시점의 가입 이메일 (요청 값이 아니라 토큰 사용자 기준, 답장용)
-- - content 는 앞뒤 공백을 제거한 1~2000자 (API 에서 검사하고 DB 에서도 CHECK 로 막는다)
-- - IF NOT EXISTS 라서 여러 번 실행해도 안전하다. 기존 데이터는 수정하지 않는다
-- - 베타 DB 는 외부 공개 API 가 없으므로 RLS 는 켜지 않는다 (운영용 파일과의 차이는 RLS 뿐)
--
-- ⚠️ 앱 시작 시 SQLAlchemy create_all 이 없는 테이블을 자동으로 만들 수 있다.
--    이 SQL 을 코드 배포보다 먼저 실행해 두면 정의(제약 이름·인덱스)가 이 파일과 같게 고정된다.
--
-- 실행 순서 (사람이 직접): 이 베타 SQL → dev 머지(베타 배포) → 운영 SQL → main 머지(운영 배포)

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

COMMIT;

-- 확인용 (선택):
-- SELECT column_name, data_type, is_nullable
--   FROM information_schema.columns
--  WHERE table_name = 'feedback'
--  ORDER BY ordinal_position;
-- SELECT indexname FROM pg_indexes WHERE tablename = 'feedback';

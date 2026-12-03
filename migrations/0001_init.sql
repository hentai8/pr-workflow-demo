-- 奖励分配记录。
CREATE TABLE reward_split (
    id          BIGSERIAL PRIMARY KEY,
    period      DATE        NOT NULL,
    total       NUMERIC(78, 0) NOT NULL,
    commission  NUMERIC(78, 0) NOT NULL,
    delegator   NUMERIC(78, 0) NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

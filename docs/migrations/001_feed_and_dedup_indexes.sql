-- For databases created before these were added to docs/schema.sql.
-- CONCURRENTLY avoids blocking writes and cannot run inside a transaction.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_projects_primary_contract ON projects (primary_contract);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_reports_created_at ON reports (created_at DESC);

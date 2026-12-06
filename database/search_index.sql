-- The FULLTEXT index that keyword search (GET /api/search) ranks with.
--
-- schema.sql creates it, so a database built from scratch already has it. A database restored
-- from the Cloud SQL export was dumped before the index existed, so run this file against it:
--
--   mysql -u <user> -p <database> < database/search_index.sql
--
-- Safe to run twice: it checks first and does nothing if the index is already there.

SET @have_ft := (
  SELECT COUNT(*) FROM information_schema.statistics
   WHERE table_schema = DATABASE()
     AND table_name   = 'CrashReport'
     AND index_name   = 'ft_report_reason'
);
SET @add_ft := IF(@have_ft = 0,
                  'ALTER TABLE CrashReport ADD FULLTEXT KEY ft_report_reason (reason)',
                  'DO 0');
PREPARE add_ft FROM @add_ft;
EXECUTE add_ft;
DEALLOCATE PREPARE add_ft;

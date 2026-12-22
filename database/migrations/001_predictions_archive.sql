-- Required by the Competition Reset button on /admin.
-- Run once per database, before deploying. Already applied to production
-- (lastmanstanding) on 2026-12-22; lastmanstanding-dev still needs it.
ALTER TABLE `predictions_archive`
  MODIFY COLUMN `PredictionCorrect` tinyint(1) DEFAULT NULL COMMENT '1=correct, 0=incorrect, 2=Exception',
  ADD COLUMN `ArchivedAt` datetime DEFAULT NULL COMMENT 'When the competition reset archived this row',
  ADD KEY `ArchivedAt` (`ArchivedAt`),
  ENGINE=InnoDB;

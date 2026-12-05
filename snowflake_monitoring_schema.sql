-- Run once as an administrator in the dedicated monitoring database.
CREATE TABLE dbo.SnowflakeMonitorHistory (
    history_id bigint IDENTITY(1,1) NOT NULL PRIMARY KEY,
    target_id nvarchar(128) COLLATE Latin1_General_100_BIN2 NOT NULL,
    collected_at_utc datetime2(0) NOT NULL,
    status varchar(8) NOT NULL,
    metrics_json nvarchar(max) NOT NULL
);
CREATE INDEX IX_SnowflakeMonitorHistory_Time
    ON dbo.SnowflakeMonitorHistory (collected_at_utc);
CREATE INDEX IX_SnowflakeMonitorHistory_TargetTime
    ON dbo.SnowflakeMonitorHistory (target_id, collected_at_utc DESC);

CREATE TABLE dbo.SnowflakeMonitorAlertState (
    target_id nvarchar(128) COLLATE Latin1_General_100_BIN2 NOT NULL PRIMARY KEY,
    last_notified_status varchar(8) NULL,
    last_notified_at_utc datetime2(0) NULL
);

-- 商品流转状态机：建表脚本（幂等，可重复执行）
-- 目标库由 src/db.py 的 DB_NAME 决定，默认 excel_import
-- 执行方式：python src/db.py --init

-- 0. 商品 ID 序列表：03_dim_product.product_id 非自增，用独立计数器分配
--    SELECT ... FOR UPDATE 在事务内取号，并发不会撞号
CREATE TABLE IF NOT EXISTS `product_id_seq` (
  `id` INT NOT NULL PRIMARY KEY CHECK (`id` = 1),
  `next_val` BIGINT NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='商品ID分配器';
INSERT IGNORE INTO `product_id_seq` (`id`, `next_val`) VALUES (1, 3001);

-- 1. 商品流转日志表：记录每次状态变更，可追溯
CREATE TABLE IF NOT EXISTS `product_status_log` (
  `log_id`       BIGINT AUTO_INCREMENT PRIMARY KEY,
  `product_id`   INT NOT NULL,
  `sku_code`     VARCHAR(64)  DEFAULT NULL,
  `from_status`  VARCHAR(32)  DEFAULT NULL COMMENT 'NULL 表示新建',
  `to_status`    VARCHAR(32)  NOT NULL,
  `qty_delta`    INT DEFAULT 0 COMMENT '库存变动：入库+50 / 售出-1',
  `event_id`     VARCHAR(128) NOT NULL COMMENT '幂等键',
  `event_type`   VARCHAR(64)  NOT NULL,
  `source`       VARCHAR(64)  DEFAULT NULL,
  `order_no`     VARCHAR(64)  DEFAULT NULL COMMENT '售出事件关联订单号',
  `warehouse`    VARCHAR(64)  DEFAULT NULL COMMENT '入仓事件关联仓库',
  `changed_at`   DATETIME NOT NULL,
  `created_at`   DATETIME DEFAULT CURRENT_TIMESTAMP,
  -- 幂等核心：同一 event_id 只能有一条日志，重投直接撞唯一键
  UNIQUE KEY `uq_event` (`event_id`),
  KEY `idx_product` (`product_id`),
  KEY `idx_time` (`changed_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='商品状态流转日志';

-- 2. 事件接收台账：即使流转失败（非法状态/库存不足）也留痕，便于排障和重放
CREATE TABLE IF NOT EXISTS `product_event_log` (
  `id`          BIGINT AUTO_INCREMENT PRIMARY KEY,
  `event_id`    VARCHAR(128) NOT NULL,
  `event_type`  VARCHAR(64)  NOT NULL,
  `source`      VARCHAR(64)  DEFAULT NULL,
  `payload`     TEXT,
  `result`      VARCHAR(32)  NOT NULL COMMENT 'success/duplicate/rejected/error',
  `error`       VARCHAR(128) DEFAULT NULL,
  `product_id`  INT DEFAULT NULL,
  `process_ms`  INT DEFAULT NULL COMMENT '应用侧处理耗时（毫秒），同一时钟源，避免跨时钟误差',
  `received_at` DATETIME DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY `uq_event` (`event_id`),
  KEY `idx_result` (`result`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='事件接收台账（含失败）';

-- 3. 商品表状态说明（仅注释，不改列定义，兼容现有数据）
-- 03_dim_product.status 现有值 on_sale，本系统扩展为三态：
--   producing  生产完成、待入仓
--   on_sale    已入仓、待售
--   sold       已售出（库存为 0）
ALTER TABLE `03_dim_product`
  MODIFY COLUMN `status` VARCHAR(32) NOT NULL DEFAULT 'producing'
  COMMENT '商品状态：producing/on_sale/sold';

-- 4. 建一张视图，方便平台和报表直接查各状态商品数
CREATE OR REPLACE VIEW `v_product_status_summary` AS
SELECT status, COUNT(*) AS product_count, SUM(stock_qty) AS total_stock
FROM `03_dim_product`
GROUP BY status;

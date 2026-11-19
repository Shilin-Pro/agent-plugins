# 采集监控

> 采集（把成功的查询存进知识库）失败时必须有痕迹。
> 之前这里是**全静默**的——正好漏掉过真实 bug。

## 为什么需要它

发现 bug 的过程很典型：

```
现象：缓存命中率很低，很多查询没被沉淀
排查：采集函数有 7 个裸 return，失败时什么都不记
根因：handle_chat 传的是 brief envelope，sql 字段已变成 "<str>"
      采集层拒绝了它，但没人知道
```

更糟的是：**我之前的修复是加了一句 `if sql.startswith("<"): return`** ——
看起来加了防护，实际是让静默失败变得更安静。

## 三层告警

| 层 | 触发 | 位置 |
|---|---|---|
| 1 | 写 harvest_log 表 | 每次尝试都记，含原因码 |
| 2 | stderr 打警告 | 失败时立刻 |
| 3 | 接口返回 health | `/api/kb/harvest`，可接告警系统 |

## 原因码（9 种）

| status | reason | 含义 | 该做什么 |
|---|---|---|---|
| ok | `stored` | 成功入库 | — |
| skip | `not_nl2s` | 不是查数插件 | 正常 |
| skip | `exec_failed` | 查询本身失败 | 看查询日志 |
| **fail** | `no_sql` | 插件没返回 sql | 查插件 |
| **fail** | `no_db` | 没有 db 参数 | 查参数传递 |
| **fail** | `placeholder` | 拿到 `<str>` | **说明传错了 envelope** |
| **fail** | `not_select` | sql 不含 SELECT | 查 guard |
| **fail** | `guard_failed` | 没过安全校验 | 可能是多语句 |
| **fail** | `exception` | 采集抛异常 | 看 detail |

`placeholder` 是这次 bug 的特征码。以后看到它出现，
就知道又是传了 brief envelope，不用重新排查一遍。

## 成功率怎么算

```
should_harvest = ok + fail      ← 分母只算该采集的
success_rate   = ok / should_harvest
healthy        = success_rate >= 99%
```

**skip 不算进分母**。否则用户问几句闲聊就会把成功率拉低，制造噪音。

## 实测捕获率

构造 8 种场景，确认每一种都被正确记录：

```
PASS 正常采集        ok   /stored
PASS 简报占位符      fail /placeholder
PASS 没返回 sql      fail /no_sql
PASS 没 db 参数      fail /no_db
PASS 不是 SELECT     fail /not_select
PASS 含多语句        fail /guard_failed
PASS 执行失败        skip /exec_failed
PASS 非 nl2s         skip /not_nl2s

捕获率: 8/8
```

## 告警实测

```
$ python test_alert.py
[采集失败] reason=placeholder question='测试失败场景'
           detail=拿到 '<str>' —— 说明调用方传的是 brief envelope 而不是 raw

统计: 成功率 75.0%  失败 1  健康 False
[采集告警] 最近 24h 有 1 次采集失败（成功率 75.0%）。详情: GET /api/kb/harvest
```

## 接口

```
GET /api/kb/harvest?days=7
{
  "days": 7,
  "total_attempts": 4,
  "ok": 3, "skip": 1, "fail": 0,
  "should_harvest": 3,
  "success_rate": 100.0,
  "healthy": true,
  "by_reason": [{"status":"ok","reason":"stored","n":3}],
  "recent_failures": []
}
```

## 前端页面

「采集监控」页（老板专享）显示：

| 卡片 | 内容 |
|---|---|
| 采集成功率 | 大数字 + 颜色（绿/红）|
| 成功 / 失败 / 跳过 | 分开计 |
| 按原因分布 | 每个原因码的次数 + 中文含义 |
| 最近失败 | 时间、问题、原因、详情 |

## 启动时自检

```
$ python -m platform_app.server
============================================================
agent 调度平台
============================================================
  地址: http://127.0.0.1:8800
  数据: .../platform.db
  采集健康: 成功率 100.0%（近 24h 失败 0 次）
  按 Ctrl+C 停止
```

失败数 > 0 时会多打一行警告。

## 数据表

```sql
harvest_log
  session_id / plugin / question
  status     ok | skip | fail
  reason     见原因码表
  detail     具体细节（截断 500 字）
  pattern_id 成功时入库的 pattern id
  elapsed_ms
  created_at
```

## 一句话

**监控的价值不是知道成功率，而是失败时知道为什么。**
没有原因码的监控等于没有监控——只知道数字掉了，还是不知道去哪修。
# 文档索引

> 本目录所有文档的一句话用途。回 [项目 README](../README.md) 看总览。

## 指南与说明

| 文档 | 用途 |
|---|---|
| [configuration.md](configuration.md) | 环境变量配置项说明:默认值、作用、影响范围与代码出处(file:line) |
| [deploy.md](deploy.md) | 本地 / VPS / 平台部署说明,含 `docker.sock` 挂载的安全提醒 |
| [database.md](database.md) | 演示数据库 `examples/ecommerce.db` 的生成方式与表结构 |
| [commands.md](commands.md) | Trae 斜杠命令备份(面板丢失时可从这里恢复) |

## 演示与截图

| 文档 | 用途 |
|---|---|
| [demo-script.md](demo-script.md) | 3 分钟演示剧本(让陌生人看懂自然语言 → 审批 → 沙箱 → 报告) |
| [screenshot-checklist.md](screenshot-checklist.md) | 截图拍摄清单(尺寸、脱敏、裁切规则) |

## 指标(脚本生成,勿手改)

| 文档 | 用途 |
|---|---|
| [metrics.md](metrics.md) | 指标快照(测试数 / eval / 运行 / 沙箱耗时 / token / 审批),由 `scripts/collect_metrics.py` 生成 |
| `metrics.json` | 同上的机器可读版本,供程序校验 |

## 验收与发布(历史记录,不手改数字)

| 文档 | 用途 |
|---|---|
| [acceptance-2026-11-30.md](acceptance-2026-11-30.md) | v0.2.0 验收报告:逐条用例结果与失败原因 |
| [release.md](release.md) | v0.2.0 发布基线(受验版本、分支、日期) |

## 对外材料

| 文档 | 用途 |
|---|---|
| [portfolio.md](portfolio.md) | 作品集一页(项目定位、角色、亮点) |
| [interview-notes.md](interview-notes.md) | 面试讲稿与高频追问 |

## 领域包文档

- [domains/ecommerce/README.md](../domains/ecommerce/README.md):电商领域包说明,并链接同目录下的
  [spec.md](../domains/ecommerce/spec.md)、[schema.md](../domains/ecommerce/schema.md)、
  [metrics.yaml](../domains/ecommerce/metrics.yaml)、[playbooks.md](../domains/ecommerce/playbooks.md)、
  [frameworks.md](../domains/ecommerce/frameworks.md)。

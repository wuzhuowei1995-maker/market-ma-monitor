# 六大标的 · 均线温度监控

**独立项目**：监控沪深300、中证500、创业板指、标普500、QQQ、中概互联ETF（513050）的 MA20 / MA60 / MA250 偏离率、历史百分位、定投阶段，以及历史同条件的未来收益中位数。与 SwipeWords 单词项目完全无关。

## 固定网页

https://wuzhuowei1995-maker.github.io/market-ma-monitor/

> 初次访问前，需要在 Settings → Pages → Build and deployment → Source 选择 **GitHub Actions**。首次工作流运行和发布成功后才有数据。

## 更新计划

GitHub Actions [Update and publish MA monitor](https://github.com/wuzhuowei1995-maker/market-ma-monitor/actions/workflows/update.yml)：

| 北京时间 | UTC 定时表达式 | 用途 |
| --- | --- | --- |
| 每天 07:30 | `30 23 * * *`（北京时间次日） | 抓取行情并发布 |
| 每天 16:00 | `0 8 * * *` | 抓取行情并发布 |

计划任务可能有延迟。页面展示每个标的最新交易日与数据计算时间；并非实时报价。

### 手动刷新

- **刷新页面数据**：网页重新读取已发布的 `data.json`，不会重新抓取行情。
- **手动重算行情**：进入 [Actions 工作流](https://github.com/wuzhuowei1995-maker/market-ma-monitor/actions/workflows/update.yml)，点击 **Run workflow**、选择 `main` 并运行。完成部署后再回网页点击刷新。

公开网页不能直接安全地执行有权限的 GitHub 工作流，不能在 HTML/JS 中硬编码 GitHub Token。

## 统计

- 沪深300、中证500、创业板指通过 BaoStock 从 2009 年开始请求日收盘价（具体起点依实际上市/接口而定）。
- 标普500 `^GSPC` 和 QQQ 用 Yahoo Finance 从 1997 年开始请求；QQQ 实际从 1999 年上市才有数据。
- 中概互联 ETF `513050` 用 AKShare 获取自 2017 年以来的场内前复权行情。
- MA250 历史百分位显示 `<80`、`≥80`、`≥85`、`≥90`、`≥95` 的**最高突破档**。
- “同口径历史”指 MA250 当前阈值区间与 MA60 当前温度区间的交集，未来收益为对应历史交易日未来 5、10、20、40、60、120 个交易日收益中位数。
- MA20 只展示，不进入同口径历史筛选。
- 定投提醒仅为分位档位提示，不记录实际扣款日，也不执行交易。QQQ低于5%、沪深300低于5%时频率尚未定义，显示待定。

**方法限制：** 全样本历史百分位对历史日期有前视偏差；连续交易日统计会产生重叠窗口。同口径收益属于描述性统计，不能当作无前视偏差的独立交易策略回测。QQQ 的复权价、标普500点位和 ETF 前复权价格不等价于同一种收益口径。

## 仓库文件

- `index.html`：GitHub Pages 单页界面。
- `refresh.py`：获取行情并计算统计结果。
- `data.json`：页面使用的最新数据（初始为空，首次运行后写入）。
- `.github/workflows/update.yml`：定时和手动更新及 Pages 直接发布。
- `requirements.txt`：固定 pandas/NumPy 的依赖列表。
- `.nojekyll`：关闭 Jekyll 内容处理。

工作流申请 `contents: write`、`pages: write`、`id-token: write`。如 JSON 提交失败，检查 Settings → Actions → General → Workflow permissions；如 Pages 发布失败，检查 Settings → Pages → Source 设置和 Actions 日志。

单个数据源失败时会尝试保留上一次成功数据并在页面警示。首次运行之前六个标的均无数据。

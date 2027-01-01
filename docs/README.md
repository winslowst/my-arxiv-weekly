<p align="center">
  <h1 align="center"><br><ins>MY-ARXIV-WEEKLY</ins><br>每周追踪 城市经济 / 金融学 / AI与经济学 / 企业创新</h1>
</p>

## 说明

本仓库由 [Vincentqyw/cv-arxiv-daily](https://github.com/Vincentqyw/cv-arxiv-daily) fork 而来，已改造为本人研究方向的论文追踪器：每天抓取 arXiv 新论文，每周一聚合多源期刊与工作论文元数据，去重并补全摘要后写入本地 Obsidian 研究库（默认不开启邮件推送）。

## Overview

- `daily_arxiv.py`：按 `config.yaml` 关键词每日抓取 arXiv 并生成 README / GitPage / 归档（全链路 UTF-8）。
- `journal_sources.py`：只读多源元数据适配器，覆盖 **OpenAlex（仅期刊论文）**、**Crossref（核心刊 ISSN 监测 + 关键词检索，覆盖 Elsevier / Wiley / OUP / UChicago / INFORMS / Springer / SAGE / T&F）**、**NBER Working Papers**、以及可选 **Elsevier Scopus**，并支持批量摘要补全。
- `weekly_report.py`：只读周报聚合器，按周窗口合并去重、相关性过滤，输出 Obsidian 笔记 / 结构化 JSON / 终端预览（不写仓库数据文件、不创建 commit）。
- `config.yaml`：研究方向关键词、核心期刊 ISSN 清单、噪声黑名单、标题相关性闸门与周报窗口配置。

## Research directions and data sources

本仓库追踪四个方向：**城市经济、金融学、AI与经济学、企业创新**。

| Source | 覆盖 | 访问方式 | 状态 |
|---|---|---|---|
| arXiv | 预印本（金融学 / AI与经济学为主），带标题相关性闸门防跨领域误召回 | 免费，现有 `arxiv` 库 | 每日抓取，已启用 |
| OpenAlex | 全球期刊论文元数据 + 倒排索引摘要；启用 `type:article,primary_location.source.type:journal` 剔除 Zenodo/Figshare 噪声 | 免费 API key（`OPENALEX_API_KEY`） | 主期刊源，已启用 |
| Crossref | **Elsevier、Wiley、Oxford、Chicago、INFORMS、Springer、SAGE、Taylor & Francis** 等主流出版社；含 **29 本领域核心期刊 ISSN 定向监测** + 关键词检索 | 免费，零密钥 | 主期刊源，已启用 |
| NBER Working Papers | 经济学与金融学顶级工作论文（DOI 前缀 `10.3386` + 官方 RSS 摘要补充） | 免费，零密钥 | 主工作论文源，已启用 |
| Elsevier Scopus | Elsevier 官方 Scopus 元数据检索 API | 需 `ELSEVIER_API_KEY`；无 key 时自动跳过不报错 | 已启用（按密钥自动降级） |
| CNKI / 万方 | 中文期刊 | 无免费公开检索 API | 不纳入本仓库（中文顶刊见独立半月报链路） |

只抓取元数据与公开摘要，不下载全文、不做批量收割。`requirements.txt` 保持 `requests / arxiv / pyyaml`，无新增依赖。

## 周报用法

```bash
python weekly_report.py                                                     # dry-run 预览
python weekly_report.py --obsidian --vault-dir "<Obsidian周报目录>"           # 写入 Obsidian 笔记并更新 6 列索引
python weekly_report.py --now 2026-12-22 --export-json out.json             # 导出指定周的结构化 JSON（含摘要）
```

### GitHub Actions 说明

- `.github/workflows/cv-arxiv-daily.yml`：每日 00:00 UTC（北京时间 08:00）抓取 arXiv 并自动提交生成文件。
- `.github/workflows/update_paper_links.yml`：每周一 08:00 UTC 补充代码链接。
- `.github/workflows/weekly-report.yml`：每周一 09:00 UTC（北京时间 17:00）运行只读周报任务；未配置 `MAIL_PASSWORD` 时自动以 `--dry-run` 模式执行，**不发邮件、不产生 commit**。
- 可选 Secrets（Settings → Secrets and variables → Actions）：`OPENALEX_API_KEY`、`ELSEVIER_API_KEY`（均在缺失时自动降级，不会导致工作流失败）。

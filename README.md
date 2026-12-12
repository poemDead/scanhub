# scanhub · 家用打印机的扫描归档

> 把纸放上玻璃板，按一下。几分钟后，它变成一份**能搜索的 PDF**：AI 起好标题、填好日期、分好类、标出截止日，同时出现在 Google Drive 和 iCloud 里，家里每台设备都能看到。

![桌面端：文档列表](docs/images/desktop-grid.jpg)

<sub>截图里都是虚构的演示文件（みどり市、山田太郎等），不是真实数据。</sub>

## 它能做什么

- **一键扫描**：网页上点一下就开始扫，扫描进度实时显示在每台打开网页的设备上。
- **多页文件**：一页一页接着扫，自动合成同一份文件。合并、拆分、拖动排序、旋转、删页都能做。
- **OCR**：PP-OCRv6 跑在本地，一个模型覆盖中、日、英。识别出的文字嵌进 PDF，Spotlight 和 Drive 都能搜。
- **AI 整理**（可选）：自动起中文标题，找出文件日期（会换算日本年号），给出分类、发件方、金额、**截止日**和一句话摘要。你手动改过的内容它不会覆盖。
- **两种搜索**：关键词搜索里简体、繁体、日文字形互通；也可以直接描述，比如搜「孩子上幼儿园要交什么材料」，就能找到保育所的申请通知。
- **三份归档 + 原始数据备份**：服务器本地、Google Drive、iCloud 各一份 PDF；原始页面图和数据库每晚备份，删掉的文件都能找回。
- **外网访问**：通过 Cloudflare Tunnel + Access，只有指定的家人邮箱能登录；家里的路由器不用开任何端口。
- **零成本**：全部在免费额度内。

| 详情页：AI 摘要、截止提醒 | 直接用描述搜索 | 手机 |
|---|---|---|
| ![详情](docs/images/desktop-detail.jpg) | ![语义搜索](docs/images/semantic-search.jpg) | ![手机](docs/images/mobile.jpg) |

## 架构

```
 Brother 家用喷墨打印机（只有玻璃板）
   │  eSCL（AirPrint 扫描）
   ▼
 N100 迷你主机 · Docker
 ├─ scanhub 容器：网页 + 实时推送(SSE) · SQLite · scanimage · ocrmypdf + PP-OCRv6 · rclone
 └─ cloudflared 容器 ──隧道──► 你的域名（Cloudflare Access 邮箱验证）
   │                    │                         │
   ▼                    ▼                         ▼
 Google Drive     Cloudflare Workers AI      Mac（每晚拉取）──► iCloud Drive
 归档 + 原始备份   标题/分类/截止日/语义指纹
```

整个服务是**一个 Python 文件**（只用标准库的 HTTP 服务器、SQLite 和线程），加上**一个不需要构建的 HTML 文件**。没有前端框架、没有消息队列、没有 Redis。

---

## English summary

**scanhub** turns a home inkjet printer with only a flatbed into a searchable family archive. Put a page on the glass and press one button. A few minutes later it is a **searchable PDF** with a title, date, category and deadline filled in, and it shows up in Google Drive and iCloud on every device in the house.

- **One-click scanning** from the web UI. Scan progress shows live on every device that has the page open.
- **Multi-page documents**: scan page after page into one document. Merge, split, reorder, rotate and delete pages.
- **Local OCR** with PP-OCRv6: one model covers Chinese, Japanese and English. The text is embedded in the PDF, so Spotlight and Drive can search it.
- **AI tidy-up** (optional) with Cloudflare Workers AI. It writes a Chinese title, finds the document date (it converts Japanese era years), and adds a category, sender, amount, **deadline** and a one-line summary. Your manual edits are never overwritten.
- **Two kinds of search**: keyword search treats Simplified Chinese, Traditional Chinese and Japanese character forms as the same; or describe what you want, e.g. "what documents do I need for nursery school", and it finds the nursery application notice.
- **Three copies plus a raw backup**: one PDF each on the server, in Google Drive and in iCloud; the raw page images and the database are backed up nightly, so deleted documents can be recovered.
- **Remote access** through Cloudflare Tunnel + Access: only listed family emails can sign in, and no router ports are opened.
- **Zero cost**: everything stays within free tiers.

Architecture: the printer is driven over eSCL by a Docker setup on an N100 mini PC. The whole service is **one Python file** (standard-library HTTP server, SQLite and threads) plus **one HTML file with no build step**. No frontend framework, no message queue, no Redis.

<sub>Screenshots use fictional sample documents, not real data.</sub>

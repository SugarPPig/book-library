# 藏书楼 · 本地书籍全文库

输入书名即可从公共书源检索并获取**全文**，自动切分章节并**永久保存到本地硬盘**，随时离线阅读。

## 快速开始

```bash
cd book-library
python3 server.py
# 打开浏览器 http://127.0.0.1:8765
```

零依赖：仅需 Python 3.10+ 标准库，无需 `pip install`、无需数据库、无需构建。

## 功能

- **多源检索**
  - Project Gutenberg（Gutendex）：英文公共领域名著，TXT/EPUB 全文
  - Archive.org：公共领域与多版本扫描件，自动跳过私有/受限文件
  - 维基文库：中文古典，自动抓取子页面章节
  - Open Library：书目与版本索引，定位可借阅/可下载的 IA 条目
  - 中文书名自动扩展英文原名（如「算法之美」→ *Algorithms to Live By*；见 `TITLE_ALIASES`）
- **全文下载 + 章节切分**：按「第X回 / 第X章 / CHAPTER N」切分；支持 EPUB→纯文本、Gutenberg 版权头清洗、Wikisource 排版清洗
- **永久本地保存**：`library/<book_id>/`
  - `meta.json` 书目信息与章节索引
  - `full.txt` 全文（可直接拷贝走）
  - `chapters/0001.txt …` 逐章文件
- **在线阅读器**：目录导航、上一章/下一章、字号调节、键盘方向键翻章、下载全文 .txt、删除本书
- **本地导入**：粘贴文本 / 选或拖 `.txt`、`.md`、`.epub`，自动切分入藏（用于你合法取得的电子书）
- **受限书目识别**：Archive.org 借阅受限条目（正文文件私有）不会被误下载，界面给出「借阅受限」标记与借阅链接
- **网络兼容**：Python 证书链校验失败时自动回退系统 `curl`（适配本机代理/企业 CA）

## 版权说明

- 公共领域书源（Gutenberg / IA 公开条目 / 维基文库）可直接下载全文。
- **在版受版权保护的书**（例如《算法之美》，中信出版社 2018，ISBN 978-7-5086-8688-2；英文原版 *Algorithms to Live By*，2016）在公共书源中只有**借阅受限**条目，无法合法下载全文。请通过以下途径阅读：
  - 微信读书 / 得到 / 豆瓣阅读 购买电子书
  - Archive.org 登录借阅英文原版：<https://archive.org/details/algorithmstolive0000chri>
  - 各地图书馆（OverDrive / Libby 等）借阅
  - 购买纸质书
- 取得合法 EPUB/TXT 后，可用「本地导入」永久保存到本机书库。
- 本项目不会绕过 DRM，也不主动下载来源可疑的上传副本。

## 目录结构

```
book-library/
├── server.py          # 后端（标准库 HTTP 服务 + 书源适配 + 本地存取）
├── static/
│   └── index.html     # 前端（原生 HTML/CSS/JS，无框架）
└── library/           # 书库数据（永久保存，勿删）
    └── <book_id>/
        ├── meta.json
        ├── full.txt
        └── chapters/*.txt
```

## 配置

环境变量：`PORT`（默认 `8765`）。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查 + 书库路径 |
| GET | `/api/search?q=书名` | 多源检索（含中文别名扩展） |
| POST | `/api/download` | `{source, source_id[, ia_id]}` 创建下载任务 |
| GET | `/api/jobs/<id>` | 任务进度轮询 |
| GET | `/api/books` | 书架列表 + 统计 |
| GET | `/api/books/<id>` | 书目详情 |
| GET | `/api/books/<id>/chapter/<n>` | 章节内容 |
| GET | `/api/books/<id>/raw` | 下载全文.txt |
| POST | `/api/import` | `{title, author, format:"txt", text}` 或 `{... format:"epub", epub_base64}` |
| DELETE | `/api/books/<id>` | 删除书籍（硬盘文件） |

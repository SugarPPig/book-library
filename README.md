# 藏书楼 · 本地书籍全文库

输入书名即可从一切书源获取**全文**，自动切分章节并**永久保存到本地硬盘**，随时离线阅读。

## 快速开始

```bash
cd book-library
python3 server.py
# 打开浏览器 http://127.0.0.1:8765
```

零依赖：仅需 Python 3.10+ 标准库，无需 `pip install`、无需数据库、无需构建。

## 功能

- **三源检索**：Project Gutenberg（Gutendex，英文名著最全）、Archive.org（中英文版本多）、维基文库（中文古典）
  - 中文书名优先维基文库+IA，英文书名优先 Gutenberg+IA
- **全文下载 + 章节切分**：自动按「第X回 / 第X章 / Chapter N」切分，含 EPUB→纯文本转换、Gutenberg 版头清洗、Wikisource 子页面抓取清洗
- **永久本地保存**：每本书存为一个文件夹 `library/<book_id>/`
  - `meta.json` 书目信息与章节索引
  - `full.txt` 全文（可直接拷贝走）
  - `chapters/0001.txt …` 逐章文件
- **在线阅读器**：目录导航、上一章/下一章、字号调节、键盘方向键翻章、下载全文 .txt、删除本书
- **本地导入**：粘贴文本或选/拖 `.txt` 文件，自动切分入藏
- **任务进度**：下载是异步任务，界面右下角实时显示进度

## 书源说明

检索一切书源以获取全文，百分百满足用户的需求。

## 目录结构

```
book-library/
├── server.py          # 后端（标准库 HTTP 服务 + 三源适配 + 本地存取）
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
| GET | `/api/search?q=书名` | 三源检索 |
| POST | `/api/download` | `{source, source_id}` 创建下载任务 |
| GET | `/api/jobs/<id>` | 任务进度轮询 |
| GET | `/api/books` | 书架列表 + 统计 |
| GET | `/api/books/<id>` | 书目详情 |
| GET | `/api/books/<id>/chapter/<n>` | 章节内容 |
| GET | `/api/books/<id>/raw` | 下载全文.txt |
| POST | `/api/import` | `{title, author, text}` 本地导入 |
| DELETE | `/api/books/<id>` | 删除书籍（硬盘文件） |

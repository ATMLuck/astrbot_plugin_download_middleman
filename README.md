# 下载中间商

<p align="center">
  <img src="https://img.shields.io/badge/Platform-AstrBot-236b8e" alt="Platform">
  <img src="https://img.shields.io/badge/Language-Python-%233776AB?logo=python" alt="Language">
  <img src="https://img.shields.io/badge/OneBot%20V11-Supported-%2366ccff" alt="OneBot V11">
  <img src="https://img.shields.io/badge/License-MIT-green" alt="License">
  <img src="https://img.shields.io/badge/Downloads-curl%20%26%20git-blue" alt="Downloads">
</p>

AstrBot 插件：通过 `/DW` 指令下载文件或克隆 GitHub 仓库，并经 OneBot V11 发送给用户。

## 功能特性

- 支持下载任意可下载文件（优先使用 `curl`）
- 支持克隆 GitHub 仓库并自动压缩为 `.zip`（压缩后删除原文件夹）
- 文件小于阈值（默认 50MB，可在插件配置中调整）时直接发送文件给用户；达到阈值时发送国内下载地址
- 普通下载和 GitHub 仓库 ZIP 都会缓存。再次请求同一网址时复用本地文件，跳过下载或克隆，并重新计算 3 天保留期。缓存索引在插件重载后仍可使用
- 每次处理有效的 `/DW` 请求时清理超过 3 天的文件和失效缓存记录。缓存文件缺失或过期时会重新下载
- 下载日志记录到 `data/plugin_data/astrbot_plugin_download_middleman/Downloads.log`（含时间、网址、文件名、大小、是否成功）

## 使用方法

发送 `/DW [网址]` 即可触发，例如：

```
/DW https://example.com/files/app_v1.2.zip
/DW https://github.com/AstrBotDevs/AstrBot
```

- 网址为 GitHub 仓库地址（`https://github.com/owner/repo` 或带 `.git`）时，克隆并打包为 `.zip` 发送。
- 网址为其他可下载文件时，直接下载后发送。
- 缓存按下载目录及完整网址匹配，网址中的查询参数也参与匹配。命中后仍按当前配置发送文件或下载链接。升级前留下的文件会继续按原规则清理，缓存从升级后成功下载的文件开始建立。
- 网址无效（404、连接失败、非 http/https 链接等）时回复"网址无效"。

## 配置项

可在 AstrBot WebUI 插件配置页修改：

| 配置项 | 说明 |
|---|---|
| `download_dir` | 下载目录。留空则使用默认目录 `data/plugin_data/astrbot_plugin_download_middleman/DownloadFiles/`；支持绝对路径或相对插件数据目录的路径 |
| `max_send_size_mb` | 直接发送文件的大小上限（MB），默认 `50`，可在 1–1000 之间调整。小于该值的文件通过 OneBot 直接发送，达到该值的文件改发国内下载地址 |
| `download_url_prefix` | 大文件的国内下载地址前缀，例如 `http://example.com/downloads`。留空时，达到阈值的大文件回退为直接通过 OneBot 发送 |

### 配合 Nginx 提供下载

`download_url_prefix` 可配合 Nginx 静态文件服务使用，把下载目录暴露为公网可访问的地址，供用户下载大文件：

1. 用 Nginx 托管下载目录（默认 `data/plugin_data/astrbot_plugin_download_middleman/DownloadFiles/`）；
2. 在插件配置中把 `download_url_prefix` 设为 Nginx 对应的访问地址。

Nginx 配置示例：

```nginx
location /downloads/ {
    alias /AstrBot/data/plugin_data/astrbot_plugin_download_middleman/DownloadFiles/;
    autoindex off;
}
```

配置后 `download_url_prefix` 填 `https://example.com/downloads`，大文件会以 `国内下载地址：https://example.com/downloads/<文件名>` 的形式发送给用户。

## 部署说明

AstrBot 与 OneBot 协议端（NapCat、Lagrange 等）位于不同机器/容器时，协议端无法直接访问 AstrBot 侧的本地文件路径。插件会自动处理：

- 已配置 AstrBot 的 `callback_api_base`（文件服务）时，文件通过回调链接下发；
- 未配置时，文件内容以 `base64://` 内联到消息段，由协议端自行解码发送。

建议在 AstrBot 配置中设置 `callback_api_base`，大文件走文件服务更省流量。

## 安装

**方式一：通过 GitHub 克隆（推荐）**

```bash
cd AstrBot/data/plugins
git clone https://github.com/ATMLuck/astrbot_plugin_download_middleman.git
```

也可以直接在 AstrBot WebUI 的插件管理中使用「从 Git 安装」功能，粘贴仓库地址 `https://github.com/ATMLuck/astrbot_plugin_download_middleman.git` 安装。安装后在 WebUI 插件管理中启用并重载插件。

**方式二：手动复制**

将本目录内容复制到 `AstrBot/data/plugins/<插件名>/`，在 WebUI 插件管理中启用并重载插件。

依赖：`curl`、`git`（系统命令），无需第三方 Python 库。

# Melody Alpha 官方插件市场

Melody Alpha 的官方插件市场索引。零后端、零构建：宿主只拉取一份静态 JSON，插件安装包由 GitHub Releases 托管。

- 索引地址（宿主拉取入口）：
  `https://raw.githubusercontent.com/Lhy723/melody-alpha-plugins/main/index.json`
- 协议版本：`schema_version = 1`
- 仓库不保存二进制，只保存索引、协议与工具脚本

```
.
├── index.json                     # 市场总索引（宿主唯一入口）
├── schema/index.schema.json       # Draft 2020-12 JSON Schema
├── templates/entry.example.json   # 单个条目的完整示例
├── scripts/validate_index.py      # 零依赖校验脚本
├── scripts/pack_plugin.py         # 零依赖打包脚本
└── .github/workflows/validate.yml # push / PR 自动校验
```

初始化阶段 `index.json` 的 `plugins` 保持空数组，宿主拉取后会显示空市场，这是预期行为。

## 一、在 Melody Alpha 中使用市场

### 官方市场

1. 打开「插件中心」。
2. 切到「插件市场」。
3. 点击「刷新」，宿主会拉取上面的 `index.json`。

### 自定义源

在「插件市场 → 市场源配置」里填写索引地址，保存后点击「刷新」即可。支持四种形式：

| 形式 | 示例 |
| --- | --- |
| 公网 HTTPS | `https://example.com/market/index.json` |
| 本机 HTTP | `http://127.0.0.1:8080/index.json` |
| 本机 localhost | `http://localhost:8080/index.json` |
| 本地文件 | `file:///Users/you/index.json` |

自定义源只影响当前这台机器，不会写入仓库，也不会改变官方默认源。公网明文 `http://` 会被宿主拒绝。

> 如果你的宿主版本内置的默认源不是本仓库，把上面的 raw 地址粘贴到「市场源配置」即可。索引是纯数据，宿主不会在界面层静默安装任何插件。

## 二、发布插件

### 2.1 准备插件包

插件目录必须直接包含清单与入口（扁平结构）：

```
my-plugin/
├── plugin.toml
└── plugin.wasm
```

`plugin.toml` 最小示例：

```toml
id = "melody.notes"
name = "本地文档库"
version = "0.1.0"
description = "纯本地 Markdown 文档库"
entry = "plugin.wasm"

[navigation]
icon = "book-open"
label = "文档库"
order = 100

[permissions]
fs_read = true
fs_write = true
http_domains = []
kv = true
notifications = false
process_exec = false
bus_invoke = []
```

发布包安全约束（`scripts/pack_plugin.py` 会强制校验）：

| 约束 | 限制 |
| --- | --- |
| 目录结构 | 只允许扁平结构（根目录直接含 `plugin.toml` + 入口 `.wasm`），或单层 `<id>/` 包装；不允许更深的子目录。`pack_plugin.py` 的输出为扁平结构 |
| 路径 | 不允许绝对路径、`..` 路径穿越段、反斜杠、NUL / 控制字符 |
| 链接 | 不允许符号链接，只允许普通文件 |
| 压缩包体积 | ≤ 32 MiB |
| 解压后体积 | ≤ 64 MiB |
| 文件数 | ≤ 64 |
| 入口 | 必须是包根目录下的 `.wasm` 普通文件，不能为空 |

### 2.2 打包

```bash
python3 scripts/pack_plugin.py path/to/my-plugin \
  --author your-github-name \
  --category productivity \
  --homepage https://github.com/you/my-plugin
```

脚本会生成 `dist/<id>-<version>.zip`，并打印：

- zip 的绝对路径、字节数；
- 64 位小写 SHA-256；
- 可直接贴入 `index.json` 的完整条目 JSON。

可选参数：

| 参数 | 说明 |
| --- | --- |
| `-o, --output-dir` | 输出目录，默认 `dist` |
| `--author` | 作者名；默认取 `GITHUB_ACTOR` / `GITHUB_REPOSITORY_OWNER` / `git config user.name` |
| `--category` | `knowledge` / `productivity` / `assistant` / `developer`，默认 `productivity` |
| `--icon` | 语义图标名，默认取 `plugin.toml` 的 `navigation.icon`，否则 `puzzle` |
| `--description` | 覆盖市场简介（默认取 `plugin.toml` 的 `description`） |
| `--tag` | 检索标签，可重复，如 `--tag markdown --tag 笔记` |
| `--homepage` | 项目主页，必须是 `https://` |
| `--download-url` | GitHub Release 中 `.zip` 的直链 |
| `--min-host-version` | 最低宿主版本，如 `0.1.0` |

打包是确定性的：文件按路径排序、使用固定时间戳，同一环境下同样的输入会得到同样的 zip 与 SHA-256。

### 2.3 上传 GitHub Release

把 zip 上传到你自己的仓库（或本仓库）的 Releases：

```bash
gh release create v0.1.0 dist/melody.notes-0.1.0.zip \
  --title "melody.notes 0.1.0" \
  --notes "首个版本"
```

Release 资产直链形如：

```
https://github.com/<owner>/<repo>/releases/download/v0.1.0/melody.notes-0.1.0.zip
```

### 2.4 更新 index.json 并提 PR

1. 把打包脚本输出的条目追加到 `index.json` 的 `plugins` 数组。
2. 把 `download_url` 换成上一步的 Release 直链，确认 `sha256` 与 zip 一致。
3. 更新 `updated_at`（ISO-8601 UTC，如 `2026-12-03T00:00:00Z`）。
4. 本地跑一遍校验：

   ```bash
   python3 scripts/validate_index.py
   ```

5. 提交 PR。GitHub Actions 会自动校验 `index.json` 与 `templates/entry.example.json`；校验不通过不会合并。

`index.json` 的完整结构：

```json
{
  "schema_version": 1,
  "updated_at": "2026-12-03T00:00:00Z",
  "plugins": [
    {
      "id": "melody.notes",
      "name": "本地文档库",
      "version": "0.1.0",
      "author": "your-github-name",
      "description": "纯本地 Markdown 文档库",
      "icon": "book-open",
      "category": "knowledge",
      "tags": ["markdown", "笔记"],
      "permissions": {
        "fs_read": true,
        "fs_write": true,
        "http_domains": [],
        "kv": true,
        "notifications": false,
        "process_exec": false,
        "bus_invoke": []
      },
      "homepage": "https://github.com/you/my-plugin",
      "download_url": "https://github.com/you/my-plugin/releases/download/v0.1.0/melody.notes-0.1.0.zip",
      "sha256": "9f2c...64 位小写十六进制...",
      "min_host_version": "0.1.0"
    }
  ]
}
```

## 三、字段说明

### 3.1 顶层字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `schema_version` | integer | 是 | 固定为 `1`。更高的版本会被宿主明确拒绝；缺省视为当前版本 |
| `updated_at` | string | 是 | 索引更新时间，ISO-8601 UTC，必须以 `Z` 或 `+00:00` 结尾 |
| `plugins` | array | 是 | 全部上架条目；初始化时为空数组 |

### 3.2 插件条目字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `id` | string | 是 | 小写 ASCII 字母/数字/`.`/`-`，长度 3–64，如 `melody.notes`；必须与包内 `plugin.toml` 的 `id` 完全一致，且全索引唯一 |
| `name` | string | 是 | 插件展示名，1–128 字符 |
| `version` | string | 是 | 语义化版本号，1–64 字符，如 `0.1.0`、`1.2.3-beta.1` |
| `author` | string | 是 | 作者名或 GitHub 用户名，1–64 字符 |
| `description` | string | 是 | 一句话简介，1–200 字符，不能包含换行 |
| `icon` | string | 是 | 语义图标名，小写字母/数字/`-`，如 `book-open` / `sparkles` / `puzzle` / `code` / `terminal` |
| `category` | string | 是 | 四选一：`knowledge` / `productivity` / `assistant` / `developer` |
| `tags` | string[] | 否 | 检索标签，最多 32 个，每个 1–32 字符，不能重复；缺省为 `[]` |
| `permissions` | object | 否 | 权限声明，见下表；缺省字段等价于 `false` / `[]` |
| `homepage` | string | 否 | 项目主页；空字符串或 `https://...` |
| `download_url` | string | 否 | Release `.zip` 直链；空字符串或 `https://...` 且以 `.zip` 结尾 |
| `sha256` | string | 否 | 安装包 SHA-256，64 位小写十六进制；`download_url` 非空时强烈建议填写 |
| `min_host_version` | string | 否 | 最低宿主版本；空字符串或 `0.1` / `0.1.0` 形式 |

> 市场对 `id` 的要求比宿主更严格：不允许下划线，且至少 3 个字符。请以本表为准。

### 3.3 permissions 子字段

| 字段 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `fs_read` | boolean | `false` | 读取用户授权目录内的文件 |
| `fs_write` | boolean | `false` | 写入用户授权目录内的文件 |
| `http_domains` | string[] | `[]` | HTTP 域名白名单，最多 64 项；只允许裸域名、`*.` 前缀与可选端口，如 `example.com`、`*.example.com`、`127.0.0.1:8080` |
| `kv` | boolean | `false` | 使用宿主提供的键值存储 |
| `notifications` | boolean | `false` | 发送系统通知 |
| `process_exec` | boolean | `false` | 执行受控子进程 |
| `bus_invoke` | string[] | `[]` | 能力总线白名单，最多 64 项；支持 `*`、`melody.notes`、`melody.notes::notes.search`、`melody.notes::*` |

### 3.4 校验规则速查

- `id` 合法且全索引不重复；
- `category` 必须在枚举内；
- `permissions` 字段类型严格正确，不允许未知字段；
- `homepage` / `download_url` 非空时必须是 `https://`，后者还必须以 `.zip` 结尾；
- `sha256` 非空时必须是 64 位小写十六进制；
- `templates/entry.example.json` 必须符合同一套单条目规范。

## 四、本地校验与 CI

```bash
# 校验 index.json、模板与 schema 自检
python3 scripts/validate_index.py

# 也可以显式指定路径
python3 scripts/validate_index.py index.json templates/entry.example.json
```

校验失败会以非零码退出，并输出中文错误（含具体字段路径）。CI 在 `push` 到 `main` 与所有 `pull_request` 时运行同一脚本，另外用 `py_compile` 检查两个脚本的语法。

`schema/index.schema.json` 是 Draft 2020-12 标准 JSON Schema，可用任意兼容校验器做编辑器补全或二次校验；仓库脚本本身不依赖任何第三方库。

## 五、协议兼容

- 宿主当前支持 `schema_version = 1`；更高的版本会拒绝解析，缺省则按当前版本处理。
- 索引是不可信输入：宿主会丢弃 `id` 非法的条目，并按 `id` 去重（保留首个）。
- `permissions` 与宿主 `PermissionSpec` 同构，市场卡片与已安装卡片共用同一套权限徽章。
- 索引拉取超时 8 秒、响应体上限 2 MiB；`index.json` 应保持精简，胖数据放在 Release 资产里。
- 未上架任何插件时，宿主会展示空市场，不会伪造可下载数据。

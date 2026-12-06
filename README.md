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
├── scripts/verify_pr_packages.py  # 下载安装包并复刻宿主安全闸门
├── scripts/pack_plugin.py         # 零依赖打包脚本
├── scripts/sync_releases.py       # Release 自动同步与提权审批分流
├── tests/                         # 标准库 unittest
└── .github/workflows/             # 索引校验、验包与自动同步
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

默认是进程内 WASM 沙箱（`runtime_tier` 缺省为 `wasm`）。如果插件需要把重活交给包内原生进程，可改为 Sidecar 档位，此时入口由 `[sidecar_entries]` 声明，允许 `bin/` 等子目录：

```
my-plugin/
├── plugin.toml          # runtime_tier = "sidecar"
└── bin/
    └── worker           # [sidecar_entries] worker = "bin/worker"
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
pty = false
background_daemon = false
local_server = false
os_automation = false
bus_invoke = []
```

Sidecar 插件在 `plugin.toml` 顶层追加档位与平台入口（平台键约定 `<os>-<arch>`，如 `macos-aarch64`）：

```toml
runtime_tier = "sidecar"
entry = "bin/worker"

[sidecar_entries]
worker = "bin/worker"
"macos-aarch64" = "bin/worker-macos-aarch64"
"linux-x86_64" = "bin/worker-linux-x86_64"
```

`entry` 是**回退入口**：宿主在当前平台没有对应 `<os>-<arch>` 键时启动它。因此 Sidecar 插件必须声明非空的 `[sidecar_entries]`，且 `entry` 必须同时出现在其中某个值里（上例的 `bin/worker`），该文件也必须真实存在于包内 —— 否则宿主会在一个从未被索引声明、也从未经过审批的路径上运行原生代码。校验脚本、打包脚本与 Release 同步都会强制这条规则。

> Sidecar 是原生可信进程，以当前用户身份运行，**不受 WASM 权限沙箱限制**。任何插件首次声明或从 `wasm` 升级为 `sidecar`，都必须走提权审批 PR，不能由同步机器人直推。

发布包安全约束（`scripts/pack_plugin.py` 会强制校验）：

| 约束 | 限制 |
| --- | --- |
| 目录结构 | WASM 档只允许扁平结构（根目录直接含 `plugin.toml` + 入口 `.wasm`），或单层 `<id>/` 包装；Sidecar 档允许 `bin/` 等子目录 |
| 路径 | 不允许绝对路径、`..` 路径穿越段、反斜杠、冒号、NUL / 控制字符 |
| 链接 | 不允许符号链接，只允许普通文件 |
| 压缩包体积 | ≤ 32 MiB |
| 解压后体积 | ≤ 64 MiB |
| 文件数 | ≤ 64 |
| 入口 | WASM 档：包根目录下的 `.wasm` 普通文件，不能为空，且前 4 字节必须是 `\0asm`；Sidecar 档：`entry`（平台未命中时的回退入口）必须存在且列入 `[sidecar_entries]`，映射里的每个二进制都必须存在、非空、位于包内且无路径穿越 |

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
| `--icon-url` | 远程图标地址（`https://`、本机回环 `http://` 或 `file://` 绝对路径） |
| `--readme-url` | README 原始地址（规则同上） |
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
4. 本地跑一遍校验（第二层验包需要能访问 Release 下载地址）：

   ```bash
   python3 scripts/validate_index.py
   python3 scripts/verify_pr_packages.py --base origin/main --report-file pr-review-report.md
   ```

5. 提交 PR。GitHub Actions 会先校验索引结构，再下载本次新增或修改的安装包，核对 SHA-256、ZIP 安全闸门、权限一致性与入口（WASM 档校验魔数，Sidecar 档校验声明的原生二进制）；报告会写入 Actions Summary 并评论到 PR。校验不通过不会合并。

> 首次上架仍需按本节提 PR。之后插件仓库发布新 Release 时，由第六节的自动同步机器人更新 `index.json`，作者不需要每次手动改版本。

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
        "pty": false,
        "background_daemon": false,
        "local_server": false,
        "os_automation": false,
        "bus_invoke": []
      },
      "runtime_tier": "wasm",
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
| `icon_url` | string | 否 | 远程图标地址；空字符串、`https://`、本机回环 `http://127.0.0.1` / `http://localhost` 或 `file://` 绝对路径 |
| `category` | string | 是 | 四选一：`knowledge` / `productivity` / `assistant` / `developer` |
| `tags` | string[] | 否 | 检索标签，最多 32 个，每个 1–32 字符，不能重复；缺省为 `[]` |
| `runtime_tier` | string | 否 | `wasm`（默认，进程内沙箱）或 `sidecar`（包内原生可信进程，需人工审批） |
| `sidecar_entries` | object | sidecar 时必填 | 逻辑名（`[a-z0-9_-]`，1–64 位）→ 包内安全相对路径，最多 16 项；`runtime_tier = "sidecar"` 时必须非空，且 `plugin.toml` 的 `entry` 必须是其中某个值 |
| `permissions` | object | 否 | 权限声明，见下表；缺省字段等价于 `false` / `[]` |
| `homepage` | string | 否 | 项目主页；空字符串或 `https://...` |
| `readme_url` | string | 否 | README 原始地址；规则与 `icon_url` 相同 |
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
| `pty` | boolean | `false` | 申请伪终端（交互式 shell / REPL） |
| `background_daemon` | boolean | `false` | 注册开机自启的后台守护进程 |
| `local_server` | boolean | `false` | 监听本地端口（HTTP / WebSocket 服务） |
| `os_automation` | boolean | `false` | 通过宿主驱动系统自动化（AppleScript / 无障碍接口等） |
| `bus_invoke` | string[] | `[]` | 能力总线白名单，最多 64 项；支持 `*`、`melody.notes`、`melody.notes::notes.search`、`melody.notes::*` |

### 3.4 校验规则速查

- `id` 合法且全索引不重复；
- `category` 必须在枚举内；
- `permissions` 字段类型严格正确，不允许未知字段；共 11 项（9 个布尔 + 2 个数组）；
- `runtime_tier` 只能是 `wasm` / `sidecar`；`sidecar_entries` 只能配 `sidecar` 且必须非空，逻辑名与包内相对路径都必须合法（拒绝绝对路径、反斜杠、冒号与 `..`）；
- `icon_url` / `readme_url` 非空时只允许 `https://`、本机回环 `http://127.0.0.1` / `http://localhost` 或 `file://` 绝对路径；
- `homepage` / `download_url` 非空时必须是 `https://`，后者还必须以 `.zip` 结尾；
- `sha256` 非空时必须是 64 位小写十六进制；
- `templates/entry.example.json` 必须符合同一套单条目规范。

## 四、本地校验与 CI

### 4.1 静态索引校验

```bash
# 校验 index.json、模板与 schema 自检
python3 scripts/validate_index.py

# 也可以显式指定路径
python3 scripts/validate_index.py index.json templates/entry.example.json
```

校验失败会以非零码退出，并输出中文错误（含具体字段路径）。`schema/index.schema.json` 是 Draft 2020-12 标准 JSON Schema，可用任意兼容校验器做编辑器补全或二次校验；仓库脚本本身不依赖任何第三方库。

### 4.2 安装包深度体检

`scripts/verify_pr_packages.py` 是第二层 CI 防线，会真正下载 `.zip` 并复刻宿主安全闸门：

```bash
# PR 模式：只审查相对 origin/main 新增或修改的条目
python3 scripts/verify_pr_packages.py --base origin/main --report-file pr-review-report.md

# 全量巡检：审查当前 index.json 的全部条目
python3 scripts/verify_pr_packages.py --all --report-file pr-review-report.md

# 本地测试：放行 file:// 与 http://127.0.0.1
python3 scripts/verify_pr_packages.py --all --allow-local-url
```

检查内容：

- **版本只能前进**：同 `id` 的新版本必须严格大于旧版本；`download_url` / `sha256` 变化时必须提升 `version`，禁止同版本静默换包；
- **下载与摘要**：`https://` 流式下载，30 秒超时、≤ 32 MiB；实际 SHA-256 与 `index.json` 大小写不敏感比对；
- **ZIP 安全**：条目数 ≤ 64、声明与实际解压总字节均 ≤ 64 MiB；拒绝绝对路径、`.` / `..`、空段、`\`、`:`、NUL、末尾空格、超 255 字节路径段、重复路径、符号链接与设备文件；
- **包结构**：兼容扁平包与单层 `<id>/` 目录包，禁止夹带 `settings.json`；
- **权限一致性**：`plugin.toml` 的 `id` / `version` 必须与索引一致，11 项权限（缺省按 `false` / `[]`）必须与索引完全一致，防止索引隐藏真实权限；
- **运行时档位**：`runtime_tier` 必须与包内清单一致；Sidecar 插件必须在索引显式声明 `runtime_tier = "sidecar"`，且 `sidecar_entries` 声明（如填写）必须与包内清单完全一致；
- **入口**：WASM 档的 `manifest.entry`（缺省 `plugin.wasm`）必须存在、非空、≤ 64 MiB，且前 4 字节为 WASM 魔数；Sidecar 档不要求 `plugin.wasm`，但 `entry`（平台未命中时的回退入口）必须存在并列入 `[sidecar_entries]`，映射里的每个原生二进制也必须存在、非空、≤ 64 MiB，且路径位于包内、无 `..` 穿越。

无论通过还是失败，都会生成中文 Markdown 报告，列出每个插件的版本变化、运行时档位、包体积、SHA-256、权限清单与失败原因，并高亮 `fs_write` / `process_exec` / `pty` / `background_daemon` / `local_server` / `os_automation` / `http_domains` 等高危权限与 Sidecar 档位。

### 4.3 运行测试

```bash
python3 -m unittest discover -s tests -v
```

## 五、PR 自动审查机制

`.github/workflows/validate.yml` 在以下场景运行：

| 事件 | 行为 |
| --- | --- |
| `pull_request`（目标 `main`） | 先跑 `validate_index.py`，再 `git fetch` base 分支，执行 `verify_pr_packages.py --base origin/<base>`，只审查新增或修改的条目 |
| `push`（`main`） | 执行 `verify_pr_packages.py --all`，全量巡检 |
| `workflow_dispatch` | 同全量巡检 |

报告输出：

- 始终写入 Actions 的 Step Summary，外部 fork PR 也能看到完整报告；
- `pull_request` 事件下，用固定隐藏标记 `<!-- melody-plugin-review -->` 创建或更新唯一一条 PR 评论；fork PR 的 token 只读时该步骤会失败但不影响整体结果（`continue-on-error: true`），报告仍在 Step Summary 中。

### 建议开启 Branch Protection

仓库维护者建议在 GitHub `Settings → Branches → main` 开启保护：

- **Require status checks to pass**：选择 `validate`（本 workflow）；
- **Require approvals**：至少 1 个，并指定 Owner（或 Code Owners）审批；
- 可选：Require conversation resolution、Dismiss stale approvals。

这样 PR 必须同时通过静态索引校验、安装包深度体检、单元测试与 Owner 审批后才能合并。

## 六、插件版本自动同步

首次上架走人工 PR；后续发版由 `.github/workflows/sync-releases.yml` 自动巡检：

| 触发 | 方式 |
| --- | --- |
| `schedule` | 每 6 小时（`0 */6 * * *`） |
| `workflow_dispatch` | Actions 页面手动触发，可填 `plugin_id` 只同步单个插件 |
| `repository_dispatch` | 监听 `plugin-released`，可带 `client_payload.plugin_id` 即时触发 |

机器人流程：

1. 从条目的 `homepage`（或 `download_url`）解析 GitHub `<owner>/<repo>`，非 GitHub 仓库跳过并记录原因；
2. `GET /repos/<owner>/<repo>/releases/latest`，自动忽略 draft / prerelease；存在 `GITHUB_TOKEN` 时附带 `Authorization: Bearer` 避免匿名限流；
3. 去掉 `tag_name` 的 `v` 前缀，按语义化版本与当前 `version` 比较，只有严格更高才继续；
4. 优先匹配 `<id>-<version>.zip`，否则取唯一的 `.zip` 资产；下载后复用 `verify_pr_packages.py` 的 32 MiB / 30 秒 / 64 条目 / 64 MiB / Zip-Slip / 符号链接 / `settings.json` / 清单校验，WASM 档额外校验 WASM 魔数，Sidecar 档校验声明的原生二进制入口；
5. 用 `tomllib` 解析包内 `plugin.toml`，比较新旧 11 项权限与运行时档位：
   - 权限不变或收窄、且档位未升级 → `safe_updates`；
   - 任意布尔权限 `false → true`（含 `pty` / `background_daemon` / `local_server` / `os_automation`），或 `http_domains` / `bus_invoke` 新增条目 → `permission_review_updates`；
   - 首次声明为 `sidecar`，或从 `wasm` 升级为 `sidecar` → **强制** `permission_review_updates`，即使权限完全没变，也要人工审批原生可信进程；
6. 输出结构化 JSON 与 Markdown 报告；写回时先用 `scripts/validate_index.py` 校验临时文件，通过后再原子替换 `index.json`。

### 分流规则

| 类型 | 行为 |
| --- | --- |
| 安全更新（权限未扩大、档位未升级） | 配置了 `SYNC_BOT_TOKEN`（具备规则集绕过权限）时直推 `main`；否则创建或更新固定分支 `bot/sync-safe-updates` 的 PR，标题注明「权限未变化，已通过安全体检」 |
| 提权更新（权限扩大） | **任何情况下都禁止直推 `main`**；每个插件创建或更新独立分支 `bot/sync-perm-<id>` 的 PR，正文用表格列出旧权限 vs 新权限并高亮新增高危权限，等待仓库 Owner 人工 Approve |
| Sidecar 提权（首次声明或 wasm → sidecar） | **任何情况下都禁止直推 `main`**；即便权限未变也进入 `permission_review_updates`，PR 标题注明「Sidecar 原生进程提权」，正文醒目标注「原生可信进程（Sidecar），不受 WASM 权限沙箱限制，需人工审批」 |
| 单插件失败 | 只写入 `errors` 报告，不阻断同批次其他插件 |

注入 `SYNC_BOT_TOKEN` 后可以实现「作者发 Release，维护者零操作」的安全更新；没有 token 时默认 `GITHUB_TOKEN` 受 `protect-main` ruleset 限制，会走 PR 流程，不会硬推失败。

### 配置 SYNC_BOT_TOKEN（可选）

1. 使用对仓库有 **规则集绕过权限** 的账号（Owner/Admin）创建 fine-grained PAT，授予：
   - **Contents**：Read and write
   - **Pull requests**：Read and write
2. 在本仓库 `Settings → Secrets and variables → Actions` 新建 secret `SYNC_BOT_TOKEN`。
3. 有 token：安全更新直推 `main`；提权更新仍然只开 PR。
4. 没有 token：安全更新与提权更新都走 PR，`main` 仍受 `validate` + 1 个 Owner Approve 保护。

> PAT 只放在 Actions secret 中，不要写进脚本、README 或日志。提权 PR 永远不会被机器人自动合并。

### 本地预览与手动同步

```bash
# 只巡检，不写 index.json
python3 scripts/sync_releases.py --dry-run \
  --output-json sync-result.json --summary-file sync-summary.md

# 写回权限未扩大的安全更新
python3 scripts/sync_releases.py --apply-safe \
  --output-json sync-result.json --summary-file sync-summary.md

# 只写回指定插件（用于提权审批分支）
python3 scripts/sync_releases.py --plugin-id melody.notes --apply-plugin melody.notes
```

不指定 `--apply-safe` / `--apply-plugin` 时只巡检、不写回 `index.json`。

可选设置 `GITHUB_TOKEN` 提高 API 限额。结构化 JSON 包含 `safe_updates`、`permission_review_updates`、`errors`，以及 `skipped` / `applied` 辅助信息。

## 七、协议兼容

- 宿主当前支持 `schema_version = 1`；更高的版本会拒绝解析，缺省则按当前版本处理。
- 索引是不可信输入：宿主会丢弃 `id` 非法的条目，并按 `id` 去重（保留首个）。
- `permissions` 与宿主 `PermissionSpec` 同构（V3 共 11 项），市场卡片与已安装卡片共用同一套权限徽章。
- `runtime_tier` / `sidecar_entries` 与宿主 `RuntimeTier` / `PluginManifest::sidecar_entries` 对齐；Sidecar 原生进程不在 WASM 沙箱内，索引必须显式声明，且只能经人工审批上架或升级。
- `icon_url` / `readme_url` 只是展示增强：宿主对非法地址会回退语义图标或忽略 README 地址，本仓库在 CI 阶段直接拒绝非法值。
- 索引拉取超时 8 秒、响应体上限 2 MiB；`index.json` 应保持精简，胖数据放在 Release 资产里。
- 未上架任何插件时，宿主会展示空市场，不会伪造可下载数据。

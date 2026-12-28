# `icexiv/.github`

IceXIV 组织级共享 GitHub Actions Reusable Workflows 与发布校验工具。

> **远端仓库对应**：本仓推送至 `https://github.com/icexiv/.github`（默认分支 `main`）。

## 发布路径契约

IceXIV 全生态产物（桌面应用安装包、RL 模型权重等）统一使用不可变 CDN 对象路径，不再使用 `shadow` 或内容寻址 CAS：

| 层级 | URL 契约 | 缓存与用途 |
| --- | --- | --- |
| **GitHub Release（国际/回退）** | `https://github.com/icexiv/<repo>/releases/download/<tag>/<filename>` | 源头发布资产与国际直连回退（滚动 `dev-build` 保持固定文件名） |
| **国内 CDN（正式版 / 模型，火山引擎 TOS `icexiv` 桶）** | `https://cdn.icexiv.top/releases/<repo>/<tag>/<filename>` | `Cache-Control: public, max-age=31536000, immutable` |
| **国内 CDN（滚动 `dev-build` / `dev` 通道）** | `https://cdn.icexiv.top/releases/<repo>/<tag>/<subpath>/<filename>` | `<subpath>` 取 `commit[:7]`（无 `commit` 时回退 `build-<build>`）；不可变路径统一 `Cache-Control: public, max-age=31536000, immutable`，发布新清单后自动清理旧目录 |
| **动态清单（腾讯云 Caddy）** | `https://icexiv.top/downloads/<manifest_name>.json` | `Cache-Control: no-cache`，SSH 强制命令原子替换 |

## 组织级 GitHub Secrets

在 `github.com/organizations/icexiv/settings/secrets/actions` 一次配置，业务仓通过 `secrets: inherit` 复用：

| Secret | 必填 | 用途 |
| --- | :---: | --- |
| `TOS_ACCESS_KEY` | 是 | 火山引擎 TOS Access Key（桶 `icexiv`，授权 `releases/*` 读写与清理） |
| `TOS_SECRET_KEY` | 是 | 火山引擎 TOS Secret Key |
| `DEPLOY_SSH_KEY` | 发布清单时必填 | 登录 `deploy@82.156.196.54` 的 Ed25519 私钥（受限 `publish-manifest`） |
| `DEPLOY_KNOWN_HOSTS` | 发布清单时必填 | `82.156.196.54` SSH 主机公钥指纹 |

## Reusable Workflow：`.github/workflows/mirror-release.yml`

### 输入参数

| Input | 默认值 | 说明 |
| --- | --- | --- |
| `repo` | 调用仓库名 | `icexiv/<repo>` 仓库名 |
| `tag` | *(必填)* | GitHub Release tag（如 `v0.1.0`、`dev-build`、`models-v1.0.0`） |
| `manifest-artifact` | `""` | 可选；携带业务仓生成的清单 JSON 的 Actions artifact 名称 |
| `manifest-file` | `manifest.json` | artifact 内的清单文件名 |
| `manifest-name` | 同 `repo` | 发布至 `https://icexiv.top/downloads/<manifest-name>.json` 的清单名 |
| `merge-channel` | `""` | 可选（`stable` \| `dev`）；先抓取线上现有清单并仅更新目标通道，保留另一通道 |
| `tos-bucket` | `icexiv` | 火山引擎 TOS 桶名 |
| `tos-endpoint` | `https://tos-s3-cn-beijing.volces.com` | 火山引擎 TOS S3 兼容 Endpoint |
| `cdn-base-url` | `https://cdn.icexiv.top` | 公网 CDN 基址 |
| `runs-on` | `'["ubuntu-latest"]'` | 可选；JSON 数组或字符串形式的 Runner 标签（如传入自托管 Mac mini 标签数组可国内直传 TOS） |

### 执行流程

1. 通过 `gh release download "$TAG" --repo "icexiv/$REPO"` 拉取 GitHub Release 全部资产至 `./release-assets`；
2. 若传入 `manifest-artifact`，调用 `scripts/mirror_release.py` 逐字节核对清单与实际资产的 `sha256`、`size` 及 URL 契约；对滚动通道（`tag == "dev-build"` 或 `merge-channel == "dev"`）提取不可变子目录 `<subpath>`（优先 `commit[:7]`，回退 `build-<build>`，均无则平铺），重写公开清单 `url` 为 `https://cdn.icexiv.top/releases/<repo>/<tag>/<subpath>/<filename>` 并保持 `fallback_url` 指向 GitHub Release 固定文件名；若传入 `merge-channel`，自动抓取线上现有清单并无损合并单通道；对多模型目录清单（`models` 列表），允许保留多个历史 tag 的模型条目：每条均核对对称 CDN / GitHub URL 与格式，仅对匹配本次 `$TAG` 的条目核对本地资产并随本次 Release 上传（且至少命中一条，同时拒绝 `assets_dir` 中混入未认领的历史模型文件），历史条目保持原有不可变路径不变；
3. 配置 `aws configure set default.s3.addressing_style virtual`（火山引擎 TOS S3 接口强制 Virtual-Hosted Style），并使用标准 S3 兼容 `aws s3 cp --recursive` 上传至 `s3://<tos-bucket>/releases/<repo>/<tag>/[<subpath>/]`（统一附 `Cache-Control: public, max-age=31536000, immutable`）；
4. 若传入 `manifest-artifact`，调用 `scripts/mirror_release.py verify-cdn` 校验公开清单中的全部 CDN URL 后，再经 `rsync` + `ssh deploy@82.156.196.54 "publish-manifest <name>.json.<run_id>.tmp"` 原子发布至 `https://icexiv.top/downloads/<manifest_name>.json`；本次发布条目强制执行完整 `GET`、字节数与 SHA-256 校验，多模型清单中的历史条目默认同样执行完整校验（也可通过 `--historical-verify head` 切为 `HEAD` 校验 HTTP 200 与 `Content-Length`），任一条目校验失败都会在发布清单前中止；
5. 清单发布成功后，若本次使用了滚动通道 `<subpath>`，调用 `scripts/mirror_release.py cleanup-tos --warn-only` 自动清理 `releases/<repo>/<tag>/` 下不属于当前 `<subpath>/` 前缀的旧对象（含历史平铺旧包与更早 `<old_sha7>/` 目录；强前缀防护且失败仅告警不阻断已成功发布）。

## 业务仓调用示例

### 1. 桌面应用双通道（`icexiv-craft-helper`、`eorzea`、`icexiv-app`）

```yaml
  mirror:
    needs: [plan, release]
    if: needs.plan.outputs.publish == 'true'
    uses: icexiv/.github/.github/workflows/mirror-release.yml@main
    with:
      tag: ${{ needs.plan.outputs.tag }}
      manifest-artifact: release-manifest
      manifest-file: manifest.json
      manifest-name: icexiv-craft-helper
      merge-channel: ${{ needs.plan.outputs.channel }}
    secrets: inherit
```

### 2. RL 模型目录（`icexiv-craft-rl`）

```yaml
  mirror:
    needs: [plan, release]
    uses: icexiv/.github/.github/workflows/mirror-release.yml@main
    with:
      repo: icexiv-craft-rl
      tag: ${{ needs.plan.outputs.tag }}
      manifest-artifact: release-manifest
      manifest-file: manifest.json
      manifest-name: icexiv-craft-rl
    secrets: inherit
```

## 本地验证

```bash
python3 -m unittest discover -s scripts/tests -v
```

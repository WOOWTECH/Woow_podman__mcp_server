# Odoo 20 帳號的 Podman 交付

來源為 Podman `d3699b275cba2c31056fb2510e754276195f6fa6`，手動移植 PaaS
`84b26d34dfbfcef817cd3dc813aae9290e34dc23` 的 20 帳號差異，並移植
`98c2a1f14f957407e0bb5dc0da97ce3b105b56d7` 的容量修補。fork base 仍是
`48f394d6fbce3c38a22b75f06e51ec208f230d91`，不重新同步整棵 core。
完整來源紀錄在 [`products/PROVENANCE.md`](../products/PROVENANCE.md)。

## 版本與容量

`products/deploy/catalog.json` 的共用 `image_version` 仍為
`paas-48f394d-podman.3`，`products.odoo.image_version` 覆寫為
`paas-48f394d-podman.5`（20 帳號版 `.4` 加上對外工具 hints 修正）。
（Hermes 另以 `products.hermes.image_version` 使用 `.6`，見 [`products/PROVENANCE.md`](../products/PROVENANCE.md)。）
Headscale 的 `VERSION` 仍為 `0.1.7-podman.2`。
`shared/catalog.py`、`build-release-images.sh`、`release_preflight.py` 都使用
同一個「產品覆寫，否則共用版本」規則；release wiring 驗證覆寫也符合 fork base。
下列正式發行步驟只建置 Odoo，其他產品保留既有版本。

`.5` 在 gateway 的 JSON／SSE `tools/list` 邊界，對 `submit_async_task`、
`cancel_async_task`、`index_knowledge`、`preview_write`、`validate_write`
沿用 HA 的 `CAUTIOUS_HINTS`：省略不符合保守值的已知 hints，保留已有的
保守值、未知 annotation 欄位及其餘工具 metadata。工具名稱、input/output schema、
child annotations、執行 lane 與寫入授權均維持原值。
此來源變更仍須通過 PR／merged-main 發行流程後才能建置目標主機映像。

Odoo 的 20 帳號包含預設帳號。每個帳號有獨立設定、token、工具權限、連線及
子行程 port。第 21 個回 HTTP 409／`profile_limit_reached`。其他產品的
`LaunchPolicy` 不變。共用 core 上限改為 19 個額外帳號，Logs 最多保留 22 個
惰性配置的緩衝區（每個 5000 行／2 MiB 訊息；估計總上限約 97.7 MiB），
gateway 共用連線池公式為 `(64 + 8) × (19 + 2) = 1512`，每帳號配額不變。

| 情境 | 記憶體行為 |
| --- | --- |
| 全新 Odoo install，無現有 env／未傳 `--memory` | 3g |
| 其他產品的新 install | 原本 1g |
| 已有 env 的 install 或 upgrade，未傳 `--memory` | 保留原值；舊 env 缺鍵時補 1g |
| `upgrade --memory 3g` | 明確改為 3g；至少 512m，只接受整數 m／g |
| 新版 upgrade 的 installer 失敗 | 回復原 env、原 unit／image ID、原資料及 MCP tokens；GUI session 失效 |

Odoo 容量公式是 `546 + 帳號數 × 100 MiB`：546 MiB 包含 gateway baseline 76、
safety 150 與最低請求預算 `16 × 20 = 320 MiB`；其他產品仍用原本的 256 MiB reserve。
20 帳號至少 2546 MiB；3g 是新安裝預設。新版在 1g 可啟動 4 個帳號，2g 可啟動
15 個。已存的 20 個帳號在 1g 重啟時仍全數保留，後 16 個顯示 `memory_capacity`；
升回 3g 後再啟動。這是 admission
估算，實際工作負載仍須在受限容器驗證。沒有新增 CPU 或 PID 上限。

預設 profile 沿用 legacy 啟動例外：低於完整預算所需的 646 MiB 仍可啟動，
但不能保證最壞情況的請求預算；額外 profile 仍受上述容量限制。

舊的 1g 安裝若已有六個帳號，僅升版並保留 1g 時，新容量保護會讓後兩個子行程
暫停啟動，資料與 token 保留。交付 20 帳號時請明確使用 `upgrade --memory 3g`。

正常 restart 保留 MCP token。操作員執行 `restore` 則撤銷備份中全部 20 個 token，
保留 profile index、連線與工具設定，GUI 密碼改為已安裝的 Podman secret。
自動 upgrade rollback 使用同一次升級前的備份，保留舊 MCP token。
新版的 20-profile volume 不應直接交給只辨識 6 profiles 的舊映像；需要退回舊版時，
使用該版升級前的資料備份與其 unit/env，並先在隔離環境驗證。

## 可執行驗證

使用已安裝相依的 Python 3.12，`PYTHONPATH` 指向這份 fork 的
`products/packages/mcp-admin-core` 與各 `products/apps/*`，避免 editable install
指向另一份 checkout。共用主 repo `.venv` 時只執行 Python，不執行 `uv sync` 或
build-time patches。本任務每次 pytest 都使用不同 evidence 子目錄：

```bash
# 從 repo 根目錄；PYTHON 指向現有、相容的 Python 3.12 環境。
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="$PWD/products/packages/mcp-admin-core"
for appdir in "$PWD"/products/apps/*; do
  [[ ! -d $appdir ]] || export PYTHONPATH="$PYTHONPATH:$appdir"
done
evidence="$PWD/.task-evidence/reproduce-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$evidence/tmp"
export TMPDIR="$evidence/tmp" MCP_ADMIN_CONFIG="$evidence/config.json"
# 共用環境含 PaaS 專用 pytest plugin，Podman fork 不載入該 plugin。
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
"$PYTHON" -B -m pytest -p pytest_asyncio.plugin -p anyio.pytest_plugin \
  -c products/packages/mcp-admin-core/pyproject.toml \
  --basetemp "$evidence/core" -o cache_dir="$evidence/cache-core" \
  products/packages/mcp-admin-core/tests -q
"$PYTHON" -B -m pytest -p pytest_asyncio.plugin -p anyio.pytest_plugin \
  --basetemp "$evidence/deploy" -o cache_dir="$evidence/cache-deploy" \
  products/deploy/shared/tests products/scripts/tests -q
"$PYTHON" -B -m pytest -p pytest_asyncio.plugin -p anyio.pytest_plugin \
  -c products/apps/odoo/pyproject.toml \
  --basetemp "$evidence/odoo" -o cache_dir="$evidence/cache-odoo" \
  products/apps/odoo/tests -q
node --test products/packages/mcp-admin-ui/src/*.test.js
python3 -B products/scripts/check-release-wiring.py
for script in products/deploy/manage.sh products/deploy/shared/lifecycle.sh \
  products/deploy/build-release-images.sh products/deploy/shared/tests/*.sh; do
  bash -n "$script" || exit
done
```

pi1 執行 bulk 測試前仍需依 AGENTS 估容量並跑 storage guard（保留 30 GiB）；
此片段不建立 venv 或下載依賴。`test_installer_memory.py` 執行真的 shell
installer/lifecycle/env/render/manifest/backup checksum/auth rotation，主機服務邊界
使用替身。`test_release_rollback.py` 另需真的 rootless Podman volume。

實際容器驗證須排入擁有者安排的測試環境：Linux、rootless Podman >= 4.9、
Quadlet generator、cgroup v2 memory delegation、可用的 user systemd、Python 3、
curl／tar／sha256sum；預留至少 3 GiB 容器記憶體及主機餘裕。
只有 Docker/dind 的 runner 可以建 OCI 候選，不能替代 Quadlet/systemd 驗證。
下列命令只對隔離測試主機與可丟棄 volume 使用，不能指向已安裝的服務：

```bash
products/deploy/shared/tests/quadlet-dryrun.sh
# TMPDIR 應指向本次 evidence 目錄。
python3 -B -m unittest products.deploy.shared.tests.test_release_rollback -v
products/deploy/shared/tests/container-smoke.sh odoo "$ODOO_CANDIDATE_IMAGE"
```

Odoo container smoke 在 3g 建立 20 帳號並拒絕第 21 個、逐一 initialize、檢查
20 個真 MCP sessions 的全部 380 組交叉存取（必須回 404）、token 撤銷／輪換；
移除再建立容器後，第二次啟動再次逐一 initialize 並重驗 380 組 session 隔離。
同一 volume 降到 1g 時核對 20 份設定保留、
4 個可啟動，再升到 3g；最後匯出／還原並驗證全部舊 tokens 被拒絕。
這個 smoke 的後端尚未設定，不代表真 Odoo ACL／資料操作驗證。

## 發行與升級

保留現行 clean main gate：`HEAD` 必須已合併於 fetched `origin/main`、checkout
乾淨。builder 使用 `git archive HEAD`，映像須帶正確 revision、fork base 與
build ID。feature branch 的測試映像不可繞過 release gate 當正式發行。
確認目標主機後，再執行：

```bash
git fetch origin
git checkout --detach origin/main
products/deploy/build-release-images.sh odoo
products/deploy/shared/tests/container-smoke.sh odoo \
  localhost/woow-odoo-mcp-admin:paas-48f394d-podman.5

# 在已授權的交付主機，選擇其中一個：
products/deploy/manage.sh odoo install --skip-release-signature
products/deploy/manage.sh odoo upgrade --skip-release-signature        # 僅升版，保留原 RAM
products/deploy/manage.sh odoo upgrade --skip-release-signature --memory 3g  # 啟用 20 帳號
```

installer 固定寫入驗證後的 image ID，維持 `Pull=never`。以上沿用現有 owner-approved
unsigned 流程；signed 流程仍有 fork 與 canonical source parity 不相等的既有限制，
沒有在本變更中改寫或放寬。詳見[發行證明](release-provenance-guard.md)。

截至 2026-12-02，[PR #43](https://github.com/WOOWTECH/Woow_podman__mcp_server/pull/43)
已合併至 main `991d66209c2301603c0f394917ab48c6e965b62b`，與 PR head
`0e2879b9c4e8d623a2b881462f06d6d540bd07d4` 的 tree 相同，merged-main 的
14 個 GitHub checks 全部成功。CI 已建置測試映像並通過 Odoo 20 帳號、
重啟／session 隔離、低 RAM 保留資料、restore 與 rootless volume rollback 驗證。

尚未在目標主機建置本次正式 merged-main image 或部署／升級服務。
`build-release-images.sh` 保留上述 clean merged-main gate，只建置本地
`localhost/…` 映像，不會 push 到遠端 registry。既有 rollout 紀錄僅稱
「owner's Podman host」，沒有可辨識的主機名稱或連線目標；本次沒有選定或
操作任何使用者 Podman 主機。

CI 連結、測試數字、歷史本機測試與主機紀錄查核範圍見
[驗證紀錄](odoo-20-accounts-verification-20261202.md)。

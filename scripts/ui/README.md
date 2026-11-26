# UI 流程校验（可选，需真实浏览器）

用 Playwright 驱动真实浏览器跑完整业务流程并截图。前置：后端已在 `http://127.0.0.1:8000` 运行。

```bash
./scripts/reset_db.sh                    # 干净演示数据
./scripts/dev_backend.sh &               # 启动后端（同时托管已构建前端）
cd scripts/ui
npm i
npx playwright install --with-deps chromium   # 首次安装浏览器
OUT_DIR=ui-shots node flow.mjs           # 主流程：排料→领料→报工→余料验收
OUT_DIR=ui-shots node extra.mjs          # 两人领同一根 + 项目签收缺件
OUT_DIR=ui-shots-splice node splice_flow.mjs   # 拼接：复核→预留→领取→胶接固化→验收→发货
```

> 若在无 GUI 依赖的最小容器内运行，可设置 `CHROME_PATH` 指向自带 chromium，并用 `LD_LIBRARY_PATH`
> 指向本地解压的 GUI 依赖库；`HOME` 需可写（crashpad 需要）。脚本会读取 `CHROME_PATH` 环境变量。

脚本内的账号与密码见仓库根 `README.md`；每一步截图输出到 `OUT_DIR`。

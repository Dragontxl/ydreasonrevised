# gitee-jiuyan

Gitee Go 版本的 jiuyan 采集器，用于自动抓取九研社异动解析数据。

## 功能

- 从九研社网站抓取异动解析数据
- 生成 xlsx 文件（按板块分 sheet）
- 自动同步 cookies 到 R2
- 上传 xlsx 到 R2

## 环境变量

| 变量名 | 说明 | 必填 |
|--------|------|------|
| `R2_ACCOUNT_ID` | Cloudflare 账户 ID | 是 |
| `R2_S3_ACCESS_KEY_ID` | R2 S3 Access Key | 是 |
| `R2_S3_SECRET_ACCESS_KEY` | R2 S3 Secret Key | 是 |
| `JIUYAN_HEADLESS` | 无头模式 (1=开启) | 否 |
| `JIUYAN_OUTPUT_PATH` | 输出文件路径 | 否 |
| `JIUYAN_COOKIES_PATH` | cookies 文件路径 | 否 |
| `JIUYAN_BROWSER_DATA_DIR` | 浏览器数据目录 | 否 |

## 本地运行

```bash
# 设置环境变量
export R2_ACCOUNT_ID=your_account_id
export R2_S3_ACCESS_KEY_ID=your_access_key
export R2_S3_SECRET_ACCESS_KEY=your_secret_key

# 运行采集
go run main.go

# 或者编译后运行
go build -o jiuyan-scraper .
./jiuyan-scraper
```

## Gitee Go 配置

1. 在仓库设置中添加以下 secrets:
   - `R2_ACCOUNT_ID`
   - `R2_S3_ACCESS_KEY_ID`
   - `R2_S3_SECRET_ACCESS_KEY`

2. 手动触发 pipeline:
   - 进入 Gitee Go 页面
   - 选择 `gitee-jiuyan` pipeline
   - 点击"运行"

## 文件结构

```
gitee-jiuyan/
├── main.go           # 主程序
├── go.mod            # Go 模块定义
├── go.sum            # 依赖校验
└── README.md         # 说明文档
```

## 注意事项

- 首次运行需要手动登录（非无头模式）
- cookies 会自动保存并同步到 R2
- 后续运行会从 R2 读取 cookies
- 如果 cookies 过期，需要重新登录

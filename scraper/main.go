package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"io/ioutil"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/aws/aws-sdk-go-v2/service/s3"
	"github.com/go-rod/rod"
	"github.com/go-rod/rod/lib/launcher"
	"github.com/go-rod/rod/lib/proto"
	"github.com/xuri/excelize/v2"
	"golang.org/x/net/html"
)

const defaultUserDataDir = "jiuyan_browser_data"

type StockInfo struct {
	Board     string
	Name      string
	Code      string
	Price     string
	Boards    string
	Change    string
	LimitTime string
	Title     string
	Content   string
}

type ModuleData struct {
	Name        string
	Description string
	Stocks      []StockInfo
}

func main() {
	url := "https://www.jiuyangongshe.com/action"

	// 配置路径（支持环境变量覆盖）
	cookiesPath := os.Getenv("JIUYAN_COOKIES_PATH")
	if cookiesPath == "" {
		cookiesPath = "jiuyan_cookies.json"
	}
	userDataDir := os.Getenv("JIUYAN_BROWSER_DATA_DIR")
	if userDataDir == "" {
		userDataDir = defaultUserDataDir
	}

	fmt.Println("🚀 启动浏览器（带持久化登录态）...")

	// 设置用户数据目录
	userDataPath, err := filepath.Abs(userDataDir)
	if err != nil {
		fmt.Printf("❌ 获取用户数据目录失败: %v\n", err)
		return
	}

	// 启动浏览器 - 增加更多稳定性参数确保登录态持久化
	headless := os.Getenv("JIUYAN_HEADLESS") == "1"
	l := launcher.New().
		UserDataDir(userDataPath).
		Headless(headless).
		Set("disable-blink-features", "AutomationControlled").
		Set("lang", "zh-CN").
		Set("no-sandbox", "").
		Set("disable-gpu", "").
		Set("disable-dev-shm-usage", "").
		Set("disable-software-rasterizer", "").
		Set("start-maximized", "").
		Set("enable-features", "NetworkServiceInProcess,NetworkService").
		Set("disable-features", "IsolateOrigins,site-per-process")

	// 获取控制URL
	controlURL := l.MustLaunch()

	browser := rod.New().ControlURL(controlURL).MustConnect()
	defer func() {
		if r := recover(); r != nil {
			fmt.Printf("⚠️ 程序发生panic: %v\n", r)
		}
		// 先保存当前 cookies 到 JSON（CDP 能读到未加密的值，作为持久化备份）
		fmt.Println("💾 正在保存 cookies 到本地...")
		saveCookiesToJSON(browser, cookiesPath)
		// 同步 cookies 到 R2
		fmt.Println("☁️  同步 cookies 到 R2...")
		uploadCookiesToR2(cookiesPath)
		// 再让浏览器正常关闭（通过 CDP），cookies 会自动 flush 到 userDataDir
		fmt.Println("🌐 正在关闭浏览器...")
		browser.MustClose()
		// 等待浏览器进程完全退出，确保 cookies 完成落盘
		time.Sleep(2 * time.Second)
		fmt.Println("✅ 浏览器已关闭，登录态已保存")
	}()

	page := browser.MustPage()
	page.MustSetViewport(1400, 900, 1, false)

	// 从 R2 下载 cookies（如果可用）
	fmt.Println("📥 从 R2 读取 cookies...")
	if _, ok := downloadCookiesFromR2(cookiesPath); ok {
		fmt.Println("  ✅ 已获取 R2 cookies")
	} else {
		fmt.Println("  ℹ️ 使用本地 cookies（如有）")
	}

	// 尝试从上次保存的 JSON 恢复 cookies
	if err := restoreCookiesFromJSON(browser, cookiesPath); err != nil {
		fmt.Printf("⚠️ 恢复 cookies 失败: %v\n", err)
	}

	page.MustNavigate(url)

	// 等待页面加载完成（SPA页面不适合用WaitStable，用固定等待+DOM检测）
	fmt.Println("⏳ 等待页面加载...")
	time.Sleep(5 * time.Second)

	// 诊断日志：检查页面状态
	info, _ := page.Info()
	fmt.Printf("📄 当前页面URL: %s\n", info.URL)
	fmt.Printf("📄 当前页面标题: %s\n", info.Title)

	// 检查cookies
	cookies, err := page.Cookies([]string{info.URL})
	if err == nil {
		fmt.Printf("🍪 当前Cookies数量: %d\n", len(cookies))
		for _, cookie := range cookies {
			fmt.Printf("   - %s: %s (domain: %s, expires: %s)\n", cookie.Name, cookie.Value, cookie.Domain, cookie.Expires)
		}
	}

	// 检查认证后才显示的元素（反证法）
	// 注意：page.Element 会无限等待元素出现，必须加超时，否则页面 DOM 还没渲染时会卡死。
	// 这里用 2 秒超时足够：页面已 sleep 5 秒，元素若存在应该早就渲染了。
	authenticatedElements := []string{
		"li.module",
		"div.yd-tabs_item",
	}

	var hasAuthenticatedElement bool
	for _, selector := range authenticatedElements {
		el, err := page.Timeout(2 * time.Second).Element(selector)
		if err == nil && el != nil {
			if visible, _ := el.Visible(); visible {
				hasAuthenticatedElement = true
				fmt.Printf("✅ 检测到认证后元素: %s\n", selector)
				break
			}
		}
	}

	// 检查登录状态 - 使用多信号检测
	fmt.Println("\n🔍 检查登录状态...")
	isLoggedIn := false

	// 信号0（最可靠）：检查 admin cookie 是否存在且包含 sessionToken
	// admin cookie 明文存储了用户信息（含 sessionToken），是登录态最直接的证据
	hasAdminCookie := false
	for _, cookie := range cookies {
		if cookie.Name == "admin" && strings.Contains(cookie.Value, "sessionToken") {
			hasAdminCookie = true
			fmt.Println("   ✓ 检测到 admin cookie（含 sessionToken）")
			break
		}
	}
	if hasAdminCookie {
		isLoggedIn = true
	}

	// 信号1：检查是否存在登录相关URL
	if !strings.Contains(info.URL, "login") && !strings.Contains(info.URL, "signin") {
		isLoggedIn = true
		fmt.Println("   ✓ URL不包含登录路径")
	}

	// 信号2：检查认证后元素是否可见
	if hasAuthenticatedElement {
		isLoggedIn = true
		fmt.Println("   ✓ 检测到认证后元素")
	}

	// 信号3：检查登录按钮（仅作为辅助警告，不覆盖已通过的判断）
	// 九研页面在未登录时会弹出「登录注册」弹窗，里面包含"手机快捷登录"文字；
	// 但如果 DOM 结构变化或登录按钮被移到 footer/菜单里，仅凭此可能误判。
	// 因此：信号3 只做「反向佐证」，不单独推翻信号1/2 的正向判断。
	loginSelector := "text=手机快捷登录"
	loginBtnVisible := false
	if el, err := page.Timeout(2 * time.Second).Element(loginSelector); err == nil && el != nil {
		if visible, _ := el.Visible(); visible {
			loginBtnVisible = true
			fmt.Println("   ⚠ 检测到登录按钮可见（辅助信号）")
		} else {
			fmt.Println("   ✓ 登录按钮不可见")
		}
	} else {
		fmt.Println("   ✓ 未找到登录按钮")
	}

	// 综合判断：只有正向信号（admin cookie + URL + 认证元素）都不通过，且登录按钮可见时才判定为未登录
	loginCheckPassed := isLoggedIn
	if loginCheckPassed && loginBtnVisible {
		// 正向信号通过但登录按钮可见 —— 页面可能处于半登录/弹窗状态，谨慎处理
		fmt.Println("   🟡 正向信号通过但检测到登录按钮，进一步检查页面头部登录入口...")
		if el2, err := page.Timeout(2 * time.Second).Element("text=登录注册"); err == nil && el2 != nil {
			if visible, _ := el2.Visible(); visible {
				fmt.Println("   🟡 页面顶部仍有「登录注册」按钮，判定为未登录")
				loginCheckPassed = false
			}
		}
	}
	isLoggedIn = loginCheckPassed

	if !isLoggedIn {
		fmt.Println("\n⚠️⚠️⚠️ 登录态已失效！⚠️⚠️⚠️")
		fmt.Println("请在弹出的浏览器窗口中手动扫码登录...")
		fmt.Println("登录成功后，请回到终端按回车键继续\n")
		fmt.Print("👉 按回车键继续抓取...")
		fmt.Scanln()
		time.Sleep(3 * time.Second)

		// 登录成功后点击「全部异动解析」刷新内容
		fmt.Println("🔄 登录成功后刷新页面内容...")
		if !clickTabAllActions(page) {
			// 登录后 SPA 可能仍停留在未登录视图，整页刷新让站点按登录态重渲染后再试
			fmt.Println("  🔄 标签页点击未生效，整页刷新后重试...")
			page.MustReload()
			time.Sleep(5 * time.Second)
			clickTabAllActions(page)
		}
	} else {
		fmt.Println("✅ 已登录或无需登录")
	}

	// 等待页面内容加载
	time.Sleep(3 * time.Second)

	// 检查页面是否加载成功
	if !checkPageLoaded(page) {
		fmt.Println("\n⚠️ 页面可能未正确加载，尝试自动刷新...")
		page.MustReload()
		time.Sleep(5 * time.Second)
	}

	// 确保点击「全部异动解析」（已登录时也执行）
	clickTabAllActions(page)

	// 滚动加载 - 使用与Python相同的逻辑
	safeScrollLoad(page)

	// 展开板块
	safeClickExpandBlocks(page)

	// 再次滚动
	safeScrollLoad(page)

	time.Sleep(3 * time.Second)

	fmt.Println("🔍 开始提取内容...")
	htmlContent := page.MustHTML()
	fmt.Printf("📊 页面内容大小: %d 字符\n", len(htmlContent))

	// 保存HTML用于调试
	err = ioutil.WriteFile("debug_page.html", []byte(htmlContent), 0644)
	if err != nil {
		fmt.Printf("⚠️ 保存调试文件失败: %v\n", err)
	} else {
		fmt.Println("📄 已保存页面HTML到 debug_page.html")
	}

	// 解析HTML - 使用与Python相同的BeautifulSoup逻辑
	fmt.Println("🔍 解析HTML提取数据...")
	doc, err := html.Parse(strings.NewReader(htmlContent))
	if err != nil {
		fmt.Printf("❌ 解析HTML失败: %v\n", err)
		return
	}

	modules := extractModules(doc)
	fmt.Printf("找到 %d 个板块\n", len(modules))

	if len(modules) == 0 {
		fmt.Println("\n❌ 未找到任何板块数据！")
		fmt.Println("请检查 debug_page.html 文件，确认页面内容是否正确加载")
		return
	}

	// 创建Excel文件
	f := excelize.NewFile()
	defer func() {
		if err := f.Close(); err != nil {
			fmt.Printf("⚠️ 关闭Excel文件失败: %v\n", err)
		}
	}()

	// 创建板块汇总Sheet
	summarySheet := "板块汇总"
	_, err = f.NewSheet(summarySheet)
	if err != nil {
		fmt.Printf("❌ 创建工作表失败: %v\n", err)
		return
	}

	// 删除默认的Sheet1
	f.DeleteSheet("Sheet1")

	// 设置板块汇总为活跃Sheet
	summaryIdx, _ := f.GetSheetIndex(summarySheet)
	f.SetActiveSheet(summaryIdx)

	// 设置汇总表头
	summaryHeaders := []string{"序号", "板块名称", "题材描述", "个股数量", "涨停个股列表"}
	for col, header := range summaryHeaders {
		cell, _ := excelize.CoordinatesToCellName(col+1, 1)
		f.SetCellValue(summarySheet, cell, header)

		style, _ := f.NewStyle(&excelize.Style{
			Font: &excelize.Font{Family: "微软雅黑", Size: 12, Bold: true, Color: "#FFFFFF"},
			Fill: excelize.Fill{Type: "pattern", Color: []string{"#4472C4"}, Pattern: 1},
			Alignment: &excelize.Alignment{Horizontal: "center", Vertical: "center"},
		})
		f.SetCellStyle(summarySheet, cell, cell, style)
	}

	// 设置列宽
	f.SetColWidth(summarySheet, "A", "A", 6)
	f.SetColWidth(summarySheet, "B", "B", 20)
	f.SetColWidth(summarySheet, "C", "C", 60)
	f.SetColWidth(summarySheet, "D", "D", 8)
	f.SetColWidth(summarySheet, "E", "E", 50)

	var allStocks []StockInfo
	processedBoards := 0

	for idx, module := range modules {
		fmt.Printf("📝 处理第 %d 个板块: %s\n", idx+1, module.Name)

		if len(module.Stocks) == 0 {
			fmt.Printf("  ⚠️ 无个股数据，跳过\n")
			continue
		}

		// 使用defer recover捕获可能的panic
		func() {
			defer func() {
				if r := recover(); r != nil {
					fmt.Printf("  ⚠️ 处理板块 %s 时发生错误: %v，跳过此板块\n", module.Name, r)
				}
			}()

			// 创建个股Sheet
			sheetName := module.Name
			if len(sheetName) > 31 {
				sheetName = sheetName[:31]
			}
			originalName := sheetName
			counter := 1
			for {
				sheetIdx, err := f.GetSheetIndex(sheetName)
				if err != nil || sheetIdx < 0 {
					break
				}
				sheetName = fmt.Sprintf("%s_%d", originalName[:min(27, len(originalName))], counter)
				counter++
			}

			_, err = f.NewSheet(sheetName)
			if err != nil {
				fmt.Printf("  ❌ 创建工作表失败: %v\n", err)
				return
			}

			// 设置个股表头
			stockHeaders := []string{"序号", "股票名称", "股票代码", "最新价", "连板情况", "涨跌幅", "涨停时间", "解析标题", "详细内容"}
			for col, header := range stockHeaders {
				cell, _ := excelize.CoordinatesToCellName(col+1, 1)
				f.SetCellValue(sheetName, cell, header)

				style, _ := f.NewStyle(&excelize.Style{
					Font: &excelize.Font{Family: "微软雅黑", Size: 11, Bold: true, Color: "#FFFFFF"},
					Fill: excelize.Fill{Type: "pattern", Color: []string{"#70AD47"}, Pattern: 1},
					Alignment: &excelize.Alignment{Horizontal: "center", Vertical: "center"},
					Border: []excelize.Border{
						{Type: "left", Color: "#000000", Style: 1},
						{Type: "right", Color: "#000000", Style: 1},
						{Type: "top", Color: "#000000", Style: 1},
						{Type: "bottom", Color: "#000000", Style: 1},
					},
				})
				f.SetCellStyle(sheetName, cell, cell, style)
			}

			// 设置列宽
			f.SetColWidth(sheetName, "A", "A", 6)
			f.SetColWidth(sheetName, "B", "B", 18)
			f.SetColWidth(sheetName, "C", "C", 14)
			f.SetColWidth(sheetName, "D", "D", 10)
			f.SetColWidth(sheetName, "E", "E", 12)
			f.SetColWidth(sheetName, "F", "F", 10)
			f.SetColWidth(sheetName, "G", "G", 12)
			f.SetColWidth(sheetName, "H", "H", 50)
			f.SetColWidth(sheetName, "I", "I", 80)

			// 在个股数据上方添加板块总体情况
			f.SetCellValue(sheetName, "A2", "板块名称")
			f.SetCellValue(sheetName, "B2", module.Name)
			f.SetCellValue(sheetName, "C2", "题材描述")
			f.SetCellValue(sheetName, "D2", module.Description)
			f.SetCellValue(sheetName, "E2", "个股数量")
			f.SetCellValue(sheetName, "F2", len(module.Stocks))

			// 填充个股数据（从第4行开始）
			for rowIdx, stock := range module.Stocks {
				rowNum := rowIdx + 4

				f.SetCellValue(sheetName, fmt.Sprintf("A%d", rowNum), rowIdx+1)
				f.SetCellValue(sheetName, fmt.Sprintf("B%d", rowNum), stock.Name)
				f.SetCellValue(sheetName, fmt.Sprintf("C%d", rowNum), stock.Code)
				f.SetCellValue(sheetName, fmt.Sprintf("D%d", rowNum), stock.Price)
				f.SetCellValue(sheetName, fmt.Sprintf("E%d", rowNum), stock.Boards)
				f.SetCellValue(sheetName, fmt.Sprintf("F%d", rowNum), stock.Change)
				f.SetCellValue(sheetName, fmt.Sprintf("G%d", rowNum), stock.LimitTime)
				f.SetCellValue(sheetName, fmt.Sprintf("H%d", rowNum), stock.Title)
				f.SetCellValue(sheetName, fmt.Sprintf("I%d", rowNum), stock.Content)

				stock.Board = module.Name
				allStocks = append(allStocks, stock)
			}

			// 冻结窗格（冻结前3行：表头 + 板块信息）
			f.SetPanes(sheetName, &excelize.Panes{
				Freeze:      true,
				XSplit:      0,
				YSplit:      3,
				TopLeftCell: "A4",
				ActivePane:  "bottomLeft",
			})

			// 填充汇总表
			summaryRow := processedBoards + 2
			f.SetCellValue(summarySheet, fmt.Sprintf("A%d", summaryRow), processedBoards+1)
			f.SetCellValue(summarySheet, fmt.Sprintf("B%d", summaryRow), module.Name)
			f.SetCellValue(summarySheet, fmt.Sprintf("C%d", summaryRow), module.Description)
			f.SetCellValue(summarySheet, fmt.Sprintf("D%d", summaryRow), len(module.Stocks))

			stockNames := make([]string, 0, min(5, len(module.Stocks)))
			for i := 0; i < min(5, len(module.Stocks)); i++ {
				stockNames = append(stockNames, module.Stocks[i].Name)
			}
			stockList := strings.Join(stockNames, ", ")
			if len(module.Stocks) > 5 {
				stockList = fmt.Sprintf("%s 等%d只", stockList, len(module.Stocks))
			}
			f.SetCellValue(summarySheet, fmt.Sprintf("E%d", summaryRow), stockList)

			processedBoards++
			fmt.Printf("  ✅ 成功处理，已添加 %d 只个股\n", len(module.Stocks))
		}()
	}

	// 创建所有个股汇总Sheet
	if len(allStocks) > 0 {
		allStocksSheet := "所有个股汇总"
		_, err = f.NewSheet(allStocksSheet)
		if err != nil {
			fmt.Printf("❌ 创建工作表失败: %v\n", err)
		} else {
			allHeaders := []string{"板块", "股票名称", "股票代码", "最新价", "连板情况", "涨跌幅", "涨停时间", "解析标题"}
			for col, header := range allHeaders {
				cell, _ := excelize.CoordinatesToCellName(col+1, 1)
				f.SetCellValue(allStocksSheet, cell, header)

				style, _ := f.NewStyle(&excelize.Style{
					Font: &excelize.Font{Family: "微软雅黑", Size: 11, Bold: true, Color: "#FFFFFF"},
					Fill: excelize.Fill{Type: "pattern", Color: []string{"#ED7D31"}, Pattern: 1},
					Alignment: &excelize.Alignment{Horizontal: "center", Vertical: "center"},
				})
				f.SetCellStyle(allStocksSheet, cell, cell, style)
			}

			f.SetColWidth(allStocksSheet, "A", "A", 20)
			f.SetColWidth(allStocksSheet, "B", "B", 18)
			f.SetColWidth(allStocksSheet, "C", "C", 14)
			f.SetColWidth(allStocksSheet, "D", "D", 10)
			f.SetColWidth(allStocksSheet, "E", "E", 12)
			f.SetColWidth(allStocksSheet, "F", "F", 10)
			f.SetColWidth(allStocksSheet, "G", "G", 12)
			f.SetColWidth(allStocksSheet, "H", "H", 60)

			for rowIdx, stock := range allStocks {
				rowNum := rowIdx + 2
				f.SetCellValue(allStocksSheet, fmt.Sprintf("A%d", rowNum), stock.Board)
				f.SetCellValue(allStocksSheet, fmt.Sprintf("B%d", rowNum), stock.Name)
				f.SetCellValue(allStocksSheet, fmt.Sprintf("C%d", rowNum), stock.Code)
				f.SetCellValue(allStocksSheet, fmt.Sprintf("D%d", rowNum), stock.Price)
				f.SetCellValue(allStocksSheet, fmt.Sprintf("E%d", rowNum), stock.Boards)
				f.SetCellValue(allStocksSheet, fmt.Sprintf("F%d", rowNum), stock.Change)
				f.SetCellValue(allStocksSheet, fmt.Sprintf("G%d", rowNum), stock.LimitTime)
				f.SetCellValue(allStocksSheet, fmt.Sprintf("H%d", rowNum), stock.Title)
			}
		}
	}

	// 保存Excel文件（默认路径，可通过环境变量覆盖）
	outPath := os.Getenv("JIUYAN_OUTPUT_PATH")
	if outPath == "" {
		outPath = `F:\GO\stock-merged - Kvideo web\build\bin\abnormal.xlsx`
	}
	if err := f.SaveAs(outPath); err != nil {
		fmt.Printf("❌ 保存文件失败: %v\n", err)
		return
	}

	absPath, _ := filepath.Abs(outPath)
	fmt.Printf("\n%s\n", strings.Repeat("=", 60))
	fmt.Printf("✅ 成功处理 %d 个板块\n", processedBoards)
	fmt.Printf("📊 共提取 %d 只个股\n", len(allStocks))
	fmt.Printf("📁 文件已保存为: %s\n", absPath)

	// headless 模式下跳过等待输入
	if os.Getenv("JIUYAN_HEADLESS") != "1" {
		fmt.Print("\n按回车键退出...")
		fmt.Scanln()
	}
}

func checkPageLoaded(page *rod.Page) bool {
	fmt.Println("🔍 检查页面加载状态...")

	// 获取页面标题
	info, err := page.Info()
	if err == nil {
		fmt.Printf("  页面标题: %s\n", info.Title)
	}

	// 等待页面稳定
	time.Sleep(3 * time.Second)

	// 检查是否有板块内容（认证后才显示的元素）
	modules, err := page.Elements("li.module")
	if err == nil {
		fmt.Printf("  检测到 %d 个板块\n", len(modules))
		if len(modules) > 0 {
			return true
		}
	}

	// 检查其他认证后元素
	tabs, err := page.Elements("div.yd-tabs_item")
	if err == nil && len(tabs) > 0 {
		fmt.Printf("  检测到 %d 个标签页\n", len(tabs))
		return true
	}

	fmt.Println("  ⚠️ 未检测到页面内容，可能需要刷新")
	return false
}

func safeScrollLoad(page *rod.Page) {
	fmt.Println("📜 开始滚动加载内容...")

	lastHeight := 0
	scrollAttempts := 0
	maxScrolls := 10

	for i := 0; i < maxScrolls; i++ {
		// 滚动到底部
		_, err := page.Eval("() => { window.scrollTo(0, document.body.scrollHeight); }")
		if err != nil {
			fmt.Printf("  ⚠️ 滚动失败: %v\n", err)
			break
		}

		// 等待新内容加载
		time.Sleep(2 * time.Second)

		// 获取新高度
		result, err := page.Eval("() => document.body.scrollHeight")
		if err != nil {
			fmt.Printf("  ⚠️ 获取高度失败: %v\n", err)
			break
		}

		// 安全地解析返回值
		var newHeight int
		if result.Value.Num() != 0 {
			newHeight = int(result.Value.Num())
		} else {
			fmt.Printf("  ⚠️ 获取到的页面高度为空\n")
			continue
		}

		// 如果高度不再变化，说明加载完成
		if newHeight == lastHeight {
			fmt.Printf("  滚动 %d 次后，页面高度不再变化，停止滚动\n", i+1)
			break
		}

		lastHeight = newHeight
		scrollAttempts++
		fmt.Printf("  已完成滚动 %d 次，高度: %d\n", scrollAttempts, newHeight)
	}

	// 滚动回顶部
	page.Eval("() => { window.scrollTo(0, 0); }")
	time.Sleep(1 * time.Second)

	fmt.Printf("✅ 滚动完成，共滚动 %d 次\n", scrollAttempts)
}

func safeClickExpandBlocks(page *rod.Page) {
	fmt.Println("📂 开始展开所有板块...")
	clickedCount := 0

	// 等待页面稳定
	time.Sleep(2 * time.Second)

	// 使用JavaScript直接执行点击（函数表达式，rod 自动调用）
	jsCode := `function() {
		var __clickCount = 0;
		var __expandButtons = document.querySelectorAll('.expand-action');
		for (var __i = 0; __i < __expandButtons.length; __i++) {
			var __btn = __expandButtons[__i];
			if (__btn.textContent && __btn.textContent.indexOf('展开') !== -1) {
				__btn.scrollIntoView({block: 'center', behavior: 'instant'});
				__btn.click();
				__clickCount++;
			}
		}
		return __clickCount;
	}`

	result, err := page.Eval(jsCode)
	if err == nil {
		clickedCount = int(result.Value.Num())
		fmt.Printf("  ✅ JavaScript方式点击了 %d 个按钮\n", clickedCount)
		time.Sleep(3 * time.Second)
	} else {
		fmt.Printf("  ⚠️ JavaScript点击失败: %v\n", err)
	}

	// 如果JS点击失败，尝试逐个点击
	if clickedCount == 0 {
		elements, err := page.Elements(".expand-action")
		if err == nil {
			count := len(elements)
			fmt.Printf("  找到 %d 个展开按钮\n", count)
			for i := 0; i < min(count, 30); i++ {
				elements[i].ScrollIntoView()
				time.Sleep(300 * time.Millisecond)
				elements[i].Click(proto.InputMouseButtonLeft, 1)
				clickedCount++
				time.Sleep(500 * time.Millisecond)
			}
			fmt.Printf("  ✅ 逐个点击了 %d 个按钮\n", clickedCount)
		}
	}

	time.Sleep(3 * time.Second)
}

func extractModules(doc *html.Node) []ModuleData {
	var modules []ModuleData

	var findModules func(*html.Node)
	findModules = func(n *html.Node) {
		if n.Type == html.ElementNode && n.Data == "li" {
			// 检查是否有module类
			var hasModuleClass bool
			for _, attr := range n.Attr {
				if attr.Key == "class" && strings.Contains(attr.Val, "module") {
					hasModuleClass = true
					break
				}
			}

			if hasModuleClass {
				module := ModuleData{}

				// 提取板块名称
				titleElem := findElementByClass(n, "div", "fs18-bold", "lf")
				if titleElem != nil {
					module.Name = getTextContent(titleElem)
				}

				// 提取题材描述
				descElem := findElementByClass(n, "div", "mtb8", "fs16", "text-justify")
				if descElem != nil {
					desc := getTextContent(descElem)
					if strings.HasPrefix(desc, "题材：") {
						desc = strings.TrimPrefix(desc, "题材：")
					}
					module.Description = desc
				}

				// 提取个股数据
				module.Stocks = extractStockData(n)

				if module.Name != "" && len(module.Stocks) > 0 {
					modules = append(modules, module)
					fmt.Printf("  提取到板块: %s, 个股数量: %d\n", module.Name, len(module.Stocks))
				}
			}
		}

		for c := n.FirstChild; c != nil; c = c.NextSibling {
			findModules(c)
		}
	}

	findModules(doc)
	return modules
}

func extractStockData(n *html.Node) []StockInfo {
	var stocks []StockInfo

	var findRows func(*html.Node)
	findRows = func(node *html.Node) {
		if node.Type == html.ElementNode && node.Data == "li" {
			// 检查是否有row类
			var hasRow bool
			for _, attr := range node.Attr {
				if attr.Key == "class" && strings.Contains(attr.Val, "row") {
					hasRow = true
					break
				}
			}

			if hasRow {
				stock := StockInfo{}

				// 提取股票名称
				nameElem := findElementByClass(node, "div", "shrink", "fs15-bold")
				if nameElem != nil {
					stock.Name = getTextContent(nameElem)
				}

				// 提取股票代码
				codeElem := findElementByClass(node, "div", "shrink", "fs12-bold-ash", "force-wrap")
				if codeElem != nil {
					stock.Code = getTextContent(codeElem)
				}

				// 提取最新价
				priceElem := findElementByClass(node, "div", "shrink", "number")
				if priceElem != nil {
					stock.Price = getTextContent(priceElem)
				}

				// 提取连板情况
				boardsElem := findElementByClass(node, "div", "sort")
				if boardsElem != nil {
					stock.Boards = getTextContent(boardsElem)
				}

				// 提取涨跌幅
				changeElem := findElementByClass(node, "div", "shrink", "cred")
				if changeElem != nil {
					stock.Change = getTextContent(changeElem)
				}

				// 提取涨停时间
			// 找到所有包含shrink类的div
			var timeElem *html.Node
			var findTimeElem func(*html.Node)
			findTimeElem = func(n *html.Node) {
				if n.Type == html.ElementNode && n.Data == "div" {
					// 检查是否有shrink和fs15类，但不是fs15-bold
					for _, attr := range n.Attr {
						if attr.Key == "class" {
							if strings.Contains(attr.Val, "shrink") && strings.Contains(attr.Val, "fs15") && !strings.Contains(attr.Val, "fs15-bold") {
								timeElem = n
								return
							}
						}
					}
				}
				for c := n.FirstChild; c != nil; c = c.NextSibling {
					findTimeElem(c)
					if timeElem != nil {
						return
					}
				}
			}
			findTimeElem(node)
			if timeElem != nil {
				stock.LimitTime = getTextContent(timeElem)
			}

				// 提取标题和内容
				contentElem := findElementByTag(node, "pre")
				if contentElem != nil {
					content := getTextContent(contentElem)
					lines := strings.Split(content, "\n")
					if len(lines) > 0 {
						stock.Title = strings.TrimSpace(lines[0])
						if len(lines) > 1 {
							stock.Content = strings.TrimSpace(strings.Join(lines[1:], "\n"))
						}
					}
				}

				if stock.Name != "" {
					stocks = append(stocks, stock)
				}
			}
		}

		for c := node.FirstChild; c != nil; c = c.NextSibling {
			findRows(c)
		}
	}

	findRows(n)
	return stocks
}

// findElementByClass 查找包含指定类名的元素
func findElementByClass(n *html.Node, tagName string, classNames ...string) *html.Node {
	var find func(*html.Node) *html.Node
	find = func(node *html.Node) *html.Node {
		if node.Type == html.ElementNode && node.Data == tagName {
			// 检查类名
			for _, attr := range node.Attr {
				if attr.Key == "class" {
					allMatch := true
					for _, className := range classNames {
						if !strings.Contains(attr.Val, className) {
							allMatch = false
							break
						}
					}
					if allMatch {
						return node
					}
				}
			}
		}

		for c := node.FirstChild; c != nil; c = c.NextSibling {
			if result := find(c); result != nil {
				return result
			}
		}
		return nil
	}
	return find(n)
}

// findElementByTag 查找指定标签名的元素
func findElementByTag(n *html.Node, tagName string) *html.Node {
	var find func(*html.Node) *html.Node
	find = func(node *html.Node) *html.Node {
		if node.Type == html.ElementNode && node.Data == tagName {
			return node
		}

		for c := node.FirstChild; c != nil; c = c.NextSibling {
			if result := find(c); result != nil {
				return result
			}
		}
		return nil
	}
	return find(n)
}

func getTextContent(n *html.Node) string {
	var text string
	var getText func(*html.Node)
	getText = func(node *html.Node) {
		if node.Type == html.TextNode {
			text += node.Data
		}
		for c := node.FirstChild; c != nil; c = c.NextSibling {
			getText(c)
		}
	}
	getText(n)
	return strings.TrimSpace(text)
}

func min(a, b int) int {
	if a < b {
		return a
	}
	return b
}

// clickTabAllActions 点击「全部异动解析」标签页，并以 li.module 板块是否出现作为生效判据。
// 旧实现只查硬编码的 data-v-0c9d0cb4（站点发版即变）+ 精确文本 + 合成 click()，
// 任一条件不满足就静默失败。这里改为多轮重试：
//  1. JS 通道：类名/全元素双通道查找、可见性过滤、空白归一化的精确/包含匹配，
//     派发完整 pointer/mouse 事件序列（兼容 Vue @click）；
//  2. rod 通道：CDP 可信鼠标事件（isTrusted=true）兜底；
//  3. 每轮点击后轮询 li.module 数量，确认真正加载到内容才算成功。
func clickTabAllActions(page *rod.Page) bool {
	const tabText = "全部异动解析"
	fmt.Println("🖱️ 尝试点击「全部异动解析」...")

	for round := 1; round <= 3; round++ {
		fmt.Printf("  第 %d/%d 轮尝试\n", round, 3)

		// 用 CDP 可信鼠标事件点击
		if rodClickVisibleTab(page, tabText) {
			fmt.Println("  ✅ 已点击标签")
		} else {
			fmt.Println("  ⚠️ 未找到可点击的标签")
		}

		// 等待内容加载（5秒）
		if waitForContent(page, 5*time.Second) {
			fmt.Println("  ✅ 「全部异动解析」内容已加载")
			return true
		}

		// 打印当前状态
		res, err := page.Eval(`function() {
			return {
				modules: document.querySelectorAll('li.module').length,
				tabs: document.querySelectorAll('.yd-tabs_item').length,
				url: location.href,
				title: document.title
			};
		}`)
		if err == nil {
			fmt.Printf("  📊 状态: modules=%d, tabs=%d, url=%s\n",
				res.Value.Get("modules").Int(),
				res.Value.Get("tabs").Int(),
				res.Value.Get("url").Str())
		}

		time.Sleep(2 * time.Second)
	}

	fmt.Println("  ❌ 多轮尝试后仍未加载异动板块")
	return false
}

// waitModulesLoaded 在超时内轮询 li.module 数量，大于 0 即认为标签内容已加载
func waitModulesLoaded(page *rod.Page, timeout time.Duration) bool {
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		time.Sleep(800 * time.Millisecond)
		res, err := page.Eval(`() => document.querySelectorAll('li.module').length`)
		if err == nil && res.Value.Int() > 0 {
			return true
		}
	}
	return false
}

// waitForContent 等待页面内容出现，检查多种选择器
func waitForContent(page *rod.Page, timeout time.Duration) bool {
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		time.Sleep(1 * time.Second)
		res, err := page.Eval(`function() {
			var m = document.querySelectorAll('li.module').length;
			var b = document.querySelectorAll('.block-item, .module-item, [class*="module"]').length;
			return {modules: m, blocks: b, height: document.body.scrollHeight};
		}`)
		if err == nil {
			m := res.Value.Get("modules").Int()
			b := res.Value.Get("blocks").Int()
			h := res.Value.Get("height").Int()
			if m > 0 || b > 0 {
				fmt.Printf("  📊 检测到内容: modules=%d, blocks=%d, height=%d\n", m, b, h)
				return true
			}
		}
	}
	return false
}

// rodClickVisibleTab 用 rod CDP 可信鼠标事件点击标签（isTrusted=true，Vue 能识别）
func rodClickVisibleTab(page *rod.Page, tabText string) bool {
	// 用 JS 精确定位目标元素的坐标，再用 CDP Move + Click 派发可信事件
	jsLocate := `function() {
		var want = '全部异动解析';
		var els = document.querySelectorAll('.yd-tabs_item');
		for (var i = 0; i < els.length; i++) {
			var el = els[i];
			var t = (el.textContent || '').replace(/\s+/g, '');
			if (t === want || (t.indexOf(want) !== -1 && (t.length - want.length) <= 8)) {
				var r = el.getBoundingClientRect();
				var cs = window.getComputedStyle(el);
				if (r.width > 1 && r.height > 1 && cs.display !== 'none' && cs.visibility !== 'hidden' && el.offsetParent !== null) {
					return {x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height, text: t};
				}
			}
		}
		return null;
	}`
	res, err := page.Eval(jsLocate)
	if err != nil {
		fmt.Printf("  ⚠️ rodClick JS 异常: %v\n", err)
		return false
	}
	if res.Value.String() == "null" || res.Value.String() == "" {
		return false
	}
	x := res.Value.Get("x").Num()
	y := res.Value.Get("y").Num()
	text := res.Value.Get("text").Str()
	fmt.Printf("  🎯 定位到标签: text=%s, pos=(%.0f, %.0f)\n", text, x, y)

	// 用 CDP Input.dispatchMouseEvent 派发可信事件序列
	if err := page.Mouse.MoveTo(proto.Point{X: x, Y: y}); err != nil {
		fmt.Printf("  ⚠️ 鼠标移动失败: %v\n", err)
		return false
	}
	time.Sleep(100 * time.Millisecond)
	if err := page.Mouse.Click(proto.InputMouseButtonLeft, 1); err != nil {
		fmt.Printf("  ⚠️ 鼠标点击失败: %v\n", err)
		return false
	}
	return true
}

// jsClickAllActionsTab 页面内查找「全部异动解析」并点击的脚本：
//   - 不依赖会随发版变化的 data-v 哈希；
//   - 优先带 tab 类名的可见元素，精确文本优先，带徽标/数字的包含匹配兜底；
//   - 派发完整 pointer/mouse 事件序列，避免只触发 click 不被框架识别。
const jsClickAllActionsTab = `
	(function () {
		try {
			var want = '全部异动解析';
			function norm(s) { return (s || '').replace(/\s+/g, ''); }
			function visible(el) {
				var r = el.getBoundingClientRect();
				var cs = window.getComputedStyle(el);
				return r.width > 1 && r.height > 1 &&
					cs.display !== 'none' && cs.visibility !== 'hidden' &&
					el.offsetParent !== null;
			}

			var candidates = [];
			var seen = new Set();
			document.querySelectorAll('.yd-tabs_item, [class*="tabs_item"], [class*="tab-item"], div, span, li, a').forEach(function (el) {
				if (!seen.has(el)) { seen.add(el); candidates.push(el); }
			});

			var tabHits = [], otherHits = [], partialHits = [];
			candidates.forEach(function (el) {
				if (!visible(el)) return;
				var cls = (el.className && el.className.toString) ? el.className.toString() : '';
				var t = norm(el.textContent);
				if (t === want) {
					if (cls.indexOf('tab') !== -1) tabHits.push(el);
					else otherHits.push(el);
				} else if (t.indexOf(want) !== -1 && (t.length - want.length) <= 8) {
					partialHits.push(el);
				}
			});

			var target = tabHits[0] || otherHits[0] || partialHits[0] || null;
			if (!target) return { ok: false, reason: 'not-found' };

			target.scrollIntoView({ block: 'center' });
			target.click();
			return { ok: true, className: (target.className || '').toString() };
		} catch (e) {
			return { ok: false, reason: String(e) };
		}
	})();
`

// persistedCookie 是 CDP Network.Cookie 的 JSON 可序列化形式
type persistedCookie struct {
	Name     string `json:"name"`
	Value    string `json:"value"`
	Domain   string `json:"domain"`
	Path     string `json:"path"`
	HTTPOnly bool   `json:"httpOnly"`
	Secure   bool   `json:"secure"`
	// Session: 是否为会话级 cookie（浏览器关闭即失效）
	// 关键：会话级 cookie 不会写入 SQLite，必须靠 JSON 持久化才能跨进程保留
	Session bool `json:"session"`
	// Expires: 仅在非会话级 cookie 时有意义（Unix 时间戳，秒）
	// 对于会话级 cookie，恢复时不设置 Expires，让浏览器视为会话 cookie
	Expires float64 `json:"expires,omitempty"`
}

// saveCookiesToJSON 通过 CDP 读取当前浏览器所有 cookies 并保存到 JSON 文件。
// 这能绕过 Chrome SQLite 数据库的加密限制（CDP 返回的是明文值）。
// 关键价值：当 SESSION cookie 的 domain 与目标页面不匹配时，
// 我们可以用 restoreCookiesFromJSON 重新注入，确保登录态被发送。
func saveCookiesToJSON(browser *rod.Browser, filePath string) {
	cookies, err := browser.GetCookies()
	if err != nil {
		fmt.Printf("  ⚠️ 读取 cookies 失败: %v\n", err)
		return
	}

	var persisted []persistedCookie
	for _, c := range cookies {
		persisted = append(persisted, persistedCookie{
			Name:     c.Name,
			Value:    c.Value,
			Domain:   c.Domain,
			Path:     c.Path,
			HTTPOnly: c.HTTPOnly,
			Secure:   c.Secure,
			Session:  c.Session,
			Expires:  float64(c.Expires),
		})
	}

	data, err := json.MarshalIndent(persisted, "", "  ")
	if err != nil {
		fmt.Printf("  ⚠️ 序列化 cookies 失败: %v\n", err)
		return
	}

	if err := os.WriteFile(filePath, data, 0644); err != nil {
		fmt.Printf("  ⚠️ 写入 cookies 文件失败: %v\n", err)
		return
	}

	fmt.Printf("  💾 已保存 %d 条 cookies 到 %s\n", len(persisted), filePath)
}

// downloadCookiesFromR2 从 R2 下载 cookies 到本地文件。
// 需要环境变量: R2_ACCOUNT_ID, R2_S3_ACCESS_KEY_ID, R2_S3_SECRET_ACCESS_KEY
// 返回: (成功?, cookies数据)
func downloadCookiesFromR2(localPath string) ([]byte, bool) {
	accountID := os.Getenv("R2_ACCOUNT_ID")
	accessKey := os.Getenv("R2_S3_ACCESS_KEY_ID")
	secretKey := os.Getenv("R2_S3_SECRET_ACCESS_KEY")

	if accountID == "" || accessKey == "" || secretKey == "" {
		fmt.Println("  ℹ️ R2 凭据未配置，跳过从云端读取 cookies")
		return nil, false
	}

	ctx := context.Background()
	cfg, err := config.LoadDefaultConfig(ctx,
		config.WithRegion("auto"),
		config.WithCredentialsProvider(credentials.NewStaticCredentialsProvider(accessKey, secretKey, "")),
	)
	if err != nil {
		fmt.Printf("  ⚠️ AWS 配置失败: %v\n", err)
		return nil, false
	}

	client := s3.NewFromConfig(cfg, func(o *s3.Options) {
		o.BaseEndpoint = aws.String(fmt.Sprintf("https://%s.r2.cloudflarestorage.com", accountID))
	})

	resp, err := client.GetObject(ctx, &s3.GetObjectInput{
		Bucket: aws.String("ashare"),
		Key:    aws.String("yd_reason/jiuyan_cookies.json"),
	})
	if err != nil {
		fmt.Printf("  ⚠️ 从 R2 读取 cookies 失败: %v\n", err)
		return nil, false
	}
	defer resp.Body.Close()

	data, err := io.ReadAll(resp.Body)
	if err != nil {
		fmt.Printf("  ⚠️ 读取 R2 cookies 数据失败: %v\n", err)
		return nil, false
	}

	// 验证 cookies 有效性
	var cookies []persistedCookie
	if err := json.Unmarshal(data, &cookies); err != nil {
		fmt.Printf("  ⚠️ 解析 R2 cookies 失败: %v\n", err)
		return nil, false
	}

	now := time.Now().Unix()
	valid := false
	for _, c := range cookies {
		if c.Name == "SESSION" && strings.Contains(c.Domain, "web-api") {
			if c.Expires > 0 && int64(c.Expires) > now {
				valid = true
			}
			break
		}
	}

	if !valid {
		fmt.Println("  ⚠️ R2 cookies 已过期，请本地运行 scraper 重新登录")
		return nil, false
	}

	// 保存到本地
	if err := os.WriteFile(localPath, data, 0644); err != nil {
		fmt.Printf("  ⚠️ 写入本地 cookies 文件失败: %v\n", err)
		return data, true
	}

	fmt.Printf("  ☁️  已从 R2 下载 %d 条 cookies\n", len(cookies))
	return data, true
}

// uploadCookiesToR2 将 cookies 上传到 R2 存储。
// 需要环境变量: R2_ACCOUNT_ID, R2_S3_ACCESS_KEY_ID, R2_S3_SECRET_ACCESS_KEY
func uploadCookiesToR2(filePath string) {
	accountID := os.Getenv("R2_ACCOUNT_ID")
	accessKey := os.Getenv("R2_S3_ACCESS_KEY_ID")
	secretKey := os.Getenv("R2_S3_SECRET_ACCESS_KEY")

	if accountID == "" || accessKey == "" || secretKey == "" {
		fmt.Println("  ℹ️ R2 凭据未配置，跳过 cookies 同步到云端")
		return
	}

	data, err := os.ReadFile(filePath)
	if err != nil {
		fmt.Printf("  ⚠️ 读取 cookies 文件失败: %v\n", err)
		return
	}

	// 验证 cookies 有效性
	var cookies []persistedCookie
	if err := json.Unmarshal(data, &cookies); err != nil {
		fmt.Printf("  ⚠️ 解析 cookies 失败: %v\n", err)
		return
	}

	now := time.Now().Unix()
	valid := false
	for _, c := range cookies {
		if c.Name == "SESSION" && strings.Contains(c.Domain, "web-api") {
			if c.Expires > 0 && int64(c.Expires) > now {
				valid = true
			}
			break
		}
	}

	if !valid {
		fmt.Println("  ⚠️ cookies 已过期，跳过上传（请重新登录）")
		return
	}

	// 上传到 R2
	ctx := context.Background()
	cfg, err := config.LoadDefaultConfig(ctx,
		config.WithRegion("auto"),
		config.WithCredentialsProvider(credentials.NewStaticCredentialsProvider(accessKey, secretKey, "")),
	)
	if err != nil {
		fmt.Printf("  ⚠️ AWS 配置失败: %v\n", err)
		return
	}

	client := s3.NewFromConfig(cfg, func(o *s3.Options) {
		o.BaseEndpoint = aws.String(fmt.Sprintf("https://%s.r2.cloudflarestorage.com", accountID))
	})

	_, err = client.PutObject(ctx, &s3.PutObjectInput{
		Bucket:      aws.String("ashare"),
		Key:         aws.String("yd_reason/jiuyan_cookies.json"),
		Body:        strings.NewReader(string(data)),
		ContentType: aws.String("application/json"),
	})
	if err != nil {
		fmt.Printf("  ⚠️ 上传 cookies 到 R2 失败: %v\n", err)
		return
	}

	fmt.Printf("  ☁️  cookies 已同步到 R2 (%d cookies)\n", len(cookies))
}

// restoreCookiesFromJSON 从 JSON 文件读取 cookies 并通过 CDP 注入浏览器。
// 这确保了即使 Chrome SQLite 数据库里的加密 cookies 不被 rod 识别，
// 登录态（尤其是 SESSION）也能通过 JSON 持久化被正确恢复。
func restoreCookiesFromJSON(browser *rod.Browser, filePath string) error {
	data, err := os.ReadFile(filePath)
	if err != nil {
		if os.IsNotExist(err) {
			fmt.Println("  ℹ️ 无历史 cookies 文件，跳过恢复")
			return nil
		}
		return err
	}

	var persisted []persistedCookie
	if err := json.Unmarshal(data, &persisted); err != nil {
		return fmt.Errorf("解析 cookies 文件失败: %v", err)
	}

	if len(persisted) == 0 {
		fmt.Println("  ℹ️ cookies 文件为空，跳过恢复")
		return nil
	}

	// 用 CDP Storage.setCookies 批量注入
	// 关键：会话级 cookie 不能设置 Expires，否则浏览器会视为持久 cookie
	// （会话级 cookie 的 Expires 在 NetworkCookieParam 中必须留空）
	for _, c := range persisted {
		// 构造一个完整的 URL 以便浏览器正确匹配 cookie
		scheme := "http"
		if c.Secure {
			scheme = "https"
		}
		url := fmt.Sprintf("%s://%s%s", scheme, c.Domain, c.Path)

		param := &proto.NetworkCookieParam{
			Name:     c.Name,
			Value:    c.Value,
			Domain:   c.Domain,
			Path:     c.Path,
			HTTPOnly: c.HTTPOnly,
			Secure:   c.Secure,
			URL:      url,
		}

		// 仅对非会话级 cookie 设置 Expires
		if !c.Session && c.Expires > 0 {
			param.Expires = proto.TimeSinceEpoch(c.Expires)
		}

		err := browser.SetCookies([]*proto.NetworkCookieParam{param})
		if err != nil {
			fmt.Printf("  ⚠️ 设置 cookie %s 失败: %v\n", c.Name, err)
			continue
		}
	}

	fmt.Printf("  ✅ 已恢复 %d 条 cookies\n", len(persisted))
	return nil
}
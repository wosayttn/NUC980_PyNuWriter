# NuWriter Desktop GUI

[English](README.md) | [简体中文](README.zh-CN.md) | [繁體中文](README.zh-TW.md)

[主手冊](../README.zh-TW.md) | [範例檔案](../sample/README.zh-TW.md) | [驅動程式](../driver/README.zh-TW.md)

## 安裝與啟動

開啟[下載頁面](https://github.com/wosayttn/NUC980_PyNuWriter/releases/latest)，從 **Assets** 下載符合系統的 GUI 套件，不需登入 GitHub。
解壓套件並保留完整目錄。Windows／Linux 的 `backend` 須與 GUI 執行檔放在同一目錄。
Windows 開啟 `nuwriter-gui.exe`，Linux 開啟 `nuwriter-gui`，macOS 開啟 `nuwriter-gui.app`。
macOS 的 `nuwriter-gui.app` 已內含 CLI backend。

使用原始碼時，先完成[驅動程式與系統相依套件安裝](../README.zh-TW.md#從原始碼安裝)，再於 `NUC980_PyNuWriter` 執行：

```bash
python -m pip install -r gui/requirements.txt
```

```bash
python gui/app.py
```

GUI 需要桌面環境。獨立版不需安裝 Python。

以下為 Windows 操作截圖，路徑、位址與結果均為示例。

<p align="center">
	<img src="screenshot/01_sdram.png" alt="NuWriter SDRAM 主畫面" width="720" />
</p>

## 連接板子

1. 將板子設為 USB Boot 模式，連接 USB Device 埠與電腦。
2. 在 **Series** 選擇目標系列（**MA35**、**NUC970**、**NUC980** 或 **NUC990**），再從 `sys_cfg/<series>/` 選擇對應的 **DDR Init** 設定，並按 **Refresh** 列出裝置。
3. 選擇 **USB Device**；只接一張板子時可用 **Auto**。
4. 按 **Re-Connect**。板子重置或重新上電後須再次執行。

**Re-Connect 可能透過 CH341 重置板子。** 未使用該轉接器時，請手動重置至 USB Boot 模式。
**NUC990** 使用原生協定、`sys_cfg/nuc990/NUC990.ini` 或 `NUC990_360MHz.ini`，以及 raw `xusb/nuc990/xusb.bin`。目前提供 Re-Connect、預先產生的 RAM 映像下載／執行與離線 Pack。儲存讀寫／擦除、格式化及量產暫停用，須先確認韌體 INFO 版型（76/80 bytes）。Pack 僅接受預先產生的 Data 映像；Loader/Environment 轉換、DTB/Bootargs、Secure Boot 與 OTP 尚未實作。
切換至 **NUC970** 時，**Choose type** 會隱藏 **SPI NAND** 並顯示 **MTP** 分頁，且 Flash 與 Pack 編輯器會顯示選填的 **AES Key** 欄位（可選用 `key_cfg/nuc970/*.dat`）。**勾選 Lock MTP 將永久鎖定晶片金鑰且不可復原。**

**MA35** 列出原生 DDR `.bin`，預設為 `MA35D16F887C.bin`，請依板子選擇。位址與長度支援 64-bit，**eMMC** 與 **SD** 分開列出；Flash 僅接受預先產生的 **Data** 或原生 **Pack**，不套用舊系列 Loader/Environment 轉換。Pack 編輯器提供 Data/TFA/U-Boot/Linux/DDR/TEE/DTB 類型。MA35 映像清單與 DDR 選擇會與舊系列分開保存。
選擇 **eMMC** 或 **SD** 時，可按 **USB MSC** 匯出儲存裝置，保留位元組數須對齊 512。先完成主機寫入並卸載檔案系統，再按 **Eject** 退出；作業系統可能修改已匯出的儲存內容。Format、DTB/Bootargs、量產、Secure Boot 與 OTP/PKCS#11 尚未開放。缺少對照或 PDID 為零不代表相容性已驗證，詳見 [MA35 CLI 說明](../README.zh-TW.md#ma35-cli)。

<p align="center">
	<img src="screenshot/21_confirm_reconnect.png" alt="Re-Connect 確認視窗" width="450" />
</p>

## 燒錄、讀取與擦除

1. 在 **Choose type** 選擇 **SPI NAND**、**SPI NOR**、**NAND** 或 **SD/eMMC**。
2. 按 **Browse** 加入映像並選取該列，再選擇 **Data**、**Environment**、**Loader** 或 **Pack**。
3. 輸入起始位移；Loader 另需輸入執行位址。
4. 按 **Program**。若要驗證寫入資料，先勾選 **Program + Verify**。

**Program 只燒錄選取列。** 位移與長度單位為 byte，請輸入 `0x100000` 等十六進位數值。
Loader 起始位移：Flash 為 `0x0`，SD／eMMC 為 `0x400`。

<p align="center">
	<img src="screenshot/05_spinand.png" alt="SPI NAND 映像與 Program + Verify 設定" width="720" />
</p>

| 控制項 | 操作 |
| --- | --- |
| Verify | 讀回並比較 Data 映像，不燒錄 |
| Read | 將指定範圍或整顆裝置儲存成檔案 |
| Erase | 擦除所有良好區塊或指定的對齊範圍 |
| Format | 重設 SD／eMMC 分割區；大小單位為 MiB，最後一區使用剩餘空間 |

Loader、Environment 與 Pack 請使用 **Program + Verify**。
SPI NOR 全區讀取須指定容量，單位為 bytes。

指定範圍讀取：

<p align="center">
	<img src="screenshot/12_read_range.png" alt="Flash 讀取範圍設定" width="450" />
</p>

**Erase 與 Format 會刪除資料，請先備份。** SD／eMMC 不支援 Erase。
操作逾時後，請先檢查或重置板子再重新連接。
操作完成後才能關閉程式，設定會在離開時儲存。

全區擦除：

<p align="center">
	<img src="screenshot/15_erase_all.png" alt="Erase All 設定" width="450" />
</p>

SD／eMMC 格式化：

<p align="center">
	<img src="screenshot/17_format_sd_emmc.png" alt="SD／eMMC 分割區設定" width="378" />
</p>

## SDRAM

選擇 **SDRAM**、映像與載入位址，再選 **Download only** 或 **Download and run**。
勾選 **DTB file** 可指定 DTB 與位址；勾選 **Bootargs** 後輸入核心參數。
直接執行 Linux 核心時，請使用 `zImage`，不可使用 `uImage`，並搭配相符的 DTB／rootfs。
下載至 RAM 不會燒錄 Flash，但板子啟動的軟體可能寫入 Flash。

<p align="center">
	<img src="screenshot/01b_sdram_dtb.png" alt="SDRAM 下載與 DTB、Bootargs 設定" width="720" />
</p>

## 產生與燒錄 Pack

1. 選擇 **Pack**，開啟[範例設定](../sample/README.zh-TW.md)或自備 JSON。
2. 以 **Add**、**Modify**、**Delete** 編輯映像清單；**Save JSON** 儲存設定。
3. 指定輸出路徑並按 **Output** 產生 Pack，不需連接板子。
4. 選擇目標 Flash 類型，將產生的檔案設為 **Pack**，再按 **Program**。

<p align="center">
	<img src="screenshot/06_pack.png" alt="Pack 映像清單與輸出設定" width="720" />
</p>

相對映像路徑以 JSON 所在目錄為準。燒錄前請確認所有位移、DDR 與 Flash 設定。
使用範例時，請保留原始碼 ZIP 中相鄰的 `sample` 與 `sys_cfg` 目錄。
單板 Pack 燒錄不會自動執行全裝置擦除。
Pack 驗證不比較 Loader 標頭／DDR 資料、SD 分割區設定、OOB 或未使用區域。

<p align="center">
	<img src="screenshot/05b_spinand_pack.png" alt="SPI NAND Pack 與 Program + Verify 設定" width="720" />
</p>

## 量產

1. 將所有板子設為 USB Boot 模式，連接其 USB Device 埠。
2. 選擇 **Mass Production**、DDR 設定與目標媒體，按 **Re-Connect**。
3. 選擇 Pack 並開始燒錄，檢查各裝置的 **Erase**、**Burn**、**Verify** 與最終結果。

**NAND／SPI NAND 量產會先擦除所有良好區塊再燒錄。** SPI NOR 與 SD／eMMC 不另做全裝置擦除。
各板依序處理；失敗不重試，後續板子仍繼續。

量產結果範例（示意資料）：

<p align="center">
	<img src="screenshot/07b_mass_production_results.png" alt="各裝置量產結果示意" width="720" />
</p>

## Console 與紀錄

### Console

選擇偵錯 UART 與鮑率，按 **Open**；預設為 115200、8N1。變更串口或鮑率前先按 **Close**。隱藏視窗仍保持連線，關閉視窗才釋放串口。

<p align="center">
	<img src="screenshot/09_console_connected.png" alt="Console 連線與終端輸出示例" width="720" />
</p>

### USB Trace

顯示視窗開始記錄 USB 傳輸，隱藏即停止。`<H->D>` 為電腦到板子，`<D->H>` 為板子到電腦。紀錄可能包含映像內容，分享前請先檢查。

<p align="center">
	<img src="screenshot/39_usb_trace.png" alt="USB 傳輸紀錄示例" width="720" />
</p>

### Operation Log

按 **Op. log** 查看指令、進度與錯誤，再按同一按鈕隱藏。文字可選取與複製。

<p align="center">
	<img src="screenshot/11_operation_log.png" alt="操作指令與錯誤紀錄示例" width="720" />
</p>
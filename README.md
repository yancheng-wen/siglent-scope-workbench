# SIGLENT 示波器工作台

在 Windows 上通过有线局域网读取鼎阳 SDS1000X HD 系列示波器的波形，设置通道、时基、垂直档位和触发，并在写入后读取实际设置。实机联调型号为 **SDS1204X HD**。程序还识别同系列的 SDS1102X HD、SDS1104X HD 和 SDS1202X HD。

**[下载 Windows x64 便携包](https://github.com/yancheng-wen/siglent-scope-workbench/releases/latest/download/ScopeWorkbench-Windows-x64.zip)** · [版本与校验值](https://github.com/yancheng-wen/siglent-scope-workbench/releases) · [博客介绍](https://yancheng-wen.github.io/projects/siglent-scope-workbench.html)

解压完整 ZIP，双击其中的 **ScopeWorkbench.exe**。系统为 Windows x64，便携包自带 Python 和 Qt 运行组件。

![示波器工作台完整界面，使用合成波形演示](docs/interface.png)

## 连接与使用

1. 用网线将电脑有线网卡与示波器背面的 **LAN** 口直连，或接入同一台交换机。让电脑和示波器的 IPv4 地址位于同一子网，在仪器的 LAN 设置页查看其地址。
2. 在工作台填入仪器 IPv4 地址，点击 **连接**。连接使用 **SCPI TCP 5025**。也可以点击 **自动发现**，常规 TCP 发现覆盖已连接的较小有线网段，例如 /24。
3. 通过右侧 **通道开关** 控制仪器的模拟通道。波形区的通道按钮只切换正在查看的通道。调整时基、垂直档位、偏移或触发参数后提交，软件会把仪器实际采用的设置回填到界面。
4. 用波形区查看当前采集帧及峰峰值、均值、有效值和频率。长记录按步长读出显示点，频率读数需要帧内有足够稳定的周期。

同网段 TCP 连接使用 Windows 网络栈。如果需要点对点的跨网段直连，可在电脑上另行安装和启用 [Npcap](https://npcap.com/#download)（或使用已有、当前用户可访问的 WinPcap）。探测不到时，优先把电脑和仪器设在同一子网，再按仪器显示的地址手动连接。

设备设置参见 [SIGLENT SDS1000X HD 手册与 SCPI 编程指南](https://siglentna.com/resources/documents/digital-oscilloscopes/)。

## 工作流程

![工作台与示波器的连接、波形读取和参数读回流程](docs/flow.svg)

[English diagram (SVG)](docs/flow-en.svg)

窗口通过后台线程串行处理仪器请求。驱动先核验型号，再读取通道与触发状态。波形路径读取描述块和采样块，通过比例、偏移、探头倍率和采样间隔恢复坐标。设置路径在写入后查询仪器状态，返回实际采用的数值。

## 从源码运行

使用 Windows x64 的 Python 3.11 环境安装依赖并启动应用。

~~~powershell
python -m pip install -r requirements.txt
python scope_app.py
~~~

## 命令行与脚本

命令行复用图形界面的 SCPI 驱动，输出 JSON。将示例 IP 换成仪器 LAN 页显示的地址。

~~~powershell
python scope_cli.py --help
python scope_cli.py --ip 192.0.2.10 status
python scope_cli.py --ip 192.0.2.10 capture --channel 1 --wait 3 --out .\frame.json
~~~

波形文件包含时间坐标、采样值、单位和抽点步长。使用新文件名。也可从 Python 导入 **siglent_scope.connect_scope** 和 **siglent_scope.acquire_waveform**，用 **contextlib.closing** 管理连接。读取的是示波器现有采集帧。联调时要等仪器在新设置下得到一帧，再比较读数。

可与 [DG4062 信号发生器控制](https://github.com/yancheng-wen/rigol-dg4062-control) 配合。通过 BNC 线把信号发生器的输出接到示波器输入，匹配仪器端的幅度和负载设置，再比较信号源读回与采集结果。

## 构建与许可

~~~powershell
python -m pip install -r requirements-build.txt
.\build.ps1
~~~

应用源码采用 [GPL-3.0](LICENSE)。构建入口、第三方组件、许可及相应源码说明见 [THIRD_PARTY.md](THIRD_PARTY.md)。

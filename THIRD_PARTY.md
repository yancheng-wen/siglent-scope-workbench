# 第三方组件和发行源码

本仓库的 tag 提供与便携包对应的应用源码和构建脚本。项目代码以 GPL-3.0-only 发布。

| 便携包组件 | 使用许可及源码 |
| --- | --- |
| CPython 3.11 | Python Software Foundation 许可。源码可在 [Python 3.11.3](https://www.python.org/downloads/release/python-3113/) 下载。本次 Windows 构建使用同版本的 [Anaconda Python 发行包及其构建配方](https://anaconda.org/anaconda/python/files?version=3.11.3)。 |
| PyQt5 5.15.11 | GPL-3.0。[Riverbank 许可说明](https://www.riverbankcomputing.com/software/pyqt/intro/) · [PyQt5 源码包](https://pypi.org/project/PyQt5/5.15.11/#files)。 |
| PyQt5-sip 12.17.0 | BSD-2-Clause。[SIP 运行模块源码包](https://pypi.org/project/PyQt5-sip/12.17.0/#files)。 |
| Qt 5.15.2 | LGPL-3.0，使用 Riverbank 的 [Qt 运行时轮子包](https://pypi.org/project/PyQt5-Qt5/5.15.2/#files)。[相应 Qt 源码](https://download.qt.io/archive/qt/5.15/5.15.2/single/)包含 Qt 各模块及其第三方组件许可。 |
| NumPy 2.2.6 与轮子包中的数值运行库 | BSD-3-Clause 和轮子包声明的各自许可。[NumPy 源码与构建资料](https://pypi.org/project/numpy/2.2.6/#files) · [OpenBLAS 源码](https://github.com/OpenMathLib/OpenBLAS)。 |
| PyInstaller 6.20.0 | 构建工具及 bootloader，保留 [上游许可和打包例外](https://pyinstaller.org/en/v6.20.0/license.html)。[构建工具源码](https://github.com/pyinstaller/pyinstaller/tree/v6.20.0)。 |

便携包按目录分发，Qt 动态库位于软件目录下的 **_internal/PyQt5/Qt5**。退出程序后可以替换成保持 ABI 兼容的 Qt 动态库及插件。许可证文本和运行组件声明置于便携包的 **licenses** 文件夹。项目的构建脚本以原文件形式随源码下载提供。

Npcap 或 WinPcap 由用户按需另行安装。使用同网段的手动 TCP 连接时可以直接使用 Windows 网络栈。

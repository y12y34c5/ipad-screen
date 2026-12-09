tools/ 说明
============

本目录 win-x64/ 下是打包好的 iproxy 及其依赖 DLL：

  iproxy.exe         1.3.24
  usbmuxd.dll
  plist.dll
  getopt.dll
  vcruntime140.dll

来源：NuGet 包 "iproxy" 1.3.24（作者 Quamotion），
项目主页：https://github.com/libimobiledevice-win32/imobiledevice-net
上游协议库：https://github.com/libimobiledevice/libusbmuxd
许可：遵循上游 libimobiledevice / libusbmuxd / libplist 的 LGPL 等许可，
      详见 https://github.com/libimobiledevice-win32/imobiledevice-net/blob/master/LICENSE.txt

server.py 会按以下顺序查找 iproxy：
  1. --iproxy 指定的路径
  2. tools/win-x64/iproxy.exe
  3. tools/iproxy.exe
  4. PATH 中的 iproxy

如果替换成自己编译的版本，把 iproxy.exe 和它依赖的 DLL 放在同一目录即可。

x86 版本没有打包。需要 32 位时请从同一个 NuGet 包
runtimes/win-x86/native/ 中自行取用，或自行编译 libusbmuxd。

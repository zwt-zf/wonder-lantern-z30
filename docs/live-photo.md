# Z30 实况照片 SD 卡实验版

本分支基于 Wonder Lantern v0.6.0。照片档的红色录像键触发一次实况拍摄。扩展菜单提供关闭、Android、iPhone 和双格式，照片回放的润饰菜单提供选封面。更换封面时保留视频和声音。Android 使用已在华为手机验证过的封装，iPhone 使用配对的 JPEG 和 MOV。

已有项目根目录虚拟环境时，在此分支的根目录使用该环境的 Python。将原厂 C 1.20 更新包放到当前目录，准备好 ARM GCC 和 binutils（Windows 可通过 Ubuntu WSL 使用）后构建：

```powershell
python -m pip install ".[live-photo]"
python patch.py live-photo --card --patch-only --source Z_30_0120.bin --output output/live-card
```

输出文件为 `output/live-card/Z30/WL.PATCH`，供已安装匹配 Wonder Lantern 常驻加载器的机身使用。v0.6.0 参考构建的加载器编号为 `0x67f308e7`。原厂 C 1.20 机身不能仅靠复制这个文件启用实况功能。这个实验包的真机启动、拍摄、回放，以及 iPhone 系统相册导入仍待验证。

可在已安装 Unicorn 的环境运行 `python -m unittest discover -s tests -p test_live_card_menu.py`。该测试构建并解析卡包，通过上游参考加载器将它重定位，在 ARM 模拟器上执行四种设置和润饰菜单的文字显示代码。

选择 Android、iPhone 或双格式时，相机会先准备拍摄任务，再保存格式并启用红键。首次准备失败会显示“设置保存失败”，卡上原有格式保持不变。切到“关闭”会停用红键。重新开机时默认关闭，最近一次保存的格式仍保存在卡上。可用 `python -m unittest discover -s tests -p test_live_card_settings.py` 复测格式切换、重启、非 MP4 跳转及失败后的状态。

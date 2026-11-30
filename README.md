# PaperReader 双栏文献阅读器

Windows 本地英文 PDF 阅读器。左侧显示原版，右侧按原版式显示简体中文。支持离线全文翻译、连续滚动、文本复制、荧光笔、阅读记录与多窗口。

## 从源码运行

在 Windows x64 上使用 Python 3.13，在项目根目录打开 PowerShell。

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

首次运行前下载 OPUS-MT 英译中模型。以下命令获取本项目使用的固定版本，并校验模型权重。

```powershell
$base = 'https://huggingface.co/gaudi/opus-mt-en-zh-ctranslate2/resolve/dcd22168f08b99dd34c62bc2195e31dc2f04e90b'
New-Item -Type Directory -Force model | Out-Null
foreach ($name in 'config.json','shared_vocabulary.json','source.spm','target.spm','model.bin','README.md') {
    curl.exe --fail --location --retry 3 "$base/$name" --output "model/$name"
    if ($LASTEXITCODE -ne 0) { throw "下载失败 $name" }
}
if ((Get-FileHash model/model.bin).Hash -ne 'F24C2BB82368F7DE0196882DE1D8B644D2AA54AE2439C3142F263DE8A64EA2A9') { throw '模型校验失败' }
.\.venv\Scripts\python.exe reader.py
```

## 打包

```powershell
.\.venv\Scripts\python.exe -m PyInstaller PaperReader.spec
```

运行 dist/PaperReader/PaperReader.exe。分发程序时需保留同目录的 _internal 文件夹。阅读记录、译文缓存和荧光笔数据由程序保存在本机用户目录。

## 源码

- reader.py 实现界面、连续滚动、选区、标记和翻译队列。
- engine.py 负责 PDF 文本提取、本地模型推理和缓存。
- page_layout.py 将译文绘制到原页面位置。
- PaperReader.spec 定义 Windows 可执行文件的构建方式。


有任何问题和建议请联系主播喔，谢谢喵
邮箱15151866512@163.com，看到就会回复

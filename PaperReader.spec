from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

a = Analysis(
    ["reader.py"],
    binaries=collect_dynamic_libs("ctranslate2"),
    datas=[("model", "model")] + collect_data_files("opencc"),
    hiddenimports=[],
    excludes=["pymupdf4llm", "pymupdf_layout", "onnxruntime", "torch",
              "transformers", "tensorflow", "ctranslate2.converters", "ctranslate2.specs"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="PaperReader",
          console=False, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name="PaperReader", upx=False)

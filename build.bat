@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem 在本机打一个 exe 出来试：dist\Tuoz1ValCompanion.exe。插件只用 Python 自带的库，环境里只装打包工具。
rem 正式发版不用这个：推一个 v* 的 tag，GitHub 会自己打包、签名、建 Release（见 .github\workflows\release.yml）。
if not exist build\venv\Scripts\python.exe python -m venv build\venv
build\venv\Scripts\python.exe -m pip install -r requirements-build.txt
build\venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --onefile --console --name Tuoz1ValCompanion ^
    --distpath dist --workpath build\work --specpath build tuoz1_val_companion.py
if errorlevel 1 (
    echo.
    echo 打包没成功，dist 里的 exe 不要用
    exit /b 1
)
dist\Tuoz1ValCompanion.exe --help >nul
if errorlevel 1 (
    echo.
    echo 打出来的 exe 跑不起来，不要用
    exit /b 1
)
echo.
echo 打好了：dist\Tuoz1ValCompanion.exe

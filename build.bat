@echo off
REM ============================================================
REM  Build SNBR TMS App as a single Windows .exe (--onefile).
REM  Run this from the SNBR_TMS_App directory on Windows.
REM  Output: dist\SNBR_TMS_App.exe
REM ============================================================
setlocal

echo ============================================
echo  Building SNBR TMS App (Windows, single-file)
echo ============================================
echo.

echo Installing requirements...
python -m pip install -r requirements.txt
python -m pip install pyinstaller
echo.

REM Record the commit this exe is built from (shown in "Copy support report"). Empty when git is not
REM installed or this is not a git checkout; the app then simply reports an unknown build.
REM A BUILD_COMMIT.txt already there is kept when git can't tell (e.g. a `git archive` copy sent to the
REM build PC by tools/build_windows.sh, which writes the file itself).
set "BUILD_COMMIT="
for /f "delims=" %%i in ('git rev-parse --short HEAD 2^>nul') do set "BUILD_COMMIT=%%i"
if defined BUILD_COMMIT >BUILD_COMMIT.txt echo %BUILD_COMMIT%
if not defined BUILD_COMMIT if exist BUILD_COMMIT.txt set /p BUILD_COMMIT=<BUILD_COMMIT.txt
if not exist BUILD_COMMIT.txt type nul >BUILD_COMMIT.txt
echo Build commit: %BUILD_COMMIT%
echo.

echo Running PyInstaller...
python -m PyInstaller --clean --noconfirm SNBR_TMS_App.spec
echo.

if exist "dist\SNBR_TMS_App.exe" (
    echo ============================================
    echo  Build complete!
    echo  Output: dist\SNBR_TMS_App.exe
    echo  Hand out that single .exe file.
    echo ============================================
) else (
    echo ERROR: dist\SNBR_TMS_App.exe was not produced. Check the log above.
    exit /b 1
)

if not defined NOPAUSE pause

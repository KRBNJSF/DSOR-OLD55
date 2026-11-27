@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

call :find_cargo
if not defined CARGO_BIN (
    call :require_winget
    if errorlevel 1 goto :winget_missing
    echo Cargo was not found. Installing Rustup...
    winget install --id Rustlang.Rustup --exact --source winget --accept-source-agreements --accept-package-agreements --silent
    if errorlevel 1 goto :rust_install_failed
    call :find_cargo
    if not defined CARGO_BIN goto :rust_install_incomplete
)

for %%I in ("%CARGO_BIN%") do set "CARGO_DIR=%%~dpI"
set "PATH=%CARGO_DIR%;%PATH%"
call :find_rustup
if defined RUSTUP_BIN (
    echo Checking the x86_64-pc-windows-msvc Rust target...
    call "%RUSTUP_BIN%" target add x86_64-pc-windows-msvc
    if errorlevel 1 goto :rust_target_failed
)

call :find_msvc
if not defined MSVC_READY (
    call :require_winget
    if errorlevel 1 goto :winget_missing
    echo Installing Visual Studio C++ Build Tools. UAC permission may be requested.
    winget install --id Microsoft.VisualStudio.2022.BuildTools --exact --source winget --accept-source-agreements --accept-package-agreements --silent --override "--wait --quiet --norestart --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"
    if errorlevel 1 goto :msvc_install_failed
    call :find_msvc
    if not defined MSVC_READY goto :msvc_install_incomplete
)

if defined VCVARS64 (
    echo Preparing the MSVC build environment...
    call "%VCVARS64%" >nul
    if errorlevel 1 goto :msvc_environment_failed
)

echo Building DSORLauncher for x86_64-pc-windows-msvc in release mode...
call "%CARGO_BIN%" build --release --locked --target x86_64-pc-windows-msvc
set "BUILD_RESULT=%ERRORLEVEL%"
if not "%BUILD_RESULT%"=="0" goto :build_failed

echo.
echo Build completed:
echo %~dp0target\x86_64-pc-windows-msvc\release\DSORLauncher.exe
pause
exit /b 0

:find_cargo
set "CARGO_BIN="
if defined CARGO_HOME if exist "%CARGO_HOME%\bin\cargo.exe" set "CARGO_BIN=%CARGO_HOME%\bin\cargo.exe"
if not defined CARGO_BIN if defined USERPROFILE if exist "%USERPROFILE%\.cargo\bin\cargo.exe" set "CARGO_BIN=%USERPROFILE%\.cargo\bin\cargo.exe"
if not defined CARGO_BIN (
    for /f "delims=" %%I in ('where cargo 2^>nul') do if not defined CARGO_BIN set "CARGO_BIN=%%I"
)
exit /b 0

:find_rustup
set "RUSTUP_BIN="
if defined CARGO_HOME if exist "%CARGO_HOME%\bin\rustup.exe" set "RUSTUP_BIN=%CARGO_HOME%\bin\rustup.exe"
if not defined RUSTUP_BIN if defined CARGO_DIR if exist "%CARGO_DIR%rustup.exe" set "RUSTUP_BIN=%CARGO_DIR%rustup.exe"
if not defined RUSTUP_BIN if defined USERPROFILE if exist "%USERPROFILE%\.cargo\bin\rustup.exe" set "RUSTUP_BIN=%USERPROFILE%\.cargo\bin\rustup.exe"
if not defined RUSTUP_BIN (
    for /f "delims=" %%I in ('where rustup 2^>nul') do if not defined RUSTUP_BIN set "RUSTUP_BIN=%%I"
)
exit /b 0

:find_msvc
set "MSVC_READY="
set "VCVARS64="
where cl >nul 2>&1
if not errorlevel 1 (
    set "MSVC_READY=1"
    exit /b 0
)
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
if exist "%VSWHERE%" (
    for /f "usebackq delims=" %%I in (`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do set "VSINSTALL=%%I"
)
if defined VSINSTALL if exist "%VSINSTALL%\VC\Auxiliary\Build\vcvars64.bat" set "VCVARS64=%VSINSTALL%\VC\Auxiliary\Build\vcvars64.bat"
if defined VCVARS64 set "MSVC_READY=1"
exit /b 0

:require_winget
where winget >nul 2>&1
if errorlevel 1 exit /b 1
exit /b 0

:winget_missing
echo winget was not found. Install Rust and Visual Studio Build Tools, then try again.
pause
exit /b 1

:rust_install_failed
echo Rustup installation failed. Check the Winget error messages.
pause
exit /b 1

:rust_install_incomplete
echo Rustup was installed, but cargo.exe was not found. Open a new Command Prompt and try again.
pause
exit /b 1

:rust_target_failed
echo The Rust target could not be installed. Check the Rustup error messages.
pause
exit /b 1

:msvc_install_failed
echo Visual Studio C++ Build Tools installation failed. Check the Winget error messages.
echo If needed, rerun this script as an administrator.
pause
exit /b 1

:msvc_install_incomplete
echo C++ Build Tools were installed, but the x64 build environment was not found.
echo If needed, restart Windows and run this script again.
pause
exit /b 1

:msvc_environment_failed
echo The MSVC build environment could not be initialized.
pause
exit /b 1

:build_failed
echo.
echo Build failed. Check the error messages above.
pause
exit /b %BUILD_RESULT%

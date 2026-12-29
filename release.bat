@echo off
rem ---------------------------------------------------------------------------
rem local-speak2text release: preflight-gated tag & push.
rem
rem Verifies clean tree (tracked + untracked), upstream sync, local + remote
rem tag absence, local preflight (en-US build + single-source flat zip/PE gate
rem + Tier-1 loopback OTA rehearsal) and remote CI green before pushing v<ver>.
rem
rem Usage: release.bat [--dry-run] [--skip-preflight] [--skip-ci-check]
rem ASCII-only on purpose.
rem ---------------------------------------------------------------------------
setlocal EnableExtensions
cd /d "%~dp0"

set "RELEASE_BRANCH=main"
set "RELEASE_LAYOUT=flat"
set "DRY_RUN="
set "SKIP_PREFLIGHT="
set "SKIP_CI_CHECK="

:parse_args
if "%~1"=="" goto :args_done
if /i "%~1"=="--dry-run" (
  set "DRY_RUN=1"
  shift
  goto :parse_args
)
if /i "%~1"=="--skip-preflight" (
  set "SKIP_PREFLIGHT=1"
  shift
  goto :parse_args
)
if /i "%~1"=="--skip-ci-check" (
  set "SKIP_CI_CHECK=1"
  shift
  goto :parse_args
)
echo [ERROR] Unknown argument: %~1
echo Usage: release.bat [--dry-run] [--skip-preflight] [--skip-ci-check]
exit /b 2
:args_done

set "PY=%PYTHON_EXE%"
if not defined PY set "PY=python"

rem Version from app_params.py - the app and the tag can never disagree.
set "VERSION="
for /f "tokens=2 delims==" %%a in ('%SystemRoot%\System32\findstr.exe /b /c:"VERSION = " src\app_params.py') do set "VERSION=%%a"
if defined VERSION for /f "tokens=1" %%a in ("%VERSION:"=%") do set "VERSION=%%a"
if not defined VERSION (
  echo [ERROR] Cannot read VERSION from src\app_params.py.
  exit /b 1
)
set "TAG=v%VERSION%"
echo [VERSION] %VERSION%   [TAG] %TAG%

rem Refuse to tag a dirty tree (tracked or untracked files)
set "DIRTY="
for /f "delims=" %%s in ('git status --porcelain 2^>nul') do if not defined DIRTY set "DIRTY=%%s"
if defined DIRTY (
  echo [ERROR] Working tree has uncommitted or untracked changes: %DIRTY%
  echo [ERROR] Commit, stash, or clean them first.
  exit /b 1
)

rem A tag must point at a commit the world can already see
for /f "delims=" %%b in ('git rev-parse --abbrev-ref HEAD') do set "BRANCH=%%b"
if /i not "%BRANCH%"=="%RELEASE_BRANCH%" (
  echo [ERROR] On branch %BRANCH%, not %RELEASE_BRANCH%. Releases are tagged on %RELEASE_BRANCH%.
  exit /b 1
)
set "LOCAL_SHA="
set "REMOTE_SHA="
for /f "delims=" %%l in ('git rev-parse HEAD') do set "LOCAL_SHA=%%l"
for /f "delims=" %%r in ('git rev-parse @{u} 2^>nul') do set "REMOTE_SHA=%%r"
if not defined REMOTE_SHA (
  echo [ERROR] Branch %RELEASE_BRANCH% has no upstream tracking ref. Push first.
  exit /b 1
)
if /i not "%LOCAL_SHA%"=="%REMOTE_SHA%" (
  echo [ERROR] Local %RELEASE_BRANCH% is not what the remote has.
  echo         local  = %LOCAL_SHA%
  echo         remote = %REMOTE_SHA%
  echo         Push main and wait for CI green before tagging.
  exit /b 1
)

rem Refuse to overwrite existing local or remote tag
git rev-parse -q --verify "refs/tags/%TAG%" >nul 2>&1
if not errorlevel 1 (
  echo [ERROR] Local tag %TAG% already exists.
  exit /b 1
)
set "REMOTE_TAG="
set "LS_REMOTE_TMP=%TEMP%\l-s2t-ls-remote-%RANDOM%.tmp"
git ls-remote --tags origin "refs/tags/%TAG%" > "%LS_REMOTE_TMP%"
if errorlevel 1 (
  del /q "%LS_REMOTE_TMP%" >nul 2>&1
  echo [ERROR] git ls-remote failed; check network/credentials before releasing.
  exit /b 1
)
for /f "usebackq delims=" %%t in ("%LS_REMOTE_TMP%") do if not defined REMOTE_TAG set "REMOTE_TAG=%%t"
del /q "%LS_REMOTE_TMP%" >nul 2>&1
if defined REMOTE_TAG (
  echo [ERROR] Remote tag %TAG% already exists on origin. Refusing to overwrite.
  exit /b 1
)

rem Unified local preflight + remote CI green gate (flat goto avoids cmd paren-block expansion)
if defined SKIP_PREFLIGHT goto :skip_preflight
if not exist "src\template\build_release\preflight.py" goto :missing_preflight
set "PF_EXTRA=--check-remote-ci --layout %RELEASE_LAYOUT% --forbid-glob *.gguf --forbid-glob llama-server.exe --smoke-config release\local-speak2text-%VERSION%\config.json"
if defined SKIP_CI_CHECK set "PF_EXTRA=--check-remote-ci --skip-ci-check --layout %RELEASE_LAYOUT% --forbid-glob *.gguf --forbid-glob llama-server.exe --smoke-config release\local-speak2text-%VERSION%\config.json"
echo [GATE] Running preflight.py %PF_EXTRA% ...
"%PY%" src\template\build_release\preflight.py --tool-dir . %PF_EXTRA%
if errorlevel 1 (
  echo [ERROR] Preflight gate failed. Fix issues before tagging.
  exit /b 1
)
goto :after_preflight
:skip_preflight
echo [WARN] Local preflight skipped via --skip-preflight.
goto :after_preflight
:missing_preflight
echo [WARN] src\template\build_release\preflight.py not found; skipping preflight.
:after_preflight

if defined DRY_RUN (
  echo [DRY-RUN] All gates passed. Would run:
  echo   git tag "%TAG%"
  echo   git push origin "%TAG%"
  echo   CI would build and publish local-speak2text-%VERSION%-windows-x64.zip
  exit /b 0
)

set /p CONFIRM=Tag %TAG% and push? (y/N) 
if /i not "%CONFIRM%"=="y" (
  echo [STOP] Cancelled.
  exit /b 1
)

git tag "%TAG%" || exit /b 1
echo [OK] Tag %TAG% created.

git push origin "%TAG%" || exit /b 1
echo [OK] Tag %TAG% pushed - CI is building the release.

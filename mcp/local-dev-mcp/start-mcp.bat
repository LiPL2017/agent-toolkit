@echo off
setlocal DisableDelayedExpansion
if not "%~3"=="" goto :usage
set "MCP_PATH=%~f1"
set "MCP_WORKSPACE=%~f2"
pushd "%~dp0" || exit /b 1

set "MCP_EXIT=1"

if not exist ".venv\Scripts\python.exe" (
    echo Create the Python environment with uv sync --locked --python 3.11.
    goto :finish
)
if defined MCP_WORKSPACE (
    ".venv\Scripts\python.exe" -m local_dev_mcp "%MCP_PATH%" "%MCP_WORKSPACE%"
) else if defined MCP_PATH (
    ".venv\Scripts\python.exe" -m local_dev_mcp "%MCP_PATH%"
) else (
    if not exist "config.local.json" (
        echo Copy config.example.json to config.local.json and fill in the settings.
        goto :finish
    )
    ".venv\Scripts\python.exe" -m local_dev_mcp
)
set "MCP_EXIT=%ERRORLEVEL%"

:finish
if not "%MCP_EXIT%"=="0" pause
popd
exit /b %MCP_EXIT%

:usage
echo Usage: start-mcp.bat [config.json] ["project-directory"]
pause
exit /b 2

@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul

echo ============================================================
echo   Lancador de Notas - Configurador de Autoinicio Windows
echo ============================================================
echo.

set "PROJETO_DIR=%~dp0"
if "%PROJETO_DIR:~-1%"=="\" set "PROJETO_DIR=%PROJETO_DIR:~0,-1%"
set "APP_SCRIPT=%PROJETO_DIR%\app.py"

if not exist "%APP_SCRIPT%" (
    echo [ERRO] Arquivo app.py nao encontrado em: "%PROJETO_DIR%"
    pause
    exit /b 1
)

set "PYTHON_EXE="
if exist "%PROJETO_DIR%\.venv\Scripts\pythonw.exe" (
    set "PYTHON_EXE=%PROJETO_DIR%\.venv\Scripts\pythonw.exe"
) else if exist "%PROJETO_DIR%\venv\Scripts\pythonw.exe" (
    set "PYTHON_EXE=%PROJETO_DIR%\venv\Scripts\pythonw.exe"
) else if exist "%PROJETO_DIR%\.venv\Scripts\python.exe" (
    set "PYTHON_EXE=%PROJETO_DIR%\.venv\Scripts\python.exe"
) else if exist "%PROJETO_DIR%\venv\Scripts\python.exe" (
    set "PYTHON_EXE=%PROJETO_DIR%\venv\Scripts\python.exe"
) else (
    for /f "delims=" %%I in ('where pythonw.exe 2^>nul') do (
        if not defined PYTHON_EXE set "PYTHON_EXE=%%I"
    )
    if not defined PYTHON_EXE (
        for /f "delims=" %%I in ('where python.exe 2^>nul') do (
            if not defined PYTHON_EXE set "PYTHON_EXE=%%I"
        )
    )
)

if not defined PYTHON_EXE (
    echo [ERRO] Nao foi possivel localizar pythonw.exe ou python.exe.
    echo Verifique se o Python ou ambiente virtual esta instalado.
    pause
    exit /b 1
)

echo [INFO] Pasta do projeto : %PROJETO_DIR%
echo [INFO] Executavel Python: %PYTHON_EXE%
echo.

set "TAREFA_NOME=LancadorNotasAuto"
set "COMANDO_TAREFA=\"%PYTHON_EXE%\" \"%APP_SCRIPT%\" --auto-iniciar"

schtasks /Create /TN "%TAREFA_NOME%" /TR "%COMANDO_TAREFA%" /SC ONLOGON /RL LIMITED /F >nul 2>&1
if errorlevel 1 (
    echo [ERRO] Falha ao registrar a tarefa "%TAREFA_NOME%" no Agendador de Tarefas.
    echo Tente executar este script como Administrador se o seu usuario exigir permissao.
    pause
    exit /b 1
)

echo [OK] Tarefa "%TAREFA_NOME%" configurada com sucesso!
echo      O Lancador de Notas abrira automaticamente ao iniciar o Windows
echo      e comecara o monitoramento continuo com --auto-iniciar.
echo.
echo      Para remover no futuro, execute:
echo      schtasks /Delete /TN "%TAREFA_NOME%" /F
echo.
pause
